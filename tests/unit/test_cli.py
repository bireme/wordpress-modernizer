import importlib
import json
from pathlib import Path

import yaml
from click.testing import CliRunner

from wp_modernizer.cli.main import cli
from wp_modernizer.cli.output import TerminalProgressReporter, emit_plan, emit_run_summary
from wp_modernizer.domain.enums import Capability, HealthStatus, Operation, RunStatus, StepStatus
from wp_modernizer.domain.models import RunManifest, StepResult


def write_config(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "state_directory": str(tmp_path / "state"),
                "allowed_app_roots": ["/home/apps"],
                "servers": {
                    "source": {
                        "host": "source.example.invalid",
                        "environment": "production",
                        "username_secret": "USER",
                    }
                },
                "databases": {
                    "db": {
                        "host": "db.example.invalid",
                        "username_secret": "DB_USER",
                        "password_secret": "DB_PASSWORD",
                    }
                },
                "installations": {
                    "site": {
                        "source_server": "source",
                        "source_environment": "production",
                        "source_path": "/home/apps/example.org/wp-main/htdocs",
                        "destination_path": "/home/apps/example.org/wp-test/htdocs",
                        "destination_environment": "test",
                        "allowed_database_endpoints": ["db"],
                    }
                },
            }
        )
    )
    return path


