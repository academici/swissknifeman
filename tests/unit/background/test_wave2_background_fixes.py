"""Regression tests for Wave 2 background service fault isolation."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

import pytest

from skm.background.autopilot import Autopilot
from skm.background.learning_recompute import LearningRecompute
from skm.background.vault_push import VaultPush
from skm.kernel.error_codes import ErrorCode
from skm.kernel.errors import error_for
from skm.kernel.ids import ProjectId, ScopeId, WorkspaceId
from skm.kernel.scopes import ScopeKind, ScopeRecord
from skm.modules.access.generated.views import MembershipView, PrincipalKind, Role
from skm.modules.access.public import PrincipalView, WhoAmIView

_NOW = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


class _FixedClock:
    def now(self) -> datetime:
        return _NOW


class _SeqIds:
    def new_id(self):
        return uuid4()


def test_autopilot_tick_isolates_per_project_failures() -> None:
    p1, p2, p3 = ProjectId(uuid4()), ProjectId(uuid4()), ProjectId(uuid4())
    seen: list[str] = []

    class _Dto:
        @staticmethod
        def from_json(payload: dict[str, str]) -> dict[str, str]:
            return payload

    class _Registry:
        @staticmethod
        def command_by_name(_name: str) -> object:
            return type("Spec", (), {"dto": _Dto})()

    class _Bus:
        @staticmethod
        def dispatch(cmd: dict[str, str], **_kw: object) -> None:
            seen.append(cmd["project_id"])
            if cmd["project_id"] == str(p1):
                raise RuntimeError("boom p1")

    svc = Autopilot(
        _Bus(), registry=_Registry(), clock=_FixedClock(), ids=_SeqIds(), projects=lambda: (p1, p2, p3)
    )
    with pytest.raises(RuntimeError, match="boom p1"):
        svc.tick()
    assert seen == [str(p1), str(p2), str(p3)]


def test_learning_recompute_tick_isolates_per_workspace_failures() -> None:
    w1, w2 = ScopeId(uuid4()), ScopeId(uuid4())
    seen: list[str] = []
    batches = [
        [
            ScopeRecord(
                id=w1, kind=ScopeKind.WORKSPACE, parent_id=None, workspace_id=WorkspaceId(w1), created_at=_NOW
            ),
            ScopeRecord(
                id=w2, kind=ScopeKind.WORKSPACE, parent_id=None, workspace_id=WorkspaceId(w2), created_at=_NOW
            ),
        ],
        [],
    ]

    class _ScopeRepo:
        @staticmethod
        def list_scopes(**_kw: object) -> list[ScopeRecord]:
            return batches.pop(0)

    class _UoW:
        def __enter__(self) -> _UoW:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        @staticmethod
        def repo(_port: object) -> _ScopeRepo:
            return _ScopeRepo()

    class _Dto:
        @staticmethod
        def from_json(payload: dict[str, str]) -> dict[str, str]:
            return payload

    class _Registry:
        @staticmethod
        def command_by_name(_name: str) -> object:
            return type("Spec", (), {"dto": _Dto})()

    class _Bus:
        @staticmethod
        def dispatch(cmd: dict[str, str], **_kw: object) -> dict[str, int]:
            seen.append(cmd["workspace_id"])
            if cmd["workspace_id"] == str(w1):
                raise RuntimeError("boom w1")
            return {"recomputed": 3}

    svc = LearningRecompute(
        cast("Any", _Bus()),
        registry=cast("Any", _Registry()),
        clock=_FixedClock(),
        ids=_SeqIds(),
        uow_factory=lambda *_a, **_kw: _UoW(),  # type: ignore[arg-type]
    )
    with pytest.raises(RuntimeError, match="boom w1"):
        svc.tick()
    assert seen == [str(w1), str(w2)]


def test_vault_push_tick_drains_all_workspaces_despite_benign_missing_vault() -> None:
    w1, w2 = uuid4(), uuid4()
    pushed: list[str] = []
    identity = WhoAmIView(
        principal=PrincipalView(
            principal_id=uuid4(),
            kind=PrincipalKind.SERVICE,
            display_name="worker",
            state="active",
            created_at=_NOW,
            row_version=1,
            identities=(),
        ),
        token=None,
        memberships=(
            MembershipView(
                scope_id=w1,
                scope_kind="workspace",
                principal_id=uuid4(),
                display_name="w1",
                role=Role.MEMBER,
                granted_at=_NOW,
            ),
            MembershipView(
                scope_id=w2,
                scope_kind="workspace",
                principal_id=uuid4(),
                display_name="w2",
                role=Role.MEMBER,
                granted_at=_NOW,
            ),
        ),
        effective_permissions=(),
        modules={"exports": True},
        permissions_by_scope={},
        events_cursor=None,
    )

    def _push(workspace_id, _cancel):
        pushed.append(str(workspace_id))
        if workspace_id == w1:
            raise error_for(ErrorCode.EXPORT_VAULT_MISSING, "missing")
        return {"created": ["n1"], "has_more": False}

    svc = VaultPush(lambda _q: identity, _push, interval=10, log=lambda *_a, **_kw: None)
    try:
        res = svc.tick()
        assert res.processed == 1
        assert pushed == [str(w1), str(w2)]
    finally:
        svc.close()
