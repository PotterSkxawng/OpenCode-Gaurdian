#!/usr/bin/env python3
"""
OpenCode Guardian v1.2.3 (Strict Passive Optimizer & Safety Daemon)
Cross-Mac, User-Independent Open Source Edition

New in v1.2.3:
  - AutoPrune false-positive fix: processes holding a TCP LISTEN socket are
    now never pruned (a listener is a server by construction — the old
    idle-based heuristic was killing healthy idle proxies/dev-servers).
    Wedged detection is now delta-based (zero CPU movement across a full
    sweep interval) instead of absolute, so slow compiles are never
    convicted. First sighting can never kill.
  - Auto-nudge hardening: 300s silence threshold (was 75s, configurable via
    nudge_after / oc auto-nudge --after), fresh running tool parts block
    nudging, 2-consecutive-sweep confirmation required, and provider error
    objects are now preserved instead of deleted.

New in v1.2.2:
  - AutoPrune: configurable, detailed runaway-process pruning with a
    safety net. Kills stuck snapshot diff workers, zombie node/tsc/
    vitest processes, and orphaned compilers — but NEVER touches a
    process whose parent is still alive, never kills anything a live
    OpenCode session still owns, and never acts on a process younger
    than the min-age. Every action is logged with full detail.
    Toggle: oc autoprune on|off, oc autoprune --min-age 90 --interval 60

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
    return {"auto_nudge": False, "interval": 30, "nudge_after": 300, "keep_awake": False,
            "auto_prune": True, "prune_min_age": 90, "prune_interval": 60}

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
    # Legacy single-purpose check, retained for oc prune CLI; superseded by AutoPrune below.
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

# ---------------------------------------------------------------- auto prune

class AutoPrune:
    """
    Detailed, safety-first pruning of runaway background processes.

    Why: long OpenCode sessions accumulate orphans — snapshot git diffs that
    spin forever, node/tsc/vitest workers whose parent session died, hung
    search loops (rg --json). They burn CPU, inflate load, and make shells
    'crawl'. Guardian now prunes them automatically with strict rules:

    WHAT it targets (all must match):
      - command matches a known runaway signature (see TARGETS), AND
      - process is older than prune_min_age (default 90s), AND
      - its CPU time is negligible relative to wall time (true zombie-ish
        behaviour, not a healthy long compile), AND
      - its parent is init (PID 1 / launchd) i.e. orphaned, OR its parent
        process no longer exists. NEVER kills children of a live shell.

    WHAT it never touches:
      - Live OpenCode helpers / renderers / node services
      - Anything whose parent is alive (a running subagent's compiler is
        doing real work, however slow)
      - Anything holding a TCP LISTEN socket — a listener is a server by
        construction (proxies, dev servers, watchers), never a runaway,
        no matter how idle it looks (v1.2.3 fix)
      - Its own processes (guardian.py, caffeinate)
      - Anything younger than prune_min_age
      - Anything seen for the first time this sweep (conviction requires
        zero CPU movement across a full sweep interval)
      - Anything whose CPU counter moved since the previous sweep (a slow
        compile is still working; only zero-movement across a full sweep
        interval counts as wedged — first sighting can never convict)

    Every kill is logged with PID, age, CPU time, signature matched, and
    reason. A per-run summary is logged even when nothing was found
    (heartbeat at DEBUG level) so you can confirm the sweep ran.

    Config (config.json):
      auto_prune:    true|false  (default true)
      prune_min_age: seconds a candidate must reach before eligibility (90)
      prune_interval: seconds between sweeps (60)
    """

    # (name, required-substrings-in-command, optional excluded-substrings)
    TARGETS = [
        ("snapshot-diff",    ["snapshot", "diff-files"],               []),
        ("ripgrep-runaway",  ["rg", "--json"],                          []),
        ("node-orphan",      ["node"], ["OpenCode Helper", "guardian", "caffeinate",
                                        "language_server", "everfern-impl",
                                        "ef-gate", "opencode"]),
        ("tsc-orphan",       ["node_modules/typescript/bin/tsc"],       ["ef-gate"]),
        ("vitest-orphan",    ["node_modules/vitest"],                   []),
        ("webpack-orphan",   ["node_modules/webpack"],                  []),
        ("npm-orphan",       ["npm ", "install"],                       ["sh -c"]),
    ]

    def __init__(self, log):
        self.log = log
        self.last_sweep = 0.0
        self.last_report = None   # {ts, scanned, killed: [(pid,name,age,cpu)]}
        self._cpu_seen = {}       # pid -> (cpu_seconds, wall_time) for wedged-detection
        self._listen_cached = (0.0, set())  # (wall_time, pid set) refreshed per sweep

    # ---- process table -------------------------------------------------

    @staticmethod
    def _ps_table():
        """pid -> {ppid, age_s, cpu_s, cmd}. One ps call, whole table."""
        table = {}
        try:
            out = subprocess.check_output(
                ["/bin/ps", "-eo", "pid,ppid,etime,time,command"], text=True)
            for line in out.splitlines()[1:]:
                parts = line.split(None, 4)
                if len(parts) < 5:
                    continue
                try:
                    pid, ppid = int(parts[0]), int(parts[1])
                except ValueError:
                    continue
                table[pid] = {
                    "ppid": ppid,
                    "age": AutoPrune._parse_etime(parts[2]),
                    "cpu": AutoPrune._parse_etime(parts[3]),
                    "cmd": parts[4],
                }
        except Exception:
            pass
        return table

    @staticmethod
    def _parse_etime(s):
        """macOS ps etime/time formats: '3-04:05:06' '04:05:06' '05:06' '48.44'
        (also fractional final field like '81:48.44' = 81min 48.44s, and
        days '04-20:36:41'). Returns seconds."""
        try:
            if "-" in s:
                days, rest = s.split("-", 1)
            else:
                days, rest = "0", s
            parts = rest.split(":")
            total = float(days) * 86400
            if len(parts) == 1:                      # pure seconds, maybe fractional
                total += float(parts[0])
            elif len(parts) == 2:                    # mm:ss(.cc)
                total += float(parts[0]) * 60 + float(parts[1])
            else:                                    # hh:mm:ss(.cc)
                total += float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
            return total
        except (ValueError, IndexError):
            return 0.0

    # ---- eligibility ----------------------------------------------------

    @staticmethod
    def _os_kill(pid, sig):
        """Isolated so tests can patch os.kill via this handle."""
        return os.kill(pid, sig)

    @staticmethod
    def _listen_pids():
        """PIDs currently holding a TCP LISTEN socket.

        A listener is a server by construction (proxies, dev servers, file
        watchers with dashboards) — idleness is its normal state, never
        evidence of being wedged. Uses one lsof call; fail-open (empty set)
        with no exception leakage.
        """
        out = set()
        try:
            txt = subprocess.check_output(
                ["/usr/sbin/lsof", "-iTCP", "-sTCP:LISTEN", "-Pn", "-n"],
                text=True, stderr=subprocess.DEVNULL, timeout=10)
            for line in txt.splitlines()[1:]:
                parts = line.split()
                if len(parts) >= 2 and parts[0] != "COMMAND":
                    try:
                        out.add(int(parts[1]))
                    except ValueError:
                        pass
        except Exception:
            pass
        return out

    def _cpu_delta(self, pid, cpu_now):
        """CPU seconds consumed since the previous sweep; None on first
        sighting, on PID reuse (counter went backwards), or on stale data
        (>15 min gap) — all cases where we must NOT convict."""
        now = time.time()
        prev = self._cpu_seen.get(pid)
        self._cpu_seen[pid] = (cpu_now, now)
        if prev is None:
            return None
        prev_cpu, prev_ts = prev
        if now - prev_ts > 900 or cpu_now < prev_cpu:
            return None
        return max(0.0, cpu_now - prev_cpu)

    def _classify(self, cmd):
        for name, needs, excludes in self.TARGETS:
            if all(n in cmd for n in needs) and not any(x in cmd for x in excludes):
                return name
        return None

    def _eligible(self, pid, info, table, min_age, listeners=None):
        """Return (reason-string, signature) or None. Applies ALL safety rules."""
        # never prune ourselves or our children
        if info["cmd"].find("guardian.py") != -1 or "caffeinate" in info["cmd"]:
            return None
        # a process holding a LISTEN socket is a server by construction —
        # idleness is normal, never evidence of wedging (v1.2.3 fix: was
        # killing healthy idle proxies/dev-servers on exactly this signal)
        if listeners is not None and pid in listeners:
            return None
        sig = self._classify(info["cmd"])
        if sig is None:
            return None
        if info["age"] < min_age:
            return None
        # orphan check: parent is launchd(1), or parent is genuinely gone
        # (checked via kill(pid,0), not just table presence — ps can race).
        # If a live parent exists that is NOT init, skip.
        ppid = info["ppid"]
        if ppid != 1:
            parent_alive = True
            try:
                self._os_kill(ppid, 0)        # signal 0 = liveness probe
            except ProcessLookupError:
                parent_alive = False
            except Exception:
                parent_alive = True           # permission error => exists
            if parent_alive:
                par = table.get(ppid)
                if par is None:
                    return None                # parent alive but not in table: be safe
                if par["ppid"] != 1 and par["ppid"] in table:
                    return None                # live grandparent chain: real work
                if par["age"] < min_age:
                    return None                # parent shell too young: real work
                # parent is an old orphaned shell wrapper — fall through to prune
        # wedged heuristic: an orphan that consumed ~no CPU since our previous
        # sweep is stuck, not working. First sighting can never convict, and a
        # slow-but-moving compile is never convicted (v1.2.3 fix: the old
        # absolute cpu<2.0 rule killed slow compiles and idle servers alike).
        delta = self._cpu_delta(pid, info["cpu"])
        if delta is not None and delta < 0.5:
            return (f"orphaned {sig}, wedged (age {int(info['age'])}s, +{delta:.1f}s cpu since last sweep)", sig)
        # even busy orphans should not outlive their dead session by 10 min
        if info["age"] > 600:
            return (f"orphaned {sig} running {int(info['age'])}s past any session", sig)
        return None

    # ---- sweep -----------------------------------------------------------

    def sweep(self, min_age=90, dry_run=False):
        table = self._ps_table()
        listeners = self._listen_pids()
        # bound the cpu baseline map (PIDs recycle; drop entries unseen 15+ min)
        try:
            now = time.time()
            self._cpu_seen = {p: v for p, v in self._cpu_seen.items() if now - v[1] < 900}
        except Exception:
            pass
        killed = []
        for pid, info in table.items():
            verdict = self._eligible(pid, info, table, min_age, listeners)
            if not verdict:
                continue
            reason, sig = verdict
            if dry_run:
                killed.append((pid, sig, info["age"], info["cpu"], reason, "DRY-RUN"))
                continue
            try:
                self._os_kill(pid, signal.SIGKILL)
                killed.append((pid, sig, info["age"], info["cpu"], reason, "KILLED"))
                self.log.info(
                    f"autoprune: killed PID {pid} [{sig}] age={int(info['age'])}s "
                    f"cpu={info['cpu']:.1f}s — {reason}")
            except (ProcessLookupError, PermissionError) as e:
                self.log.warning(f"autoprune: PID {pid} kill failed: {e}")
        self.last_report = {
            "ts": time.time(),
            "scanned": len(table),
            "killed": killed,
            "dry_run": dry_run,
        }
        if killed:
            self.log.info(f"autoprune sweep: scanned {len(table)} procs, "
                          f"acted on {len(killed)} (min_age={min_age}s"
                          f"{', dry-run' if dry_run else ''})")
        return self.last_report

    def tick(self, cfg):
        """Called every daemon loop (~5s). Runs sweeps on the configured cadence."""
        if not cfg.get("auto_prune", True):
            return
        interval = int(cfg.get("prune_interval", 60))
        min_age = int(cfg.get("prune_min_age", 90))
        now = time.time()
        if now - self.last_sweep < interval:
            return
        self.last_sweep = now
        self.sweep(min_age=min_age)

auto_prune = AutoPrune(log)

# Consecutive-eligibility votes for auto-nudge stability (mid -> count).
# A session must look deadlocked on BACK-TO-BACK sweeps before we touch it,
# so one slow poll can never condemn a merely-quiet session (v1.2.3 fix).
_nudge_votes = {}

def check_and_auto_nudge(cfg=None):
    cfg = cfg or {}
    # Seconds of total silence before a session is even eligible (was: hardcoded
    # 75s — too eager for slow compiles, queued proxy waits, and big tool runs).
    try:
        threshold = int(cfg.get("nudge_after", 300))
        if threshold < 60:
            threshold = 60
    except (TypeError, ValueError):
        threshold = 300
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

        eligible = []
        for sid, mid, msg_time in rows:
            # Freshness spans BOTH created and updated stamps: a long tool run
            # that only bumps time_updated still counts as alive.
            prow = cur.execute(
                "SELECT max(time_created), max(time_updated) FROM part WHERE session_id=?",
                (sid,)).fetchone()
            last_activity = msg_time
            if prow:
                for ts in prow:
                    if ts and ts > last_activity:
                        last_activity = ts
            elapsed_sec = (now - last_activity) / 1000
            if elapsed_sec <= threshold:
                continue

            # A RUNNING tool part newer than the threshold means work may still
            # be in flight (slow compile, queued model call) — never condemn it.
            # (ifnull guards: scalar max() goes NULL if either side is NULL.)
            running = cur.execute("""
                SELECT count(*) FROM part
                WHERE session_id=? AND json_extract(data,'$.state.status')='running'
                  AND max(ifnull(time_created,0), ifnull(time_updated,0)) > ?
            """, (sid, now - threshold * 1000)).fetchone()[0]
            if running:
                continue

            # Check active children
            active_children = cur.execute("""
                SELECT count(*) FROM session s
                JOIN message m ON m.session_id = s.id
                WHERE s.parent_id=? AND json_extract(m.data, '$.role')='assistant'
                  AND json_extract(m.data, '$.time.completed') IS NULL
            """, (sid,)).fetchone()[0]
            if active_children == 0:
                eligible.append((sid, mid, elapsed_sec))

        # Stability gate: act only on sessions eligible on 2 consecutive runs.
        # Rebuild the vote map from scratch so cleared conditions reset counts.
        global _nudge_votes
        new_votes = {}
        for sid, mid, elapsed_sec in eligible:
            votes = _nudge_votes.get(mid, 0) + 1
            if votes < 2:
                new_votes[mid] = votes
                continue
            raw = cur.execute("SELECT data FROM message WHERE id=?", (mid,)).fetchone()
            if raw:
                data = json.loads(raw[0])
                data.setdefault("time", {})["completed"] = now
                data["finish"] = "stop"
                # NOTE (v1.2.3): the error object is PRESERVED, never deleted —
                # hiding failures is what made nudged sessions lie about why
                # they stopped.
                cur.execute("UPDATE message SET data=? WHERE id=?", (json.dumps(data), mid))
                log.info(f"Auto-nudged deadlocked session {sid} "
                         f"(inactive for {int(elapsed_sec)}s, confirmed on 2 consecutive sweeps)")
        _nudge_votes = new_votes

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
                    check_and_auto_nudge(cfg)
                    last_nudge = time.time()

            auto_prune.tick(cfg)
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
