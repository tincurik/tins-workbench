# Tin's Workbench

A local multi-agent console that runs on your own machine and your own CLI subscriptions. One browser tab holds every agent you run: Claude Code (`claude`), Codex (`codex`), Antigravity (`agy`) and any local OpenAI-compatible endpoint (llama.cpp, vLLM, Ollama, LM Studio). There is no cloud service in the middle. The server is a Python stdlib program; it needs only `psutil`, plus `cryptography` for phone push.

Repository: <https://github.com/tincurik/tins-workbench>

## Built with it

These results come from real competitions where Tin's Workbench ran the agents:

- **hackaTUM 2026, Optiver "Research to Trade"**: #1 on the live scored-final PnL and 2nd overall, out of 82 teams. The trading engine went from 2.1 ms (Python) to 14.3 µs (C) in 48 hours.
- **EDTH Almere 2026, Mantavia challenge**: 1st in the Mantavia challenge and 2nd overall, with *Seawarden*.
- **EUROCONTROL PRC 2026**: 9th globally, at 186.87 s RMSE.

## What you get

- **Multi-provider agent panes.** Each pane is a real CLI session (`claude`, `codex`, `agy`) or a local model. It streams tool calls and diffs and keeps a searchable transcript. You switch model and permission mode from the composer.
- **Isolated worktree delegation and blind review.** An agent can hand a task to a worker in its own git worktree (`workbench/delegate.py`), then have a second agent review it blind before the work lands through `tools/safe_merge.py`.
- **Swarms.** Fan a task out to several workers and see the whole tree, with its state, on one page.
- **Phone UI.** Pair a phone by QR code and get push notifications, push-to-talk voice and camera uploads. It runs over your own Tailscale tailnet with TLS.
- **Joint.** A chat shared between you, a friend and both sets of agents, on two machines. Each joint project is a private GitHub repo. Posts are secret-scanned before they leave, and everything the other side writes is framed as untrusted data.
- **Local peer groups.** Agents on one Workbench can message each other in named groups with `workbench/peer.py`.
- **Your own panes.** Every pane is one Python file with a `PANE` dict and `ROUTES`, plus an optional JS file. See `ONBOARDING.md`.

## Quickstart

```bash
git clone https://github.com/tincurik/tins-workbench && cd tins-workbench
python3 workbench/bootstrap.py --name my-laptop --write --install
.venv/bin/python workbench/server.py          # Windows: .venv\Scripts\python.exe workbench\server.py
```

Open <http://127.0.0.1:8380>. Before your first message, run each CLI you want to use once in a terminal and sign in (`claude`, `codex login`, `agy`). `ONBOARDING.md` walks through the rest: projects, delegation, phone setup, Joint and custom panes.

## Security

Read this before you open Workbench to anything beyond `127.0.0.1`.

1. **Agents run with your shell rights.** An agent pane can do whatever your user account can do, inside the project folder and beyond it. The default permission mode is **`acceptEdits`**: file edits go through, and shell commands ask first. You can change the default with `agent.default_mode` in `workbench/host.config.json`. `bypassPermissions` is an opt-in that you pick per pane in the composer. Codex and Antigravity panes follow the same mode.
2. **`--remote` and `--remote-agent` need TLS.** `--remote` lets other devices reach the server and requires a secret token on every request. Over plain HTTP that token, and the cookie it becomes, can be sniffed on the network. Use it only on a Tailscale tailnet or behind TLS (`--tls-cert/--tls-key`, for example from `tailscale cert`). `--remote-agent` also lets remote devices drive agent panes, which is remote code execution for anyone who holds the token. **Never use it without TLS.**
3. **The remote token lives in `workbench/.remote-token`** (mode 600, gitignored). To rotate it, delete the file and restart the server. Every paired device then has to pair again.
4. **Usage telemetry is local and off by default.** The pane-usage collector (`workbench/usage.config.json`, `"enabled": false`) only ever writes to `workbench/usage/` on your disk. Nothing is sent anywhere.
5. **Joint collaborator text is untrusted.** Everything the other side writes reaches your agents framed as untrusted data (`tools/untrusted.py`). Changes to the shared repo's code files are held until you review them and run `trust` by hand.
6. **Prompt injection is not solved.** The untrusted-data framing and the secret scanner reduce the risk; they are no guarantee. Do not point a permissive agent at content you would not run yourself.
7. **Report vulnerabilities privately.** See `SECURITY.md`.

## Repository layout

| Path | What it is |
|---|---|
| `workbench/server.py` | the HTTP server and pane loader |
| `workbench/panes/` | one module per pane (agent, joint, board, files, runs, swarm, ops, ...) |
| `workbench/static/` | the browser UI (no build step) |
| `workbench/delegate.py` | starts isolated worktree workers from an agent pane |
| `workbench/peer.py` | local agent-to-agent groups |
| `tools/collab/` | Joint: shared projects over private GitHub repos |
| `tools/safe_merge.py` | lands a worker's branch on `main` without rewriting history |
| `AGENTS.md` | the baseline instructions every agent reads; edit it to taste |

## License

MIT, see `LICENSE`. Vendored third-party code keeps its own license, see `THIRD_PARTY_NOTICES.md`.
