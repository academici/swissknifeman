"""Read the effective Git destination without executing a Git transport."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from skm.platform.process.runner import run

__all__ = ["git_read_url"]

_NETWORK_CONFIG = re.compile(
    r"^(?:core\.(?:sshcommand|gitproxy|worktree)|ssh\.variant|fetch\.bundleuri|"
    r"http\.(?:.*\.)?(?:proxy|followredirects|curloptresolve))$"
)
_FALSE = frozenset({"false", "no", "off", "0"})
_REMOTE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*")
_BRANCH = "refs/heads/"


def git_read_url(
    root: str,
    remote: str | None,
    git_environment: tuple[str, str, str],
    *,
    fetch: bool,
    no_recurse: bool,
    push_refs: tuple[str, ...] | None = None,
) -> str | None:
    # The daemon checked the client's Git binary and config environment against its own before reaching here.
    # Only read commands run, with bounded output and without execution of a credential or transport helper.
    git, home, xdg = git_environment
    env = {"HOME": home, "XDG_CONFIG_HOME": xdg, "LC_ALL": "C"}
    checkout = Path(root)

    def inspect(*args: str) -> str | None:
        result = run([git, *args], cwd=checkout, env=env, timeout_seconds=0.5, grace_seconds=0.1)
        if result.exit_code or result.stdout_truncated or result.stderr_truncated:
            return None
        return result.stdout.decode("utf-8", errors="strict")

    config = inspect("config", "--includes", "--null", "--list")
    if config is None:
        return None
    entries: list[tuple[str, str]] = []
    for item in filter(None, config.split("\0")):
        key, _, value = item.partition("\n")
        entries.append((key, value))
    if push_refs is not None:
        remote = _push_remote(inspect, remote, push_refs, entries)
    if remote is None or not _network_config_allowed(entries, remote, fetch=fetch, no_recurse=no_recurse):
        return None
    if fetch and not no_recurse:
        common = inspect("rev-parse", "--path-format=absolute", "--git-common-dir")
        if (
            common is None
            or (Path(common.strip()) / "modules").exists()
            or (checkout / ".gitmodules").exists()
        ):
            return None
    direction = ("--push",) if push_refs is not None else ()
    urls = inspect("remote", "get-url", *direction, "--all", "--", remote)
    if urls is None or len(lines := urls.splitlines()) != 1:
        return None
    return lines[0]


def _network_config_allowed(
    entries: list[tuple[str, str]], remote: str, *, fetch: bool, no_recurse: bool
) -> bool:
    allowed_remote_keys = {"url", "pushurl", "push", "fetch", "tagopt", "gh-resolved"}
    remote_prefix = f"remote.{remote}."
    fetch_map = re.compile(r"\+?refs/heads/([A-Za-z0-9._/-]+|\*):refs/remotes/" + re.escape(remote) + r"/\1")
    for key, value in entries:
        if _NETWORK_CONFIG.fullmatch(key) and not (
            key.endswith(".followredirects") and value.lower() in _FALSE
        ):
            return False
        if key.startswith(remote_prefix) and key.removeprefix(remote_prefix) not in allowed_remote_keys:
            return False
        if fetch and key == remote_prefix + "fetch" and not fetch_map.fullmatch(value):
            return False
        if (
            fetch
            and not no_recurse
            and key in {"fetch.recursesubmodules", "submodule.recurse"}
            and value.lower() not in _FALSE
        ):
            return False
    return True


def _push_remote(
    inspect: Callable[..., str | None],
    remote: str | None,
    refspecs: tuple[str, ...],
    entries: list[tuple[str, str]],
) -> str | None:
    if any(key == "push.followtags" and value.lower() not in _FALSE for key, value in entries):
        return None
    if any(
        key in {"push.recursesubmodules", "submodule.recurse"} and value.lower() not in _FALSE | {"no"}
        for key, value in entries
    ):
        return None
    if refspecs:
        return remote if remote is not None and _push_branches(inspect, refspecs) else None
    settings = dict(entries)
    mode = settings.get("push.default", "simple").lower()
    if mode not in {"simple", "current", "upstream", "tracking"}:
        return None
    head = (inspect("symbolic-ref", "--quiet", "HEAD") or "").strip()
    if not head.startswith(_BRANCH):
        return None
    info = inspect("for-each-ref", "--format=%(refname)%00%(push:remotename)%00%(push:remoteref)", head)
    for line in (info or "").splitlines():
        ref, configured, destination = line.split("\0")
        if ref == head:
            name = remote or configured or _untracked_remote(head, settings)
            if not destination and mode in {"simple", "current"}:
                destination = head
            if (
                _REMOTE.fullmatch(name)
                and destination.startswith(_BRANCH)
                and f"remote.{name}.push" not in settings
            ):
                return name
    return None


def _untracked_remote(head: str, settings: dict[str, str]) -> str:
    branch = f"branch.{head.removeprefix(_BRANCH)}"
    explicit = (
        settings.get(f"{branch}.pushremote")
        or settings.get("remote.pushdefault")
        or settings.get(f"{branch}.remote")
    )
    if explicit:
        return explicit
    # When no push remote is configured, Git prefers a lone remote and otherwise tries origin.
    remotes = {key[7:-4] for key in settings if key.startswith("remote.") and key.endswith(".url")}
    return next(iter(remotes)) if len(remotes) == 1 else "origin"


def _push_branches(inspect: Callable[..., str | None], refspecs: tuple[str, ...]) -> bool:
    branches = frozenset((inspect("for-each-ref", "--format=%(refname)", _BRANCH) or "").splitlines())
    for refspec in refspecs:
        source, sep, dest = refspec.partition(":")
        if sep:
            if (
                not dest.startswith(_BRANCH)
                or inspect("rev-parse", "--verify", "--end-of-options", source + "^{commit}") is None
            ):
                return False
            continue
        if source == "HEAD":
            full = (inspect("symbolic-ref", "--quiet", "HEAD") or "").strip()
        else:
            full = source if source.startswith("refs/") else _BRANCH + source
        if full not in branches:
            return False
    return True
