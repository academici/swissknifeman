"""Regression tests for Wave 2 application_bus fixes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

from fakes.demo_module import Echo
from skm.application_bus._outbox_delivery import _dead_reason
from skm.application_bus.bus import Bus
from skm.application_bus.client import EmbeddedClient
from skm.application_bus.ports import OutboxItem, OutboxStore
from skm.kernel.actor import Actor, PrincipalKind
from skm.kernel.events import EventEnvelope
from skm.kernel.ids import EventId, ProjectId, WorkspaceId
from skm.kernel.ports_uow import RequestMeta, Surface
from support.backend import MemoryTestBackend


def test_embedded_client_meta_preserves_explicit_idempotency_key() -> None:
    backend = MemoryTestBackend()
    try:
        actor = Actor(backend.seed.principal_id, PrincipalKind.HUMAN, "user")
        base_meta = RequestMeta("req-1", Surface.CLI, None, backend.clock.now())
        client = EmbeddedClient(
            cast("Bus", backend.app()),
            actor=actor,
            clock=backend.clock,
            ids=backend.ids,
            surface=Surface.CLI,
            events=lambda: backend.uow(readonly=True),  # type: ignore[arg-type]
            client_label="test",
        )
        derived = client.for_request(base_meta)._meta("explicit-key")
        assert derived.request_id == "req-1"
        assert derived.idempotency_key == "explicit-key"
        with_existing = EmbeddedClient(
            cast("Bus", backend.app()),
            actor=actor,
            clock=backend.clock,
            ids=backend.ids,
            surface=Surface.CLI,
            events=lambda: backend.uow(readonly=True),  # type: ignore[arg-type]
            client_label="test",
        ).for_request(RequestMeta("req-2", Surface.CLI, "kept-key", backend.clock.now()))
        assert with_existing._meta("other").idempotency_key == "kept-key"
    finally:
        backend.close()


def test_project_events_advances_cursor_past_foreign_project_events() -> None:
    ws_id = WorkspaceId(uuid4())
    proj_a = ProjectId(uuid4())
    proj_b = ProjectId(uuid4())
    calls = 0

    class _Reader:
        def __enter__(self) -> _Reader:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def repo(self, _port: object) -> _Reader:
            return self

        def after_workspace_seq(
            self, _ws: WorkspaceId, after: int, *, types: frozenset[str] | None = None, limit: int = 200
        ) -> tuple[EventEnvelope, ...]:
            nonlocal calls
            calls += 1
            now = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
            if calls == 1:
                return (
                    EventEnvelope(
                        id=EventId(uuid4()),
                        type="urn:skm:demo:event:echoed:v1",
                        schema_version=1,
                        workspace_id=ws_id,
                        stream_kind="project",
                        stream_id=proj_a,
                        stream_seq=1,
                        workspace_seq=10,
                        global_position=None,
                        actor_id=None,
                        request_id=None,
                        correlation_id="c1",
                        causation_id=None,
                        occurred_at=now,
                        recorded_at=now,
                        payload={"project_id": str(proj_a)},
                    ),
                )
            if calls == 2 and after == 10:
                return (
                    EventEnvelope(
                        id=EventId(uuid4()),
                        type="urn:skm:demo:event:echoed:v1",
                        schema_version=1,
                        workspace_id=ws_id,
                        stream_kind="project",
                        stream_id=proj_b,
                        stream_seq=1,
                        workspace_seq=11,
                        global_position=None,
                        actor_id=None,
                        request_id=None,
                        correlation_id="c2",
                        causation_id=None,
                        occurred_at=now,
                        recorded_at=now,
                        payload={"project_id": str(proj_b)},
                    ),
                )
            return ()

    backend = MemoryTestBackend()
    try:
        client = EmbeddedClient(
            cast("Bus", backend.app()),
            actor=Actor(backend.seed.principal_id, PrincipalKind.HUMAN, "user"),
            clock=backend.clock,
            ids=backend.ids,
            surface=Surface.CLI,
            events=_Reader,  # type: ignore[arg-type]
            client_label="test",
        )
        events = list(client.project_events(project_id=proj_b, workspace_id=ws_id, after=0, wait_seconds=1.0))
        assert [e.workspace_seq for e in events] == [11]
    finally:
        backend.close()


def test_outbox_visibility_timeout_and_last_error_fast_path() -> None:
    backend = MemoryTestBackend()
    try:
        backend.app().dispatch(Echo(workspace_id=backend.seed.workspace_id, text="hi"))
        now = backend.clock.now()
        with backend.uow() as uow:
            store = uow.repo(OutboxStore)
            first = store.claim(
                destination="sse",
                relay_id="r1",
                now=now,
                limit=10,
                visibility_timeout=timedelta(seconds=5),
            )
            assert len(first) == 1
            too_soon = store.claim(
                destination="sse",
                relay_id="r2",
                now=now + timedelta(seconds=3),
                limit=10,
                visibility_timeout=timedelta(seconds=5),
            )
            assert too_soon == ()
            reclaimed = store.claim(
                destination="sse",
                relay_id="r2",
                now=now + timedelta(seconds=6),
                limit=10,
                visibility_timeout=timedelta(seconds=5),
            )
            assert len(reclaimed) == 1

        item = OutboxItem(
            id=uuid4(),
            event_id=EventId(uuid4()),
            destination="hook:test",
            attempts=3,
            delivery_generation=1,
            claimed_at=now,
            last_error="boom | on_dead_failed: timeout",
        )
        assert _dead_reason(SimpleNamespace(), item) == "boom"  # type: ignore[arg-type]
    finally:
        backend.close()
