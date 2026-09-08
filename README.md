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

## فایل‌های پرامپت
پرامپت‌های منو **داخل ریپو** هستند (`prompts/*.wav`) و `deploy.sh` خودش آن‌ها را
به `slin` 8kHz تبدیل و نصب می‌کند:

| فایل ریپو | نصب می‌شود در | نقش |
|-----------|--------------|-----|
| `prompts/welcome1-first.wav`  | `.../sounds/radio/welcome.sln`       | منوی اصلی |
| `prompts/welcome2-musics.wav` | `.../sounds/radiomusic/welcome.sln`  | منوی رادیو موزیک (صفحه ۱) |
| `prompts/welcome2-musics.wav` | `.../sounds/radiomusic/welcome2.sln` | صفحهٔ ۲ موزیک (کلید `*`) — تا ساخت پرامپت اختصاصی همان صفحهٔ ۱ |

برای عوض‌کردن صداها کافی است فایل‌های `prompts/*.wav` را جایگزین و دوباره
`deploy.sh` را اجرا کنید. در کد به‌صورت `sound:radio/welcome` (بدون پسوند) ارجاع شده.

## ترانک ورودی (PJSIP)
ترانک provider در فایل **مستقل** `pjsip_radio.conf` تعریف شده و با یک
`#include pjsip_radio.conf` به `pjsip.conf` وصل می‌شود — **هیچ بخش موجودی
(transport/global/endpointهای سرویس‌های دیگر) تغییر نمی‌کند.** همهٔ آبجکت‌ها
پیشوند `radiotrunk-` دارند و تماس‌های ورودی این ترانک فقط وارد context
جدا و مستقلِ `[from-trunk-1637]` (در `extensions_radio.conf`) ⇒ `Stasis(radio_app)`
می‌شوند.

- رمز SIP در فایل، placeholder (`__SIP_SECRET__`) است.
  `deploy.sh` را چنین اجرا کنید تا جایگزین شود:
  ```bash
  sudo SIP_SECRET='Salam#123.' bash deploy.sh
  ```
- قبل از دیپلوی، خط `transport = transport-udp` را با نام transport واقعی سرور
  تطبیق دهید: `asterisk -rx "pjsip show transports"`.
- بررسی رجیستر: `asterisk -rx "pjsip show registrations"` (باید `Registered`).

## ساختار منو (همان طرح شما)
```
1637
└── منوی اصلی (radio/welcome)
    ├── 2..8 → رادیوهای ایران‌صدا/فردا
    ├── *    → ورود فرکانس FM (مثلاً 1040# = رادیو پیام روی ۱۰۴.۰)
    └── 1,0 (یعنی «10») → رادیو موزیک (radiomusic/welcome)
              ├── 1..9 → ایستگاه ۱..۹
              ├── *    → صفحه ۲ (radiomusic/welcome2): 1..9 → ایستگاه ۱۰..۱۸
              └── 0    → بازگشت به منوی اصلی
هنگام پخش هر رادیو:  0 → بازگشت به منوی مبدأ
```
> نکته دربارهٔ «10»: چون DTMF تک‌رقمی می‌آید، در منوی اصلی با فشردن `1`
> یک تایمر ۲ ثانیه‌ای فعال می‌شود؛ اگر `0` بعدش بیاید ⇒ رادیو موزیک.

## شماره‌گیری با فرکانس FM
در منوی اصلی `*` را بزنید و فرکانس ایستگاه را وارد کنید؛ با `#` تأیید کنید یا
۲.۵ ثانیه صبر کنید (چهار رقم خودکار تأیید می‌شود). `*` دوباره = انصراف.

| ورودی | یعنی | ایستگاه |
|-------|------|---------|
| `1040` یا `104` | ۱۰۴.۰ | رادیو پیام |
| `880` یا `88`   | ۸۸.۰  | رادیو جوان |
| `1015`          | ۱۰۱.۵ | رادیو تلاوت |

این قابلیت **دریافت رادیویی نیست**؛ فرکانس فقط به‌عنوان «شمارهٔ ایستگاه» به کار
می‌رود و جدول `FM_TEHRAN` در `radio_ari.py` آن را به استریم اینترنتی همان شبکه
در ایران‌صدا نگاشت می‌کند. ۱۸ شبکه و ۴۶ فرکانس (فرستنده‌های برج میلاد، لتیان،
کرج، قم و جام‌جم) پوشش داده شده‌اند؛ منبع فرکانس‌ها: `worldradiomap.com/ir/tehran`.
اگر فرکانس واردشده تا ۰.۲ مگاهرتز با یک ایستگاه فاصله داشته باشد، به همان
ایستگاه گرد می‌شود. شبکه‌های بدون استریم اینترنتی (خانواده ۸۹.۵، مقاومت ۹۵.۵،
البرز ۹۴.۹، قم ۹۴.۵) در جدول نیستند.

> برای تیون واقعی روی موج FM به سخت‌افزار SDR نیاز است (مثلاً دانگل RTL-SDR و
> `rtl_fm -f 104.0M ... | ffmpeg`)؛ آن روش به آنتن، بودن در برد فرستنده و یک
> دانگل به‌ازای هر فرکانس هم‌زمان نیاز دارد.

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
ffmpeg تنها هنگام انتخاب ایستگاه spawn می‌شود.

## معماری صوت (نسخهٔ بهینه‌شده)
- **یک ffmpeg مشترک به‌ازای هر URL ایستگاه.** چند تماس‌گیرنده روی یک ایستگاه، همگی
  از یک بافر broadcast مشترک می‌خوانند (هر تماس یک مکان‌نمای خواندن مستقل دارد).
  ۵ نفر روی یک ایستگاه = **۱** پروسهٔ ffmpeg، نه ۵ تا.
- **linger:** با رفتن آخرین شنونده، ffmpeg تا ۱۵ ثانیه زنده می‌ماند تا پرش سریع
  بین ایستگاه‌ها هزینهٔ راه‌اندازی مجدد نداشته باشد؛ بعد از آن kill و reap می‌شود
  (بدون زامبی).
- **ناظر ffmpeg:** اگر ffmpeg به‌خاطر قطعی شبکه/CDN بمیرد، یک نخ ناظر آن را
  تشخیص می‌دهد و با backoff (۱s/۲s/۵s) دوباره spawn می‌کند؛ خطاهای ffmpeg در
  journald لاگ می‌شوند.
- **بافر ضدلرزش:** سگمنت‌های HLS این منابع ۶ ثانیه (radiomusic) تا ۱۰ ثانیه
  (ایران‌صدا) هستند و ffmpeg هر سگمنت را یک‌جا بیرون می‌دهد، نه قطره‌قطره. پس
  پیش‌بافر باید از یک سگمنت بزرگ‌تر باشد وگرنه بین دو سگمنت بافر خالی می‌شود و
  صدا تیکه‌تیکه می‌شود. پیش‌فرض‌ها در `radio_ari.py`: `PREBUFFER_SEC=8`،
  `RESUME_SEC=6` (بعد از underrun)، `MAX_BUFFER_SEC=90`. تأخیر نسبت به پخش زنده
  برای رادیو اهمیتی ندارد، پس ffmpeg با `-live_start_index -3` از سه سگمنت
  عقب‌تر شروع می‌کند تا بافر بلافاصله پر شود.
- **خاموشی تمیز:** روی `SIGTERM` همهٔ تماس‌ها و پروسه‌های ffmpeg مرتب بسته می‌شوند.
- **سقف تماس هم‌زمان:** `MAX_SESSIONS` (پیش‌فرض ۱۰) در `radio_ari.py`.
