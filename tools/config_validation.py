# Allow any alphanumeric + underscore env key (e.g. db1, db2, my_prod)
ALLOWED_TYPES = {"sqlserver", "oracle", "postgresql"}

import re
_env_key_pattern = re.compile(r"^\w{1,30}$")


def _to_int(v, default=None):
    if v is None or v == "":
        return default
    try:
        return int(v)
    except Exception:
        return default


def normalize_payload(payload: dict) -> dict:
    payload = payload or {}
    return {
        "environment": str(payload.get("environment", "dev")).strip().lower(),
        "connection_type": str(payload.get("connection_type", "sqlserver")).strip().lower(),
        "host": str(payload.get("host", "")).strip(),
        "port": _to_int(payload.get("port"), 1433),
        "database_name": str(payload.get("database_name", "")).strip(),
        "username": str(payload.get("username", "")).strip(),
        "password": payload.get("password", None),
        "driver": str(payload.get("driver", "ODBC Driver 17 for SQL Server")).strip(),
        "change_reason": str(payload.get("change_reason", "")).strip(),
        "updated_by": str(payload.get("updated_by", "admin")).strip(),
    }


def validate_payload(payload: dict, require_password: bool = False, is_update: bool = False):
    p = normalize_payload(payload)
    errors = {}

    if not _env_key_pattern.match(p["environment"]):
        errors["environment"] = "environment must be 1-30 chars (letters, digits, underscore)"

    if p["connection_type"] not in ALLOWED_TYPES:
        errors["connection_type"] = "connection_type must be sqlserver/oracle/postgresql"

    if not p["host"]:
        errors["host"] = "host is required"

    if p["port"] is None or p["port"] < 1 or p["port"] > 65535:
        errors["port"] = "port must be between 1 and 65535"

    if not p["database_name"]:
        errors["database_name"] = "database_name is required"

    if not p["username"]:
        # trusted connection (Windows auth) — username is optional
        pass

    if require_password and not p.get("password"):
        errors["password"] = "password is required"

    if is_update and p["environment"] == "prod" and not p["change_reason"]:
        errors["change_reason"] = "change_reason is required for prod"

    return p, errors
