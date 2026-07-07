#!/usr/bin/env bash
# gpt_signup_hybrid — 1-click VPS update: pull latest → rebuild → (re)start.
#
# Chạy TRONG thư mục repo đã clone trên VPS:
#   bash update.sh                     # pull + install (kèm pymongo) + start web (foreground)
#   bash update.sh --no-start          # pull + install, KHÔNG start (systemd/start tay quản lý)
#   bash update.sh --service gsh       # pull + install + `systemctl restart gsh`
#   SERVICE_NAME=gsh bash update.sh    # tương đương --service gsh
#   bash update.sh --host 0.0.0.0 --port 8083 --unsafe-expose-network   # cờ pass-through
#
# Lần đầu (VPS trắng):
#   git clone https://github.com/Tajbir23/gpt_signup_hybrid.git
#   cd gpt_signup_hybrid && bash update.sh
#
# GIỮ NGUYÊN: .env, runtime/ (DB + sessions), .venv/ — đều gitignore nên
# `git reset --hard` không đụng. CHỈ file tracked bị đưa về đúng bản remote
# (edit tay lên code tracked trên VPS sẽ bị bỏ — config nằm ở .env/DB nên an toàn).
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT_DIR"

REPO_URL="https://github.com/Tajbir23/gpt_signup_hybrid.git"

if [ ! -d .git ]; then
  echo "ERROR: $ROOT_DIR không phải git clone (thiếu .git)." >&2
  echo "  Clone trước:  git clone $REPO_URL" >&2
  exit 1
fi

if ! command -v git >/dev/null 2>&1; then
  echo "ERROR: chưa cài git.  Ubuntu/Debian:  sudo apt-get install -y git" >&2
  exit 1
fi

# Branch hiện tại (detached HEAD → mặc định main).
BRANCH="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo main)"
[ "$BRANCH" = "HEAD" ] && BRANCH="main"

echo "═══════════════════════════════════════════════════════════"
echo "  gpt_signup_hybrid — UPDATE (pull + rebuild)"
echo "  repo:   $ROOT_DIR"
echo "  branch: $BRANCH"
echo "  giữ:    .env, runtime/, .venv (gitignore — không bị reset)"
echo "═══════════════════════════════════════════════════════════"

echo "[pull] fetch + reset --hard origin/$BRANCH ..."
git fetch --prune origin "$BRANCH"
git reset --hard "origin/$BRANCH"
echo "  ✓ HEAD → $(git rev-parse --short HEAD)  ($(git log -1 --pretty=%s))"

# Delegate sang setup.sh VỪA PULL (bản mới nhất): venv + deps (kèm pymongo) +
# shim + playwright/camoufox + .env + migrate + start/restart. Pass-through cờ.
echo "[build] chạy setup.sh (idempotent) ..."
exec bash "$ROOT_DIR/setup.sh" "$@"
