from dataclasses import replace
from pathlib import Path

import pytest

from tests.fakes.core import (
    FakeClock,
    FakeFileSystem,
    FakeIds,
    FakeOperations,
    FakeProbe,
    FakeStateStore,
    health,
)
from wp_modernizer.application.service import ModernizerService
from wp_modernizer.config.models import ApplicationConfig, ManagedPluginConfig
from wp_modernizer.domain.enums import HealthStatus, ManagedPluginStatus, Operation, RunStatus
from wp_modernizer.domain.errors import (
    ConfigurationError,
    ResumeConsistencyError,
    StateStoreUnavailableError,
)
from wp_modernizer.domain.models import PlannedStep, RunManifest


def config() -> ApplicationConfig:
    return ApplicationConfig.model_validate(
        {
            "state_directory": "state",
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
                "parent": {
                    "source_server": "source",
                    "source_environment": "production",
                    "source_path": "/home/apps/example.org/wp-main/htdocs",
                    "destination_path": "/home/apps/example.org/wp-test/htdocs",
                    "destination_environment": "test",
                    "allowed_database_endpoints": ["db"],
                },
                "child": {
                    "source_server": "source",
                    "source_environment": "production",
                    "source_path": "/home/apps/example.org/wp-main/htdocs/child",
                    "destination_path": "/home/apps/example.org/wp-test/htdocs/child",
                    "destination_environment": "test",
                    "allowed_database_endpoints": ["db"],
                },
            },
        }
    )


def service(operations=None, state=None) -> ModernizerService:
    return ModernizerService(
        config(),
        FakeProbe([health(HealthStatus.HEALTHY)]),
        state or FakeStateStore(),
        FakeFileSystem(),
        FakeClock(),
        FakeIds(),
        operations or FakeOperations(),
    )


class UnavailableStateStore(FakeStateStore):
    def preflight(self) -> None:
        super().preflight()
        raise StateStoreUnavailableError("state_directory indisponível")

    def load_manifest(self, installation_id: str, run_id: str) -> RunManifest:
        raise AssertionError("resume não deve ler estado após falha do preflight")


@pytest.mark.parametrize("command", ["execute", "resume"])
def test_mutable_operation_stops_before_probe_or_state_load_when_store_is_unavailable(
    command: str,
) -> None:
    state = UnavailableStateStore()
    probe = FakeProbe([health(HealthStatus.HEALTHY)])
    operations = FakeOperations()
    app = ModernizerService(
        config(), probe, state, FakeFileSystem(), FakeClock(), FakeIds(), operations
    )

    with pytest.raises(StateStoreUnavailableError):
        if command == "execute":
            app.execute(Operation.UPDATE, "parent", dry_run=False)
        else:
            app.resume("parent", "old-run", dry_run=False)

    assert state.preflight_calls == 1
    assert probe.calls == []
    assert operations.calls == []


def test_diagnose_and_inventory_degrade_fields_independently() -> None:
    app = service()
    assert app.diagnose("parent")["health"] == "HEALTHY"
    inventory = app.inventory("parent")
    assert inventory["domain"] == "example.org"
    assert str(inventory["wordpress_version"]).startswith("indisponível")


def test_plan_includes_nested_child_and_pending_operation() -> None:
    plan = service().plan("parent")
    assert [item["installation_id"] for item in plan["installations"]] == ["parent", "child"]
    assert plan["pending_operations"][0]["operation_type"] == "SEARCH_REPLACE"
    assert plan["steps"][-1]["name"] == "disable_test_indexing"


def test_two_installations_derive_independent_organizational_domains() -> None:
    configured = config()
    configured.installations["child"] = configured.installations["child"].model_copy(
        update={
            "source_path": Path("/home/apps/bvsalud.org/wp-main/htdocs/decs"),
            "destination_path": Path("/home/apps/bvsalud.org/wp-test/htdocs/decs"),
        }
    )
    app = ModernizerService(
        configured,
        FakeProbe([health(HealthStatus.HEALTHY)]),
        FakeStateStore(),
        FakeFileSystem(),
        FakeClock(),
        FakeIds(),
        FakeOperations(),
    )
    assert (
        app.plan("parent")["pending_operations"][0]["parameters"]["source_domain"] == "example.org"
    )
    assert (
        app.plan("child")["pending_operations"][0]["parameters"]["source_domain"] == "bvsalud.org"
    )


