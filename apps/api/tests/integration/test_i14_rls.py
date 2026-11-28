"""I14-14-03: rijbeveiliging (RLS) met een aparte querierol (migratie 0004, ADR-0019).

Negatief: de querierol ziet zonder context niets, ziet met de context van B zonder ``WHERE`` geen rij van A, kan niet
naar de eigenaarsrol wisselen, kan geen beleid uitzetten en niet schrijven; een kinderprofiel ziet via de rol geen
niet-kindveilige rij. Positief: het beleid laat precies door wat ``acl.document_condition`` doorlaat, en de zoekroute
filtert ook zonder de ``WHERE`` (dubbel slot). Migratie: op, neer en weer op op een gevulde database laat alle rijen
staan.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import create_engine, func, select, text, true
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.orm import Session

from search_ai.config import Settings
from search_ai.search import acl, fulltext, rls
from search_ai.search.models import AccessScope, ConnectorPermission, DocumentRef, IndexSource, PrivacyConsent
from search_ai.security.auth import Principal
from tests.integration.helpers import simulate_ingest

pytestmark = pytest.mark.integration

RLS_TABLES = ("document_ref", "chunk", "embedding", "transcript_ref")


def user(sub: str, *roles: str) -> Principal:
    return Principal(kind="user", subject=sub, roles=frozenset(roles or ("viewer",)))


def _source(s: Session, owner: str, *, kid: bool = False, grants: tuple[tuple[str, str], ...] = ()) -> IndexSource:
    src = IndexSource(
        kind="files",
        name=f"bron-{owner}",
        owner_sub=owner,
        created_by=owner,
        updated_by=owner,
        allowed_paths=[f"/bronnen/{owner}"],
        status="active",
        classification="internal" if kid else "sensitive",
        kid_allowed=kid,
    )
    s.add(src)
    s.flush()
    c = PrivacyConsent(
        source_id=src.id,
        subject_sub=owner,
        purpose="search_index",
        scopes=["content.read"],
        snapshot_sha256="0" * 64,
        consent_text_version="t",
        granted_by=owner,
    )
    s.add(c)
    s.flush()
    s.add(ConnectorPermission(source_id=src.id, consent_id=c.id, scope="content.read", granted_by=owner))
    for ptype, pid in (("user", owner), *grants):
        s.add(AccessScope(source_id=src.id, principal_type=ptype, principal_id=pid, created_by=owner))
    s.flush()
    return src


def _fill(s: Session) -> dict[str, Any]:
    """Bronnen van A, B en een gedeelde kinderbron; elk document met chunk, embedding en transcript."""
    a = _source(s, "user-a")
    b = _source(s, "user-b")
    k = _source(s, "ouder", kid=True, grants=(("role", "kind"), ("user", "user-b")))
    tc = [(0, 1000)]
    docs = {
        "a": simulate_ingest(s, a.id, "/bronnen/a/keuken.txt", ["keuken van a"], timecodes=tc),
        "a_prive": simulate_ingest(
            s, a.id, "/bronnen/a/prive.txt", ["keuken prive"], visibility="owner", owner_sub="user-a", timecodes=tc
        ),
        "b": simulate_ingest(s, b.id, "/bronnen/b/keuken.txt", ["keuken van b"], timecodes=tc),
        "kind_veilig": simulate_ingest(
            s,
            k.id,
            "/bronnen/k/sprookje.txt",
            ["keuken sprookje"],
            kid_safe=True,
            classification="internal",
            timecodes=tc,
        ),
        "kind_onveilig": simulate_ingest(
            s, k.id, "/bronnen/k/nieuws.txt", ["keuken nieuws"], classification="internal", timecodes=tc
        ),
    }
    s.commit()
    return {"src": {"a": a.id, "b": b.id, "k": k.id}, "docs": {n: d.id for n, d in docs.items()}}


@pytest.fixture
def filled(clean_db: str) -> Iterator[tuple[Session, dict[str, Any]]]:
    eng = create_engine(clean_db)
    with Session(eng) as s:
        yield s, _fill(s)
    eng.dispose()


def _visible_docs(s: Session, p: Principal, query: str = "SELECT id FROM document_ref") -> set[uuid.UUID]:
    with rls.as_query_role(s, p, 5000) as conn:
        return {r[0] for r in conn.execute(text(query))}


def _source_of(s: Session, p: Principal, table: str) -> set[uuid.UUID]:
    with rls.as_query_role(s, p, 5000) as conn:
        return {r[0] for r in conn.execute(text(f"SELECT source_id FROM {table}"))}  # noqa: S608 - vaste tabelnaam


def test_query_role_is_no_superuser_owner_or_member(filled: tuple[Session, dict[str, Any]]) -> None:
    s, _ = filled
    role = rls.query_role(s.execute(text("SELECT current_database()")).scalar_one())
    row = s.execute(
        text("SELECT rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolinherit FROM pg_roles WHERE rolname = :r"),
        {"r": role},
    ).one()
    assert tuple(row) == (False, False, False, False, False)
    assert (
        s.execute(
            text("SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member WHERE r.rolname = :r"),
            {"r": role},
        ).scalar_one()
        == 0
    )
    owned = s.execute(
        text("SELECT count(*) FROM pg_class WHERE relowner = (SELECT oid FROM pg_roles WHERE rolname = :r)"),
        {"r": role},
    ).scalar_one()
    assert owned == 0
    flags = dict(
        s.execute(
            text("SELECT relname, relrowsecurity FROM pg_class WHERE relname = ANY(:t)"), {"t": list(RLS_TABLES)}
        ).all()
    )
    assert flags == dict.fromkeys(RLS_TABLES, True)


def test_query_role_without_session_variables_sees_nothing(filled: tuple[Session, dict[str, Any]]) -> None:
    s, _ = filled
    for table in RLS_TABLES:
        assert s.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() >= 5  # noqa: S608 - eigenaar ziet alles
    with rls.query_engine(s).connect() as conn:  # geen set_config: geen gebruikerscontext
        assert conn.execute(text("SELECT current_user")).scalar_one().endswith("_query")
        for table in RLS_TABLES:
            assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 0  # noqa: S608
        # alleen een sub zonder kinderwaarde is ook geen geldige context (fail-closed)
        conn.execute(text("SELECT set_config('search_ai.sub', 'user-a', false)"))
        assert conn.execute(text("SELECT count(*) FROM document_ref")).scalar_one() == 0
    # een service-token (geen gebruiker) ziet via de rol ook niets
    assert _visible_docs(s, Principal(kind="service", subject="hub", roles=frozenset({"service"}))) == set()


def test_user_b_context_without_where_sees_no_row_of_a(filled: tuple[Session, dict[str, Any]]) -> None:
    s, d = filled
    b = user("user-b")
    seen = _visible_docs(s, b)
    assert d["docs"]["b"] in seen  # positief: B ziet zijn eigen rijen
    assert not seen & {d["docs"]["a"], d["docs"]["a_prive"]}
    for table in RLS_TABLES:
        sources = _source_of(s, b, table)
        assert d["src"]["b"] in sources and d["src"]["a"] not in sources, table


def test_owner_only_document_stays_with_its_owner(filled: tuple[Session, dict[str, Any]]) -> None:
    s, d = filled
    # A deelt zijn bron met de rol viewer; een andere viewer ziet het gewone document wel, het privédocument niet
    s.add(AccessScope(source_id=d["src"]["a"], principal_type="role", principal_id="viewer", created_by="user-a"))
    s.commit()
    other = _visible_docs(s, user("user-c"))
    assert d["docs"]["a"] in other and d["docs"]["a_prive"] not in other
    assert d["docs"]["a_prive"] in _visible_docs(s, user("user-a"))


def test_kid_profile_sees_no_unsafe_row_via_the_role(filled: tuple[Session, dict[str, Any]]) -> None:
    s, d = filled
    kid = user("kind-1", "kind", "viewer")  # kind wint van andere rollen
    assert _visible_docs(s, kid) == {d["docs"]["kind_veilig"]}
    with rls.as_query_role(s, kid, 5000) as conn:
        for table in ("chunk", "embedding", "transcript_ref"):
            assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 1, table  # noqa: S608
    # zonder kinderprofiel ziet B (met een gebruikersregel op de kinderbron) beide documenten
    assert {d["docs"]["kind_veilig"], d["docs"]["kind_onveilig"]} <= _visible_docs(s, user("user-b"))
    # een kinderprofiel ziet ook een gevoelige bron nooit, ook niet met een regel voor zijn eigen sub
    s.add(AccessScope(source_id=d["src"]["a"], principal_type="user", principal_id="kind-1", created_by="user-a"))
    s.commit()
    assert _visible_docs(s, kid) == {d["docs"]["kind_veilig"]}


@pytest.mark.parametrize(
    "stmt",
    [
        "SET ROLE {owner}",
        "SET SESSION AUTHORIZATION {owner}",
        "ALTER TABLE document_ref DISABLE ROW LEVEL SECURITY",
        "DROP POLICY zoek_querierol_lezen ON document_ref",
        "CREATE POLICY alles ON document_ref FOR SELECT USING (true)",
        "ALTER ROLE {role} BYPASSRLS",
        "UPDATE document_ref SET visibility = 'source'",
        "DELETE FROM chunk",
        "INSERT INTO access_scope (id, source_id, principal_type, principal_id, permission, created_by, created_at) "
        "SELECT gen_random_uuid(), id, 'user', 'user-b', 'read', 'x', now() FROM index_source",
        "SELECT count(*) FROM search_query",
    ],
)
def test_query_role_cannot_escalate_or_write(filled: tuple[Session, dict[str, Any]], stmt: str) -> None:
    s, _ = filled
    owner = s.execute(text("SELECT current_user")).scalar_one()
    role = rls.query_role(s.execute(text("SELECT current_database()")).scalar_one())
    denied = r"(?i)permission denied|must be owner|must be superuser"
    with (
        pytest.raises((ProgrammingError, DBAPIError), match=denied),
        rls.as_query_role(s, user("user-b"), 5000) as conn,
    ):
        conn.execute(text(stmt.format(owner=owner, role=role)))
    assert s.execute(text("SELECT relrowsecurity FROM pg_class WHERE relname = 'document_ref'")).scalar_one() is True


def test_row_security_off_is_refused_not_bypassed(filled: tuple[Session, dict[str, Any]]) -> None:
    s, _ = filled
    refused = pytest.raises((ProgrammingError, DBAPIError), match="row-level security")
    with refused, rls.as_query_role(s, user("user-b"), 5000) as conn:
        conn.execute(text("SET LOCAL row_security = off"))
        conn.execute(text("SELECT count(*) FROM document_ref"))


@pytest.mark.parametrize(
    "p",
    [
        user("user-a"),
        user("user-b"),
        user("user-c"),
        user("kind-1", "kind"),
        user("ouder-x", "admin"),
        user("user-a", "kind"),
    ],
    ids=lambda p: f"{p.subject}-{'-'.join(sorted(p.roles))}",
)
def test_policy_matches_acl_document_condition(filled: tuple[Session, dict[str, Any]], p: Principal) -> None:
    s, d = filled
    s.add(AccessScope(source_id=d["src"]["a"], principal_type="role", principal_id="admin", created_by="user-a"))
    s.commit()
    by_where = set(s.scalars(select(DocumentRef.id).where(acl.document_condition(p))))
    assert by_where == _visible_docs(s, p)


def test_search_route_filters_by_rls_even_without_where(
    filled: tuple[Session, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    s, d = filled
    kw: dict[str, Any] = {"source_id": None, "kind": None, "limit": 20, "cursor": None}
    hits = {i["document_id"] for i in fulltext.search(s, user("user-b"), "keuken", **kw)["items"]}
    assert str(d["docs"]["b"]) in hits and str(d["docs"]["a"]) not in hits
    # tweede slot: zonder de ACL-WHERE houdt de rijbeveiliging de rijen van A nog steeds tegen
    monkeypatch.setattr(acl, "document_condition", lambda _p: true())
    hits = {i["document_id"] for i in fulltext.search(s, user("user-b"), "keuken", **kw)["items"]}
    assert str(d["docs"]["b"]) in hits
    assert not hits & {str(d["docs"]["a"]), str(d["docs"]["a_prive"])}


def test_migration_up_down_up_keeps_all_rows() -> None:
    """Op een gevulde database van de vorige stand (0003): op, neer naar 0003 en weer op; geen rij gaat verloren."""
    from search_ai.migrations import downgrade, upgrade
    from tests.conftest import recreate_database

    url = recreate_database("zoek_test_mig0004")
    settings = Settings(database_url=url)
    upgrade(settings, "0003")
    eng = create_engine(url)
    tables = ("index_source", "privacy_consent", "connector_permission", "access_scope", *RLS_TABLES)

    def counts() -> dict[str, int]:
        with eng.connect() as c:
            return {t: c.execute(text(f"SELECT count(*) FROM {t}")).scalar_one() for t in tables}  # noqa: S608

    def role_exists() -> bool:
        with eng.connect() as c:
            return bool(
                c.execute(text("SELECT count(*) FROM pg_roles WHERE rolname = 'zoek_test_mig0004_query'")).scalar()
            )

    try:
        with Session(eng) as s:
            _fill(s)
        before = counts()
        assert min(before.values()) >= 3
        upgrade(settings)
        assert counts() == before and role_exists()
        downgrade(settings, "0003")
        assert counts() == before and not role_exists()
        with eng.connect() as c:
            assert (
                c.execute(text("SELECT count(*) FROM pg_policies WHERE policyname = 'zoek_querierol_lezen'")).scalar()
                == 0
            )
            assert not any(
                c.execute(
                    text("SELECT relrowsecurity FROM pg_class WHERE relname = ANY(:t)"), {"t": list(RLS_TABLES)}
                ).scalars()
            )
        upgrade(settings)
        assert counts() == before and role_exists()
        with Session(eng) as s:
            assert s.scalar(select(func.count()).select_from(DocumentRef)) == before["document_ref"]
    finally:
        eng.dispose()
        downgrade(settings, "0003")  # rol opruimen (de database zelf wordt bij de volgende run opnieuw gemaakt)
