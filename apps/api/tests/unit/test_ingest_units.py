"""B07-002: losse onderdelen van de ingest (fragmenten, redactie, volgorde voor hervatten, adapterregister)."""

from __future__ import annotations

import contextlib
import os
import threading
from pathlib import Path

import pytest

from search_ai.config import Settings
from search_ai.redact import redact_document_text, redact_log_text
from search_ai.search.ingest import ADAPTERS, STATUS_TEXT, Candidate, Skipped, chunk_lines, chunk_text
from search_ai.search.ingest.files import FilesAdapter
from search_ai.search.models import SOURCE_KINDS
from search_ai.search.paths import PathGuard


def test_every_source_kind_has_a_registry_entry_and_only_jellyfin_is_not_built() -> None:
    assert tuple(ADAPTERS) == SOURCE_KINDS
    assert [k for k, v in ADAPTERS.items() if v is not None] == ["files", "immich", "logs"]
    assert STATUS_TEXT == "beschikbaar voor files, immich, logs; capability_unavailable voor jellyfin"


def test_log_chunks_keep_whole_lines_and_split_only_an_overlong_line() -> None:
    text = "aaaa\nbbbb\ncccc\n" + "x" * 25 + "\n\n   \nlaatste"
    parts = chunk_lines(text, 10)
    assert [t for _, _, t in parts] == ["aaaa\nbbbb\n", "cccc\n", "x" * 10, "x" * 10, "xxxxx\n\n", "laatste"]
    assert all(t == text[a:b] for a, b, t in parts)
    assert chunk_lines("", 10) == [] and chunk_lines(" \n\n", 10) == []
    with pytest.raises(ValueError):
        chunk_lines("a", 0)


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


def _swap_dir_after_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[FilesAdapter, Candidate]:
    """Map ``sub`` wordt direct na check_real vervangen door een symlink naar een map buiten de leeswortel."""
    root = tmp_path / "bronnen"
    base = root / "a"
    (base / "sub").mkdir(parents=True)
    (base / "sub" / "doc.txt").write_text("binnen", encoding="utf-8")
    outside = tmp_path / "buiten"
    outside.mkdir()
    (outside / "doc.txt").write_text("BUITEN-DE-LEESWORTEL", encoding="utf-8")
    guard = PathGuard((str(root),), (str(base),))
    adapter = FilesAdapter(guard, Settings(read_roots=(str(root),), require_readonly_mounts=False))
    cand = next(adapter.candidates())
    real_check = PathGuard.check_real

    def check_then_swap(self: PathGuard, path: str) -> tuple[bool, str]:
        result = real_check(self, path)
        (base / "sub").rename(base / "weg")
        os.symlink(outside, base / "sub")
        return result

    monkeypatch.setattr(PathGuard, "check_real", check_then_swap)
    return adapter, cand


def test_load_refuses_a_parent_dir_swapped_for_a_symlink_after_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, cand = _swap_dir_after_check(tmp_path, monkeypatch)
    with pytest.raises(Skipped) as exc:
        adapter.load(cand, read_content=True)
    assert exc.value.reason == "symlink"


def test_load_never_reads_outside_the_root_under_a_racing_swap(tmp_path: Path) -> None:
    root = tmp_path / "bronnen"
    base = root / "a"
    (base / "sub").mkdir(parents=True)
    (base / "sub" / "doc.txt").write_text("binnen", encoding="utf-8")
    outside = tmp_path / "buiten"
    outside.mkdir()
    (outside / "doc.txt").write_text("BUITEN-DE-LEESWORTEL", encoding="utf-8")
    guard = PathGuard((str(root),), (str(base),))
    adapter = FilesAdapter(guard, Settings(read_roots=(str(root),), require_readonly_mounts=False))
    cand = next(adapter.candidates())
    stop = threading.Event()

    def swapper() -> None:
        real, link = base / "echt", base / "sub"
        (base / "sub").rename(real)
        while not stop.is_set():
            os.symlink(outside, link)
            os.unlink(link)
            os.rename(real, link)
            os.rename(link, real)

    t = threading.Thread(target=swapper, daemon=True)
    t.start()
    texts = []
    try:
        for _ in range(3000):
            with contextlib.suppress(Skipped):
                texts.append(adapter.load(cand, read_content=True).text)
    finally:
        stop.set()
        t.join()
    assert "BUITEN-DE-LEESWORTEL" not in texts


@pytest.mark.parametrize(
    ("raw", "secret"),
    [
        ("Authorization: Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
        ("Authorization: Bearer abc.def-ghi", "abc.def-ghi"),
        ("authorization=Digest username=x", "username=x"),
        ("DB_PASS=hunter2", "hunter2"),
        ("pass: hunter2", "hunter2"),
        ("pass=hunter2", "hunter2"),
        ("pwd=abc123", "abc123"),
        ("token ghp_" + "A1b2C3d4E5" * 3 + "abcdef", "ghp_"),
        ("github_pat_11ABCDEFG0123456789_abcdefghijklmnop", "github_pat_"),
    ],
)
def test_redaction_masks_auth_schemes_short_password_keys_and_github_tokens(raw: str, secret: str) -> None:
    out = redact_document_text("voor " + raw + " na")
    assert secret not in out and "***" in out and out.startswith("voor ")
    assert "Basic" not in out and "Bearer abc" not in out


def test_redaction_does_not_mask_words_that_merely_contain_pass() -> None:
    plain = "De passage over de compass: zie bypass en passend werk."
    assert redact_document_text(plain) == plain


@pytest.mark.parametrize(
    "line",
    [
        "GET /api/shared-links/me?key=Ab12Cd34Ef56Gh78Ij90Kl12Mn34Op56 HTTP/1.1",  # gitleaks:allow - synthetisch
        "OPENAI_KEY=sk-proj-Ab12Cd34Ef56Gh78Ij90Kl12Mn34",  # gitleaks:allow - synthetisch
        "Cookie: immich_session=Ab12Cd34Ef56Gh78Ij90Kl12Mn34Op56",  # gitleaks:allow - synthetisch
        "api_key Kort9Geheim",  # gitleaks:allow - synthetisch
        "GET /x?auth=Kort9Geheim&n=1",  # gitleaks:allow - synthetisch
        "GET /x?sig=Kort9Geheim",  # gitleaks:allow - synthetisch
        "set-cookie: sid=Kort9Geheim; Path=/",  # gitleaks:allow - synthetisch
    ],
)
def test_log_redaction_masks_tokens_without_secret_keyword(line: str) -> None:
    out = redact_log_text("2026-11-28T10:00:01Z INFO " + line)
    assert "Ab12Cd34Ef56Gh78" not in out and "Kort9Geheim" not in out, out
    assert out.startswith("2026-11-28T10:00:01Z INFO ")


def test_document_redaction_keeps_ordinary_words_that_log_redaction_would_hit() -> None:
    plain = "author: Jan\ndesign: modern\nsession: ochtend\nmonkey=aap\n"
    assert redact_document_text(plain) == plain  # alleen logs krijgen de ruimere regels