def test_pipeline_does_not_execute_pending_search_replace_twice() -> None:
    plan = service().execute(Operation.PIPELINE, "parent", dry_run=True)
    for installation_id in ("parent", "child"):
        steps = [s.name for s in plan.planned_steps if s.installation_id == installation_id]
        assert steps.count("pending_search_replace") == 1
        assert steps.count("plan_test_https") == steps.count("enforce_test_https") == 1
        assert steps.index("pending_search_replace") < steps.index("enforce_test_https")
        assert steps.count("plan_test_indexing") == steps.count("disable_test_indexing") == 1
        assert steps.index("enforce_test_https") < steps.index("plan_test_indexing")
        assert steps.index("plan_test_indexing") < steps.index("disable_test_indexing")
    names = [s.name for s in plan.planned_steps]
    assert max(i for i, name in enumerate(names) if name == "disable_test_indexing") < names.index(
        "snapshot"
    )


def test_pipeline_dry_run_calls_only_read_and_native_validation_operations() -> None:
    operations = FakeOperations()
    result = service(operations).execute(Operation.PIPELINE, "parent", dry_run=True)
    assert result.status is RunStatus.PLANNED
    assert operations.calls == ["preflight"]
    assert operations.validation_calls == []
    assert len(result.steps) > 10


def test_update_dry_run_records_managed_plugin_plan_without_mutating_operations() -> None:
    operations = FakeOperations()
    app = service(operations)
    app.config.managed_plugins = [
        ManagedPluginConfig(
            slug="managed",
            repository="https://example.invalid/plugin.git",
            branch="stable",
            strategy="replace_from_git",
            dirty_policy="skip",
        )
    ]

    result = app.execute(Operation.UPDATE, "parent", dry_run=True)

    assert operations.calls == ["preflight"]
    assert operations.validation_calls == []
    assert result.managed_plugins[0].branch == "stable"
    assert result.managed_plugin_results[0].status is ManagedPluginStatus.PLANNED
    assert result.managed_plugin_results[0].dirty_policy == "skip"


def test_update_executes_declared_pipeline() -> None:
    operations = FakeOperations()
    result = service(operations).execute(Operation.UPDATE, "parent", dry_run=False)
    assert result.status is RunStatus.SUCCEEDED
    assert operations.calls[0] == "preflight"
    assert operations.calls[-1] == "widget_validation"
    assert "final_health_check" not in operations.calls
    assert "final_health_check" not in [step.name for step in result.planned_steps]
    assert "final_health_check" not in [step.name for step in result.steps]
    snapshot_index = operations.calls.index("snapshot")
    for update_step in (
        "core_update",
        "core_database_update",
        "third_party_plugin_update",
        "theme_update",
    ):
        assert snapshot_index < operations.calls.index(update_step)


def test_nested_wordpress_exclusion_reaches_executor_exactly_as_planned() -> None:
    operations = FakeOperations()
    app = service(operations)
    public_plan = app.plan("parent")
    expected = next(
        step["excludes"]
        for step in public_plan["steps"]
        if step["installation_id"] == "parent" and step["name"] == "copy_files"
    )

    result = app.execute(Operation.MIGRATE, "parent", dry_run=False)

    copy_context = next(
        context
        for name, context in zip(operations.calls, operations.contexts, strict=True)
        if name == "copy_files" and context["planned_step"].installation_id == "parent"
    )
    received = copy_context["planned_step"]
    assert isinstance(received, PlannedStep)
    assert [str(item) for item in received.excludes] == expected
    assert "/home/apps/example.org/wp-test/htdocs/child" in expected
    assert result.planned_steps == list(result.migration_plan.steps)  # type: ignore[union-attr]


def test_different_steps_keep_their_own_parameters_and_metadata() -> None:
    operations = FakeOperations()
    service(operations).execute(Operation.MIGRATE, "parent", dry_run=False)
    planned = [context["planned_step"] for context in operations.contexts]
    parent_backup = next(
        step
        for step in planned
        if step.installation_id == "parent" and step.name == "backup_existing_test"
    )
    parent_copy = next(
        step for step in planned if step.installation_id == "parent" and step.name == "copy_files"
    )
    assert parent_backup.excludes == ()
    assert parent_copy.excludes
    assert parent_copy.partial_recovery != parent_backup.partial_recovery


def test_resume_skips_successful_steps() -> None:
    state = FakeStateStore()
    app = service(state=state)
    old = app.execute(Operation.UPDATE, "parent", dry_run=False)
    result = app.resume("parent", old.run_id, dry_run=True)
    assert result.steps == old.steps
    assert result.operation is Operation.UPDATE
    assert result.planned_steps == old.planned_steps


