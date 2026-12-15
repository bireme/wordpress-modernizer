from copy import deepcopy
from pathlib import Path

import pytest

from tests.fakes.core import (
    FakeClock,
    FakeFileSystem,
    FakeOperations,
    FakeProbe,
    FakeStateStore,
    health,
)
from wp_modernizer.domain.enums import (
    HealthStatus,
    Operation,
    RunStatus,
    StepCapability,
    StepStatus,
)
from wp_modernizer.domain.errors import ResumeConsistencyError
from wp_modernizer.domain.models import CapabilityReport, PlannedStep, RunManifest, StepResult
from wp_modernizer.domain.widgets import WidgetOption, WidgetSnapshot
from wp_modernizer.pipeline.runner import PipelineRunner
from wp_modernizer.pipeline.steps import OperationStep, planned_update_step


def manifest(dry_run=False):
    return RunManifest("run", "site", Operation.UPDATE, RunStatus.RUNNING, "now", dry_run)


class RecordingReporter:
    def __init__(self) -> None:
        self.events = []

    def run_started(self, current, total_steps):
        self.events.append(("run_started", current.run_id, total_steps))

    def capabilities_checked(self, stage, report):
        self.events.append(("capabilities_checked", stage, report.health))

    def step_started(self, name, index, total):
        self.events.append(("step_started", name, index, total))

    def step_finished(self, result, index, total):
        self.events.append(("step_finished", result.name, result.status, index, total))

    def run_finished(self, current):
        self.events.append(("run_finished", current.status))

    def run_failed(self, current, reason):
        self.events.append(("run_failed", current.status, reason))


def test_successful_pipeline_checkpoints_every_step() -> None:
    state = FakeStateStore()
    operations = FakeOperations()
    probe = FakeProbe([health(HealthStatus.HEALTHY)])
    runner = PipelineRunner(probe, state, FakeFileSystem(), FakeClock())
    result = runner.run(
        manifest(),
        Path("/site"),
        [OperationStep("one", operations), OperationStep("two", operations)],
        {},
    )
    assert result.status is RunStatus.SUCCEEDED
    assert result.last_successful_step == "two"
    assert result.health_after is HealthStatus.HEALTHY
    assert state.checkpoints == ["one", "two"]
    # One initial probe plus one post-step probe. The latter probe is the final
    # validation; there is no synthetic final-health-check step.
    assert probe.calls == [Path("/site"), Path("/site"), Path("/site")]


def test_reporter_receives_ordered_pipeline_lifecycle() -> None:
    reporter = RecordingReporter()
    result = PipelineRunner(
        FakeProbe([health(HealthStatus.HEALTHY)]),
        FakeStateStore(),
        FakeFileSystem(),
        FakeClock(),
    ).run(
        manifest(),
        Path("/site"),
        [OperationStep("one", FakeOperations()), OperationStep("two", FakeOperations())],
        {},
        reporter=reporter,
    )

    lifecycle = [event[0] for event in reporter.events]
    assert lifecycle == [
        "run_started",
        "capabilities_checked",
        "step_started",
        "capabilities_checked",
        "step_finished",
        "step_started",
        "capabilities_checked",
        "step_finished",
        "run_finished",
    ]
    assert result.status is RunStatus.EXECUTED


def test_reporter_receives_failed_step_and_final_failure() -> None:
    reporter = RecordingReporter()
    PipelineRunner(
        FakeProbe([health(HealthStatus.HEALTHY)]),
        FakeStateStore(),
        FakeFileSystem(),
        FakeClock(),
    ).run(
        manifest(),
        Path("/site"),
        [OperationStep("broken", FakeOperations(fail_at="broken"))],
        {},
        reporter=reporter,
    )

    assert ("step_finished", "broken", StepStatus.FAILED, 1, 1) in reporter.events
    assert reporter.events[-1][0] == "run_failed"


def test_reporter_receives_failure_when_step_raises() -> None:
    class RaisingOperations(FakeOperations):
        def execute(self, step_name, context):
            raise RuntimeError("external command exploded")

    reporter = RecordingReporter()
    with pytest.raises(RuntimeError, match="external command exploded"):
        PipelineRunner(
            FakeProbe([health(HealthStatus.HEALTHY)]),
            FakeStateStore(),
            FakeFileSystem(),
            FakeClock(),
        ).run(
            manifest(),
            Path("/site"),
            [OperationStep("broken", RaisingOperations())],
            {},
            reporter=reporter,
        )

    assert reporter.events[-1] == (
        "run_failed",
        RunStatus.RUNNING,
        "external command exploded",
    )


