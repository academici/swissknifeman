"""Decode native file operations while preserving components for filesystem resolution."""

from collections.abc import Mapping
from typing import Final

from skm.kernel.json_types import JsonValue
from skm.modules.integrations.domain.hook_events import FileAction, FileOperation

__all__ = ["patch_operations", "relative_hook_path"]

_HEADERS: Final[dict[str, FileAction]] = {
    "*** Add File: ": "write",
    "*** Update File: ": "edit",
    "*** Delete File: ": "delete",
    "*** Move to: ": "write",
}


def relative_hook_path(path: str, cwd: str) -> str:
    """Strip only the literal cwd prefix. The host resolves symlinks before parent components."""
    if not cwd.startswith("/") or not path.startswith("/"):
        return path
    if path == cwd:
        return "."
    return path.removeprefix(cwd.rstrip("/") + "/")


def patch_operations(tool_input: Mapping[str, JsonValue], cwd: str) -> tuple[FileOperation, ...]:
    supplied = [tool_input[key] for key in ("command", "input", "patch") if key in tool_input]
    patch = supplied[0] if supplied else None
    if not isinstance(patch, str) or any(value != patch for value in supplied):
        raise ValueError("invalid or conflicting patch inputs")

    operations: list[FileOperation] = []
    updated: str | None = None
    for raw_line in patch.split("\n"):
        line = raw_line.removesuffix("\r")
        if line != line.lstrip() and line.lstrip().startswith(tuple(_HEADERS)):
            raise ValueError("ambiguous indented patch header")
        for prefix, action in _HEADERS.items():
            if not line.startswith(prefix):
                continue
            path = line[len(prefix) :]
            if not path or path != path.strip() or "\x00" in path:
                raise ValueError("invalid patch header path")
            path = relative_hook_path(path, cwd)
            if prefix == "*** Move to: ":
                if updated is None:
                    raise ValueError("patch move requires an update source")
                operations.append(("delete", updated))
            updated = path if action == "edit" else None
            operations.append((action, path))
            break
    if not operations:
        raise ValueError("patch has no file headers")
    return tuple(operations)
