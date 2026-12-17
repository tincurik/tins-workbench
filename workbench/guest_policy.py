"""Standalone stub: with no guest door there is no guest to filter for, so every request is the owner's own."""


def pane_access(who, key, create=False):
    return "drive"


def personal(who, key):
    return False


def filter_response(who, path, query, obj):
    return obj


def filter_stream_frame(who, key, name, obj):
    return obj


def still_allowed(h, every=10.0):
    return True


def file_problem(who, p):
    return None


def hand(gid, rel):
    return None


def hand_copy(gid, name):
    return None


def handed_to(gid, rel, store=None):
    return False
