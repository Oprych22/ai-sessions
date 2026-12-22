-- Cache of what was read from each transcript, keyed by session id. Re-read when size or mtime change.
CREATE TABLE transcripts (
  session_id TEXT PRIMARY KEY,
  path TEXT NOT NULL,
  size INTEGER NOT NULL,
  mtime REAL NOT NULL,
  interactive INTEGER NOT NULL DEFAULT 0,
  data TEXT NOT NULL            -- JSON: title, first_prompt, last_prompt, cwd, started, last_active, cost_usd, lines_added
);
-- Sessions the user has hidden from the board (the transcript itself is untouched).
CREATE TABLE hidden (
  session_id TEXT PRIMARY KEY,
  hidden_at TEXT NOT NULL
);
-- The tmux session each Claude session was last seen running in, so Resume reuses the name.
CREATE TABLE tmux_names (
  session_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  seen_at TEXT NOT NULL
);
