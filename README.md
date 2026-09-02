<div align="center">

# OpenCode Guardian

**The session stability layer for OpenCode on macOS.**

[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)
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
├── LICENSE             # Apache 2.0
└── README.md
```

---

## License

OpenCode Guardian is licensed under the [Apache License 2.0](LICENSE).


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