def test_step_recovery_state_is_persisted_before_the_next_mutation() -> None:
    reference = WidgetSnapshot.from_options(
        [WidgetOption("wp_options", "sidebars_widgets", b"reference", "yes")]
    )

    class RecordingState(FakeStateStore):
        def __init__(self) -> None:
            super().__init__()
            self.saved: list[RunManifest] = []

        def save_manifest(self, current: RunManifest) -> None:
            self.saved.append(deepcopy(current))
            super().save_manifest(current)

    class SnapshotOperations(FakeOperations):
        def execute(self, step_name, context):
            if step_name == "snapshot":
                context["manifest"].widget_snapshot = reference
            return super().execute(step_name, context)

    state = RecordingState()
    current = manifest()
    operations = SnapshotOperations(fail_at="core_update")
    PipelineRunner(
        FakeProbe([health(HealthStatus.HEALTHY)]), state, FakeFileSystem(), FakeClock()
    ).run(
        current,
        Path("/site"),
        [OperationStep("snapshot", operations), OperationStep("core_update", operations)],
        {"manifest": current},
    )

    assert state.saved[0].widget_snapshot == reference
    assert [step.name for step in state.saved[0].steps] == ["snapshot"]


@pytest.mark.parametrize("failed", ["one", "two", "three"])
def test_failure_in_each_step_stops_and_preserves(failed: str) -> None:
    operations = FakeOperations(fail_at=failed)
    runner = PipelineRunner(
        FakeProbe([health(HealthStatus.HEALTHY)]), FakeStateStore(), FakeFileSystem(), FakeClock()
    )
    names = ["one", "two", "three"]
    result = runner.run(
        manifest(), Path("/site"), [OperationStep(name, operations) for name in names], {}
    )
    assert result.status is RunStatus.UPDATE_FAILED_PRESERVED
    assert result.failed_step == failed
    assert operations.calls == names[: names.index(failed) + 1]


def test_health_regression_stops_even_when_command_succeeds() -> None:
    probe = FakeProbe([health(HealthStatus.HEALTHY), health(HealthStatus.WPCLI_PARTIAL)])
    result = PipelineRunner(probe, FakeStateStore(), FakeFileSystem(), FakeClock()).run(
        manifest(), Path("/site"), [OperationStep("core", FakeOperations())], {}
    )
    assert result.failed_step == "core"
    assert result.health_before is HealthStatus.HEALTHY
    assert result.health_after is HealthStatus.WPCLI_PARTIAL


def test_dry_run_never_calls_mutable_adapter() -> None:
    operations = FakeOperations()
    result = PipelineRunner(
        FakeProbe([health(HealthStatus.HEALTHY)]), FakeStateStore(), FakeFileSystem(), FakeClock()
    ).run(manifest(True), Path("/site"), [OperationStep("core", operations)], {})
    assert operations.calls == []
    assert result.status is RunStatus.PLANNED
    assert result.steps[0].message.startswith("dry-run")


def test_dry_run_executes_read_only_step_as_validation() -> None:
    operations = FakeOperations()
    planned = PlannedStep(
        "inspect",
        False,
        True,
        "",
        "",
        "site",
        capability=StepCapability.READ_ONLY,
    )
    result = PipelineRunner(
        FakeProbe([health(HealthStatus.HEALTHY)]),
        FakeStateStore(),
        FakeFileSystem(),
        FakeClock(),
    ).run(manifest(True), Path("/site"), [OperationStep(planned, operations)], {})

    assert operations.calls == ["inspect"]
    assert result.steps[0].status is StepStatus.VALIDATED
    assert result.status is RunStatus.VALIDATED


def test_dry_run_uses_separate_native_validation_entrypoint() -> None:
    operations = FakeOperations()
    planned = PlannedStep(
        "native",
        True,
        True,
        "",
        "",
        "site",
        capability=StepCapability.MUTABLE_WITH_NATIVE_DRY_RUN,
    )
    result = PipelineRunner(
        FakeProbe([health(HealthStatus.HEALTHY)]),
        FakeStateStore(),
        FakeFileSystem(),
        FakeClock(),
    ).run(manifest(True), Path("/site"), [OperationStep(planned, operations)], {})

    assert operations.calls == []
    assert operations.validation_calls == ["native"]
    assert result.steps[0].status is StepStatus.VALIDATED


