"""Start van de app ``mt`` (PID 1 van de container; contract §2.2/§10, V-053, V-083).

Als root alleen ``/appdata`` en ``/appdata/secrets`` aan 568:568 geven (zonder ooit een symbolische koppeling te
volgen), dan de bounding set legen, volledig naar 568:568 wisselen en ``no_new_privs`` zetten. Lukt dat niet: stoppen,
nooit als root doorgaan. Daarna de HTTP-dienst; geheim en motor laden op de achtergrond (niet-ready tot alles klopt).
"""

from __future__ import annotations

import ctypes
import errno
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

from mt_app.engine import Ct2Engine
from mt_app.server import State, make_server, prepare

UID = GID = 568  # vast: nooit via de omgeving naar 0 te zetten (V-053)
PR_SET_NO_NEW_PRIVS = 38
PR_CAPBSET_DROP = 24
log = logging.getLogger("mt")


def fail(message: str) -> None:
    log.error("FOUT: %s", message)
    time.sleep(30)  # melding zichtbaar houden in de app-log in plaats van een snelle crashlus
    sys.exit(78)


def become_568(data: Path) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    uid = os.getuid()
    if uid == 0:
        for path in (data, data / "secrets"):
            if path.is_symlink():
                fail(f"{path} is een symbolische koppeling; dat is niet toegestaan. Maak er een gewone map van.")
            if path.is_dir():
                os.lchown(path, UID, GID)
        secrets_dir = data / "secrets"
        if secrets_dir.is_dir():
            for entry in secrets_dir.iterdir():
                os.lchown(entry, UID, GID)  # lchown: een link zelf, nooit het doel
        for cap in range(int(Path("/proc/sys/kernel/cap_last_cap").read_text().strip()) + 1):
            if libc.prctl(PR_CAPBSET_DROP, cap, 0, 0, 0) != 0 and ctypes.get_errno() != errno.EINVAL:
                fail("de bounding set kon niet geleegd worden; de app start niet als root door.")
        os.setgroups([])
        os.setgid(GID)
        os.setuid(UID)
    elif (uid, os.getgid()) != (UID, GID):
        fail(
            f"de app draait als gebruiker {uid}:{os.getgid()}, maar hoort als {UID}:{GID} (apps) te draaien. Zet 'Custom User' uit of gebruik 568."
        )
    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        fail("no_new_privs kon niet gezet worden.")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="[mt] %(message)s", stream=sys.stdout)
    data = Path(os.environ.get("MT_DATA_DIR", "/appdata"))
    become_568(data)
    state = State(threads=int(os.environ.get("MT_THREADS", "2")))
    stop = threading.Event()
    server = make_server(state, "0.0.0.0", int(os.environ.get("MT_PORT", "30470")))  # noqa: S104 (containerpoort)

    def shutdown(*_: object) -> None:
        log.info("netjes stoppen")
        stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)  # PID 1: geen zombies (de dienst start zelf geen processen)
    lib = Path(os.environ.get("MT_LIB_DIR", "/usr/local/lib/mt"))
    secret_file = Path(os.environ.get("MT_API_KEY_FILE", str(data / "secrets" / "mt_api_key")))
    threading.Thread(
        target=prepare,
        args=(state, secret_file, lib / "MODEL.json", lib / "model", Ct2Engine, stop),
        daemon=True,
    ).start()
    log.info("luistert op poort %s", server.server_address[1])
    server.serve_forever()
    log.info("gestopt")


if __name__ == "__main__":
    main()
