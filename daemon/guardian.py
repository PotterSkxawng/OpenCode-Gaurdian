#!/usr/bin/env python3
"""
OpenCode Guardian v7 (Strict Passive Optimizer & Safety Daemon)
Cross-Mac, User-Independent Open Source Edition
"""

import os, sys, time, sqlite3, glob, signal, logging
from logging.handlers import RotatingFileHandler

HOME = os.path.expanduser("~")
DB = os.path.join(HOME, ".local", "share", "opencode", "opencode.db")
DRAFTS = os.path.join(HOME, "Library", "Application Support", "ai.opencode.desktop", "drafts.sqlite")
SNAP = os.path.join(HOME, ".local", "share", "opencode", "snapshot")
LOG = os.path.join(HOME, ".opencode_guardian", "guardian.log")

os.makedirs(os.path.dirname(LOG), exist_ok=True)
handler = RotatingFileHandler(LOG, maxBytes=2*1024*1024, backupCount=2)
logging.basicConfig(handlers=[handler],
                    format="%(asctime)s %(levelname)s %(message)s",
                    level=logging.INFO)
log = logging.getLogger("guardian")

def apply_pragmas(db_path):
    if not os.path.exists(db_path):
        return
    try:
        con = sqlite3.connect(db_path, timeout=3)
        for pragma in [
            "PRAGMA journal_mode=WAL",
            "PRAGMA synchronous=NORMAL",
            "PRAGMA busy_timeout=10000",
            "PRAGMA cache_size=-65536",
            "PRAGMA mmap_size=1073741824",
            "PRAGMA wal_autocheckpoint=1000",
        ]:
            con.execute(pragma)
        con.commit()
        con.close()
    except Exception as e:
        log.warning(f"pragma error {db_path}: {e}")

def clean_locks():
    for lock in glob.glob(f"{SNAP}/**/index.lock", recursive=True):
        try:
            if time.time() - os.path.getmtime(lock) > 30:
                os.remove(lock)
                log.info(f"Removed stale lock: {lock}")
        except OSError:
            pass

def run():
    log.info("=== Guardian started (Passive Zero-Touch Mode) ===")
    apply_pragmas(DB)
    apply_pragmas(DRAFTS)
    last_pragma = time.time()

    while True:
        try:
            clean_locks()
            if time.time() - last_pragma > 180:
                apply_pragmas(DB)
                apply_pragmas(DRAFTS)
                last_pragma = time.time()
                log.info("Re-applied SQLite pragmas.")
        except Exception as e:
            log.error(f"Main loop error: {e}")
        time.sleep(5)

signal.signal(signal.SIGTERM, lambda *_: (log.info("Guardian stopped."), sys.exit(0)))
signal.signal(signal.SIGINT,  lambda *_: (log.info("Guardian stopped."), sys.exit(0)))

if __name__ == "__main__":
    run()
