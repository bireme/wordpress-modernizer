import json
import socket
from pathlib import Path
from typing import Iterable
from unittest.mock import patch

import pytest

from tests.fakes.core import (
    FakeClock,
    FakeCommandResult,
    FakeCommandRunner,
    FakeFileSystem,
    FakeIds,
    FakeOperations,
    FakeProbe,
    health,
)
from tests.unit.test_service import config
from wp_modernizer.application.external_http import ExternalHttpReports
from wp_modernizer.application.service import ModernizerService
from wp_modernizer.config.models import InstallationConfig
from wp_modernizer.domain.enums import HealthStatus, Operation, RunStatus
from wp_modernizer.domain.errors import UnsafeOperationError
from wp_modernizer.domain.external_http import HttpScanRow, external_http_urls
from wp_modernizer.infrastructure.external_http import LocalExternalHttpSource
from wp_modernizer.infrastructure.mysql.adapter import MySQLAdapter
from wp_modernizer.infrastructure.state import JsonStateStore


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("HTTP://external.invalid/file", ["http://external.invalid"]),
        ("https://external.invalid/file", []),
        ("https://external.invalid/http://cdn.invalid/image", []),
        ("http://user's:secret()@cdn.invalid/hidden", ["http://cdn.invalid"]),
        ("[http://cdn.invalid]", ["http://cdn.invalid"]),
        ("http://INTERNAL.invalid.:8080/file", []),
        (
            "http://internal.invalid.external.invalid/a",
            ["http://internal.invalid.external.invalid"],
        ),
        ("http://news.internal.invalid/a", ["http://news.internal.invalid"]),
        ("http://mapped.internal.invalid/a", []),
        ('<img src="http://cdn.invalid/a?x=1&amp;y=2">', ["http://cdn.invalid"]),
        (r'{"image":"http:\/\/cdn.invalid\/a"}', ["http://cdn.invalid"]),
        ('a:1:{s:1:"a";s:20:"http://cdn.invalid/a";}', ["http://cdn.invalid"]),
        ("<script src=http://cdn.invalid/a></script>", ["http://cdn.invalid"]),
        ("http://user:secret@cdn.invalid/private?token=abc#data", ["http://cdn.invalid"]),
        ("http://[2001:db8::1]:81/image", ["http://[2001:db8::1]:81"]),
        ("http:///path http://bad_host/a http://host.invalid:bad http://[broken]", []),
        ("http://[::1]suffix http://bad.example[::1] http://outside.invalid:70000", []),
        ("//cdn.invalid/a xhttp://cdn.invalid/a", []),
    ],
)
def test_extraction(value: str, shown: list[str]) -> None:
    hosts = {"internal.invalid", "mapped.internal.invalid"}
    assert [match.display for match in external_http_urls(value, hosts)] == shown


class Source:
    def __init__(self, rows: tuple[HttpScanRow, ...], fail: bool = False) -> None:
        self.rows = rows
        self.calls = 0
        self.fail = fail

    def scan(
        self, installation: InstallationConfig, resolution: dict[str, str]
    ) -> tuple[set[str], Iterable[HttpScanRow]]:
        self.calls += 1

        def read() -> Iterable[HttpScanRow]:
            yield from self.rows
            if self.fail:
                raise OSError("token=never-in-summary")

        return set(), read()


def run_report(
    root: Path,
    source: Source,
    *,
    dry_run: bool = False,
    fail_at: str | None = None,
) -> tuple[RunStatus, dict[str, object]]:
    settings = config().model_copy(update={"state_directory": root})
    app = ModernizerService(
        settings,
        FakeProbe([health(HealthStatus.HEALTHY)]),
        JsonStateStore(root),
        FakeFileSystem(),
        FakeClock(),
        FakeIds(),
        FakeOperations(fail_at=fail_at),
        external_http=ExternalHttpReports(settings, source),
    )
    report = app.execute(Operation.UPDATE, "parent", dry_run=dry_run)
    result = report.external_http_reports[0]
    return report.status, vars(result)


