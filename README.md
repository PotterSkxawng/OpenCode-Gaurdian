<div align="center">

# OpenCode Guardian

**The session stability layer that OpenCode doesn't ship with.**

[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-macOS-lightgrey.svg)](https://www.apple.com/macos/)
[![Python](https://img.shields.io/badge/python-3.8%2B-blue.svg)](https://www.python.org/)
[![OpenCode](https://img.shields.io/badge/works%20with-OpenCode-orange.svg)](https://opencode.ai)

</div>

---

## The Problem

OpenCode is a powerful AI coding assistant. When you run complex, multi-step agentic tasks — spawning subagents, running compilers, executing tests — it writes live state into a local SQLite database.

**Under load, sessions freeze.**

Not because the AI stopped working. Not because the network dropped. But because a git snapshot process deadlocked, a tool call exited without cleanly closing its database stream, or a node_modules directory with 40,000 files blocked a file watcher. The chat input locks. The subagents go silent. The work you delegated is gone.

OpenCode has no built-in recovery mechanism, no session health inspector, and no way to distinguish between a session that is *thinking* and one that has *died*.

OpenCode Guardian fixes this.

---

## What It Does

Guardian runs as a lightweight background daemon alongside OpenCode. It keeps your SQLite database tuned for high-throughput concurrent writes, cleans stale git locks from the snapshot directory, and gives you a CLI to see exactly what every session is doing at any moment.

When a session actually deadlocks — not just when it's slow, or streaming, or waiting on an API response — Guardian tells you, and lets you recover it surgically without touching anything else that's still working.

---

## Installation

```bash
git clone https://github.com/PotterSkxawng/opencode-guardian.git
cd opencode-guardian
./install.sh
```

Requires macOS and Python 3.8+. No third-party dependencies.

---

## `oc` — The Command

After installation, the `oc` command is available system-wide.

### `oc status`

Snapshot of your entire OpenCode runtime. Shows each session's actual state, classified from real signals — not just whether a message is completed.

```
╭─────────────────────────────────────────────────────────────────╮
│  ⚡ OPENCODE ENGINE │ PRECISION STATE & WORKER INSPECTOR         │
╰─────────────────────────────────────────────────────────────────╯

  SYSTEM HEALTH & ENGINE:
  ├─ Guardian Daemon : ● Active (PID 43787) [Passive Optimizer]
  └─ SQLite Database : WAL Enabled (2100 MB)

  SESSIONS & SUBAGENTS STATE (Top 8)

  #01 [SUBAGENTS WORKING] Refactor auth layer        • 12s ago
       Status: 4 subagent(s) actively running   Messages: 18

  #02 [TOOL EXECUTING]    Run vitest suite            • 3s ago
       Status: Running child shell task / compiler

  #03 [SLOW NETWORK]      Summarize findings          • 48s ago
       Status: Waiting on provider response (48s)

  #04 [DEADLOCKED]        Map legacy imports          • 6m ago
       Status: Idle for 380s with zero activity  ← needs nudge
```

### Session States

| State | Meaning |
|---|---|
| `[IDLE]` | Finished. Ready for your next prompt. |
| `[STREAMING / LLM]` | Tokens arriving. Leave it alone. |
| `[SLOW NETWORK]` | Waiting on provider. Not dead yet — 30–75s quiet is normal. |
| `[TOOL EXECUTING]` | Running a compiler, test suite, or file search. Active. |
| `[SUBAGENTS WORKING]` | Delegated tasks actively running in child sessions. |
| `[DEADLOCKED]` | Zero activity for >75s, no children, no processes. Safe to nudge. |

### `oc top`

Live terminal dashboard. Updates every second.

```bash
oc top
```

### `oc nudge`

Recovers deadlocked sessions. Shows a full breakdown first, then only unseals sessions classified as `[DEADLOCKED]`. Sessions with active subagents or running tools are untouched.

```bash
oc nudge             # auto-detect and fix deadlocked sessions only
oc nudge #2          # target session #2 from the list by index
oc nudge --force     # unseal everything, no questions asked
```

### Other Commands

```bash
oc optimize          # re-apply WAL mode, 1GB MMAP, 64MB cache to SQLite
oc prune             # kill runaway ripgrep processes stuck in node_modules
oc logs              # tail the Guardian daemon log  (-n <lines>)
oc restart           # restart the background daemon via launchd
```

---

## How It Classifies Sessions

Guardian doesn't just look at whether a message has a `time.completed` field. It evaluates a multi-signal tree per session:

1. **Active child subagents** — queries the `session.parent_id` tree for uncompleted descendants
2. **Active OS processes** — matches the session's `directory` against running `ps` entries for `npm`, `tsc`, `node`, `vitest`, `cargo`, `git`, `rg`, etc.
3. **Last part event timestamp** — reads the most recent `part` row created for the session
4. **Elapsed quiet time** — how long since any token, tool call, or event was written

A session is only classified `[DEADLOCKED]` when all four signals confirm silence for >75 seconds.

---

## How `oc nudge` Stays Safe

When `oc nudge` completes a stalled message, it:

- Sets `time.completed` to the current timestamp
- Sets `finish` to `"stop"` (a valid OpenCode schema value)
- **Removes** any non-standard `error` fields that would cause OpenCode's TypeBox validator to throw a `400 BadRequest` on launch
- Commits to SQLite with WAL, never blocking other concurrent reads

No data is deleted. Message parts, text content, and tool outputs are fully preserved.

---

## Background Daemon

Guardian runs a lightweight Python process under `launchd` that wakes every 5 seconds to:

- Apply high-performance SQLite pragmas (`WAL`, `SYNCHRONOUS=NORMAL`, `MMAP_SIZE=1GB`)
- Remove stale `.git/index.lock` files from OpenCode's snapshot directory (a common freeze trigger)
- Rotate its own log at 2MB to prevent disk creep

The daemon **never** modifies message state autonomously. All session recovery is explicit, user-initiated via `oc nudge`.

---

## Compatibility

- macOS 12 Monterey and later
- OpenCode (any version using SQLite-backed message store)
- Python 3.8+ (system Python on macOS is sufficient, no venv needed)

---

## Project Structure

```
opencode-guardian/
├── bin/
│   └── oc              # CLI suite — the main interface
├── daemon/
│   └── guardian.py     # Background daemon (runs via launchd)
├── install.sh          # One-command installer
├── LICENSE             # Apache 2.0
└── README.md
```

---

## License

Apache License 2.0. See [LICENSE](LICENSE) for details.

---

<div align="center">
<sub>Built because OpenCode needed a safety net.</sub>
</div>
