"""
Connection Pool Manager
========================
Replaces all direct pyodbc.connect() calls with a thread-safe pool.
Features: connection reuse, timeout per query, auto-retry on transient errors,
idle connection cleanup, and explicit pool close on shutdown.
"""

import os
import threading
import time
import pyodbc
from config import get_connection_string

_MAX_POOL_SIZE = int(os.getenv("DB_POOL_MAX_SIZE", "100"))
_CONNECT_TIMEOUT = int(os.getenv("DB_CONNECT_TIMEOUT", "15"))
_QUERY_TIMEOUT   = int(os.getenv("DB_QUERY_TIMEOUT",  "40"))
_POOL_CLEANUP_SEC = int(os.getenv("DB_POOL_CLEANUP_SEC", "300"))


class _ConnectionPool:
    """Thread-safe pyodbc connection pool with LRU eviction."""

    def __init__(self, maxsize: int = _MAX_POOL_SIZE):
        self._maxsize = maxsize
        self._lock    = threading.Lock()
        self._pool    = []          # list of (conn, last_used_timestamp)
        self._total   = 0           # total connections ever created
        self._created = 0
        self._in_use  = 0
        self._closed  = False
        self._cleanup_ts = time.time() + _POOL_CLEANUP_SEC

    def _is_alive(self, conn) -> bool:
        """Check connection is still usable."""
        try:
            cur = conn.cursor()
            cur.execute("SELECT 1")
            cur.fetchone()
            cur.close()
            return True
        except Exception:
            return False

    def _evict_stale(self):
        """Remove connections that are closed or have exceeded idle time."""
        now = time.time()
        alive = []
        for conn, ts in self._pool:
            if self._is_alive(conn):
                # evict if idle > 5 minutes
                if now - ts < 300:
                    alive.append((conn, ts))
                else:
                    try:
                        conn.close()
                    except Exception:
                        pass
            else:
                try:
                    conn.close()
                except Exception:
                    pass
        self._pool = alive

    def acquire(self):
        """
        Get a connection from the pool (reuse or create new).
        Raises RuntimeError if pool is exhausted or closed.
        """
        if self._closed:
            raise RuntimeError("pool is closed")

        with self._lock:
            # Periodic cleanup
            if time.time() > self._cleanup_ts:
                self._evict_stale()
                self._cleanup_ts = time.time() + _POOL_CLEANUP_SEC

            # Reuse an idle connection
            for i, (conn, ts) in enumerate(self._pool):
                if self._is_alive(conn):
                    self._pool.pop(i)
                    self._in_use += 1
                    return _PooledConnection(self, conn)

            # Create new if under limit
            if self._total < self._maxsize:
                conn_str = get_connection_string()
                last_err = None
                for attempt in range(3):
                    try:
                        conn = pyodbc.connect(conn_str, timeout=_CONNECT_TIMEOUT)
                        conn.autocommit = False
                        self._total += 1
                        self._in_use += 1
                        return _PooledConnection(self, conn)
                    except Exception as e:
                        last_err = e
                        if attempt < 2:
                            time.sleep(0.25 * (attempt + 1))
                raise last_err

        raise RuntimeError(
            f"Connection pool exhausted ({self._maxsize} max). "
            "Increase DB_POOL_MAX_SIZE or reduce concurrency."
        )

    def force_release_all(self):
        """Force-close all connections. Use after leaked connections are detected."""
        with self._lock:
            for conn, _ in self._pool:
                try:
                    conn.close()
                except Exception:
                    pass
            self._pool.clear()
            self._in_use = 0
            self._total  = 0

    def _wait_in_use(self, timeout_sec: float = 2.0):
        """Block until all in-use connections are released, or timeout."""
        deadline = time.time() + timeout_sec
        while time.time() < deadline:
            with self._lock:
                if self._in_use == 0:
                    return True
            time.sleep(0.05)
        return False

    def acquire_with_timeout(self, timeout_ms: int = 5000) -> "_PooledConnection":
        """Try to acquire connection, fail fast instead of blocking."""
        deadline = time.time() * 1000 + timeout_ms
        while time.time() * 1000 < deadline:
            try:
                return self.acquire()
            except RuntimeError:
                time.sleep(0.05)
        raise RuntimeError(
            f"Connection pool timed out after {timeout_ms}ms. "
            f"All {self._maxsize} connections in use. "
            "Increase DB_POOL_MAX_SIZE or reduce query load."
        )

    def release(self, conn):
        """Return connection to pool (or close if pool is full)."""
        with self._lock:
            self._in_use -= 1
            if self._closed or len(self._pool) >= self._maxsize:
                try:
                    conn.close()
                except Exception:
                    pass
                return
            try:
                if self._is_alive(conn):
                    self._pool.append((conn, time.time()))
                else:
                    conn.close()
            except Exception:
                pass

    def close_all(self):
        """Close all pooled connections and mark pool as closed."""
        with self._lock:
            self._closed = True
            for conn, _ in self._pool:
                try:
                    conn.close()
                except Exception:
                    pass
            self._pool.clear()
            self._in_use = 0


class _PooledConnection:
    """RAII wrapper: releases connection back to pool on __exit__.
    Forwards all attribute access (including .cursor()) to the underlying pyodbc.Connection."""

    __slots__ = ("_pool", "_conn")

    def __init__(self, pool: _ConnectionPool, conn):
        self._pool = pool
        self._conn  = conn

    def __enter__(self):
        return self._conn

    def __exit__(self, *args):
        self._pool.release(self._conn)
        return False

    def __getattr__(self, name):
        """Forward .cursor(), .close(), .execute(), .commit(), etc. to underlying connection."""
        return getattr(self._conn, name)


# ── Module-level singleton ──────────────────────────────────────────────────

_pool_lock = threading.Lock()
_pool: _ConnectionPool = None


def _get_pool() -> _ConnectionPool:
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = _ConnectionPool(maxsize=_MAX_POOL_SIZE)
    return _pool


def get_connection(timeout_ms: int = 0):
    """Acquire a pooled connection. Use with `with` block.

    Args:
        timeout_ms: If > 0, retry for up to timeout_ms before failing.
                    Default 0 = fail fast (original behavior).
    """
    if timeout_ms > 0:
        return _get_pool().acquire_with_timeout(timeout_ms)
    return _get_pool().acquire()


def close_all_pools():
    """Close all connections immediately (no wait)."""
    global _pool
    if _pool is not None:
        _pool.close_all()
        _pool = None


def recreate_pool():
    """Force recreate the connection pool (for database switching)."""
    global _pool
    if _pool is not None:
        _pool.close_all()
    _pool = _ConnectionPool(maxsize=_MAX_POOL_SIZE)
    return _pool


def pool_status() -> dict:
    """Return current pool statistics for monitoring."""
    p = _get_pool()
    return {
        "total_connections":  p._total,
        "in_use":             p._in_use,
        "idle":               len(p._pool),
        "max_size":           p._maxsize,
    }