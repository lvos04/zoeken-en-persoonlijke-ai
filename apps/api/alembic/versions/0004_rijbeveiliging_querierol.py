"""Rijbeveiliging (RLS) met een aparte querierol voor de zoekroutes (I14-14-03, ADR-0019).

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-28

De ingebouwde database kent één eigenaarsrol, en die is superuser (initdb ``-U search_ai``): RLS geldt niet voor hem.
Daarom maakt deze migratie een tweede rol ``<database>_query`` (in de image ``search_ai_query``): LOGIN, geen superuser,
geen BYPASSRLS, geen eigenaar van iets en lid van geen enkele rol (dus geen ``SET ROLE`` naar de eigenaar). Hij heeft
alleen ``SELECT`` op de zoektabellen. De zoekroutes lezen via een eigen verbinding als deze rol; de worker en het
beheer blijven de eigenaarsrol gebruiken (die omzeilt RLS bewust: de tabellen staan niet op FORCE).

Het beleid drukt dezelfde regels uit als ``search_ai.search.acl.document_condition`` en leest de gebruikerscontext uit
sessievariabelen die de app per transactie zet (``set_config(..., true)`` = ``SET LOCAL``):
``search_ai.sub``, ``search_ai.roles`` (komma-lijst) en ``search_ai.kid`` (``true``/``false``). Ontbreekt er één,
dan ziet de rol niets (fail-closed). De rolnaam hangt aan de database, zodat testdatabases in één cluster elkaar
niet raken. De weg terug laat alle rijen staan: alleen beleid, rechten en de rol verdwijnen.
"""

# ruff: noqa: S608 - de SQL bestaat alleen uit vaste constanten in dit bestand, nooit uit invoer
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RLS_TABLES = ("document_ref", "chunk", "embedding", "transcript_ref")
READ_TABLES = ("index_source", "privacy_consent", "connector_permission", "access_scope", *RLS_TABLES)
POLICY = "zoek_querierol_lezen"

_SUB = "current_setting('search_ai.sub', true)"
_KID = "current_setting('search_ai.kid', true)"
_ROLES = "string_to_array(nullif(current_setting('search_ai.roles', true), ''), ',')"

# Zelfde regels als acl.document_condition (eigenaar, ACL per gebruiker of rol, visibility='owner', kinderfilter).
DOCUMENT_RULE = f"""
    {_KID} IN ('true', 'false')
    AND coalesce({_SUB}, '') <> ''
    AND (visibility = 'source' OR owner_sub = {_SUB})
    AND ({_KID} = 'false' OR (kid_safe AND classification <> 'sensitive'))
    AND EXISTS (
        SELECT 1 FROM index_source s
        WHERE s.id = document_ref.source_id
          AND s.status = 'active'
          AND ({_KID} = 'false' OR (s.kid_allowed AND s.classification <> 'sensitive'))
          AND EXISTS (
              SELECT 1 FROM privacy_consent c
              WHERE c.source_id = s.id AND c.revoked_at IS NULL AND (c.expires_at IS NULL OR c.expires_at > now())
          )
          AND EXISTS (SELECT 1 FROM connector_permission p WHERE p.source_id = s.id AND p.revoked_at IS NULL)
          AND EXISTS (
              SELECT 1 FROM access_scope a
              WHERE a.source_id = s.id AND a.revoked_at IS NULL AND a.permission = 'read'
                AND ((a.principal_type = 'user' AND a.principal_id = {_SUB})
                     OR (a.principal_type = 'role' AND a.principal_id = ANY ({_ROLES})))
          )
    )
"""
# Afgeleide rijen volgen hun document; de subquery valt zelf onder het beleid van document_ref (resp. chunk).
CHILD_RULES = {
    "chunk": "EXISTS (SELECT 1 FROM document_ref d WHERE d.id = chunk.document_id AND d.source_id = chunk.source_id)",
    "transcript_ref": (
        "EXISTS (SELECT 1 FROM document_ref d "
        "WHERE d.id = transcript_ref.document_id AND d.source_id = transcript_ref.source_id)"
    ),
    "embedding": "EXISTS (SELECT 1 FROM chunk c WHERE c.id = embedding.chunk_id AND c.source_id = embedding.source_id)",
}

ROLE_ATTRS = "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS"


def upgrade() -> None:
    tables = ", ".join(READ_TABLES)
    op.execute(
        f"""
DO $$
DECLARE r text := current_database() || '_query';
BEGIN
    IF length(r) > 63 THEN
        RAISE EXCEPTION 'databasenaam te lang voor de querierol %', r;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
        EXECUTE format('ALTER ROLE %I {ROLE_ATTRS}', r);
    ELSE
        EXECUTE format('CREATE ROLE %I {ROLE_ATTRS}', r);
    END IF;
    IF EXISTS (SELECT 1 FROM pg_auth_members m JOIN pg_roles q ON q.oid = m.member WHERE q.rolname = r) THEN
        RAISE EXCEPTION 'querierol % is lid van een andere rol; dat mag niet (rijbeveiliging)', r;
    END IF;
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), r);
    EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', r);
    EXECUTE format('GRANT SELECT ON {tables} TO %I', r);
END $$;
"""
    )
    op.execute("ALTER TABLE document_ref ENABLE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY {POLICY} ON document_ref FOR SELECT USING ({DOCUMENT_RULE})")
    for table, rule in CHILD_RULES.items():
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY {POLICY} ON {table} FOR SELECT USING ({rule})")


def downgrade() -> None:
    for table in RLS_TABLES:
        op.execute(f"DROP POLICY IF EXISTS {POLICY} ON {table}")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    # Alleen de eigen rechten intrekken en de rol weggooien; nooit DROP OWNED (dat zou objecten van de rol wissen).
    # Bezit de rol toch iets of heeft hij elders nog rechten, dan faalt DROP ROLE zichtbaar en blijft alles staan.
    tables = ", ".join(READ_TABLES)
    op.execute(
        f"""
DO $$
DECLARE r text := current_database() || '_query';
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
        EXECUTE format('REVOKE ALL ON {tables} FROM %I', r);
        EXECUTE format('REVOKE ALL ON SCHEMA public FROM %I', r);
        EXECUTE format('REVOKE ALL ON DATABASE %I FROM %I', current_database(), r);
        EXECUTE format('DROP ROLE %I', r);
    END IF;
END $$;
"""
    )
