"""
DBA Agent Configuration
"""
import os
from dotenv import load_dotenv
load_dotenv()

# SQLite config store
DB_PATH = os.getenv("DB_CONFIG_STORE_FILE", "data/config_store.db")

# ─── Database ─────────────────────────────────────────────────────────────────
#DB_CONFIG = {
#    "server":   os.getenv("DB_SERVER",   r"hydro-i\MSSQLSERVER01"),
#    "database": os.getenv("DB_NAME",     "ecommerce_db"),
#    "username": os.getenv("DB_USERNAME", ""),
#    "password": os.getenv("DB_PASSWORD", ""),
#    "driver":   os.getenv("DB_DRIVER",   "ODBC Driver 17 for SQL Server"),
#    "trusted":  os.getenv("DB_TRUSTED",  "yes"),
#}

DB_CONFIG = {
    "server":   os.getenv("DB_SERVER",   r"172.16.17.21"),
    "database": os.getenv("DB_NAME",     "DAKAHLIA"),
    "username": os.getenv("DB_USERNAME", "ReadOnlyUser"),
    "password": os.getenv("DB_PASSWORD", "ReadOnlyUser"),
    "driver":   os.getenv("DB_DRIVER",   "ODBC Driver 17 for SQL Server"),
    "trusted":  os.getenv("DB_TRUSTED",  "yes"),
}


def get_connection_string() -> str:
    try:
        from tools.runtime_db_config import get_effective_config, build_connection_string, get_active_db_from_file
        env = get_active_db_from_file()  # Read from shared file, not os.environ
        cfg = get_effective_config(env)
        return build_connection_string(cfg)
    except Exception:
        if DB_CONFIG["trusted"].lower() == "yes":
            return (
                f"DRIVER={{{DB_CONFIG['driver']}}};"
                f"SERVER={DB_CONFIG['server']};"
                f"DATABASE={DB_CONFIG['database']};"
                f"Trusted_Connection=yes;"
            )
        return (
            f"DRIVER={{{DB_CONFIG['driver']}}};"
            f"SERVER={DB_CONFIG['server']};"
            f"DATABASE={DB_CONFIG['database']};"
            f"UID={DB_CONFIG['username']};"
            f"PWD={DB_CONFIG['password']};"
        )

# ─── Ollama — موديل واحد بس ──────────────────────────────────────────────────
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")
OLLAMA_URL      = f"{OLLAMA_BASE_URL}/api/generate"
OLLAMA_CHAT_URL = f"{OLLAMA_BASE_URL}/api/chat"
OLLAMA_TAGS_URL = f"{OLLAMA_BASE_URL}/api/tags"

OLLAMA_MODEL   = os.getenv("OLLAMA_MODEL", "dba_agent:latest")   # الوحيد
OLLAMA_TIMEOUT = int(os.getenv("OLLAMA_TIMEOUT", "180"))

# ─── Agent ────────────────────────────────────────────────────────────────────
AGENT_MODE                = os.getenv("AGENT_MODE",        "suggest")
SLOW_QUERY_THRESHOLD_MS   = int(os.getenv("SLOW_QUERY_MS",     "1000"))
SNAPSHOT_INTERVAL_SECONDS = int(os.getenv("SNAPSHOT_INTERVAL", "300"))
MEMORY_FILE               = os.getenv("MEMORY_FILE",   "data/memory.json")
SNAPSHOT_FILE             = os.getenv("SNAPSHOT_FILE", "data/snapshot.json")

THRESHOLDS = {
    "cpu_percent":       int(os.getenv("THRESHOLD_CPU",   "80")),
    "memory_percent":    int(os.getenv("THRESHOLD_MEM",   "85")),
    "blocking_sessions": int(os.getenv("THRESHOLD_BLOCK", "1")),
    "deadlocks_per_hr":  int(os.getenv("THRESHOLD_DEAD",  "5")),
    "disk_free_percent": int(os.getenv("THRESHOLD_DISK",  "15")),
}

# ── Pool settings (passed through to tools.db_pool) ────────────────────────
DB_POOL_MAX_SIZE       = int(os.getenv("DB_POOL_MAX_SIZE",       "10"))
DB_CONNECT_TIMEOUT     = int(os.getenv("DB_CONNECT_TIMEOUT",     "10"))
DB_QUERY_TIMEOUT       = int(os.getenv("DB_QUERY_TIMEOUT",       "30"))
DB_POOL_CLEANUP_SEC    = int(os.getenv("DB_POOL_CLEANUP_SEC",    "300"))
SNAPSHOT_PARALLEL_QUERIES = int(os.getenv("SNAPSHOT_PARALLEL_QUERIES", "4"))

# ── Logging settings ───────────────────────────────────────────────────────
LOG_LEVEL   = os.getenv("LOG_LEVEL",   "INFO").upper()
LOG_DIR     = os.getenv("LOG_DIR",     "logs")
LOG_MAX_DAYS = int(os.getenv("LOG_MAX_DAYS", "7"))
LOG_MAX_BYTES = int(os.getenv("LOG_MAX_BYTES", str(10 * 1024 * 1024)))

# ── Rate limiting ──────────────────────────────────────────────────────────
RATE_LIMIT_ENABLED    = os.getenv("RATE_LIMIT_ENABLED", "true").lower() == "true"
RATE_LIMIT_REQUESTS   = int(os.getenv("RATE_LIMIT_REQUESTS",   "60"))
RATE_LIMIT_WINDOW_SEC = int(os.getenv("RATE_LIMIT_WINDOW_SEC", "60"))

# ── Webhook alerts ─────────────────────────────────────────────────────────
WEBHOOK_URL             = os.getenv("WEBHOOK_URL", "").strip()
ALERT_BLOCKING_WAIT_SEC = float(os.getenv("ALERT_BLOCKING_WAIT_SEC", "30"))
ALERT_DEADLOCK_MIN       = int(os.getenv("ALERT_DEADLOCK_COUNT",      "1"))
ALERT_HEALTH_MIN         = int(os.getenv("ALERT_HEALTH_SCORE_MIN",     "50"))
ALERT_COOLDOWN_SEC       = int(os.getenv("ALERT_COOLDOWN_SEC",         "300"))
WEBHOOK_TIMEOUT_SEC     = int(os.getenv("WEBHOOK_TIMEOUT_SEC",         "10"))

# ── SQLite backup ───────────────────────────────────────────────────────────
DB_CONFIG_BACKUP_DIR     = os.getenv("DB_CONFIG_BACKUP_DIR",     "data/backups")
DB_CONFIG_BACKUP_KEEP   = int(os.getenv("DB_CONFIG_BACKUP_KEEP",   "10"))
DB_CONFIG_BACKUP_MAX_AGE_DAYS = int(os.getenv("DB_CONFIG_BACKUP_MAX_AGE_DAYS", "30"))

# ── Database Switcher ──────────────────────────────────────────────────────
# Map of database key → display name (actual database name)
# The key here matches the actual database name in .env
DATABASE_SWITCHER = {
    "ecommerce_db": "🗄️ ecommerce_db",
    "DAKAHLIA":     "🗄️ DAKAHLIA",
}

# Map database name → environment key (db1 or db2)
DB_NAME_TO_ENV = {
    "ecommerce_db": "db1",
    "DAKAHLIA":     "db2",
}
