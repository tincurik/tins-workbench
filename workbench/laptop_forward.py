"""Standalone stub: forwarding `delegate.py` from a second machine is not part of the standalone Workbench."""
import sys


def run(argv):
    print("delegate: WB_ON_LAPTOP forwarding is not available in the standalone Workbench; unset WB_ON_LAPTOP", file=sys.stderr)
    return 2
