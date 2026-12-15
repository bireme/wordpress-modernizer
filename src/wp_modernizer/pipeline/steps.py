from __future__ import annotations

from typing import Any, Dict, Protocol

from wp_modernizer.application.ports import MutableOperations
from wp_modernizer.domain.enums import Capability, HealthStatus, StepCapability
from wp_modernizer.domain.models import PlannedStep, StepResult
from wp_modernizer.domain.modernization import ModernizationRoute


class Step(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def mutable(self) -> bool: ...

    @property
    def capability(self) -> StepCapability: ...

    @property
    def dry_run_requirements(self) -> tuple[Capability, ...]: ...

    @property
    def idempotent(self) -> bool: ...

    @property
    def completion_probe(self) -> str: ...

    @property
    def partial_recovery(self) -> str: ...

    @property
    def installation_id(self) -> str: ...

    @property
    def allowed_health_regressions(self) -> frozenset[HealthStatus]: ...

    def execute(self, context: Dict[str, Any]) -> StepResult: ...

    def validate(self, context: Dict[str, Any]) -> StepResult: ...


class OperationStep:
    """Executable wrapper that keeps the domain plan attached to the operation.

    Accepting a name remains supported for small adapters and older tests, but service code
    always supplies a complete PlannedStep.
    """

    def __init__(self, planned_step: PlannedStep | str, operations: MutableOperations) -> None:
        if isinstance(planned_step, str):
            planned_step = planned_update_step(planned_step, "")
        self.planned_step = planned_step
        self.operations = operations

    @property
    def name(self) -> str:
        return self.planned_step.name

    @property
    def mutable(self) -> bool:
        return self.planned_step.mutable

    @property
    def capability(self) -> StepCapability:
        assert self.planned_step.capability is not None
        return self.planned_step.capability

    @property
    def dry_run_requirements(self) -> tuple[Capability, ...]:
        return self.planned_step.dry_run_requirements

    @property
    def idempotent(self) -> bool:
        return self.planned_step.idempotent

    @property
    def completion_probe(self) -> str:
        return self.planned_step.completion_probe

    @property
    def partial_recovery(self) -> str:
        return self.planned_step.partial_recovery

    @property
    def installation_id(self) -> str:
        return self.planned_step.installation_id

    @property
    def allowed_health_regressions(self) -> frozenset[HealthStatus]:
        return self.planned_step.allowed_health_regressions

    def execute(self, context: Dict[str, Any]) -> StepResult:
        step_context = dict(context)
        step_context["planned_step"] = self.planned_step
        return self.operations.execute(self.name, step_context)

    def validate(self, context: Dict[str, Any]) -> StepResult:
        step_context = dict(context)
        step_context["planned_step"] = self.planned_step
        return self.operations.validate(self.name, step_context)


def planned_update_step(name: str, installation_id: str) -> PlannedStep:
    capability = {
        "preflight": StepCapability.READ_ONLY,
        "snapshot": StepCapability.READ_ONLY,
        "pending_search_replace": StepCapability.MUTABLE_WITH_NATIVE_DRY_RUN,
    }.get(name, StepCapability.MUTABLE_WITHOUT_SAFE_DRY_RUN)
    requirements = {
        "snapshot": (Capability.WPCLI_AVAILABLE, Capability.DATABASE_AVAILABLE),
        "pending_search_replace": (
            Capability.WPCLI_REDUCED_BOOTSTRAP,
            Capability.DATABASE_AVAILABLE,
        ),
    }.get(name, ())
    return PlannedStep(
        name=name,
        mutable=capability is not StepCapability.READ_ONLY,
        idempotent=True,
        completion_probe="ponto de controle e estado do destino inspecionado",
        partial_recovery="inspecionar e depois repetir ou pausar",
        installation_id=installation_id,
        capability=capability,
        dry_run_requirements=requirements,
        allowed_health_regressions=(
            TRANSIENT_EXTENSION_CONFLICT if _updates_core(name) else frozenset()
        ),
    )


# Core updates run with --skip-plugins --skip-themes and validate the reduced bootstrap.
# A plugin or theme that only breaks the full bootstrap may be fixed by the later
# extension updates, so the runner tolerates that state until the final step.
TRANSIENT_EXTENSION_CONFLICT = frozenset({HealthStatus.PLUGIN_OR_THEME_CONFLICT})


def _updates_core(name: str) -> bool:
    return name in {"core_update", "core_database_update"} or name.startswith(
        "wordpress_checkpoint_"
    )


def planned_update_steps(installation_id: str) -> tuple[PlannedStep, ...]:
    return tuple(planned_update_step(name, installation_id) for name in UPDATE_STEP_NAMES)


UPDATE_STEP_NAMES = (
    "preflight",
    "pending_search_replace",
    "snapshot",
    "core_update",
    "core_database_update",
    "managed_plugin_refresh",
    "third_party_plugin_update",
    "theme_update",
    "core_languages",
    "plugin_languages",
    "theme_languages",
    "widget_validation",
)


def modernization_steps(installation_id: str, route: ModernizationRoute) -> tuple[PlannedStep, ...]:
    from dataclasses import replace

    if not route.stages:
        return ()
    first = route.initial_php or route.stages[0].php
    final = route.stages[-1].php
    before = tuple(
        replace(planned_update_step(name, installation_id), php=first)
        for name in ("preflight", "pending_search_replace", "snapshot")
    )
    checkpoints = tuple(
        replace(
            planned_update_step(f"wordpress_checkpoint_{stage.wordpress}", installation_id),
            php=stage.php,
            wordpress_target=stage.wordpress,
        )
        for stage in route.stages
    )
    after = tuple(
        replace(planned_update_step(name, installation_id), php=final)
        for name in UPDATE_STEP_NAMES[5:]
    )
    return before + checkpoints + after