def test_dry_run_rejects_native_validation_that_claims_mutation() -> None:
    class UnsafeValidation(FakeOperations):
        def validate(self, step_name, context):
            return StepResult(step_name, StepStatus.VALIDATED, True, "unsafe")

    operations = UnsafeValidation()
    planned = PlannedStep(
        "native",
        True,
        True,
        "",
        "",
        "site",
        capability=StepCapability.MUTABLE_WITH_NATIVE_DRY_RUN,
    )

    with pytest.raises(RuntimeError, match="mutação em dry-run"):
        PipelineRunner(
            FakeProbe([health(HealthStatus.HEALTHY)]),
            FakeStateStore(),
            FakeFileSystem(),
            FakeClock(),
        ).run(manifest(True), Path("/site"), [OperationStep(planned, operations)], {})


def test_resume_detects_manual_intervention() -> None:
    filesystem = FakeFileSystem(fingerprint="changed")
    runner = PipelineRunner(
        FakeProbe([health(HealthStatus.HEALTHY)]), FakeStateStore(), filesystem, FakeClock()
    )
    old = manifest()
    old.filesystem_fingerprint = "before"
    with pytest.raises(ResumeConsistencyError, match="Intervenção manual"):
        runner.assert_resume_consistent(old, Path("/site"))


@pytest.mark.parametrize("absent", [True, False])
def test_backup_absent_destination_does_not_require_wordpress(absent) -> None:
    class BackupOperations(FakeOperations):
        def execute(self, step_name, context):
            return StepResult(
                step_name,
                StepStatus.EXECUTED,
                False,
                "backup result",
                {"destination_absent": 1} if absent else {},
            )

    probe = FakeProbe(
        [
            health(HealthStatus.HEALTHY),
            health(HealthStatus.PHP_CONFIG_ERROR),
        ]
    )
    result = PipelineRunner(probe, FakeStateStore(), FakeFileSystem(), FakeClock()).run(
        manifest(),
        Path("/site"),
        [OperationStep("backup_existing_test", BackupOperations())],
        {},
    )

    if absent:
        assert result.status is RunStatus.EXECUTED
        assert result.last_successful_step == "backup_existing_test"
    else:
        assert result.status is RunStatus.UPDATE_FAILED_PRESERVED
        assert result.failed_step == "backup_existing_test"


def test_absent_destination_marker_does_not_hide_backup_failure() -> None:
    class FailedBackupOperations(FakeOperations):
        def execute(self, step_name, context):
            return StepResult(
                step_name,
                StepStatus.FAILED,
                False,
                "backup failed",
                {"destination_absent": 1},
            )

    result = PipelineRunner(
        FakeProbe([health(HealthStatus.HEALTHY)]),
        FakeStateStore(),
        FakeFileSystem(),
        FakeClock(),
    ).run(
        manifest(),
        Path("/site"),
        [OperationStep("backup_existing_test", FailedBackupOperations())],
        {},
    )
    assert result.status is RunStatus.UPDATE_FAILED_PRESERVED
    assert result.failed_step == "backup_existing_test"


# --- Health regression semantics (#34) and transient extension conflicts (#32) ---

FATAL = "PHP Fatal error:  Too few arguments to function WP_Widget::__construct()"
CHECKPOINT = "wordpress_checkpoint_6.8"


def report(status: HealthStatus, *fatal: str) -> CapabilityReport:
    base = health(status)
    return CapabilityReport(base.results, status, fatal)


def update_step(name: str, operations: FakeOperations) -> OperationStep:
    return OperationStep(planned_update_step(name, "site"), operations)


class CheckpointRecordingState(FakeStateStore):
    def __init__(self) -> None:
        super().__init__()
        self.checkpoint_results: list[StepResult] = []

    def save_checkpoint(self, installation_id, run_id, step, report) -> None:
        self.checkpoint_results.append(step)
        super().save_checkpoint(installation_id, run_id, step, report)


def run_steps(probe_reports, steps, *, state=None, current=None):
    return PipelineRunner(
        FakeProbe(list(probe_reports)), state or FakeStateStore(), FakeFileSystem(), FakeClock()
    ).run(current or manifest(), Path("/site"), steps, {})


