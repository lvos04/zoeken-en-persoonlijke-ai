"""Alembic-migraties programmatisch (ook in de alles-in-één image, via ``SEARCH_AI_ALEMBIC_DIR``)."""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from .config import Settings
from .db import Database
from .security.secrets import owner_only

log = logging.getLogger("search_ai.migrations")


def alembic_dir(settings: Settings) -> Path:
    if settings.alembic_dir is not None:
        return settings.alembic_dir
    return Path(__file__).resolve().parents[2] / "alembic"


def alembic_config(settings: Settings) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(alembic_dir(settings)))
    cfg.set_main_option("sqlalchemy.url", settings.database_url.replace("%", "%%"))
    return cfg


def head_revision(settings: Settings) -> str | None:
    return ScriptDirectory.from_config(alembic_config(settings)).get_current_head()


def upgrade(settings: Settings, revision: str = "head") -> None:
    command.upgrade(alembic_config(settings), revision)


def downgrade(settings: Settings, revision: str) -> None:
    command.downgrade(alembic_config(settings), revision)


def pending(settings: Settings, db: Database) -> bool:
    return db.current_revision() != head_revision(settings)


# Tabellen waarvan de back-up vóór een upgrade alleen de structuur bewaart, niet de inhoud (review P0, ADR-0008):
# - afgeleide index (documentverwijzingen, fragmenten, embeddings, transcriptverwijzingen) en zoekgeschiedenis: anders
#   zou een ingetrokken bron in /appdata/backups blijven bestaan ("intrekken laat geen restdata achter"). De index is
#   altijd herbouwbaar uit de bronnen (B07 §5).
# - spraaktranscripten en -intenties (B15-006: sessie verwijderen wist transcripten, niets daarvan in een back-up).
# - idempotency-antwoorden: kortlevend (7 dagen) en zonder waarde na een herstel.
BACKUP_SCHEMA_ONLY_TABLES = (
    "document_ref",
    "chunk",
    "embedding",
    "transcript_ref",
    "search_query",
    "transcript",
    "intent",
    "idempotency_record",
)


BACKUP_HERSTELSTAP_NL = (
    "Herstel: de dataset van /appdata laat het bestand niet op 0600 zetten (NFSv4-ACL). Zet in TrueNAS de ACL-modus "
    "van die dataset op Passthrough (of geef op /appdata/backups alleen gebruiker 568 rechten) en start de app opnieuw."
)


def dump_database(settings: Settings, target: Path) -> bool:
    """``pg_dump -Fc`` naar ``target`` zonder de inhoud van ``BACKUP_SCHEMA_ONLY_TABLES``; False bij een fout.

    De dump bevat de hele configuratie (bronnen, toestemming, ACL, audit): map 0700 en bestand 0600, ook tijdens het
    schrijven (V-085). De eigenaar is de gebruiker van het proces (568 in de image).
    """
    try:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with contextlib.suppress(OSError):  # een map van een ander (of een ACL-dataset) mag de dump niet tegenhouden
            os.chmod(target.parent, 0o700)
        target.unlink(missing_ok=True)
        # pg_dump schrijft in dit bestand; O_NOFOLLOW: nooit via een symlink buiten de eigen dataset
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            owner_only(fd)  # een NFSv4-ACL-dataset negeert de 0600 van open() (R-VEILIG-1)
            st = os.fstat(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        log.error("geen back-up: back-upbestand niet aan te maken (%s). %s", type(exc).__name__, BACKUP_HERSTELSTAP_NL)
        return False
    if st.st_uid != os.geteuid() or st.st_mode & 0o077:
        target.unlink(missing_ok=True)  # nooit een dump met te ruime rechten laten staan
        log.error(
            "geen back-up: het back-upbestand blijft niet op 0600 (rechten %o). %s",
            st.st_mode & 0o777,
            BACKUP_HERSTELSTAP_NL,
        )
        return False
    parts = urlsplit(settings.database_url.replace("postgresql+psycopg://", "postgresql://"))
    host = parse_qs(parts.query).get("host", [parts.hostname or ""])[0]
    cmd = [
        "pg_dump",
        "-Fc",
        "-f",
        str(target),
        "-h",
        host,
        "-U",
        parts.username or "search_ai",
        *[f"--exclude-table-data=public.{t}" for t in BACKUP_SCHEMA_ONLY_TABLES],
        (parts.path or "/search_ai").lstrip("/"),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)  # noqa: S603 (vaste argumenten)
    if result.returncode != 0:
        log.warning("pg_dump mislukt (code %s)", result.returncode)
        target.unlink(missing_ok=True)
        return False
    return True


def pre_upgrade_backup(settings: Settings, db: Database, backup_dir: Path, keep: int = 3) -> Path | None:
    """``pg_dump -Fc`` vóór openstaande migraties (alleen als er al een schema is). Faalt nooit hard.

    De dump bevat toestemming, ACL, bronnen, audit en koppeling, maar **niet** de inhoud van de afgeleide index, de
    zoekgeschiedenis of spraaktranscripten (zie ``BACKUP_SCHEMA_ONLY_TABLES``). Na een herstel uit zo'n back-up is de
    index leeg en moet opnieuw worden opgebouwd. Primaire gegevens staan nooit in deze database; die blijven bij hun
    eigenaar (bestanden, Immich, Jellyfin).
    """
    current = db.current_revision()
    if current is None or current == head_revision(settings):
        return None
    if shutil.which("pg_dump") is None:
        log.warning("pg_dump ontbreekt; geen back-up vóór upgrade")
        return None
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = backup_dir / f"voor-upgrade-{current}-{stamp}.dump"
    if not dump_database(settings, target):
        log.warning("back-up vóór upgrade mislukt; migratie gaat door")
        return None
    dumps = sorted(backup_dir.glob("voor-upgrade-*.dump"))
    for old in dumps[:-keep]:
        old.unlink(missing_ok=True)
    return target
