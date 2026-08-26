# 🛡️ OpenCode Guardian & CLI (`oc`)

A lightweight, zero-dependency suite for monitoring, debugging, and auto-healing [OpenCode](https://opencode.ai) on macOS.

---

## ✨ Features

- **⚡ Precision Session Classifier:** Accurately differentiates between `[SUBAGENTS WORKING]`, `[TOOL EXECUTING]`, `[STREAMING / LLM]`, `[SLOW NETWORK]`, and genuine `[DEADLOCKED]` sessions.
- **🔒 Safe Nudge (`oc nudge`):** Safely unseals stuck assistant inputs without disrupting parallel subagent worker return channels or violating OpenCode's schema.
- **📊 Real-time Dashboard (`oc top` / `oc status`):** Live terminal HUD displaying SQLite throughput, active compilers/tools (`tsc`, `vitest`, `npm`, `cargo`), and parent-child session hierarchies.
- **🚀 Performance Optimization:** Maintains database engines in `WAL` mode with 1GB MMAP and memory caching to support heavy parallel subagent volume.
- **🧹 Memory & Deadlock Protection (`oc prune`):** Sweeps and terminates runaway recursive file search processes trapped in heavy `node_modules`.

---

## 📦 Quick Installation

Clone the repository and run the setup script:

```bash
git clone https://github.com/your-username/opencode-guardian.git
cd opencode-guardian
./install.sh
```

---

## 🛠️ Usage & Commands

| Command | Description |
| :--- | :--- |
| **`oc status`** | Display a full system, engine, and session health overview. |
| **`oc status --all`** | Show status for up to 20 recent sessions. |
| **`oc top`** | Launch interactive, live auto-refreshing HUD. |
| **`oc nudge`** | Safely unseal only deadlocked sessions while protecting working subagents. |
| **`oc nudge #<num>`** | Target and unseal a specific session by number (e.g. `oc nudge #1`). |
| **`oc nudge --force`** | Override protection and unseal all sessions immediately. |
| **`oc prune`** | Terminate stuck search or compiler sub-processes. |
| **`oc optimize`** | Re-apply high-performance WAL and MMAP SQLite parameters. |
| **`oc logs`** | Tail background Guardian logs (`-n <lines>` supported). |
| **`oc restart`** | Restart the background LaunchAgent daemon. |

---

## 📄 License
MIT License.
