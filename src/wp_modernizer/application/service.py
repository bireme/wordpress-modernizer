from __future__ import annotations

from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Dict, cast

from wp_modernizer.application.dependencies import required_capabilities
from wp_modernizer.application.external_http import ExternalHttpReports
from wp_modernizer.application.modernization import ModernizationPlanning
from wp_modernizer.application.ports import (
    CapabilityProbePort,
    Clock,
    FileSystem,
    IdGenerator,
    MutableOperations,
    StateStore,
)
from wp_modernizer.config.models import ApplicationConfig
from wp_modernizer.domain.enums import (
    Capability,
    Environment,
    ManagedPluginStatus,
    Operation,
    PendingOperationType,
    RunStatus,
    StepStatus,
)
from wp_modernizer.domain.errors import (
    ConfigurationError,
    MissingCapabilityError,
    ResumeConsistencyError,
    UnsafeOperationError,
)
from wp_modernizer.domain.models import (
    ManagedPlugin,
    ManagedPluginChange,
    ManagedPluginChanges,
    ManagedPluginResult,
    MigrationPlan,
    PendingOperation,
    PlannedStep,
    ResumeAssessment,
    RunManifest,
    RunStatusReport,
    RunSummary,
)
from wp_modernizer.domain.path_parser import InstallationPathParser
from wp_modernizer.domain.planning import MigrationPlanner
from wp_modernizer.pipeline.progress import ProgressReporter
from wp_modernizer.pipeline.runner import PipelineRunner
from wp_modernizer.pipeline.steps import OperationStep, modernization_steps, planned_update_steps


