"""Redactie van logs, audit en evidence: nooit geheimen (contract §3)."""

from __future__ import annotations

import re
from typing import Any

SECRET_KEY_PATTERN = re.compile(
    r"(secret|token|passw|passphrase|wachtwoord|credential|api[_-]?key|private|koppelcode|pairing_code|code_hash|authorization)",
    re.IGNORECASE,
)
BEARER_PATTERN = re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+")
JWT_PATTERN = re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}")
# Lange, willekeurig ogende reeksen (tokens/sleutels): minstens 24 tekens met cijfers én letters.
TOKENISH_PATTERN = re.compile(r"(?=[A-Za-z0-9+/=_-]{24,})(?=[^\s]*\d)(?=[^\s]*[A-Za-z])[A-Za-z0-9+/=_-]{24,}")

MASK = "***"

# Ingest (B07-002): toewijzingen als ``password=…``, ``api_key: …`` of ``"wachtwoord": "…"`` in vrije tekst.
ASSIGNMENT_PATTERN = re.compile(
    r"(?i)(\b(?:[\w.-]*(?:secret|token|passw|passphrase|wachtwoord|credential|api[_-]?key|private[_-]?key|"
    r"authorization)[\w.-]*|(?:[\w.-]*[_.-])?(?:pass|pwd))[\"']?\s*[:=]\s*)"
    # een schema (Basic, Bearer, ...) hoort bij het geheim: anders blijft bij "Authorization: Basic x" de x staan
    r"((?:(?:basic|bearer|digest|negotiate|token)\s+)?(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s,;]+))"
)
GITHUB_TOKEN_PATTERN = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")
PEM_PATTERN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.DOTALL)
URL_CREDENTIALS_PATTERN = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^\s/:@]+:)[^\s/@]+@")


def redact_text(value: str) -> str:
    value = BEARER_PATTERN.sub("Bearer " + MASK, value)
    value = JWT_PATTERN.sub(MASK, value)
    return value


def redact_document_text(value: str) -> str:
    """Geheimen uit bestandsinhoud halen vóórdat de tekst in een indexfragment komt (B07-002)."""
    value = PEM_PATTERN.sub(MASK, value)
    value = redact_text(value)
    value = URL_CREDENTIALS_PATTERN.sub(r"\1" + MASK + "@", value)
    value = GITHUB_TOKEN_PATTERN.sub(MASK, value)
    return ASSIGNMENT_PATTERN.sub(lambda m: m.group(1) + MASK, value)


# Logs (ADR-0020): geen proza, dus ruimer maskeren; valse treffers kosten alleen wat vindbaarheid.
LOG_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)(\b[\w.-]*(?:key|session|cookie|sid|sig|auth)[\w.-]*[\"']?(?:\s*[:=]\s*|\s+(?=[^\s,;&]*\d)))"
    r"(\"[^\"\n]*\"|'[^'\n]*'|[^\s,;&]+)"
)


def redact_log_text(value: str) -> str:
    """Als ``redact_document_text`` plus kale tokens en sleutelwoorden als key, session, cookie, sig en auth."""
    value = redact_document_text(value)
    value = LOG_ASSIGNMENT_PATTERN.sub(lambda m: m.group(1) + MASK, value)
    return TOKENISH_PATTERN.sub(MASK, value)


def looks_like_secret(value: str) -> bool:
    """Heuristiek voor vrije tekstvelden: weiger invoer die op een token, sleutel of JWT lijkt."""
    if BEARER_PATTERN.search(value) or JWT_PATTERN.search(value):
        return True
    return bool(TOKENISH_PATTERN.search(value))


def redact(obj: Any, _depth: int = 0) -> Any:
    """Recursief: waarden onder 'geheime' sleutels worden gemaskeerd, tekst wordt op tokens gescand."""
    if _depth > 20:
        return MASK
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if isinstance(k, str) and SECRET_KEY_PATTERN.search(k) and not k.endswith(("_last4", "_ref", "_present")):
                out[k] = MASK if v not in (None, "", [], {}) else v
            else:
                out[k] = redact(v, _depth + 1)
        return out
    if isinstance(obj, list | tuple):
        return [redact(v, _depth + 1) for v in obj]
    if isinstance(obj, str):
        return redact_text(obj)
    return obj
