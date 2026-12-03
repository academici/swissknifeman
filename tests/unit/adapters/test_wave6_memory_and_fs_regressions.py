"""Regression tests for Memory deepcopy/parity, hookd stale socket, IPv6 NetworkPolicy, F-13 and F-15."""

from __future__ import annotations

import json
import os
import socket
import stat
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest

from skm.adapters.host_commands.subprocess_runner import SubprocessHostCommandRunner
from skm.adapters.integrations.hookd import _cleanup_stale_socket
from skm.adapters.memory.access.pairing import MemoryPairingRepository
from skm.adapters.memory.access.repositories import MemoryPrincipalRepository
from skm.adapters.memory.core.outbox import CLAIM_TTL, MemoryOutboxStore
from skm.adapters.memory.core.state import MemoryBackendState, OutboxRecord
from skm.adapters.memory.execution.assignments import MemoryOutputRepository
from skm.adapters.memory.execution.attempts_stages import MemoryStepRepository
from skm.adapters.memory.execution.budgets_decisions_effects import MemoryBudgetRepository
from skm.adapters.memory.execution.checks_reviews import MemoryCheckRepository
from skm.adapters.memory.execution.state import execution_state
from skm.adapters.memory.policy.repositories import MemoryToolIntentRepository
from skm.adapters.memory.runtimes.repositories import (
    MemoryHostModelAvailabilityRepository,
    MemoryHostRuntimeRepository,
)
from skm.adapters.memory.settings.repositories import (
    MemoryConfigEntryRepository,
    MemoryConfigHistoryRepository,
)
from skm.adapters.memory.workspace.state import workspace_state
from skm.adapters.postgres.runtimes.repositories import _snapshot_document
from skm.adapters.runtimes._cli_session.launch import read_bounded_private_file
from skm.adapters.runtimes._cli_session.probe import ProbeCacheKey
from skm.adapters.runtimes._cli_session.runtime import _ManagedSession
from skm.adapters.runtimes.codex.permissions import _allowlist_domains
from skm.adapters.runtimes.gemini_cli.detect import ProbedBinary
from skm.adapters.runtimes.gemini_cli.runtime import GeminiCliRuntime
from skm.kernel.error_codes import ErrorCode
from skm.kernel.errors import PreconditionFailed, ValidationFailed
from skm.kernel.ids import (
    AttemptId,
    ContextManifestId,
    EntityId,
    EventId,
    HostId,
    PlanId,
    PrincipalId,
    ProjectId,
    ResourceVersionId,
    RevisionId,
    RunId,
    ScopeId,
    TaskId,
    ToolIntentId,
    WorkerId,
    WorkspaceId,
)
from skm.kernel.isolation import IsolationProfile
from skm.kernel.scopes import ScopeKind, ScopeRef
from skm.modules.access.domain.pairing import PairingResult
from skm.modules.access.domain.token import TokenId
from skm.modules.execution.domain.attempt import Attempt, AttemptState
from skm.modules.execution.domain.budget import BudgetAccount, BudgetDimension
from skm.modules.execution.domain.check_execution import CheckExecution, CheckKind, CheckState
from skm.modules.execution.domain.ids import (
    CheckExecutionId,
    EnvironmentId,
    OutputId,
    StageRecordId,
    StepId,
)
from skm.modules.execution.domain.output import (
    DiffStats,
    Output,
    OutputManifest,
    OutputSource,
    manifest_digest,
)
from skm.modules.execution.domain.review_grouping import ReviewGrouping
from skm.modules.execution.domain.run import Run, RunKind, RunStatus
from skm.modules.execution.domain.session import RouteRef, SessionFingerprint
from skm.modules.execution.domain.stage_record import StageRecord, StageState
from skm.modules.execution.domain.step import AttemptStep, StepPurpose, StepState
from skm.modules.execution.domain.step import RoleId as StepRoleId
from skm.modules.execution.domain.workflow.stage_inputs import StageMode
from skm.modules.integrations.domain.checks.clients import check_gemini_cli_target
from skm.modules.integrations.domain.checks.context import DoctorContext, HygieneObservation
from skm.modules.integrations.domain.checks.hygiene import laravel_db_guard
from skm.modules.integrations.domain.target import TargetId
from skm.modules.policy.domain.network import NetworkMode, NetworkPolicy
from skm.modules.policy.domain.tool_intent import EffectKind, IntentState, RiskClass, ToolIntent
from skm.modules.runtimes.domain.catalog_records import WorkerModelSnapshot
from skm.modules.runtimes.domain.classes import Effort
from skm.modules.runtimes.domain.classes import RoleId as RuntimeRoleId
from skm.modules.runtimes.domain.installation import AuthState, RuntimeInstallation
from skm.modules.runtimes.domain.request import (
    AgentRequest,
    CommandRules,
    NetworkRules,
    PathRules,
    PermissionGrant,
    ProcessOwner,
    ProcessOwnership,
    ResultFormat,
    RuntimeLimits,
    SecretStr,
)
from skm.modules.runtimes.domain.result import ExitInfo, RuntimeResult
from skm.modules.runtimes.domain.usage import SubagentUsage, UsageReport, UsageStatus
from skm.modules.runtimes.public import SessionHandle
from skm.modules.settings.domain.entry import ConfigEntry, ConfigEntryId, EntryOp
from skm.modules.settings.domain.history import ChangeKind, HistoryRecord

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
DIGEST = "sha256:" + "a" * 64


