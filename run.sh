#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

# Create a virtual environment if it doesn't exist
if [ ! -d ".venv" ]; then
  echo "Creating virtual environment..."
  python3 -m venv .venv
fi

# Install/update dependencies
echo "Installing dependencies..."
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

# Check for .env
if [ ! -f ".env" ]; then
  echo ""
  echo "No .env file found."
  echo "Copy .env.example to .env and add your Discord bot token:"
  echo "  cp .env.example .env"
  echo "  # then edit .env and set DISCORD_TOKEN"
  exit 1
fi

echo "Starting bot..."
exec .venv/bin/python bot.py