@pytest.mark.parametrize(
    ("operation", "failed_step"),
    [
        (Operation.MIGRATE, "snapshot_source_database"),
        (Operation.UPDATE, "core_update"),
        (Operation.PIPELINE, "core_update"),
    ],
)
def test_interrupted_operation_resumes_the_same_original_plan(
    operation: Operation, failed_step: str
) -> None:
    state = FakeStateStore()
    operations = FakeOperations(fail_at=failed_step)
    app = service(operations=operations, state=state)
    old = app.execute(
        operation,
        "parent",
        dry_run=False,
        replace_existing=True,
        restore_widgets=True,
    )
    assert old.status is RunStatus.UPDATE_FAILED_PRESERVED
    completed_calls = list(operations.calls[:-1])
    operations.calls.clear()
    operations.contexts.clear()
    operations.fail_at = None

    resumed = app.resume("parent", old.run_id, dry_run=False, restore_widgets=True)

    assert resumed.status is RunStatus.SUCCEEDED
    assert resumed.operation is operation
    assert resumed.planned_steps == old.planned_steps
    assert resumed.execution_parameters == old.execution_parameters
    assert resumed.resume_source_failed_step == failed_step
    assert operations.calls[0] == failed_step
    assert not set(completed_calls).intersection(operations.calls[:1])
    assert operations.contexts[0]["replace_existing"] is True
    assert operations.contexts[0]["restore_widgets"] is True


def test_resume_keeps_tolerated_health_regressions_pending() -> None:
    state = FakeStateStore()
    operations = FakeOperations(fail_at="core_update")
    app = service(operations=operations, state=state)
    old = app.execute(Operation.UPDATE, "parent", dry_run=False)
    tolerated = {
        "step": "wordpress_checkpoint_6.8",
        "installation_id": "parent",
        "before": "HEALTHY",
        "after": "PLUGIN_OR_THEME_CONFLICT",
        "fatal": "",
    }
    old.tolerated_health_regressions = [tolerated]
    operations.fail_at = None

    resumed = app.resume("parent", old.run_id, dry_run=True)

    assert resumed.tolerated_health_regressions == [tolerated]
    assert resumed.tolerated_health_regressions is not old.tolerated_health_regressions


def test_resume_does_not_reuse_previous_widget_restore_authorization() -> None:
    state = FakeStateStore()
    operations = FakeOperations(fail_at="core_update")
    app = service(operations=operations, state=state)
    old = app.execute(
        Operation.UPDATE,
        "parent",
        dry_run=False,
        restore_widgets=True,
    )
    operations.contexts.clear()
    operations.calls.clear()
    operations.fail_at = None

    resumed = app.resume("parent", old.run_id, dry_run=False)

    assert resumed.execution_parameters == {
        "replace_existing": False,
        "restore_widgets": False,
    }
    assert operations.contexts[0]["restore_widgets"] is False


def test_resume_from_managed_plugin_refresh_reconciles_current_plugins() -> None:
    state = FakeStateStore()
    operations = FakeOperations(fail_at="managed_plugin_refresh")
    app = service(operations=operations, state=state)
    app.config.managed_plugins = [
        ManagedPluginConfig(
            slug="polylang",
            repository="https://example.invalid/polylang.git",
            branch="main",
            dirty_policy="abort",
        ),
        ManagedPluginConfig(
            slug="kept",
            repository="https://example.invalid/kept.git",
            branch="main",
            dirty_policy="abort",
        ),
    ]
    original = app.execute(Operation.UPDATE, "parent", dry_run=False)
    assert original.failed_step == "managed_plugin_refresh"

    app.config.managed_plugins = [
        ManagedPluginConfig(
            slug="kept",
            repository="https://example.invalid/kept.git",
            branch="stable",
            dirty_policy="skip",
        ),
        ManagedPluginConfig(
            slug="added",
            repository="https://example.invalid/added.git",
            branch="main",
            dirty_policy="abort",
        ),
    ]
    operations.calls.clear()
    operations.contexts.clear()
    operations.fail_at = None

    resumed = app.resume("parent", original.run_id, dry_run=False)

    assert resumed.status is RunStatus.SUCCEEDED
    assert [plugin.slug for plugin in resumed.managed_plugins] == ["kept", "added"]
    assert operations.calls[:2] == ["managed_plugin_refresh", "third_party_plugin_update"]
    assert resumed.managed_plugin_changes is not None
    assert [plugin.slug for plugin in resumed.managed_plugin_changes.removed] == ["polylang"]
    assert [plugin.slug for plugin in resumed.managed_plugin_changes.added] == ["added"]
    assert [change.before.slug for change in resumed.managed_plugin_changes.changed] == ["kept"]
    assert resumed.managed_plugin_changes.changed[0].before.branch == "main"
    assert resumed.managed_plugin_changes.changed[0].after.branch == "stable"


