"""Regressie R-VEILIG-1/2 (review S-P5-19): dump op een NFSv4-ACL-dataset en intrekking die een herstel overleeft."""

from __future__ import annotations

import logging
import stat
import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from search_ai.config import Settings
from search_ai.migrations import dump_database
from search_ai.search import revocations
from search_ai.search.models import IndexSource
from tests.conftest import idem
from tests.integration.test_b07_001_consent import search
from tests.integration.test_b07_002_ingest_files import active_source, reindex, worker
from tests.integration.test_b07_006_portabiliteit import _pg_args, _restore, doc_keys, ingest
from tests.integration.test_review_p0 import _use_client_tools_of_server_version
from tests.unit.test_hublink import acl_dataset

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("chmod", ["werkt", "geweigerd", "genegeerd"])
def test_dump_op_acl_dataset_is_0600_of_geweigerd(
    chmod: str, clean_db: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _use_client_tools_of_server_version(clean_db, monkeypatch)
    acl_dataset(monkeypatch, chmod=chmod, herkend=True)
    target = tmp_path / "backups" / "kopie.dump"
    with caplog.at_level(logging.ERROR, logger="search_ai.migrations"):
        ok = dump_database(Settings(database_url=clean_db), target)
    if chmod == "werkt":
        assert ok and stat.S_IMODE(target.stat().st_mode) == 0o600
    else:  # nooit een dump met te ruime rechten, en nooit stilletjes geen back-up
        assert not ok and not target.exists()
        assert "geen back-up" in caplog.text and "Herstel:" in caplog.text


def test_dump_volgt_geen_symlink(clean_db: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _use_client_tools_of_server_version(clean_db, monkeypatch)
    (tmp_path / "backups").mkdir(mode=0o700)
    elders = tmp_path / "elders"
    target = tmp_path / "backups" / "kopie.dump"
    real_unlink = Path.unlink
    # de symlink verschijnt tussen het opruimen en het openen (race): O_NOFOLLOW moet weigeren
    monkeypatch.setattr(
        Path,
        "unlink",
        lambda p, missing_ok=False: (real_unlink(p, missing_ok=missing_ok), p == target and p.symlink_to(elders)),
    )
    assert not dump_database(Settings(database_url=clean_db), target)
    assert not elders.exists()


@pytest.mark.parametrize("copy", ["volledige_kopie", "back-up_van_de_app"])
def test_herstel_brengt_ingetrokken_bron_niet_terug(
    copy: str,
    paired_client: Any,
    auth: Any,
    shares: Any,
    fake_hub: Any,
    clean_db: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = paired_client
    _use_client_tools_of_server_version(clean_db, monkeypatch)
    sid = active_source(client, auth, shares.a)
    ingest(client, auth, fake_hub, sid)
    dump = tmp_path / "kopie.dump"
    if copy == "volledige_kopie":
        subprocess.run(["pg_dump", "-Fc", "-f", str(dump), *_pg_args(clean_db)], check=True, capture_output=True)
    else:
        assert dump_database(client.app.state.settings, dump)
    r = client.post(
        f"/search/v1/sources/{sid}/revoke", json={"reden": "weg"}, headers=idem(auth("viewer", sub="user-a"))
    )
    assert r.status_code == 200 and r.json()["opschonen"]["status"] == "succeeded"
    assert sid in revocations.read(client.app.state.settings)

    _restore(client, clean_db, dump)  # live app, geen herstart
    assert search(client, auth, "verbouwing", "user-a")["items"] == []
    with client.app.state.db.sessions() as s:
        assert s.scalar(select(IndexSource.status).where(IndexSource.id == uuid.UUID(sid))) == "revoked"
    rr = reindex(client, auth, sid)
    if rr.status_code == 202:
        ingest(client, auth, fake_hub, sid)
    assert rr.status_code == 409
    assert search(client, auth, "verbouwing", "user-a")["items"] == [] and doc_keys(client, sid) == set()


def test_worker_indexeert_niet_na_herstel(
    paired_client: Any,
    auth: Any,
    shares: Any,
    fake_hub: Any,
    clean_db: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = paired_client
    _use_client_tools_of_server_version(clean_db, monkeypatch)
    sid = active_source(client, auth, shares.a)
    ingest(client, auth, fake_hub, sid)
    dump = tmp_path / "kopie.dump"
    subprocess.run(["pg_dump", "-Fc", "-f", str(dump), *_pg_args(clean_db)], check=True, capture_output=True)
    r = client.post(
        f"/search/v1/sources/{sid}/revoke", json={"reden": "weg"}, headers=idem(auth("viewer", sub="user-a"))
    )
    assert r.status_code == 200
    _restore(client, clean_db, dump)
    assert doc_keys(client, sid)  # de volledige kopie bevat de index weer
    w = worker(client, fake_hub)
    w.ingest_step()  # zonder verzoek op /search/v1: de worker past de intrekking zelf toe
    assert w.state.stats["revoked_after_restore"] == 1
    with client.app.state.db.sessions() as s:
        assert s.scalar(select(IndexSource.status).where(IndexSource.id == uuid.UUID(sid))) == "revoked"
    assert doc_keys(client, sid) == set()


def test_onleesbaar_register_is_fail_closed(paired_client: Any, auth: Any) -> None:
    settings = paired_client.app.state.settings
    path = settings.secrets_dir / revocations.FILE_NAME
    path.write_text("kapot")
    path.chmod(0o600)
    r = paired_client.get("/search/v1/sources", headers=auth("viewer", sub="user-a"))
    assert r.status_code == 503 and r.json()["code"] == "intrekkingen_onleesbaar"
    path.chmod(0o644)
    path.write_text('{"versie": 1, "bronnen": {}}')
    assert paired_client.get("/search/v1/sources", headers=auth("viewer", sub="user-a")).status_code == 503
