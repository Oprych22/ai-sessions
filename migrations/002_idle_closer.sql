-- Sessions the user wants left running however long they idle.
CREATE TABLE kept (
  session_id TEXT PRIMARY KEY,
  kept_at TEXT NOT NULL
);
-- Every window the idle closer shut, so the board can say so on the ended row.
CREATE TABLE auto_closed (
  session_id TEXT PRIMARY KEY,
  closed_at TEXT NOT NULL,
  window TEXT NOT NULL,
  idle_minutes INTEGER NOT NULL
);