def test_memory_repositories_isolate_mutable_values_with_deepcopy() -> None:
    backend = MemoryBackendState()
    ws = WorkspaceId(UUID("01900000-0000-7000-8000-000000000001"))
    scope_id = ScopeId(ws)
    scope = ScopeRef(ScopeKind.WORKSPACE, scope_id)
    actor = PrincipalId(UUID("01900000-0000-7000-8000-000000000003"))

    # Settings ConfigEntry + History
    cfg_repo = MemoryConfigEntryRepository(backend)
    payload: dict[str, Any] = {"nested": ["a"]}
    entry = ConfigEntry(
        id=ConfigEntryId(UUID("01900000-0000-7000-8000-000000000010")),
        scope=scope,
        key="app.k",
        op=EntryOp.SET,
        value=payload,
        locked=False,
        row_version=1,
        reason="test",
        created_by=actor,
        created_at=NOW,
        updated_at=NOW,
        updated_by=actor,
    )
    cfg_repo.add(entry)
    payload["nested"].append("mutated")
    loaded = cfg_repo.get(entry.id)
    assert loaded.value == {"nested": ["a"]}
    cast("dict[str, Any]", loaded.value)["nested"].append("mutated2")
    assert cfg_repo.get(entry.id).value == {"nested": ["a"]}

    hist_repo = MemoryConfigHistoryRepository(backend)
    old_v: dict[str, Any] = {"v": [1]}
    hist_repo.append(
        HistoryRecord(
            id=UUID("01900000-0000-7000-8000-000000000011"),
            entry_id=entry.id,
            scope_id=scope_id,
            key="app.k",
            change_kind=ChangeKind.UPDATED,
            old_op=EntryOp.SET,
            old_value=old_v,
            old_locked=False,
            new_op=EntryOp.SET,
            new_value={"v": [2]},
            new_locked=False,
            changed_at=NOW,
            actor_id=actor,
            reason="test",
            generation=1,
            request_id="req-1",
        )
    )
    old_v["v"].append(99)
    assert hist_repo.list(scope_id=scope_id, key="app.k", after=None, limit=10).items[0].old_value == {
        "v": [1]
    }

    # Policy ToolIntent
    intent_repo = MemoryToolIntentRepository(backend)
    args: dict[str, Any] = {"cmd": ["echo"]}
    intent = ToolIntent(
        id=ToolIntentId(UUID("01900000-0000-7000-8000-000000000020")),
        workspace_id=ws,
        scope_id=scope_id,
        subject_ref="step:1",
        actor_id=actor,
        kind=EffectKind.GIT_COMMIT,
        normalized_args=args,
        args_digest=DIGEST,
        risk=RiskClass.LOW,
        reason="need",
        state=IntentState.PROPOSED,
        denied_reason=None,
        created_at=NOW,
        expires_at=NOW + timedelta(minutes=5),
        row_version=1,
        receipt={"tag": ["x"]},
    )
    intent_repo.add(intent)
    args["cmd"].append("oops")
    stored_intent = intent_repo.get(intent.id)
    assert stored_intent is not None
    assert stored_intent.normalized_args == {"cmd": ["echo"]}

    # Runtimes installation & worker availability snapshot isolation
    rt_repo = MemoryHostRuntimeRepository(backend)
    host_id = HostId(UUID("01900000-0000-7000-8000-000000000030"))
    worker_id = WorkerId(UUID("01900000-0000-7000-8000-000000000031"))
    inst_details = {"mode": "fast"}
    inst = RuntimeInstallation(
        host_id=host_id,
        runtime_id="codex",
        version="1.0.0",
        binary_locator="/usr/bin/codex",
        auth_state=AuthState.OK,
        detected_at=NOW,
        details=inst_details,
    )
    rt_repo.upsert(inst)
    inst_details["mode"] = "leak"
    assert rt_repo.list_for_host(host_id)[0].details == {"mode": "fast"}

    avail_repo = MemoryHostModelAvailabilityRepository(backend)
    workspace_state(backend).workers[worker_id] = cast("Any", object())
    snap_details = {"mode": "snap"}
    avail_repo.replace_worker_snapshot(
        WorkerModelSnapshot(
            worker_id=worker_id,
            publisher_token_id=UUID("01900000-0000-7000-8000-000000000032"),
            observed_at=NOW,
            expires_at=NOW + timedelta(minutes=5),
            installations=(
                RuntimeInstallation(
                    host_id=host_id,
                    runtime_id="codex",
                    version="1.0.0",
                    binary_locator="/usr/bin/codex",
                    auth_state=AuthState.OK,
                    detected_at=NOW,
                    details=snap_details,
                ),
            ),
            offers=(),
        )
    )
    snap_details["mode"] = "leak"
    snap = avail_repo.worker_snapshot(worker_id)
    assert snap is not None
    assert snap.installations[0].details == {"mode": "snap"}


