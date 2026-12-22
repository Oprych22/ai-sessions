-- Folders where a Gemini or Local window has been seen, so the board can ask OpenCode for that folder's sessions.
CREATE TABLE other_folders (
  provider TEXT NOT NULL,
  cwd TEXT NOT NULL,
  seen_at TEXT NOT NULL,
  PRIMARY KEY (provider, cwd)
);
