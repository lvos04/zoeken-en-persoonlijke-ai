"""B07-002: losse onderdelen van de ingest (fragmenten, redactie, volgorde voor hervatten, adapterregister)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from search_ai.config import Settings
from search_ai.redact import redact_document_text
from search_ai.search.ingest import ADAPTERS, STATUS_TEXT, Skipped, chunk_text
from search_ai.search.ingest.files import FilesAdapter
from search_ai.search.models import SOURCE_KINDS
from search_ai.search.paths import PathGuard


def test_every_source_kind_has_a_registry_entry_and_only_files_is_built() -> None:
    assert tuple(ADAPTERS) == SOURCE_KINDS
    assert [k for k, v in ADAPTERS.items() if v is not None] == ["files"]
    assert STATUS_TEXT == "beschikbaar voor files; capability_unavailable voor immich, jellyfin, logs"


def test_chunks_have_fixed_size_overlap_and_cover_the_text() -> None:
    text = "".join(chr(ord("a") + i % 26) for i in range(2500))
    parts = chunk_text(text, 1000, 200)
    assert [(a, b) for a, b, _ in parts] == [(0, 1000), (800, 1800), (1600, 2500)]
    assert all(t == text[a:b] for a, b, t in parts)
    assert chunk_text("   \n ", 1000, 200) == [] and chunk_text("", 10, 0) == []
    with pytest.raises(ValueError):
        chunk_text("x", 10, 10)


@pytest.mark.parametrize(
    ("raw", "secret"),
    [
        ("password=Hunter2Zomer!", "Hunter2Zomer!"),
        ("DB_PASSWORD = 'met spaties erin'", "met spaties erin"),
        ('{"api_key": "zk_live_9f8e"}', "zk_live_9f8e"),
        ("wachtwoord: kaas123", "kaas123"),
        ("Authorization: Bearer abc.def-ghi", "abc.def-ghi"),
        ("postgres://gebruiker:geheimpje@db.local/x", "geheimpje"),
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----", "MIIEow"),
        ("eyJhbGciOi.eyJzdWIiOiIx.c2lnbmF0dXJl", "eyJzdWIiOiIx"),
    ],
)
def test_document_redaction_masks_secret_values(raw: str, secret: str) -> None:
    out = redact_document_text("voor " + raw + " na")
    assert secret not in out and "***" in out and out.startswith("voor ") and out.endswith(" na")


def test_redaction_leaves_ordinary_text_alone() -> None:
    plain = "Offerte voor de verbouwing van de keuken: 3 kasten, 1 werkblad (prijs 1200 euro)."
    assert redact_document_text(plain) == plain


def test_candidate_order_matches_walk_order_for_resuming(tmp_path: Path) -> None:
    root = tmp_path / "bronnen"
    base = root / "a"
    for rel in ("z.txt", "b/x.txt", "b/c/y.txt", "ab.txt", "bb/w.txt"):
        (base / rel).parent.mkdir(parents=True, exist_ok=True)
        (base / rel).write_text("t", encoding="utf-8")
    guard = PathGuard((str(root),), (str(base),))
    adapter = FilesAdapter(guard, Settings(read_roots=(str(root),), require_readonly_mounts=False))
    cands = list(adapter.candidates())
    orders = [c.order for c in cands]
    assert orders == sorted(orders) and len(set(orders)) == len(orders)
    assert [c.label for c in cands][:2] == ["a/ab.txt", "a/z.txt"]  # per map eerst de bestanden
    assert adapter.complete()


def test_load_refuses_a_file_swapped_for_a_symlink(tmp_path: Path) -> None:
    root = tmp_path / "bronnen"
    base = root / "a"
    base.mkdir(parents=True)
    target = base / "doc.txt"
    target.write_text("tekst", encoding="utf-8")
    outside = tmp_path / "buiten.txt"
    outside.write_text("buiten", encoding="utf-8")
    guard = PathGuard((str(root),), (str(base),))
    adapter = FilesAdapter(guard, Settings(read_roots=(str(root),), require_readonly_mounts=False))
    cand = next(adapter.candidates())
    target.unlink()
    os.symlink(outside, target)  # na het aflopen, vóór het lezen vervangen
    with pytest.raises(Skipped) as exc:
        adapter.load(cand, read_content=True)
    assert exc.value.reason == "symlink"
