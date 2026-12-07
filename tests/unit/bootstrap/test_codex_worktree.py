"""Codex's linked-worktree compatibility never treats a marker as authority."""

from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from skm.adapters.git.repo_inspect import GitRepositoryInspector
from skm.bootstrap._codex_worktree import linked_worktree_root, worktree_hook_args
from skm.kernel.ids import ProjectId, RepositoryId, WorkspaceId
from skm.modules.workspace.domain.checkout_marker import marker_for
from skm.modules.workspace.domain.mount import MountName
from support.git_repo import add_worktree, init_git_repo


def test_linked_worktree_hint_is_limited_to_codex_and_regular_git_pointer(tmp_path: Path) -> None:
    root = tmp_path / "checkout"
    nested = root / "dir"
    nested.mkdir(parents=True)
    (root / ".git").write_text("gitdir: elsewhere\n")
    payload = ('{"cwd": "' + str(nested) + '"}').encode()
    assert linked_worktree_root(Namespace(target="codex"), payload) == root
    assert linked_worktree_root(Namespace(target="claude_code"), payload) is None
    assert linked_worktree_root(Namespace(target="codex"), b'{"cwd":"relative"}') is None
    assert linked_worktree_root(Namespace(target="codex"), b"not json") is None
    (root / ".git").unlink()
    (root / ".git").mkdir()
    assert linked_worktree_root(Namespace(target="codex"), payload) is None


def test_project_hint_cannot_redirect_across_distinct_git_repositories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = init_git_repo(tmp_path / "source")
    source.commit_file()
    other = init_git_repo(tmp_path / "other")
    other.commit_file()
    target_root = add_worktree(other.path, target=tmp_path / "target", branch="linked")
    source_id, target_id = ProjectId(uuid4()), ProjectId(uuid4())
    workspace_id, repo_id = WorkspaceId(uuid4()), RepositoryId(uuid4())
    instance_id = uuid4()
    GitRepositoryInspector().write_marker(
        target_root,
        marker=marker_for(
            instance_id=instance_id,
            workspace_id=workspace_id,
            project_id=target_id,
            repository_id=repo_id,
            mount_name=MountName("main"),
        ),
    )

    # Even identical repo and project markers cannot turn an unrelated primary into the bound source.
    GitRepositoryInspector().write_marker(
        other.path,
        marker=marker_for(
            instance_id=instance_id,
            workspace_id=workspace_id,
            project_id=source_id,
            repository_id=repo_id,
            mount_name=MountName("main"),
        ),
    )

    def bound(_ctx: Any, project_id: ProjectId, _mount: str) -> Any:
        return SimpleNamespace(
            repository_id=repo_id, local_locator=str(target_root if project_id == target_id else source.path)
        )

    monkeypatch.setattr("skm.modules.integrations.host.observe.resolve_checkout_for_mount", bound)
    ctx: Any = SimpleNamespace(instance_id=instance_id, gateways=SimpleNamespace(has=lambda _port: True))
    with pytest.raises(ValueError, match="binding does not match"):
        worktree_hook_args(ctx, Namespace(target="codex", project=str(source_id)), target_root)
