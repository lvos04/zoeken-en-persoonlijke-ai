"""Aanvalsproef review S-P5-11: logregels met een token zonder sleutelwoord."""

from __future__ import annotations

from typing import Any

import pytest

from tests.conftest import FakeHub, Shares
from tests.integration.test_b07_002_ingest_files import active_source, reindex, run_ingest, runs, worker
from tests.integration.test_b07_002_ingest_logs import chunks

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "line",
    [
        "GET /api/shared-links/me?key=Ab12Cd34Ef56Gh78Ij90Kl12Mn34Op56 HTTP/1.1",  # gitleaks:allow - synthetisch
        "OPENAI_KEY=sk-proj-Ab12Cd34Ef56Gh78Ij90Kl12Mn34",  # gitleaks:allow - synthetisch
        "Cookie: immich_session=Ab12Cd34Ef56Gh78Ij90Kl12Mn34Op56",  # gitleaks:allow - synthetisch
    ],
)
def test_log_tokens_without_keyword(
    paired_client: Any, auth: Any, shares: Shares, fake_hub: FakeHub, line: str
) -> None:
    client = paired_client
    for p in shares.a.rglob("*"):
        if p.is_file():
            p.unlink()
    (shares.a / "app.log").write_text(f"2026-11-28T10:00:01Z INFO {line}\n", encoding="utf-8")
    sid = active_source(client, auth, shares.a, kind="logs", name="Logs")
    assert reindex(client, auth, sid).status_code == 202
    run_ingest(worker(client, fake_hub))
    assert runs(client, auth, sid)["laatste_indexrun"]["status"] == "succeeded"
    assert "Ab12Cd34Ef56Gh78Ij90Kl12Mn34" not in "\n".join(chunks(client, sid))
