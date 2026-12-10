"""Resolve and inspect the local TEST copy without bootstrapping WordPress."""

from __future__ import annotations

import json
from typing import Iterable

from wp_modernizer.application.test_https import snapshot_from_dict
from wp_modernizer.config.models import ApplicationConfig, InstallationConfig
from wp_modernizer.domain.enums import Environment
from wp_modernizer.domain.errors import UnsafeOperationError
from wp_modernizer.domain.external_http import HttpScanRow, hostname
from wp_modernizer.domain.path_parser import InstallationPathParser
from wp_modernizer.infrastructure.multisite_config import inspect_multisite
from wp_modernizer.infrastructure.mysql.adapter import MySQLAdapter
from wp_modernizer.infrastructure.ssh.source_config import literal_site_urls, parse_source_config


class LocalExternalHttpSource:
    def __init__(self, config: ApplicationConfig, mysql: MySQLAdapter) -> None:
        self._mysql = mysql
        self._parser = InstallationPathParser(config.allowed_app_roots)

    def scan(
        self, installation: InstallationConfig, resolution: dict[str, str]
    ) -> tuple[set[str], Iterable[HttpScanRow]]:
        if installation.destination_environment is not Environment.TEST:
            raise UnsafeOperationError("Relatório HTTP restrito a TESTE")
        path = installation.effective_destination_path
        destination = self._parser.parse(str(path), "", Environment.TEST)
        config_path = destination.path / "wp-config.php"
        if config_path.is_symlink():
            raise UnsafeOperationError("wp-config.php simbólico não identifica o destino")
        if (destination.path / "wp-content" / "db.php").exists():
            raise UnsafeOperationError("Conexão WordPress com drop-in db.php")
        content = config_path.read_text(encoding="utf-8")
        local = parse_source_config(content)
        network = inspect_multisite(content)

        endpoints = []
        for key in installation.allowed_database_endpoints:
            endpoint = self._mysql.get_database(key)
            host = endpoint.host if endpoint.port == 3306 else f"{endpoint.host}:{endpoint.port}"
            if endpoint.environment is Environment.TEST and host == local.database_host:
                endpoints.append(key)
        expected = resolution.get("target_database_endpoint")
        if expected:
            endpoints = [key for key in endpoints if key == expected]
            if (local.database_name, local.table_prefix) != (
                resolution.get("target_database"),
                resolution.get("table_prefix"),
            ):
                raise UnsafeOperationError("Banco ou prefixo diverge do destino resolvido")
        if len(endpoints) != 1:
            raise UnsafeOperationError("Endpoint de TESTE não identificado de forma inequívoca")
        endpoint_id = endpoints[0]
        endpoint = self._mysql.get_database(endpoint_id)
        if (
            local.database_name == resolution.get("source_database")
            and endpoint.host.lower().rstrip(".")
            == resolution.get("source_database_host", "").lower().rstrip(".")
            and str(endpoint.port) == resolution.get("source_database_port")
        ):
            raise UnsafeOperationError("O banco coincide com a conexão de origem registrada")
        prefix = local.table_prefix

        source = self._parser.parse_source(
            str(installation.source_path), "", installation.source_environment
        )
        urls = [
            "https://" + source.domain,
            "https://" + destination.domain,
            str(installation.test_url or ""),
            resolution.get("source_url", ""),
            resolution.get("test_url", ""),
            *literal_site_urls(content),
        ]
        tables = self._mysql.external_http_tables(endpoint_id, local.database_name)
        site_ids = [1]
        if network is None:
            if prefix + "options" not in tables:
                raise UnsafeOperationError("Tabela de opções de TESTE ausente")
            urls.extend(
                self._mysql.inspect_site_urls(endpoint_id, local.database_name, prefix).values()
            )
        else:
            urls.append("https://" + network.domain)
            snapshot = self._mysql.inspect_network(
                endpoint_id, local.database_name, prefix, base_tables=tables
            )
            if not snapshot.blogs:
                raise UnsafeOperationError("Rede de TESTE sem sites")
            site_ids = [site.blog_id for site in snapshot.blogs]
            snapshots = [snapshot]
            if structural := resolution.get("multisite_plan"):
                snapshots.append(snapshot_from_dict(json.loads(structural)["before"]))
            for topology in snapshots:
                urls.extend("https://" + item.domain for item in topology.networks)
                for site in topology.blogs:
                    urls.extend(("https://" + site.domain, site.home, site.siteurl))

        hosts = {parsed_host for url in urls if (parsed_host := hostname(url)) is not None}
        if previous_host := resolution.get("external_http_previous_host"):
            hosts.add(previous_host)
        return hosts, self._mysql.scan_external_http(
            endpoint_id,
            local.database_name,
            prefix,
            tables,
            site_ids,
            multisite=network is not None,
        )
