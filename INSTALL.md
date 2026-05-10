# 🧠 DBA Agent — Installation & Run Guide

> نظام مراقبة وإدارة قواعد بيانات SQL Server مدعوم بالذكاء الاصطناعي
> Developed by **Islam El-Sheikh**

---

## ⚡ التثبيت السريع (Quick Setup)

```bash
# 1. تثبيت Ollama ثم تشغيله
ollama pull qwen2.5-coder:3b
ollama create dba_agent -f Modelfile

# 2. تثبيت Python dependencies
pip install -r requirements.txt

# 3. نسخ ملف الإعدادات
copy .env.example .env
# ثم عدّل .env حسب بيئتك

# 4. تشغيل
start.bat
```

### أوضاع التشغيل (Agent Modes)

```
suggest  ← يراقب ويحلل ويقترح حلول (لا يغيّر شيء تلقائياً)
auto     ← يراقب ويحلل ويطبّق الحلول تلقائياً 
```

غيّر الوضع في `.env`:
```ini
AGENT_MODE=suggest    # أو auto
```

---

## 1. الفكرة (Project Concept)

DBA Agent هو نظام ذكي لمراقبة وإدارة قواعد بيانات SQL Server بدون تدخل بشري.

الفرق بينه وبين أدوات المراقبة التقليدية:

| التقليدية | DBA Agent |
|---|---|
| تعرض الأرقام بس — "CPU 80%" | بيفهم السبب — "CPU 80% بسبب query واحد" |
| تحذر وتحتاج DBA يتدخل | يحلل ويقترح حل تلقائي |
| كل مشكلة تتكرر من الأول | يتعلم من كل مشكلة ويفضلها |

**الفكرة الأساسية:** نظام يشتغل في الخلفية، يراقب SQL Server، يجمع snapshots، يحلل الأداء، يقترح الحلول، ويرسل تنبيهات — كل ده بدون ما DBA يفتح أي حاجة يدوياً.

---

## 2. فريق التطوير (Developer)

**Islam El-Sheikh** — Full Stack Developer & Database Engineer

---

## 3. التكنولوجيا المستخدمة (Tech Stack)

| Layer | Technology |
|---|---|
| **Backend** | Python 3.10+ / Flask |
| **Database** | SQL Server (via pyodbc) / SQLite (config) |
| **AI Engine** | Ollama + Local LLM (dba_agent model) |
| **Frontend** | Vanilla JS + CSS (Single Page App — no build) |
| **Encryption** | Fernet (cryptography.fernet) |
| **Rate Limiting** | In-memory sliding window |
| **Production** | Gunicorn (Unix) / Waitress (Windows) |
| **Configuration** | Environment variables (.env) |

---

## 4. متطلبات النظام (Requirements)

```
- Python 3.10 or higher
- SQL Server instance (local or remote)
- Ollama running locally on port 11434 (optional — AI features)
- Windows or Linux
- Network access to SQL Server (port 1433 default)
```

### Python Dependencies

```bash
pip install -r requirements.txt
```

Main packages:
- `flask` — web framework
- `pyodbc` — SQL Server connectivity
- `cryptography` — config encryption
- `apscheduler` — background scheduling
- `werkzeug` — WSGI utilities
- `gunicorn` — production server

### Optional: Ollama (for AI features)

```bash
# Install Ollama from https://ollama.com
ollama run dba_agent:latest
```

Without Ollama the dashboard works but AI chat/analyze features are disabled.

---

## 5. التثبيت (Installation)

### Step 1: Clone / Copy Project

```bash
cd D:\try\dba-agent
# or copy the folder to your desired location
```

### Step 2: Configure Environment

```bash
# Copy the example env file
copy .env.example .env

# Edit .env with your settings
notepad .env
```

**Required settings in `.env`:**

```ini
# SQL Server Connection
DB1_SERVER=(local)\MSSQLSERVER01        # or your server IP
DB1_NAME=ecommerce_db                    # your database name
DB1_TRUSTED=yes                          # yes = Windows Auth, no = SQL Auth
DB1_USERNAME=your_username               # leave empty if trusted
DB1_PASSWORD=your_password              # leave empty if trusted

# Encryption (generate your own key)
DB_CONFIG_ENCRYPTION_KEY=<your-fernet-key>

# Ollama (optional)
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=dba_agent:latest

# Admin Token (generate your own)
ADMIN_BOOTSTRAP_TOKEN=<your-secure-token>
```

**Generate Fernet key:**
```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

**Generate Admin Token:**
```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

### Step 3: Install Python Dependencies

