"""Standalone stub: no guest quota shares."""
DEFAULT_WEEK_PCT = 0.0


def view(gid, now=None, guests_store=None):
    return {}


def quota_rows(viewer=None, guests_store=None, now=None):
    return []


def peer_uid(conn):
    return None


def who(uid, guests_store=None, own_uid=None, unix_uid=None):
    return None
