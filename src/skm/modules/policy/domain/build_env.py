"""Statically resolve a leading block of shell exports for build paths."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass

__all__ = ["BuildEnvironment", "build_environment"]

_EXPORT = re.compile(r'[ \t]*export[ \t]+([A-Z_]+)="([^"\r\n]*)"[ \t]*')
_REFERENCE = re.compile(r"\$(?:\{([A-Z_]+)\}|([A-Z_]+))([A-Za-z0-9_./+-]*)")
_OUTPUT_DIRS = frozenset({"CARGO_TARGET_DIR", "TMPDIR"})
_INPUT_DIRS = frozenset(
    {
        "PATH",
        "PKG_CONFIG_PATH",
        "PKG_CONFIG_LIBDIR",
        "LIBRARY_PATH",
        "LD_LIBRARY_PATH",
        "CMAKE_PREFIX_PATH",
        "CPATH",
    }
)


@dataclass(frozen=True, slots=True)
class BuildEnvironment:
    command: str
    reads: tuple[str, ...]
    writes: tuple[str, ...]


def build_environment(command: str, cwd: str) -> BuildEnvironment | None:
    """Resolve quoted references to the original cwd and earlier declarations.

    The returned command is for policy parsing only. The client runs the original.
    """
    if ":" in cwd:
        return None  # the assignment would treat the cwd as several path entries
    lines = command.split("\n")
    values: dict[str, tuple[str, ...]] = {"PWD": (cwd,)}
    reads: list[str] = []
    writes: list[str] = []
    for index, line in enumerate(lines):
        matched = _EXPORT.fullmatch(line)
        if matched is None:
            break
        name, raw = matched.groups()
        if name not in _OUTPUT_DIRS | _INPUT_DIRS:
            break
        parts = raw.split(":")
        # An inherited PATH suffix retains the shell's own search path.
        inherited_path = name == "PATH" and parts[-1] in {"$PATH", "${PATH}"}
        if inherited_path and "PATH" in values:
            return None
        paths = _resolve(parts[:-1] if inherited_path else parts, values)
        if not paths or (name in _OUTPUT_DIRS and len(paths) != 1):
            break
        if not inherited_path:
            values[name] = paths
        (writes if name in _OUTPUT_DIRS else reads).extend(paths)
        lines[index] = "export " + shlex.quote(f"{name}={':'.join(paths)}")
    return BuildEnvironment("\n".join(lines), tuple(reads), tuple(writes)) if reads or writes else None


def _resolve(parts: list[str], values: dict[str, tuple[str, ...]]) -> tuple[str, ...]:
    result: list[str] = []
    for part in parts:
        matched = _REFERENCE.fullmatch(part)
        if matched is None:
            return ()
        braced, bare, suffix = matched.groups()
        paths = values.get(braced or bare)
        if paths is None or (suffix and (len(paths) != 1 or not suffix.startswith("/"))):
            return ()
        result.extend(path + suffix for path in paths)
    return tuple(result)
