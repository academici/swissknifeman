"""Bound filesystem and command facts for the SAFE_DIRS guard."""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from skm.modules.integrations.domain.hook_events import HookEventKind, NormalizedHookEvent
from skm.modules.integrations.domain.hook_rules import (
    HookPolicyContext,
    protected_env_path,
    safe_dirs_violation,
    safe_shell_words,
)

from .hook_state import HookState

if TYPE_CHECKING:
    from skm.modules.policy.public import ToolCall

__all__ = ["evaluate_safe_dirs", "registered_git_transfer"]

_GIT_READ_WORD = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*")
_GIT_READ_FLAGS = {
    "fetch": frozenset({"--no-tags", "--tags", "--dry-run", "--no-recurse-submodules", "--quiet", "-q"}),
    "ls-remote": frozenset({"--heads", "--branches", "--tags", "--refs", "--symref", "--exit-code", "-q"}),
    "push": frozenset(
        {"-u", "--set-upstream", "-n", "--dry-run", "--porcelain", "--quiet", "-q", "--verbose", "-v"}
    ),
}
_GIT_LOCAL_READ = re.compile(
    r"git[ \t]+(?:status(?:[ \t]+(?:--short|--porcelain|-sb))*"
    r"|rev-parse(?:[ \t]+(?:--short|--verify|--abbrev-ref|[A-Za-z0-9_][A-Za-z0-9_./-]*))+"
    r"|branch[ \t]+--list(?:[ \t]+[A-Za-z0-9_][A-Za-z0-9_./-]*)*)"
)
_SYSTEM_LIBRARIES = ("/usr/lib", "/usr/lib64", "/lib", "/lib64")
_SCP_REMOTE = re.compile(r"(?:[\w.-]+@)?[\w.-]+:[/\w][\w./~+-]*", re.ASCII)


type _GitTransport = tuple[str, str | None, tuple[str, ...], frozenset[str]]


@dataclass(frozen=True, slots=True)
class _GitCommandFacts:
    target: tuple[str, int] | None = None
    push: bool = False
    remove: bool = False
    worktree_destination: str | None = None


_NO_GIT_FACTS = _GitCommandFacts()


def _skill_roots(state: HookState) -> tuple[str, ...]:
    return tuple(
        path
        for suffix in (".codex/plugins/cache", ".codex/skills", ".agents/skills")
        if (path := posixpath.join(state.home, suffix)) == state.resolve(path, "/")
    )


def _project_full_files(policy: dict[str, Any]) -> bool:
    sources = policy.get("permissions", {}).get("sources", [])
    return "interactive-project-full-files" in sources


def _protected_path(path: str, root: str, allow_env: bool) -> bool:
    return protected_env_path(path) and not (allow_env and path.startswith(root.rstrip("/") + "/"))


def _git_read_args(command: str) -> _GitTransport | None:
    words = command.split()
    if len(words) < 2 or words[0] != "git" or words[1] not in _GIT_READ_FLAGS:
        return None
    subcommand = words[1]
    flags = frozenset(word for word in words[2:] if word.startswith("-"))
    operands = [word for word in words[2:] if not word.startswith("-")]
    if not flags <= _GIT_READ_FLAGS[subcommand]:
        return None
    if not operands:
        return (subcommand, None, (), flags) if subcommand == "push" else None
    remote, *refs = operands
    if not _GIT_READ_WORD.fullmatch(remote):
        return None
    if subcommand != "push":
        if not all(_GIT_READ_WORD.fullmatch(word) for word in refs):
            return None
    elif not all(
        all(_GIT_READ_WORD.fullmatch(part) for part in word.split(":")) and word.count(":") <= 1
        for word in refs
    ):
        return None
    return subcommand, remote, tuple(refs), flags


def registered_git_transfer(command: str) -> _GitTransport | None:
    # One networked Git command may be combined with local Git reads. No other command
    # can use the checkout-derived endpoint or change the execution context around it.
    if not re.fullmatch(r"[A-Za-z0-9_./:& \t-]+", command):
        return None
    networked = [part for item in command.split("&&") if not _GIT_LOCAL_READ.fullmatch(part := item.strip())]
    return _git_read_args(networked[0]) if len(networked) == 1 else None


