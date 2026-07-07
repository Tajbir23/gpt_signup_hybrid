#!/usr/bin/env bash
# gpt_signup_hybrid — 1-CLICK full setup cho Ubuntu VPS (fresh).
#
# Cài TẤT CẢ + chạy web UI như systemd service, truy cập TRỰC TIẾP qua IP VPS
# (không cần domain). In ra link admin panel kèm token ở cuối.
#
# ── Chạy (fresh Ubuntu VPS, 1 lệnh) ──────────────────────────────────────
#   curl -fsSL https://raw.githubusercontent.com/Tajbir23/gpt_signup_hybrid/main/bootstrap-ubuntu.sh | sudo bash
# Hoặc đã clone repo:
#   sudo bash bootstrap-ubuntu.sh
#
# ── Tuỳ chỉnh qua env ────────────────────────────────────────────────────
#   PORT=8083 INSTALL_DIR=/opt/gpt_signup_hybrid SERVICE_NAME=gpt-signup-hybrid \
#   BRANCH=main sudo -E bash bootstrap-ubuntu.sh
#
# Idempotent: chạy lại = update (git pull + rebuild + restart), giữ token cũ.
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/Tajbir23/gpt_signup_hybrid.git}"
INSTALL_DIR="${INSTALL_DIR:-/opt/gpt_signup_hybrid}"
PORT="${PORT:-8083}"
SERVICE_NAME="${SERVICE_NAME:-gpt-signup-hybrid}"
BRANCH="${BRANCH:-main}"
ENV_FILE="/etc/${SERVICE_NAME}.env"
MONGO_MAJOR="8.0"

log() { echo -e "\n\033[1;36m▶ $*\033[0m"; }
die() { echo -e "\033[1;31mERROR: $*\033[0m" >&2; exit 1; }

# ── 0. Root + OS check ───────────────────────────────────────────────────
[ "$(id -u)" = "0" ] || die "Phải chạy bằng root/sudo:  curl -fsSL <url> | sudo bash"
command -v apt-get >/dev/null 2>&1 || die "Script này cho Ubuntu/Debian (apt). OS khác không hỗ trợ."

export DEBIAN_FRONTEND=noninteractive

# ── 1. Base packages ─────────────────────────────────────────────────────
log "[1/8] Cài gói nền (git, curl, gnupg, xvfb, ufw, openssl)…"
apt-get update -y
apt-get install -y --no-install-recommends \
  git curl ca-certificates gnupg lsb-release software-properties-common \
  xvfb ufw openssl

# ── 2. Python 3.13 (deadsnakes) ──────────────────────────────────────────
if ! command -v python3.13 >/dev/null 2>&1; then
  log "[2/8] Cài Python 3.13 (deadsnakes PPA)…"
  add-apt-repository -y ppa:deadsnakes/ppa
  apt-get update -y
  apt-get install -y python3.13 python3.13-venv python3.13-dev
else
  log "[2/8] Python 3.13 đã có ✓"
fi

# ── 3. MongoDB (native mongodb-org, systemd) ─────────────────────────────
if ! systemctl list-unit-files 2>/dev/null | grep -q '^mongod\.service'; then
  log "[3/8] Cài MongoDB ${MONGO_MAJOR}…"
  # shellcheck disable=SC1091
  . /etc/os-release
  CODENAME="${UBUNTU_CODENAME:-${VERSION_CODENAME:-jammy}}"
  case "$CODENAME" in
    noble|jammy|focal) : ;;
    *) echo "  (codename '$CODENAME' lạ — thử repo jammy)"; CODENAME="jammy" ;;
  esac
  curl -fsSL "https://www.mongodb.org/static/pgp/server-${MONGO_MAJOR}.asc" \
    | gpg --dearmor --yes -o "/usr/share/keyrings/mongodb-server-${MONGO_MAJOR}.gpg"
  echo "deb [ arch=amd64,arm64 signed-by=/usr/share/keyrings/mongodb-server-${MONGO_MAJOR}.gpg ] https://repo.mongodb.org/apt/ubuntu ${CODENAME}/mongodb-org/${MONGO_MAJOR} multiverse" \
    > "/etc/apt/sources.list.d/mongodb-org-${MONGO_MAJOR}.list"
  apt-get update -y
  apt-get install -y mongodb-org
