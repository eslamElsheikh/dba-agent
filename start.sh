#!/usr/bin/env bash
# ──────────────────────────────────────────────────────────────────────────────
# DBA Agent — Startup Script (Linux / macOS)
# Usage: ./start.sh
# ──────────────────────────────────────────────────────────────────────────────

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo ""
echo "╔═══════════════════════════════════════════════╗"
echo "║         🧠  DBA AGENT  —  Starting Up         ║"
echo "╚═══════════════════════════════════════════════╝"
echo ""

# ── Check Python ──────────────────────────────────────────────────────────────
if ! command -v python3 &>/dev/null; then
    echo "❌ Python 3 not found. Please install Python 3.9+"
    exit 1
fi

PYTHON_VER=$(python3 -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")
echo "✅ Python $PYTHON_VER found"

# ── Check .env ────────────────────────────────────────────────────────────────
if [ ! -f ".env" ]; then
    echo ""
    echo "⚠️  .env file not found!"
    echo "   Copying .env.example → .env"
    cp .env.example .env
    echo ""
    echo "📝 Please edit .env with your SQL Server credentials:"
    echo "   DB_SERVER, DB_DATABASE, DB_USERNAME, DB_PASSWORD"
    echo "   ANTHROPIC_API_KEY"
    echo ""
    read -p "Press Enter to continue after editing .env..."
fi

# ── Install dependencies ───────────────────────────────────────────────────────
echo ""
echo "📦 Installing dependencies..."
pip3 install -r requirements.txt -q

# ── Create data directory ──────────────────────────────────────────────────────
mkdir -p data

# ── Check ODBC Driver ─────────────────────────────────────────────────────────
if ! python3 -c "import pyodbc; drivers = pyodbc.drivers(); print('ODBC drivers:', drivers)" 2>/dev/null; then
    echo "⚠️  pyodbc not found or ODBC driver missing"
    echo "   Install: https://learn.microsoft.com/sql/connect/odbc/download-odbc-driver-for-sql-server"
fi

# ── Check Anthropic API key ───────────────────────────────────────────────────
source .env 2>/dev/null || true
if [ -z "$ANTHROPIC_API_KEY" ] || [ "$ANTHROPIC_API_KEY" = "sk-ant-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx" ]; then
    echo ""
    echo "⚠️  ANTHROPIC_API_KEY not set in .env — AI features will be limited"
fi

echo ""
echo "🚀 Starting DBA Agent API server..."
echo "   API:       http://127.0.0.1:5000"
echo "   Dashboard: Open dashboard/index.html in your browser"
echo "   Mode:      ${AGENT_MODE:-suggest}"
echo ""
echo "Press Ctrl+C to stop."
echo ""

python3 app.py
