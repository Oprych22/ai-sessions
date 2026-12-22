-- Incremental token/turn/tool counts per transcript. offset = bytes already read (jsonl is append-only);
-- data = JSON state (see usage.py). Re-read from 0 when the file shrinks or USAGE_VERSION changes.
CREATE TABLE usage (
  session_id TEXT PRIMARY KEY,
  path TEXT NOT NULL,
  offset INTEGER NOT NULL DEFAULT 0,
  size INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL,
  data TEXT NOT NULL
);
