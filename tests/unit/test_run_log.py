import json
from pathlib import Path

from wp_modernizer.observability.logging import find_run_log


def _write_log(directory: Path, name: str, *events: dict) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    return path


def test_find_run_log_matches_run_started_event(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    _write_log(
        logs,
        "2026-12-10_140210_000001_pipeline_site.log",
        {"event": "capability_result"},
        {"event": "run_started", "run_id": "run-2"},
    )
    expected = _write_log(
        logs,
        "2026-12-09_090000_000001_pipeline_site.log",
        {"event": "run_started", "run_id": "run-1"},
    )
    _write_log(
        logs,
        "2026-12-11_090000_000001_pipeline_other.log",
        {"event": "run_started", "run_id": "run-1"},
    )

    assert find_run_log(tmp_path, "site", "run-1") == expected


def test_find_run_log_returns_none_when_absent(tmp_path: Path) -> None:
    assert find_run_log(tmp_path, "site", "run-1") is None
    _write_log(tmp_path / "logs", "x_pipeline_site.log", {"event": "run_started", "run_id": "z"})
    (tmp_path / "logs" / "y_pipeline_site.log").write_text("not json run_started\n")

    assert find_run_log(tmp_path, "site", "run-1") is None