def test_report_groups_repeats_and_protects_source_data(tmp_path: Path) -> None:
    private = "http://person:secret@cdn.invalid/private?token=hello#profile"
    source = Source(
        (
            HttpScanRow(1, "wp_posts", 145, "post_content", "posts", f"{private} {private}"),
            HttpScanRow(1, "wp_postmeta", 823, "meta_value", "postmeta", private),
            HttpScanRow(7, "wp_7_posts", 456, "post_content", "posts", "http://cdn.invalid/other"),
        )
    )
    original = source.rows
    with patch.object(socket, "create_connection", side_effect=AssertionError("unexpected I/O")):
        status, result = run_report(tmp_path, source)

    assert status is RunStatus.EXECUTED
    assert result["status"] == "completed"
    assert source.rows == original
    path = Path(str(result["path"]))
    assert path.stat().st_mode & 0o777 == 0o600
    raw = path.read_text()
    assert all(word not in raw for word in ("person", "secret", "private", "token", "profile"))
    report = json.loads(raw)
    assert report["installation"] == "parent"
    assert report["summary"] == {"unique_urls": 2, "occurrences": 4}
    assert result["occurrences"] == 4
    assert report["version"] == 2
    assert report["locations"][0]["spans"] == [
        [0, len(private)],
        [len(private) + 1, 2 * len(private) + 1],
    ]
    assert [
        (row["site_id"], row["record_id"], row["url"], row["url_id"], row["occurrences"])
        for row in report["locations"]
    ] == [
        (1, 145, "http://cdn.invalid", 1, 2),
        (1, 823, "http://cdn.invalid", 1, 1),
        (7, 456, "http://cdn.invalid", 2, 1),
    ]


def test_empty_scan_succeeds(tmp_path: Path) -> None:
    status, result = run_report(tmp_path, Source(()))
    assert status is RunStatus.EXECUTED
    assert result["status"] == "completed"
    report = json.loads(Path(str(result["path"])).read_text())
    assert report["summary"] == {"unique_urls": 0, "occurrences": 0}
    assert report["locations"] == []


def test_report_failure_keeps_pipeline_success_and_removes_partial_artifact(tmp_path: Path) -> None:
    row = HttpScanRow(1, "wp_posts", 5, "post_content", "posts", "http://cdn.invalid/a")
    status, result = run_report(tmp_path, Source((row,), fail=True))
    assert status is RunStatus.EXECUTED
    assert result["status"] == "failed"
    assert result["reason"] == "scan_or_report_write/OSError"
    directory = tmp_path / "parent" / "runs" / "run-1"
    assert {path.name for path in directory.iterdir()} == {
        "manifest.json",
        "checkpoints",
        "snapshots",
        "logs",
        "external-http-links-parent.status.json",
    }
    durable = json.loads((directory / "external-http-links-parent.status.json").read_text())
    assert durable == result


@pytest.mark.parametrize(("dry_run", "failure"), [(True, None), (False, "core_update")])
def test_skip_report_for_dry_run_and_failed_pipeline(
    tmp_path: Path, dry_run: bool, failure: str | None
) -> None:
    source = Source(())
    status, result = run_report(tmp_path, source, dry_run=dry_run, fail_at=failure)
    assert status is (RunStatus.PLANNED if dry_run else RunStatus.UPDATE_FAILED_PRESERVED)
    assert result["status"] == "skipped"
    assert result["reason"] == ("dry_run" if dry_run else "run_incomplete")
    assert source.calls == 0
    paths = list(tmp_path.rglob("external-http-links-*.json"))
    if dry_run:
        assert paths == []
    else:
        assert len(paths) == 1 and paths[0].name.endswith(".status.json")


class Secrets:
    def get(self, reference: str) -> str:
        return "fixture-" + reference


def test_mysql_reader_paginates_and_scans_only_known_base_tables() -> None:
    settings = config()
    external = "http://cdn.invalid/file"
    encoded = external.encode().hex()
    batches = [FakeCommandResult(stdout="".join(f"{n}\t{encoded}\tpost\n" for n in range(1, 101)))]
    runner = FakeCommandRunner([*batches, FakeCommandResult(stdout=f"101\t{encoded}\tpost\n")])
    mysql = MySQLAdapter(settings.databases, Secrets(), runner)
    rows = list(
        mysql.scan_external_http(
            "db",
            "wordpress",
            "wp_",
            {"wp_posts", "wp_options", "wp_unknown", "wp_7_posts", "wp_7_options", "wp_blogmeta"},
            [1, 7],
            multisite=True,
        )
    )
    assert [row.record_id for row in rows] == list(range(1, 102))
    assert all(row.site_id == 1 and row.value == external for row in rows)
    queries = [argv[-1] for argv in runner.calls]
    assert all(argv[0] == "mysql" for argv in runner.calls)
    assert all(query.startswith("SELECT ") and query.endswith("LIMIT 100") for query in queries)
    assert "WHERE ID>100" in queries[1]
    assert any("FROM `wp_7_posts`" in query for query in queries)
    assert any("FROM `wp_blogmeta`" in query for query in queries)
    assert not any("wp_unknown" in query or external in query for query in queries)


