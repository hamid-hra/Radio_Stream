#!/usr/bin/env bash
# ============================================================
# Radio_Stream — deploy.sh
# نصب کامل روی یک سرور Debian با Asterisk 20.x
# اجرا (به‌صورت root، از داخل پوشه‌ی کلون‌شده‌ی ریپو):
#     sudo bash deploy.sh
# ============================================================
set -euo pipefail

AST_DIR="/etc/asterisk"
APP_DIR="/opt/radio"
SOUNDS="/var/lib/asterisk/sounds"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TS="$(date +%Y%m%d-%H%M%S)"

log()  { echo -e "\n\033[1;32m[deploy]\033[0m $*"; }
warn() { echo -e "\033[1;33m[warn]\033[0m  $*"; }
die()  { echo -e "\033[1;31m[error]\033[0m $*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "این اسکریپت باید با root اجرا شود:  sudo bash deploy.sh"

# ---------- 1) پیش‌نیازها ----------
log "نصب پیش‌نیازها (ffmpeg + python deps)..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
if ! apt-get install -y ffmpeg python3 python3-requests python3-websocket; then
  warn "نصب از apt ناقص بود؛ تلاش با pip..."
  apt-get install -y python3 python3-pip ffmpeg
  pip3 install --break-system-packages requests websocket-client \
    || pip3 install requests websocket-client
fi

python3 - <<'PY' || die "ماژول‌های پایتون (requests/websocket) لود نشدند"
import requests, websocket
print("python deps OK")
PY
command -v ffmpeg >/dev/null || die "ffmpeg نصب نشد"

# ---------- 2) دیمن ----------
log "کپی دیمن به $APP_DIR ..."
mkdir -p "$APP_DIR"
install -m 0644 "$SCRIPT_DIR/radio_ari.py" "$APP_DIR/radio_ari.py"

# ---------- 3) کانفیگ‌های Asterisk (با بکاپ) ----------
[ -d "$AST_DIR" ] || die "$AST_DIR پیدا نشد — آیا Asterisk نصب است؟"

# گروه asterisk هست؟ برای مالکیت درست کانفیگ‌ها
AST_GROUP="root"
getent group asterisk >/dev/null 2>&1 && AST_GROUP="asterisk"

backup() { [ -f "$1" ] && cp -a "$1" "$1.bak-$TS" && warn "بکاپ گرفته شد: $1.bak-$TS"; return 0; }

log "نصب کانفیگ‌های ari/http/musiconhold (با بکاپ)..."
for f in http.conf ari.conf musiconhold.conf; do
  backup "$AST_DIR/$f"
  install -m 0640 -g "$AST_GROUP" "$SCRIPT_DIR/$f" "$AST_DIR/$f"
done

# extensions: به‌جای overwrite کامل، فایل جدا + include امن
log "نصب extensions_radio.conf و افزودن include..."
install -m 0640 -g "$AST_GROUP" "$SCRIPT_DIR/extensions.conf" "$AST_DIR/extensions_radio.conf"
if ! grep -q "extensions_radio.conf" "$AST_DIR/extensions.conf" 2>/dev/null; then
  backup "$AST_DIR/extensions.conf"
  printf '\n#include extensions_radio.conf\n' >> "$AST_DIR/extensions.conf"
  log "خط '#include extensions_radio.conf' به انتهای extensions.conf اضافه شد"
else
  warn "include از قبل موجود بود؛ دست نخورد"
fi

# ---------- 3b) ترانک PJSIP رادیو (فایل مستقل + include امن) ----------
# هیچ بخش موجودِ pjsip.conf تغییر نمی‌کند؛ فقط یک #include اضافه می‌شود.
log "نصب pjsip_radio.conf و افزودن include..."
backup "$AST_DIR/pjsip_radio.conf"
install -m 0640 -g "$AST_GROUP" "$SCRIPT_DIR/pjsip_radio.conf" "$AST_DIR/pjsip_radio.conf"

# رمز SIP: از متغیر محیطی SIP_SECRET (اگر ست شده باشد) جایگزین placeholder می‌شود
if [ -n "${SIP_SECRET:-}" ]; then
  sed -i "s|__SIP_SECRET__|${SIP_SECRET}|" "$AST_DIR/pjsip_radio.conf"
  log "رمز SIP از \$SIP_SECRET اعمال شد"
elif grep -q "__SIP_SECRET__" "$AST_DIR/pjsip_radio.conf"; then
  warn "رمز SIP ست نشد. یا 'sudo SIP_SECRET=... bash deploy.sh' را دوباره اجرا کنید"
  warn "یا __SIP_SECRET__ را دستی در $AST_DIR/pjsip_radio.conf جایگزین کنید."
fi

if [ -f "$AST_DIR/pjsip.conf" ]; then
  if ! grep -q "pjsip_radio.conf" "$AST_DIR/pjsip.conf"; then
    backup "$AST_DIR/pjsip.conf"
    printf '\n#include pjsip_radio.conf\n' >> "$AST_DIR/pjsip.conf"
    log "خط '#include pjsip_radio.conf' به انتهای pjsip.conf اضافه شد"
  else
    warn "include از قبل موجود بود؛ دست نخورد"
  fi
else
  warn "$AST_DIR/pjsip.conf پیدا نشد — خط '#include pjsip_radio.conf' را دستی اضافه کنید"
fi

# ---------- 4) پرامپت‌های منو (تبدیل خودکار wav -> sln 8kHz mono) ----------
log "نصب/تبدیل پرامپت‌های منو..."
mkdir -p "$SOUNDS/radio" "$SOUNDS/radiomusic"
install_prompt() {  # <src-wav-in-prompts/>  <dest-path-without-ext>
  local src="$SCRIPT_DIR/prompts/$1" dst="$SOUNDS/$2.sln"
  if [ -f "$src" ]; then
    if ffmpeg -y -loglevel error -i "$src" -ar 8000 -ac 1 -f s16le "$dst"; then
      log "پرامپت نصب شد: $dst"
    else
      warn "تبدیل ناموفق: $src"
    fi
  elif [ ! -f "$dst" ] && [ ! -f "$SOUNDS/$2.slin" ]; then
    warn "پرامپت موجود نیست: $src"
  fi
}
install_prompt "welcome1-first.wav"  "radio/welcome"        # منوی اصلی
install_prompt "list-national.wav"   "radio/list-national"  # فهرست شبکه‌های سراسری (کلید ۲)
install_prompt "list-province.wav"   "radio/list-province"  # فهرست استان‌ها (کلید ۵)
install_prompt "list-foreign.wav"    "radio/list-foreign"   # فهرست خارج از کشور (کلید ۷)
install_prompt "welcome2-musics.wav" "radiomusic/welcome"  # منوی رادیو موزیک (صفحه ۱)
# صفحهٔ ۲ موزیک (کلید *): تا وقتی پرامپت اختصاصی نساخته‌اید همان صفحهٔ ۱ پخش می‌شود
install_prompt "welcome2-musics.wav" "radiomusic/welcome2"
chown -R "asterisk:$AST_GROUP" "$SOUNDS/radio" "$SOUNDS/radiomusic" 2>/dev/null || true

# ---------- 5) systemd ----------
log "نصب سرویس systemd..."
PYBIN="$(command -v python3)"
install -m 0644 "$SCRIPT_DIR/radio-ari.service" /etc/systemd/system/radio-ari.service
# مسیر واقعی python3 را در سرویس قرار بده
sed -i "s#^ExecStart=.*#ExecStart=${PYBIN} ${APP_DIR}/radio_ari.py#" \
  /etc/systemd/system/radio-ari.service
systemctl daemon-reload
systemctl enable radio-ari >/dev/null 2>&1 || true

# ---------- 6) ری‌لود Asterisk ----------
if command -v asterisk >/dev/null; then
  log "ری‌لود Asterisk..."
  asterisk -rx "module reload res_http_websocket.so" >/dev/null 2>&1 || true
  asterisk -rx "core reload" >/dev/null 2>&1 || true
  asterisk -rx "pjsip reload" >/dev/null 2>&1 || true
  echo "----- ari show status -----"
  asterisk -rx "ari show status" || warn "ARI هنوز فعال نیست؛ ari.conf/http.conf را چک کنید"
  echo "----- pjsip show registrations -----"
  asterisk -rx "pjsip show registrations" || warn "ترانک pjsip لود نشد؛ pjsip_radio.conf را چک کنید"
fi

# ---------- 7) استارت دیمن ----------
log "استارت دیمن radio-ari..."
systemctl restart radio-ari
sleep 1
systemctl --no-pager --full status radio-ari || true

cat <<EOF

============================================================
 نصب تمام شد.
 - لاگ زنده:        journalctl -u radio-ari -f
 - تست ARI:         curl -u radio:ChangeMe_StrongPass http://127.0.0.1:8088/ari/asterisk/info
 - وضعیت ترانک:     asterisk -rx "pjsip show registrations"
                    (باید Registered باشد)  —  دیباگ: asterisk -rx "pjsip set logger on"
 - اگر رمز SIP اعمال نشد:  sudo SIP_SECRET='...' bash deploy.sh
 - اگر رمز ARI را در ari.conf عوض کردید، حتماً ARI_PASS در
   $APP_DIR/radio_ari.py را هم همان کنید و سرویس را restart کنید.
============================================================
EOF