def test_plan_json_is_read_only_and_machine_readable(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    result = CliRunner().invoke(cli, ["--config", str(config), "plan", "site", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["destination_environment"] == "test"
    assert payload["pending_operations"][0]["operation_type"] == "SEARCH_REPLACE"


def test_command_with_missing_dependency_is_blocked_before_run(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    empty_path = tmp_path / "empty-bin"
    empty_path.mkdir()
    result = CliRunner().invoke(
        cli,
        ["--config", str(config), "pipeline", "site", "--dry-run", "--json"],
        env={"PATH": str(empty_path)},
    )
    assert result.exit_code != 0
    assert "MYSQL_AVAILABLE" in result.output
    assert "PHP_AVAILABLE" in result.output
    assert "WPCLI_AVAILABLE" in result.output
    logs = list((tmp_path / "state" / "logs").glob("*.log"))
    assert len(logs) == 1
    assert '"event": "run_failed"' in logs[0].read_text()


def test_unknown_installation_is_operational_error(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    result = CliRunner().invoke(cli, ["--config", str(config), "plan", "missing"])
    assert result.exit_code != 0
    assert "Instalação desconhecida" in result.output


def test_mutable_command_rejects_unusable_state_directory_before_dependencies(
    tmp_path: Path,
) -> None:
    config = write_config(tmp_path)
    (tmp_path / "state").write_text("not a directory")

    result = CliRunner().invoke(cli, ["--config", str(config), "update", "site"])

    assert result.exit_code != 0
    assert "state_directory não está acessível" in result.output


class FakeCliService:
    def __init__(self, *, dry_run: bool = False, fail: bool = False) -> None:
        self.dry_run = dry_run
        self.fail = fail

    def diagnose(self, installation_id: str):
        return {
            "installation": installation_id,
            "path": "/home/apps/example.org/wp-test/htdocs",
            "capabilities": [
                {
                    "capability": capability,
                    "available": available,
                    "detail": "very long technical detail that belongs only in the log",
                }
                for capability, available in (
                    (Capability.PHP_AVAILABLE, True),
                    (Capability.WPCLI_AVAILABLE, True),
                    (Capability.DATABASE_AVAILABLE, True),
                    (Capability.WP_CORE_DETECTED, True),
                    (Capability.WPCLI_FULL_BOOTSTRAP, True),
                )
            ],
            "health": HealthStatus.HEALTHY.value,
            "fatal_errors": (),
        }

    def execute(self, operation, installation_id, *, reporter, **kwargs):
        current = RunManifest(
            "run-1",
            installation_id,
            operation,
            RunStatus.RUNNING,
            "now",
            kwargs["dry_run"],
        )
        reporter.run_started(current, 2)
        statuses = (
            (StepStatus.VALIDATED, StepStatus.PLANNED)
            if current.dry_run
            else (StepStatus.EXECUTED, StepStatus.FAILED if self.fail else StepStatus.EXECUTED)
        )
        for index, (name, status) in enumerate(
            zip(("preflight", "core_update"), statuses, strict=True), 1
        ):
            reporter.step_started(name, index, 2)
            result = StepResult(name, status, status is StepStatus.EXECUTED, "short reason")
            current.steps.append(result)
            reporter.step_finished(result, index, 2)
            if status is StepStatus.FAILED:
                current.status = RunStatus.UPDATE_FAILED_PRESERVED
                current.failed_step = name
                reporter.run_failed(current, result.message)
                return current
        current.status = RunStatus.PLANNED if current.dry_run else RunStatus.EXECUTED
        current.health_after = HealthStatus.HEALTHY
        reporter.run_finished(current)
        return current


def invoke_with_service(tmp_path: Path, monkeypatch, service, arguments):
    cli_main = importlib.import_module("wp_modernizer.cli.main")
    monkeypatch.setattr(cli_main, "build_service", lambda config: service)
    return CliRunner().invoke(cli, ["--config", str(write_config(tmp_path)), *arguments])


def test_diagnose_human_is_short_and_log_has_full_details(tmp_path: Path, monkeypatch) -> None:
    result = invoke_with_service(tmp_path, monkeypatch, FakeCliService(), ["diagnose", "site"])
    assert result.exit_code == 0, result.output
    assert "✓ PHP available" in result.output
    assert "Health: HEALTHY" in result.output
    assert "very long technical detail" not in result.output
    assert "Log:" in result.output
    log = next((tmp_path / "state" / "logs").glob("*.log"))
    assert "very long technical detail" in log.read_text()


def test_diagnose_json_has_no_human_progress(tmp_path: Path, monkeypatch) -> None:
    result = invoke_with_service(
        tmp_path, monkeypatch, FakeCliService(), ["diagnose", "site", "--json"]
    )
    payload = json.loads(result.output)
    assert payload["health"] == "HEALTHY"
    assert "log_path" in payload


def test_pipeline_human_shows_progress_without_manifest_dump(tmp_path: Path, monkeypatch) -> None:
    result = invoke_with_service(tmp_path, monkeypatch, FakeCliService(), ["pipeline", "site"])
    assert result.exit_code == 0, result.output
    assert "[1/2] Checking destination" in result.output
    assert "[2/2] Updating WordPress core" in result.output
    assert "Pipeline completed successfully." in result.output
    assert "migration_plan" not in result.output
    assert "Log:" in result.output


def test_pipeline_dry_run_distinguishes_validated_and_planned(tmp_path: Path, monkeypatch) -> None:
    result = invoke_with_service(
        tmp_path, monkeypatch, FakeCliService(dry_run=True), ["pipeline", "site", "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert "VALIDATED" in result.output
    assert "PLANNED" in result.output
    assert "2 steps: 1 validated, 1 planned, 0 failed." in result.output


def test_pipeline_failure_is_short_and_preserved(tmp_path: Path, monkeypatch) -> None:
    result = invoke_with_service(
        tmp_path, monkeypatch, FakeCliService(fail=True), ["pipeline", "site"]
    )
    assert result.exit_code == 2
    assert "FAILED" in result.output
    assert "State preserved for recovery." in result.output
    assert "Reason: short reason" in result.output


def test_pipeline_json_contains_only_valid_json(tmp_path: Path, monkeypatch) -> None:
    result = invoke_with_service(
        tmp_path, monkeypatch, FakeCliService(), ["pipeline", "site", "--json"]
    )
    payload = json.loads(result.output)
    assert payload["run_id"] == "run-1"
    assert "log_path" in payload


def test_plan_human_output_distinguishes_migration_from_modernization(
    capsys,
) -> None:
    emit_plan(
        {
            "modernization": {
                "site": {
                    "modernization_class": "CURRENT",
                    "initial_wordpress": "7.2",
                    "policy_id": "wordpress-official-legacy-2026-09",
                    "policy_revision": 1,
                    "runtimes": [],
                    "initial_php": None,
                    "stages": [],
                    "reason_code": "TARGET_POLICY_CONFIGURATION_REQUIRED",
                    "manual_target_wordpress": None,
                }
            },
            "execution_ready": False,
            "execution_readiness": {
                "migrate": {
                    "status": "READY",
                    "reason_codes": [],
                },
                "update": {
                    "status": "BLOCKED",
                    "reason_codes": ["TARGET_POLICY_CONFIGURATION_REQUIRED"],
                },
                "pipeline": {
                    "status": "BLOCKED",
                    "reason_codes": ["TARGET_POLICY_CONFIGURATION_REQUIRED"],
                },
            },
            "provisioning_suggestions": [],
        }
    )

    output = capsys.readouterr().out

    assert "Modernization blocked: TARGET_POLICY_CONFIGURATION_REQUIRED" in output
    assert "Migration: READY" in output
    assert "Update: BLOCKED (TARGET_POLICY_CONFIGURATION_REQUIRED)" in output
    assert "Pipeline: BLOCKED (TARGET_POLICY_CONFIGURATION_REQUIRED)" in output


def test_plan_human_output_supports_legacy_readiness_payload(capsys) -> None:
    emit_plan(
        {
            "modernization": {},
            "execution_ready": False,
            "provisioning_suggestions": [],
        }
    )

    output = capsys.readouterr().out

    assert "Execution readiness: BLOCKED" in output


def _preserved_manifest() -> RunManifest:
    current = RunManifest(
        "run-1", "site", Operation.UPDATE, RunStatus.UPDATE_FAILED_PRESERVED, "now", False
    )
    current.failed_step = "wordpress_checkpoint_6.8"
    current.steps.append(
        StepResult(
            "wordpress_checkpoint_6.8",
            StepStatus.FAILED,
            True,
            "Regressão de saúde após a etapa: HEALTHY → WPCLI_PARTIAL; a operação foi "
            "concluída, mas a validação posterior falhou\nResultado da operação: ok",
        )
    )
    current.fatal_errors = ["PHP Fatal error: DB_PASSWORD=secret-value in plugin.php"]
    return current


def test_preserved_run_summary_shows_cause_and_redacted_fatal(capsys) -> None:
    emit_run_summary(_preserved_manifest(), "/state/logs/run.log")

    output = capsys.readouterr().out
    assert "Reason: Regressão de saúde após a etapa: HEALTHY → WPCLI_PARTIAL" in output
    assert "Fatal: PHP Fatal error:" in output
    assert "secret-value" not in output


def test_tolerated_conflict_is_visible_in_progress_and_summary(capsys) -> None:
    reporter = TerminalProgressReporter("update")
    reporter.step_started("wordpress_checkpoint_6.8", 1, 2)
    reporter.step_finished(
        StepResult(
            "wordpress_checkpoint_6.8",
            StepStatus.EXECUTED,
            True,
            "ok",
            {"health_regression_tolerated": 1.0},
        ),
        1,
        2,
    )
    current = RunManifest("run-1", "site", Operation.UPDATE, RunStatus.EXECUTED, "now", False)
    current.health_after = HealthStatus.HEALTHY
    current.tolerated_health_regressions = [
        {
            "step": "wordpress_checkpoint_6.8",
            "installation_id": "site",
            "before": "HEALTHY",
            "after": "PLUGIN_OR_THEME_CONFLICT",
            "fatal": "",
        }
    ]
    emit_run_summary(current, "/state/logs/run.log")

    output = capsys.readouterr().out
    assert "OK (warning: plugin/theme conflict tolerated until final validation)" in output
    assert (
        "Resolved transient conflict: wordpress_checkpoint_6.8 (HEALTHY → PLUGIN_OR_THEME_CONFLICT)"
    ) in output
