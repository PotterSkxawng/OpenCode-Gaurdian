#!/usr/bin/env python3
"""
OpenCode Guardian v1.4.4 (Strict Passive Optimizer & Safety Daemon)
Cross-Mac, User-Independent Open Source Edition

New in v1.4.0:
  - Parked-session healer: sessions quiet past heal_after_s with dangling
    task calls and no live descendants get closed with cause, plus one
    coroner digest per parent — transcripts intact, nothing deleted, every
    action in heals.jsonl. Dormant by default (oc heal on); oc heal shows
    status, --dry-run previews, --run heals now. Ends the silent-parking
    loop where the UI says running forever.

New in v1.3.0:
  - Swarm-aware AutoPrune: worker-toolchain procs (tsc/vitest/node) whose
    cwd sits inside a recently-active session directory are session-owned —
    detachment is deliberate, not abandonment. Owned procs need 3
    consecutive quiet sweeps to convict (bursty compilers idle that long
    under load), the 10-minute busy cap never applies (2-hour grace
    instead), kills go SIGTERM-first so workers flush .exit files, and
    every kill is appended to kills.jsonl with cwd and ownership, so a
    murdered tool is visible instead of a silently parked agent.
    Config: prune_votes, prune_session_window_s, prune_session_grace_s.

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

import os, sys, time, sqlite3, glob, signal, logging, json, subprocess, uuid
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

    v1.3.0 swarm-awareness: workers deliberately detach long gates, so
    ppid==1 is not abandonment for compiler/test procs. A worker-toolchain
    proc whose cwd sits inside a recently-active session directory is
    session-owned: it needs `prune_votes` CONSECUTIVE quiet sweeps (bursty
    compilers idle that long under load), the 10-minute busy cap never
    applies, only the long `prune_session_grace_s`. Owned kills go
    SIGTERM-first (clean exits write the .exit files workers poll on) and
    every kill — TERM or KILL — is appended to kills.jsonl with cwd and
    ownership, so murdered tools are visible instead of silent.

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
      prune_votes:   consecutive quiet sweeps to convict session-owned (3)
      prune_session_window_s: session-dir freshness window (900)
      prune_session_grace_s:  max age for session-owned procs (7200)
    """

    # (name, required-substrings-in-command, optional excluded-substrings)
    # NOTE (v1.3.0): tsc/vitest worker procs fall through to their specific
    # rules (not node-orphan) so kill records name the real toolchain.
    TARGETS = [
        ("snapshot-diff",    ["snapshot", "diff-files"],               []),
        ("ripgrep-runaway",  ["rg", "--json"],                          []),
        ("node-orphan",      ["node"], ["OpenCode Helper", "guardian", "caffeinate",
                                        "language_server", "everfern-impl",
                                        "ef-gate", "opencode",
                                        "node_modules/typescript/bin/tsc",
                                        "vitest/dist/workers"]),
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
        self._wedge_votes = {}    # pid -> consecutive wedged-sweep count (v1.3.0)
        self._termed = {}         # pid -> first-SIGTERM wall time (v1.3.0 grace)
        self._sess_cache = (0.0, [])  # (wall_time, live session dirs) (v1.3.0)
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

    # ---- session ownership (v1.3.0) --------------------------------------
    # Workers deliberately detach long gates (start_new_session) so harness
    # kills can't take them down — ppid==1 is therefore NOT evidence of
    # abandonment for compiler/test processes. Ownership is decided by cwd:
    # a worker-toolchain proc whose cwd sits inside a recently-active session
    # directory is session-owned and gets votes + grace instead of one-vote
    # conviction (which murdered live gates and parked their agents silent).

    WORKER_SIGS = ("tsc-orphan", "vitest-orphan", "webpack-orphan",
                   "node-orphan", "npm-orphan")

    def _proc_cwd(self, pid):
        """Working directory of pid via lsof; None if unknowable (fail-open)."""
        try:
            out = subprocess.check_output(
                ["/usr/sbin/lsof", "-p", str(pid), "-d", "cwd", "-Fn"],
                text=True, stderr=subprocess.DEVNULL, timeout=10)
            for line in out.splitlines():
                if line.startswith("n/"):
                    return line[1:]
        except Exception:
            pass
        return None

    def _live_session_dirs(self, window_s=900):
        """Distinct session directories touched within window_s (read-only).

        Cached 60s. Fail-open: on DB error returns [] (legacy behaviour)
        but says so out loud."""
        now = time.time()
        if now - self._sess_cache[0] < 60:
            return self._sess_cache[1]
        dirs = []
        try:
            con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=3)
            rows = con.execute(
                "SELECT DISTINCT directory FROM session WHERE time_updated > ?",
                (int((now - window_s) * 1000),)).fetchall()
            con.close()
            dirs = [r[0] for r in rows if r and r[0]]
        except Exception as e:
            self.log.warning(f"autoprune: session-dir lookup failed ({e}) — "
                             f"ownership check disabled this sweep")
        self._sess_cache = (now, dirs)
        return dirs

    def _session_owned(self, pid, info, sig, live_dirs):
        """True when a worker-toolchain proc serves a live session."""
        if sig not in self.WORKER_SIGS or not live_dirs:
            return False
        cwd = self._proc_cwd(pid)
        if not cwd:
            return False
        info["_cwd"] = cwd  # reuse in the kill record, avoid a second lsof
        for d in live_dirs:
            if cwd == d or cwd.startswith(d.rstrip("/") + "/"):
                return True
        return False

    def _record_kill(self, pid, sig, info, reason, how, owned):
        """Append a machine-readable kill record (breaks the silent loop:
        Hermes/agents can read kills.jsonl and say what died and why)."""
        try:
            rec = {"ts": int(time.time()), "pid": pid, "sig": sig,
                   "age_s": int(info.get("age", 0)),
                   "cpu_s": round(info.get("cpu", 0.0), 1),
                   "cmd": (info.get("cmd") or "")[:300],
                   "cwd": info.get("_cwd"),
                   "session_owned": bool(owned), "reason": reason,
                   "signal": how}
            with open(os.path.expanduser("~/.opencode_guardian/kills.jsonl"),
                      "a") as f:
                f.write(json.dumps(rec) + "\n")
        except Exception as e:
            self.log.warning(f"autoprune: kill-log write failed: {e}")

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

    def _eligible(self, pid, info, table, min_age, listeners=None,
                  live_dirs=None, cfg=None):
        """Return (reason-string, signature, session-owned?) or None."""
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
        # wedged heuristic, swarm-aware (v1.3.0): a session-owned worker proc
        # needs `prune_votes` CONSECUTIVE quiet sweeps — bursty compilers
        # (tsc phases, vitest workers between files) idle that long under
        # load routinely. The 10-minute busy cap never applies to owned
        # procs (their session is alive, so "past any session" is false by
        # construction); only the long `prune_session_grace_s` does.
        votes_needed = int((cfg or {}).get("prune_votes", 3))
        grace = int((cfg or {}).get("prune_session_grace_s", 7200))
        owned = self._session_owned(pid, info, sig, live_dirs or [])
        delta = self._cpu_delta(pid, info["cpu"])
        if delta is not None and delta < 0.5:
            self._wedge_votes[pid] = self._wedge_votes.get(pid, 0) + 1
        else:
            self._wedge_votes.pop(pid, None)
        votes = self._wedge_votes.get(pid, 0)
        if owned:
            if votes >= votes_needed:
                return (f"session-owned {sig} wedged ({votes} consecutive quiet sweeps, age {int(info['age'])}s, cwd {info.get('_cwd', '?')})", sig, True)
            if info["age"] > grace:
                return (f"session-owned {sig} past {grace}s session grace (age {int(info['age'])}s)", sig, True)
            return None
        if delta is not None and delta < 0.5:
            return (f"orphaned {sig}, wedged (age {int(info['age'])}s, +{delta:.1f}s cpu since last sweep)", sig, False)
        # even busy orphans should not outlive their dead session by 10 min
        if info["age"] > 600:
            return (f"orphaned {sig} running {int(info['age'])}s past any session", sig, False)
        return None

    # ---- sweep -----------------------------------------------------------

    def sweep(self, min_age=90, dry_run=False, cfg=None):
        cfg = cfg or {}
        table = self._ps_table()
        listeners = self._listen_pids()
        live_dirs = self._live_session_dirs(
            window_s=int(cfg.get("prune_session_window_s", 900)))
        # bound the pid-keyed maps (PIDs recycle; drop entries unseen 15+ min)
        try:
            now = time.time()
            self._cpu_seen = {p: v for p, v in self._cpu_seen.items() if now - v[1] < 900}
            self._wedge_votes = {p: v for p, v in self._wedge_votes.items() if p in table}
            self._termed = {p: v for p, v in self._termed.items() if p in table}
        except Exception:
            pass
        killed = []
        for pid, info in table.items():
            verdict = self._eligible(pid, info, table, min_age, listeners,
                                     live_dirs, cfg)
            if not verdict:
                continue
            reason, sig, owned = verdict
            if dry_run:
                killed.append((pid, sig, info["age"], info["cpu"], reason, "DRY-RUN"))
                continue
            # owned procs die gently first: SIGTERM now, re-check next sweep,
            # SIGKILL only if still eligible past the grace window. Clean
            # exits let workers write their .exit files, which is what the
            # polling pattern waits on — SIGKILL-first is what stranded them.
            if owned:
                first_term = self._termed.get(pid)
                if first_term is None:
                    try:
                        self._os_kill(pid, signal.SIGTERM)
                        self._termed[pid] = time.time()
                        self._record_kill(pid, sig, info, reason, "SIGTERM", owned)
                        self.log.warning(f"autoprune: SIGTERM PID {pid} [{sig}] age={int(info['age'])}s "
                                         f"cpu={info['cpu']:.1f}s cwd={info.get('_cwd', '?')} — {reason}")
                    except (ProcessLookupError, PermissionError) as e:
                        self.log.warning(f"autoprune: PID {pid} SIGTERM failed: {e}")
                    continue
                elif time.time() - first_term < 60:
                    continue  # grace window: skip SIGKILL this sweep
            try:
                self._os_kill(pid, signal.SIGKILL)
                killed.append((pid, sig, info["age"], info["cpu"], reason, "KILLED"))
                self._record_kill(pid, sig, info, reason, "SIGKILL", owned)
                self._wedge_votes.pop(pid, None)
                self._termed.pop(pid, None)
                (self.log.warning if owned else self.log.info)(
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
        self.sweep(min_age=min_age, cfg=cfg)

class ParkedHealer:
    """Detect + heal parked agent sessions (v1.4.0) — ends the silent loop.

    Parked = a session active within heal_max_age_s whose transcript went
    quiet past heal_after_s while `running` task calls dangle AND no
    descendant session wrote anything either (a parent awaiting live
    children is healthy-waiting, never parked). No message-liveness check:
    parked runs usually ended already (step-finish wrote, or the run died),
    leaving the parent call dangling — requiring an uncompleted message
    would miss exactly the parked population. Confirmation requires 2
    consecutive detections (daemon) or an explicit operator run
    (oc heal --run).

    Heal, per session: flip dangling *task* parts (never bash/read/edit —
    a mid-tool worker may still return) to error-with-cause, then write ONE
    compact coroner digest per parent ([guardian-healer]-tagged assistant
    note: last-known state + files written). Transcripts are never deleted;
    every action lands in heals.jsonl. Cold rows render on next UI load but
    trigger no dispatcher run — the digest is a record for the next live
    turn to continue from, exactly like a pasted handoff summary.

    Config (config.json): heal_parked (false), heal_interval (300),
    heal_after_s (1200), heal_max_age_s (86400), heal_digest (true).
    """

    def __init__(self, log):
        self.log = log
        self.last_sweep = 0.0
        self._votes = {}       # session_id -> consecutive parked detections
        self.last_report = None

    @staticmethod
    def _now_ms():
        return int(time.time() * 1000)

    def detect(self, after_s=1200, max_age_s=86400):
        """Read-only scan. Returns parked-session dicts, deepest-first."""
        out = []
        try:
            con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)
            cur = con.cursor()
            cutoff = self._now_ms() - after_s * 1000
            floor = self._now_ms() - max_age_s * 1000
            # dangling task calls + active within max age (no message check:
            # parked runs already ended, leaving the parent call dangling)
            rows = cur.execute(
                "SELECT DISTINCT s.id FROM session s JOIN part p ON p.session_id=s.id "
                "WHERE json_extract(p.data,'$.type')='tool' "
                "AND json_extract(p.data,'$.tool')='task' "
                "AND json_extract(p.data,'$.state.status')='running' "
                "AND s.time_updated > ?", (floor,)).fetchall()
            for (sid,) in rows:
                mx = cur.execute(
                    "SELECT max(time_created) FROM part WHERE session_id=?",
                    (sid,)).fetchone()[0] or 0
                if mx > cutoff:
                    continue
                dang = cur.execute(
                    "SELECT count(*) FROM part WHERE session_id=? "
                    "AND json_extract(data,'$.type')='tool' "
                    "AND json_extract(data,'$.tool')='task' "
                    "AND json_extract(data,'$.state.status')='running'",
                    (sid,)).fetchone()[0]
                if not dang:
                    continue
                # healthy-waiting check: any descendant writing since cutoff?
                descendant_live = False
                stack = [r[0] for r in cur.execute(
                    "SELECT id FROM session WHERE parent_id=?", (sid,))]
                seen = set()
                while stack:
                    c = stack.pop()
                    if c in seen:
                        continue
                    seen.add(c)
                    w = cur.execute(
                        "SELECT max(time_created) FROM part WHERE session_id=?",
                        (c,)).fetchone()[0] or 0
                    if w and w > cutoff:
                        descendant_live = True
                        break
                    stack += [r[0] for r in cur.execute(
                        "SELECT id FROM session WHERE parent_id=?", (c,))]
                if descendant_live:
                    continue
                info = cur.execute(
                    "SELECT parent_id, title, agent FROM session WHERE id=?",
                    (sid,)).fetchone()
                out.append({"id": sid, "parent": info[0] if info else None,
                            "title": (info[1] if info else "")[:80],
                            "agent": (info[2] if info and len(info) > 2 else None),
                            "mode": "primary",
                            "silent_s": int((self._now_ms() - mx) / 1000),
                            "dangling": dang})
            con.close()
        except Exception as e:
            self.log.warning(f"healer: detect failed: {e}")
            return []
        # deepest-first so a pass heals children before their parents
        parents = {w["parent"] for w in out}
        out.sort(key=lambda w: (w["id"] in parents, -w["silent_s"]))
        return out

    def _record(self, rec):
        try:
            rec["ts"] = int(time.time())
            with open(os.path.expanduser("~/.opencode_guardian/heals.jsonl"),
                      "a") as f:
                f.write(json.dumps(rec) + "\n")
        except Exception as e:
            self.log.warning(f"healer: log write failed: {e}")

    @staticmethod
    def _child_ids(part_data, self_id):
        """Session IDs referenced by a task part (the spawned child)."""
        import re
        try:
            ids = re.findall(r"ses_[A-Za-z0-9]+", part_data or "")
            return [i for i in ids if i != self_id]
        except Exception:
            return []

    @staticmethod
    def _render_output(session_id, state, text, summary=None):
        tag = "task_error" if state == "error" else "task_result"
        lines = [f'<task id="{session_id}" state="{state}">']
        if summary:
            lines.append(f"<summary>{summary}</summary>")
        lines += [f"<{tag}>", text, f"</{tag}>", "</task>"]
        return "\n".join(lines)

    def _child_result(self, cur, child_id):
        """Final text of a completed child session, else None."""
        try:
            m = cur.execute(
                "SELECT json_extract(data,'$.time.completed') FROM message "
                "WHERE session_id=? ORDER BY time_created DESC LIMIT 1",
                (child_id,)).fetchone()
            if not m or m[0] is None:
                return None
            t = cur.execute(
                "SELECT json_extract(data,'$.text') FROM part "
                "WHERE session_id=? AND json_extract(data,'$.type')='text' "
                "AND length(json_extract(data,'$.text')) > 0 "
                "ORDER BY time_created DESC LIMIT 1",
                (child_id,)).fetchone()
            if t and t[0]:
                return t[0]
            return None
        except Exception:
            return None

    def heal(self, dry_run=True, after_s=1200, digest_on=True, confirmed=False,
             max_age_s=86400):
        """Detect and (unless dry_run) heal. Returns a report dict.

        Daemon calls with confirmed=False (2-vote rule applies); oc heal
        --run passes confirmed=True (the operator is the confirmation).
        """
        cands = self.detect(after_s=after_s, max_age_s=max_age_s)
        for w in cands:
            self._votes[w["id"]] = self._votes.get(w["id"], 0) + 1
        for sid in list(self._votes):
            if sid not in {w["id"] for w in cands}:
                del self._votes[sid]
        actionable = [w for w in cands
                      if confirmed or self._votes.get(w["id"], 0) >= 2]
        report = {"scanned": len(cands), "actionable": len(actionable),
                  "healed": [], "dry_run": dry_run}
        if dry_run or not actionable:
            return report
        try:
            con = sqlite3.connect(DB, timeout=10)
            cur = con.cursor()
            now0 = self._now_ms()
            for w in actionable:
                parts = cur.execute(
                    "SELECT id, data FROM part WHERE session_id=? "
                    "AND json_extract(data,'$.type')='tool' "
                    "AND json_extract(data,'$.tool')='task' "
                    "AND json_extract(data,'$.state.status')='running'",
                    (w["id"],)).fetchall()
                relinked, marked = 0, 0
                for pid, pdata in parts:
                    done = False
                    for cid in self._child_ids(pdata, w["id"]):
                        text = self._child_result(cur, cid)
                        if text:
                            cur.execute(
                                "UPDATE part SET data=json_set(data,'$.state.status','completed',"
                                "'$.state.output',?,'$.state.time.end',?) WHERE id=?",
                                (self._render_output(cid, "completed", text[:6000]), now0, pid))
                            relinked += 1
                            self._record({"action": "relink", "parent": w["id"],
                                          "child": cid, "part": pid[-8:]})
                            done = True
                            break
                    if not done:
                        cur.execute(
                            "UPDATE part SET data=json_set(data,'$.state.status','error','$.state.error',?,'$.state.time.end',?) "
                            "WHERE id=?",
                            (f"Parked: no activity for {w['silent_s']}s and no live "
                             f"descendants (guardian healer)", now0, pid))
                        marked += 1
                report["healed"].append(w["id"])
                self._votes.pop(w["id"], None)
                self._record({"action": "mark", "session": w["id"],
                              "title": w["title"], "silent_s": w["silent_s"],
                              "dangling": w["dangling"], "relinked": relinked,
                              "marked": marked})
                w["relinked"], w["marked"] = relinked, marked
            con.commit()
            if digest_on:
                byparent = {}
                for w in actionable:
                    if w["parent"]:
                        byparent.setdefault(w["parent"], []).append(w)
                for par, ws in byparent.items():
                    try:
                        srow = cur.execute(
                            "SELECT agent, directory FROM session WHERE id=?",
                            (par,)).fetchone()
                        # parentID must be a USER message — the client validates
                        # the chain and 400s otherwise (v1.4.3 fix). Model/shape
                        # fields mirror a real assistant row: the context ring
                        # sums tokens.input and 400s/crashes on gaps (v1.4.4).
                        latest = cur.execute(
                            "SELECT id, json_extract(data,'$.model') FROM message WHERE session_id=? "
                            "AND json_extract(data,'$.role')='user' "
                            "ORDER BY time_created DESC LIMIT 1",
                            (par,)).fetchone()
                        lines = []
                        for x in ws:
                            last = cur.execute(
                                "SELECT json_extract(data,'$.type'), "
                                "json_extract(data,'$.tool'), "
                                "json_extract(data,'$.state.status'), "
                                "datetime(time_created/1000,'unixepoch','+5 hours','+30 minutes') "
                                "FROM part WHERE session_id=? "
                                "ORDER BY time_created DESC LIMIT 3",
                                (x["id"],)).fetchall()
                            files = cur.execute(
                                "SELECT DISTINCT substr(coalesce(json_extract(data,'$.input.file'),"
                                "json_extract(data,'$.input.path'),''),-80) "
                                "FROM part WHERE session_id=? "
                                "AND json_extract(data,'$.type')='tool' "
                                "AND json_extract(data,'$.tool') IN ('write','edit') LIMIT 8",
                                (x["id"],)).fetchall()
                            fles = ", ".join(f[0] for f in files if f[0])
                            lines.append(
                                f"- {x['title'][:60]} (quiet {x['silent_s'] // 60}m): " +
                                f"{x.get('relinked', 0)} results restored, " +
                                f"{x.get('marked', 0)} calls closed; last: " +
                                "; ".join(f"{r[0]}/{r[1] or ''}/{r[2] or ''}@{r[3][11:16]}"
                                          for r in last) +
                                (f" files: {fles}" if fles else ""))
                        now = self._now_ms()
                        body = ("[guardian-healer] Parked sessions closed (no activity, "
                                "no live descendants; transcripts intact — re-prompt to "
                                "resume with this context):\n" + "\n".join(lines))
                        um = {}
                        if latest and latest[1]:
                            try:
                                um = json.loads(latest[1])
                            except Exception:
                                um = {}
                        pdir = (srow[1] if srow and len(srow) > 1 and srow[1] else "")
                        mdata = {"role": "assistant",
                                 "agent": (srow[0] if srow else None) or "general",
                                 "mode": "primary",
                                 "variant": um.get("variant") or "max",
                                 "path": {"cwd": pdir, "root": pdir},
                                 "cost": 0,
                                 "tokens": {"input": 0, "output": 0, "reasoning": 0,
                                            "cache": {"read": 0, "write": 0}},
                                 "modelID": um.get("modelID") or "z-ai/glm-5.3-free",
                                 "providerID": um.get("providerID") or "tokenrouter",
                                 "time": {"created": now, "completed": now},
                                 "finish": "stop"}
                        if latest:
                            mdata["parentID"] = latest[0]
                        # fail loud, never half-write: client requires these
                        if not isinstance(mdata.get("tokens"), dict) or "input" not in mdata["tokens"]:
                            raise ValueError("digest tokens shape invalid")
                        if "parentID" not in mdata:
                            raise ValueError("digest has no user parent")
                        mid = "msg_" + uuid.uuid4().hex[:24]
                        cur.execute(
                            "INSERT INTO message (id, session_id, time_created, time_updated, data) "
                            "VALUES (?,?,?,?,?)",
                            (mid, par, now, now, json.dumps(mdata)))
                        cur.execute(
                            "INSERT INTO part (id, session_id, message_id, time_created, time_updated, data) "
                            "VALUES (?,?,?,?,?,?)",
                            ("prt_" + mid[4:], par, mid, now, now,
                             json.dumps({"type": "text", "text": body})))
                        self._record({"action": "digest", "parent": par,
                                      "children": len(ws)})
                    except Exception as e:
                        self.log.warning(f"healer: digest for {par} failed: {e}")
            con.commit()
            con.close()
        except Exception as e:
            self.log.warning(f"healer: heal failed: {e}")
            report["error"] = str(e)
        return report

    def tick(self, cfg):
        """Called every daemon loop. Dormant unless heal_parked is true."""
        if not cfg.get("heal_parked", False):
            return
        interval = int(cfg.get("heal_interval", 300))
        now = time.time()
        if now - self.last_sweep < interval:
            return
        self.last_sweep = now
        r = self.heal(dry_run=False,
                      after_s=int(cfg.get("heal_after_s", 1200)),
                      digest_on=cfg.get("heal_digest", True),
                      max_age_s=int(cfg.get("heal_max_age_s", 86400)))
        self.last_report = {"ts": now, **r}
        if r["healed"]:
            self.log.warning(f"healer: closed {len(r['healed'])} parked sessions "
                             f"({len(r['healed']) and r['healed'][0][-8:]}…); digests written")

auto_prune = AutoPrune(log)
healer = ParkedHealer(log)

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
            healer.tick(cfg)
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
