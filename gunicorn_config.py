"""
Gunicorn Production Configuration
===================================
Usage: gunicorn -c gunicorn_config.py app:app

Workers: 2 + 1 per CPU core (recommended: 2-4 for local dev DB)
Timeout: 120s (long enough for snapshot collection + AI analysis)
Pre-fork: bind before spawning workers to inherit pool init

Windows: gunicorn requires WSL or a Unix-like OS. On Windows, start.bat
         automatically falls back to dev mode (Flask built-in server).
         For production on Windows, use: waitress-serve --port 5000 app:app
         (pip install waitress) as a gunicorn substitute.
"""

import multiprocessing
import os
import sys

_IS_WINDOWS = sys.platform.startswith("win")

# ── Server socket ───────────────────────────────────────────────────────────
bind      = os.getenv("GUNICORN_BIND", "127.0.0.1:5000")
backlog   = 2048

# ── Worker processes ───────────────────────────────────────────────────────
# 'sync' is simplest. For I/O-bound work with pyodbc, sync is fine.
# Increase workers if CPU allows — avoid > 4 for local SQL Server.
workers     = int(os.getenv("GUNICORN_WORKERS", "2"))
worker_class = "sync"
worker_connections = 1000
timeout      = int(os.getenv("GUNICORN_TIMEOUT", "120"))
keepalive    = 5

# ── Logging ─────────────────────────────────────────────────────────────────
accesslog      = "logs/gunicorn_access.log"
errorlog       = "logs/gunicorn_error.log"
loglevel       = os.getenv("GUNICORN_LOG_LEVEL", "info")
access_log_format = '%(h)s %(l)s %(u)s %(t)s "%(r)s" %(s)s %(b)s "%(f)s" "%(a)s" %(D)sμs'

# ── Process naming ─────────────────────────────────────────────────────────
proc_name = "dba_agent"

# ── Pre-fork hook: create logs dir so rotation handler has somewhere to write ──
def on_starting(server):
    os.makedirs("logs", exist_ok=True)

# ── Post-fork hook: close parent DB pools in workers (each worker has its own) ─
def post_fork(server, worker):
    from tools.db_pool import close_all_pools
    close_all_pools()

# ── Graceful timeout (give workers time to finish requests before SIGKILL) ──
graceful_timeout = 30

# ── Security ────────────────────────────────────────────────────────────────
limit_request_line    = 4094
limit_request_fields  = 100
limit_request_field_size = 8190

# ── Preloading (share app state across workers via copy-on-write) ───────────
# Enable if snapshot data should be shared. Can cause issues with DB connections.
# preload_app = True  # disabled by default — each worker manages its own pool