def test_multisite_excludes_mapped_and_original_hosts(tmp_path: Path) -> None:
    settings = config().model_copy(update={"allowed_app_roots": [tmp_path]})
    path = tmp_path / "current.invalid" / "wp-test" / "htdocs"
    path.mkdir(parents=True)
    contents = """<?php
define('DB_NAME', 'test_wp');
define('DB_HOST', 'db.example.invalid');
define('DB_USER', 'wp');
define('DB_PASSWORD', 'fixture');
$table_prefix = 'wp_';
define('MULTISITE', true);
define('SUBDOMAIN_INSTALL', true);
define('DOMAIN_CURRENT_SITE', 'configured.invalid');
define('PATH_CURRENT_SITE', '/');
define('SITE_ID_CURRENT_SITE', 1);
define('BLOG_ID_CURRENT_SITE', 1);
"""
    wp_config = path / "wp-config.php"
    wp_config.write_text(contents)
    installation = settings.installations["parent"].model_copy(
        update={
            "source_path": tmp_path / "original.invalid" / "wp-main" / "htdocs",
            "destination_path": path,
        }
    )

    def options(home: str, siteurl: str) -> str:
        return f"home\t{home.encode().hex()}\nsiteurl\t{siteurl.encode().hex()}\n"

    runner = FakeCommandRunner(
        [
            FakeCommandResult(
                stdout="".join(
                    f"{name}\tBASE TABLE\n"
                    for name in (
                        "wp_site",
                        "wp_blogs",
                        "wp_options",
                        "wp_posts",
                        "wp_7_options",
                        "wp_7_posts",
                    )
                )
            ),
            FakeCommandResult(stdout=f"1\t{b'network.invalid'.hex()}\t2f\n"),
            FakeCommandResult(
                stdout=(
                    f"1\t1\t{b'network.invalid'.hex()}\t2f\n7\t1\t{b'mapped.invalid'.hex()}\t2f\n"
                )
            ),
            FakeCommandResult(stdout=options("https://home.invalid", "https://network.invalid")),
            FakeCommandResult(stdout=options("https://mapped.invalid", "https://alias.invalid")),
        ]
    )
    source = LocalExternalHttpSource(settings, MySQLAdapter(settings.databases, Secrets(), runner))
    hosts, rows = source.scan(
        installation,
        {
            "source_url": "http://previous.invalid/app",
            "external_http_previous_host": "old-local-alias.invalid",
        },
    )
    assert hosts == {
        "original.invalid",
        "current.invalid",
        "configured.invalid",
        "network.invalid",
        "home.invalid",
        "mapped.invalid",
        "alias.invalid",
        "previous.invalid",
        "old-local-alias.invalid",
    }
    assert list(rows) == []
    before = len(runner.calls)
    with pytest.raises(UnsafeOperationError):
        source.scan(
            installation,
            {
                "source_database": "test_wp",
                "source_database_host": "db.example.invalid",
                "source_database_port": "3306",
            },
        )
    wp_config.write_text(contents.replace("db.example.invalid", "production.invalid"))
    with pytest.raises(UnsafeOperationError):
        source.scan(installation, {})
    assert len(runner.calls) == before


