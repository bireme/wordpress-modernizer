from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, Iterable, Set, cast

from wp_modernizer.application.ports import (
    CapabilityProbePort,
    Clock,
    FileSystem,
    RoutedCapabilityProbePort,
    StateStore,
)
from wp_modernizer.domain.enums import (
    Capability,
    HealthStatus,
    RunStatus,
    StepCapability,
    StepStatus,
)
from wp_modernizer.domain.errors import MissingCapabilityError, ResumeConsistencyError
from wp_modernizer.domain.models import CapabilityReport, RunManifest, StepResult

from .progress import NullProgressReporter, ProgressReporter
from .steps import OperationStep, Step

_HEALTH_RANK = {
    HealthStatus.HEALTHY: 6,
    HealthStatus.PLUGIN_OR_THEME_CONFLICT: 5,
    HealthStatus.WPCLI_PARTIAL: 4,
    HealthStatus.PRE_BOOTSTRAP_RECOVERY_REQUIRED: 3,
    HealthStatus.CORE_INCOMPLETE: 2,
    HealthStatus.DATABASE_UNAVAILABLE: 1,
    HealthStatus.PHP_CONFIG_ERROR: 1,
    HealthStatus.UNKNOWN: 0,
}


def _first_line(text: str) -> str:
    return next((line.strip() for line in text.splitlines() if line.strip()), "erro desconhecido")


