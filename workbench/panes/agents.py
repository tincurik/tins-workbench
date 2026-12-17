"""Agents — the live-sessions tab of Ops. The routes live in panes/ops.py;
this stub only registers the sub-pane so WB.subpane('agents') can mount it."""
PANE = {"id": "agents", "hideFromNav": True, "title": "Agents", "order": 92, "scope": "workspace",
        "hint": "Live agents — running, idle, cost"}
ROUTES = {}