def test_health_regression_message_reports_the_regression_not_the_success() -> None:
    result = run_steps(
        [report(HealthStatus.HEALTHY), report(HealthStatus.WPCLI_PARTIAL, FATAL)],
        [OperationStep("core", FakeOperations())],
    )

    message = result.steps[-1].message
    first_line = message.splitlines()[0]
    assert result.status is RunStatus.UPDATE_FAILED_PRESERVED
    assert first_line.startswith("Regressão de saúde após a etapa: HEALTHY → WPCLI_PARTIAL")
    assert f"Fatal: {FATAL}" in message
    assert "Resultado da operação: core" in message
    assert result.steps[-1].metrics["health_regression"] == 1.0


def test_checkpoint_and_manifest_record_the_same_failed_outcome() -> None:
    state = CheckpointRecordingState()
    result = run_steps(
        [report(HealthStatus.HEALTHY), report(HealthStatus.WPCLI_PARTIAL, FATAL)],
        [OperationStep("core", FakeOperations())],
        state=state,
    )

    checkpoint = state.checkpoint_results[-1]
    assert checkpoint.status is StepStatus.FAILED
    assert checkpoint.message == result.steps[-1].message
    assert state.manifests[("site", "run")].steps[-1] == checkpoint


def test_operation_failure_keeps_its_own_message_even_with_regression() -> None:
    result = run_steps(
        [report(HealthStatus.HEALTHY), report(HealthStatus.WPCLI_PARTIAL, FATAL)],
        [OperationStep("core", FakeOperations(fail_at="core"))],
    )

    assert result.steps[-1].status is StepStatus.FAILED
    assert result.steps[-1].message == "core"


def test_probe_exception_message_includes_its_cause() -> None:
    class ExplodingProbe(FakeProbe):
        def probe(self, installation_path, required_capabilities=None):
            if self.calls:
                self.calls.append(installation_path)
                raise RuntimeError("wp-cli crashed\nstack trace")
            return super().probe(installation_path, required_capabilities)

    result = PipelineRunner(
        ExplodingProbe([report(HealthStatus.HEALTHY)]),
        FakeStateStore(),
        FakeFileSystem(),
        FakeClock(),
    ).run(manifest(), Path("/site"), [OperationStep("core", FakeOperations())], {})

    assert result.steps[-1].message == (
        "Checkpoint diagnostic failed; TEST preserved: RuntimeError: wp-cli crashed"
    )


@pytest.mark.parametrize(
    ("name", "tolerated"),
    [
        (CHECKPOINT, True),
        ("core_update", True),
        ("core_database_update", True),
        ("managed_plugin_refresh", False),
        ("third_party_plugin_update", False),
        ("widget_validation", False),
    ],
)
def test_only_core_updates_tolerate_extension_conflicts(name: str, tolerated: bool) -> None:
    expected = frozenset({HealthStatus.PLUGIN_OR_THEME_CONFLICT}) if tolerated else frozenset()
    assert planned_update_step(name, "site").allowed_health_regressions == expected


def test_transient_conflict_resolved_by_extension_updates_completes() -> None:
    operations = FakeOperations()
    result = run_steps(
        [
            report(HealthStatus.HEALTHY),
            report(HealthStatus.PLUGIN_OR_THEME_CONFLICT, FATAL),
            report(HealthStatus.HEALTHY),
        ],
        [update_step(CHECKPOINT, operations), update_step("managed_plugin_refresh", operations)],
    )

    assert result.status is RunStatus.EXECUTED
    assert result.health_after is HealthStatus.HEALTHY
    assert result.tolerated_health_regressions == [
        {
            "step": CHECKPOINT,
            "installation_id": "site",
            "before": "HEALTHY",
            "after": "PLUGIN_OR_THEME_CONFLICT",
            "fatal": FATAL,
        }
    ]
    checkpoint = result.steps[0]
    assert checkpoint.status is StepStatus.EXECUTED
    assert checkpoint.metrics["health_regression_tolerated"] == 1.0
    assert "tolerada" in checkpoint.message


def test_unresolved_transient_conflict_fails_final_validation() -> None:
    operations = FakeOperations()
    result = run_steps(
        [report(HealthStatus.HEALTHY), report(HealthStatus.PLUGIN_OR_THEME_CONFLICT, FATAL)],
        [
            update_step(CHECKPOINT, operations),
            update_step("third_party_plugin_update", operations),
            update_step("widget_validation", operations),
        ],
    )

    assert result.status is RunStatus.UPDATE_FAILED_PRESERVED
    assert result.failed_step == "widget_validation"
    message = result.steps[-1].message
    assert message.splitlines()[0] == (
        f"Validação final: a regressão de saúde tolerada em {CHECKPOINT} não foi resolvida "
        "(HEALTHY → PLUGIN_OR_THEME_CONFLICT)"
    )
    assert f"Fatal: {FATAL}" in message
    assert result.steps[-1].metrics["unresolved_health_regression"] == 1.0


