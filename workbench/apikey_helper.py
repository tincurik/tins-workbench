"""settings.apiKeyHelper for a Claude process on the owner's API credits (panes/apibilling.py, 23-10-2026): prints the key
from the file named by argv[1], for the CLI only. The key is then never in the process's environment, so a Bash child
cannot see it, and the permission mode stays as asked (CLAUDE_CODE_SUBPROCESS_ENV_SCRUB, the earlier way to keep the key
out of Bash, forces it to default). Never run by hand: its output is the key; agent_guard refuses a command naming it."""
import sys
from pathlib import Path

if __name__ == "__main__":
    try:
        k = Path(sys.argv[1]).read_text(encoding="utf-8").strip()
    except (IndexError, OSError):
        k = ""
    if not k.startswith("sk-ant-"):
        sys.exit(1)
    sys.stdout.write(k + "\n")
