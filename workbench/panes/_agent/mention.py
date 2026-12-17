"""Does a reply address the owner? One place for the rule, with no imports, so panes/push.py can use it without loading the whole
agent session (bughunt Q3-29, 01-11: the lazy session import from push was circular when only panes.push was loaded).

An automatic turn pings the owner only when the reply writes @user (The owner, 2026-10-09). Code is quoted, not addressed: a fenced block
(an unclosed fence runs to the end) and inline code drop out first (27-10 c1ae6dd53 inline; bughunt Q2-12 fenced).
"""
import re



def _owner_name():
    """The host config owner_name's first word (default the owner): who `@<owner>` and `QUESTION FOR <owner>:` address."""
    try:
        import core
        import host_config
        return re.sub(r"[^\w-]", "", (host_config.owner(core.HOST).split() or [""])[0]) or "The owner"
    except Exception:                          # noqa: BLE001 - a bare import (push, tests) keeps the owner
        return "The owner"


OWNER_NAME = _owner_name()
OWNER_WORDS = sorted({"OWNER_KEY", "USER", OWNER_NAME.upper()})
HEED_RE = re.compile(rf"(?<![\w@])@(?:tin|{re.escape(OWNER_NAME)})\b", re.I)


def for_owner(text):
    """An agent rule written to the owner, addressed to this host's owner instead (host config owner_name)."""
    return text if OWNER_NAME == "The owner" else text.replace("OWNER_KEY", OWNER_NAME.upper()).replace("The owner", OWNER_NAME)
OWNER = "|".join(map(re.escape, OWNER_WORDS))


def is_owner(word):
    return str(word or "").upper() in OWNER_WORDS
CODE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[^\n]*\n.*?(?:^ {0,3}\1[^\n]*$|\Z)|`[^`\n]*`", re.M | re.S)


def strip_code(text):
    return CODE_RE.sub("", str(text or ""))


def mentions_owner(text, heed=HEED_RE):
    """Does this reply address the owner (@user outside code)?"""
    return bool(heed.search(strip_code(text)))


ASK_RE = re.compile(rf"QUESTION FOR (?:{OWNER})\b|awaiting (?:your |his )?sign-?off", re.I)
QUESTION_RE = re.compile(rf"\bQUESTION FOR (?:{OWNER})\s*:", re.I)


def wakes_owner(text, heed=HEED_RE):
    """Does this reply explicitly address the owner (@user or QUESTION FOR USER: outside code)?"""
    plain = strip_code(text)
    return bool(heed.search(plain) or QUESTION_RE.search(plain))


def asks_owner(text):
    """Does this reply wait on him? What the bell's Asks mode rings for (B4, 03-11): @user, a marked question, a sign-off
    waiting, or a last line that is a question. Code is quoted here too."""
    plain = strip_code(text).strip()
    if not plain:
        return False
    return mentions_owner(plain) or bool(ASK_RE.search(plain)) or plain.splitlines()[-1].rstrip(" *_").endswith("?")
