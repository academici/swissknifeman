"""PostgreSQL regression tests for Wave 3/6 fixes (transaction isolation without premature commit)."""

from __future__ import annotations

from typing import Any, cast
from uuid import UUID

import psycopg
import pytest

from skm.adapters.postgres.access.repositories import PostgresPrincipalRepository
from skm.adapters.postgres.context.research import PostgresResearchRepository
from skm.adapters.postgres.core.scopes import PostgresScopeRegistry
from skm.adapters.postgres.workspace.projects import PostgresProjectRepository
from skm.adapters.postgres.workspace.workspaces import PostgresWorkspaceRepository
from skm.kernel.actor import PrincipalKind
from skm.kernel.ids import PrincipalId, ProjectId, ScopeId, WorkspaceId
from skm.kernel.json_types import JsonObject
from skm.kernel.scopes import ScopeKind
from skm.modules.access.domain.principal import Principal, PrincipalState
from skm.modules.context.domain.research import result_to_json
from skm.modules.workspace.domain.project import new_project
from skm.modules.workspace.domain.slug import Slug
from skm.modules.workspace.domain.workspace import new_workspace
from support.pg import TestDatabase
from support.pg import clean_test_database as clean_test_database
from support.pg import pg_session as pg_session
from support.pg import test_database as test_database
from unit.context.research_support import NOW, normalized

pytestmark = pytest.mark.pg


def test_postgres_research_add_results_rolls_back_without_premature_commit(
    clean_test_database: TestDatabase,
) -> None:
    """``add_results`` must use the caller's transaction so rollback leaves 0 rows visible."""
    ws_id = WorkspaceId(UUID("01900000-0000-7000-8000-000000000901"))
    proj_id = ProjectId(UUID("01900000-0000-7000-8000-000000000902"))
    owner = PrincipalId(UUID("01900000-0000-7000-8000-000000000903"))
    payload: JsonObject = {
        **result_to_json(normalized()),
        "workspace_id": str(ws_id),
        "project_id": str(proj_id),
        "requested_by": str(owner),
        "query_text": "Research query rollback check",
        "depth": "standard",
        "max_documents": 10,
        "created_at": NOW.isoformat(),
    }
    payload["documents"] = [
        {**cast("dict[str, Any]", doc), "provenance": {"source": "docs"}}
        for doc in cast("list[Any]", payload["documents"])
    ]
    query_id = UUID(str(payload["query_id"]))

    with psycopg.connect(clean_test_database.dsn, autocommit=False) as conn:
        PostgresPrincipalRepository(conn).add(
            Principal(
                id=owner,
                kind=PrincipalKind.HUMAN,
                display_name="Research Owner",
                state=PrincipalState.ACTIVE,
                row_version=1,
                created_at=NOW,
                created_by=None,
            )
        )
        registry = PostgresScopeRegistry(conn)
        instance_id = registry.instance().id
        registry.create(ScopeId(ws_id), ScopeKind.WORKSPACE, parent=instance_id, workspace_id=ws_id)
        PostgresWorkspaceRepository(conn).add(
            new_workspace(workspace_id=ws_id, slug=Slug("research-ws"), title="Research WS", now=NOW)
        )
        registry.create(ScopeId(proj_id), ScopeKind.PROJECT, parent=ScopeId(ws_id), workspace_id=ws_id)
        PostgresProjectRepository(conn).add(
            new_project(
                project_id=proj_id,
                workspace_id=ws_id,
                slug=Slug("research-proj"),
                title="Research Proj",
                description="PG rollback test",
                now=NOW,
            )
        )
        conn.commit()

        repo = PostgresResearchRepository(conn)
        repo.add_results((payload,))
        assert repo.get(str(query_id))["query_id"] == str(query_id)
        conn.rollback()

    with psycopg.connect(clean_test_database.dsn, autocommit=True) as observer:
        row = observer.execute(
            "SELECT count(*) FROM skm_context.research_queries WHERE id = %s",
            (query_id,),
        ).fetchone()
        assert row == (0,)
