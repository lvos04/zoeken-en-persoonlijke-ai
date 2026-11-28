"""Bestandenadapter (B07-002): leest alleen tekstbestanden binnen de lees-padenallowlist (ADR-0004).

- Vinden gebeurt uitsluitend met ``PathGuard`` en ``iter_candidates`` (geen symlinks, vaste uitsluitingen, echte pad
  opnieuw gecontroleerd). Vlak vóór het openen wordt het pad nog eens gecontroleerd; daarna opent ``_open_beneath``
  het map voor map vanaf de leeswortel met ``O_NOFOLLOW`` en controleert het echte pad van de fd: een bestand of map
  die intussen door een symlink is vervangen, wordt niet gelezen (geen race tussen controleren en openen).
- Alleen lezen: het bestand wordt nooit geschreven, verplaatst of van rechten voorzien.
- Binair (NUL-byte), geen geldige UTF-8 of groter dan ``ingest_max_file_bytes``: overslaan met een reden.
"""

from __future__ import annotations

import errno
import hashlib
import mimetypes
import os
import posixpath
import stat
from collections.abc import Iterator
from datetime import datetime

from ...config import Settings
from ..paths import PathGuard, PreviewResult, _is_within, is_readonly_mount, iter_candidates
from . import Candidate, Document, Skipped

SNIFF_BYTES = 8192
SEP = "\x01"  # lager dan elk teken dat in een toegestaan pad kan staan (normalize_abs weigert tekens < 32)


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK


def _open_beneath(root: str, base: str, path: str) -> int:
    """Opent ``path`` per padsegment vanaf ``root`` zonder één symlink te volgen; daarna ligt de fd echt in ``base``.

    Gooit ``Skipped("symlink")`` als een segment intussen een symlink is of de fd buiten de bron uitkomt.
    """
    rel = [x for x in path[len(root.rstrip("/")) :].split("/") if x]
    if not rel or any(x in (".", "..") for x in rel):
        raise Skipped("symlink")
    try:
        dirfd = os.open(root, _DIR_FLAGS)
    except OSError as exc:
        raise Skipped("onleesbaar") from exc
    try:
        for seg in rel[:-1]:
            try:
                nxt = os.open(seg, _DIR_FLAGS, dir_fd=dirfd)
            except OSError as exc:  # ELOOP/ENOTDIR: segment is (nu) een symlink of geen map
                raise Skipped("symlink" if exc.errno in (errno.ELOOP, errno.ENOTDIR) else "onleesbaar") from exc
            os.close(dirfd)
            dirfd = nxt
        try:
            fd = os.open(rel[-1], _FILE_FLAGS, dir_fd=dirfd)
        except OSError as exc:
            raise Skipped("symlink" if exc.errno == errno.ELOOP else "onleesbaar") from exc
    finally:
        os.close(dirfd)
    try:
        real = os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        real = None  # shortcut: zonder /proc alleen de segmentcontrole; in de container is /proc er altijd
    if real is not None and not _is_within(real, os.path.realpath(base)):
        os.close(fd)
        raise Skipped("symlink")
    return fd


def _etag(size: int, mtime: datetime) -> str:
    return f"{size}-{mtime.isoformat()}"


class FilesAdapter:
    text_scope = "content.read"

    def __init__(self, guard: PathGuard, settings: Settings) -> None:
        self.guard = guard
        self.settings = settings
        self.walk = PreviewResult()

    def problem(self) -> str | None:
        if not self.guard.read_roots:
            return "geen_leeswortels"
        for base in self.guard.allowed_paths:
            if not self.guard.base_is_genuine(base):
                return "bron_niet_bereikbaar"  # ontbreekt of loopt via een symlink: niets lezen, niets verwijderen
            if self.settings.require_readonly_mounts and is_readonly_mount(base) is not True:
                return "niet_alleen_lezen"
        return None

    def _base(self, path: str) -> tuple[int, str]:
        for i, base in enumerate(self.guard.allowed_paths):
            if path.startswith(base.rstrip("/") + "/"):
                return i, base
        raise ValueError("pad buiten de bron")  # pragma: no cover - iter_candidates levert alleen paden in de bron

    def candidates(self) -> Iterator[Candidate]:
        self.walk = PreviewResult()
        for full, size, mtime in iter_candidates(self.guard, self.settings.ingest_max_files, self.walk):
            idx, base = self._base(full)
            parts = full[len(base) :].strip("/").split("/")
            # zelfde volgorde als iter_candidates: per map eerst de bestanden (0), dan de submappen (1), gesorteerd
            order = f"{idx:04d}" + "".join(SEP + "1" + d for d in parts[:-1]) + SEP + "0" + parts[-1]
            yield Candidate(
                key=full,
                order=order,
                label=posixpath.basename(base) + "/" + "/".join(parts),
                etag=_etag(size, mtime),
                mtime=mtime,
                size=size,
            )

    def complete(self) -> bool:
        return not self.walk.truncated and self.walk.unreadable == 0

    def skipped(self) -> dict[str, int]:
        w = self.walk
        return {
            "symlink": w.skipped_symlink,
            "uitgesloten": w.skipped_excluded,
            "geen_gewoon_bestand": w.skipped_special,
            "onleesbaar": w.unreadable,
        }

    def load(self, candidate: Candidate, *, read_content: bool) -> Document:
        try:
            ok, _ = self.guard.check_real(candidate.key)
        except OSError as exc:  # pad verdween of wisselde tijdens de controle
            raise Skipped("onleesbaar") from exc
        if not ok:
            raise Skipped("symlink")
        title = posixpath.basename(candidate.key)
        mime = mimetypes.guess_type(title)[0] or "text/plain"
        if not read_content:
            return Document(candidate.key, title, None, mime, None, candidate.etag, candidate.mtime, candidate.size)
        root = next(r for r in self.guard.read_roots if _is_within(candidate.key, r))
        _, base = self._base(candidate.key)
        fd = _open_beneath(root, base, candidate.key)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise Skipped("geen_gewoon_bestand")
            limit = self.settings.ingest_max_file_bytes
            if st.st_size > limit:
                raise Skipped("te_groot")
            with os.fdopen(os.dup(fd), "rb") as fh:
                data = fh.read(limit + 1)
        except OSError as exc:
            raise Skipped("onleesbaar") from exc
        finally:
            os.close(fd)
        if len(data) > limit:
            raise Skipped("te_groot")
        if b"\x00" in data[:SNIFF_BYTES]:
            raise Skipped("binair")
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise Skipped("geen_tekst") from exc
        # ETag en tijd van de loop: wijzigt het bestand tussen loop en lezen, dan herstelt de volgende run dat
        return Document(
            candidate.key,
            title,
            text,
            mime,
            hashlib.sha256(data).hexdigest(),
            candidate.etag,
            candidate.mtime,
            len(data),
        )
