# 🧠 DBA Agent — Complete Documentation

> **Arabic first, English second. Native Arabic DBA looking for production-grade SQL Server automation.**

---

## Table of Contents

1. [What is DBA Agent?](#what-is-dba-agent)
2. [System Architecture](#system-architecture)
3. [Theoretical Foundation](#theoretical-foundation)
4. [How Each Feature Works](#how-each-feature-works)
5. [API Reference](#api-reference)
6. [Deployment](#deployment)
7. [Why These Decisions](#why-these-decisions)
8. [File Reference](#file-reference)

---

## What is DBA Agent?

DBA Agent هو نظام مراقبة وإدارة ذكي لقاعدة البيانات SQL Server. مش بس بيشوف — **بيفهم وبيتعلم**.

الفرق بينه وبين أي مراقبة تقليدية:
- **Traditional monitoring:** بتعرض الأرقام بس — "CPU 80%"
- **DBA Agent:** بيفهم السبب — "CPU 80% بسبب query واحد بيشتغل كل 5 ثواني وأنا متأكد إنه ممكن يتحسن"

### المشكلة اللي بيحلها

```
DBA manual workflow:
1. Alert fires → "blocking detected"
2. DBA wakes up at 3 AM
3. Opens SSMS, runs sp_who2
4. Finds blocking session
5. Kills it manually
6. No memory of what caused it
7. Same problem happens next week

DBA Agent workflow:
1. Background thread detects blocking
2. Alerts webhook with full context
3. Auto-analyzes root cause
4. Suggests fix (or applies if AUTO mode)
5. Saves incident to memory
6. Prevents recurrence
```

---

## System Architecture

```
┌─────────────────────────────────────────────────────┐
│                    Flask API Server                  │
│                     (port 5000)                     │
│                                                     │
│  ┌─────────────┐  ┌─────────────┐  ┌────────────┐ │
│  │ HTTP Routes │  │Background  │  │ Auth/Rate  │ │
│  │ (85 routes) │  │Thread      │  │ Middleware  │ │
│  └─────────────┘  └─────────────┘  └────────────┘ │
│         │                │                 │       │
│  ┌──────────────────────────────────────────────┐ │
│  │              Agent Core (AI Brain)           │ │
│  │         Claude API → Analysis → Suggestions   │ │
│  └──────────────────────────────────────────────┘ │
└──────────────┬──────────────────────┬──────────────┘
               │                      │
     ┌─────────▼──────────┐  ┌────────▼──────────┐
     │  SQL Server       │  │  SQLite           │
     │  (pyodbc)         │  │  config_store.db  │
     │  Connection Pool  │  │  snapshots.db     │
     │  127.0.0.1:1433   │  │  data/            │
     └────────────────────┘  └──────────────────┘
               │
     ┌─────────▼──────────┐
     │  Dashboard       │
     │  (Static HTML)   │
     │  127.0.0.1:5000   │
     └──────────────────┘
```

### Component Flow

```
User Action (Browser)
       │
       ▼
HTTP Request ──► @require_auth ──► @rate_limit ──► Route Handler
                                           │            │
                                    ┌──────▼──────────┴───┐
                                    │  Tool Function      │
                                    │  (e.g. check_instance)│
                                    └──────────┬───────────┘
                                              │
                                    ┌─────────▼──────────┐
                                    │  get_connection() │
                                    │  (from db_pool)   │
                                    └──────────┬─────────┘
                                              │
                              ┌───────────────┼───────────────┐
                              │               │               │
                        ┌─────▼────┐    ┌──────▼─────┐  ┌────▼────┐
                        │SQL Server│    │  SQLite    │  │ Webhook │
                        │ (pyodbc) │    │ (backup)   │  │ (alert) │
                        └──────────┘    └───────────┘  └─────────┘
```

### File Tree

```
dba-agent/
├── app.py                      ← Flask server + all route handlers (85 routes)
├── agent_core.py               ← AI brain (Claude API integration)
├── config.py                   ← Environment variables + DB config
├── gunicorn_config.py          ← Production WSGI config (waitress-compatible)
│
├── tools/                      ← Core monitoring + analysis tools
│   ├── db_pool.py              ← Thread-safe connection pool (pyodbc)
│   ├── logger_config.py        ← JSON structured logging to stdout + file
│   ├── auth_middleware.py      ← X-Admin-Token auth decorator
│   ├── rate_limiter.py         ← Sliding-window per-IP rate limiter
│   ├── backup_manager.py       ← SQLite online backup before writes
│   ├── alert_dispatcher.py     ← Webhook alerts on critical events
│   ├── health_endpoints.py     ← /health, /ready, /ready/detailed
│   ├── extended_monitor.py      ← 10 advanced DMV queries
│   │
│   ├── monitor.py             ← Core snapshot collection
│   ├── security_monitor.py     ← Privilege, unused, excessive perms
│   ├── capacity_planner.py     ← Space, growth forecast, tempdb, VLFs
│   ├── schema_reader.py       ← Tables, columns, indexes, FKs, SPs
│   ├── sql_executor.py        ← Safe SQL execution
│   ├── memory_manager.py      ← Cognee-like persistent memory
│   ├── advanced_analysis.py   ← Anomaly detection, regression analysis
│   │
│   │── advanced/             ← New advanced features
│   ├── query_store.py        ← Query Store DMVs (regressions, forced plans)
│   ├── backup_monitor.py     ← Log space, VLF, RPO, backup history
│   ├── index_maintenance.py  ← Fragmentation-based REBUILD/REORGANIZE
│   ├── snapshot_history.py   ← SQLite time-series storage + linear forecast
│   ├── jobs_monitor.py       ← Job failure prediction (duration trends)
│   ├── schema_versioning.py ← Baseline capture + drift detection
│   ├── xe_session_manager.py ← Extended Events session CRUD
│   ├── cost_attribution.py  ← CPU/IO/memory cost scoring per query
│   ├── multi_instance_manager.py ← Multi-SQL-Server parallel health check
│   │
│   ├── config_store.py       ← SQLite config version management
│   ├── config_crypto.py     ← AES encryption for passwords
│   ├── runtime_db_config.py ← Runtime config switching without restart
│   ├── config_validation.py  ← DB connection validation
│   ├── schema_docs.py        ← AI context builder for table docs
│   └── fixes.py             ← Re-export all tool modules
│
├── dashboard/
│   └── index.html            ← 23-tab monitoring dashboard (200KB JS)
│
├── data/                      ← Auto-created at startup
│   ├── config_store.db        ← App config + instance registry
│   └── snapshots.db           ← Time-series metrics archive
│
├── logs/                      ← Auto-created, JSON rotating logs
│
├── requirements.txt
├── .env.example
└── start.bat                  ← Launcher (dev + prod modes)
```

---

## Theoretical Foundation

### 1. كيف SQL Server Monitoring بيشتغل

أي مراقبة لقاعدة البيانات مبنية على **DMVs** (Dynamic Management Views). دي viewssystem بتعرض live state للـ engine.

```
SQL Server Architecture → DMVs → DBA Agent

Blockers ← sys.dm_exec_requests ← blocking_session_id
Slow queries ← sys.dm_exec_query_stats ← avg_worker_time
Memory ← sys.dm_os_memory_clerks
Buffer ← sys.dm_os_buffer_descriptors
```

**اللي بيخلي DBA Agent ذكي:**
- مش بس بيراقب — **بيفهم العلاقة** بين البيانات
- بيجمع data points كتيرة على مدة weeks/months
- بيشوف **patterns** مش just current state
- بيستخدم AI يحدد **root cause** مش symptoms

### 2. Blocking Detection — كيف بيشتغل

```
Blocking chain:
Session A (SPID 51) holds lock on Table X
Session B (SPID 54) waits for lock held by 51
Session C (SPID 77) waits for lock held by 54
Session D (SPID 92) waits for lock held by 77

Chain: 51 → 54 → 77 → 92

DBA Agent query:
- Finds head blocker (SPID without a blocker)
- Walks the chain
- Calculates total wait time
- If > threshold (default 30s) → ALERT
```

### 3. Query Cost Attribution — كيف بيحسب تكلفة كل query

```
Cost Model:
CPU cost  × 0.40 (40%)
IO cost   × 0.40 (40%)  ← logical reads ~= disk pages touched
Memory    × 0.20 (20%)  ← memory grant

cost_score = (avg_cpu_us / max_cpu * 0.4)
           + (avg_logical_reads / max_reads * 0.4)
           + (memory_grant_kb / max_grant * 0.2)

Normalized to 0-100 scale
```

### 4. Health Score — كيف بيتحسب

```
Health Score = 100 - penalties

penalties:
  blocking_sessions × 15
  slow_queries_30s × 3
  slow_queries_60s × 5
  deadlocks × 20
  missing_indexes_critical × 8
  high_cpu (>80%) × 10
  low_buffer_cache (<20%) × 10
  long_running_transactions × 5

Score ranges:
  90-100: Healthy (green)
  70-89:  Warning (amber)
  <70:    Critical (red)
```

### 5. Connection Pool — ليه مهم

```
WITHOUT pool:
Request 1: pyodbc.connect() → query → close() → 50ms overhead
Request 2: pyodbc.connect() → query → close() → 50ms overhead
Request 3: pyodbc.connect() → query → close() → 50ms overhead

WITH pool:
Request 1: pool.get() → query → pool.put() → ~0ms overhead
Request 2: pool.get() → query → pool.put() → ~0ms overhead

Over 100 requests: 5 seconds saved
```

### 6. Rate Limiting — ليه محتاجه

```
Problem: User runs a script that calls /api/analyze 1000 times/minute
Result: Server overwhelmed, responses slow for everyone

Solution: Sliding window counter per IP

Window: 60 seconds, Max: 60 requests

[Request at t=0]    ✓ allowed (1/60)
[Request at t=30]  ✓ allowed (30/60 remaining)
[Request at t=31]  ✓ allowed (29/60 remaining)
[Request at t=60]  ✓ allowed (at t=0 expired, slot reopened)
[Request at t=61]  ✓ allowed (at t=31 expired)
```

### 7. Backup Strategy — ليه CBW (Copy-Before-Write)

```
Problem: If config save fails mid-write, DB is corrupted

Without CBW:
write("data/config.db", new_content) → crash at byte 500 → 500 bytes of data lost

With CBW:
1. Copy current file → data/backups/config_2024-05-01_14-30.bak
2. Write new content to config.db
3. If write fails → restore from backup
4. If write succeeds → keep backup (for TTL cleanup)

TTL: Keep last 10 backups OR last 30 days, whichever is less
```

---

## How Each Feature Works

### Core Features

#### 1. Background Snapshot Collection

```
Location: app.py → _background_loop()

Every 300 seconds (configurable):
1. Acquire _collection_lock (thread-safe)
2. Call tools.monitor.collect_snapshot()
3. Save to _state (in-memory cache)
4. Call tools.alert_dispatcher.evaluate_and_alert()
5. Release lock
6. Update _state["last_update"]

Concurrent refresh protection:
- If user calls /api/refresh while background is running:
  → Return 409 Conflict with current status
- After background completes: refresh is allowed
```

#### 2. AI Analysis (agent_core.py)

```
User: "ليه الـ DB بطيء؟"

1. Flask route → agent_core.analyze()
2. Build context:
   - Current snapshot (blocking, slow queries, waits)
   - Recent anomalies
   - Schema info
   - Memory entries related to this DB
3. Send to Claude API with system prompt
4. Claude returns structured analysis
5. Flask returns JSON + saves to memory
```

#### 3. Schema Drift Detection

```
Location: tools/schema_versioning.py

Workflow:
1. capture_current_schema() → queries 4 sources
   a. INFORMATION_SCHEMA.TABLES → tables + views
   b. INFORMATION_SCHEMA.COLUMNS → columns + types
   c. sys.indexes + sys.index_columns → indexes
   d. sys.foreign_keys → FKs

2. save_baseline() → stores JSON in SQLite

3. detect_drift(current, baseline) → compares:
   - Tables: added/removed
   - Columns: added/removed/modified type
   - Indexes: added/removed
   - FKs: added/removed

4. generate_migration_sql(drift) → produces T-SQL:
   - CREATE TABLE for new tables
   - ALTER TABLE ADD for new columns
   - DROP warnings (never auto-generate DROP)
```

#### 4. Index Fragmentation-Based Maintenance

```
Location: tools/index_maintenance.py

Algorithm:
1. Query sys.dm_db_index_physical_stats
2. For each index:
   - fragmentation < 10% → OK (nothing)
   - fragmentation 10-30% → REORGANIZE
   - fragmentation > 30% → REBUILD

3. Check maintenance window:
   - Read hour/day from config
   - Current time within window → execute immediately
   - Outside window → queue for next window

4. Safety features:
   - dry_run=True by default (shows SQL without executing)
   - Audit log to SQLite (who, when, what)
   - Only REORGANIZE in AUTO mode unless explicitly allowed
```

#### 5. Query Store — How it works

```
Location: tools/query_store.py

Query Store = built-in SQL Server feature that captures
query statistics automatically (no agent needed to poll)

DMVs used:
- sys.query_store_query → query metadata
- sys.query_store_query_text → SQL text
- sys.query_store_runtime_stats → execution metrics
- sys.query_store_runtime_stats_interval → time buckets

Key features:
- Regressions: compares last 1 hour avg vs last 24 hours
  → If recent avg is 2x worse → regression detected
- Forced plans: locks query to a specific plan
  → Use carefully — can cause worse performance
- Param sniffing: compares max_cpu vs avg_cpu
  → If ratio > 5x → param sniffing suspected
```

#### 6. Multi-Instance Manager

```
Location: tools/multi_instance_manager.py

Architecture:
- SQLite registry: stores instance configs (host, port, auth)
- Encrypted passwords (AES via config_crypto)
- ThreadPoolExecutor: checks all instances in parallel

Health check flow:
1. list_instances(enabled_only=True)
2. For each instance:
   - Build connection string from registry
   - pyodbc.connect(timeout=10)
   - SELECT @@SERVERNAME, DB_NAME(), GETDATE()
   - If success → update last_status="ok"
   - If fail → update last_status="error", save error

Parallel collection:
- Uses max_workers from env (default 4)
- ThreadPoolExecutor.as_completed() collects results
- Returns {connected: N, disconnected: N, instances: [...]}
```


#### 8. Extended Events Session Manager

```
Location: tools/xe_session_manager.py

XE = lightweight event collection system built into SQL Server
Replaces SQL Profiler (deprecated in SQL 2012+)

How it works:
1. CREATE EVENT SESSION defines:
   - Events to capture (e.g. rpc_completed, lock_escalation)
   - Actions (columns to collect: sql_text, session_id, etc.)
   - Target (file: .xel or ring buffer)

2. Sessions run in background, minimal overhead

3. Events stored in .xel files on server

4. DBA Agent reads events via:
   sys.dm_xe_session_target_targets → XML → parse

Pre-built templates:
- long_running_queries: captures queries > threshold seconds
- deadlock_graph: captures full deadlock XML
- blocked_process: captures blocking threshold events
- query_compilation: captures recompile events
- lock_escalation: captures lock escalation events
```

#### 9. Growth Forecasting

```
Location: tools/snapshot_history.py

Linear regression model:

Given data points (x=day, y=metric):
  x: [1, 2, 3, 4, 5, 6, 7]
  y: [100, 102, 105, 108, 110, 113, 115]

Goal: find best-fit line y = mx + b

m (slope) = Σ((x-x̄)(y-ȳ)) / Σ((x-x̄)²)
b (intercept) = ȳ - m × x̄

R² (fit quality) = 1 - (SS_residual / SS_total)

Forecast:
  forecast_30d = m × 30 + b
  days_to_full = (capacity - current) / m
```

#### 10. Webhook Alert Dispatcher

```
Location: tools/alert_dispatcher.py

Alert types and thresholds:
- blocking: wait_time > 30 seconds
- deadlock: any recent deadlock event
- low_health: health_score < 50
- collection_error: snapshot collection failed
- high_cpu: cpu_percent > 80
- high_memory: memory_percent > 85
- rate_limit_exceeded: user hit rate limit

Cooldown system:
- Per alert type, minimum time between alerts
- blocking: 300s (5 min)
- deadlock: 600s (10 min)
- low_health: 1800s (30 min)
- rate_limit: 60s (1 min)

Webhook payload:
{
  "alert_type": "blocking",
  "severity": "HIGH",
  "message": "SPID 54 blocked by SPID 51 for 45s",
  "timestamp": "2026-05-01T12:00:00Z",
  "details": {...}
}
```

---

## API Reference

### Authentication

```
All endpoints require: X-Admin-Token: <ADMIN_BOOTSTRAP_TOKEN>
(Except: /health, /ready, /api/ollama-status, OPTIONS)

If token not configured in .env → auth disabled (dev mode)
If token configured but missing → 401 Unauthorized
```

### Rate Limits

```
Endpoints protected by rate limiter:
- /api/execute, /api/chat, /api/analyze
- /api/refresh, /api/analyze-query, /api/simulate

Limit: 60 requests per 60-second window per IP
Exceeded: 429 Too Many Requests + Retry-After header
```

### Endpoint List

#### Core Monitoring
| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/health` | Always 200, for k8s probes |
| GET | `/ready` | DB + Ollama check, 503 if down |
| GET | `/api/status` | Agent status, last update |
| GET | `/api/full` | Full snapshot + AI analysis |
| POST | `/api/refresh` | Force new snapshot collection |
| GET | `/api/healing-plan` | Auto-generated fix recommendations |
| GET | `/api/anomalies` | Detected anomalies in last snapshot |
| GET | `/api/regressions` | Performance regressions |

#### AI Analysis
| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/chat` | DBA Copilot natural language |
| POST | `/api/analyze` | Analyze current snapshot |
| POST | `/api/analyze-query` | Analyze specific SQL query |
| POST | `/api/simulate` | Simulate change impact |
| GET | `/api/report` | Generate system report |

#### Query Execution
| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/execute` | Run SQL (mode-aware) |
| POST | `/api/explain` | Show execution plan |
| GET | `/api/connection-test` | Test DB connectivity |

#### Schema
| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/schema/tables` | All tables + views |
| GET | `/api/schema/table/<name>` | Columns for specific table |
| GET | `/api/schema/indexes` | All indexes |
| GET | `/api/schema/procedures` | Stored procedures |
| GET | `/api/schema/capture` | Capture current schema snapshot |
| GET | `/api/schema/drift` | Compare schema vs baseline |

#### Query Store
| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/query-store/snapshot` | Full QS analysis |
| GET | `/api/query-store/regressions` | Regressed queries |
| GET | `/api/query-store/forced-plans` | Locked execution plans |
| GET | `/api/query-store/param-sniffing` | Suspected param sniffing |
| GET | `/api/query-store/plan-changes` | Plan history changes |
| GET | `/api/query-store/top-resource` | Top resource consumers |
| POST | `/api/query-store/force-plan` | Force plan for query |
| POST | `/api/query-store/unforce-plan` | Remove plan lock |

#### Backup Monitor
| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/backup-status` | Full backup + log space status |
| GET | `/api/backup-history?days=7` | Backup history last N days |
| GET | `/api/rpo-status` | Recovery Point Objective per DB |

#### Index Maintenance
| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/index-maintenance/plan` | Fragmentation plan |
| GET | `/api/index-maintenance/status` | Current maintenance status |
| POST | `/api/index-maintenance/run` | Execute maintenance (dry_run default) |

#### Trends & History
| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/trends/<metric>` | Time-series for specific metric |
| GET | `/api/snapshots?limit=100` | Historical snapshots |
| GET | `/api/growth-forecast` | Linear regression forecast |
| GET | `/api/snapshot-stats` | Archive statistics + anomalies |

#### Jobs
| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/jobs` | Current job status |
| GET | `/api/jobs/<name>/history` | Specific job history |

#### Schema Versioning
| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/schema/baseline` | Save current schema as baseline |
| GET | `/api/schema/baselines` | List all baselines |
| GET | `/api/schema/versions` | List applied migrations |
| GET | `/api/schema/drift` | Detect schema changes |

#### Extended Events
| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/xe/sessions` | List active XE sessions |
| POST | `/api/xe/sessions/<template>/start` | Start session from template |
| POST | `/api/xe/sessions/<name>/stop` | Stop session |
| GET | `/api/xe/sessions/<name>/events` | Read session events |
| POST | `/api/xe/setup` | Create all pre-built sessions |

#### Cost Attribution
| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/cost/top-queries` | Most expensive queries by cost |
| GET | `/api/cost/database-summary` | Per-database cost breakdown |
| GET | `/api/cost/trend` | 30-day cost trend |

#### Multi-Instance
| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/instances` | List registered instances |
| POST | `/api/instances` | Register new instance |
| DELETE | `/api/instances/<name>` | Remove instance |
| GET | `/api/instances/health` | Parallel health check all |
| GET | `/api/instances/summary` | Health summary |

#### Memory (Cognee-like)
| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/memory/save` | Save memory entry |
| GET | `/api/memory/read` | Read all memories |
| GET | `/api/memory/search?q=` | Search memories |
| GET | `/api/memory/related` | Graph-style related lookup |
| GET | `/api/memory/stats` | Memory statistics |
| DELETE | `/api/memory/<id>` | Delete memory |

#### Configuration
| Method | Endpoint | Description |
|--------|----------|-------------|
| GET | `/api/settings/db` | Get active DB config |
| PUT | `/api/settings/db` | Update DB config |
| POST | `/api/settings/db/test` | Test connection |
| GET | `/api/settings/db/history` | Config version history |
| POST | `/api/settings/db/rollback` | Rollback to version |

---

## Deployment

### Quick Start

```bash
# 1. Clone / navigate to project
cd dba-agent

# 2. Install dependencies
pip install -r requirements.txt

# 3. Configure environment
cp .env.example .env
# Edit .env with your credentials:
#   DB_SERVER, DB_NAME, DB_USERNAME, DB_PASSWORD
#   ANTHROPIC_API_KEY
#   ADMIN_BOOTSTRAP_TOKEN

# 4. Start
start.bat              # Dev mode (Flask built-in)
start.bat prod          # Production (Waitress on Windows, Gunicorn on Unix)

# 5. Open dashboard
# Browser: http://127.0.0.1:5000
```

### Production Deployment Options

```
Option 1: Waitress (Windows native)
  pip install waitress
  start.bat prod
  → Uses python -m waitress --host 127.0.0.1 --port 5000 app:app

Option 2: Gunicorn (Unix/Linux/WSL)
  pip install gunicorn
  gunicorn -c gunicorn_config.py app:app
  → 2 workers, 120s timeout, daily log rotation

Option 3: Docker
  docker build -t dba-agent .
  docker run -p 5000:5000 --env-file .env dba-agent
```

### Environment Variables

```env
# Database
DB_SERVER=hydro-i\\MSSQLSERVER01
DB_NAME=ecommerce_db
DB_USERNAME=
DB_PASSWORD=
DB_DRIVER=ODBC Driver 17 for SQL Server

# AI
ANTHROPIC_API_KEY=sk-ant-...
OLLAMA_URL=http://127.0.0.1:11434/v1/chat

# Security
ADMIN_BOOTSTRAP_TOKEN=your-secret-token

# Connection Pool
DB_POOL_MAX_SIZE=10
DB_CONNECT_TIMEOUT=10
DB_QUERY_TIMEOUT=30

# Logging
LOG_LEVEL=INFO
LOG_DIR=logs

# Rate Limiting
RATE_LIMIT_ENABLED=true
RATE_LIMIT_REQUESTS=60
RATE_LIMIT_WINDOW_SEC=60

# Snapshot
SNAPSHOT_INTERVAL_SECONDS=300

# Alerts
ALERT_WEBHOOK_URL=https://hooks.slack.com/...
ALERT_WEBHOOK_ENABLED=false

# Backup
DB_CONFIG_BACKUP_DIR=data/backups
DB_CONFIG_BACKUP_KEEP=10
DB_CONFIG_BACKUP_MAX_AGE_DAYS=30

# Cost Attribution Weights
COST_CPU_WEIGHT=0.40
COST_IO_WEIGHT=0.40
COST_MEMORY_WEIGHT=0.20
COST_BUSINESS_HOUR_START=8
COST_BUSINESS_HOUR_END=18
COST_BUSINESS_DAYS=1,2,3,4,5

# Multi-Instance
MULTI_INSTANCE_WORKERS=4

# Agent Mode (observe | suggest | auto)
AGENT_MODE=suggest

# Gunicorn (production)
GUNICORN_WORKERS=2
GUNICORN_TIMEOUT=120
```

### Kubernetes Probes

```yaml
livenessProbe:
  httpGet:
    path: /health
    port: 5000
  initialDelaySeconds: 10
  periodSeconds: 30

readinessProbe:
  httpGet:
    path: /ready
    port: 5000
  initialDelaySeconds: 15
  periodSeconds: 10
```

---

## Why These Decisions

### Why SQLite for internal storage?

```
Requirement: Small data, high reliability, no setup
Choice: SQLite over PostgreSQL/MySQL

SQLite advantages for this use case:
- Zero configuration (file-based)
- Atomic writes (no corruption on crash)
- Sufficient for < 10,000 snapshots/day
- Backup via simple file copy

SQLite limitations accepted:
- Not suitable for concurrent heavy writes (but our writes are infrequent)
- Single writer at a time (our architecture is single-process)
- Not horizontally scalable (not a requirement for single-DBA tool)
```

### Why AES encryption for passwords?

```
Alternative: Plain text passwords in SQLite
Risk: Anyone with file access reads all SQL Server credentials

Choice: AES-256 encryption with machine-derived key
- Key derived from machine-specific secret (not stored in code)
- Passwords unreadable without the key
- Key rotates with machine (not stored in repo)
- Fallback: if key derivation fails, passwords stored as empty
```

### Why Sliding Window rate limiter?

```
Alternative: Fixed window (e.g., 100 req/min, reset at minute 0)
Problem: Burst at minute 0 → 100 requests in 1 second → overload

Sliding window:
- Rolling 60-second window per IP
- Smooth rate distribution
- No burst possible
- O(1) memory per IP (just deque of timestamps)
```

### Why Background Thread for snapshots?

```
Alternative: On-demand collection (collect when requested)

On-demand problems:
- First request waits 10-30 seconds for collection
- Multiple simultaneous requests = multiple collections
- No continuous alerting between requests

Background thread advantages:
- Always fresh data (within 5 minutes)
- Alerts fire continuously, not just on request
- First request is instant (data already available)
- Single collection shared across all requests

Trade-off accepted:
- If server restarts, need 5 minutes for fresh data
- Background thread adds complexity
```

### Why ThreadPoolExecutor for multi-instance?

```
Sequential approach:
10 instances × 10s timeout each = 100 seconds total
User sees nothing for 100 seconds

Parallel approach (chosen):
10 instances / 4 workers = 2.5 rounds = ~25 seconds
Plus: user sees partial results immediately

Trade-offs:
- Thread overhead (minimal for I/O-bound work)
- Connection contention (pool per instance, no shared pool)
- Python GIL (acceptable here — threads wait on network I/O)
```

### Why Linear Regression for forecasting?

```
Alternative: Exponential smoothing (moving average)

Linear regression advantages:
- Works with irregular data points
- Provides R² (fit quality indicator)
- Extrapolates beyond observed range
- Interpretable (slope = daily growth rate)

Linear regression limitations:
- Assumes linear growth (not true for sudden events)
- Sensitive to outliers (mitigated by pruning old data)
- Doesn't account for seasonal patterns

For DBA use case: Linear is sufficient
- DB growth is mostly linear (daily writes)
- Anomalies detected separately as "anomaly_trend"
- Complexity of ARIMA not needed for 90% of use cases
```

---

## File Reference

### `app.py` (Flask Server)
- 85 route handlers
- Before/after request hooks for logging
- Background collection thread
- Auth + rate limit middleware on routes
- Error handling with structured JSON errors

### `agent_core.py` (AI Brain)
- System prompt engineering
- Claude API integration
- Fallback to Ollama local model
- Context building from snapshot + memory

### `tools/db_pool.py` (Connection Pool)
- `_ConnectionPool`: collections.deque of pyodbc connections
- `get_connection()`: RAII context manager
- LRU eviction when pool exceeds max size
- Per-call timeout (configurable per query)

### `tools/logger_config.py` (Logging)
- `_JsonHandler`: JSON to stdout (for container logs)
- `_RotatingWithTime`: daily rotating file handler
- `log_request()`: structured HTTP request logging
- `log_security_event()`: security event logging

### `tools/auth_middleware.py` (Auth)
- `@require_auth`: decorator for protected routes
- `@admin_only`: stricter version (for config changes)
- Skips: OPTIONS, /health, /ready, /ollama-status
- fail-closed: if token not configured, no requests allowed

### `tools/rate_limiter.py` (Rate Limit)
- `_SlidingWindowLimiter`: per-IP sliding window
- `@rate_limit`: decorator for heavy endpoints
- Returns 429 + Retry-After header on exceeded

### `tools/backup_manager.py` (SQLite Backup)
- `_sqlite_backup_online()`: uses `conn.backup()` API
- Called before every config write
- TTL-based cleanup: keep last N or last M days

### `tools/alert_dispatcher.py` (Webhooks)
- Per-type cooldown tracking
- Threshold-based evaluation
- POST to configured webhook URL

### `tools/health_endpoints.py` (Probes)
- `/health`: always 200 (for liveness)
- `/ready`: DB ping + Ollama check (for readiness)
- `/ready/detailed`: full component check with timings

### `openclaw.yml` (Skill Definitions)
- `dba-snapshot` skill: fetches live data
- `dba-memory` skill: saves/retrieves patterns
- Exposes all API endpoints for Claude Code

### `start.bat` (Launcher)
- Dev mode: `python app.py`
- Prod Windows: `waitress --port 5000 app:app`
- Prod Unix: `gunicorn -c gunicorn_config.py app:app`
- Auto-creates `data/` and `logs/` directories
- Installs `requirements.txt` if pip available

---

*Documentation last updated: 2026-05-01*
*DBA Agent Version: 2.0*