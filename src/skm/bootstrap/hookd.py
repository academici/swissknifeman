"""Composition for protected live hook requests and their native client responses."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
from collections.abc import Callable, Mapping
from contextlib import suppress
from importlib import import_module
from pathlib import Path
from time import monotonic, sleep
from typing import TYPE_CHECKING, Any, TextIO, cast

from skm.adapters.integrations.hookd import capability_proven, exchange, listen, remember_capability, serve
from skm.bootstrap.hook import (
    active_stop,
    build_embedded_hook_app,
    evaluate_native,
    hook_bootstrap,
    is_enforcement,
    read_bytes,
    render_native,
)
from skm.modules.integrations.domain.hook_events import HookSurfaceId
from skm.modules.integrations.domain.hook_rules import HookDecision, HookMode, HookVerdict
from skm.platform.process.runner import run

if TYPE_CHECKING:
    from skm.bootstrap.composition import App
    from skm.platform.config.bootstrap import BootstrapConfig

__all__ = ["is_enforcement", "protected_result", "run_daemon"]

_DECISION_SCHEMA = "urn:skm:integrations:host:hook-decision:v1"
_BACKEND_UNAVAILABLE = "HOOK_BACKEND_UNAVAILABLE"
_CLAUDE_MINIMUM = (2, 1, 295)
_CAPABILITY_SECONDS = 60.0
_BLOCKING_EVENTS = {
    "claude_code": frozenset({"PreToolUse", "UserPromptSubmit", "Stop"}),
    "codex": frozenset({"PreToolUse", "UserPromptSubmit", "PermissionRequest"}),
    "cursor": frozenset({"beforeShellExecution", "preToolUse"}),
    "grok": frozenset({"PreToolUse", "UserPromptSubmit"}),
    "gemini_cli": frozenset({"BeforeTool"}),
}


def _claude_can_block(environ: Mapping[str, str], timeout: float) -> bool:
    # Probe the host executable without consulting relative PATH entries or the checkout cwd.
    path = os.pathsep.join(
        directory
        for directory in environ.get("PATH", os.defpath).split(os.pathsep)
        if os.path.isabs(directory)
    )
    binary = shutil.which("claude", path=path) if path else None
    if binary is None:
        return False
    # A proven binary is trusted again for a minute unless it was replaced (identity and size and mtime).
    # Only success is remembered, so a failed or slow probe is retried by the next hook.
    entry = os.stat(binary)
    identity = (*_CLAUDE_MINIMUM, os.path.realpath(binary), entry.st_dev, entry.st_ino)
    key = "|".join(map(str, (*identity, entry.st_size, entry.st_mtime_ns, entry.st_ctime_ns)))
    if capability_proven(environ, key, _CAPABILITY_SECONDS):
        return True
    if timeout <= 0:
        return False
    result = run(
        [binary, "--version"],
        cwd=Path("/"),
        env={"PATH": path, "HOME": str(Path.home()), "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"},
        timeout_seconds=min(timeout, 1.0),
        max_stdout_bytes=256,
        max_stderr_bytes=256,
    )
    match = re.fullmatch(rb"(\d{1,6})\.(\d{1,6})\.(\d{1,6})(?: \(Claude Code\))?\s*", result.stdout)
    capable = (
        result.exit_code == 0 and match is not None and tuple(map(int, match.groups())) >= _CLAUDE_MINIMUM
    )
    if capable:
        remember_capability(environ, key)
    return capable


def _deny(args: argparse.Namespace, reason: str, detail: str) -> dict[str, Any]:
    surface = HookSurfaceId(args.surface) if args.surface in HookSurfaceId else HookSurfaceId.SUBSCRIPTIONS
    message = f"skm hook: {reason} ({detail}). See journalctl --user -u skm-hookd.service"
    return _native_result(args, HookDecision(HookVerdict.DENY, surface, reason, message, message, None))


def _native_result(args: argparse.Namespace, decision: HookDecision) -> dict[str, Any]:
    return {
        "verdict": decision.verdict.value,
        "reason_code": decision.reason_code,
        "client_output": render_native(args, decision),
    }


def _refusal(message: str) -> dict[str, Any]:
    return {"client_output": {"exit_code": 2, "stdout": "", "stderr": f"skm hook: {message}"}}


def _decision(reply: bytes, surface: str) -> HookDecision:
    decoded = json.loads(reply)
    if not isinstance(decoded, dict):
        raise ValueError("invalid hookd reply")
    result = cast("dict[str, Any]", decoded)
    text_fields = ("reason_code", "user_message", "agent_message", "additional_context")
    if (
        result.keys() != {"schema", "surface", "mode", "verdict", *text_fields}
        or result["schema"] != _DECISION_SCHEMA
    ):
        raise ValueError("invalid hookd reply")
    if result["surface"] != surface:
        raise ValueError("hookd replied for a different surface")
    HookMode(result["mode"])
    verdict = result["verdict"]
    if verdict not in {"none", "allow", "deny", "ask", "warn"}:
        raise ValueError("invalid hookd verdict")
    text = [result[field] for field in text_fields]
    for value in text:
        if value is not None:
            if not isinstance(value, str):
                raise ValueError("invalid hookd decision text")
            value.encode("utf-8")
    if result["reason_code"] in {_BACKEND_UNAVAILABLE, "HOOK_PAYLOAD_INVALID"}:
        verdict = "deny"
    return HookDecision(
        HookVerdict.CONTEXT if verdict == "warn" else HookVerdict(verdict), HookSurfaceId(surface), *text
    )


def protected_result(args: argparse.Namespace, stdin: TextIO, environ: Mapping[str, str]) -> dict[str, Any]:
    if args.event_name not in _BLOCKING_EVENTS.get(args.target, ()):
        return _refusal("HOOK_BLOCKING_UNAVAILABLE for this client event")
    try:
        raw = read_bytes(stdin)
        if active_stop(args, raw):
            return {"client_output": {"exit_code": 0, "stdout": "", "stderr": ""}}
        # Codex can dispatch several Bash calls and their policy surfaces concurrently.
        default_ms = "8000" if args.target == "codex" else "2000"
        timeout_ms = int(environ.get("SKM__INTEGRATIONS__HOOK__TIMEOUT_MS", default_ms))
        deadline = monotonic() + max(1, min(timeout_ms, 10_000)) / 1000
        if args.target == "claude_code":
            try:
                capable = _claude_can_block(environ, deadline - monotonic())
            except (OSError, TimeoutError, ValueError):
                capable = False
            if not capable:
                return _refusal("HOOK_BLOCKING_UNAVAILABLE (Claude Code >= 2.1.295 required)")
        call = [args.target, args.surface, args.project, args.event_name, getattr(args, "hook_class", None)]
        if args.surface in {"security.safe_dirs", "lifecycle.git_guardrails"}:
            call.append(_git_environment(environ))
        header = json.dumps(call).encode("utf-8")
        reply = _exchange_when_ready(environ, header + b"\n" + raw, deadline)
        decision = _decision(reply, args.surface)
        if decision.reason_code == _BACKEND_UNAVAILABLE:
            detail = (decision.user_message or "").removeprefix(f"skm hook: {_BACKEND_UNAVAILABLE}").strip()
            return _deny(args, _BACKEND_UNAVAILABLE, f"skm-hookd evaluator failed {detail}".rstrip())
        return _native_result(args, decision)
    except TimeoutError:
        return _deny(args, _BACKEND_UNAVAILABLE, "skm-hookd response deadline exceeded")
    except Exception as exc:  # noqa: BLE001 - expose only the failure class
        return _deny(args, _BACKEND_UNAVAILABLE, f"skm-hookd request failed: {type(exc).__name__}")


def _exchange_when_ready(environ: Mapping[str, str], request: bytes, deadline: float) -> bytes:
    """Wait briefly for a replacement socket during daemon restart."""
    connect_until = min(deadline, monotonic() + 1.5)
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("hookd deadline exceeded")
        try:
            return exchange(environ, request, timeout=remaining)
        except (FileNotFoundError, ConnectionRefusedError):
            wait = connect_until - monotonic()
            if wait <= 0:
                raise
            sleep(min(wait, 0.05))


_SAFE_GIT_ENV = frozenset({"GIT_PAGER", "GIT_TERMINAL_PROMPT", "GIT_OPTIONAL_LOCKS"})


def _git_environment(environ: Mapping[str, str]) -> tuple[str, str, str] | None:
    if any(
        (key.startswith("GIT_") and key not in _SAFE_GIT_ENV)
        or key.lower() in {"http_proxy", "https_proxy", "all_proxy"}
        for key in environ
    ):
        return None
    git = shutil.which("git", path=environ.get("PATH", os.defpath))
    home = environ.get("HOME") or str(Path.home())
    xdg = environ.get("XDG_CONFIG_HOME") or str(Path(home) / ".config")
    if git is None or not all(Path(path).is_absolute() for path in (git, home, xdg)):
        return None
    return str(Path(git).resolve()), home, xdg


def _reply(
    data: bytes,
    environ: Mapping[str, str],
    bootstrap_path: str | None,
    embedded_app: Callable[[BootstrapConfig], App] | None = None,
) -> bytes:
    try:
        header, separator, raw = data.partition(b"\n")
        if not separator or len(header) > 4095:
            raise ValueError("invalid hookd request header")
        call = json.loads(header)
        if not isinstance(call, list) or len(cast("list[Any]", call)) not in {5, 6}:
            raise ValueError("invalid hookd request header")
        target, surface, project, event_name, hook_class, *client_git = cast("list[Any]", call)
        if any(not isinstance(value, str) for value in (target, surface, project, event_name)):
            raise ValueError("invalid hookd request fields")
        if hook_class not in {None, "enforcement", "workflow", "observation"}:
            raise ValueError("invalid hookd class")
        daemon_git = _git_environment(environ) if client_git else None
        args = argparse.Namespace(
            target=target,
            surface=surface,
            project=project,
            event_name=event_name,
            hook_class=hook_class,
            git_environment=daemon_git
            if daemon_git is not None and client_git == [list(daemon_git)]
            else None,
        )
        if not is_enforcement(args) or event_name not in _BLOCKING_EVENTS.get(target, ()):
            raise ValueError("hookd only serves blocking hooks")
        result = evaluate_native(args, raw, environ, bootstrap_path, live=True, embedded_app=embedded_app)
        del result["client_output"]  # The installed hook client renders the logical decision.
        return json.dumps(result, ensure_ascii=True, allow_nan=False).encode("utf-8")
    except Exception as exc:  # noqa: BLE001 - never log request or exception text
        logging.getLogger(__name__).warning("hookd evaluation failed: %s", type(exc).__name__)
        return b""


class _EmbeddedHookBackend:
    def __init__(self, environ: Mapping[str, str]) -> None:
        self._environ = environ
        self._app: App | None = None
        self._config: BootstrapConfig | None = None

    def open(self, config: BootstrapConfig) -> App:
        if self._app is not None and self._config == config:
            return self._app
        app = build_embedded_hook_app(config, self._environ)
        self.close()
        self._app, self._config = app, config
        return app

    def close(self) -> None:
        if self._app is not None:
            self._app.close()
            self._app = None


def run_daemon(
    bootstrap_path: str | None, stopped: Callable[[], bool], *, environ: Mapping[str, str] | None = None
) -> None:
    from skm.platform.schema.registry import SchemaRegistry

    environ = os.environ if environ is None else environ
    # Parse installed schemas and load the evaluator before declaring the socket ready.
    # Profile, credentials and project policy are read live within the request.
    SchemaRegistry.load_default()
    import_module("skm.bootstrap.composition")
    import_module("skm.modules.integrations.host.evaluate_hook")
    embedded = _EmbeddedHookBackend(environ)
    try:
        # Warm the local pool before serving, and let unavailable backends recover on later requests.
        # No project credential is read until a verified request opens its own actor client.
        with suppress(Exception):
            config = hook_bootstrap(environ, bootstrap_path)
            if config.access_mode == "embedded":
                embedded.open(config)
        with listen(environ) as listener:
            serve(listener, lambda data: _reply(data, environ, bootstrap_path, embedded.open), stopped)
    finally:
        embedded.close()