def test_tolerated_conflict_on_the_last_step_fails_immediately() -> None:
    result = run_steps(
        [report(HealthStatus.HEALTHY), report(HealthStatus.PLUGIN_OR_THEME_CONFLICT)],
        [update_step(CHECKPOINT, FakeOperations())],
    )

    assert result.status is RunStatus.UPDATE_FAILED_PRESERVED
    assert result.failed_step == CHECKPOINT


@pytest.mark.parametrize(
    "critical",
    [
        HealthStatus.WPCLI_PARTIAL,
        HealthStatus.CORE_INCOMPLETE,
        HealthStatus.DATABASE_UNAVAILABLE,
        HealthStatus.PHP_CONFIG_ERROR,
    ],
)
def test_critical_regression_in_checkpoint_still_stops_immediately(
    critical: HealthStatus,
) -> None:
    operations = FakeOperations()
    result = run_steps(
        [report(HealthStatus.HEALTHY), report(critical)],
        [update_step(CHECKPOINT, operations), update_step("managed_plugin_refresh", operations)],
    )

    assert result.failed_step == CHECKPOINT
    assert operations.calls == [CHECKPOINT]
    assert result.tolerated_health_regressions == []


def test_further_degradation_after_tolerated_conflict_stops() -> None:
    operations = FakeOperations()
    result = run_steps(
        [
            report(HealthStatus.HEALTHY),
            report(HealthStatus.PLUGIN_OR_THEME_CONFLICT),
            report(HealthStatus.WPCLI_PARTIAL),
        ],
        [update_step(CHECKPOINT, operations), update_step("managed_plugin_refresh", operations)],
    )

    assert result.failed_step == "managed_plugin_refresh"
    assert result.steps[-1].message.startswith(
        "Regressão de saúde após a etapa: PLUGIN_OR_THEME_CONFLICT → WPCLI_PARTIAL"
    )


def test_site_already_degraded_before_the_run_keeps_previous_behaviour() -> None:
    operations = FakeOperations()
    result = run_steps(
        [report(HealthStatus.PLUGIN_OR_THEME_CONFLICT)],
        [update_step(CHECKPOINT, operations), update_step("widget_validation", operations)],
    )

    assert result.status is RunStatus.EXECUTED
    assert result.tolerated_health_regressions == []


def test_resumed_run_still_requires_tolerated_conflict_to_be_resolved() -> None:
    current = manifest()
    current.tolerated_health_regressions = [
        {
            "step": CHECKPOINT,
            "installation_id": "site",
            "before": "HEALTHY",
            "after": "PLUGIN_OR_THEME_CONFLICT",
            "fatal": FATAL,
        }
    ]
    result = run_steps(
        [report(HealthStatus.PLUGIN_OR_THEME_CONFLICT)],
        [update_step("widget_validation", FakeOperations())],
        current=current,
    )

    assert result.status is RunStatus.UPDATE_FAILED_PRESERVED
    assert result.steps[-1].message.startswith("Validação final:")
    assert f"Fatal: {FATAL}" in result.steps[-1].message


def test_other_planned_transient_states_keep_previous_semantics() -> None:
    planned = PlannedStep(
        name="copy_files",
        mutable=True,
        idempotent=True,
        completion_probe="probe",
        partial_recovery="repeat",
        installation_id="site",
        capability=StepCapability.MUTABLE_WITHOUT_SAFE_DRY_RUN,
        allowed_health_regressions=frozenset({HealthStatus.WPCLI_PARTIAL}),
    )
    result = run_steps(
        [report(HealthStatus.HEALTHY), report(HealthStatus.WPCLI_PARTIAL)],
        [OperationStep(planned, FakeOperations())],
    )

    assert result.status is RunStatus.EXECUTED
    assert result.steps[0].message == "copy_files"
    assert result.tolerated_health_regressions == []


def test_dry_run_never_records_tolerated_conflicts() -> None:
    result = run_steps(
        [report(HealthStatus.HEALTHY), report(HealthStatus.PLUGIN_OR_THEME_CONFLICT)],
        [update_step(CHECKPOINT, FakeOperations())],
        current=manifest(dry_run=True),
    )

    assert result.steps[0].status is StepStatus.PLANNED
    assert result.tolerated_health_regressions == []
