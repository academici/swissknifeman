"""Regression tests for Wave 2 context and artifacts fixes."""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime
from uuid import uuid4

from fakes.clock import FrozenClock
from skm.adapters.memory.blob_store import MemoryBlobStore
from skm.kernel.ids import WorkspaceId
from skm.modules.artifacts import public as artifacts
from skm.modules.artifacts.application.staging import StagedBlobView
from skm.modules.artifacts.domain.blob import ContentDigest
from skm.modules.artifacts.domain.content_safety import SafetyLevel, SafetyRules
from skm.modules.artifacts.domain.staged_blob import StagedBlobId
from skm.modules.context.domain.draft import make_repo_path_request
from skm.modules.context.domain.finalize import finalize
from skm.modules.context.domain.host_inputs import HostBlock, HostReadStatus
from skm.modules.context.public import research_batches_for_step

from .domain.test_finalize import _EST, _hfacts, _make_draft, _mandatory_six

_NOW = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


def test_scan_staged_blob_flags_secret_content() -> None:
    store = MemoryBlobStore(FrozenClock(_NOW), max_bytes=65536)
    payload = b"OPENAI_API_KEY=sk-proj-1234567890abcdefghij1234567890\n"
    ws_id = WorkspaceId(uuid4())
    digest = f"sha256:{hashlib.sha256(payload).hexdigest()}"
    staging = store.stage(ws_id, [payload])
    loc = store.promote(staging, expected_digest=digest)

    class _Gateways:
        @staticmethod
        def get(_port: object) -> MemoryBlobStore:
            return store

    gateways = _Gateways()
    staged = StagedBlobView(
        staged_blob_id=StagedBlobId(uuid4()),
        workspace_id=ws_id,
        digest=ContentDigest(digest),
        size_bytes=len(payload),
        media_type="text/plain",
        detected_media_type="text/plain",
        backend_id=str(loc["backend_id"]),
        storage_key=str(loc["storage_key"]),
    )
    rules = SafetyRules(
        secret_name_globs=(".env",),
        token_patterns=(re.compile(r"sk-[A-Za-z0-9_-]{20,}"),),
        named_secret_pattern=re.compile(r"(?!x)x"),
        not_a_secret=(),
        home_path=re.compile(r"/home/[^/\s]+"),
        absolute_path=re.compile(r"/(?:etc|usr|var)/[^\s]+"),
        binary_probe_bytes=512,
        max_text_scan_bytes=65536,
    )
    report = artifacts.scan_staged_blob(gateways, staged, "prompt.txt", rules)
    assert report.verdict() == "block"
    assert any(f.level is SafetyLevel.BLOCK for f in report.findings)


def test_finalize_preserves_research_query_ids() -> None:
    req = make_repo_path_request("r1", mount="primary", path="src/app.py", max_bytes=4096, required=False)
    draft = _make_draft(_mandatory_six()[0], host_inputs=(req,))
    hb = HostBlock(
        req.request_id, HostReadStatus.OK, "src/app.py", "hello world", None, None, None, ("rq-1", "rq-2")
    )
    out = finalize(draft, (hb,), _hfacts(), _EST)
    assert out.manifest.host_facts is not None
    assert any(b.research_query_ids == ("rq-1", "rq-2") for b in out.manifest.blocks)


def test_research_batches_for_step_normalizes_prefix() -> None:
    seen: list[str] = []

    class _Repo:
        def results_for_step(self, step_ref: str) -> tuple[object, ...]:
            seen.append(step_ref)
            return ()

    class _UoW:
        def repo(self, _port: object) -> _Repo:
            return _Repo()

    assert research_batches_for_step(_UoW(), "abc") == ()  # type: ignore[arg-type]
    assert research_batches_for_step(_UoW(), "step:xyz") == ()  # type: ignore[arg-type]
    assert seen == ["step:abc", "step:xyz"]
