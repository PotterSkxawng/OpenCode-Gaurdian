<div align="center">

# OpenCode Guardian

**The session stability layer for OpenCode on macOS.**

[![License](https://img.shields.io/badge/license-MITNC--1.0-red.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-macOS-lightgrey.svg)](https://www.apple.com/macos/)
[![Python](https://img.shields.io/badge/python-3.8%2B-blue.svg)](https://www.python.org/)
[![OpenCode](https://img.shields.io/badge/works%20with-OpenCode-orange.svg)](https://opencode.ai)

</div>

---

## The Problem

OpenCode is designed for autonomous, multi-step agentic workflows. Under heavy execution—large repositories, deep subagent trees, continuous test suites—the internal SQLite message store can encounter concurrency stalls.

When background git snapshot workers or child compilers encounter locks, sessions silently freeze:
- Chat input becomes disabled waiting for an unsealed assistant stream.
- Subagents stall midway through long pipelines.
- OpenCode provides no native mechanism to distinguish a thinking model from an unrecoverable lock.

**OpenCode Guardian provides instant visibility and surgical, lossless session recovery.**

---

## Quick Install

Install or update with a single terminal command:

```bash
curl -fsSL https://raw.githubusercontent.com/PotterSkxawng/opencode-guardian/main/install.sh | bash
```

No external Python dependencies or brew packages required.

---

## Command Reference

| Command | Purpose |
|---|---|
| `oc status` | Precision dashboard of active sessions, subagents, and database health. |
| `oc top` | Real-time live updating terminal inspector. |
| `oc nudge` | Safely unseals frozen sessions without data loss or schema errors. |
| `oc auto-nudge` | Configure background self-healing intervals (`--interval 20` / `--disable`). |
| `oc update` | Pull and apply the latest Guardian updates immediately. |
| `oc prune` | Terminate runaway background search or git snapshot workers. |
| `oc autoprune` | Configure / preview / run detailed automatic orphan pruning (`on` / `off` / `--min-age N` / `--interval N` / `--dry-run` / `--report`). |
| `oc optimize` | Apply WAL journal mode, 1GB memory maps, and 64MB SQLite cache. |
| `oc keep-awake` | Toggle macOS sleep prevention while subagent swarms are active (`on` / `off`). |
| `oc logs` | Stream live daemon event logs. |
| `oc start` | Start the background daemon (no-op if already running). |
| `oc stop` | Stop the background daemon — stays stopped until you `oc start`. |
| `oc restart` | Restart the background daemon via macOS `launchd`. |

---

## Multi-Signal State Classification

Guardian does not rely on simple timestamps. It evaluates a comprehensive 4-tier signal tree:

```
                          Uncompleted Message?
                                  │
                 ┌────────────────┴────────────────┐
                 │ No                              │ Yes
              [IDLE]                               │
                                        Active Subagents in DB?
                                                   │
                                      ┌────────────┴────────────┐
                                      │ Yes (<90s quiet)        │ No
                             [SUBAGENTS WORKING]                │
                                                     Active OS Tool Process?
                                                                │
                                                   ┌────────────┴────────────┐
                                                   │ Yes (<60s quiet)        │ No
                                           [TOOL EXECUTING]                  │
                                                                   Quiet Elapsed Time?
                                                                             │
                                                     ┌───────────────────────┼───────────────────────┐
                                                     │ <30s                  │ 30–75s                │ >75s
                                             [STREAMING / LLM]        [SLOW NETWORK]          [DEADLOCKED]
                                                                                              (Safe to Nudge)
```

---

## Schema-Safe Recovery

Standard forced edits to OpenCode's SQLite database can trigger TypeBox schema validation errors (`400 BadRequest`) on launch. 

`oc nudge` operates with strict schema safety:
- Concludes stalled streams by setting `finish: "stop"`.
- Stamps the exact completion timestamp.
- Safely strips invalid `error` payload objects that crash Electron clients.
- Preserves all token history, parts, tool invocations, and user context.

---

## Configuration

Control automatic healing in the background:

```bash
# Enable auto-healing every 20 seconds
oc auto-nudge --interval 20

# Check current auto-nudge status
oc auto-nudge

# Disable auto-healing (manual nudge only)
oc auto-nudge --disable
```

---

## Architecture

```
opencode-guardian/
├── bin/
│   └── oc              # Precision CLI and interactive dashboard
├── daemon/
│   └── guardian.py     # Background launchd service for tuning and health
├── install.sh          # Universal zero-dependency macOS installer
├── LICENSE             # MITNC-1.0
└── README.md
```

---

## License

OpenCode Guardian is licensed under the [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE): MIT terms for everyone except Anthropic, PBC and its affiliates, which receive no rights of any kind, including training, evaluation, and distillation rights.

Two things worth knowing:

- **This narrowed the license.** Versions up to and including the Apache-2.0 era remain Apache-2.0 for anyone who already has them, and those grants cannot be revoked. Apache-2.0's express patent grant (§3) does not carry into MITNC-1.0, so downstream users lose it going forward.
- **MITNC-1.0 is source-available, not OSI open source,** because the Open Source Definition forbids restrictions aimed at a specific organization. Expect `Other`/custom license detection, and expect some package tooling and corporate OSS policies to reject it.


---

## Keep-Awake: sleep-safe swarm runs (v1.2+; oc start/stop added in v1.2.1)

On battery (especially with the lid closed) macOS enters **Maintenance Sleep** every
few minutes and tears down live TCP sessions. In-flight swarm requests die with
`other side closed` / `Headers Timeout` errors and subagents abort mid-task.

**Keep-Awake** fixes this at the OS level:

- While any OpenCode assistant stream is active, Guardian holds a `caffeinate -ism`
  power assertion — the Mac will not sleep, and sockets stay alive.
- 120 seconds after the last stream finishes, the assertion is **automatically released**
  so an idle Mac still sleeps normally (no battery drain while you're away).
- No `sudo` required; the assertion dies with Guardian and can never outlive it.

```bash
oc keep-awake on     # enable (shown in oc status)
oc keep-awake        # show current status + whether assertion is held
oc keep-awake off    # disable
```

Toggle is persisted in `~/.opencode_guardian/config.json` (`"keep_awake": true`).


---

## AutoPrune: detailed runaway-process pruning (v1.2.2+)

Long OpenCode sessions accumulate orphans — snapshot git diffs that spin forever,
node/tsc/vitest workers whose session died, hung `rg --json` loops. They inflate
load and make everything crawl. AutoPrune removes them automatically, with a
strict safety contract:

**What it targets** (ALL must hold):
1. Command matches a known runaway signature (snapshot diffs, `rg --json`, orphaned `node`, `tsc`, `vitest`, `webpack`, `npm install`)
2. Process is older than `prune_min_age` (default **90s**, floor 30s)
3. Its parent is `launchd` (PID 1) or is verifiably gone — **children of any live shell or session are never touched**
4. Wedged heuristics: negligible CPU over a long life (`age > 300s` and `cpu < 2s`), or any orphan running past 10 minutes

**What it never touches:** live OpenCode helpers, anything with a live parent, its
own processes (guardian/caffeinate), active `ef-gate` compiles, anything under min-age.

```bash
oc autoprune              # status view
oc autoprune on           # enable daemon sweeps (default: on)
oc autoprune --min-age 120 --interval 30   # tune
oc autoprune --dry-run    # preview exactly what would be killed, change nothing
oc autoprune --report     # run one live sweep right now
```

Every action is logged (`oc logs`) with PID, signature, age, CPU time and reason.
Config persists in `~/.opencode_guardian/config.json`: `auto_prune`,
`prune_min_age`, `prune_interval`.

---

## v1.4.4 digest carries full assistant shape (bugfix)

Digests missed the `tokens` object (plus cost/model/path), crashing the
context ring (`tokenTotal` reading `.input` of undefined). Digests now
mirror a real assistant row, and a fail-loud gate refuses to write unless
tokens + user-parent validate — third and last of the hand-rolled-row bugs.

---

## v1.4.3 digest chains to user messages (bugfix)

Healer digests set `parentID` to the latest message of any role — when that
was an assistant message the client refused to load the session
(`Assistant parent is not a user message`, 400). Digests now anchor to the
latest *user* message; the one bad row repaired in place.

---

## v1.4.2 terminal parts carry time.end (bugfix)

Closing parked calls without `state.time.end` crashed the client on reload
(`Missing key at parts[N].state.time.end`, 400 on message fetch) — the UI
schema requires it on terminal parts. All 108 affected rows repaired;
the healer now stamps `time.end` on every mark, and re-link already did.

Also in this release: **result re-linking** — when a parked parent's child
actually finished, the healer restores the child's final text into the
parent task block in the exact completion format, so the next turn reads
it naturally instead of finding a corpse.

---

## v1.4.1 healer actually detects (bugfix)

v1.4.0's detector queried a nonexistent `mode` column, so every scan threw
into the blanket except and reported 0 parked — always. Fixed the column
(facts: the session table has `agent`, no `mode`) and verified against the
live wave: 14 parked sessions found, including the root's own 15 dangling
calls.

```bash
oc heal               # status: how many parked right now
```

---

## v1.4.0 parked-session healer

**Silently-parked agents get closed with cause instead of saying `running`
forever.** A session quiet past `heal_after_s` (default 20 min) with dangling
task calls and no live descendants is parked — its run handle leaked, and no
completion will ever arrive. The healer flips the dangling calls to
error-with-cause and writes one coroner digest per parent (last-known state +
files written). Transcripts intact, nothing deleted, every action in
`heals.jsonl`. Dormant by default; parents awaiting live children are never
touched (healthy-waiting check).

```bash
oc heal               # status: how many parked right now
oc heal --dry-run     # preview what would be closed
oc heal --run         # close them now (operator-confirmed)
oc heal on            # daemon heals automatically (2-vote confirmation)
```

---

## v1.3.0 swarm-aware pruning

**AutoPrune no longer murders live swarm tools.** Workers deliberately detach
long gates (`start_new_session`) so harness kills can't take them down — the
old rules read that deliberate detachment as abandonment and killed tsc/vitest
processes mid-gate, parking their agents with no error surfaced. Three fixes:
1. A worker-toolchain proc whose cwd sits inside a recently-active session
   directory is **session-owned**: it needs **3 consecutive quiet sweeps** to
   convict (bursty compilers idle that long under load), and the 10-minute
   busy cap never applies (2-hour grace instead).
2. Owned kills go **SIGTERM-first** — clean exits write the `.exit` files
   worker polling waits on — SIGKILL only if still eligible after 60s.
3. Every kill (TERM or KILL) is appended to `~/.opencode_guardian/kills.jsonl`
   with cwd and ownership, so a dead tool is visible instead of silent.
   Tune: `prune_votes`, `prune_session_window_s`, `prune_session_grace_s`.

---

## v1.2.3 safety fixes

**AutoPrune no longer kills idle servers.** The old idle heuristic mistook
healthy-but-quiet processes (proxies, dev servers) for wedged orphans. Two
fixes, neither of which weakens true-positive detection:
1. Any process holding a TCP **LISTEN** socket is skipped — a listener is a
   server by construction.
2. Wedged detection is now **delta-based**: a process must show ~zero CPU
   movement *across a full sweep interval* (first sighting can never convict),
   instead of low absolute CPU. Slow compiles keep working untouched.

**Auto-nudge no longer condemns quiet sessions.** Threshold raised 75s → 300s
(tunable: `oc auto-nudge --after N`, floor 60s), sessions with freshly-updated
*running* tool parts are skipped, eligibility must hold on **2 consecutive
sweeps**, and provider `error` objects are now **preserved** instead of deleted.