```bash
pip install flask pyodbc cryptography apscheduler werkzeug gunicorn requests
```

### Step 4: Test Connection

```bash
# From project root
python -c "
import pyodbc
conn = pyodbc.connect('DRIVER={ODBC Driver 17 for SQL Server};SERVER=(local)\MSSQLSERVER01;DATABASE=ecommerce_db;Trusted_Connection=yes')
print('SQL Server connection OK')
"
```

---

## 6. التشغيل (Running)

### Development Mode (Windows)

```bash
start.bat
```

This opens two windows:
1. **Flask Backend** — `http://127.0.0.1:5000`
2. **Frontend** — (optional, dashboard is served by Flask directly)

Access dashboard: `http://127.0.0.1:5000`

### Production Mode

```bash
start.bat prod
```

Or manually:
```bash
# Windows
python -m gunicorn app:app --bind 127.0.0.1:5000 --workers 2

# Linux
gunicorn app:app --bind 0.0.0.0:5000 --workers 2
```

### Docker (optional)

```bash
docker build -t dba-agent .
docker run -d -p 5000:5000 --env-file .env dba-agent
```

---

## 7. واجهة API (API Access)

All endpoints require the `X-Admin-Token` header.

**Base URL:** `http://127.0.0.1:5000`

```bash
# Get system status
curl -H "X-Admin-Token: your-token" http://127.0.0.1:5000/api/status

# Get slow queries
curl -H "X-Admin-Token: your-token" http://127.0.0.1:5000/api/slow-queries

# Chat with AI agent
curl -X POST -H "X-Admin-Token: your-token" \
     -H "Content-Type: application/json" \
     -d "{\"message\": \"what is blocking my database?\"}" \
     http://127.0.0.1:5000/api/chat
```

**Security:** All sensitive endpoints require the token. Without it you get `401 Unauthorized`.

---

## 8. الملفات الأساسية (Key Files)

| File | Description |
|---|---|
| `app.py` | Main Flask application |
| `agent_core.py` | AI agent logic (Ollama integration) |
| `config.py` | Runtime configuration |
| `start.bat` | Windows launcher |
| `start.sh` | Linux launcher |
| `.env` | Environment variables |
| `requirements.txt` | Python packages |
| `tools/` | Backend modules (40 files) |
| `dashboard/index.html` | Frontend (single file SPA) |
| `data/` | SQLite config + snapshots |

---

## 9. استكشاف المشاكل (Troubleshooting)

### Python not found
```bash
# Install from https://python.org
# Make sure to check "Add Python to PATH"
```

### pyodbc error
```bash
# Install ODBC Driver 17 for SQL Server
# Download from: https://learn.microsoft.com/en-us/sql/connect/odbc/download-odbc-driver-for-sql-server
```

### Ollama not responding
- The agent works without Ollama — AI features only are disabled
- Start Ollama: `ollama serve`
- Check status: `curl http://localhost:11434/api/tags`

### Port 5000 already in use
```bash
# Find what's using port 5000
netstat -ano | findstr :5000
# Kill the process and retry
```

### 401 Unauthorized
```bash
# Check your token in .env matches what you're sending
# Generate new token:
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

---

## 10. هيكل المشروع (Project Structure)

```
dba-agent/
├── app.py                    ← Flask application
├── agent_core.py             ← AI agent logic
├── config.py                 ← Configuration helpers
├── gunicorn_config.py        ← Production WSGI config
├── start.bat / start.sh      ← Launchers
├── .env                      ← Environment variables
├── requirements.txt          ← Python dependencies
├── Modelfile                 ← Ollama model definition
├── database_schema_memory.md ← Schema documentation
├── tools/                    ← 38 backend modules
│   ├── config_store.py       ← SQLite config with encryption
│   ├── db_pool.py            ← Connection pooling
│   ├── policies.py           ← Auto-fix rules engine
│   ├── schema_docs.py        ← Table documentation store
│   ├── security_monitor.py   ← Login/permission monitoring
│   └── ...                   ← 33 more modules
├── dashboard/
│   └── index.html            ← Frontend (501 KB — no build)
├── data/                     ← Runtime data
│   ├── config_store.db       ← Encrypted DB configs
│   ├── snapshots.db          ← Monitoring snapshots
│   └── schema_docs.json      ← Table documentation
└── logs/
    └── dba_agent.log          ← Runtime log
```

---

## 11. الفريق (Team)

**Islam El-Sheikh** — Full Stack Developer & Database Engineer

Built with Flask + SQL Server + Ollama + Vanilla JS

&copy; 2026 — Production-grade SQL Server Automation