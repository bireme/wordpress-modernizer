from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional, Tuple

from .enums import (
    Capability,
    DatabaseAvailabilityStatus,
    Environment,
    HealthStatus,
    ManagedPluginStatus,
    Operation,
    PendingOperationType,
    RunStatus,
    StepCapability,
    StepStatus,
)
from .errors import UnsafeOperationError
from .external_http import HttpReportResult
from .modernization import ModernizationRoute, RuntimeSelection
from .widgets import WidgetSnapshot


@dataclass(frozen=True)
class WordPressInstallation:
    installation_id: str
    path: Path
    app_root: Path
    domain: str
    instance_name: str
    document_root: Path
    environment: Environment
    relative_nested_path: Optional[Path] = None
    parent_installation: Optional[str] = None
    children: Tuple[str, ...] = ()


@dataclass(frozen=True)
class MigrationTarget:
    installation_id: str
    path: Path
    environment: Environment

    def __post_init__(self) -> None:
        if self.environment is not Environment.TEST:
            raise UnsafeOperationError("O destino automatizado deve ser de TESTE")


@dataclass(frozen=True)
class ProbeResult:
    capability: Capability
    available: bool
    detail: str = ""


@dataclass(frozen=True)
class DatabaseProbeResult:
    status: DatabaseAvailabilityStatus
    detail: str

    @property
    def available(self) -> bool:
        return self.status is DatabaseAvailabilityStatus.AVAILABLE


@dataclass(frozen=True)
class SourceDatabaseConfiguration:
    """Values read literally from a source WordPress configuration file."""

    database_name: str
    database_host: str
    database_user: str = field(repr=False)
    database_password: str = field(repr=False)
    table_prefix: str


@dataclass(frozen=True)
class SourceDatabaseConnection:
    """Ephemeral production connection; it must never be serialized or logged."""

    host: str
    port: int
    database_name: str
    username: str = field(repr=False)
    password: str = field(repr=False)
    table_prefix: str


@dataclass(frozen=True)
class CapabilityReport:
    results: Tuple[ProbeResult, ...]
    health: HealthStatus
    fatal_errors: Tuple[str, ...] = ()

    @property
    def available(self) -> FrozenSet[Capability]:
        return frozenset(item.capability for item in self.results if item.available)

    def has(self, capability: Capability) -> bool:
        return capability in self.available


@dataclass(frozen=True)
class PendingOperation:
    operation_type: PendingOperationType
    parameters: Dict[str, str]
    reason: str
    completed: bool = False


@dataclass(frozen=True)
class PlannedStep:
    name: str
    mutable: bool
    idempotent: bool
    completion_probe: str
    partial_recovery: str
    installation_id: str
    excludes: Tuple[Path, ...] = ()
    capability: Optional[StepCapability] = None
    dry_run_requirements: Tuple[Capability, ...] = ()
    allowed_health_regressions: FrozenSet[HealthStatus] = frozenset()
    php: Optional[RuntimeSelection] = None
    wordpress_target: Optional[str] = None

    def __post_init__(self) -> None:
        capability = self.capability
        if capability is None:
            capability = (
                StepCapability.MUTABLE_WITHOUT_SAFE_DRY_RUN
                if self.mutable
                else StepCapability.READ_ONLY
            )
            object.__setattr__(self, "capability", capability)
        if self.mutable is (capability is StepCapability.READ_ONLY):
            raise ValueError("mutable e capability descrevem capacidades incompatíveis")


@dataclass(frozen=True)
class MigrationPlan:
    installation_id: str
    source_environment: Environment
    destination_environment: Environment
    source_server: str
    installations: Tuple[WordPressInstallation, ...]
    steps: Tuple[PlannedStep, ...]
    pending_operations: Tuple[PendingOperation, ...] = ()
    modernization: Dict[str, ModernizationRoute] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.destination_environment is not Environment.TEST:
            raise UnsafeOperationError("Planos de migração só podem ter TESTE como destino")


@dataclass(frozen=True)
class StepResult:
    name: str
    status: StepStatus
    changed: bool
    message: str
    metrics: Dict[str, float] = field(default_factory=dict)
    installation_id: Optional[str] = None


@dataclass(frozen=True)
class ManagedPlugin:
    slug: str
    repository: str
    branch: str
    strategy: str
    dirty_policy: str


@dataclass(frozen=True)
class ManagedPluginResult:
    slug: str
    repository: str
    branch: str
    strategy: str
    dirty_policy: str
    status: ManagedPluginStatus
    changed: bool
    message: str
    revision: Optional[str] = None


@dataclass(frozen=True)
class ManagedPluginChange:
    before: ManagedPlugin
    after: ManagedPlugin


@dataclass(frozen=True)
class ManagedPluginChanges:
    added: Tuple[ManagedPlugin, ...] = ()
    removed: Tuple[ManagedPlugin, ...] = ()
    changed: Tuple[ManagedPluginChange, ...] = ()


@dataclass
class RunManifest:
    run_id: str
    installation_id: str
    operation: Operation
    status: RunStatus
    started_at: str
    dry_run: bool
    steps: List[StepResult] = field(default_factory=list)
    pending_operations: List[PendingOperation] = field(default_factory=list)
    last_successful_step: Optional[str] = None
    failed_step: Optional[str] = None
    health_before: Optional[HealthStatus] = None
    health_after: Optional[HealthStatus] = None
    wpcli_full_bootstrap: bool = False
    wpcli_reduced_bootstrap: bool = False
    fatal_errors: List[str] = field(default_factory=list)
    widget_diff: List[Dict[str, str]] = field(default_factory=list)
    widget_snapshot: Optional[WidgetSnapshot] = None
    filesystem_fingerprint: Optional[str] = None
    finished_at: Optional[str] = None
    planned_steps: List[PlannedStep] = field(default_factory=list)
    migration_plan: Optional[MigrationPlan] = None
    execution_parameters: Optional[Dict[str, bool]] = None
    recovery_data: Dict[str, Dict[str, str]] = field(default_factory=dict)
    original_run_id: Optional[str] = None
    resumed_from_run_id: Optional[str] = None
    resume_source_failed_step: Optional[str] = None
    managed_plugins: List[ManagedPlugin] = field(default_factory=list)
    managed_plugin_results: List[ManagedPluginResult] = field(default_factory=list)
    managed_plugin_changes: Optional[ManagedPluginChanges] = None
    configuration_snapshot: Optional[Dict[str, object]] = None
    external_http_reports: List[HttpReportResult] = field(default_factory=list)
    # Health regressions accepted as transient by the plan (step, installation_id, before,
    # after, fatal). They must be resolved before the final step of the run completes.
    tolerated_health_regressions: List[Dict[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class RunSummary:
    """What ``status`` shows about one stored run. ``readable`` is False when the manifest
    could not be loaded; the other fields are then empty."""

    run_id: str
    readable: bool = True
    operation: Optional[str] = None
    status: Optional[str] = None
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    dry_run: Optional[bool] = None
    failed_step: Optional[str] = None
    failure_message: Optional[str] = None
    resumed_from_run_id: Optional[str] = None


@dataclass(frozen=True)
class ResumeAssessment:
    """Whether ``resume`` would accept a run, judged only from stored state. The file
    fingerprint of the destination is still checked by ``resume`` itself."""

    run_id: str
    resumable: bool
    reason: str


@dataclass(frozen=True)
class RunStatusReport:
    installation_id: str
    runs: Tuple[RunSummary, ...]
    total_runs: int
    latest: Optional[RunSummary]
    resume: Optional[ResumeAssessment]
