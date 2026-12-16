"""Persistent Runtime V2 format and projection versions.

Changing a fact schema requires an explicit compatibility decision in
``RuntimeEvent.from_dict``.  Projection/index versions may be bumped whenever
their derived representation changes; stale caches will then rebuild from the
event log.
"""

EVENT_SCHEMA_VERSION = 1
# 11: history_ops keep only scalar summaries for model rewrites, and
# model_prefix_compacted replays keep_head/keep_tail deltas.
PROJECTOR_VERSION = 11
# 9: keep recovery run IDs and visible answer boundaries for turn alignment.
UI_PROJECTION_INDEX_VERSION = 9
# 4: normalize stale source-session process_group_id/turn_id on legacy branches.
UI_ROW_PROJECTION_VERSION = 4
EXECUTION_RECOVERY_VERSION = 1
SEQ_OFFSET_INDEX_VERSION = 2
