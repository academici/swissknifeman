"""Resolve Codex's primary-checkout hook registrations for a verified linked worktree.

Codex can load a primary checkout's hooks while running in a linked worktree. A checkout marker is only a
hint: both projects, their live machine bindings, their marker identities, their Git common directory, and
their complete native hook registrations must agree before the project selector can be changed.
"""

from __future__ import annotations

import json
import stat
from argparse import Namespace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import UUID

if TYPE_CHECKING:
    from skm.application_bus.host import HostContext
    from skm.modules.workspace.public import CheckoutMarker

__all__ = ["linked_worktree_root", "worktree_hook_args", "worktree_projection_status"]


def linked_worktree_root(args: Namespace, raw: bytes) -> Path | None:
    """Return a candidate only for Codex cwd under a linked Git worktree."""
    if args.target != "codex" or len(raw) > 1_048_576:
        return None
    try:
        payload: object = json.loads(raw)
        cwd = cast("dict[str, Any]", payload).get("cwd") if isinstance(payload, dict) else None
        if not isinstance(cwd, str) or not cwd.startswith("/") or "\0" in cwd:
            return None
        path = Path(cwd)
        for root in (path, *path.parents):
            try:
                mode = (root / ".git").lstat().st_mode
            except FileNotFoundError:
                continue
            return root if stat.S_ISREG(mode) else None
    except (OSError, ValueError, RecursionError):
        return None
    return None


def _registrations(root: Path, project: UUID) -> dict[str, list[str]]:
    from skm.adapters.git.host_inputs import GitCheckoutReader
    from skm.adapters.integrations.codex.hooks import registration_signature
    from skm.kernel.ids import ProjectId

    result = GitCheckoutReader({"main": root}).read(
        "main", ".codex/hooks.json", max_bytes=1_048_576, follow_symlinks=False
    )
    if result.status != "ok" or result.data is None:
        raise ValueError("missing Codex hooks")
    return registration_signature(json.loads(result.data), ProjectId(project))


def _common_git_dir(root: Path) -> Path:
    from skm.adapters.git.runner import GitRunner

    result = GitRunner(checkout_root=root).run(root, ("rev-parse", "--git-common-dir"), check=True)
    raw = result.stdout.strip()
    if not raw:
        raise ValueError("missing Git common directory")
    return (root / raw).resolve(strict=True)


def _verified_primary(ctx: HostContext, root: Path, marker: CheckoutMarker) -> tuple[Path, CheckoutMarker]:
    from skm.adapters.git.repo_inspect import GitRepositoryInspector
    from skm.modules.integrations.host.observe import resolve_checkout_for_mount
    from skm.modules.integrations.ports import LocalCheckoutProjections

    common = _common_git_dir(root)
    if common.name != ".git" or common.parent == root:
        raise ValueError("missing primary Git checkout")
    primary_root = common.parent
    primary = GitRepositoryInspector().read_marker(primary_root)
    if (
        primary is None
        or primary.repository_id != marker.repository_id
        or primary.workspace_id != marker.workspace_id
        or primary.instance_id != marker.instance_id
        or marker.instance_id != ctx.instance_id
    ):
        raise ValueError("worktree does not share the bound source repository")
    if not ctx.gateways.has(LocalCheckoutProjections):
        raise ValueError("verified machine bindings are required for worktree routing")
    for checkout, expected in ((root, marker), (primary_root, primary)):
        location = resolve_checkout_for_mount(ctx, expected.project_id, expected.mount_name.value)
        if location.local_locator != str(checkout) or location.repository_id != expected.repository_id:
            raise ValueError("worktree binding does not match marker")
    return primary_root, primary


def worktree_projection_status(
    ctx: HostContext, project: UUID, root: Path
) -> Literal["compatible", "mismatch", "unavailable"] | None:
    from skm.adapters.git.repo_inspect import GitRepositoryInspector
    from skm.kernel.errors import SkmError

    try:
        if not stat.S_ISREG((root / ".git").lstat().st_mode):
            return None
        marker = GitRepositoryInspector().read_marker(root)
        if marker is None or marker.project_id != project:
            return "unavailable"
        primary_root, primary = _verified_primary(ctx, root, marker)
    except FileNotFoundError:
        return None if not (root / ".git").exists() else "unavailable"
    except (OSError, ValueError, SkmError):
        return "unavailable"
    try:
        compatible = _registrations(primary_root, primary.project_id) == _registrations(
            root, marker.project_id
        )
    except (OSError, ValueError, RecursionError, SkmError):
        return "mismatch"
    return "compatible" if compatible else "mismatch"


def worktree_hook_args(ctx: HostContext, args: Namespace, root: Path | None) -> Namespace:
    if root is None:
        return args
    from skm.adapters.git.repo_inspect import GitRepositoryInspector

    marker = GitRepositoryInspector().read_marker(root)
    if marker is None or str(marker.project_id) == args.project:
        return args
    primary_root, primary = _verified_primary(ctx, root, marker)
    if str(primary.project_id) != args.project:
        raise ValueError("hook belongs to another primary project")
    if _registrations(primary_root, primary.project_id) != _registrations(root, marker.project_id):
        raise ValueError("worktree and primary hook registrations differ")
    return Namespace(**{**vars(args), "project": str(marker.project_id)})