else
  log "[3/8] MongoDB đã cài ✓"
fi
# AVX check (x86_64): MongoDB 5.0+ HARD-REQUIRE AVX → VPS budget/cũ không có AVX
# sẽ crash SIGILL khi start. Cảnh báo sớm; vẫn cài (apt OK), start guard || true.
if [ "$(uname -m)" = "x86_64" ] && ! grep -qm1 avx /proc/cpuinfo 2>/dev/null; then
  echo "  ⚠️ CPU KHÔNG có AVX — MongoDB ${MONGO_MAJOR} sẽ không start được (SIGILL)."
  echo "     → Dùng MongoDB Atlas: sau khi cài xong sửa MONGODB_URI trong $ENV_FILE"
  echo "       rồi:  systemctl restart $SERVICE_NAME"
fi
# ``|| true``: start fail (không AVX / OOM / disk chậm) KHÔNG được abort cả
# installer (set -e). App tolerate Mongo down → panel + web service vẫn cài xong.
systemctl enable --now mongod || true
# Chờ mongod sẵn sàng (tối đa ~20s) — service web After=mongod nhưng ready cần thêm.
for _ in $(seq 1 20); do
  systemctl is-active --quiet mongod && break
  sleep 1
done
systemctl is-active --quiet mongod || {
  echo "  ⚠️ mongod chưa active — Telegram bot per-user proxy sẽ lỗi tới khi Mongo chạy."
  echo "     Chẩn đoán:  journalctl -u mongod -n 30 --no-pager"
  echo "     (CPU không AVX → dùng Atlas: sửa MONGODB_URI trong $ENV_FILE + restart service)"
}

# ── 4. Clone / update repo ───────────────────────────────────────────────
if [ -d "$INSTALL_DIR/.git" ]; then
  log "[4/8] Update repo ($INSTALL_DIR)…"
  git -C "$INSTALL_DIR" fetch --prune origin "$BRANCH"
  git -C "$INSTALL_DIR" reset --hard "origin/$BRANCH"
else
  log "[4/8] Clone repo → $INSTALL_DIR…"
  mkdir -p "$(dirname "$INSTALL_DIR")"
  git clone --branch "$BRANCH" "$REPO_URL" "$INSTALL_DIR" 2>/dev/null \
    || git clone "$REPO_URL" "$INSTALL_DIR"
fi
cd "$INSTALL_DIR"

# ── 5. Build (venv + deps + browser + .env) qua setup.sh --no-start ──────
log "[5/8] Build venv + deps (kèm pymongo) + Camoufox/Firefox…"
# SERVICE_NAME= : nếu user chạy `SERVICE_NAME=x sudo -E bash bootstrap`, biến này
# được export → rơi vào child setup.sh, kích nhánh --service (check TRƯỚC --no-start)
# → restart unit chưa tồn tại → abort build. Ép rỗng CHỈ cho lệnh build này;
# $SERVICE_NAME của bootstrap (bước 6-8) vẫn nguyên.
SERVICE_NAME= bash setup.sh --no-start
# System libs cho Firefox/Camoufox (headed lẫn headless trên server).
log "[5b] Cài Playwright system deps cho Firefox…"
"$INSTALL_DIR/.venv/bin/playwright" install-deps firefox || \
  echo "  ⚠️ playwright install-deps lỗi — nếu browser job fail, cài libs thủ công."

# ── 6. Token ổn định + EnvironmentFile ───────────────────────────────────
log "[6/8] Cấu hình token + env service…"
if [ -f "$ENV_FILE" ] && grep -q '^GPT_SIGNUP_WEB_TOKEN=' "$ENV_FILE"; then
  TOKEN="$(grep '^GPT_SIGNUP_WEB_TOKEN=' "$ENV_FILE" | cut -d= -f2-)"
  echo "  Giữ token cũ (đã có ở $ENV_FILE)"