class PipelineRunner:
    """Para na primeira falha ou regressão e preserva o estado resultante."""

    def __init__(
        self,
        probe: CapabilityProbePort,
        state: StateStore,
        filesystem: FileSystem,
        clock: Clock,
    ) -> None:
        self._probe = probe
        self._state = state
        self._filesystem = filesystem
        self._clock = clock

    def run(
        self,
        manifest: RunManifest,
        installation_path: Path,
        steps: Iterable[Step],
        context: Dict[str, Any],
        required_capabilities: Set[Capability] | None = None,
        reporter: ProgressReporter | None = None,
    ) -> RunManifest:
        progress = reporter or NullProgressReporter()
        ordered_steps = tuple(steps)
        total_steps = len(ordered_steps)
        progress.run_started(manifest, total_steps)
        requirements = required_capabilities
        initial_probe = self._step_probe(ordered_steps[0]) if ordered_steps else self._probe
        before = (
            initial_probe.probe(installation_path, requirements)
            if requirements is not None
            else initial_probe.probe(installation_path)
        )
        progress.capabilities_checked("before", before)
        missing_external = tuple(
            sorted(
                (capability for capability in requirements or set() if not before.has(capability)),
                key=lambda capability: capability.value,
            )
        )
        if missing_external:
            missing = ", ".join(capability.value for capability in missing_external)
            progress.run_failed(manifest, f"capabilities obrigatórias ausentes: {missing}")
            raise MissingCapabilityError(f"capabilities obrigatórias ausentes: {missing}")
        manifest.health_before = before.health
        self._record_diagnostics(manifest, before)
        manifest.status = RunStatus.RUNNING
        self._state.create_run(manifest)
        for index, step in enumerate(ordered_steps, start=1):
            progress.step_started(step.name, index, total_steps)
            try:
                result, requires_post_step_probe = self._execute_step(
                    manifest, step, context, before
                )
            except Exception as exc:
                # Existing progress consumers observe the failure while the run is still
                # active. Persist the fail-and-preserve state immediately afterwards.
                progress.run_failed(manifest, str(exc))
                result = StepResult(
                    step.name,
                    StepStatus.FAILED,
                    False,
                    str(exc),
                    installation_id=step.installation_id,
                )
                manifest.steps.append(result)
                manifest.failed_step = step.name
                manifest.status = RunStatus.UPDATE_FAILED_PRESERVED
                manifest.finished_at = self._clock.now_iso()
                manifest.filesystem_fingerprint = self._filesystem.fingerprint(installation_path)
                self._state.save_manifest(manifest)
                raise
            manifest.steps.append(result)
            if not requires_post_step_probe:
                progress.step_finished(result, index, total_steps)
                continue
            # This post-step probe is also the final validation when ``step`` is the
            # last executable step.  Keep it here instead of representing that same
            # probe as a separate, no-op health-check step in plans and manifests.
            active_probe = self._step_probe(step)
            node = context.get("installations", {}).get(step.installation_id)
            probe_path = node.effective_destination_path if node is not None else installation_path
            # A just-copied wp-config may still reference PRODUCTION. Never bootstrap it
            # until the test database configuration has been written.
            # A successful no-op backup of an absent destination must not
            # bootstrap WordPress before copy_files creates that installation.
            # Failed backups and backups of existing destinations retain their checks.
            absent_destination_backup = (
                step.name == "backup_existing_test"
                and result.status is StepStatus.EXECUTED
                and not result.changed
                and result.metrics.get("destination_absent") == 1
            )
            probe_requirements = (
                set()
                if absent_destination_backup
                or step.name
                in {
                    "copy_files",
                    "snapshot_source_database",
                    "copy_database",
                    "write_test_db_config",
                    "plan_multisite_domain",
                }
                else requirements
            )
            try:
                after = (
                    active_probe.probe(probe_path, probe_requirements)
                    if probe_requirements is not None
                    else active_probe.probe(probe_path)
                )
            except Exception as exc:
                after = before
                result = replace(
                    result,
                    status=StepStatus.FAILED,
                    message=(
                        "Checkpoint diagnostic failed; TEST preserved: "
                        f"{_first_line(f'{type(exc).__name__}: {exc}')}"
                    ),
                )
                manifest.steps[-1] = result
            if probe_requirements == set():
                after = before
            manifest.health_after = after.health
            self._record_diagnostics(manifest, after)
            progress.capabilities_checked("after_step", after)
            expected_status = StepStatus.VALIDATED if manifest.dry_run else StepStatus.EXECUTED
            result = self._evaluate_health(manifest, step, result, expected_status, before, after)
            if (
                result.status is not StepStatus.FAILED
                and index == total_steps
                and not manifest.dry_run
            ):
                result = self._final_health_gate(manifest, result, after)
            manifest.steps[-1] = result
            # The checkpoint is written only after the final status and message are known,
            # so terminal output, checkpoint and manifest describe the same outcome.
            self._state.save_checkpoint(manifest.installation_id, manifest.run_id, result, after)
            # Keep recovery data produced by the step durable before the next mutable step.
            # In particular, the widget reference snapshot must survive an interruption in
            # any subsequent WordPress update, not only a normally handled pipeline failure.
            self._state.save_manifest(manifest)
            if result.status is StepStatus.FAILED:
                manifest.failed_step = step.name
                manifest.status = RunStatus.UPDATE_FAILED_PRESERVED
                manifest.finished_at = self._clock.now_iso()
                manifest.filesystem_fingerprint = self._filesystem.fingerprint(installation_path)
                self._state.save_manifest(manifest)
                progress.step_finished(result, index, total_steps)
                progress.run_failed(manifest, result.message)
                return manifest
            manifest.last_successful_step = step.name
            progress.step_finished(result, index, total_steps)
            before = after
        if not manifest.dry_run:
            manifest.status = RunStatus.EXECUTED
        elif all(step.status is StepStatus.VALIDATED for step in manifest.steps):
            manifest.status = RunStatus.VALIDATED
        else:
            manifest.status = RunStatus.PLANNED
        manifest.finished_at = self._clock.now_iso()
        manifest.filesystem_fingerprint = self._filesystem.fingerprint(installation_path)
        self._state.save_manifest(manifest)
        progress.run_finished(manifest)
        return manifest

    def _step_probe(self, step: Step) -> CapabilityProbePort:
        if isinstance(step, OperationStep) and step.planned_step.php is not None:
            runtime = step.planned_step.php.runtime
            if runtime is not None:
                return cast(RoutedCapabilityProbePort, self._probe).with_runtime(runtime.binary)
        return self._probe

    @staticmethod
    def _execute_step(
        manifest: RunManifest,
        step: Step,
        context: Dict[str, Any],
        before: CapabilityReport,
    ) -> tuple[StepResult, bool]:
        missing_requirements = tuple(
            capability for capability in step.dry_run_requirements if not before.has(capability)
        )
        if manifest.dry_run and missing_requirements:
            missing = ", ".join(item.value for item in missing_requirements)
            return (
                StepResult(
                    step.name,
                    StepStatus.PLANNED,
                    False,
                    f"dry-run: validação indisponível; capacidades ausentes: {missing}",
                    installation_id=step.installation_id or manifest.installation_id,
                ),
                False,
            )
        if manifest.dry_run and step.capability is StepCapability.MUTABLE_WITHOUT_SAFE_DRY_RUN:
            return (
                StepResult(
                    step.name,
                    StepStatus.PLANNED,
                    False,
                    "dry-run: sem alteração",
                    installation_id=step.installation_id or manifest.installation_id,
                ),
                False,
            )
        if manifest.dry_run and step.capability is StepCapability.MUTABLE_WITH_NATIVE_DRY_RUN:
            result = step.validate(context)
            if result.changed or result.status is StepStatus.EXECUTED:
                raise RuntimeError(
                    f"Validação nativa {step.name} declarou execução ou mutação em dry-run"
                )
        else:
            result = step.execute(context)
            if manifest.dry_run and result.status is StepStatus.EXECUTED:
                if result.changed:
                    raise RuntimeError(
                        f"Etapa somente leitura {step.name} declarou mutação em dry-run"
                    )
                result = replace(result, status=StepStatus.VALIDATED)
        if result.installation_id is None:
            result = replace(
                result, installation_id=step.installation_id or manifest.installation_id
            )
        return result, True

    def assert_resume_consistent(self, manifest: RunManifest, installation_path: Path) -> None:
        current = self._filesystem.fingerprint(installation_path)
        if manifest.filesystem_fingerprint and current != manifest.filesystem_fingerprint:
            raise ResumeConsistencyError(
                "Intervenção manual detectada; inspecione as diferenças antes de retomar"
            )

    @classmethod
    def _evaluate_health(
        cls,
        manifest: RunManifest,
        step: Step,
        result: StepResult,
        expected_status: StepStatus,
        before: CapabilityReport,
        after: CapabilityReport,
    ) -> StepResult:
        """Decide the step outcome after its post-step probe.

        A failed operation keeps its own message. A successful operation followed by a
        health regression is reported with the regression as the cause, never with the
        operation's success message alone. Regressions declared transient by the plan are
        recorded and must be resolved before the final step completes.
        """
        if result.status is not expected_status:
            return replace(result, status=StepStatus.FAILED)
        if not cls._regressed(before.health, after.health):
            return result
        fatal = after.fatal_errors[0] if after.fatal_errors else None
        transition = f"{before.health.value} → {after.health.value}"
        if after.health in step.allowed_health_regressions:
            if after.health is not HealthStatus.PLUGIN_OR_THEME_CONFLICT:
                # Other planned transient states (e.g. right after copy_files) keep their
                # established semantics and are not subject to the final health gate.
                return result
            manifest.tolerated_health_regressions.append(
                {
                    "step": step.name,
                    "installation_id": step.installation_id or manifest.installation_id,
                    "before": before.health.value,
                    "after": after.health.value,
                    "fatal": fatal or "",
                }
            )
            return replace(
                result,
                message=(
                    f"{result.message}\nAviso: regressão de saúde {transition} tolerada como "
                    "incompatibilidade transitória de plugin/tema; deve ser resolvida antes "
                    "da validação final"
                ),
                metrics={**result.metrics, "health_regression_tolerated": 1.0},
            )
        lines = [
            f"Regressão de saúde após a etapa: {transition}; a operação foi concluída, "
            "mas a validação posterior falhou"
        ]
        if fatal:
            lines.append(f"Fatal: {fatal}")
        lines.append(f"Resultado da operação: {result.message}")
        return replace(
            result,
            status=StepStatus.FAILED,
            message="\n".join(lines),
            metrics={**result.metrics, "health_regression": 1.0},
        )

    @classmethod
    def _final_health_gate(
        cls, manifest: RunManifest, result: StepResult, after: CapabilityReport
    ) -> StepResult:
        """Require tolerated transient regressions to be resolved by the end of the run."""
        if not manifest.tolerated_health_regressions:
            return result
        first = manifest.tolerated_health_regressions[0]
        baseline = HealthStatus(first["before"])
        if not cls._regressed(baseline, after.health):
            return result
        lines = [
            f"Validação final: a regressão de saúde tolerada em {first['step']} não foi "
            f"resolvida ({baseline.value} → {after.health.value})"
        ]
        fatal = after.fatal_errors[0] if after.fatal_errors else first.get("fatal")
        if fatal:
            lines.append(f"Fatal: {fatal}")
        lines.append(f"Resultado da operação: {result.message}")
        return replace(
            result,
            status=StepStatus.FAILED,
            message="\n".join(lines),
            metrics={**result.metrics, "unresolved_health_regression": 1.0},
        )

    @staticmethod
    def _regressed(before: HealthStatus, after: HealthStatus) -> bool:
        return _HEALTH_RANK[after] < _HEALTH_RANK[before]

    @staticmethod
    def _record_diagnostics(manifest: RunManifest, report: CapabilityReport) -> None:
        manifest.wpcli_full_bootstrap = report.has(Capability.WPCLI_FULL_BOOTSTRAP)
        manifest.wpcli_reduced_bootstrap = report.has(Capability.WPCLI_REDUCED_BOOTSTRAP)
        manifest.fatal_errors = list(report.fatal_errors)
