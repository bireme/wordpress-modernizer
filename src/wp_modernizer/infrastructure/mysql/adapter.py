from __future__ import annotations

import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Dict, Iterator, Mapping, Set

from wp_modernizer.application.ports import CommandResult, CommandRunner, SecretProvider
from wp_modernizer.config.models import DatabaseConfig
from wp_modernizer.domain.enums import DatabaseAvailabilityStatus, Environment
from wp_modernizer.domain.errors import (
    AuthenticationError,
    CommandTimeoutError,
    ConfigurationError,
    DatabaseNotFoundError,
    InfrastructureError,
    UnsafeOperationError,
)
from wp_modernizer.domain.external_http import HttpScanRow
from wp_modernizer.domain.models import DatabaseProbeResult, SourceDatabaseConnection
from wp_modernizer.domain.multisite import BlogRow, NetworkRow, NetworkSnapshot, require
from wp_modernizer.domain.widgets import WidgetOption, WidgetSnapshot


class MySQLAdapter:
    """Adaptador MySQL com credenciais no ambiente e redirecionamento de fluxo, nunca shell."""

    def __init__(
        self,
        endpoints: Dict[str, DatabaseConfig],
        secrets: SecretProvider,
        runner: CommandRunner,
        mysql_bin: str = "mysql",
        mysqldump_bin: str = "mysqldump",
        *,
        isolated_query_defaults: bool = False,
    ) -> None:
        self._endpoints = endpoints
        self._secrets = secrets
        self._runner = runner
        self._mysql = mysql_bin
        self._dump = mysqldump_bin
        self._isolated_query_defaults = isolated_query_defaults

    def get_database(self, endpoint_id: str) -> DatabaseConfig:
        try:
            return self._endpoints[endpoint_id]
        except KeyError as exc:
            raise ConfigurationError(f"Endpoint MySQL desconhecido: {endpoint_id}") from exc

    def endpoint_ids(self) -> tuple[str, ...]:
        return tuple(self._endpoints)

    def list_schemas(self, endpoint_id: str) -> Set[str]:
        result = self._query(endpoint_id, "SELECT SCHEMA_NAME FROM INFORMATION_SCHEMA.SCHEMATA")
        return set(result.splitlines())

    def probe_database(self, endpoint_id: str, database: str) -> DatabaseProbeResult:
        if not endpoint_id or not database:
            return self._probe_result(DatabaseAvailabilityStatus.CONFIGURATION_INSUFFICIENT)
        try:
            result = self._run_query(endpoint_id, "SELECT 1", database)
        except (ConfigurationError, FileNotFoundError):
            return self._probe_result(DatabaseAvailabilityStatus.CONFIGURATION_INSUFFICIENT)
        except (CommandTimeoutError, TimeoutError):
            return self._probe_result(DatabaseAvailabilityStatus.ENDPOINT_UNAVAILABLE)
        except Exception:
            return self._probe_result(DatabaseAvailabilityStatus.UNKNOWN)

        if result.return_code == 0:
            return self._probe_result(DatabaseAvailabilityStatus.AVAILABLE)
        error = result.stderr.lower()
        if "access denied" in error or "error 1045" in error:
            return self._probe_result(DatabaseAvailabilityStatus.AUTHENTICATION_DENIED)
        if "unknown database" in error or "error 1049" in error:
            return self._probe_result(DatabaseAvailabilityStatus.SCHEMA_NOT_FOUND)
        unavailable_markers = (
            "error 2002",
            "error 2003",
            "error 2005",
            "error 2006",
            "error 2013",
            "can't connect",
            "cannot connect",
            "connection refused",
            "lost connection",
            "unknown mysql server host",
        )
        if any(marker in error for marker in unavailable_markers):
            return self._probe_result(DatabaseAvailabilityStatus.ENDPOINT_UNAVAILABLE)
        return self._probe_result(DatabaseAvailabilityStatus.UNKNOWN)

    def dump(self, endpoint_id: str, database: str, output: Path, run_id: str) -> None:
        endpoint = self.get_database(endpoint_id)
        with self._defaults_file(endpoint) as defaults:
            result = self._runner.run(
                [
                    self._dump,
                    f"--defaults-extra-file={defaults}",
                    "--single-transaction",
                    "--quick",
                    "--default-character-set=utf8mb4",
                    database,
                ],
                stdout_path=output,
                timeout=1800,
                correlation_id=run_id,
            )
        self._ensure_success(result.return_code, result.stderr)

    def probe_source(self, connection: SourceDatabaseConnection) -> DatabaseProbeResult:
        """Verify a discovered production connection without consulting configured endpoints."""
        try:
            result = self._run_source_query(connection, "SELECT 1")
        except (ConfigurationError, FileNotFoundError):
            return self._probe_result(DatabaseAvailabilityStatus.CONFIGURATION_INSUFFICIENT)
        except (CommandTimeoutError, TimeoutError):
            return self._probe_result(DatabaseAvailabilityStatus.ENDPOINT_UNAVAILABLE)
        except Exception:
            return self._probe_result(DatabaseAvailabilityStatus.UNKNOWN)
        if result.return_code == 0:
            return self._probe_result(DatabaseAvailabilityStatus.AVAILABLE)
        error = result.stderr.lower()
        if "access denied" in error or "error 1045" in error:
            return self._probe_result(DatabaseAvailabilityStatus.AUTHENTICATION_DENIED)
        if "unknown database" in error or "error 1049" in error:
            return self._probe_result(DatabaseAvailabilityStatus.SCHEMA_NOT_FOUND)
        if any(
            marker in error
            for marker in (
                "error 2002",
                "error 2003",
                "error 2005",
                "error 2006",
                "error 2013",
                "can't connect",
                "cannot connect",
                "connection refused",
                "lost connection",
                "unknown mysql server host",
            )
        ):
            return self._probe_result(DatabaseAvailabilityStatus.ENDPOINT_UNAVAILABLE)
        return self._probe_result(DatabaseAvailabilityStatus.UNKNOWN)

    def dump_source(self, connection: SourceDatabaseConnection, output: Path, run_id: str) -> None:
        with self._source_command(), self._source_defaults_file(connection) as defaults:
            result = self._runner.run(
                [
                    self._dump,
                    f"--defaults-extra-file={defaults}",
                    "--single-transaction",
                    "--quick",
                    "--default-character-set=utf8mb4",
                    connection.database_name,
                ],
                stdout_path=output,
                timeout=1800,
                correlation_id=run_id,
            )
        self._ensure_success(result.return_code, result.stderr)

    def import_dump(self, endpoint_id: str, database: str, source: Path, run_id: str) -> None:
        endpoint = self.get_database(endpoint_id)
        if endpoint.environment is not Environment.TEST:
            raise UnsafeOperationError("Importações MySQL são proibidas fora de TESTE")
        if database not in self.list_schemas(endpoint_id):
            raise DatabaseNotFoundError(
                f"O schema de TESTE {database!r} não existe; a infraestrutura deve provisioná-lo "
                "antes da importação"
            )
        with self._defaults_file(endpoint) as defaults:
            result = self._runner.run(
                [
                    self._mysql,
                    f"--defaults-extra-file={defaults}",
                    "--batch",
                    "--raw",
                    database,
                ],
                stdin_path=source,
                timeout=1800,
                correlation_id=run_id,
            )
        self._ensure_success(result.return_code, result.stderr)

    def external_http_tables(self, endpoint_id: str, database: str) -> set[str]:
        self._assert_http_target(endpoint_id, database)
        rows = self._query(endpoint_id, "SHOW FULL TABLES", database)
        return {
            row.removesuffix("\tBASE TABLE")
            for row in rows.splitlines()
            if row.endswith("\tBASE TABLE")
        }

    def _assert_http_target(self, endpoint_id: str, database: str) -> None:
        if (
            self.get_database(endpoint_id).environment is not Environment.TEST
            or not database
            or database.startswith("-")
            or any(c in database for c in "\x00\r\n")
        ):
            raise UnsafeOperationError("Destino do relatório HTTP inválido")

    def scan_external_http(
        self,
        endpoint_id: str,
        database: str,
        prefix: str,
        tables: set[str],
        site_ids: list[int],
        *,
        multisite: bool,
    ) -> Iterator[HttpScanRow]:
        self._assert_http_target(endpoint_id, database)
        if not re.fullmatch(r"[A-Za-z0-9_]{1,56}", prefix):
            raise UnsafeOperationError("Prefixo do relatório HTTP inválido")
        for site_id in site_ids:
            if site_id <= 0:
                raise UnsafeOperationError("ID de site inválido")
            site_prefix = prefix if site_id == 1 else f"{prefix}{site_id}_"
            if not {site_prefix + name for name in ("posts", "options")} <= tables:
                raise InfrastructureError("Tabelas principais do site ausentes")
            for name, pk, fields in (
                (
                    "posts",
                    "ID",
                    ("post_title", "post_content", "post_excerpt", "post_content_filtered"),
                ),
                ("postmeta", "meta_id", ("meta_value",)),
                ("options", "option_id", ("option_value",)),
                ("termmeta", "meta_id", ("meta_value",)),
                ("term_taxonomy", "term_taxonomy_id", ("description",)),
                ("comments", "comment_ID", ("comment_content", "comment_author_url")),
                ("commentmeta", "meta_id", ("meta_value",)),
                ("links", "link_id", ("link_url", "link_image", "link_rss", "link_description")),
            ):
                table = site_prefix + name
                if table in tables:
                    for field in fields:
                        yield from self._scan_http_field(
                            endpoint_id, database, site_id, table, name, pk, field
                        )
        if multisite:
            for name in ("sitemeta", "blogmeta"):
                table = prefix + name
                if table in tables:
                    yield from self._scan_http_field(
                        endpoint_id, database, None, table, name, "meta_id", "meta_value"
                    )

    def _scan_http_field(
        self,
        endpoint_id: str,
        database: str,
        site_id: int | None,
        table: str,
        content_type: str,
        pk: str,
        field: str,
    ) -> Iterator[HttpScanRow]:
        cursor = 0
        blog_metadata = content_type == "blogmeta"
        post = content_type == "posts"
        if post:
            extra = (
                ",CASE post_type WHEN 'post' THEN 'post' WHEN 'page' THEN 'page' "
                "WHEN 'attachment' THEN 'attachment' WHEN 'revision' THEN 'revision' "
                "ELSE 'custom_post_type' END"
            )
        else:
            extra = ",blog_id" if blog_metadata else ""
        while True:
            # Static columns and a validated WordPress table name. The broad
            # filter also admits JSON with escaped slashes and HTML entities.
            value = f"CONVERT({field} USING utf8mb4)"
            sql = (
                f"SELECT {pk},IF(OCTET_LENGTH({value})<=65536,HEX({value}),NULL){extra} "  # noqa: S608
                f"FROM `{table}` "
                f"WHERE {pk}>{cursor} AND (LOCATE('http',LOWER({field}))>0 "
                f"OR LOCATE('&#',{field})>0 OR LOCATE(CONCAT(CHAR(92),'u00'),LOWER({field}))>0) "
                f"ORDER BY {pk} LIMIT 100"
            )
            lines = self._query(endpoint_id, sql, database).splitlines()
            for line in lines:
                cells = line.split("\t")
                if len(cells) != (3 if extra else 2) or int(cells[0]) <= cursor:
                    raise InfrastructureError("Resultado SQL inesperado no relatório HTTP")
                cursor = int(cells[0])
                site = int(cells[2]) if blog_metadata else site_id
                encoded = cells[1]
                if encoded == "NULL":
                    # A single large value must not inflate the rest of the batch.
                    oversized_sql = f"SELECT HEX({value}) FROM `{table}` WHERE {pk}={cursor}"  # noqa: S608
                    oversized = self._query(endpoint_id, oversized_sql, database).splitlines()
                    if len(oversized) != 1 or not oversized[0] or oversized[0] == "NULL":
                        raise InfrastructureError("Campo grande mudou durante a análise HTTP")
                    encoded = oversized[0]
                yield HttpScanRow(
                    site,
                    table,
                    cursor,
                    field,
                    cells[2] if post else content_type,
                    bytes.fromhex(encoded).decode("utf-8", errors="replace"),
                )
            if len(lines) < 100:
                return

    def inspect_site_urls(self, endpoint_id: str, database: str, prefix: str) -> Mapping[str, str]:
        require(
            self.get_database(endpoint_id).environment is Environment.TEST,
            "leitura HTTPS restrita a TESTE",
        )
        require(bool(re.fullmatch(r"[A-Za-z0-9_]{1,56}", prefix)), "prefixo inseguro")
        output = self._query(
            endpoint_id,
            f"SELECT option_name,HEX(option_value) FROM `{prefix}options` "  # noqa: S608
            "WHERE option_name IN ('home','siteurl')",
            database,
        )
        rows = [line.split("\t") for line in output.splitlines()]
        require(
            len(rows) == 2
            and all(len(row) == 2 for row in rows)
            and {row[0] for row in rows} == {"home", "siteurl"},
            "home/siteurl ausentes ou duplicados",
        )
        return {row[0]: bytes.fromhex(row[1]).decode("utf-8") for row in rows}

    def inspect_network(
        self, endpoint_id: str, database: str, prefix: str, *, base_tables: set[str] | None = None
    ) -> NetworkSnapshot:
        require(
            self.get_database(endpoint_id).environment is Environment.TEST,
            "inspeção estrutural restrita a TESTE",
        )
        require(bool(re.fullmatch(r"[A-Za-z0-9_]{1,56}", prefix)), "prefixo inseguro")
        tables = base_tables
        if tables is None:
            tables = set(self._query(endpoint_id, "SHOW TABLES", database).splitlines())
        require({prefix + "site", prefix + "blogs"} <= tables, "tabelas site/blogs ausentes")

        def rows(table: str, columns: str) -> list[list[str]]:
            return [
                line.split("\t")
                for line in self._query(
                    endpoint_id,
                    f"SELECT {columns} FROM `{table}`",  # noqa: S608
                    database,
                ).splitlines()
            ]

        def decode(value: str) -> str:
            return bytes.fromhex(value).decode("utf-8")

        try:
            networks = tuple(
                NetworkRow(int(r[0]), decode(r[1]), decode(r[2]))
                for r in rows(prefix + "site", "id,HEX(domain),HEX(path)")
            )
            blogs = []
            for row in rows(prefix + "blogs", "blog_id,site_id,HEX(domain),HEX(path)"):
                blog_id = int(row[0])
                require(blog_id > 0, "blog_id inválido")
                table = prefix + ("" if blog_id == 1 else f"{blog_id}_") + "options"
                require(table in tables, "tabela options ausente")
                options = self._query(
                    endpoint_id,
                    f"SELECT option_name,HEX(option_value) FROM `{table}` "  # noqa: S608
                    "WHERE option_name IN ('home','siteurl')",
                    database,
                ).splitlines()
                values = [line.split("\t") for line in options]
                require(
                    len(values) == 2 and {v[0] for v in values} == {"home", "siteurl"},
                    "home/siteurl ausentes ou duplicados",
                )
                urls = {v[0]: decode(v[1]) for v in values}
                blogs.append(
                    BlogRow(
                        blog_id,
                        int(row[1]),
                        decode(row[2]),
                        decode(row[3]),
                        urls["home"],
                        urls["siteurl"],
                    )
                )
            return NetworkSnapshot(
                tuple(sorted(networks, key=lambda n: n.id)),
                tuple(sorted(blogs, key=lambda b: b.blog_id)),
            )
        except (ValueError, IndexError, UnicodeError) as exc:
            raise InfrastructureError("Multisite: resultado SQL inválido") from exc

    def apply_network(
        self,
        endpoint_id: str,
        database: str,
        prefix: str,
        before: NetworkSnapshot,
        after: NetworkSnapshot,
        run_id: str,
    ) -> None:
        if self.get_database(endpoint_id).environment is not Environment.TEST:
            raise UnsafeOperationError("Correção Multisite proibida fora de TESTE")
        current = self.inspect_network(endpoint_id, database, prefix)
        require(
            len(current.networks) == len(before.networks) == len(after.networks)
            and len(current.blogs) == len(before.blogs) == len(after.blogs),
            "topologia mudou desde o planejamento",
        )
        statements = []

        def update(
            table: str, key: str, identity: int | str, column: str, actual: str, old: str, new: str
        ) -> None:
            require(actual in {old, new}, "valor diverge do plano persistido")
            if actual == new:
                return
            literal = self._binary_literal
            identity_sql = (
                str(identity) if isinstance(identity, int) else literal(identity.encode())
            )
            statements.append(
                f"UPDATE `{table}` SET `{column}`={literal(new.encode())} "  # noqa: S608
                f"WHERE `{key}`={identity_sql} AND BINARY `{column}`={literal(old.encode())}"
            )

        for actual, old, new in zip(current.networks, before.networks, after.networks, strict=True):
            require(
                actual.id == old.id == new.id and actual.path == old.path == new.path,
                "ID/path da rede mudou",
            )
            update(prefix + "site", "id", old.id, "domain", actual.domain, old.domain, new.domain)
        for actual_blog, old_blog, new_blog in zip(
            current.blogs, before.blogs, after.blogs, strict=True
        ):
            require(
                actual_blog.blog_id == old_blog.blog_id == new_blog.blog_id
                and actual_blog.site_id == old_blog.site_id == new_blog.site_id
                and actual_blog.path == old_blog.path == new_blog.path,
                "ID/relação/path de blog mudou",
            )
            update(
                prefix + "blogs",
                "blog_id",
                old_blog.blog_id,
                "domain",
                actual_blog.domain,
                old_blog.domain,
                new_blog.domain,
            )
            table = prefix + ("" if old_blog.blog_id == 1 else f"{old_blog.blog_id}_") + "options"
            for option in ("home", "siteurl"):
                update(
                    table,
                    "option_name",
                    option,
                    "option_value",
                    getattr(actual_blog, option),
                    getattr(old_blog, option),
                    getattr(new_blog, option),
                )
        if statements:
            # Exact plain URLs only. Serialized content remains with WP-CLI.
            self._execute_script(endpoint_id, database, ";".join(statements) + ";", run_id)
        require(
            self.inspect_network(endpoint_id, database, prefix) == after,
            "validação SQL final divergente",
        )

    def snapshot_widgets(self, endpoint_id: str, database: str) -> WidgetSnapshot:
        tables = [
            name
            for name in self._query(endpoint_id, "SHOW TABLES", database).splitlines()
            if name.endswith("_options")
        ]
        options = []
        for table in tables:
            if not re.fullmatch(r"[A-Za-z0-9_]+", table):
                raise InfrastructureError("O banco retornou um identificador de tabela inseguro")
            # Os nomes de tabela vêm apenas de SHOW TABLES e são filtrados antes da interpolação.
            sql = (
                f"SELECT option_name,HEX(option_value),autoload FROM `{table}` "  # noqa: S608
                "WHERE option_name='sidebars_widgets' "
                "OR option_name LIKE 'widget\\_%' ESCAPE '\\\\' "
                "OR option_name IN ('template','stylesheet') ORDER BY option_name"
            )
            for line in self._query(endpoint_id, sql, database).splitlines():
                fields = line.split("\t")
                if len(fields) == 3:
                    options.append(
                        WidgetOption(table, fields[0], bytes.fromhex(fields[1]), fields[2])
                    )
        return WidgetSnapshot.from_options(options)

    def restore_widgets(
        self, endpoint_id: str, database: str, snapshot: WidgetSnapshot, run_id: str
    ) -> None:
        endpoint = self.get_database(endpoint_id)
        if endpoint.environment is not Environment.TEST:
            raise UnsafeOperationError("Restauração de widgets é proibida fora de TESTE")
        if database not in self.list_schemas(endpoint_id):
            raise DatabaseNotFoundError(
                f"O schema de TESTE {database!r} não existe; restauração recusada"
            )

        current = self.snapshot_widgets(endpoint_id, database)
        tables = sorted({item.table for item in (*snapshot.options, *current.options)})
        desired = {
            table: [item for item in snapshot.options if item.table == table] for table in tables
        }
        statements = ["START TRANSACTION"]
        for table in tables:
            if not re.fullmatch(r"[A-Za-z0-9_]+", table):
                raise InfrastructureError("O snapshot contém um identificador de tabela inseguro")
            statements.append(
                f"DELETE FROM `{table}` WHERE option_name='sidebars_widgets' "  # noqa: S608
                "OR option_name LIKE 'widget\\_%' ESCAPE '\\\\' "
                "OR option_name IN ('template','stylesheet')"
            )
            if desired[table]:
                values = ",".join(
                    "("
                    + ",".join(
                        (
                            self._binary_literal(item.name.encode("utf-8")),
                            self._binary_literal(item.value),
                            self._binary_literal(item.autoload.encode("utf-8")),
                        )
                    )
                    + ")"
                    for item in desired[table]
                )
                statements.append(
                    f"INSERT INTO `{table}` (option_name,option_value,autoload) VALUES {values}"  # noqa: S608
                )
        statements.append("COMMIT")
        self._execute_script(endpoint_id, database, ";".join(statements), run_id)

    def wordpress_configuration(self, endpoint_id: str, database: str) -> Mapping[str, str]:
        endpoint = self.get_database(endpoint_id)
        if endpoint.environment is not Environment.TEST:
            raise UnsafeOperationError("Configuração WordPress é proibida fora de TESTE")
        host = endpoint.host if endpoint.port == 3306 else f"{endpoint.host}:{endpoint.port}"
        return {
            # Troque o host primeiro: qualquer falha posterior já mantém o WordPress afastado
            # do endpoint de produção copiado da origem.
            "DB_HOST": host,
            "DB_NAME": database,
            "DB_USER": self._secrets.get(endpoint.username_secret),
            "DB_PASSWORD": self._secrets.get(endpoint.password_secret),
        }

    def read_site_url(self, endpoint_id: str, database: str, table_prefix: str) -> str:
        if len(table_prefix) > 56 or not re.fullmatch(r"[A-Za-z0-9_]+", table_prefix):
            raise ConfigurationError("O prefixo de tabelas WordPress é inseguro")
        table = f"{table_prefix}options"
        # The identifier is interpolated only after the restrictive allowlist above. The
        # statement is fixed and read-only; callers cannot supply SQL fragments.
        sql = f"SELECT option_value FROM `{table}` "  # noqa: S608
        sql += "WHERE option_name='siteurl' LIMIT 2"
        values = self._query(endpoint_id, sql, database).splitlines()
        if not values:
            raise DatabaseNotFoundError("siteurl não foi encontrada no banco WordPress de origem")
        unique = set(values)
        if len(unique) != 1:
            raise InfrastructureError("siteurl ambígua no banco WordPress de origem")
        value = values[0].strip()
        if not value:
            raise InfrastructureError("siteurl vazia no banco WordPress de origem")
        return value

    def read_source_site_url(self, connection: SourceDatabaseConnection) -> str:
        table_prefix = connection.table_prefix
        if len(table_prefix) > 56 or not re.fullmatch(r"[A-Za-z0-9_]+", table_prefix):
            raise ConfigurationError("O prefixo de tabelas WordPress é inseguro")
        table = f"{table_prefix}options"
        sql = f"SELECT option_value FROM `{table}` "  # noqa: S608
        sql += "WHERE option_name='siteurl' LIMIT 2"
        result = self._run_source_query(connection, sql)
        self._ensure_success(result.return_code, result.stderr)
        values = result.stdout.splitlines()
        if not values:
            raise DatabaseNotFoundError("siteurl não foi encontrada no banco WordPress de origem")
        if len(set(values)) != 1:
            raise InfrastructureError("siteurl ambígua no banco WordPress de origem")
        value = values[0].strip()
        if not value:
            raise InfrastructureError("siteurl vazia no banco WordPress de origem")
        return value

    def _query(self, endpoint_id: str, sql: str, database: str = "") -> str:
        result = self._run_query(endpoint_id, sql, database)
        self._ensure_success(result.return_code, result.stderr)
        return result.stdout

    def _run_query(self, endpoint_id: str, sql: str, database: str = "") -> CommandResult:
        endpoint = self.get_database(endpoint_id)
        default_option = (
            "--defaults-file" if self._isolated_query_defaults else "--defaults-extra-file"
        )
        with self._defaults_file(endpoint) as defaults:
            argv = [
                self._mysql,
                f"{default_option}={defaults}",
                "--batch",
                "--raw",
                "--skip-column-names",
            ]
            if self._isolated_query_defaults:
                argv.extend([f"--host={endpoint.host}", f"--port={endpoint.port}"])
                if endpoint.host.lower() != "localhost":
                    argv.append("--protocol=TCP")
                # MySQL reads .mylogin.cnf even with --defaults-file.
                environment = {"MYSQL_TEST_LOGIN_FILE": str(defaults / ".login")}
            else:
                environment = None
            if database:
                argv.append(database)
            argv.extend(["--execute", sql])
            result = self._runner.run(argv, timeout=60, environment=environment)
        return result

    def _run_source_query(self, connection: SourceDatabaseConnection, sql: str) -> CommandResult:
        with self._source_command(), self._source_defaults_file(connection) as defaults:
            return self._runner.run(
                [
                    self._mysql,
                    f"--defaults-extra-file={defaults}",
                    "--batch",
                    "--raw",
                    "--skip-column-names",
                    connection.database_name,
                    "--execute",
                    sql,
                ],
                timeout=60,
            )

    def _execute_script(self, endpoint_id: str, database: str, sql: str, run_id: str) -> None:
        endpoint = self.get_database(endpoint_id)
        script_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
                script_path = Path(handle.name)
                handle.write(sql)
            os.chmod(script_path, 0o600)
            with self._defaults_file(endpoint) as defaults:
                result = self._runner.run(
                    [
                        self._mysql,
                        f"--defaults-extra-file={defaults}",
                        "--batch",
                        "--raw",
                        database,
                    ],
                    stdin_path=script_path,
                    timeout=60,
                    correlation_id=run_id,
                )
        finally:
            if script_path is not None:
                script_path.unlink(missing_ok=True)
        self._ensure_success(result.return_code, result.stderr)

    @staticmethod
    def _probe_result(status: DatabaseAvailabilityStatus) -> DatabaseProbeResult:
        details = {
            DatabaseAvailabilityStatus.AVAILABLE: (
                "endpoint alcançável; autenticação aceita; schema disponível"
            ),
            DatabaseAvailabilityStatus.AUTHENTICATION_DENIED: (
                "endpoint alcançável; autenticação negada"
            ),
            DatabaseAvailabilityStatus.SCHEMA_NOT_FOUND: (
                "endpoint alcançável; autenticação aceita; schema inexistente"
            ),
            DatabaseAvailabilityStatus.ENDPOINT_UNAVAILABLE: "endpoint indisponível",
            DatabaseAvailabilityStatus.CONFIGURATION_INSUFFICIENT: "configuração insuficiente",
            DatabaseAvailabilityStatus.UNKNOWN: "estado do banco desconhecido",
        }
        return DatabaseProbeResult(status, details[status])

    @contextmanager
    def _defaults_file(self, endpoint: DatabaseConfig) -> Iterator[Path]:
        username = self._secrets.get(endpoint.username_secret)
        password = self._secrets.get(endpoint.password_secret)
        path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
                path = Path(handle.name)
                handle.write(
                    "[client]\n"
                    f"host={endpoint.host}\nport={endpoint.port}\n"
                    f"user={self._option_value(username)}\n"
                    f"password={self._option_value(password)}\n"
                )
            os.chmod(path, 0o600)
            yield path
        finally:
            if path is not None:
                path.unlink(missing_ok=True)

    @contextmanager
    def _source_command(self) -> Iterator[None]:
        try:
            yield
        except (CommandTimeoutError, TimeoutError):
            raise CommandTimeoutError("Tempo esgotado na conexão MySQL de origem") from None
        except (ConfigurationError, FileNotFoundError):
            raise ConfigurationError("Configuração MySQL de origem insuficiente") from None
        except Exception:
            raise InfrastructureError("Falha no comando MySQL de origem") from None

    @contextmanager
    def _source_defaults_file(self, connection: SourceDatabaseConnection) -> Iterator[Path]:
        path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
                path = Path(handle.name)
                handle.write(
                    "[client]\n"
                    f"host={self._option_value(connection.host)}\nport={connection.port}\n"
                    f"user={self._option_value(connection.username)}\n"
                    f"password={self._option_value(connection.password)}\n"
                )
            os.chmod(path, 0o600)
            yield path
        finally:
            if path is not None:
                path.unlink(missing_ok=True)

    @staticmethod
    def _option_value(value: str) -> str:
        escaped = (
            value.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\r", "\\r")
            .replace("\t", "\\t")
        )
        return f'"{escaped}"'

    @staticmethod
    def _binary_literal(value: bytes) -> str:
        return f"X'{value.hex()}'"

    @staticmethod
    def _ensure_success(return_code: int, stderr: str) -> None:
        if return_code == 0:
            return
        if "access denied" in stderr.lower():
            raise AuthenticationError("Falha na autenticação do banco de dados")
        raise InfrastructureError("Falha no comando do banco de dados; consulte o log redigido")
