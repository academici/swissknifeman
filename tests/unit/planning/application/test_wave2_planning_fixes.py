"""Regression tests for Wave 2 planning fixes."""

from __future__ import annotations

import copy
from typing import Any, cast

import pytest

from skm.kernel.error_codes import ErrorCode
from skm.kernel.errors import ValidationFailed
from skm.kernel.ids import EntityId
from skm.kernel.ports_uow import RequestMeta, Surface
from skm.modules.planning.generated.commands import CreatePlan, OpenDraft, PublishRevision, SaveDraft
from skm.modules.planning.generated.queries import ListPlans, ValidateDraft
from skm.modules.planning.ports import PlanningQueries, PlanRepository, RevisionRepository

from .test_queries import _base_spec_doc
from .test_queries import mem_h as mem_h


def test_validate_draft_rejects_float_and_supports_readonly_queries(mem_h: Any) -> None:
    p1 = mem_h.client.dispatch(
        CreatePlan(project_id=mem_h.proj, title="Validate Float"), idempotency_key="idem-p1"
    )
    d1 = mem_h.client.dispatch(OpenDraft(plan_id=p1.plan_id), idempotency_key="idem-d1")
    doc = copy.deepcopy(_base_spec_doc())
    doc["extensions"] = {"score": 1.5}
    with pytest.raises(ValidationFailed) as exc_info:
        mem_h.client.ask(
            ValidateDraft(
                plan_id=p1.plan_id,
                draft_id=d1.draft_id,
                expected_edit_version=d1.edit_version,
                document=doc,
            )
        )
    assert exc_info.value.code is ErrorCode.SCHEMA_INVALID

    saved = mem_h.client.dispatch(
        SaveDraft(
            plan_id=p1.plan_id,
            draft_id=d1.draft_id,
            expected_edit_version=d1.edit_version,
            document=cast("Any", _base_spec_doc()),
        ),
        idempotency_key="idem-save",
    )
    rev = mem_h.client.dispatch(
        PublishRevision(
            plan_id=p1.plan_id,
            draft_id=d1.draft_id,
            expected_edit_version=saved.edit_version,
            expected_content_digest=saved.document_digest,
            reason="rev1",
        ),
        idempotency_key="idem-pub",
    )
    _ = rev
    p2 = mem_h.client.dispatch(CreatePlan(project_id=mem_h.proj, title="Plan Two"), idempotency_key="idem-p2")
    meta = RequestMeta("req_" + "1" * 26, Surface.CLI, None, mem_h.clock.now())
    with mem_h.app.uow_factory(meta, readonly=True) as uow:
        queries = uow.repo(PlanningQueries)
        plans = uow.repo(PlanRepository)
        assert plans.find_review_requests_plan(mem_h.proj, for_update=False) is None
        phase_id = EntityId(next(iter(uow.repo(RevisionRepository).identities(p1.plan_id).keys())))
        assert queries.first_revision_no_of_member(p1.plan_id, phase_id) == 1
        assert queries.foreign_entity_ids_in_workspace(
            mem_h.ws, p2.plan_id, frozenset({phase_id})
        ) == frozenset({phase_id})
        assert (
            queries.foreign_entity_ids_in_workspace(mem_h.ws, p1.plan_id, frozenset({phase_id}))
            == frozenset()
        )

    listed = mem_h.client.ask(ListPlans(project_id=mem_h.proj, purpose="all"))
    assert len(listed.items) >= 2
