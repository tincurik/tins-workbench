# Security policy

## Reporting a vulnerability

Please report security problems privately, through GitHub's **Report a vulnerability** button on the Security tab of <https://github.com/tincurik/tins-workbench>. Do not open a public issue for them. Include the version (commit), what you did, what happened and, if you can, a minimal reproduction. You should get an answer within a week. Please give us 90 days, or until a fix ships, before you disclose publicly.

## Threat model

Tin's Workbench is a **single-user** tool. It runs on your own machine, as your own user, and drives coding agents that have your shell rights. Keep that model in mind when you read what it protects against.

**In scope**

- Another website in your browser reading from or writing to the Workbench API. Cross-site POSTs are refused by `Sec-Fetch-Site`, `Origin` and `X-Workbench` checks. Workspace HTML is served in a sandboxed, opaque-origin frame.
- Anyone on the network reaching the server. By default it binds `127.0.0.1` only. `--remote` requires a 190-bit token (compared in constant time) that becomes an HttpOnly, SameSite cookie. `--host` alone cannot widen the bind.
- Secrets leaving through Joint. Posts are secret-scanned before every push; your own `privacy.needles` are scanned too.
- Collaborator text steering your agents. Joint posts are framed as untrusted data, and upstream changes to code or settings are held until you `trust` them.
- Path traversal out of the workspace in the file routes, and secret files (`.remote-token`, keys, `.env`) being served.

**Out of scope, by design**

- What an agent does with the permissions you give it. An agent in `bypassPermissions` mode can run anything your user can. The default is `acceptEdits`.
- Prompt injection in general. Framing reduces it; nothing removes it.
- Other local users or malware on the same machine. Anything that runs as your user can already read your CLI logins.
- `--remote` over plain HTTP on an untrusted network. Use TLS (see `ONBOARDING.md`, section 5).

## Hardening checklist

- Keep the server on loopback unless you need the phone door, and use TLS when you do.
- Never pass `--remote-agent` without TLS on a network you control.
- Rotate `workbench/.remote-token` (delete it and restart) if a paired device is lost.
- Keep `workbench/host.config.json`, `.remote-token`, `.certs/` and `.workbench/` out of git. The shipped `.gitignore` does this.
- Add your name, email and other personal strings to `privacy.needles` before you join a Joint project.