def test_memory_execution_step_deepcopy_and_budget_record_spend() -> None:
    backend = MemoryBackendState()
    proj_id = ProjectId(UUID("01900000-0000-7000-8000-000000000002"))
    # AttemptStep mutable metadata isolation
    run_id = RunId(UUID("01900000-0000-7000-8000-000000000021"))
    task_id = TaskId(UUID("01900000-0000-7000-8000-000000000022"))
    attempt_id = AttemptId(UUID("01900000-0000-7000-8000-000000000023"))
    stage_id = StageRecordId(UUID("01900000-0000-7000-8000-000000000041"))
    execution_state(backend).stages[stage_id] = StageRecord(
        id=stage_id,
        attempt_id=attempt_id,
        run_id=run_id,
        task_id=task_id,
        seq=1,
        stage_id="implement",
        stage_type="executor",
        round_no=1,
        mode=StageMode.NORMAL,
        retry_of_id=None,
        state=StageState.RUNNING,
        input_digest=DIGEST,
        outcome_kind=None,
        outcome=None,
        error_code=None,
        started_at=NOW,
        finished_at=None,
        fencing_token=1,
        runtime_started_at=NOW,
        process_identities=(),
        reused_from_step_id=None,
    )
    env_id = EnvironmentId(UUID("01900000-0000-7000-8000-000000000042"))
    manifest_id = ContextManifestId(UUID("01900000-0000-7000-8000-000000000043"))
    admission: dict[str, Any] = {"tags": ["ok"]}
    step_repo = MemoryStepRepository(backend)
    step = AttemptStep(
        id=StepId(UUID("01900000-0000-7000-8000-000000000040")),
        attempt_id=attempt_id,
        stage_record_id=stage_id,
        parent_step_id=None,
        seq=1,
        role=StepRoleId.EXECUTOR,
        purpose=StepPurpose.PRIMARY,
        runtime_id="codex",
        model="gpt-5",
        effort="medium",
        operation="new_implementation",
        admission=admission,
        route_source="plan_route",
        route_reason="default",
        context_manifest_id=manifest_id,
        session_mode="new",
        session_ref=None,
        session_fingerprint=SessionFingerprint(
            "codex",
            proj_id,
            env_id,
            StepRoleId.EXECUTOR,
            attempt_id,
            DIGEST,
            DIGEST,
            RouteRef("codex", "gpt-5", "medium"),
            None,
        ),
        session_fingerprint_digest=DIGEST,
        fresh_reason="first",
        state=StepState.STARTED,
        result=None,
        raw_result_file_version_id=None,
        repairs=(),
        schema_errors=(),
        usage=None,
        usage_so_far=None,
        process_identity=None,
        activity={"k": ["v"]},
        route_snapshot=None,
        runtime_observation=None,
        reuse_key=None,
        transcript_file_version_id=None,
        last_progress_at=NOW,
        error_code=None,
        started_at=NOW,
        finished_at=None,
    )
    step_repo.add(step)
    admission["tags"].append("mutated")
    assert step_repo.get(step.id).admission == {"tags": ("ok",)}

    # Budget record_spend invalid_ref + deduplication
    execution_state(backend).runs[run_id] = Run(
        id=run_id,
        workspace_id=WorkspaceId(UUID("01900000-0000-7000-8000-000000000001")),
        project_id=proj_id,
        kind=RunKind.PLAN,
        plan_id=PlanId(UUID("01900000-0000-7000-8000-000000000057")),
        revision_id=RevisionId(UUID("01900000-0000-7000-8000-000000000058")),
        revision_no=1,
        status=RunStatus.RUNNING,
        requested_by=PrincipalId(UUID("01900000-0000-7000-8000-000000000059")),
        readiness_report_id=None,
        audited_report_id=None,
        review_request_id=None,
        compiler_version=1,
        workflow_resource_version_id=ResourceVersionId(UUID("01900000-0000-7000-8000-000000000060")),
        review_grouping=ReviewGrouping("none", (), "medium", "off"),
        autopilot=False,
        queued=False,
        pause_reason=None,
        pause_source=None,
        stop_code=None,
        unmetered_at=None,
        row_version=1,
        created_at=NOW,
        started_at=NOW,
        finished_at=None,
    )
    budget_repo = MemoryBudgetRepository(backend)
    acct_id = UUID("01900000-0000-7000-8000-000000000050")
    budget_repo.add_accounts(
        (
            BudgetAccount(
                id=acct_id,
                run_id=run_id,
                scope="run",
                task_id=None,
                dimension=BudgetDimension.TOKENS,
                limit_value=Decimal(100),
                spent=Decimal(0),
                reserved=Decimal(0),
                row_version=1,
            ),
        )
    )
    with pytest.raises(ValidationFailed) as bad_ref:
        budget_repo.record_spend((UUID("01900000-0000-7000-8000-000000000099"),), Decimal(5))
    assert bad_ref.value.code is ErrorCode.INVALID_REFERENCE
    budget_repo.record_spend((acct_id, acct_id), Decimal(5))
    assert budget_repo.accounts_for(run_id, None, BudgetDimension.TOKENS)[0].spent == Decimal(5)


