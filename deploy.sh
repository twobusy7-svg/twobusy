#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/opt/syokicart"
mkdir -p "$APP_DIR"
cp -f app.py syokicart-platform-v7.html requirements.txt Dockerfile docker-compose.yml .env.example "$APP_DIR/"
cd "$APP_DIR"

if [ ! -f .env ]; then
  cp .env.example .env
  TOKEN=$(openssl rand -hex 24)
  sed -i "s/replace-with-random-secret/$TOKEN/g" .env
  chmod 600 .env
  echo "Created $APP_DIR/.env — edit SYOKI_STAFF_PASSCODE and Daraja keys before going live."
fi

docker compose up -d --build
sleep 2
curl -fsS http://127.0.0.1:8000/api/health
echo ""
echo "Deployment complete."
