import os
import threading
from dotenv import load_dotenv

# Load .env from project root
_env_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), '.env')
load_dotenv(_env_path)

from tools.config_store import get_active_config, init_store

_lock = threading.Lock()
_cache = {}

# Shared file for active database - all workers read from this instead of os.environ
ACTIVE_DB_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "active_db.txt")


def get_active_db_from_file():
    """Read the currently active database from shared file.
    Falls back to os.environ for initial startup before any switch."""
    try:
        with open(ACTIVE_DB_FILE, "r") as f:
            return f.read().strip()
    except FileNotFoundError:
        return os.getenv("DEFAULT_ACTIVE_ENV", "db1")


def _save_active_db_to_file(env: str):
    """Write the active database to shared file so all workers see it."""
    os.makedirs(os.path.dirname(ACTIVE_DB_FILE), exist_ok=True)
    with open(ACTIVE_DB_FILE, "w") as f:
        f.write(env)


def _load_env_config(env_key: str) -> dict:
    """Load config from .env DB1_* or DB2_* variables."""
    # Extract number: db1 -> 1, db2 -> 2
    num = env_key.lower().replace("db", "")  # "db1" -> "1"
    prefix = f"DB{num}_"  # "DB1_"

    return {
        "environment":    env_key,
        "connection_type": "sqlserver",
        "host":           os.getenv(f"{prefix}SERVER",   ""),
        "port":           os.getenv(f"{prefix}PORT",    "") or "dynamic",
        "database_name":  os.getenv(f"{prefix}NAME",    ""),
        "username":       os.getenv(f"{prefix}USERNAME", ""),
        "password":       os.getenv(f"{prefix}PASSWORD", ""),
        "driver":         os.getenv("DB_DRIVER", "ODBC Driver 17 for SQL Server"),
        "trusted":        os.getenv(f"{prefix}TRUSTED",  "no"),
    }


def get_effective_config(environment: str = None):
    # Always read from shared file to get the current active database
    # This ensures all workers see the same database after a switch
    env = (environment or get_active_db_from_file()).lower()
    with _lock:
        if env in _cache:
            return _cache[env]

    # Try config store first
    init_store()
    cfg = get_active_config(env)
    if not cfg:
        # Fall back to .env config
        cfg = _load_env_config(env)

    with _lock:
        _cache[env] = cfg
    return cfg


def refresh_effective_config(environment: str = None):
    # Read from file to get current active database
    env = (environment or get_active_db_from_file()).lower()
    with _lock:
        _cache.pop(env, None)
    return get_effective_config(env)


def set_active_db(env: str):
    """Set the active database in both the shared file and os.environ."""
    os.environ["DEFAULT_ACTIVE_ENV"] = env
    _save_active_db_to_file(env)
    # Clear cache for all envs to ensure fresh config
    with _lock:
        _cache.clear()
    # Also close the connection pool so new connections use the new DB
    from tools.db_pool import close_all_pools, recreate_pool
    close_all_pools()
    recreate_pool()


def build_connection_string(cfg: dict) -> str:
    ctype = (cfg.get("connection_type") or "sqlserver").lower()
    if ctype not in {"sqlserver", "oracle", "postgresql"}:
        raise ValueError(f"unsupported connection_type: {ctype}")

    if ctype != "sqlserver":
        raise ValueError(f"connection_type '{ctype}' is configured but this agent currently uses pyodbc SQL Server flows")

    trusted = str(cfg.get("trusted", "no")).lower() == "yes"
    # Also treat empty username as trusted connection (shared-memory)
    if not cfg.get("username") and not cfg.get("password"):
        trusted = True
    driver = cfg.get("driver") or "ODBC Driver 17 for SQL Server"
    host = cfg.get("host", "")
    db = cfg.get("database_name")

    # ── Named Instance or regular host ─────────────────────────────────────
    # Named instance: host contains \  → use as-is, no port suffix (shared memory)
    # Dynamic port: port == "dynamic" → use as-is
    # Explicit port: port is a number → append ,port
    port = cfg.get("port", "")
    if "\\" in host:
        # Named instance — shared memory, no TCP port
        server_part = host
    elif port and str(port) not in ("dynamic", ""):
        server_part = f"{host},{port}"
    else:
        server_part = host

    if trusted:
        return f"DRIVER={{{driver}}};SERVER={server_part};DATABASE={db};Trusted_Connection=yes;"

    user = cfg.get("username", "")
    pwd = cfg.get("password", "")
    return f"DRIVER={{{driver}}};SERVER={server_part};DATABASE={db};UID={user};PWD={pwd};"