def test_resume_rejects_other_critical_configuration_changes() -> None:
    state = FakeStateStore()
    operations = FakeOperations(fail_at="managed_plugin_refresh")
    app = service(operations=operations, state=state)
    app.config.managed_plugins = [
        ManagedPluginConfig(
            slug="polylang",
            repository="https://example.invalid/polylang.git",
        )
    ]
    original = app.execute(Operation.UPDATE, "parent", dry_run=False)
    original_plan = list(original.planned_steps)
    original_parameters = dict(original.execution_parameters or {})
    app.config.managed_plugins = []
    app.config.installations["parent"].database_override = "different_database"

    with pytest.raises(ResumeConsistencyError, match="configuração crítica diverge"):
        app.resume("parent", original.run_id, dry_run=False)

    assert original.planned_steps == original_plan
    assert original.execution_parameters == original_parameters
    assert operations.calls[-1] == "managed_plugin_refresh"


def test_resume_after_copy_files_does_not_copy_files_again() -> None:
    state = FakeStateStore()
    operations = FakeOperations(fail_at="snapshot_source_database")
    app = service(operations=operations, state=state)
    old = app.execute(Operation.MIGRATE, "parent", dry_run=False)
    assert "copy_files" in operations.calls
    operations.calls.clear()
    operations.contexts.clear()
    operations.fail_at = None

    app.resume("parent", old.run_id, dry_run=False)

    # A child installation can still have its own pending copy, but the completed parent copy
    # is never replayed. The resumed call starts exactly at the failed parent snapshot.
    assert operations.calls[0] == "snapshot_source_database"
    parent_copy_contexts = [
        context
        for name, context in zip(operations.calls, operations.contexts, strict=True)
        if name == "copy_files" and context["planned_step"].installation_id == "parent"
    ]
    assert parent_copy_contexts == []


def test_old_incomplete_manifest_is_rejected_instead_of_becoming_update() -> None:
    state = FakeStateStore()
    old = RunManifest(
        "legacy",
        "parent",
        Operation.MIGRATE,
        RunStatus.UPDATE_FAILED_PRESERVED,
        "now",
        False,
        failed_step="copy_files",
    )
    state.manifests[("parent", "legacy")] = old

    with pytest.raises(ResumeConsistencyError, match=r"informação suficiente.*resume seguro"):
        service(state=state).resume("parent", "legacy", dry_run=False)


def test_resume_after_multisite_correction_does_not_replay_completed_networks() -> None:
    state = FakeStateStore()
    operations = FakeOperations(fail_at="pending_search_replace")
    app = service(operations=operations, state=state)
    old = app.execute(Operation.PIPELINE, "parent", dry_run=False)
    assert operations.calls.count("correct_multisite_domain") == 2
    old.recovery_data["parent"] = {"multisite_plan": '{"persisted": true}'}
    operations.calls.clear()
    operations.contexts.clear()
    operations.fail_at = None
    resumed = app.resume("parent", old.run_id, dry_run=False)
    assert resumed.status is RunStatus.SUCCEEDED
    assert operations.calls[0] == "pending_search_replace"
    assert "correct_multisite_domain" not in operations.calls
    assert "plan_multisite_domain" not in operations.calls
    assert resumed.recovery_data["parent"]["multisite_plan"] == '{"persisted": true}'


def test_multisite_steps_are_only_planned_in_dry_run() -> None:
    operations = FakeOperations()
    result = service(operations=operations).execute(Operation.MIGRATE, "parent", dry_run=True)
    assert "plan_multisite_domain" not in operations.calls
    assert "correct_multisite_domain" not in operations.calls
    for step in result.steps:
        if step.name in {"plan_multisite_domain", "correct_multisite_domain"}:
            assert step.status.value == "PLANNED" and not step.changed


def _preserved_run(state: FakeStateStore) -> RunManifest:
    app = service(operations=FakeOperations(fail_at="core_update"), state=state)
    preserved = app.execute(Operation.UPDATE, "parent", dry_run=False)
    assert preserved.status is RunStatus.UPDATE_FAILED_PRESERVED
    return preserved