def _git_read_endpoint(
    state: HookState,
    root: str,
    canonical: str,
    args: _GitTransport,
    git_environment: tuple[str, str, str],
) -> tuple[str, int] | None:
    from skm.modules.workspace.public import normalize_remote, remote_endpoint

    subcommand, remote, refs, flags = args
    url = state.git_read_url(
        root,
        remote,
        git_environment,
        fetch=subcommand == "fetch",
        no_recurse="--no-recurse-submodules" in flags,
        push_refs=refs if subcommand == "push" else None,
    )
    if url is None or any(char.isspace() for char in url) or str(normalize_remote(url)) != canonical:
        return None
    endpoint = remote_endpoint(url)
    if endpoint is None:
        return None
    if "://" in url:
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            return None
        if (
            parsed.scheme not in {"https", "http", "ssh"}
            or parsed.query
            or parsed.fragment
            or "\\" in url
            or parsed.hostname != endpoint.hostname.strip("[]")
            or (port is not None and port != endpoint.effective_port)
        ):
            return None
    elif _SCP_REMOTE.fullmatch(url) is None:
        return None
    return endpoint.hostname, endpoint.effective_port


def evaluate_safe_dirs(  # noqa: PLR0913 - explicit policy and verified checkout facts
    state: HookState,
    event: NormalizedHookEvent,
    root: str,
    mount: str,
    policy: dict[str, Any],
    context: HookPolicyContext,
    *,
    project: str,
    canonical_remote: str | None,
    git_environment: tuple[str, str, str] | None,
) -> HookPolicyContext:
    def deny(code: str, message: str | None = None) -> HookPolicyContext:
        return replace(context, safe_verdict="deny", safe_reason=code, safe_message=message)

    cwd = event.cwd or root
    if not posixpath.isabs(cwd):
        return deny("HOOK_PATH_INVALID")
    root = state.resolve(root, "/")
    tmp = state.scratch(project)
    if event.kind is HookEventKind.PRE_TOOL:
        return _safe_files(state, event, root, mount, policy, context, cwd, tmp)
    if event.kind is not HookEventKind.PRE_SHELL:
        return context

    from skm.modules.policy.public import RunCommand, literal_git_rm, worktree_add_path

    command = event.command or ""
    try:
        words = safe_shell_words(command)
    except ValueError:
        return deny("HOOK_COMMAND_INVALID")
    # Shell arguments may embed a destination in the value of an option or assignment.
    operands = (*words, *(word.partition("=")[2] for word in words if "=" in word))
    allow_env = _project_full_files(policy)
    guarded = tuple(path for path in operands if _protected_path(state.resolve(path, cwd), root, allow_env))
    violation = safe_dirs_violation(guarded, words)
    if violation:
        return deny(*violation)
    git_target = None
    push = False
    if (
        canonical_remote is not None
        and git_environment is not None
        and (git_args := registered_git_transfer(command)) is not None
    ):
        git_target = _git_read_endpoint(state, root, canonical_remote, git_args, git_environment)
        if git_target is None:
            return deny("network_denied")
        push = git_args[0] == "push"
    worktree = worktree_add_path(command) if git_environment is not None else None
    destination = state.resolve(worktree, cwd) if worktree is not None else None
    if destination is not None and destination in {root, tmp}:
        return deny("path_protected")
    return _check_calls(
        state,
        (RunCommand(command, cwd),),
        root,
        mount,
        policy,
        context,
        tmp,
        git=_GitCommandFacts(
            git_target, push, git_environment is not None and literal_git_rm(command), destination
        ),
    )


