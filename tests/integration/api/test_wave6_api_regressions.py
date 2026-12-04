"""HTTP surface, HttpSkmClient, and query alias regressions for Wave 4-5 and Block 2."""

from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path
from typing import Any, cast

import pytest

from contracts.execution.harness import PEPPER, ExecSide
from contracts.execution.harness import exec_side as exec_side
from integration.api.test_adhoc_surfaces import _http as asgi_client
from security.api.harness import BASE
from skm.adapters.http_client.client import HttpSkmClient
from skm.bootstrap.host_services import build_host_storage
from skm.entrypoints.api.app import create_app
from skm.entrypoints.api.routes import MODULE_IDS
from skm.entrypoints.api.routing import build_route_table
from skm.modules.access.public import CreateToken, authenticate_token
from skm.modules.planning import public as planning
from skm.modules.workspace.public import GetProject, GetWorkspace
from skm.platform.config.secrets import SecretRef, SecretValue
from support.pg import clean_test_database as clean_test_database
from support.pg import pg_session as pg_session
from support.pg import test_database as test_database


def _mounted_client(
    side: ExecSide, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, HttpSkmClient]:
    token = cast("Any", side.client.dispatch(CreateToken(name="wave6-api-test")))

    def authenticate(secret: str) -> Any:
        with side.uow(readonly=True) as uow:
            return authenticate_token(uow, secret, pepper=PEPPER, now=side.clock.now())

    table = build_route_table(MODULE_IDS)
    app = create_app(
        cast("Any", side.app).__class__(
            **{
                **{f: getattr(side.app, f) for f in side.app.__dataclass_fields__},
                "authenticator": authenticate,
            }
        ),
        route_table=table,
        registry=side.app.bus._registry,
        schema_check=lambda: None,
        no_background=True,
    )
    http = asgi_client(app, monkeypatch, headers={"Authorization": f"Bearer {token.secret}"})
    skm_client = HttpSkmClient(
        BASE,
        SecretValue(SecretRef.parse("secret://env/SKM_TOKEN"), token.secret),
        table,
        spool_root=tmp_path / "spool",
        storage_budget=build_host_storage(tmp_path),
        min_free_bytes=0,
        http=http,
    )
    return http, skm_client


def test_http_aliases_multisegment_entities_idempotency_replayed_and_query_params(
    exec_side: ExecSide, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    http_cm, skm_client = _mounted_client(exec_side, tmp_path, monkeypatch)
    with http_cm as http, closing(skm_client):
        # 1. GetRevision 'current' and 'rN' aliases + multi-segment /entities/{ref}
        cur_rev = http.get(f"/api/v1/plans/{exec_side.plan1}/revisions/current")
        assert cur_rev.status_code == 200, cur_rev.text
        assert cur_rev.json()["revision_no"] >= 1
        r1 = http.get(f"/api/v1/plans/{exec_side.plan1}/revisions/r1")
        assert r1.status_code == 200, r1.text
        assert r1.json()["revision_id"] == str(exec_side.rev1)

        entities = http.get(
            f"/api/v1/plans/{exec_side.plan1}/entities",
            params={"revision_id": str(exec_side.rev1)},
        )
        assert entities.status_code == 200, entities.text
        unit_ref = next(
            (row["display_key"] for row in entities.json()["items"] if "/" in row["display_key"]),
            None,
        )
        assert unit_ref is not None
        entity = http.get(f"/api/v1/plans/{exec_side.plan1}/revisions/{exec_side.rev1}/entities/{unit_ref}")
        assert entity.status_code == 200, entity.text
        assert entity.json()["display_key"] == unit_ref

        # 2. Idempotency-Replayed header & HttpSkmClient.dispatch_with_meta
        cmd = planning.CreatePlan(project_id=exec_side.proj, title="Idempotent Replay Plan")
        first, replayed_1 = skm_client.dispatch_with_meta(cmd, idempotency_key="wave6-idem-key-1")
        second, replayed_2 = skm_client.dispatch_with_meta(cmd, idempotency_key="wave6-idem-key-1")
        assert replayed_1 is False
        assert replayed_2 is True
        assert cast("Any", first).plan_id == cast("Any", second).plan_id

        # 3. Block 2 query params on existing routes (Workspace/Project/Policy dict param)
        ws = http.get(f"/api/v1/workspaces/{exec_side.ws}")
        assert ws.status_code == 200, ws.text
        by_slug = skm_client.ask(GetWorkspace(slug=ws.json()["slug"]))
        assert cast("Any", by_slug).workspace_id == exec_side.ws
        project = http.get(f"/api/v1/projects/{exec_side.proj}").json()
        by_slugs = skm_client.ask(GetProject(workspace_slug=ws.json()["slug"], project_slug=project["slug"]))
        assert cast("Any", by_slugs).project_id == exec_side.proj
        ws_both = http.get(f"/api/v1/workspaces/{exec_side.ws}", params={"slug": ws.json()["slug"]})
        assert ws_both.status_code == 422, ws_both.text
        assert ws_both.json()["code"] == "SCHEMA_INVALID"
        eff_perm = http.get(
            "/api/v1/policy/effective",
            params={
                "scope_id": str(exec_side.proj),
                "role_layer": json.dumps({}),
                "interactive": "true",
            },
        )
        assert eff_perm.status_code == 200, eff_perm.text
