"""Bound filesystem and command facts for the SAFE_DIRS guard."""

from __future__ import annotations

import posixpath
from dataclasses import replace
from typing import TYPE_CHECKING, Any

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

__all__ = ["evaluate_safe_dirs"]


def evaluate_safe_dirs(
    state: HookState,
    event: NormalizedHookEvent,
    root: str,
    mount: str,
    policy: dict[str, Any],
    context: HookPolicyContext,
) -> HookPolicyContext:
    def deny(code: str, message: str | None = None) -> HookPolicyContext:
        return replace(context, safe_verdict="deny", safe_reason=code, safe_message=message)

    cwd = event.cwd or root
    if not posixpath.isabs(cwd):
        return deny("HOOK_PATH_INVALID")
    root = state.resolve(root, "/")
    if event.kind is HookEventKind.PRE_TOOL:
        return _safe_files(state, event, root, mount, policy, context, cwd)
    if event.kind is not HookEventKind.PRE_SHELL:
        return context

    from skm.modules.policy.public import RunCommand

    command = event.command or ""
    try:
        words = safe_shell_words(command)
    except ValueError:
        return deny("HOOK_COMMAND_INVALID")
    # Shell arguments may embed a destination in the value of an option or assignment.
    operands = (*words, *(word.partition("=")[2] for word in words if "=" in word))
    resolved = tuple(state.resolve(path, cwd) for path in dict.fromkeys(operands) if path)
    violation = safe_dirs_violation((*operands, *resolved), words)
    if violation:
        return deny(*violation)
    return _check_calls(state, (RunCommand(command, cwd),), root, mount, policy, context)


def _safe_files(
    state: HookState,
    event: NormalizedHookEvent,
    root: str,
    mount: str,
    policy: dict[str, Any],
    context: HookPolicyContext,
    cwd: str,
) -> HookPolicyContext:
    from skm.modules.policy.public import FileDelete, FileEdit, FileRead, FileWrite

    if not event.paths:
        return replace(context, safe_verdict="deny", safe_reason="HOOK_PATH_INVALID")
    resolved = {path: state.resolve(path, cwd) for path in event.paths}
    if not all(path.startswith(root.rstrip("/") + "/") for path in resolved.values()):
        return replace(context, safe_verdict="deny", safe_reason="HOOK_PATH_INVALID")
    violation = safe_dirs_violation((*event.paths, *resolved.values()), ())
    if violation:
        return replace(context, safe_verdict="deny", safe_reason=violation[0], safe_message=violation[1])
    file_calls = {"edit": FileEdit, "write": FileWrite, "read": FileRead, "delete": FileDelete}
    if event.file_operations:
        calls = tuple(file_calls[action](resolved[path]) for action, path in event.file_operations)
    elif event.tool_name is not None and event.tool_name in file_calls:
        calls = tuple(file_calls[event.tool_name](path) for path in resolved.values())
    else:
        return replace(context, safe_verdict="deny", safe_reason="HOOK_PATH_INVALID")
    return _check_calls(state, calls, root, mount, policy, context)


def _check_calls(
    state: HookState,
    calls: tuple[ToolCall, ...],
    root: str,
    mount: str,
    policy: dict[str, Any],
    context: HookPolicyContext,
) -> HookPolicyContext:
    from skm.modules.policy.public import (
        Ask,
        Deny,
        EnforcementMode,
        ScopeRoots,
        check_tool_call,
        permission_set_from_view,
        task_authority_from_view,
    )

    permissions = permission_set_from_view(policy["permissions"])
    authority = task_authority_from_view({"capabilities": policy.get("capabilities", [])})
    roots = ScopeRoots({mount: root}, None, None, state.home, (), (), frozenset())
    facts = state.facts(root)
    for call in calls:
        result = check_tool_call(
            permissions,
            call,
            roots=roots,
            facts=facts,
            authority=authority,
            mode=EnforcementMode.INTERACTIVE,
            protected_path=protected_env_path,
        )
        if isinstance(result, Deny):
            return replace(context, safe_verdict="deny", safe_reason=result.code)
        if isinstance(result, Ask):
            if result.rule in {"unsupported_syntax", "unresolved_path", "glob_too_wide"}:
                return replace(context, safe_verdict="deny", safe_reason="HOOK_COMMAND_INVALID")
            context = replace(context, safe_verdict="ask")
    return context
