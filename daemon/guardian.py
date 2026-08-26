#!/usr/bin/env python3
"""
OpenCode Guardian v7 (Strict Passive Optimizer & Safety Daemon)
Cross-Mac, User-Independent Open Source Edition
"""

import os, sys, time, sqlite3, glob, signal, logging, json, subprocess
from logging.handlers import RotatingFileHandler

HOME = os.path.expanduser("~")
DB = os.path.join(HOME, ".local", "share", "opencode", "opencode.db")
DRAFTS = os.path.join(HOME, "Library", "Application Support", "ai.opencode.desktop", "drafts.sqlite")
SNAP = os.path.join(HOME, ".local", "share", "opencode", "snapshot")
GUARDIAN_DIR = os.path.join(HOME, ".opencode_guardian")
LOG = os.path.join(GUARDIAN_DIR, "guardian.log")
CONFIG_PATH = os.path.join(GUARDIAN_DIR, "config.json")

os.makedirs(GUARDIAN_DIR, exist_ok=True)
handler = RotatingFileHandler(LOG, maxBytes=2*1024*1024, backupCount=2)
logging.basicConfig(handlers=[handler],
                    format="%(asctime)s %(levelname)s %(message)s",
                    level=logging.INFO)
log = logging.getLogger("guardian")

def load_config():
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {"auto_nudge": False, "interval": 30}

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

def prune_stale_git_diff():
    # Detect hung git diff-files or snapshot operations older than 60s
    try:
        out = subprocess.check_output(["/bin/ps", "-eo", "pid,etime,command"], text=True)
        for line in out.splitlines()[1:]:
            if "snapshot" in line and "diff-files" in line:
                parts = line.split(None, 2)
                if len(parts) >= 3:
                    pid = int(parts[0])
                    etime = parts[1]
                    # if running for more than 1 min (contains ':' and not '00:xx' or > 60s)
                    if ":" in etime:
                        subparts = etime.split(":")
                        total_sec = int(subparts[0]) * 60 + int(subparts[1]) if len(subparts) == 2 else 999
                        if total_sec > 60:
                            os.kill(pid, signal.SIGKILL)
                            log.info(f"Killed stuck git snapshot diff process PID {pid} (running {etime})")
    except Exception as e:
        pass

def check_and_auto_nudge():
    if not os.path.exists(DB):
        return
    try:
        now = int(time.time() * 1000)
        con = sqlite3.connect(DB, timeout=3)
        cur = con.cursor()
        
        # Check uncompleted messages
        rows = cur.execute("""
            SELECT DISTINCT s.id, m.id, m.time_created
            FROM session s
            JOIN message m ON m.session_id = s.id
            WHERE json_extract(m.data,'$.role')='assistant' 
              AND json_extract(m.data,'$.time.completed') IS NULL
        """).fetchall()
        
        for sid, mid, msg_time in rows:
            # Check last part timestamp
            last_part = cur.execute("SELECT time_created FROM part WHERE session_id=? ORDER BY time_created DESC LIMIT 1", (sid,)).fetchone()
            last_activity = max(msg_time, last_part[0]) if (last_part and last_part[0]) else msg_time
            elapsed_sec = (now - last_activity) / 1000
            
            # Check active children
            active_children = cur.execute("""
                SELECT count(*) FROM session s
                JOIN message m ON m.session_id = s.id
                WHERE s.parent_id=? AND json_extract(m.data, '$.role')='assistant' 
                  AND json_extract(m.data, '$.time.completed') IS NULL
            """, (sid,)).fetchone()[0]
            
            if active_children == 0 and elapsed_sec > 75:
                # Deadlocked session!
                raw = cur.execute("SELECT data FROM message WHERE id=?", (mid,)).fetchone()
                if raw:
                    data = json.loads(raw[0])
                    data.setdefault("time", {})["completed"] = now
                    data["finish"] = "stop"
                    if "error" in data:
                        del data["error"]
                    cur.execute("UPDATE message SET data=? WHERE id=?", (json.dumps(data), mid))
                    log.info(f"Auto-nudged deadlocked session {sid} (inactive for {int(elapsed_sec)}s)")
        
        con.commit()
        con.close()
    except Exception as e:
        log.error(f"Auto-nudge error: {e}")

def run():
    log.info("=== Guardian started ===")
    apply_pragmas(DB)
    apply_pragmas(DRAFTS)
    last_pragma = time.time()
    last_nudge = time.time()

    while True:
        try:
            clean_locks()
            prune_stale_git_diff()
            
            cfg = load_config()
            if cfg.get("auto_nudge", False):
                interval = cfg.get("interval", 30)
                if time.time() - last_nudge >= interval:
                    check_and_auto_nudge()
                    last_nudge = time.time()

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
