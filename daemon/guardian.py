#!/usr/bin/env python3
"""
OpenCode Guardian v1.2 (Strict Passive Optimizer & Safety Daemon)
Cross-Mac, User-Independent Open Source Edition

New in v1.2:
  - keep_awake: macOS sleep prevention while a subagent swarm is active.
    Uses caffeinate (assertion-free, no sudo). Only holds a wake assertion
    while sessions are streaming; releases it when the swarm goes idle,
    so your Mac can still sleep normally when OpenCode is quiet.
    Toggle: oc keep-awake on|off  (or "keep_awake": true in config.json)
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
    return {"auto_nudge": False, "interval": 30, "keep_awake": False}

# ---------------------------------------------------------------- sleep guard

class SleepGuard:
    """
    Keeps the Mac awake while OpenCode sessions are actively streaming.

    Why: on battery + closed lid, macOS 'Maintenance Sleep' tears down TCP
    sessions every few minutes. Every teardown kills in-flight swarm requests
    ('other side closed' / 'Headers Timeout'). Holding a power assertion via
    caffeinate while a swarm is live prevents the entire class of errors.

    Lifecycle:
      - One caffeinate child process at a time, started lazily when the first
        active stream is seen, stopped when no active streams remain for
        SETTLE_SECONDS (default 120s) so idle Macs still sleep normally.
    """

    SETTLE_SECONDS = 120

    def __init__(self, log):
        self.log = log
        self.proc = None
        self.idle_since = None

    @staticmethod
    def _count_active_streams():
        """Sessions with an assistant message still streaming (uncompleted)."""
        if not os.path.exists(DB):
            return 0
        try:
            con = sqlite3.connect(DB, timeout=3)
            cur = con.cursor()
            n = cur.execute("""
                SELECT count(*) FROM message
                WHERE json_extract(data,'$.role')='assistant'
                  AND json_extract(data,'$.time.completed') IS NULL
            """).fetchone()[0]
            con.close()
            return n
        except Exception:
            return 0

    def _start(self):
        try:
            # -i: prevent idle sleep, -s: prevent system sleep, -m: keep disk awake
            # (only on the Guardian process; expires with it, never outlives it)
            self.proc = subprocess.Popen(
                ["/usr/bin/caffeinate", "-ism"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self.idle_since = None
            self.log.info(f"keep-awake: wake assertion held (caffeinate PID {self.proc.pid}) "
                          "— swarm active, sleep suppressed")
        except Exception as e:
            self.log.warning(f"keep-awake: could not start caffeinate: {e}")
            self.proc = None

    def _stop(self, reason):
        if self.proc:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=3)
            except Exception:
                try: self.proc.kill()
                except Exception: pass
            self.log.info(f"keep-awake: wake assertion released ({reason}) — Mac may sleep again")
        self.proc = None
        self.idle_since = None

    def tick(self, enabled):
        """Called every daemon loop (~5s). Manages the caffeinate lifecycle."""
        if not enabled:
            if self.proc:
                self._stop("disabled in config")
            return
        active = self._count_active_streams()
        if active > 0:
            if self.proc is None:
                self._start()
            self.idle_since = None
        else:
            if self.proc is not None:
                if self.idle_since is None:
                    self.idle_since = time.time()
                elif time.time() - self.idle_since > self.SETTLE_SECONDS:
                    self._stop(f"no active streams for {self.SETTLE_SECONDS}s")

sleep_guard = SleepGuard(log)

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

            sleep_guard.tick(cfg.get("keep_awake", False))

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
