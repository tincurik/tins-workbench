"""Ask the owner for a ruling without stopping (The owner, 2026-10-07). The code is panes/letters.py.

    python workbench/letters.py ask --from "<who>" --text "<one question, max 140 chars>" \
        [--link <rel path or URL>] [--default "<what I do if no answer>"] [--needs-tin --why "<money|history rewrite|personal data>"]
    python workbench/letters.py list [--state open|decided|answered|dismissed|all] [--from <who>]
    python workbench/letters.py answers [--from <who>] [--keep]   answers not yet taken; marks them taken
    python workbench/letters.py wait <id> [--timeout 540]           interactive panes only
    python workbench/letters.py decide <id> --text "<what and why>" blocked, no answer: your own call
    python workbench/letters.py simplify-open                       rewrite the open long letters
    python workbench/letters.py acted <id>...                       you carried out the owner's answer (`answers` only prints it)
    python workbench/letters.py answer <id> "<text>" | dismiss <id>

QUIET HOURS ("why am i getting a letter if u know im sleeping"; 25-10: "my quiet hours arent 11-8 they are
from when i say im going to bed to when i say im awake"). Quiet hours are the owner's sleep state (tools/sleep.py bed|awake), not a
clock window. `ask` while he is asleep posts nothing for him: it records your --default as a decision (state decided, as
`decide` writes it) and tells you to carry on. Only --needs-tin --why <money|history rewrite|personal data> still posts,
held out of his inbox until he says he is awake.

A letter is one short question (text <= 140 chars, default <= 100, one sentence); detail goes in --link.
A longer or complex one is rewritten short and plain (Haiku; first sentence if that fails), the original kept in its file,
never refused (`simplify-open` does the same for letters already open). Non-interactive agents post and go on with their default; they never wait. Waiting is never
forever: an agent blocked by an unanswered letter decides and records it with `decide`; the
letter stays in the owner's list marked decided, and his later reply still reaches the agent.
A reply reaches a Workbench pane through the completion outbox; anything else reads `answers`.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from panes import letters  # noqa: E402

if __name__ == "__main__":
    sys.exit(letters.main())
