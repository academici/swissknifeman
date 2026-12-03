"""Route previews honor worker offers and review independence."""

from dataclasses import replace
from types import SimpleNamespace
from typing import Any, cast

from skm.kernel.error_codes import ErrorCode
from skm.kernel.errors import error_for
from skm.modules.execution.application import _stage_agent_helpers as routing
from skm.modules.execution.domain.step import RoleId, StepState
from skm.modules.execution.ports import OutputRepository, StageRepository
from skm.modules.planning import public as planning
from skm.modules.runtimes.public import HostRoute, HostRuntimeRepository
from unit.execution.application._support import _shared_side as _shared_side
from unit.execution.application._support import context
from unit.execution.application._support import side as side
from unit.execution.application.test_context_two_phase import agent_case


def test_stage_route_available_considers_fallback_in_worker_offer(side: Any, monkeypatch: Any) -> None:
    (run, task, attempt, _), _, _ = agent_case(side, monkeypatch)
    primary_route = vars(routing)["route_role"]  # Capture the fake installed by agent_case.

    def route_role(uow, gateways, request, **kwargs):
        result = cast(SimpleNamespace, primary_route(uow, gateways, request, **kwargs))
        installs = uow.repo(HostRuntimeRepository)
        (primary,) = installs.list_for_host(side.host1)
        for runtime_id in ("codex_cli", "fallback"):
            if runtime_id in request.worker_runtimes:
                return HostRoute(
                    **{**vars(result), "runtime_id": runtime_id},
                    model_class=request.model_class,
                    effort_flag=request.effort.value,
                    rejected=(),
                    degraded_details=(),
                    installation=replace(primary, runtime_id=runtime_id),
                    verification_context=None,
                )
        raise error_for(ErrorCode.CAPABILITY_UNAVAILABLE, "no offered route")

    monkeypatch.setattr(routing, "route_role", route_role)
    worker = SimpleNamespace(
        worker_id=side.worker1,
        host_id=side.host1,
        capabilities=SimpleNamespace(runtimes=("codex_cli", "fallback")),
    )
    with side.uow() as uow:
        ctx = context(side, uow, run, actor=side.worker1_client._actor)

        assert routing.stage_route_available(
            uow, ctx, run, task, attempt, worker, offered_runtimes=frozenset({"fallback"})
        )
        assert not routing.stage_route_available(
            uow, ctx, run, task, attempt, worker, offered_runtimes=frozenset()
        )


def test_review_routing_includes_the_current_output_producer_among_executor_authors(monkeypatch) -> None:
    def step(step_id, state, runtime, model):
        return SimpleNamespace(
            id=step_id,
            role=RoleId.EXECUTOR,
            state=state,
            route_snapshot={"resolved": {"runtime_id": runtime}},
            runtime_observation={
                "binding": {
                    "runtime_id": runtime,
                    "provider_reported_model": model,
                    "model_source": "provider_stream",
                }
            },
        )

    steps = (
        step("previous", StepState.SUCCEEDED, "cursor", "vendor/gpt-6-sol"),
        step("producer", StepState.FAILED, "claude_code", "sonnet"),
        step("unrelated", StepState.FAILED, "grok", "grok-4.5"),
    )
    spec = SimpleNamespace(review_requirement_for=lambda _: SimpleNamespace(independence="separate_runtime"))
    monkeypatch.setattr(planning, "get_revision_specification", lambda *_: spec)
    history = SimpleNamespace(entries=[SimpleNamespace(steps=steps)])
    repos = {
        StageRepository: SimpleNamespace(history=lambda _: history),
        OutputRepository: SimpleNamespace(get=lambda _: SimpleNamespace(produced_by_step_id="producer")),
    }
    uow = SimpleNamespace(repo=repos.__getitem__)
    fenced = SimpleNamespace(
        run=SimpleNamespace(revision_id="revision"),
        task=SimpleNamespace(spec_entity_id="entity"),
        attempt=SimpleNamespace(id="attempt", current_output_id="output"),
    )

    assert routing.observed_executor_routes(cast(Any, uow), fenced, RoleId.REVIEWER) == (
        frozenset({"cursor", "claude_code"}),
        frozenset({"gpt", "claude"}),
    )


