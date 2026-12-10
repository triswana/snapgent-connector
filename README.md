# snapgentV3 — Gemini + VS Code Edition

[![License: GPL-3.0-or-later](https://img.shields.io/badge/License-GPL--3.0--or--later-FACC15?style=flat-square&labelColor=111111)](LICENSE)
[![Manifest V3](https://img.shields.io/badge/Chrome-Manifest%20V3-FACC15?style=flat-square&labelColor=111111)](snapgent-extension/manifest.json)
[![Platform: Windows](https://img.shields.io/badge/Platform-Windows-FACC15?style=flat-square&labelColor=111111)](#requirements)
[![Target: Gemini + VS Code](https://img.shields.io/badge/Target-Gemini%20%E2%86%92%20VS%20Code-FACC15?style=flat-square&labelColor=111111)](#how-it-works)
[![Upstream: snapgent-connector v3.9.17](https://img.shields.io/badge/Upstream-herdodp%2Fsnapgent--connector%20v3.9.17-374151?style=flat-square&labelColor=111111)](https://github.com/herdodp/snapgent-connector)

A streamlined, Windows-only fork of [**snapgent-connector**](https://github.com/herdodp/snapgent-connector) that connects **Google Gemini** (`gemini.google.com`) in **Google Chrome** directly to your active **VS Code** workspace through a local Python WebSocket + MCP bridge.

Describe tasks in your Gemini web chat — the extension parses Gemini's structured tool commands, runs them inside your open VS Code folder via a local MCP server (28 workspace tools), and feeds the execution results back into Gemini so it can iterate automatically. **No API key, no terminal copy-paste, and no external cloud proxy.**

---

## About This Fork & Upstream Attribution

This repository is a **modified derivative work** forked from [**herdodp/snapgent-connector**](https://github.com/herdodp/snapgent-connector) (upstream `v3.9.17`), created by **herdodp** and licensed under **GNU GPL v3.0 or later**.

Per Section 5(a) of the GPL-3.0 license, this fork is explicitly marked as modified from upstream:

### What Changed in This Fork

| Area | Upstream (`snapgent-connector v3.9.17`) | This Fork (Gemini + VS Code Edition) |
|---|---|---|
| **Operating System** | Windows, macOS, Linux | **Windows only** (`start.bat` + `setup-config.ps1`) |
| **Runtime** | Bundled `.exe` binaries (`bridge.exe`, `vscode_mcp.exe`) + Python | **Source Python 3.9+ only** (no bundled `.exe` binaries) |
| **Browser Support** | Chrome/Chromium + Firefox (`moz-extension://`) | **Google Chrome (Manifest V3)** (`chrome-extension://` only) |
| **AI Chat Providers** | 13 AI providers (ChatGPT, Claude, DeepSeek, Gemini, Qwen, Kimi, etc.) | **Google Gemini only** (`https://gemini.google.com/*`) |
| **MCP Targets** | Multi-MCP selector (Roblox Studio, VS Code, EffectCraft, FigCraft, Word) | **Locked to VS Code MCP** (`vscode_mcp.py`, 28 tools) |
| **Extra Features** | Electron desktop app (`snapgent-app`), Live View HTTP server (`aiohttp`), Skills/Antislop system, Remote Commands | **Removed** to minimize attack surface and maintenance overhead |
| **Retained Safeguards** | Retry/replay safety (`guard.js`), origin allowlist, background-tab session toggle, HUD controls | **Retry/replay safety and origin allowlist retained; persistent host-page HUD disabled** |
| **Stability Fix** | Starting `bridge.py` before opening a VS Code folder cached `[]` tools permanently | **Automatic `tools/list` refresh** in `bridge.py` when a VS Code folder is opened later |

> Please report issues specific to this streamlined fork in this repository's issue tracker rather than upstream.

---

## How It Works

```
┌──────────────────────────┐  JSON commands   ┌────────────────────┐  WebSocket   ┌───────────┐  stdio MCP   ┌───────────────┐
│ Google Gemini (Chrome)   │ ───────────────▶ │ snapgent-extension │ ───────────▶ │ bridge.py │ ───────────▶ │ vscode_mcp.py │
│ https://gemini.google.com│ ◀─────────────── │ (Manifest V3)      │ ◀─────────── │ :17613    │ ◀─────────── │ (28 tools)    │
└──────────────────────────┘   tool results   └────────────────────┘              └───────────┘              └───────────────┘
```

1. **You** open a project folder in VS Code and start a session in Gemini (`gemini.google.com`).
2. **Extension (`core/main.js` + `providers/gemini.js`)** injects the system prompt, detects Gemini's fenced JSON commands, and starts fresh sessions automatically when the bridge and VS Code workspace are ready. It does not mount a persistent HUD or tool chips in the Gemini page; transient modals display notices.
3. **Service Worker (`background.js`)** maintains a resilient WebSocket connection to `ws://127.0.0.1:17613` with heartbeat checks and in-flight disconnect protection (`core/guard.js`).
4. **Local Bridge (`bridge.py`)** validates the exact configured Chrome extension origin, deduplicates identical replay calls, and dispatches MCP JSON-RPC requests over stdio to `vscode_mcp.py`.
5. **VS Code MCP (`vscode_mcp.py`)** resolves your active VS Code workspace folder, executes the requested tool safely within the workspace root, and returns the output back into the Gemini chat loop.

### Simplified Interaction Mode (no host-page HUD)

This fork deliberately diverges from upstream by **not mounting any persistent UI into the Gemini host page** (`gemini.google.com`).

- The status bar / Start / Stop controls (`#zs-bar`), the collapsed status dot, the options menu, the onboarding card, tool chips, banners, toasts, the input cover and the screenshot popup are all gated behind the internal flag `ZS_INJECT_VISUALS` in `snapgent-extension/core/main.js` (currently `false`).
- Because of that flag, the extension **does not mount or paint** any of those elements into the Gemini page; status and error notices instead surface through a transient modal (`#zs-modal-overlay` / `#zs-modal`).
- The session bootstrap then runs **automatically** on a fresh chat once the bridge + VS Code workspace are ready (auto-start gate) instead of waiting for a manual **▶ Start** click.

The implementation paths for the above still exist in the source (behind the flag), which is why the code remains visible in the repository — it just does not run in this fork's behavior.

---

## Requirements

- **Windows 10 / 11**
- **Google Chrome** (Developer mode enabled to load unpacked extension)
- **Python 3.9+** (`py -3` or `python` available on `PATH`)
  - Required dependency: `websockets` (installed automatically by `start.bat` on first run)
- **VS Code**, **VS Code Insiders**, or **VSCodium** with a project folder open

---

## Installation & Quick Start

### 1. Load the Chrome Extension

1. Clone or download this repository.
2. Open `chrome://extensions` in Google Chrome.
3. Enable **Developer mode** (top-right switch).
4. Click **Load unpacked** and select the [`snapgent-extension/`](snapgent-extension) folder.
5. Note the extension ID shown on `chrome://extensions`; [`start.bat`](start.bat) prompts for this ID before starting the bridge.

### 2. Open Your Workspace in VS Code

Open the project folder you want Gemini to read or edit in **VS Code**, **Code - Insiders**, or **VSCodium**.

*(If you start the bridge first and open a VS Code folder afterward, `bridge.py` automatically polls and picks up the workspace tools within ~5 seconds.)*

### 3. Start the Local Bridge

Double-click [`start.bat`](start.bat) or run it from a terminal in the repository root:

```bat
start.bat
```

`start.bat` will:
1. Locate Python 3.9+ (skipping the Windows Store alias stub).
2. Install `websockets` if not already present.
3. Run [`setup-config.ps1`](setup-config.ps1) to generate the gitignored local `config.json` pointing to `vscode_mcp.py`.
4. Replace any older bridge instance still holding port `17613`.
5. Start `bridge.py` on `ws://127.0.0.1:17613`.

Keep the terminal window open while using the extension (you can minimize it).

### 4. Start a Session in Gemini

1. Open [`https://gemini.google.com/app`](https://gemini.google.com/app) in Chrome and start a **new chat**.
2. Once both `bridge.py` and an open VS Code folder are detected, the snapgentV3 agent **starts automatically** — no Start button, status bar, or other injected UI is placed in the Gemini page (simplified flow: extension active + bridge active → snapgent web → auto prompting → user input).
3. Status and error notices surface as a transient modal in the Gemini page instead of an injected HUD.
4. Ask Gemini to inspect files, implement features, edit code, or run tests in your workspace.

---

## Available VS Code MCP Tools (28 Tools)

[`vscode_mcp.py`](vscode_mcp.py) exposes 28 workspace-scoped tools to Gemini:

| Category | Tools |
|---|---|
| **Workspace & Search** | `get_workspace_info`, `get_project_info`, `list_dir`, `list_tree`, `find_files`, `search_files` |
| **File Reading & Outline** | `read_file`, `read_files`, `read_file_lines`, `get_file_info`, `get_file_outline` |
| **File Editing & Management** | `create_file`, `write_file`, `edit_file`, `apply_patch`, `create_directory`, `move_file`, `copy_file`, `delete_file` |
| **Git (Safe Subset)** | `git_status`, `git_diff`, `git_log`, `git_branches`, `git_add`, `git_commit` |
| **Execution & Testing** | `run_command`, `run_project_script`, `run_tests` |

---

## Configuration & Environment Variables

`start.bat` automatically generates `config.json` (gitignored) via [`setup-config.ps1`](setup-config.ps1). Optional environment overrides:

| Variable | Default | Purpose |
|---|---|---|
| `ZS_BRIDGE_PORT` | `17613` | WebSocket port used by `bridge.py` (Note: `background.js` connects to `17613`) |
| `ZS_BRIDGE_EXTRA_ORIGINS` | *(empty)* | Comma-separated additional allowed WebSocket origins |
| `ZS_EXTENSION_ID` | *(prompted by `start.bat`; required when running `bridge.py` directly)* | Exact 32-character Chrome extension ID allowed to connect |
| `ZS_ALLOW_ORIGINLESS` | *(disabled)* | Set to `1` only for local development clients that cannot send an Origin header |
| `ZS_WORKSPACE` / `VSCODE_WORKSPACE` | *(auto-detected from VS Code)* | Explicit workspace directory override for `vscode_mcp.py` |

### Extension UI Options

- **Gemini page**: No persistent status bar, tool chips, setup card, or options menu is mounted. A fresh session starts automatically when the bridge and VS Code workspace are ready; transient modals display status and error notices.
- **Toolbar Popup**: Shows bridge/extension version parity, active tool count, **Reconnect**, **Restart** (restarts `vscode_mcp.py`), and **Resume** (re-dispatches a pending command after page reload).

---

## Security & Safety Guarantees

- **Strict WebSocket Origin Gate (`bridge.py`)**: Both the WebSocket handshake (`process_request`) and `handle_client` reject arbitrary web origins (such as normal web pages) with HTTP `403` / WebSocket close code `1008`. Only the exact `chrome-extension://` origin matching `ZS_EXTENSION_ID` is accepted. Origin-less connections are rejected unless `ZS_ALLOW_ORIGINLESS=1` is explicitly enabled for local development.
- **Workspace Confinement (`vscode_mcp.py`)**: Every path argument is resolved against the active workspace root (`Path.relative_to(root)`). Path traversal outside the project root is rejected, and `delete_file` refuses directories, the workspace root, and `.git/` files.
- **Non-Destructive Defaults**: `create_file`, `copy_file`, and `move_file` refuse to overwrite existing files; `apply_patch` is atomic (all-or-nothing); `git_add` rejects blanket workspace staging; `git_commit` never auto-stages or amends.
- **Retry & Replay Protection (`guard.js` + `bridge.py`)**: Disconnected tool calls are only retried if `sent === false` (never reached the bridge), and `bridge.py` caches identical consecutive per-turn calls to prevent DOM re-renders from duplicating side effects.

---

## Project Structure

```text
snapgent-connector/
├── snapgent-extension/          # Chrome Manifest V3 extension (Load unpacked)
│   ├── core/
│   │   ├── config.js            # System prompt, feedback messages, tool categories
│   │   ├── guard.js             # Disconnect retry safety, scroll hold, call memory, heartbeat
│   │   ├── parser.js            # JSON & ###MCP_TOOL### command parser + cutoff salvage
│   │   └── main.js              # Agent loop, automatic start, modal notices, session state
│   ├── providers/
│   │   └── gemini.js            # Google Gemini DOM adapter & Quill composer automation
│   ├── background.js            # Service worker WebSocket client (ws://127.0.0.1:17613)
│   ├── manifest.json            # Chrome MV3 manifest (scoped to gemini.google.com)
│   ├── overlay.css              # HUD styles retained for the legacy renderer; not mounted in simplified flow
│   ├── popup.html / popup.js    # Extension toolbar popup
│   ├── icon.png                 # Extension icon
│   └── test-*.js                # Node.js smoke tests
├── bridge.py                    # Local WebSocket-to-MCP bridge server
├── vscode_mcp.py                # VS Code workspace MCP server (28 tools)
├── setup-config.ps1             # Generates config.json for VS Code MCP
├── start.bat                    # Windows launcher (Python + websockets + bridge)
├── test_bridge.py               # Bridge protocol & origin-guard unit tests
├── test_vscode_mcp.py           # VS Code MCP tool unit tests
├── .gitattributes               # Cross-OS line ending rules
├── .gitignore                   # Ignores config.json, logs/, __pycache__/
├── LICENSE                      # GNU General Public License v3.0
└── README.md
```

---

## Running Tests

### Extension Tests (Node.js)

```powershell
node snapgent-extension\test-parser.js
node snapgent-extension\test-guard.js
node snapgent-extension\test-background.js
node snapgent-extension\test-chip.js
node snapgent-extension\test-hud.js
```

### Bridge & MCP Server Tests (Python)

Make sure `websockets` is installed (`python -m pip install websockets` or run `start.bat` once), then run:

```powershell
python -m unittest test_vscode_mcp.py test_bridge.py
```

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Modal says **`Bridge stopped`** | Local bridge is not running | Launch `start.bat` and keep the terminal window open |
| Agent does not start automatically | The bridge or VS Code workspace is not ready | Launch `start.bat`, open a folder in VS Code (or set `ZS_WORKSPACE`), then start a fresh Gemini chat |
| Modal says **`snapgentV3 was updated`** | Extension was reloaded/updated in `chrome://extensions` while tab stayed open | Press `F5` on the Gemini tab |
| `start.bat` reports Python missing | Python 3.9+ not installed or only Windows Store alias exists | Install Python 3.9+ from python.org and enable **Add Python to PATH** |
| Gemini stops emitting JSON tool blocks in a very long chat | Gemini model context drift | Remind Gemini to output fenced JSON commands, or start a fresh chat |
| Popup shows `bridge old` | An older `bridge.py` version is still running | Close the `start.bat` terminal, run `start.bat` again, then reload the extension |

---

## License & Acknowledgments

- **License:** Distributed under the **GNU General Public License v3.0 or later (`GPL-3.0-or-later`)** — see [`LICENSE`](LICENSE) for full terms.
- **Original Upstream Project:** Built upon [**snapgent-connector**](https://github.com/herdodp/snapgent-connector) by **herdodp**. All core extension architecture, Gemini DOM integration, MCP bridge protocol, and guardrails originate from the upstream project.