def test_memory_parity_guards_outbox_pairing_and_principal() -> None:
    backend = MemoryBackendState()
    ws = WorkspaceId(UUID("01900000-0000-7000-8000-000000000100"))
    proj = ProjectId(UUID("01900000-0000-7000-8000-000000000101"))
    run_id = RunId(UUID("01900000-0000-7000-8000-000000000102"))
    task_id = TaskId(UUID("01900000-0000-7000-8000-000000000103"))
    attempt_id = AttemptId(UUID("01900000-0000-7000-8000-000000000104"))
    output_id = OutputId(UUID("01900000-0000-7000-8000-000000000105"))
    spec_id = EntityId(UUID("01900000-0000-7000-8000-000000000106"))

    exec_state = execution_state(backend)
    exec_state.runs[run_id] = Run(
        id=run_id,
        workspace_id=ws,
        project_id=proj,
        kind=RunKind.PLAN,
        plan_id=PlanId(UUID("01900000-0000-7000-8000-000000000107")),
        revision_id=RevisionId(UUID("01900000-0000-7000-8000-000000000108")),
        revision_no=1,
        status=RunStatus.RUNNING,
        requested_by=PrincipalId(UUID("01900000-0000-7000-8000-000000000109")),
        readiness_report_id=None,
        audited_report_id=None,
        review_request_id=None,
        compiler_version=1,
        workflow_resource_version_id=ResourceVersionId(UUID("01900000-0000-7000-8000-000000000110")),
        review_grouping=ReviewGrouping("none", (), "medium", "off"),
        autopilot=False,
        queued=False,
        pause_reason=None,
        pause_source=None,
        stop_code=None,
        unmetered_at=None,
        row_version=1,
        created_at=NOW,
        started_at=NOW,
        finished_at=None,
    )

    # CheckRepository.reusable tolerates None finished_at
    exec_state.checks[CheckExecutionId(UUID("01900000-0000-7000-8000-000000000111"))] = CheckExecution(
        id=CheckExecutionId(UUID("01900000-0000-7000-8000-000000000111")),
        workspace_id=ws,
        run_id=run_id,
        task_id=task_id,
        attempt_id=attempt_id,
        output_id=output_id,
        check_spec_id=spec_id,
        check_key="lint",
        kind=CheckKind.COMMAND,
        required=True,
        state=CheckState.PASSED,
        exit_code=0,
        summary="ok",
        error_code=None,
        reused_from_id=None,
        fingerprint=DIGEST,
        started_at=NOW,
        finished_at=None,
        round_no=1,
    )
    assert MemoryCheckRepository(backend).reusable(ws, proj, DIGEST, spec_id) is not None

    # StepRepository.touch_progress refuses non-STARTED step
    stage_id = StageRecordId(UUID("01900000-0000-7000-8000-000000000113"))
    exec_state.stages[stage_id] = StageRecord(
        id=stage_id,
        attempt_id=attempt_id,
        run_id=run_id,
        task_id=task_id,
        seq=1,
        stage_id="implement",
        stage_type="executor",
        round_no=1,
        mode=StageMode.NORMAL,
        retry_of_id=None,
        state=StageState.RUNNING,
        input_digest=DIGEST,
        outcome_kind=None,
        outcome=None,
        error_code=None,
        started_at=NOW,
        finished_at=None,
        fencing_token=1,
        runtime_started_at=NOW,
        process_identities=(),
        reused_from_step_id=None,
    )
    step = AttemptStep(
        id=StepId(UUID("01900000-0000-7000-8000-000000000112")),
        attempt_id=attempt_id,
        stage_record_id=stage_id,
        parent_step_id=None,
        seq=1,
        role=StepRoleId.EXECUTOR,
        purpose=StepPurpose.PRIMARY,
        runtime_id="codex",
        model="gpt-5",
        effort="low",
        operation="new_implementation",
        admission={},
        route_source="plan_route",
        route_reason="default",
        context_manifest_id=ContextManifestId(UUID("01900000-0000-7000-8000-000000000114")),
        session_mode="new",
        session_ref=None,
        session_fingerprint=SessionFingerprint(
            "codex",
            proj,
            EnvironmentId(UUID("01900000-0000-7000-8000-000000000115")),
            StepRoleId.EXECUTOR,
            attempt_id,
            DIGEST,
            DIGEST,
            RouteRef("codex", "gpt-5", "low"),
            None,
        ),
        session_fingerprint_digest=DIGEST,
        fresh_reason="first",
        state=StepState.SUCCEEDED,
        result=None,
        raw_result_file_version_id=None,
        repairs=(),
        schema_errors=(),
        usage=None,
        usage_so_far=None,
        process_identity=None,
        activity={},
        route_snapshot=None,
        runtime_observation=None,
        reuse_key=None,
        transcript_file_version_id=None,
        last_progress_at=NOW,
        error_code=None,
        started_at=NOW,
        finished_at=NOW,
    )
    MemoryStepRepository(backend).add(step)
    with pytest.raises(PreconditionFailed):
        MemoryStepRepository(backend).touch_progress(step.id, NOW, usage_so_far=None, identity=None)

    # OutputRepository.add refuses terminal attempt
    exec_state.attempts[attempt_id] = Attempt(
        id=attempt_id,
        run_id=run_id,
        task_id=task_id,
        workspace_id=ws,
        attempt_no=1,
        state=AttemptState.COMPLETED,
        worker_id=None,
        host_id=None,
        environment_id=None,
        current_output_id=None,
        executor_route=None,
        continuation=None,
        started_at=NOW,
        finished_at=NOW,
        end_reason="ACCEPTED",
    )
    manifest = OutputManifest("skm-output-v2", (), (), DIGEST, (), (), None, DiffStats(0, 0, 0), True)
    with pytest.raises(PreconditionFailed):
        MemoryOutputRepository(backend).add(
            Output(
                id=OutputId(UUID("01900000-0000-7000-8000-000000000116")),
                attempt_id=attempt_id,
                task_id=task_id,
                run_id=run_id,
                seq=1,
                source=OutputSource.EXECUTOR,
                manifest=manifest,
                manifest_digest=manifest_digest(manifest),
                sealed_at=NOW,
                produced_by_step_id=step.id,
            )
        )

    # Outbox CLAIM_TTL=300s & 2000-char error truncation
    assert timedelta(seconds=300) == CLAIM_TTL
    outbox = MemoryOutboxStore(backend)
    oid = UUID("01900000-0000-7000-8000-000000000117")
    backend.core.outbox[oid] = OutboxRecord(
        id=oid,
        event_id=EventId(UUID("01900000-0000-7000-8000-000000000118")),
        destination="sse",
        workspace_id=None,
        created_at=NOW,
        available_at=NOW,
    )
    (claimed,) = outbox.claim(destination="sse", relay_id="r1", now=NOW, limit=1)
    assert outbox.mark_failed(claimed.id, relay_id="r1", next_at=NOW, error="x" * 2500, dead=False)
    assert len(backend.core.outbox[oid].last_error or "") == 2000

    # PairingRepository.consume & PrincipalRepository.set_first_password
    pairing_repo = MemoryPairingRepository(backend)
    with pytest.raises(PreconditionFailed) as pairing_err:
        pairing_repo.consume(
            UUID("01900000-0000-7000-8000-000000000119"),
            PairingResult(
                principal_id=PrincipalId(UUID("01900000-0000-7000-8000-000000000120")),
                token_id=TokenId(UUID("01900000-0000-7000-8000-000000000121")),
                worker_id=None,
            ),
            NOW,
        )
    assert pairing_err.value.code is ErrorCode.INVALID_TRANSITION
    assert (
        MemoryPrincipalRepository(backend).set_first_password(
            PrincipalId(UUID("01900000-0000-7000-8000-000000000120")), b"hash"
        )
        is False
    )


