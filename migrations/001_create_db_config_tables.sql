CREATE TABLE IF NOT EXISTS app_db_config_versions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  environment TEXT NOT NULL,
  connection_type TEXT NOT NULL,
  host TEXT NOT NULL,
  port INTEGER NOT NULL,
  database_name TEXT NOT NULL,
  username TEXT NOT NULL,
  password_encrypted TEXT NOT NULL,
  driver TEXT,
  is_active INTEGER NOT NULL DEFAULT 0,
  version_no INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  created_by TEXT,
  change_reason TEXT
);

CREATE TABLE IF NOT EXISTS app_db_config_audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  environment TEXT,
  action TEXT,
  config_version_id INTEGER,
  status TEXT,
  message TEXT,
  created_at TEXT NOT NULL,
  created_by TEXT
);
