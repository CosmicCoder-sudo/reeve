"""Kanban board: multi-worker task execution.

The owner's agent (or the owner) files cards; the `reeve schedule`
daemon dispatches ready cards to parallel worker processes (`reeve
worker --task …`), each running one unattended agent turn. Workers
report back through their own tools (complete/block/heartbeat) with a
CAS on the current run — a stale worker cannot close a card it no
longer owns. Board lives in SQLite next to the main database.
"""

from reeve.kanban.store import BoardError, KanbanStore

__all__ = ["BoardError", "KanbanStore"]