class ModernizerService:
    def __init__(
        self,
        config: ApplicationConfig,
        probe: CapabilityProbePort,
        state: StateStore,
        filesystem: FileSystem,
        clock: Clock,
        ids: IdGenerator,
        operations: MutableOperations,
        modernization: ModernizationPlanning | None = None,
        external_http: ExternalHttpReports | None = None,
    ) -> None:
        self._modernization = modernization
        self._external_http = external_http
        self.config = config
        self._probe = probe
        self._state = state
        self._filesystem = filesystem
        self._clock = clock
        self._ids = ids
        self._operations = operations
        self._parser = InstallationPathParser(config.allowed_app_roots)
        self._runner = PipelineRunner(probe, state, filesystem, clock)

    def diagnose(self, installation_id: str) -> Dict[str, Any]:
        item = self._installation(installation_id)
        report = self._probe.probe(item.effective_destination_path)
        return {
            "installation": installation_id,
            "path": str(item.effective_destination_path),
            "capabilities": [asdict(result) for result in report.results],
            "health": report.health.value,
            "fatal_errors": report.fatal_errors,
        }

    def inventory(self, installation_id: str) -> Dict[str, Any]:
        item = self._installation(installation_id)
        report = self.diagnose(installation_id)
        parsed = self._parser.parse(
            str(item.effective_destination_path), installation_id, Environment.TEST
        )
        unavailable = "indisponível: capacidade ausente"
        report.update(
            {
                "domain": parsed.domain,
                "instance_name": parsed.instance_name,
                "nested_path": str(parsed.relative_nested_path)
                if parsed.relative_nested_path
                else None,
                "multisite": any(
                    cap["capability"].value == "MULTISITE" and cap["available"]
                    for cap in report["capabilities"]
                ),
                "wordpress_version": unavailable,
                "php_version": unavailable,
                "wpcli_version": unavailable,
                "active_theme": unavailable,
                "plugins": unavailable,
                "managed_plugins": [plugin.slug for plugin in self.config.managed_plugins],
                "database_name": item.database_override or unavailable,
                "database_endpoint_id": item.allowed_database_endpoints,
                "site_url": unavailable,
                "widget_counts": unavailable,
            }
        )
        return report

    def plan(self, installation_id: str) -> Dict[str, Any]:
        plan = self._migration_plan(installation_id)
        payload = cast(Dict[str, Any], self._serializable(asdict(plan)))
        modernization_ready = bool(plan.modernization) and all(
            route.ready for route in plan.modernization.values()
        )

        modernization_reason_codes = sorted(
            {
                route.reason_code
                for route in plan.modernization.values()
                if route.reason_code is not None
            }
        )

        # Mantido por compatibilidade com consumidores existentes.
        # Representa se a modernização completa está pronta.
        payload["execution_ready"] = modernization_ready

        payload["execution_readiness"] = {
            Operation.MIGRATE.value: {
                "status": "READY",
                "reason_codes": [],
            },
            Operation.UPDATE.value: {
                "status": "READY" if modernization_ready else "BLOCKED",
                "reason_codes": ([] if modernization_ready else modernization_reason_codes),
            },
            Operation.PIPELINE.value: {
                "status": "READY" if modernization_ready else "BLOCKED",
                "reason_codes": ([] if modernization_ready else modernization_reason_codes),
            },
        }
        if self._modernization:
            missing = {
                (
                    selection.requirement.exact,
                    selection.requirement.minimum,
                    selection.requirement.maximum,
                    selection.requirement.current,
                    selection.runtime.binary if selection.runtime else None,
                ): selection
                for route in plan.modernization.values()
                for selection in (
                    *((route.initial_php,) if route.initial_php is not None else ()),
                    *(stage.php for stage in route.stages),
                )
                if not selection.satisfies_requirement
            }
            payload["missing_php_runtimes"] = self._serializable(
                [asdict(selection) for selection in missing.values()]
            )
            payload["provisioning_suggestions"] = self._serializable(
                [
                    asdict(self._modernization.advice.suggest(selection))
                    for selection in missing.values()
                ]
            )
        return payload

    def _migration_plan(self, installation_id: str, *, local: bool = False) -> MigrationPlan:
        item = self._installation(installation_id)
        installations = []
        for key, candidate in self.config.installations.items():
            try:
                parsed = self._parser.parse(
                    str(candidate.effective_destination_path), key, Environment.TEST
                )
            except UnsafeOperationError:
                continue
            if (
                candidate.effective_destination_path == item.effective_destination_path
                or item.effective_destination_path in candidate.effective_destination_path.parents
            ):
                installations.append(parsed)
        source = self._parser.parse_source(
            str(item.source_path), installation_id, item.source_environment
        )
        pending = (
            PendingOperation(
                PendingOperationType.SEARCH_REPLACE,
                {
                    "test_url": str(item.test_url) if item.test_url is not None else "",
                    "source_domain": source.domain,
                },
                "executa somente após uma simulação bem-sucedida com WP-CLI reduzido",
            ),
        )
        plan = MigrationPlanner().build(
            installation_id,
            item.source_environment,
            item.source_server,
            installations,
            pending,
        )
        if self._modernization is not None:
            routes = {
                node.installation_id: self._modernization.route(node.installation_id, local=local)
                for node in installations
            }
            plan = replace(
                plan,
                modernization=routes,
                steps=tuple(
                    replace(step, php=routes[step.installation_id].stages[0].php)
                    if routes[step.installation_id].stages
                    else step
                    for step in plan.steps
                ),
            )
        return plan

    def execute(
        self,
        operation: Operation,
        installation_id: str,
        *,
        dry_run: bool,
        replace_existing: bool = False,
        restore_widgets: bool = False,
        reporter: ProgressReporter | None = None,
    ) -> RunManifest:
        if not dry_run:
            # Fail-and-preserve só é seguro quando o manifesto pode ser persistido antes
            # de qualquer sondagem ou etapa capaz de alterar o destino.
            self._state.preflight()
        item = self._installation(installation_id)
        path = item.effective_destination_path
        if self._modernization is not None and not self.config.php_runtimes:
            # Compatibility path for configurations created before explicit routing.
            # Configured runs are checked later through each absolute PHP binary.
            early_requirements = {
                Capability.MYSQL_AVAILABLE,
                Capability.PHP_AVAILABLE,
                Capability.WPCLI_AVAILABLE,
            }
            external = self._probe.probe(path, early_requirements)
            missing = sorted((item.value for item in early_requirements if not external.has(item)))
            if missing:
                raise MissingCapabilityError(
                    f"capabilities obrigatórias ausentes: {', '.join(missing)}"
                )
        migration_plan = self._migration_plan(installation_id, local=operation is Operation.UPDATE)
        if self._modernization is not None and operation in {
            Operation.UPDATE,
            Operation.PIPELINE,
        }:
            self._modernization.assert_ready(migration_plan.modernization)
        update_steps = (
            tuple(
                step
                for key, route in migration_plan.modernization.items()
                for step in modernization_steps(key, route)
            )
            if migration_plan.modernization
            else planned_update_steps(installation_id)
        )
        if operation is Operation.MIGRATE:
            planned_steps = migration_plan.steps
        elif operation is Operation.UPDATE:
            planned_steps = update_steps
        elif operation is Operation.PIPELINE:
            planned_steps = migration_plan.steps + tuple(
                step for step in update_steps if step.name != "pending_search_replace"
            )
        else:
            raise ConfigurationError(f"Operação de execução não suportada: {operation.value}")
        run_id = self._ids.new()
        managed_plugins = [
            ManagedPlugin(
                plugin.slug,
                plugin.repository,
                plugin.branch,
                plugin.strategy,
                plugin.dirty_policy,
            )
            for plugin in self.config.managed_plugins
        ]
        managed_refresh_planned = any(
            step.name == "managed_plugin_refresh" for step in planned_steps
        )
        manifest = RunManifest(
            run_id,
            installation_id,
            operation,
            RunStatus.RUNNING,
            self._clock.now_iso(),
            dry_run,
            pending_operations=list(migration_plan.pending_operations),
            planned_steps=list(planned_steps),
            migration_plan=migration_plan,
            execution_parameters={
                "replace_existing": replace_existing,
                "restore_widgets": restore_widgets,
            },
            recovery_data={},
            original_run_id=run_id,
            managed_plugins=managed_plugins,
            configuration_snapshot=self._configuration_snapshot(),
            managed_plugin_results=(
                [
                    ManagedPluginResult(
                        plugin.slug,
                        plugin.repository,
                        plugin.branch,
                        plugin.strategy,
                        plugin.dirty_policy,
                        ManagedPluginStatus.PLANNED,
                        False,
                        "dry-run: substituição planejada, sem alteração",
                    )
                    for plugin in managed_plugins
                ]
                if dry_run and managed_refresh_planned
                else []
            ),
        )
        context = {
            "run_id": run_id,
            "installation_id": installation_id,
            "installation": item,
            "replace_existing": replace_existing,
            "restore_widgets": restore_widgets,
            "installations": self.config.installations,
            "migration_plan": migration_plan,
            "recovery_data": manifest.recovery_data,
            "manifest": manifest,
        }
        steps = tuple(OperationStep(step, self._operations) for step in planned_steps)
        result = self._runner.run(
            manifest,
            path,
            steps,
            context,
            required_capabilities(config=self.config, steps=planned_steps, dry_run=dry_run),
            reporter,
        )
        return self._collect_external_http(result)

    def run_status(self, installation_id: str, *, limit: int | None = 10) -> RunStatusReport:
        """Summarize the stored runs of an installation without touching the installation.

        Runs are listed newest first. The detailed run is the newest real (non dry-run) run,
        or the newest run when only dry-runs exist.
        """
        self._installation(installation_id)
        summaries = [
            self._run_summary(installation_id, run_id) for run_id in self._run_ids(installation_id)
        ]
        summaries.sort(key=lambda item: item.started_at or "", reverse=True)
        latest = self._latest_real(summaries)
        assessment = self.assess_resume(installation_id, latest.run_id) if latest else None
        shown = summaries if limit is None else summaries[:limit]
        return RunStatusReport(installation_id, tuple(shown), len(summaries), latest, assessment)

    def latest_resumable_run_id(self, installation_id: str) -> str:
        """Return the newest real run when ``resume`` may continue it.

        The newest run is chosen even when an older one is also preserved, so a later run is
        never skipped. Dry-runs are ignored because ``resume --dry-run`` creates them.
        """
        report = self.run_status(installation_id, limit=None)
        if report.latest is None or report.resume is None:
            raise ResumeConsistencyError(
                f"Nenhuma execução real registrada para {installation_id}; nada a retomar"
            )
        if not report.resume.resumable:
            raise ResumeConsistencyError(
                f"A execução mais recente ({report.latest.run_id}) não pode ser retomada: "
                f"{report.resume.reason}"
            )
        return report.latest.run_id

    def assess_resume(self, installation_id: str, run_id: str) -> ResumeAssessment:
        """Apply the checks of ``resume`` that only need stored state."""
        try:
            old = self._state.load_manifest(installation_id, run_id)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return ResumeAssessment(run_id, False, f"manifesto ilegível ({type(exc).__name__})")
        if old.dry_run:
            return ResumeAssessment(run_id, False, "execução de simulação (dry-run)")
        if old.status is RunStatus.EXECUTED:
            return ResumeAssessment(run_id, False, "execução concluída")
        if old.status not in {
            RunStatus.UPDATE_FAILED_PRESERVED,
            RunStatus.PAUSED_FOR_MANUAL_REPAIR,
            RunStatus.RUNNING,
        }:
            return ResumeAssessment(run_id, False, f"status {old.status.value}")
        try:
            self._safe_resume_plan(old)
            self._assert_resume_configuration_consistent(old)
        except ResumeConsistencyError as exc:
            return ResumeAssessment(run_id, False, str(exc))
        if old.status is RunStatus.RUNNING:
            return ResumeAssessment(
                run_id,
                True,
                "interrompida sem desfecho registrado; confirme no log que nenhum processo "
                "continua em execução antes de retomar",
            )
        return ResumeAssessment(
            run_id,
            True,
            "estado preservado; o resume ainda confere a configuração e o fingerprint dos arquivos",
        )

    def _run_ids(self, installation_id: str) -> list[str]:
        try:
            return list(self._state.list_run_ids(installation_id))
        except OSError as exc:
            raise ResumeConsistencyError(
                f"Não foi possível listar as execuções de {installation_id}: {exc}"
            ) from exc

    def _run_summary(self, installation_id: str, run_id: str) -> RunSummary:
        try:
            manifest = self._state.load_manifest(installation_id, run_id)
        except (OSError, ValueError, KeyError, TypeError):
            return RunSummary(run_id, readable=False)
        failure = next(
            (
                step.message
                for step in reversed(manifest.steps)
                if step.name == manifest.failed_step
            ),
            None,
        )
        return RunSummary(
            run_id,
            operation=manifest.operation.value,
            status=manifest.status.value,
            started_at=manifest.started_at,
            finished_at=manifest.finished_at,
            dry_run=manifest.dry_run,
            failed_step=manifest.failed_step,
            failure_message=failure,
            resumed_from_run_id=manifest.resumed_from_run_id,
        )

    @staticmethod
    def _latest_real(summaries: list[RunSummary]) -> RunSummary | None:
        readable = [item for item in summaries if item.readable]
        real = [item for item in readable if not item.dry_run]
        if real:
            return real[0]
        return readable[0] if readable else None

    def resume(
        self,
        installation_id: str,
        run_id: str,
        dry_run: bool,
        *,
        restore_widgets: bool = False,
        reporter: ProgressReporter | None = None,
    ) -> RunManifest:
        if not dry_run:
            self._state.preflight()
        old = self._state.load_manifest(installation_id, run_id)
        original_steps = self._safe_resume_plan(old)
        self._assert_resume_configuration_consistent(old)
        path = self._installation(installation_id).effective_destination_path
        self._runner.assert_resume_consistent(old, path)
        completed_count = self._completed_prefix(old, original_steps)
        remaining = original_steps[completed_count:]
        if self._modernization is not None:
            self._modernization.check_remaining(remaining)
        parameters = dict(old.execution_parameters or {})
        # Restoring mutates the database and is authorized per invocation. A previous flag
        # must never turn a later resume into an implicit restoration attempt.
        parameters["restore_widgets"] = restore_widgets
        managed_refresh_remaining = any(step.name == "managed_plugin_refresh" for step in remaining)
        reconcile_managed_plugins = (
            old.failed_step == "managed_plugin_refresh"
            and bool(remaining)
            and remaining[0].name == "managed_plugin_refresh"
        )
        managed_plugin_changes: ManagedPluginChanges | None
        if reconcile_managed_plugins:
            original_run_id = old.original_run_id or old.run_id
            original = (
                old
                if original_run_id == old.run_id
                else self._state.load_manifest(installation_id, original_run_id)
            )
            managed_plugins = self._configured_managed_plugins()
            managed_plugin_changes = self._managed_plugin_changes(
                original.managed_plugins, managed_plugins
            )
        else:
            managed_plugins = list(old.managed_plugins)
            managed_plugin_changes = old.managed_plugin_changes
        new = RunManifest(
            self._ids.new(),
            installation_id,
            old.operation,
            RunStatus.RUNNING,
            self._clock.now_iso(),
            dry_run,
            steps=list(old.steps[:completed_count]),
            pending_operations=list(old.pending_operations),
            last_successful_step=(old.steps[completed_count - 1].name if completed_count else None),
            widget_diff=list(old.widget_diff),
            widget_snapshot=old.widget_snapshot,
            planned_steps=list(original_steps),
            migration_plan=old.migration_plan,
            execution_parameters=parameters,
            recovery_data={key: dict(value) for key, value in old.recovery_data.items()},
            original_run_id=old.original_run_id or old.run_id,
            resumed_from_run_id=old.run_id,
            resume_source_failed_step=old.failed_step,
            managed_plugins=managed_plugins,
            managed_plugin_results=(
                [
                    ManagedPluginResult(
                        plugin.slug,
                        plugin.repository,
                        plugin.branch,
                        plugin.strategy,
                        plugin.dirty_policy,
                        ManagedPluginStatus.PLANNED,
                        False,
                        "dry-run: substituição planejada, sem alteração",
                    )
                    for plugin in managed_plugins
                ]
                if dry_run and managed_refresh_remaining
                else ([] if reconcile_managed_plugins else list(old.managed_plugin_results))
            ),
            managed_plugin_changes=managed_plugin_changes,
            configuration_snapshot=old.configuration_snapshot,
            # Tolerated transient regressions stay pending across resume: the final step
            # must still prove they were resolved.
            tolerated_health_regressions=[dict(item) for item in old.tolerated_health_regressions],
        )
        result = self._runner.run(
            new,
            path,
            [OperationStep(step, self._operations) for step in remaining],
            {
                "run_id": new.run_id,
                "installation_id": installation_id,
                "installation": self._installation(installation_id),
                "installations": self.config.installations,
                "migration_plan": old.migration_plan,
                "replace_existing": parameters["replace_existing"],
                "restore_widgets": parameters["restore_widgets"],
                "recovery_data": new.recovery_data,
                "resumed_from": run_id,
                "manifest": new,
            },
            required_capabilities(
                config=self.config,
                steps=remaining,
                dry_run=dry_run,
            ),
            reporter,
        )
        return self._collect_external_http(result)

    def _collect_external_http(self, manifest: RunManifest) -> RunManifest:
        if self._external_http is not None:
            manifest.external_http_reports = self._external_http.collect(manifest)
        return manifest

    def _configured_managed_plugins(self) -> list[ManagedPlugin]:
        return [
            ManagedPlugin(
                plugin.slug,
                plugin.repository,
                plugin.branch,
                plugin.strategy,
                plugin.dirty_policy,
            )
            for plugin in self.config.managed_plugins
        ]

    @staticmethod
    def _managed_plugin_changes(
        original: list[ManagedPlugin], current: list[ManagedPlugin]
    ) -> ManagedPluginChanges:
        original_by_slug = {plugin.slug: plugin for plugin in original}
        current_by_slug = {plugin.slug: plugin for plugin in current}
        return ManagedPluginChanges(
            added=tuple(plugin for plugin in current if plugin.slug not in original_by_slug),
            removed=tuple(plugin for plugin in original if plugin.slug not in current_by_slug),
            changed=tuple(
                ManagedPluginChange(original_by_slug[plugin.slug], plugin)
                for plugin in current
                if plugin.slug in original_by_slug and plugin != original_by_slug[plugin.slug]
            ),
        )

    def _configuration_snapshot(self) -> Dict[str, object]:
        return cast(
            Dict[str, object],
            self.config.model_dump(
                mode="json",
                exclude={"managed_plugins", "observability", "state_directory", "latest_wordpress"},
            ),
        )

    def _assert_resume_configuration_consistent(self, old: RunManifest) -> None:
        if old.configuration_snapshot is None:
            raise ResumeConsistencyError(
                "Este manifest não contém a configuração crítica do run original; "
                "resume seguro recusado"
            )
        if old.configuration_snapshot != self._configuration_snapshot():
            raise ResumeConsistencyError(
                "A configuração crítica diverge do run original; resume seguro recusado"
            )

    @staticmethod
    def _safe_resume_plan(old: RunManifest) -> list[PlannedStep]:
        executable = {Operation.MIGRATE, Operation.UPDATE, Operation.PIPELINE}
        missing = []
        if old.operation not in executable:
            missing.append("operação original")
        if not old.planned_steps:
            missing.append("plano original ordenado")
        if old.execution_parameters is None or not {
            "replace_existing",
            "restore_widgets",
        }.issubset(old.execution_parameters):
            missing.append("parâmetros de execução")
        if old.migration_plan is None:
            missing.append("plano de migração e operações pendentes")
        if missing:
            detail = ", ".join(missing)
            raise ResumeConsistencyError(
                "Este manifest não contém informação suficiente para um resume seguro: "
                f"{detail}. Execute novamente a operação original."
            )
        return list(old.planned_steps)

    @staticmethod
    def _completed_prefix(old: RunManifest, planned_steps: list[PlannedStep]) -> int:
        if len(old.steps) > len(planned_steps):
            raise ResumeConsistencyError(
                "O histórico de steps não corresponde ao plano original; resume seguro recusado"
            )
        completed = 0
        encountered_incomplete = False
        for index, result in enumerate(old.steps):
            planned = planned_steps[index]
            identity = (result.installation_id or old.installation_id, result.name)
            expected = (planned.installation_id or old.installation_id, planned.name)
            if identity != expected:
                raise ResumeConsistencyError(
                    "O histórico de steps não corresponde ao plano original; resume seguro recusado"
                )
            if result.status is StepStatus.SUCCEEDED:
                if encountered_incomplete:
                    raise ResumeConsistencyError(
                        "O histórico possui steps concluídos fora de ordem; resume seguro recusado"
                    )
                completed += 1
            else:
                encountered_incomplete = True
        return completed

    def _installation(self, installation_id: str) -> Any:
        try:
            return self.config.installations[installation_id]
        except KeyError as exc:
            raise ConfigurationError(f"Instalação desconhecida: {installation_id}") from exc

    @classmethod
    def _serializable(cls, value: Any) -> Any:
        if hasattr(value, "value"):
            return value.value
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, dict):
            return {key: cls._serializable(item) for key, item in value.items()}
        if isinstance(value, (list, tuple, set, frozenset)):
            return [cls._serializable(item) for item in value]
        return value