def _store_copy(state: FakeStateStore, manifest: RunManifest, **changes) -> RunManifest:
    copy = replace(manifest, **changes)
    state.save_manifest(copy)
    return copy


def test_run_status_lists_newest_first_and_assesses_latest_real_run() -> None:
    state = FakeStateStore()
    preserved = _preserved_run(state)
    _store_copy(
        state,
        preserved,
        run_id="run-0",
        status=RunStatus.EXECUTED,
        started_at="2025-12-01T00:00:00+00:00",
        failed_step=None,
    )
    _store_copy(
        state,
        preserved,
        run_id="run-dry",
        dry_run=True,
        status=RunStatus.PLANNED,
        started_at="2026-02-01T00:00:00+00:00",
    )

    report = service(state=state).run_status("parent")

    assert [item.run_id for item in report.runs] == ["run-dry", "run-1", "run-0"]
    assert report.total_runs == 3
    assert report.latest is not None and report.latest.run_id == "run-1"
    assert report.latest.failed_step == "core_update"
    assert report.latest.failure_message
    assert report.resume is not None and report.resume.resumable is True
    assert service(state=state).latest_resumable_run_id("parent") == "run-1"


def test_run_status_limit_keeps_total_count() -> None:
    state = FakeStateStore()
    preserved = _preserved_run(state)
    for index in range(3):
        _store_copy(state, preserved, run_id=f"old-{index}", started_at=f"2025-0{index + 1}-01")

    report = service(state=state).run_status("parent", limit=2)

    assert len(report.runs) == 2
    assert report.total_runs == 4


def test_run_status_without_runs_has_nothing_to_resume() -> None:
    app = service()

    report = app.run_status("parent")

    assert report.runs == () and report.latest is None and report.resume is None
    with pytest.raises(ResumeConsistencyError, match="Nenhuma execução real"):
        app.latest_resumable_run_id("parent")


def test_run_status_rejects_unknown_installation() -> None:
    with pytest.raises(ConfigurationError):
        service().run_status("missing")


def test_latest_never_skips_a_newer_completed_run() -> None:
    state = FakeStateStore()
    preserved = _preserved_run(state)
    _store_copy(
        state,
        preserved,
        run_id="run-2",
        status=RunStatus.EXECUTED,
        failed_step=None,
        started_at="2027-01-01T00:00:00+00:00",
    )

    with pytest.raises(ResumeConsistencyError, match=r"run-2.*execução concluída"):
        service(state=state).latest_resumable_run_id("parent")


@pytest.mark.parametrize(
    ("changes", "resumable", "reason"),
    [
        ({}, True, "estado preservado"),
        ({"status": RunStatus.RUNNING}, True, "interrompida sem desfecho"),
        ({"status": RunStatus.EXECUTED}, False, "execução concluída"),
        ({"dry_run": True}, False, "dry-run"),
        ({"status": RunStatus.VALIDATED}, False, "status VALIDATED"),
        ({"planned_steps": []}, False, "informação suficiente"),
        ({"configuration_snapshot": None}, False, "configuração crítica"),
    ],
)
def test_assess_resume_follows_resume_rules(changes, resumable: bool, reason: str) -> None:
    state = FakeStateStore()
    preserved = _preserved_run(state)
    _store_copy(state, preserved, **changes)

    assessment = service(state=state).assess_resume("parent", "run-1")

    assert assessment.resumable is resumable
    assert reason in assessment.reason


def test_assess_resume_reports_changed_configuration() -> None:
    state = FakeStateStore()
    _preserved_run(state)
    app = service(state=state)
    app.config.installations["parent"].database_override = "different_database"

    assessment = app.assess_resume("parent", "run-1")

    assert assessment.resumable is False
    assert "configuração crítica diverge" in assessment.reason


def test_unreadable_manifest_is_listed_without_failing() -> None:
    class BrokenState(FakeStateStore):
        def load_manifest(self, installation_id: str, run_id: str) -> RunManifest:
            if run_id == "broken":
                raise ValueError("invalid json")
            return super().load_manifest(installation_id, run_id)

        def list_run_ids(self, installation_id: str) -> list[str]:
            return [*super().list_run_ids(installation_id), "broken"]

    state = BrokenState()
    _preserved_run(state)

    report = service(state=state).run_status("parent")

    broken = next(item for item in report.runs if item.run_id == "broken")
    assert broken.readable is False
    assert report.latest is not None and report.latest.run_id == "run-1"
    assessment = service(state=state).assess_resume("parent", "broken")
    assert assessment.resumable is False and "ilegível" in assessment.reason
