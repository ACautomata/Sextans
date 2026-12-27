"""Authoritative data-reference format shared with the web adapter.

The reference is ``<kind>:<record_id>``; the same format and limits live in
``apps/web/src/generative-ui/free-view/data.ts`` and are published in the
generated whitelist. Kinds name authoritative records of the current research
task: successful query (tool call) records, artifacts, and the task-scoped hot
note, team board, memory indexes, activity timeline, review records and
validation report (which use the task/session id as record id).
"""

from __future__ import annotations

import re

DATA_REFERENCE_KINDS = (
    "query_record",
    "artifact",
    "hot_note",
    "team_board",
    "memory_index",
    "activity_timeline",
    "review_record",
    "validation_report",
)
DATA_REFERENCE_MAX_CHARS = 256
DATA_REFERENCE_MAX_ID_CHARS = 200
DATA_REFERENCE_MAX_ITEMS = 8
RECORD_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
