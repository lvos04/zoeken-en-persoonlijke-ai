"""Intrekkingen buiten de database (B07-006, R-VEILIG-2): ``<data>/secrets/ingetrokken-bronnen.json``.

Een teruggezette databasekopie bevat de bron en de toestemming van vóór de intrekking. Daarom legt ``service.revoke``
elke intrekking ook in dit bestand vast (0600, zoals de geheimen), en past :func:`apply` ze daarna opnieuw toe: bij de
start van de API, in elke ronde van de worker vóór het indexeren en vóór elk verzoek op ``/search/v1``. Een bron uit
het bestand die in de database niet ``revoked`` is, wordt opnieuw ingetrokken en opgeschoond; zo wordt er niets
geïndexeerd of gevonden wat ooit is ingetrokken. Grens: een terugrol van de hele dataset ``/appdata`` (ZFS-snapshot)
zet ook dit bestand terug.

Een onleesbaar bestand (andere eigenaar, te ruime rechten, symlink, kapotte inhoud) is fail-closed
(:class:`RegisterUnreadable`): de zoekroutes geven 503 en de worker indexeert niet.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import Settings
from ..security.secrets import own_secret, owner_only

FILE_NAME = "ingetrokken-bronnen.json"
LOCK_NAME = ".ingetrokken-bronnen.lock"
HERSTELSTAP_NL = (
    "Het bestand /appdata/secrets/ingetrokken-bronnen.json is onleesbaar (andere eigenaar, te ruime rechten of kapot). "
    "Geef het eigenaar 568 en rechten 0600, of zet het terug uit een snapshot; verwijder het niet: dan kunnen "
    "ingetrokken bronnen na een herstel terugkomen."
)
_mutex = threading.Lock()


class RegisterUnreadable(RuntimeError):
    pass


def _path(settings: Settings) -> Path:
    return settings.secrets_dir / FILE_NAME


@contextlib.contextmanager
def _flock(settings: Settings) -> Iterator[None]:
    settings.secrets_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(settings.secrets_dir / LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        owner_only(fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def read(settings: Settings) -> dict[str, str]:
    """Bron-id → intrektijd. Geen bestand: leeg. Onleesbaar: :class:`RegisterUnreadable`."""
    try:
        fd = os.open(_path(settings), os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise RegisterUnreadable(HERSTELSTAP_NL) from exc
    try:
        with os.fdopen(fd, "rb") as fh:
            if not own_secret(fh.fileno()):
                raise RegisterUnreadable(HERSTELSTAP_NL)
            doc = json.loads(fh.read().decode("utf-8"))
        items = doc["bronnen"]
        if doc.get("versie") != 1 or not isinstance(items, dict):
            raise ValueError("onbekende vorm")
        return {str(uuid.UUID(k)): str(v) for k, v in items.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise RegisterUnreadable(HERSTELSTAP_NL) from exc


def record(settings: Settings, source_id: uuid.UUID, revoked_at: str) -> None:
    """Voegt een intrekking toe (atomair, 0600). ``RegisterUnreadable`` of ``OSError`` als dat niet kan."""
    with _mutex, _flock(settings):
        items = read(settings)
        if str(source_id) in items:
            return
        items[str(source_id)] = revoked_at
        data = (json.dumps({"versie": 1, "bronnen": dict(sorted(items.items()))}, indent=1) + "\n").encode()
        tmp = settings.secrets_dir / f".{FILE_NAME}.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            owner_only(fd)  # een ACL-dataset negeert de 0600 van open()
            ok = own_secret(fd)
            if ok:
                os.write(fd, data)
                os.fsync(fd)
        finally:
            os.close(fd)
        if not ok:
            tmp.unlink(missing_ok=True)
            raise RegisterUnreadable(HERSTELSTAP_NL)
        os.replace(tmp, _path(settings))


def apply(sessions: Callable[[], AbstractContextManager[Session]], settings: Settings) -> int:
    """Trekt bronnen uit het register die in de database (weer) niet ingetrokken zijn opnieuw in; geeft het aantal."""
    ids = read(settings)
    if not ids:
        return 0
    from . import service
    from .models import IndexSource

    done = 0
    with sessions() as s:
        stmt = select(IndexSource).where(
            IndexSource.id.in_([uuid.UUID(i) for i in ids]), IndexSource.status != "revoked"
        )
        for src in s.scalars(stmt.with_for_update()):
            service.revoke(
                s, settings, service.SYSTEM_RESTORE, src, "ingetrokken vóór een herstel", str(uuid.uuid4()), system=True
            )
            done += 1
        if done:
            s.commit()
    return done