else
  TOKEN="$(openssl rand -hex 24)"
fi
cat > "$ENV_FILE" <<EOF
# gpt_signup_hybrid service env (systemd EnvironmentFile). os.environ > .env.
GPT_SIGNUP_WEB_TOKEN=$TOKEN
MONGODB_URI=mongodb://127.0.0.1:27017
MONGODB_DB=gpt_signup_hybrid
GSH_DB_PATH=$INSTALL_DIR/runtime/data.db
RUNTIME_DIR=$INSTALL_DIR/runtime
EOF
chmod 600 "$ENV_FILE"

# ── 7. systemd service (bind 0.0.0.0 → truy cập qua IP VPS) ──────────────
log "[7/8] Tạo systemd service '$SERVICE_NAME' (bind 0.0.0.0:$PORT)…"
XVFB_BIN="$(command -v xvfb-run || true)"
if [ -n "$XVFB_BIN" ]; then
  EXEC="$XVFB_BIN -a $INSTALL_DIR/.venv/bin/python -m gpt_signup_hybrid web --host 0.0.0.0 --port $PORT --unsafe-expose-network"
else
  EXEC="$INSTALL_DIR/.venv/bin/python -m gpt_signup_hybrid web --host 0.0.0.0 --port $PORT --unsafe-expose-network"
fi
cat > "/etc/systemd/system/${SERVICE_NAME}.service" <<EOF
[Unit]
Description=gpt_signup_hybrid web UI
After=network-online.target mongod.service
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$INSTALL_DIR
EnvironmentFile=$ENV_FILE
ExecStart=$EXEC
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable "$SERVICE_NAME"
systemctl restart "$SERVICE_NAME"

# ── 8. Firewall + IP ─────────────────────────────────────────────────────
log "[8/8] Mở firewall port $PORT + tìm IP public…"
if command -v ufw >/dev/null 2>&1; then
  ufw allow "${PORT}/tcp" || true
fi
IP="$(curl -fsSL --max-time 5 https://api.ipify.org 2>/dev/null \
      || curl -fsSL --max-time 5 https://ifconfig.me 2>/dev/null \
      || hostname -I | awk '{print $1}')"
[ -n "${IP:-}" ] || IP="<VPS_IP>"

sleep 2
STATUS="$(systemctl is-active "$SERVICE_NAME" 2>/dev/null || echo inactive)"

echo ""
echo "═══════════════════════════════════════════════════════════════════"
if [ "$STATUS" = "active" ]; then
  echo "  ✅ XONG. Service '$SERVICE_NAME' đang chạy."
else
  echo "  ⚠️ Service '$SERVICE_NAME' trạng thái: $STATUS"
  echo "     Xem log:  journalctl -u $SERVICE_NAME -n 50 --no-pager"
fi
echo "───────────────────────────────────────────────────────────────────"
echo "  ADMIN PANEL (mở trên trình duyệt, KÈM token):"
echo ""
echo "     http://$IP:$PORT/?token=$TOKEN"
echo ""
echo "  • Lần đầu phải có ?token=… ; sau đó trình duyệt tự nhớ (localStorage)."
echo "  • Cấu hình Telegram bot:  Settings → Telegram  (Bot token + Enable bot"
echo "    + Gate channel + Admin IDs). Lưu là bot chạy ngay, không cần restart."
echo "  • Cloud firewall (AWS/GCP/Oracle…) cũng phải mở port $PORT."
echo "───────────────────────────────────────────────────────────────────"
echo "  Update sau này:   cd $INSTALL_DIR && sudo bash update.sh --service $SERVICE_NAME"
echo "  Đổi/xem token:    cat $ENV_FILE   (sửa rồi: systemctl restart $SERVICE_NAME)"
echo "  Log realtime:     journalctl -u $SERVICE_NAME -f"
echo "═══════════════════════════════════════════════════════════════════"