def test_f13_f15_ipv6_network_policy_and_hookd_stale_socket(tmp_path: Path) -> None:
    # IPv6 NetworkPolicy & Codex allowlist formatting
    policy = NetworkPolicy(
        NetworkMode.ALLOWLIST,
        (frozenset({"[2001:db8::1]:443", "::1"}),),
    )
    assert policy.allows("2001:db8::1", 443) is True
    assert policy.allows("::1", 80) is True
    assert policy.allows("2001:db8::2", 443) is False
    assert sorted(_allowlist_domains(("[2001:db8::1]:443", "api.github.com:443"))) == [
        "2001:db8::1",
        "api.github.com",
    ]

    # F-13: gemini_cli layer check + laravel BeforeTool/beforeShellExecution + pure-Python which
    invalid_gemini = DoctorContext(
        target=TargetId.GEMINI_CLI,
        layers=({"layer": "project", "path": ".gemini/settings.json", "exists": True, "valid": False},),
    )
    gemini_results = check_gemini_cli_target(invalid_gemini)
    assert gemini_results[0].level == "error"

    gemini_laravel = DoctorContext(
        target=TargetId.GEMINI_CLI,
        layers=(
            {
                "layer": "project",
                "path": ".gemini/settings.json",
                "exists": True,
                "valid": True,
                "data": {
                    "hooks": {
                        "BeforeTool": [
                            {
                                "matcher": "run_shell_command",
                                "hooks": [
                                    {"type": "command", "command": "skm-hook --surface security.safe_dirs"}
                                ],
                            }
                        ]
                    }
                },
            },
        ),
        hygiene=HygieneObservation(files={"composer.json": '{"require": {"laravel/framework": "^11"}}'}),
    )
    assert laravel_db_guard(gemini_laravel)[0].level == "ok"

    cursor_laravel = DoctorContext(
        target=TargetId.CURSOR,
        layers=(
            {
                "layer": "hooks",
                "path": ".cursor/hooks.json",
                "exists": True,
                "valid": True,
                "data": {
                    "hooks": {
                        "beforeShellExecution": [
                            {"command": "skm-hook --surface security.safe_dirs"},
                        ]
                    }
                },
            },
        ),
        hygiene=HygieneObservation(files={"composer.json": '{"require": {"laravel/framework": "^11"}}'}),
    )
    assert laravel_db_guard(cursor_laravel)[0].level == "ok"

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tool = bin_dir / "fake-tool"
    tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(tool, 0o700)
    lookup = SubprocessHostCommandRunner().run(
        ("which", "--", "fake-tool"),
        cwd=tmp_path,
        env={"PATH": str(bin_dir)},
        stdin=b"",
        timeout_ms=5000,
    )
    assert lookup.exit_code == 0
    assert "fake-tool" in lookup.stdout.decode()

    # F-15: bounded O_NOFOLLOW private file reader + Gemini CLI 0o600 atomic_write
    normal = tmp_path / "cred.json"
    normal.write_bytes(b'{"token":"ok"}')
    assert read_bounded_private_file(normal) == b'{"token":"ok"}'

    symlink = tmp_path / "cred-link.json"
    symlink.symlink_to(normal)
    with pytest.raises(ValidationFailed):
        read_bounded_private_file(symlink)

    huge = tmp_path / "huge.json"
    huge.write_bytes(b"a" * 2048)
    with pytest.raises(ValidationFailed):
        read_bounded_private_file(huge, max_bytes=1024)

    workdir = tmp_path / "work"
    step_dir = tmp_path / "step"
    workdir.mkdir()
    step_dir.mkdir()
    req = AgentRequest(
        request_id="r1",
        runtime_id="gemini_cli",
        model="gemini-2.5-pro",
        effort=Effort.MEDIUM,
        role=RuntimeRoleId.EXECUTOR,
        rendered_prompt="hello",
        prompt_digest=DIGEST,
        result_format=ResultFormat.TEXT,
        result_schema_urn=None,
        workdir=str(workdir),
        permissions=PermissionGrant(
            PathRules((), ()),
            PathRules((), ()),
            CommandRules("any", (), (), ()),
            NetworkRules("none", ()),
            frozenset(),
            frozenset(),
        ),
        isolation_profile=IsolationProfile.NONE,
        process_owner=ProcessOwner(
            UUID("01900000-0000-7000-8000-000000000201"),
            UUID("01900000-0000-7000-8000-000000000202"),
            UUID("01900000-0000-7000-8000-000000000203"),
            UUID("01900000-0000-7000-8000-000000000204"),
            "step",
            UUID("01900000-0000-7000-8000-000000000205"),
            "nonce-0123456789abcdef",
            str(tmp_path / "owner-id"),
        ),
        config_mode="isolated",
        client_home=str(step_dir / "home"),
        resume_session_ref=None,
        session_policy="ephemeral",
        env_allowlist=(),
        extra_env={},
        secret_env={"GEMINI_API_KEY": SecretStr("secret-key")},
        mcp_servers=(),
        limits=RuntimeLimits(30, 10, 10, None, 1024 * 1024),
        labels={},
    )
    runtime = GeminiCliRuntime(environ={"PATH": os.defpath})
    runtime._build_launch(
        req,
        ProbedBinary(
            cache_key=ProbeCacheKey("/bin/true", DIGEST, "1.0.0", "linux", "1", DIGEST),
            binary_locator="/bin/true",
            version="1.0.0",
            missing_required_flags=(),
        ),
        step_dir=step_dir,
        ownership=ProcessOwnership(req.process_owner, "pgroup_best_effort", "gemini_cli/executor"),
    )
    assert stat.S_IMODE((step_dir / "gemini-home" / "settings.json").stat().st_mode) == 0o600

    # hookd stale socket cleanup
    sock_dir = tmp_path / "hd"
    sock_dir.mkdir(mode=0o700)
    sock_path = sock_dir / "hookd.sock"
    old_umask = os.umask(0o177)
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.bind(str(sock_path))
    finally:
        os.umask(old_umask)
    dir_fd = os.open(sock_dir, os.O_RDONLY)
    try:
        assert _cleanup_stale_socket(dir_fd, str(sock_path)) is True
        assert not sock_path.exists()
    finally:
        os.close(dir_fd)


