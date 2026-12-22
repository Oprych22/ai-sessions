-- Latest Claude Code hook event per session (Notification only; UserPromptSubmit deletes the row). at = epoch ms.
-- pushed: 1 once a ntfy push went out for this spell.
CREATE TABLE hook_events (
  session_id TEXT PRIMARY KEY,
  event TEXT NOT NULL,
  kind TEXT,
  message TEXT NOT NULL DEFAULT '',
  at INTEGER NOT NULL,
  pushed INTEGER NOT NULL DEFAULT 0
);
