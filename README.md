# Radio_Stream — رادیو IVR با ARI

پخش زنده رادیو اینترنتی (HLS) روی کانال تماس از طریق **ARI + externalMedia (AudioSocket)**.
بدون MusicOnHold، بدون pre-start، CPU در حالت بی‌تماس ≈ صفر.

## نصب سریع (روی سرور Debian + Asterisk 20.x)
```bash
git clone https://github.com/<USER>/Radio_Stream.git
cd Radio_Stream
sudo bash deploy.sh
```
`deploy.sh` پیش‌نیازها را نصب می‌کند، کانفیگ‌ها را (با بکاپ) کپی می‌کند،
`extensions_radio.conf` را با `#include` امن اضافه می‌کند، سرویس systemd را
نصب و استارت می‌کند، و Asterisk را reload می‌کند. تنها کاری که خودتان باید
بکنید اضافه‌کردن فایل‌های پرامپت `.sln` است (بخش «فایل‌های پرامپت» پایین‌تر).

## چرا این روش جواب می‌دهد؟
- `play` در ARI فقط فایل ثابت پخش می‌کند ⇒ برای استریم زنده مناسب نیست.
- `externalMedia` با `encapsulation=audiosocket` یک کانال می‌سازد که Asterisk
  به‌صورت کلاینت TCP به دیمن پایتون وصل می‌شود؛ ما فریم‌های PCM زنده را
  روی همان سوکت می‌نویسیم و Asterisk آن را داخل bridge به تماس‌گیرنده می‌رساند.
- منوها با `play` (فایل‌های آماده) پخش می‌شوند؛ DTMF از طریق WebSocket می‌آید.

## معماری
```
تماس → Stasis(radio_app)
        → StasisStart → پخش منوی اصلی (radio/welcome)
        → DTMF → انتخاب رادیو:
              mixing bridge ← caller
              mixing bridge ← externalMedia(audiosocket)
              ffmpeg(HLS → slin8k) → AudioSocket → Asterisk → caller
        → DTMF 0 → teardown رادیو، بازگشت به منوی قبلی
        → Hangup/StasisEnd → cleanup کامل (kill ffmpeg)
```

## پیش‌نیازها
```bash
apt install ffmpeg python3 python3-pip
pip3 install requests websocket-client
```
ماژول‌های لازم Asterisk (معمولاً پیش‌فرض لود هستند):
`res_ari`, `res_ari_channels`, `res_ari_bridges`, `res_ari_events`,
`res_stasis`, `res_audiosocket`, `chan_audiosocket`.
بررسی:
```
asterisk -rx "module show like audiosocket"
asterisk -rx "module show like res_ari"
```

## نصب کانفیگ‌ها
```bash
cp http.conf          /etc/asterisk/http.conf
cp ari.conf           /etc/asterisk/ari.conf
cp musiconhold.conf   /etc/asterisk/musiconhold.conf
# بخش [radio-ivr] را به extensions.conf خود اضافه/ادغام کنید

asterisk -rx "module reload res_http_websocket.so"
asterisk -rx "core reload"
asterisk -rx "ari show status"        # باید enabled و user=radio را نشان دهد
```

## نصب دیمن
```bash
mkdir -p /opt/radio
cp radio_ari.py /opt/radio/
# رمز ARI_PASS داخل radio_ari.py را با ari.conf یکی کنید
cp radio-ari.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now radio-ari
journalctl -u radio-ari -f
```

## فایل‌های پرامپت (مهم)
فایل‌های صوتی منو باید signed-linear 8kHz باشند و در مسیر sounds قرار گیرند.
Asterisk پسوند خام slin را به‌صورت `.sln` می‌شناسد (نه `.slin`). پس:
```bash
mkdir -p /var/lib/asterisk/sounds/radio /var/lib/asterisk/sounds/radiomusic
# نمونه ساخت از یک فایل دلخواه:
ffmpeg -i welcome.mp3   -ar 8000 -ac 1 -f s16le /var/lib/asterisk/sounds/radio/welcome.sln
ffmpeg -i music1.mp3    -ar 8000 -ac 1 -f s16le /var/lib/asterisk/sounds/radiomusic/welcome.sln
ffmpeg -i music2.mp3    -ar 8000 -ac 1 -f s16le /var/lib/asterisk/sounds/radiomusic/welcome2.sln
chown -R asterisk:asterisk /var/lib/asterisk/sounds/radio /var/lib/asterisk/sounds/radiomusic
```
در کد به‌صورت `sound:radio/welcome` ارجاع داده شده (بدون پسوند).
اگر فایل‌های فعلی شما `.slin` هستند، یا rename به `.sln` کنید یا در
`format_pcm` پسوند را تطبیق دهید.

## ساختار منو (همان طرح شما)
```
1637
└── منوی اصلی (radio/welcome)
    ├── 2..8 → رادیوهای ایران‌صدا/فردا
    └── 1,0 (یعنی «10») → رادیو موزیک (radiomusic/welcome)
              ├── 1..9 → ایستگاه ۱..۹
              ├── *    → صفحه ۲ (radiomusic/welcome2): 1..9 → ایستگاه ۱۰..۱۸
              └── 0    → بازگشت به منوی اصلی
هنگام پخش هر رادیو:  0 → بازگشت به منوی مبدأ
```
> نکته دربارهٔ «10»: چون DTMF تک‌رقمی می‌آید، در منوی اصلی با فشردن `1`
> یک تایمر ۲ ثانیه‌ای فعال می‌شود؛ اگر `0` بعدش بیاید ⇒ رادیو موزیک.

## تست سریع
```bash
# ARI سالم است؟
curl -u radio:ChangeMe_StrongPass http://127.0.0.1:8088/ari/asterisk/info

# یک رادیو با ffmpeg مستقیم (بدون Asterisk) دیکد می‌شود؟
ffmpeg -user_agent "Mozilla/5.0" -headers $'Referer: http://radio.iranseda.ir/\r\n' \
  -i "http://s3.cdn1.iranseda.ir:1935/liveedge/radio-avaa/playlist.m3u8" \
  -t 5 -f s16le -ar 8000 -ac 1 - | wc -c     # باید >0 باشد
```

## CPU بی‌تماس
دیمن فقط یک WebSocket باز و یک سوکت TCP در حال listen نگه می‌دارد.
ffmpeg تنها هنگام انتخاب ایستگاه spawn و هنگام بازگشت/قطع kill می‌شود.