def test_runtime_cancel_after_result_and_snapshot_omits_null_binary_locator() -> None:
    runtime = GeminiCliRuntime(environ={"PATH": os.defpath})
    handle = SessionHandle("gemini_cli", "req-cancel-after-result", 123, 1, NOW, None)
    fake_res = RuntimeResult(
        outcome="completed",
        final_text="ok",
        structured=None,
        session_ref=None,
        model="gemini-2.5-pro",
        usage=UsageReport(
            0, 0, None, None, None, None, UsageStatus.REPORTED, "native", SubagentUsage(False, True)
        ),
        failure=None,
        exit=ExitInfo(0, None, False, 1),
        lingered=False,
        denials=(),
        api_retries=0,
        transcript_path=None,
        stderr_path=None,
    )
    runtime._sessions[handle.request_id] = _ManagedSession(
        handle=handle,
        requested_model="gemini-2.5-pro",
        cli_session=cast("Any", SimpleNamespace(result=lambda: fake_res)),
        cancel_event=threading.Event(),
        done=True,
    )
    assert runtime.result(handle) is fake_res
    cancel = runtime.cancel(handle, grace_seconds=1.0)
    assert cancel.stopped is True
    assert cancel.signal_used is None

    host_id = HostId(UUID("01900000-0000-7000-8000-000000000301"))
    snap = json.loads(
        _snapshot_document(
            WorkerModelSnapshot(
                worker_id=WorkerId(UUID("01900000-0000-7000-8000-000000000302")),
                publisher_token_id=UUID("01900000-0000-7000-8000-000000000303"),
                observed_at=NOW,
                expires_at=NOW + timedelta(minutes=5),
                installations=(
                    RuntimeInstallation(host_id, "codex", "0.165.0", None, AuthState.OK, NOW, {}),
                    RuntimeInstallation(
                        host_id, "claude_code", "1.0.0", "/bin/claude", AuthState.OK, NOW, {}
                    ),
                ),
                offers=(),
            )
        )
    )
    assert "binary_locator" not in snap["installations"][0]
    assert snap["installations"][1]["binary_locator"] == "/bin/claude"
