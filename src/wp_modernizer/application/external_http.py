"""Read-only reporting, independent of pipeline steps and checkpoints."""

from __future__ import annotations

import hmac
import json
import os
import tempfile
from contextlib import closing, contextmanager, suppress
from dataclasses import asdict
from pathlib import Path
from typing import IO, TYPE_CHECKING, Iterable, Iterator, Protocol
from urllib.parse import quote

from wp_modernizer.config.models import ApplicationConfig, InstallationConfig
from wp_modernizer.domain.enums import RunStatus
from wp_modernizer.domain.external_http import HttpReportResult, HttpScanRow, external_http_urls
from wp_modernizer.domain.models import RunManifest

if TYPE_CHECKING:
    import sqlite3


class ExternalHttpSource(Protocol):
    def scan(
        self, installation: InstallationConfig, resolution: dict[str, str]
    ) -> tuple[set[str], Iterable[HttpScanRow]]: ...


@contextmanager
def _atomic_output(path: Path) -> Iterator[IO[str]]:
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".external-http-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            yield stream.file
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


class ExternalHttpReports:
    def __init__(self, config: ApplicationConfig, source: ExternalHttpSource) -> None:
        self._config = config
        self._source = source

    def collect(self, manifest: RunManifest) -> list[HttpReportResult]:
        installations = dict.fromkeys(
            step.installation_id or manifest.installation_id for step in manifest.planned_steps
        )
        if manifest.dry_run:
            return [HttpReportResult(key, "skipped", reason="dry_run") for key in installations]

        directory = (
            self._config.state_directory / manifest.installation_id / "runs" / manifest.run_id
        )
        results = []
        for key in installations:
            filename = f"external-http-links-{quote(key, safe='')}"
            status_path = directory / f"{filename}.status.json"
            if manifest.status is RunStatus.EXECUTED:
                result = self._collect_installation(
                    key,
                    status_path,
                    directory / f"{filename}.json",
                    manifest.recovery_data.get(key, {}),
                )
            else:
                result = HttpReportResult(key, "skipped", reason="run_incomplete")
            try:
                self._record_status(status_path, result)
            except OSError as exc:
                result = HttpReportResult(
                    key, "failed", reason=f"status_write/{type(exc).__name__}"
                )
            results.append(result)
        return results

    @staticmethod
    def _record_status(path: Path, result: HttpReportResult) -> None:
        with _atomic_output(path) as stream:
            json.dump(asdict(result), stream)
            stream.write("\n")

    def _collect_installation(
        self, key: str, status_path: Path, path: Path, resolution: dict[str, str]
    ) -> HttpReportResult:
        phase = "status_start"
        try:
            self._record_status(status_path, HttpReportResult(key, "running"))
            phase = "target_inspection"
            hosts, rows = self._source.scan(self._config.installations[key], resolution)
            phase = "scan_or_report_write"
            import sqlite3

            with (
                tempfile.TemporaryDirectory(prefix="wp-modernizer-http-") as scratch,
                closing(sqlite3.connect(Path(scratch) / "index.sqlite")) as index,
                _atomic_output(path) as stream,
            ):
                unique, total = _write_report(stream, index, key, hosts, rows)
        except Exception as exc:
            # Neither raw query results nor exception messages are safe to publish.
            return HttpReportResult(key, "failed", reason=f"{phase}/{type(exc).__name__}")
        return HttpReportResult(key, "completed", str(path), unique, total)


def _write_report(
    stream: IO[str],
    index: sqlite3.Connection,
    key: str,
    hosts: set[str],
    rows: Iterable[HttpScanRow],
) -> tuple[int, int]:
    # The private, bounded-cache index stores only per-report keyed digests.
    index.execute("CREATE TABLE urls (id INTEGER PRIMARY KEY, digest BLOB NOT NULL UNIQUE)")
    digest_key = os.urandom(32)
    unique = total = 0
    stream.write('{"version": 2, "installation": ')
    json.dump(key, stream)
    stream.write(', "locations": [')
    for row in rows:
        spans: dict[tuple[int, str], list[tuple[int, int]]] = {}
        for match in external_http_urls(row.value, hosts):
            digest = hmac.digest(digest_key, match.original.encode("utf-8"), "sha256")
            existing = index.execute("SELECT id FROM urls WHERE digest = ?", (digest,)).fetchone()
            if existing is None:
                unique += 1
                index.execute("INSERT INTO urls VALUES (?, ?)", (unique, digest))
            url_id = unique if existing is None else int(existing[0])
            spans.setdefault((url_id, match.display), []).append((match.start, match.end))
        for (url_id, display), offsets in spans.items():
            stream.write(",\n" if total else "\n")
            location = asdict(row)
            del location["value"]
            json.dump(
                {
                    **location,
                    "url_id": url_id,
                    "url": display,
                    "occurrences": len(offsets),
                    "spans": offsets,
                },
                stream,
            )
            total += len(offsets)
    stream.write('\n], "summary": ')
    json.dump({"unique_urls": unique, "occurrences": total}, stream)
    stream.write("}\n")
    return unique, total
