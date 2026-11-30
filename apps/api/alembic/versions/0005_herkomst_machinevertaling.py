"""Herkomst ``machine_translation`` en fragmenten met een eigen transcript (B07-004, Δ-ZK-1, S-P5-16).

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-29

- ``transcript_ref.origin`` krijgt de toegestane waarde ``machine_translation`` (naast ``existing`` en ``asr_opt_in``),
  afgedwongen met de bestaande controle-constraint ``ck_transcript_ref_origin``.
- ``chunk.transcript_id`` wijst naar het transcript waar een fragment uit komt, via de samengestelde sleutel
  ``(transcript_id, document_id)`` → ``transcript_ref(id, document_id)``: een fragment hangt nooit aan het transcript
  van een ander document. Zo is de herkomst (ook "machinevertaling") in elk zoekresultaat af te leiden.
- ``ck_chunk_transcript_for_timecode``: een fragment met tijdcodes heeft altijd een transcript (geen verzonnen
  tijdcodes). Een bestaand fragment met tijdcodes wordt gekoppeld aan het transcript van zijn document als dat er
  precies één heeft; de rest (geen of meer transcripten: niet eenduidig) is ongeldige afgeleide indexdata en wordt
  verwijderd, met een gewiste ETag en inhoudshash van het document zodat de volgende run het opnieuw leest en de
  fragmenten opnieuw opbouwt. Geen ingest schreef zulke
  fragmenten vóór deze migratie; de index is herbouwbaar uit de bron.

Alleen afgeleide indexdata; geen gebruikers-, kijk- of MediaGuard-gegevens. De weg terug verwijdert eerst de
transcripten met herkomst ``machine_translation`` (en via de cascade hun fragmenten), omdat de oude constraint die
waarde niet kent; de volgende indexrun leest ze opnieuw zodra de migratie weer omhoog is.
"""

# ruff: noqa: S608 - de SQL bestaat alleen uit vaste constanten in dit bestand, nooit uit invoer
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_LINK = """
UPDATE chunk c SET transcript_id = t.id
FROM transcript_ref t
WHERE c.start_ms IS NOT NULL AND c.transcript_id IS NULL AND t.document_id = c.document_id
  AND (SELECT count(*) FROM transcript_ref t2 WHERE t2.document_id = c.document_id) = 1
"""
_UNLINKED = "start_ms IS NOT NULL AND transcript_id IS NULL"
_MACHINE = "SELECT id FROM transcript_ref WHERE origin = 'machine_translation'"
_MACHINE_DOCS = "SELECT document_id FROM transcript_ref WHERE origin = 'machine_translation'"


def upgrade() -> None:
    op.drop_constraint(op.f("ck_transcript_ref_origin"), "transcript_ref", type_="check")
    op.create_check_constraint(
        op.f("ck_transcript_ref_origin"), "transcript_ref", "origin IN ('existing','asr_opt_in','machine_translation')"
    )
    op.create_unique_constraint(op.f("uq_transcript_ref_id_document_id"), "transcript_ref", ["id", "document_id"])
    op.add_column("chunk", sa.Column("transcript_id", sa.UUID(), nullable=True))
    op.create_foreign_key(
        op.f("fk_chunk_transcript_id_transcript_ref"),
        "chunk",
        "transcript_ref",
        ["transcript_id", "document_id"],
        ["id", "document_id"],
        ondelete="CASCADE",
    )
    op.create_index("ix_chunk_transcript_id", "chunk", ["transcript_id"], unique=False)
    op.execute(_LINK)
    # niet eenduidig te koppelen: ongeldig (zie docstring); ETag en inhoudshash wissen: de volgende run bouwt opnieuw op
    op.execute(
        f"UPDATE document_ref SET source_etag = NULL, content_sha256 = NULL"
        f" WHERE id IN (SELECT document_id FROM chunk WHERE {_UNLINKED})"
    )
    op.execute(f"DELETE FROM chunk WHERE {_UNLINKED}")
    op.create_check_constraint(
        op.f("ck_chunk_transcript_for_timecode"), "chunk", "start_ms IS NULL OR transcript_id IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_chunk_transcript_for_timecode"), "chunk", type_="check")
    op.drop_index("ix_chunk_transcript_id", table_name="chunk")
    op.drop_constraint(op.f("fk_chunk_transcript_id_transcript_ref"), "chunk", type_="foreignkey")
    # ETag én inhoudshash wissen: anders ziet de volgende run "zelfde inhoud" en bouwt hij de fragmenten niet op
    op.execute(f"UPDATE document_ref SET source_etag = NULL, content_sha256 = NULL WHERE id IN ({_MACHINE_DOCS})")
    op.execute(f"DELETE FROM chunk WHERE transcript_id IN ({_MACHINE})")
    op.drop_column("chunk", "transcript_id")
    op.drop_constraint(op.f("uq_transcript_ref_id_document_id"), "transcript_ref", type_="unique")
    op.execute("DELETE FROM transcript_ref WHERE origin = 'machine_translation'")
    op.drop_constraint(op.f("ck_transcript_ref_origin"), "transcript_ref", type_="check")
    op.create_check_constraint(
        op.f("ck_transcript_ref_origin"), "transcript_ref", "origin IN ('existing','asr_opt_in')"
    )
