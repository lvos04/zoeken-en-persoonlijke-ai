"""Zoekqueries onder de querierol met rijbeveiliging (I14-14-03, migratie 0004, ADR-0019).

De zoekroute leest via een eigen verbinding als ``<database>_query``: geen superuser, geen eigenaar, lid van geen rol.
Per transactie zet de app de gebruikerscontext met ``set_config(..., true)`` (= ``SET LOCAL``); het beleid in de
database laat dan alleen rijen door die ``acl.document_condition`` ook toelaat. De ``WHERE`` blijft staan: dubbel slot.
Zonder context (of voor een service-token) ziet de rol niets.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from ..security.auth import Principal
from .models import ROLE_NAMES

QUERY_ROLE_SUFFIX = "_query"


def query_role(database: str) -> str:
    """Naam van de querierol bij een database (zelfde regel als migratie 0004: ``current_database() || '_query'``)."""
    return database + QUERY_ROLE_SUFFIX


@lru_cache(maxsize=16)
def _engine_for(owner_url: str) -> Engine:
    url = make_url(owner_url)
    if not url.database:
        raise ValueError("database-URL zonder databasenaam: de querierol is niet te bepalen")
    # Zelfde host/socket als de eigenaar. De image gebruikt alleen de unix-socket (0700, trust): geen wachtwoord. Buiten
    # de image (bv. een test-PostgreSQL met scram) zet de beheerder zelf een wachtwoord op de rol en deze variabele.
    password = os.environ.get("SEARCH_AI_QUERY_ROLE_PASSWORD") or None
    return create_engine(
        url.set(username=query_role(url.database), password=password),
        pool_pre_ping=True,
        pool_size=2,
        max_overflow=3,
        hide_parameters=True,
    )


def query_engine(session: Session) -> Engine:
    return _engine_for(session.get_bind().engine.url.render_as_string(hide_password=False))


def context_params(principal: Principal) -> dict[str, str]:
    """Sessievariabelen voor het beleid; een service-token krijgt een lege ``sub`` en ziet dus niets."""
    if not principal.is_user:
        return {"sub": "", "roles": "", "kid": "true"}
    roles = ",".join(sorted(r for r in principal.roles if r in ROLE_NAMES))
    return {"sub": principal.subject, "roles": roles, "kid": "true" if principal.is_kid else "false"}


@contextmanager
def as_query_role(session: Session, principal: Principal, statement_timeout_ms: int) -> Iterator[Connection]:
    """Eén transactie als querierol (alleen SELECT-recht) met de context van ``principal`` (alles ``SET LOCAL``)."""
    with query_engine(session).connect() as conn, conn.begin():
        conn.execute(
            text(
                "SELECT set_config('search_ai.sub', :sub, true), set_config('search_ai.roles', :roles, true), "
                "set_config('search_ai.kid', :kid, true), set_config('statement_timeout', :ms, true)"
            ),
            {**context_params(principal), "ms": str(int(statement_timeout_ms))},
        )
        yield conn