@pytest.mark.parametrize(
    ("stored", "literal_spans"),
    [
        (
            '<img srcset="http://cdn.invalid/a,http://cdn.invalid/b.!">',
            ["http://cdn.invalid/a", "http://cdn.invalid/b.!"],
        ),
        (
            r'{"picture":"\u0068ttp:\/\/cdn.invalid\/private?key=x"}',
            [r"\u0068ttp:\/\/cdn.invalid\/private?key=x"],
        ),
        (
            'São Paulo <img src="http://cdn.invalid/a(x)?x=1&amp;y=2">',
            ["http://cdn.invalid/a(x)?x=1&amp;y=2"],
        ),
        (
            'a:1:{s:1:"a";s:20:"http://cdn.invalid/a";}',
            ["http://cdn.invalid/a"],
        ),
        (r"http://name\@external.invalid/x", []),
    ],
)
def test_offsets_reference_original_text(stored: str, literal_spans: list[str]) -> None:
    matches = external_http_urls(stored, set())
    assert [stored[match.start : match.end] for match in matches] == literal_spans


def test_resume_report_is_independent_of_prior_artifact(tmp_path: Path) -> None:
    settings = config().model_copy(update={"state_directory": tmp_path})
    state = JsonStateStore(tmp_path)
    probe = FakeProbe([health(HealthStatus.HEALTHY)])
    source = Source(
        (
            HttpScanRow(
                1,
                "wp_posts",
                20,
                "post_content",
                "page",
                "http://cdn.invalid/one http://cdn.invalid/two",
            ),
        )
    )
    reports = ExternalHttpReports(settings, source)
    fs = FakeFileSystem()
    clock = FakeClock()

    class ResumeIds(FakeIds):
        def new(self) -> str:
            return "run-resumed"

    interrupted = ModernizerService(
        settings,
        probe,
        state,
        fs,
        clock,
        FakeIds(),
        FakeOperations(fail_at="core_update"),
        external_http=reports,
    )
    first = interrupted.execute(Operation.UPDATE, "parent", dry_run=False)
    assert first.status is RunStatus.UPDATE_FAILED_PRESERVED
    assert source.calls == 0
    original_dir = tmp_path / "parent" / "runs" / first.run_id
    stale = original_dir / "external-http-links-parent.json"
    stale.write_text('{"incomplete":')
    original_status = stale.with_suffix(".status.json").read_bytes()
    resumed_app = ModernizerService(
        settings,
        probe,
        state,
        fs,
        clock,
        ResumeIds(),
        FakeOperations(),
        external_http=reports,
    )
    resumed = resumed_app.resume("parent", first.run_id, dry_run=False)
    assert resumed.status is RunStatus.EXECUTED
    assert resumed.resumed_from_run_id == first.run_id
    assert source.calls == 1
    result = resumed.external_http_reports[0]
    assert result.path is not None
    output = Path(result.path)
    assert output.parent.name == "run-resumed"
    assert json.loads(output.with_suffix(".status.json").read_text()) == vars(result)
    assert stale.read_text() == '{"incomplete":'
    assert stale.with_suffix(".status.json").read_bytes() == original_status
    assert state.load_manifest("parent", resumed.run_id).status is RunStatus.EXECUTED

    source.fail = True
    published = output.read_bytes()
    retried = reports.collect(resumed)[0]
    assert retried.status == "failed" and retried.path is None
    assert json.loads(output.with_suffix(".status.json").read_text()) == vars(retried)
    assert output.read_bytes() == published

    output.write_text('{"partial":')
    source.fail = False
    rebuilt = reports.collect(resumed)[0]
    assert rebuilt.status == "completed"
    assert output.read_bytes() == published
    assert json.loads(output.with_suffix(".status.json").read_text()) == vars(rebuilt)


def test_large_mysql_value_is_fetched_individually() -> None:
    external = "http://cdn.invalid/" + 70_000 * "a"
    runner = FakeCommandRunner(
        [
            FakeCommandResult(stdout="5\tNULL\tpage\n"),
            FakeCommandResult(stdout=external.encode().hex() + "\n"),
        ]
    )
    mysql = MySQLAdapter(config().databases, Secrets(), runner, isolated_query_defaults=True)
    rows = mysql.scan_external_http(
        "db", "wordpress", "wp_", {"wp_posts", "wp_options"}, [1], multisite=False
    )
    first = next(rows)
    assert (first.record_id, first.value) == (5, external)
    assert "OCTET_LENGTH" in runner.calls[0][-1]
    assert runner.calls[1][-1].endswith("WHERE ID=5")
    assert all("--protocol=TCP" in argv for argv in runner.calls)