def _safe_files(
    state: HookState,
    event: NormalizedHookEvent,
    root: str,
    mount: str,
    policy: dict[str, Any],
    context: HookPolicyContext,
    cwd: str,
    tmp: str | None,
) -> HookPolicyContext:
    from skm.modules.policy.public import FileDelete, FileEdit, FileRead, FileWrite

    if not event.paths:
        return replace(context, safe_verdict="deny", safe_reason="HOOK_PATH_INVALID")
    resolved = {path: state.resolve(path, cwd) for path in event.paths}
    extra = _skill_roots(state) if event.tool_name == "read" and not event.file_operations else ()
    allowed = tuple(path.rstrip("/") + "/" for path in (root, tmp, *extra) if path is not None)
    if not all(path.startswith(allowed) for path in resolved.values()):
        return replace(context, safe_verdict="deny", safe_reason="HOOK_PATH_INVALID")
    allow_env = _project_full_files(policy)
    guarded = tuple(path for path in resolved.values() if _protected_path(path, root, allow_env))
    violation = safe_dirs_violation(guarded, ())
    if violation:
        return replace(context, safe_verdict="deny", safe_reason=violation[0], safe_message=violation[1])
    file_calls = {"edit": FileEdit, "write": FileWrite, "read": FileRead, "delete": FileDelete}
    if event.file_operations:
        calls = tuple(file_calls[action](resolved[path]) for action, path in event.file_operations)
    elif event.tool_name is not None and event.tool_name in file_calls:
        calls = tuple(file_calls[event.tool_name](path) for path in resolved.values())
    else:
        return replace(context, safe_verdict="deny", safe_reason="HOOK_PATH_INVALID")
    return _check_calls(state, calls, root, mount, policy, context, tmp)


def _check_calls(
    state: HookState,
    calls: tuple[ToolCall, ...],
    root: str,
    mount: str,
    policy: dict[str, Any],
    context: HookPolicyContext,
    tmp: str | None,
    *,
    git: _GitCommandFacts = _NO_GIT_FACTS,
) -> HookPolicyContext:
    from skm.modules.policy.public import (
        Ask,
        Deny,
        EffectKind,
        EnforcementMode,
        ScopeRoots,
        check_tool_call,
        permission_set_from_view,
        task_authority_from_view,
    )

    document = dict(policy["permissions"])
    git_network = document.pop("git_read_network", None)
    push_policy = document.pop("git_push_permissions", None)
    if git.push and push_policy is not None:
        document = push_policy
    elif git.target is not None and git_network is not None:
        document["network"] = git_network
    permissions = permission_set_from_view(document)
    if git.push and (
        push_policy is None
        or EffectKind.GIT_PUSH not in permissions.external_effects
        or EffectKind.GIT_PUSH in permissions.effects_need_approval
    ):
        return replace(context, safe_verdict="deny", safe_reason="requires_intent")
    authority = task_authority_from_view({"capabilities": policy.get("capabilities", [])})
    # Client-installed skill instructions live outside project checkouts. Resolve each
    # fixed root before granting read-only access and reject redirected roots.
    roots = ScopeRoots(
        {mount: root},
        None,
        tmp,
        state.home,
        _skill_roots(state),
        (),
        frozenset(),
        git.target,
        shared_tmp=state.resolve("/tmp", "/"),  # noqa: S108 - directory listings only
        system_libraries=tuple(
            dict.fromkeys(
                path
                for directory in _SYSTEM_LIBRARIES
                if (path := state.resolve(directory, "/")) in _SYSTEM_LIBRARIES
            )
        ),
        system_directory_entries=("/sys/fs/cgroup",),
        git_rm=git.remove,
        git_worktree_destination=git.worktree_destination,
        project_full_files=_project_full_files(policy),
    )
    facts = state.facts(root, tmp=tmp)
    for call in calls:
        result = check_tool_call(
            permissions,
            call,
            roots=roots,
            facts=facts,
            authority=authority,
            mode=EnforcementMode.INTERACTIVE,
            protected_path=lambda path: _protected_path(path, root, roots.project_full_files),
        )
        if isinstance(result, Deny):
            message = None
            if result.code == "path_outside_scope":
                message = "Path is outside the directories allowed by project policy."
                if tmp is not None:
                    message += f" Use {tmp} for project temporary files."
            return replace(context, safe_verdict="deny", safe_reason=result.code, safe_message=message)
        if isinstance(result, Ask):
            if result.rule in {"unsupported_syntax", "unresolved_path", "glob_too_wide"}:
                return replace(context, safe_verdict="deny", safe_reason="HOOK_COMMAND_INVALID")
            context = replace(context, safe_verdict="ask")
    return (
        replace(context, git_push_verified=True) if git.push and context.safe_verdict == "none" else context
    )