def test_reviewer_effort_step_down_and_route_agent_edge_cases(  # noqa: PLR0915
    side: Any, monkeypatch: Any
) -> None:
    from datetime import UTC, datetime
    from uuid import uuid4

    from contracts.execution.seed_helpers import seed_output, seed_stage, seed_step
    from skm.modules.execution.domain.attempt import SelectedStage
    from skm.modules.execution.domain.ids import ReviewId
    from skm.modules.execution.domain.review import Freshness, Review, ReviewerKind, ReviewState, Verdict
    from skm.modules.execution.domain.workflow.stage_inputs import FeedbackRefs, StageMode
    from skm.modules.execution.ports import ReviewRepository
    from skm.modules.planning.domain.item import (
        Effort as PlanEffort,
    )
    from skm.modules.planning.domain.item import (
        ModelClass as PlanModelClass,
    )
    from skm.modules.planning.domain.item import (
        Route,
    )
    from skm.modules.runtimes.public import Effort, HostRoute, HostRuntimeRepository, ResumeAllowance

    (run, task, attempt, _), _, _ = agent_case(side, monkeypatch)
    seen_requests: list[Any] = []
    only_high_host = False

    def fake_route_role(uow, gateways, request, **kwargs):
        seen_requests.append(request)
        if only_high_host and request.effort is not Effort.HIGH:
            raise error_for(ErrorCode.CAPABILITY_UNAVAILABLE, "host_offer_unavailable")
        if request.explicit_runtime is not None and request.explicit_runtime in request.executor_runtimes:
            raise error_for(ErrorCode.CAPABILITY_UNAVAILABLE, "review_independence")
        installs = uow.repo(HostRuntimeRepository).list_for_host(side.host1)
        install = installs[0]
        return HostRoute(
            runtime_id=request.explicit_runtime or "claude_code",
            model=request.explicit_model or "claude-sonnet",
            model_class=request.model_class,
            effort=request.effort,
            effort_flag=request.effort.value,
            source="role_routing",
            degraded=frozenset(),
            rejected=(),
            catalog_digest="sha256:" + "1" * 64,
            operation=request.admission.operation,
            admission=request.admission,
            resume_allowance=ResumeAllowance(
                allowed=True, required=False, session_ref=None, reason="allowed"
            ),
            config_mode=request.config_mode,
            self_loads=(),
            context_window_tokens=200000,
            degraded_details=(),
            installation=replace(install, runtime_id=request.explicit_runtime or "claude_code"),
            verification_context=None,
            requested_route=None,
        )

    monkeypatch.setattr(routing, "route_role", fake_route_role)
    profile = SimpleNamespace(
        model_class="implementation",
        effort="high",
        required_capabilities=(),
        optional_capabilities=(),
        permissions=SimpleNamespace(policy_profile="read-only"),
        isolation="worktree",
    )
    perms = SimpleNamespace(network=SimpleNamespace(mode=SimpleNamespace(value="none")))
    worker = SimpleNamespace(
        worker_id=side.worker1,
        host_id=side.host1,
        capabilities=SimpleNamespace(runtimes=("codex_cli", "claude_code")),
    )
    manifest_id = side.make_final_manifest()
    with side.uow() as uow:
        out1 = seed_output(side, uow, attempt).id
        out2 = seed_output(side, uow, attempt, seq=2).id
        ctx = context(side, uow, run, actor=side.worker1_client._actor)
        fenced = SimpleNamespace(
            run=run,
            task=replace(task, review_rounds=1),
            attempt=replace(attempt, current_output_id=out1),
            worker=worker,
            now=side.clock.now(),
        )
        selected = SelectedStage(
            stage_id="review",
            stage_type="agent_review",
            mode=StageMode.NORMAL,
            round_no=1,
            params={},
            not_before=None,
            route_override=None,
            feedback_refs=FeedbackRefs(),
            input_output_id=out1,
            retry_of_id=None,
        )

        # 1. Round 1 (task.review_rounds == 1, no completed Review on attempt): stays HIGH.
        res1, _, req1 = routing.route_agent(uow, ctx, fenced, selected, RoleId.REVIEWER, profile, perms)
        assert res1.effort is Effort.HIGH
        assert req1.effort is Effort.HIGH

        # 2. Round 2+ (completed review on out1, now reviewing out2): steps down HIGH -> MEDIUM.
        stg1 = seed_stage(side, uow, attempt, stage_id="review", stage_type="agent_review")
        stp1 = seed_step(
            side,
            uow,
            attempt,
            stg1,
            manifest_id=manifest_id,
            role=RoleId.REVIEWER,
            admission={"min_class": "implementation"},
        )
        uow.repo(ReviewRepository).add(
            Review(
                id=ReviewId(uuid4()),
                workspace_id=run.workspace_id,
                run_id=run.id,
                task_id=task.id,
                attempt_id=attempt.id,
                output_id=out1,
                round_no=1,
                reviewer_kind=ReviewerKind.AGENT,
                reviewer_ref={"step_id": str(stp1.id)},
                profile_key="reviewer",
                profile_version_id=run.workflow_resource_version_id,
                audit_scope="full",
                state=ReviewState.COMPLETED,
                verdict=Verdict.RED,
                freshness=Freshness.FRESH,
                base_output_id=None,
                residual_risk="low",
                completed_at=datetime(2026, 1, 1, tzinfo=UTC),
            )
        )
        fenced2 = SimpleNamespace(**{**vars(fenced), "attempt": replace(attempt, current_output_id=out2)})
        selected2 = replace(selected, round_no=2, input_output_id=out2)
        res2, _, req2 = routing.route_agent(uow, ctx, fenced2, selected2, RoleId.REVIEWER, profile, perms)
        assert res2.effort is Effort.MEDIUM
        assert req2.effort is Effort.MEDIUM

        # 2b. Fallback to HIGH if host only offers HIGH.
        only_high_host = True
        res2_fb, _, _ = routing.route_agent(uow, ctx, fenced2, selected2, RoleId.REVIEWER, profile, perms)
        assert res2_fb.effort is Effort.HIGH
        only_high_host = False

        # 3. final=True and route_override preserve HIGH.
        res_final, _, _ = routing.route_agent(
            uow, ctx, fenced2, replace(selected2, params={"final": True}), RoleId.REVIEWER, profile, perms
        )
        assert res_final.effort is Effort.HIGH
        res_ov, _, _ = routing.route_agent(
            uow,
            ctx,
            fenced2,
            replace(selected2, route_override=SimpleNamespace(runtime_id="claude_code", model=None)),
            RoleId.REVIEWER,
            profile,
            perms,
        )
        assert res_ov.effort is Effort.HIGH

        # 4. Attempt 2 initial review after restart_task keeps HIGH despite task.review_rounds >= 1.
        fenced_att2 = SimpleNamespace(
            **{**vars(fenced), "attempt": replace(attempt, id=uuid4(), current_output_id=out1)}
        )
        res_att2, _, _ = routing.route_agent(uow, ctx, fenced_att2, selected, RoleId.REVIEWER, profile, perms)
        assert res_att2.effort is Effort.HIGH

        # 5 & 6. planned.effort="max" and planned.runtime with separate_runtime work cleanly.
        monkeypatch.setattr(
            routing,
            "task_route_and_contract",
            lambda *a, **kw: (
                Route(
                    runtime="codex_cli",
                    model=None,
                    model_class=PlanModelClass.IMPLEMENTATION,
                    effort=PlanEffort.MAX,
                    correction=None,
                ),
                "sha256:" + "2" * 64,
            ),
        )
        monkeypatch.setattr(
            routing,
            "observed_executor_routes",
            lambda _uow, _fenced, r, *a, **kw: (
                (frozenset({"codex_cli"}), frozenset())
                if r is RoleId.REVIEWER
                else (frozenset(), frozenset())
            ),
        )
        res_exec, _, _ = routing.route_agent(
            uow,
            ctx,
            fenced,
            replace(selected, stage_id="execute", stage_type="agent_step"),
            RoleId.EXECUTOR,
            profile,
            perms,
        )
        assert res_exec.effort is Effort.XHIGH
        assert res_exec.runtime_id == "codex_cli"

        res_rev_sep, _, req_rev_sep = routing.route_agent(
            uow, ctx, fenced2, selected2, RoleId.REVIEWER, profile, perms
        )
        assert req_rev_sep.explicit_runtime is None
        assert res_rev_sep.runtime_id == "claude_code"
