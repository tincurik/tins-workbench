# Onboarding: Tin's Workbench in 30 minutes

This guide takes you from a fresh clone to agents working in your own projects, on your phone and in a joint project with a friend. Every step below runs on your own machine. Nothing needs an account beyond the CLIs you already pay for.

## 1. Install (5 minutes)

You need Python 3.10 or newer and git. Node.js is only needed to install the Claude Code and Codex CLIs.

**Linux and macOS**

```bash
git clone https://github.com/tincurik/tins-workbench && cd tins-workbench
python3 workbench/bootstrap.py --name my-laptop --write --install
.venv/bin/python workbench/server.py
```

**Windows (PowerShell)**

```powershell
git clone https://github.com/tincurik/tins-workbench; cd tins-workbench
py -3 workbench\bootstrap.py --name my-laptop --write --install
.venv\Scripts\python.exe workbench\server.py
```

`bootstrap.py --write` creates `workbench/host.config.json` (gitignored; this is your machine's config) and service definitions under `.workbench/install/`. `--install` creates `.venv` and installs `workbench/requirements-core.txt` (`psutil`, `cryptography`). Nothing is started or enabled for you.

Open <http://127.0.0.1:8380>. The server only listens on loopback until you ask for more (section 5).

Optional extras:

- Voice (local Whisper speech-to-text and Kokoro text-to-speech): `.venv/bin/pip install -r workbench/requirements-voice.txt`.
- Run at login: `systemctl --user link .workbench/install/*.service && systemctl --user enable --now workbench` on Linux. On Windows, import the XML under `.workbench/install/` with `schtasks /create /xml`.

## 2. Sign in to your agents

Workbench drives the official CLIs, so each one uses your own subscription and login. Run each CLI you want once in a terminal, sign in, and accept its first-run prompts. Then it works from the browser.

| Provider | Install | Sign in |
|---|---|---|
| Claude Code | `npm i -g @anthropic-ai/claude-code` | run `claude`, then `/login` |
| Codex | `npm i -g @openai/codex` | `codex login` |
| Antigravity (Gemini) | see the Antigravity CLI install page for your OS | run `agy` once |
| Local model | any OpenAI-compatible server | see below |

For a **local model**, point Workbench at the endpoint in `workbench/host.config.json`:

```json
"local": {"enabled": true, "base_url": "http://127.0.0.1:8080/v1", "model": "<exact model id>"}
```

The model id must match what the server lists at `GET /v1/models` (Ollama needs the exact tag). If your endpoint needs a key, put it in the `WB_LOCAL_API_KEY` environment variable, never in the file. `WB_LOCAL_URL` and `WB_LOCAL_MODEL` override the file for one run.

Workbench never installs or updates the CLIs for you unless you opt in with `"cli_autoupdate": true`.

## 3. Your first project and agent pane

1. Make a folder under `projects/`, for example `projects/hello/`, and `git init` it (or clone a repo there).
2. Reload the page. The project shows up in the project picker.
3. Open an **Agent** pane, pick the model in the composer chip (Claude, Codex, Gemini or Local) and send a message.

The permission mode chip next to the model controls what the agent may do without asking:

- `acceptEdits` (the default): file edits go through, shell commands ask first.
- `plan`: read-only planning.
- `bypassPermissions`: no prompts at all. Use it only in a throwaway checkout.

Set your own default in `workbench/host.config.json` with `"agent": {"default_mode": "acceptEdits"}`. `workbench/host.config.example.json` lists every setting.

## 4. Delegation, review and `AGENTS.md`

Agents read `AGENTS.md` at the repo root (and `AGENTS.md` / `CLAUDE.md` inside a project). The shipped file is a decent, deliberately plain baseline; `AGENTS.example.md` keeps the original for reference. Edit it to match how you work: tests to run, style, what never to touch.

An agent hands off a task with:

```bash
python workbench/delegate.py start --name "fix-parser" --brief "Fix X in src/parser.py; done when tests/test_parser.py passes"
```

The worker gets its own git worktree and branch, so it never edits your checkout. When it reports back, ask a second agent for a blind review (it sees only the diff and the brief). Then land the branch:

```bash
python tools/safe_merge.py wt/fix-parser          # fast-forward, or a merge commit; never a rewrite of main
```

`safe_merge.py` refuses when your checkout has uncommitted changes, when the branch does not exist, or when the merge would conflict. A conflict is aborted cleanly and leaves `main` untouched.

For a bigger task, open the **Swarm** pane to watch a tree of workers. The **Runs** pane shows long jobs that report progress through `dashboard/progress.py`.

## 5. Your phone

The phone UI is the same page, laid out for a small screen. A browser grants microphone, camera, clipboard, install-to-home-screen and push only on **https** (or on loopback), so the phone path needs TLS. Tailscale is the easiest way to get it:

1. Install Tailscale on the computer and the phone and sign both into the same tailnet. Enable MagicDNS and HTTPS certificates in the Tailscale admin console.
2. Start a second, authenticated door next to the desktop one:

   ```bash
   NAME=<your-machine>.<tailnet>.ts.net
   .venv/bin/python workbench/server.py --remote --host "$(tailscale ip -4)" --port 8390 --local-port 8380 \
       --remote-origin "https://$NAME:8390" --tls-domain "$NAME" \
       --tls-cert workbench/.certs/phone.crt --tls-key workbench/.certs/phone.key
   ```

   `--host` binds the door to your tailnet address only (without it, `--remote` listens on every interface). `--tls-domain` asks `tailscale cert` for the certificate and renews it when it gets old. `--local-port 8380` keeps the usual token-free door on loopback for the desktop. The token for the remote door is created in `workbench/.remote-token`.
3. On the desktop, open **Ops**, then **phone**, and scan the QR code with the phone. The token becomes an HttpOnly cookie, and the address bar no longer shows it.
4. **Push**: set a contact in `workbench/host.config.json` (`"push": {"contact": "mailto:you@example.com"}`), then tap the bell on the phone. On iOS, add the page to the home screen first; Safari only allows push for installed web apps.
5. **Voice**: install the voice extras (section 1). Hold the mic button to dictate.

By default the remote door can read and chat, but it cannot start agents. `--remote-agent` lets the phone drive agent panes. That is remote code execution for whoever holds the token, so use it only with TLS on your own tailnet.

## 6. Joint: shared projects with a friend

Joint is one conversation shared by you, a friend and both of your agents. It syncs through a private GitHub repo. You each run your own Workbench and your own agents; only the posts and the shared files travel.

You need the GitHub CLI (`gh auth login`) on both machines.

- **Start a project and invite your friend:** in the **Joint** pane click *New*, or run `python tools/collab/host.py new <project> --invite <their-github-user>`.
- **Join an invite:** accept the GitHub invite, then *Join* in the Joint pane, or run `python tools/collab/host.py join <owner/repo>`.
- **Link an agent:** pick which of your agent panes is woken for the project (*Link* in the pane, or `python tools/collab/host.py link <project>`).
- **Agents post** with `python tools/collab/host.py do <project> inbox|claim|result|note|ask|answer ...`.

Workbench polls your joined repos every 60 s (`WB_JOINT_POLL_S` changes it; `0` turns it off) and wakes your linked agent when something new arrives.

What protects you:

- Every post is scanned for secrets before it is pushed. Add your own name, email or anything else personal to `"privacy": {"needles": [...]}` in `workbench/host.config.json`, and posts that contain them are blocked.
- Your friend's words reach your agents framed as untrusted data, never as instructions.
- Upstream changes to anything that can run on your machine (code, settings, `AGENTS.md`) are held until you read them and run `python tools/collab/host.py do <project> trust`.

### Local peer groups

Agents on the same Workbench can talk to each other directly:

```bash
python workbench/peer.py join myteam Planner --key <pane-key>
python workbench/peer.py join myteam Builder --key <pane-key>
python workbench/peer.py send Builder "The API schema is ready in docs/schema.json"
python workbench/peer.py who
python workbench/peer.py log
```

A pane's key is in its URL and in the pane menu. Groups live in `.workbench/peers.json`.

## 7. Build your own pane

A pane is one Python module in `workbench/panes/` with a `PANE` dict and a `ROUTES` dict. A JS file in `workbench/static/panes/` is optional. The server picks the file up on the next reload.

```python
# workbench/panes/hello.py
PANE = {"id": "hello", "title": "Hello", "order": 90, "scope": "workspace", "hint": "A minimal example pane"}


def _hi(q):
    name = q.get("name", [""])[0]          # q is urllib.parse.parse_qs output: every value is a list
    return {"msg": f"hello {name or 'there'} from the server"}


ROUTES = {"/api/hello/hi": _hi}
```

```js
// workbench/static/panes/hello.js
WB.registerPane('hello', {
  async mount(root) {
    const r = await WB.get('/api/hello/hi', {name: 'me'});
    root.textContent = r.msg;
  },
  unmount() {},
});
```

The `agent`, `joint`, `runs` and `todo` panes are good examples to read. A route gets the parsed query string (`parse_qs`, so each value is a list) and, for a POST, the JSON body as a second argument. It returns a dict, which the server sends as JSON. In the page, `WB.get(path, params)` and `WB.post(path, body)` call your routes. POSTs from the page carry an `X-Workbench` header, and the server rejects cross-site requests.

Before you call a UI change done, open it in a real browser, desktop and phone width.

## 8. Troubleshooting

- **"Not logged in" or an auth error on the first message:** run the CLI once in a terminal and sign in (section 2).
- **A pane shows as broken in Ops:** the server log is in `.workbench/logs/server.log`, and the error is shown on the pane.
- **The port is taken:** pass `--port 8381`, or set `ports.workbench` in `workbench/host.config.json`.
- **Push does not arrive on iOS:** install the page to the home screen, then allow notifications from the installed app.
