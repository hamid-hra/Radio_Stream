#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
radio_ari.py  —  Asterisk 20.9 ARI radio IVR daemon
--------------------------------------------------------------------
پخش زنده رادیو اینترنتی (HLS) روی کانال تماس از طریق ARI + AudioSocket.

ایده اصلی:
  - منوها با ARI `play` (فایل‌های آماده) پخش می‌شوند.
  - برای پخش *زنده* رادیو، تماس‌گیرنده داخل یک mixing bridge قرار می‌گیرد
    و یک کانال externalMedia از نوع audiosocket هم به همان bridge اضافه می‌شود.
  - Asterisk به سرور TCP AudioSocket این برنامه وصل می‌شود؛ ما فریم‌های
    PCM (slin 8kHz mono, 20ms = 320 بایت) را روی همان سوکت می‌نویسیم و
    Asterisk آن را به تماس‌گیرنده می‌رساند.
  - دیکد HLS کاملاً به عهده ffmpeg است.

معماری صوت (نسخهٔ بهینه):
  - به‌ازای هر «URL ایستگاه» فقط **یک** پروسهٔ ffmpeg اجرا می‌شود (StationSource).
    چند تماس‌گیرنده روی یک ایستگاه، همگی از یک بافر broadcast مشترک می‌خوانند
    (هر تماس یک Subscriber با مکان‌نمای خواندن مستقل).
  - با رفتن آخرین شنونده، ffmpeg بعد از SOURCE_LINGER ثانیه kill می‌شود تا
    پرش سریع بین ایستگاه‌ها هزینهٔ راه‌اندازی مجدد نداشته باشد.
  - یک نخ ناظر مرگ ffmpeg را تشخیص می‌دهد و با backoff دوباره spawn می‌کند.

نیازمندی‌ها:  python3, requests, websocket-client, ffmpeg
هیچ پروسه‌ای قبل از تماس اجرا نمی‌شود.
"""

import json
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid

import requests
import websocket  # websocket-client

# ===================== تنظیمات =====================
ARI_BASE   = "http://127.0.0.1:8088/ari"
ARI_WS     = "ws://127.0.0.1:8088/ari/events"
ARI_USER   = "radio"
ARI_PASS   = "ChangeMe_StrongPass"      # باید با ari.conf یکی باشد
APP_NAME   = "radio_app"

AS_HOST    = "127.0.0.1"                  # آدرسی که Asterisk به آن AudioSocket وصل می‌شود
AS_PORT    = 9092

MAX_SESSIONS = 10                         # سقف تماس هم‌زمان (هدف بار ~۵)

# هدرهای لازم برای CDN ایران‌صدا
IRANSEDA_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer":    "http://radio.iranseda.ir/",
}

# رادیو موزیک: ۱۸ ایستگاه (صفحه۱ = ایندکس 0..8 ، صفحه۲ = ایندکس 9..17)
MUSIC_BASE = "https://api.radiomusic.app/v3/{}/radio_live.m3u8"
MUSIC_STATIONS = [
    ("remix",      MUSIC_BASE.format("Mix")),
    ("dance",      MUSIC_BASE.format("Dance")),
    ("goodfeel",   MUSIC_BASE.format("GoodFeeling")),
    ("javani",     MUSIC_BASE.format("Javani")),
    ("couple",     MUSIC_BASE.format("Couple")),
    ("love",       MUSIC_BASE.format("Love")),
    ("romantic",   MUSIC_BASE.format("Romantic")),
    ("cafe",       MUSIC_BASE.format("Cafe")),
    ("melo",       MUSIC_BASE.format("MeloMusic")),
    ("iran",       MUSIC_BASE.format("Iran")),
    ("nostalgy",   MUSIC_BASE.format("Nostalogy")),
    ("borodo",     MUSIC_BASE.format("BorodoRadio")),
    ("relax",      MUSIC_BASE.format("Relax")),
    ("namzadi",    MUSIC_BASE.format("Namzadi")),
    ("classic",    MUSIC_BASE.format("Classic")),
    ("sonati",     MUSIC_BASE.format("Sonati")),
    ("koodakaneh", MUSIC_BASE.format("Koodakaneh")),
    ("mazhabi",    MUSIC_BASE.format("Mazhabi")),
]

# ============================================================================
#  کاتالوگ ایستگاه‌ها  (همه در 2026-09-09 تست و تأیید شده‌اند)
#     2NN -> شبکه‌های سراسری      (NATIONAL)
#     5NN -> شبکه‌های استانی      (PROVINCIAL)
#     7NN -> فارسی‌زبانِ خارج     (FOREIGN)
#  آدرس‌های استانی روی altcdn.iranseda.ir که سایت می‌دهد کار نمی‌کنند
#  (آن هاست اصلاً DNS ندارد)؛ مسیر درست liveedgeProvincial روی همان CDN ملی است.
# ============================================================================
NAT_TPL  = "http://{}.iranseda.ir:1935/liveedge/{}/playlist.m3u8"
PROV_TPL = "http://{}.iranseda.ir:1935/liveedgeProvincial/{}/playlist.m3u8"

# (نام فارسی، slug، هاست CDN)
NATIONAL = [
    ("خبر", "radio-monasebati", "s1.cdn1"),
    ("ایران", "radio-iran", "s1.cdn1"),
    ("پیام", "radio-payam", "s1.cdn1"),
    ("جوان", "radio-javan", "s1.cdn1"),
    ("فرهنگ", "radio-farhang", "s1.cdn1"),
    ("معارف", "radio-maaref", "s1.cdn1"),
    ("قرآن", "radio-quran", "s1.cdn1"),
    ("سلامت", "radio-salamat", "s1.cdn1"),
    ("ورزش", "radio-varzesh", "s1.cdn1"),
    ("تهران", "radio-tehran", "s1.cdn1"),
    ("آوا", "radio-avaa", "s1.cdn1"),
    ("نمایش", "radio-namayesh", "s1.cdn1"),
    ("صبا", "radio-saba", "s1.cdn1"),
    ("گفت و گو", "radio-goftego", "s1.cdn1"),
    ("اقتصاد", "radio-eghtesad", "s1.cdn1"),
    ("تلاوت", "radio-talavat", "s1.cdn1"),
    ("ترتیل", "radio-tartil", "s1.cdn1"),
    ("زیارت", "radio-ziarat", "s1.cdn1"),
    ("بانوان", "radio-banovan", "s1.cdn1"),
    ("انگلیسی", "radio-english", "s1.cdn1"),
    ("عربی", "radio-arabic", "s1.cdn1"),
]

PROVINCIAL = [
    ("آبادان", "radio-abadan", "s1.cdn1"),
    ("آذربایجان شرقی", "radio-azarsharghi", "s1.cdn1"),
    ("آذربایجان غربی", "radio-azargharbi", "s1.cdn1"),
    ("اردبیل", "radio-ardebil", "s1.cdn1"),
    ("اصفهان", "radio-esfahan", "s1.cdn1"),
    ("البرز", "radio-alborz", "s1.cdn1"),
    ("ایلام", "radio-ilam", "s1.cdn1"),
    ("بوشهر", "radio-booshehr", "s1.cdn1"),
    ("خراسان جنوبی", "radio-khorasanjonoobi", "s1.cdn1"),
    ("خراسان رضوی", "radio-khorasanrazavi", "s1.cdn1"),
    ("خراسان شمالی", "radio-khorasanshomali", "s1.cdn1"),
    ("خوزستان", "radio-khoozestan", "s1.cdn1"),
    ("زابل", "radio-zabol", "s1.cdn1"),
    ("زنجان", "radio-zanjan", "s1.cdn1"),
    ("سمنان", "radio-semnan", "s1.cdn1"),
    ("سیستان و بلوچستان", "radio-zahedan", "s1.cdn1"),
    ("فارس", "radio-fars", "s1.cdn1"),
    ("قزوین", "radio-qazvin", "s1.cdn1"),
    ("قم", "radio-qom", "s1.cdn1"),
    ("لرستان", "radio-lorestan", "s1.cdn1"),
    ("مازندران", "radio-mazandaran", "s1.cdn1"),
    ("مرکزی", "radio-markazi", "s1.cdn1"),
    ("مهاباد", "radio-mahabad", "s1.cdn1"),
    ("هرمزگان", "radio-hormozgan", "s1.cdn1"),
    ("همدان", "radio-hamedan", "s1.cdn1"),
    ("چهارمحال و بختیاری", "radio-charmahal", "s1.cdn1"),
    ("کاشان", "radio-kashan", "s1.cdn1"),
    ("کردستان", "radio-kordestan", "s1.cdn1"),
    ("کرمان", "radio-kerman", "s1.cdn1"),
    ("کرمانشاه", "radio-kermanshah", "s1.cdn1"),
    ("کهگیلویه و بویراحمد", "radio-yasuj", "s1.cdn1"),
    ("کیش", "radio-kish", "s1.cdn1"),
    ("گلستان", "radio-golestan", "s1.cdn1"),
    ("گیلان", "radio-gilan", "s1.cdn1"),
    ("یزد", "radio-yazd", "s1.cdn1"),
]

# شبکه‌های فارسی‌زبان خارج از کشور (منبع: radio-browser.info) — استریم مستقیم
# MP3/AAC هستند، نه HLS، پس تقریباً آنی شروع می‌شوند.
FOREIGN = [
    ("ایران اینترنشنال", "https://stream.radiojar.com/iintl_c"),
    ("رادیو نواهنگ", "https://navairan.com/;stream.nsv"),
    ("رادیو فردا", "http://rfe21.akacast.akamaistream.net/7/751/437779/v1/ibb.akacast.akamaistream.net/rfe21"),
    ("رادیو سرچشمه", "http://sarcheshmeh.icdndhcp.com:18452/stream"),
    ("رادیو یار", "https://shoutcast.glwiz.com/RadioYAR.mp3"),
    ("ایران آن ایر", "http://ice41.securenetsystems.net/KIRN"),
    ("زن زندگی آزادی", "https://listen.radioking.com/radio/526993/stream/585379"),
    ("رادیو فاز", "https://free.rcast.net/230792"),
]

NATIONAL_BY_CODE   = {f"{i:02d}": (fa, NAT_TPL.format(h, slug), True)
                      for i, (fa, slug, h) in enumerate(NATIONAL, 1) if h}
PROVINCIAL_BY_CODE = {f"{i:02d}": (fa, PROV_TPL.format(h, slug), True)
                      for i, (fa, slug, h) in enumerate(PROVINCIAL, 1) if h}
FOREIGN_BY_CODE    = {f"{i:02d}": (fa, url, False)
                      for i, (fa, url) in enumerate(FOREIGN, 1)}

NEWS_CODE = "01"          # شبکه خبر — با کلید ۳ مستقیم در دسترس است

# ---- شماره‌گیری با فرکانس FM ----
# در منوی اصلی «*» را بزنید، بعد فرکانس را وارد کنید: 1040 یا 104 یا 88 و بعد «#».
# فرکانس‌ها از فرستنده‌های تهران و اطراف (برج میلاد، لتیان، کرج، قم، جام‌جم)
# گرفته شده‌اند؛ منبع: worldradiomap.com/ir/tehran
# نکته: رادیو خانواده (89.5)، مقاومت (95.5)، البرز (94.9) و قم (94.5) استریم
# اینترنتی در liveedge ایران‌صدا ندارند و عمداً در جدول نیستند.
IRANSEDA_LIVE = "http://s1.cdn1.iranseda.ir:1935/liveedge/{}/playlist.m3u8"
# (همان هاستِ NAT_TPL — تا فرکانس و کد شبکه به یک URL برسند و ffmpeg مشترک شود)

FM_TEHRAN = [
    # (نام ایستگاه در ایران‌صدا، فرکانس‌ها بر حسب مگاهرتز)
    ("radio-javan",    [87.8, 88.0, 88.5, 88.9]),
    ("radio-iran",     [90.0, 90.5, 90.9]),
    ("radio-english",  [91.3, 91.5]),                      # «Iran Radio» — تأیید نشده
    ("radio-varzesh",  [91.8, 92.0, 92.5, 92.9]),
    ("radio-avaa",     [93.5]),
    ("radio-tehran",   [94.0, 95.0]),
    ("radio-maaref",   [95.8, 96.0, 96.5, 96.9]),
    ("radio-arabic",   [97.5, 99.1]),
    ("radio-eghtesad", [98.0, 98.9]),
    ("radio-tartil",   [99.5]),
    ("radio-quran",    [99.8, 100.0, 100.5, 100.9]),
    ("radio-talavat",  [101.5]),
    ("radio-salamat",  [102.0, 102.5, 102.9]),
    ("radio-goftego",  [103.5]),
    ("radio-payam",    [103.8, 104.0, 104.5, 104.7, 104.9]),
    ("radio-saba",     [105.5]),
    ("radio-farhang",  [105.8, 106.0, 106.5, 106.7, 106.9]),
    ("radio-namayesh", [107.5]),
]

# کلید = فرکانس × ۱۰ (مثلاً 104.0 -> 1040)
FM_INDEX = {int(round(f * 10)): name for name, freqs in FM_TEHRAN for f in freqs}

# slug -> نام فارسی، تا یک ایستگاه در فرکانس و در کد شبکه یک اسم داشته باشد
SLUG_FA = {slug: fa for fa, slug, _h in NATIONAL}

FM_BAND        = (875, 1080)   # باند FM: ۸۷.۵ تا ۱۰۸.۰ مگاهرتز (بر حسب کلید)
FREQ_TIMEOUT   = 4.0           # مهلت بین ارقام فرکانس (ثانیه)
MAIN_INTERDIGIT = 3.5          # مهلت بین ارقام در منوی اصلی (شماره‌گیری همپوشان)
FREQ_TOLERANCE = 2             # تا ۰.۲ مگاهرتز خطا را به نزدیک‌ترین ایستگاه گرد کن


def fm_lookup(digits):
    """«1040» یا «104» یا «88» -> (name, url, need_headers) و در صورت نبود None."""
    if not digits.isdigit() or not (2 <= len(digits) <= 4):
        return None
    n = int(digits)
    for key in (n, n * 10):          # «880» همان ۸۸.۰ است، ولی «104» یعنی ۱۰۴.۰
        if not (FM_BAND[0] <= key <= FM_BAND[1]):
            continue
        if key not in FM_INDEX:
            near = min(FM_INDEX, key=lambda k: abs(k - key))
            if abs(near - key) > FREQ_TOLERANCE:
                continue
            key = near
        slug = FM_INDEX[key]
        return SLUG_FA.get(slug, slug), IRANSEDA_LIVE.format(slug), True
    return None


# نام فایل‌های پرامپت (در /var/lib/asterisk/sounds/ ، فرمت .sln/8kHz)
PROMPT_MAIN   = "radio/welcome"
PROMPT_MUSIC1 = "radiomusic/welcome"
PROMPT_MUSIC2 = "radiomusic/welcome2"
PROMPT_FREQ   = None        # اگر پرامپت «فرکانس را وارد کنید» ساختید اینجا بگذارید
# پرامپت‌های «لیست کدها». اگر ضبط نکردید None بگذارید؛ آن‌وقت فشردن تنهای
# ۲/۵/۷ فقط منوی اصلی را دوباره پخش می‌کند.
PROMPT_NATIONAL = "radio/list-national"     # لیست کد شبکه‌های سراسری
PROMPT_PROVINCE = "radio/list-province"     # لیست کد استان‌ها
PROMPT_FOREIGN  = "radio/list-foreign"      # لیست کد شبکه‌های خارج

# ---- ثابت‌های AudioSocket / صوت ----
FRAME_BYTES   = 320          # 20ms * 8000Hz * 2byte
FRAME_SEC     = 0.020
SILENCE       = b"\x00" * FRAME_BYTES
BYTES_PER_SEC = 16000        # 8000Hz * 2byte (mono s16le)

# سگمنت‌های HLS این منابع ۶ ثانیه (radiomusic) تا ۱۰ ثانیه (ایران‌صدا) هستند و
# ffmpeg هر سگمنت را یک‌جا و با سرعت دانلود بیرون می‌دهد، نه قطره‌قطره. پس عمق
# بافر حتماً باید از یک سگمنت بیشتر باشد؛ وگرنه بین دو سگمنت بافر خالی می‌شود و
# صدا تیکه‌تیکه می‌شود. تأخیر نسبت به پخش زنده برای رادیو اهمیتی ندارد.
PREBUFFER_SEC  = 8.0      # قبل از شروع پخش این‌قدر صدا جمع کن
RESUME_SEC     = 6.0      # بعد از underrun/respawn دوباره این‌قدر جمع کن
MAX_DEPTH_SEC  = 45.0     # سقف عقب‌ماندگی از لبهٔ بافر (شیر اطمینان برست)
MAX_BUFFER_SEC = 90.0     # سقف بافر broadcast مشترک (~۱.۴ مگابایت به ازای هر ایستگاه)
HLS_START_INDEX = "-3"    # از ۳ سگمنت عقب‌تر شروع کن تا بافر بلافاصله پر شود

PREBUFFER_BYTES = int(BYTES_PER_SEC * PREBUFFER_SEC)
RESUME_BYTES    = int(BYTES_PER_SEC * RESUME_SEC)
MAX_DEPTH_BYTES = int(BYTES_PER_SEC * MAX_DEPTH_SEC)
MAX_BUFFER      = int(BYTES_PER_SEC * MAX_BUFFER_SEC)

# (TEN_TIMEOUT حذف شد — جایش MAIN_INTERDIGIT برای شماره‌گیری همپوشان)
SOURCE_LINGER = 15.0        # نگه‌داشتن ffmpeg بعد از رفتن آخرین شنونده
FF_BACKOFF    = (1, 2, 5)   # backoff ری‌اسپاون ffmpeg (ثانیه)
AS_RECV_TIMEOUT = 30        # timeout سوکت AudioSocket

K_HANGUP = 0x00
K_ID     = 0x01
K_DTMF   = 0x03
K_AUDIO  = 0x10
K_ERROR  = 0xff

_shutdown = threading.Event()


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def recv_exact(sock, n):
    """n بایت دقیق بخوان. None یعنی EOF/خطا. socket.timeout را بالا می‌دهد."""
    buf = bytearray()
    while len(buf) < n:
        try:
            chunk = sock.recv(n - len(buf))
        except socket.timeout:
            raise
        except OSError:
            return None
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def as_send_audio(sock, pcm):
    n = len(pcm)
    sock.sendall(bytes([K_AUDIO, (n >> 8) & 0xFF, n & 0xFF]) + pcm)


# ===================== StationSource (ffmpeg مشترک -> بافر broadcast) =====================
class StationSource:
    """
    یک پروسهٔ ffmpeg برای یک URL؛ خروجی PCM در یک بافر حلقوی مشترک نگه‌داری
    می‌شود و چند Subscriber هم‌زمان از آن می‌خوانند.
    """

    def __init__(self, app, name, url, headers):
        self.app = app
        self.name = name
        self.url = url
        self.headers = headers
        self.buf = bytearray()
        self.total = 0                      # مجموع بایت‌هایی که تا کنون تولید شده (offset مطلق انتهای بافر)
        self.lock = threading.Lock()
        self.subs = set()                   # مجموعهٔ Subscriberها
        self.running = True
        self.proc = None
        self.spawns = 0
        self.linger_timer = None

    # ---------- چرخهٔ حیات ffmpeg ----------
    def start(self):
        self._spawn()                       # ممکن است استثنا بدهد (ffmpeg نصب نیست و...)
        t = threading.Thread(target=self._supervisor, daemon=True)
        t.start()

    def _spawn(self):
        cmd = ["ffmpeg", "-nostdin", "-loglevel", "error"]
        if self.headers:
            cmd += ["-user_agent", self.headers["User-Agent"],
                    "-headers", f"Referer: {self.headers['Referer']}\r\n"]
        cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
        if ".m3u8" in self.url:
            cmd += ["-live_start_index", HLS_START_INDEX]
        cmd += [
            "-fflags", "nobuffer",
            "-i", self.url,
            "-vn",
            "-f", "s16le", "-ar", "8000", "-ac", "1", "-acodec", "pcm_s16le",
            "pipe:1",
        ]
        self.spawns += 1
        log(f"ffmpeg start: {self.name} (spawn #{self.spawns})")
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
        )
        p = self.proc
        threading.Thread(target=self._reader, args=(p,), daemon=True).start()
        threading.Thread(target=self._stderr_pump, args=(p,), daemon=True).start()

    def _reader(self, proc):
        stdout = proc.stdout
        while self.running and proc is self.proc:
            try:
                data = stdout.read(4096)
            except Exception:
                break
            if not data:
                break
            with self.lock:
                self.buf.extend(data)
                self.total += len(data)
                extra = len(self.buf) - MAX_BUFFER
                if extra > 0:
                    del self.buf[:extra]

    def _stderr_pump(self, proc):
        try:
            for raw in iter(proc.stderr.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip()
                if line:
                    log(f"[ffmpeg {self.name}]", line)
        except Exception:
            pass

    def _supervisor(self):
        backoff = 0
        while self.running:
            time.sleep(1.0)
            if not self.running:
                break
            p = self.proc
            if p is None:
                continue
            if p.poll() is None:
                backoff = 0
                continue
            # ffmpeg مرده — reap و ری‌اسپاون با backoff
            try:
                p.wait(timeout=1)
            except Exception:
                pass
            if not self.running:
                break
            delay = FF_BACKOFF[min(backoff, len(FF_BACKOFF) - 1)]
            backoff += 1
            log(f"ffmpeg '{self.name}' died (rc={p.returncode}); respawn in {delay}s")
            time.sleep(delay)
            if not self.running:
                break
            with self.lock:
                self.buf.clear()            # شنونده‌ها دوباره پیش‌بافر تازه بگیرند
            try:
                self._spawn()
            except Exception as e:
                log(f"respawn '{self.name}' failed:", e)

    def stop(self):
        self.running = False
        if self.linger_timer is not None:
            try:
                self.linger_timer.cancel()
            except Exception:
                pass
            self.linger_timer = None
        p = self.proc
        self.proc = None
        if p:
            try:
                p.kill()
            except Exception:
                pass
            try:
                p.wait(timeout=2)           # جلوگیری از زامبی‌شدن
            except Exception:
                pass

    # ---------- مدیریت Subscriber ----------
    def subscribe(self):
        with self.lock:
            if self.linger_timer is not None:
                try:
                    self.linger_timer.cancel()
                except Exception:
                    pass
                self.linger_timer = None
            sub = Subscriber(self)
            have = len(self.buf)
            if have >= PREBUFFER_BYTES:
                # منبع گرم است: بلافاصله شروع کن، با همان عمق بافر کامل
                sub.read_pos = self.total - PREBUFFER_BYTES
                sub.ready = True
            else:
                sub.read_pos = self.total - have   # هرچه هست را بردار، منتظر بقیه بمان
                sub.ready = False
            sub.prebuf_target = PREBUFFER_BYTES
            self.subs.add(sub)
            return sub

    def unsubscribe(self, sub):
        with self.lock:
            self.subs.discard(sub)
            if not self.subs and self.running and self.linger_timer is None:
                self.linger_timer = threading.Timer(SOURCE_LINGER, self._expire)
                self.linger_timer.daemon = True
                self.linger_timer.start()

    def _expire(self):
        with self.lock:
            self.linger_timer = None
            if self.subs or not self.running:
                return
        self.app.drop_source(self)


class Subscriber:
    """مکان‌نمای خواندن یک تماس روی بافر مشترک StationSource."""

    def __init__(self, src):
        self.src = src
        self.read_pos = 0
        self.ready = False
        self.prebuf_target = PREBUFFER_BYTES
        self.closed = False

    def read_frame(self):
        src = self.src
        with src.lock:
            buf_start = src.total - len(src.buf)
            if self.read_pos < buf_start:
                # عقب افتادیم (کندی نخ یا clear بعد از respawn) -> پرش به نزدیک انتها
                self.read_pos = max(buf_start, src.total - RESUME_BYTES)
                self.ready = False
                self.prebuf_target = RESUME_BYTES
            avail = src.total - self.read_pos
            if avail > MAX_DEPTH_BYTES:
                # منبع برست غیرعادی داده (مثلاً دانلود انبوه سگمنت‌های عقب‌افتاده)
                self.read_pos = src.total - PREBUFFER_BYTES
                avail = PREBUFFER_BYTES
            if not self.ready:
                if avail >= self.prebuf_target:
                    self.ready = True
                else:
                    return SILENCE
            if avail >= FRAME_BYTES:
                off = self.read_pos - buf_start
                frame = bytes(src.buf[off:off + FRAME_BYTES])
                self.read_pos += FRAME_BYTES
                return frame
            # underrun وسط پخش
            self.ready = False
            self.prebuf_target = RESUME_BYTES
            return SILENCE

    def close(self):
        if not self.closed:
            self.closed = True
            self.src.unsubscribe(self)


# ===================== Session (یک تماس) =====================
class Session:
    def __init__(self, app, chan_id):
        self.app = app
        self.chan = chan_id
        self.state = "MAIN"          # MAIN / FREQ / PICK / MUSIC1 / MUSIC2 / PLAYING
        self.return_state = "MAIN"   # وقتی در حال پخش، با 0 به اینجا برمی‌گردیم
        self.sub = None              # Subscriber به StationSource مشترک
        self.bridge = None
        self.em = None               # external media channel id
        self.pending_uid = None      # uuid ثبت‌شده در app.pending
        self.as_conn = None
        self.as_running = False
        self.playback = None
        self.pending = None          # برای جمع‌آوری "10"
        self.freq_buf = ""           # ارقام فرکانس در حال ورود
        self.main_buf = ""           # ارقام در حال ورود در منوی اصلی (شماره‌گیری همپوشان)
        self.pick_table = None       # جدول فعال در حالت PICK (بعد از شنیدن لیست)
        self.pick_buf = ""
        self.timer = None
        self.lock = threading.Lock()
        self._down = threading.Event()

    # ---------- منو / پرامپت ----------
    def play(self, sound):
        self.stop_playback()
        try:
            pb = self.app.ari.post(f"/channels/{self.chan}/play",
                                   params={"media": f"sound:{sound}"})
            self.playback = pb.get("id")
        except Exception as e:
            log("play err:", e)

    def stop_playback(self):
        pb, self.playback = self.playback, None
        if pb:
            try:
                self.app.ari.delete(f"/playbacks/{pb}")
            except Exception:
                pass

    def goto_main(self):
        self.stop_radio()
        self.main_buf = ""
        self.pick_buf = ""
        self.pick_table = None
        self.state = "MAIN"
        self.play(PROMPT_MAIN)

    def goto_freq(self):
        """حالت ورود فرکانس: ارقام را جمع می‌کند تا «#» یا مهلت FREQ_TIMEOUT."""
        self.stop_radio()
        self._cancel_timer()
        self.pending = None
        self.freq_buf = ""
        self.state = "FREQ"
        if PROMPT_FREQ:
            self.play(PROMPT_FREQ)
        self._arm_freq_timer()

    def goto_music1(self):
        self.stop_radio()
        self.state = "MUSIC1"
        self.play(PROMPT_MUSIC1)

    def goto_music2(self):
        self.stop_radio()
        self.state = "MUSIC2"
        self.play(PROMPT_MUSIC2)

    def start(self):
        self.goto_main()

    # ---------- DTMF ----------
    def on_dtmf(self, digit):
        self.stop_playback()                  # barge-in: قطع پرامپت با اولین کلید
        if self.state == "PLAYING":
            if digit == "0":
                self._restore_menu()
            return
        if self.state == "MAIN":
            self._main_dtmf(digit)
        elif self.state == "FREQ":
            self._freq_dtmf(digit)
        elif self.state == "PICK":
            self._pick_dtmf(digit)
        elif self.state == "MUSIC1":
            self._music_dtmf(digit, 1)
        elif self.state == "MUSIC2":
            self._music_dtmf(digit, 2)

    def _main_dtmf(self, digit):
        """شماره‌گیری همپوشان (overlap dialing) در منوی اصلی.

        نقشهٔ کلیدها:
          3         شبکه خبر (فوری — هیچ فرکانسی با ۳ شروع نمی‌شود)
          1 یا 10   منوی رادیو موزیک
          2 NN      شبکه‌های سراسری   (۰۱ تا 21)
          5 NN      شبکه‌های استانی   (۰۱ تا 35)
          7 NN      فارسی‌زبانِ خارج  (۰۱ تا 08)
          88 / 104 / 1040 ...  فرکانس FM تهران (فقط با ۸ ، ۹ یا ۱ شروع می‌شود)
          0         قطع تماس (وقتی چیزی وارد نشده)
          *         تکرار منو / انصراف
          #         تأیید فوری بدون انتظار

        چون ۲ و ۵ و ۷ سرشاخه‌اند و هیچ فرکانسی با آن‌ها شروع نمی‌شود، به‌محض
        رسیدن رقم سوم فوری اجرا می‌شوند؛ فقط ۱ و ۸ و ۹ (که می‌توانند فرکانس
        باشند) منتظر مهلت می‌مانند.
        """
        if digit == "*":
            self._cancel_timer()
            if self.main_buf:
                self.main_buf = ""             # اول: پاک‌کردن ورودی ناقص
                self.goto_main()
            else:
                self.goto_freq()               # ورود صریح فرکانس (سازگاری)
            return
        if digit == "#":
            self._main_commit()
            return
        if digit not in "0123456789":
            return
        if digit == "0" and not self.main_buf:
            self.hangup()
            return

        self.main_buf += digit
        buf = self.main_buf

        if buf == "3":                         # خبر — بی‌ابهام
            self._main_commit()
            return
        if buf[0] in "257" and len(buf) == 3:  # کد سه‌رقمی کامل شد
            self._main_commit()
            return
        if len(buf) >= 4:                      # بلندترین فرکانس
            self._main_commit()
            return
        if buf[0] in "46":                     # رزرو/نامعتبر
            self.main_buf = ""
            self.goto_main()
            return
        self._arm_main_timer()

    def _arm_main_timer(self):
        self._cancel_timer()
        self.timer = threading.Timer(MAIN_INTERDIGIT, self._main_commit)
        self.timer.daemon = True
        self.timer.start()

    def _cancel_timer(self):
        t, self.timer = self.timer, None
        if t is not None:
            t.cancel()

    # ---------- ورود صریح فرکانس (کلید * در منوی اصلی) ----------
    def _arm_freq_timer(self):
        self._cancel_timer()
        self.timer = threading.Timer(FREQ_TIMEOUT, self._freq_commit)
        self.timer.daemon = True
        self.timer.start()

    def _freq_dtmf(self, digit):
        if digit == "*":                       # انصراف
            self._cancel_timer()
            self.freq_buf = ""
            self.goto_main()
            return
        if digit == "#":
            self._freq_commit()
            return
        if digit not in "0123456789":
            return
        self.freq_buf += digit
        if len(self.freq_buf) >= 4:
            self._freq_commit()
        else:
            self._arm_freq_timer()

    def _freq_commit(self):
        """هم از تایمر صدا زده می‌شود هم از نخ DTMF؛ فقط یکی‌شان باید برنده شود."""
        with self.lock:
            if self.state != "FREQ":
                return
            digits, self.freq_buf = self.freq_buf, ""
            self.state = "MAIN"
        self._cancel_timer()
        st = fm_lookup(digits) if digits else None
        if st is None:
            if digits:
                log("freq: no station for", digits)
            self.goto_main()
            return
        name, url, need_headers = st
        log("freq:", digits, "->", name)
        self.return_state = "MAIN"
        self.start_radio(name, url, need_headers)

    def _main_commit(self):
        """تصمیم نهایی روی ارقام جمع‌شده. از تایمر و از نخ DTMF صدا زده می‌شود."""
        with self.lock:
            if self.state != "MAIN" or not self.main_buf:
                return
            buf, self.main_buf = self.main_buf, ""
        self._cancel_timer()

        if buf in ("1", "10"):                 # منوی رادیو موزیک
            self.goto_music1()
            return

        # ۲/۵/۷ تنها: کاربر کد را بلد نیست -> لیست را پخش کن و منتظر دو رقم بمان
        if buf in ("2", "5", "7"):
            table, prompt = {
                "2": (NATIONAL_BY_CODE,   PROMPT_NATIONAL),
                "5": (PROVINCIAL_BY_CODE, PROMPT_PROVINCE),
                "7": (FOREIGN_BY_CODE,    PROMPT_FOREIGN),
            }[buf]
            if prompt:
                self.goto_pick(table, prompt)
            else:
                self.goto_main()
            return

        st = None
        if buf == "3":                                     # شبکه خبر
            st = NATIONAL_BY_CODE.get(NEWS_CODE)
        elif len(buf) == 3 and buf[0] == "2":              # سراسری
            st = NATIONAL_BY_CODE.get(buf[1:])
        elif len(buf) == 3 and buf[0] == "5":              # استانی
            st = PROVINCIAL_BY_CODE.get(buf[1:])
        elif len(buf) == 3 and buf[0] == "7":              # خارج از کشور
            st = FOREIGN_BY_CODE.get(buf[1:])
        else:
            st = fm_lookup(buf)                            # فرکانس FM

        if st:
            name, url, need_headers = st
            log("main:", buf, "->", name)
            self.return_state = "MAIN"
            self.start_radio(name, url, need_headers)
            return
        log("main: no match for", buf)
        self.goto_main()

    # ---------- حالت PICK: لیست پخش شده، منتظر کد دو رقمی ----------
    def goto_pick(self, table, prompt):
        self.stop_radio()
        self._cancel_timer()
        self.pick_table = table
        self.pick_buf = ""
        self.state = "PICK"
        self.play(prompt)

    def _pick_dtmf(self, digit):
        # فقط * برای بازگشت است. ۰ نمی‌تواند «انصراف» باشد چون کدها با ۰
        # شروع می‌شوند (۰۱، ۰۵، ...) و آن‌وقت هیچ‌کدامشان قابل وارد کردن نبود.
        if digit == "*":
            self.pick_buf = ""
            self.goto_main()
            return
        if digit == "#":
            self.pick_buf = ""
            return
        if digit not in "0123456789":
            return
        self.pick_buf += digit
        if len(self.pick_buf) < 2:
            return
        code, self.pick_buf = self.pick_buf, ""
        st = (self.pick_table or {}).get(code)
        if st:
            name, url, need_headers = st
            log("pick:", code, "->", name)
            self.return_state = "MAIN"
            self.state = "MAIN"
            self.start_radio(name, url, need_headers)
        else:
            log("pick: no station for", code)
            self.goto_main()

    def _music_dtmf(self, digit, page):
        if digit == "0":
            self.goto_main()
            return
        if digit == "*":
            if page == 1:
                self.goto_music2()
            else:
                self.goto_music1()
            return
        if digit in "123456789":
            idx = (int(digit) - 1) + (0 if page == 1 else 9)
            if idx < len(MUSIC_STATIONS):
                name, url = MUSIC_STATIONS[idx]
                self.return_state = f"MUSIC{page}"
                self.start_radio(name, url, False)

    def hangup(self):
        self.stop_playback()
        self.stop_radio()
        try:
            self.app.ari.delete(f"/channels/{self.chan}")
        except Exception:
            pass

    def _restore_menu(self):
        if self.return_state == "MUSIC1":
            self.goto_music1()
        elif self.return_state == "MUSIC2":
            self.goto_music2()
        else:
            self.goto_main()

    # ---------- پخش زنده ----------
    def start_radio(self, name, url, need_headers):
        self.stop_radio()                     # teardown هر پخش قبلی (قفل داخل خودش)
        with self.lock:
            self._down.clear()
            self.as_running = True
        self.stop_playback()
        log("start radio:", name, "->", self.chan)

        hdrs = IRANSEDA_HEADERS if need_headers else None
        uid = str(uuid.uuid4())
        try:
            sub = self.app.get_source(name, url, hdrs)
            with self.lock:
                self.sub = sub

            bridge = self.app.ari.post("/bridges", params={"type": "mixing"})["id"]
            with self.lock:
                self.bridge = bridge
            self.app.ari.post(f"/bridges/{bridge}/addChannel",
                              params={"channel": self.chan})

            # external media (audiosocket) — قبل از ساخت کانال، uuid را register می‌کنیم
            with self.lock:
                self.pending_uid = uid
            self.app.register_pending(uid, self)
            em = self.app.ari.post("/channels/externalMedia", params={
                "app": APP_NAME,
                "external_host": f"{AS_HOST}:{AS_PORT}",
                "format": "slin",
                "encapsulation": "audiosocket",
                "transport": "tcp",
                "connection_type": "client",
                "data": uid,
            })["id"]
            with self.lock:
                self.em = em
            self.app.ari.post(f"/bridges/{bridge}/addChannel",
                              params={"channel": em})
            self.state = "PLAYING"
        except Exception as e:
            log("start_radio failed:", e)
            self.stop_radio()
            self._restore_menu()

    def attach_audiosocket(self, conn):
        """از سرور AudioSocket صدا زده می‌شود وقتی Asterisk وصل شد."""
        with self.lock:
            if self._down.is_set() or not self.as_running or self.sub is None:
                ok = False
            else:
                conn.settimeout(AS_RECV_TIMEOUT)
                self.as_conn = conn
                ok = True
        if not ok:
            try:
                conn.close()
            except Exception:
                pass
            return
        threading.Thread(target=self._sender, daemon=True).start()
        self._drain(conn)          # تا بسته شدن سوکت بلاک می‌شود

    def _sender(self):
        next_t = time.monotonic()
        while self.as_running and not self._down.is_set():
            sub = self.sub
            conn = self.as_conn
            if sub is None or conn is None:
                break
            frame = sub.read_frame()
            try:
                as_send_audio(conn, frame)
            except OSError:
                break
            next_t += FRAME_SEC
            d = next_t - time.monotonic()
            if d > 0:
                time.sleep(d)
            else:
                next_t = time.monotonic()      # اگر عقب افتادیم، ریست کن

    def _drain(self, conn):
        # فریم‌های ورودی (صدای تماس‌گیرنده) را می‌خوانیم و دور می‌ریزیم
        while self.as_running and not self._down.is_set():
            try:
                hdr = recv_exact(conn, 3)
            except socket.timeout:
                continue                        # تماس‌گیرنده ساکت است؛ منتظر بمان
            if not hdr:
                break
            length = (hdr[1] << 8) | hdr[2]
            if length:
                try:
                    body = recv_exact(conn, length)
                except socket.timeout:
                    continue
                if body is None:
                    break
            if hdr[0] == K_HANGUP:
                break

    def stop_radio(self):
        with self.lock:
            self._down.set()
            self.as_running = False
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None
            pend, self.pending_uid = self.pending_uid, None
            sub, self.sub = self.sub, None
            conn, self.as_conn = self.as_conn, None
            em, self.em = self.em, None
            bridge, self.bridge = self.bridge, None
        # I/O شبکه بیرون از قفل
        if pend:
            self.app.claim_pending(pend)
        if sub:
            sub.close()
        if conn:
            try:
                conn.close()
            except Exception:
                pass
        if em:
            try:
                self.app.ari.delete(f"/channels/{em}")
            except Exception:
                pass
        if bridge:
            try:
                self.app.ari.delete(f"/bridges/{bridge}")
            except Exception:
                pass

    def destroy(self):
        self.stop_playback()
        self.stop_radio()


# ===================== ARI REST =====================
class Ari:
    def __init__(self):
        self.s = requests.Session()
        self.s.auth = (ARI_USER, ARI_PASS)

    def post(self, path, params=None, json_body=None):
        r = self.s.post(ARI_BASE + path, params=params, json=json_body, timeout=10)
        r.raise_for_status()
        return r.json() if r.content else {}

    def delete(self, path, params=None):
        r = self.s.delete(ARI_BASE + path, params=params, timeout=10)
        return r


# ===================== AudioSocket server =====================
class AudioSocketServer(threading.Thread):
    def __init__(self, app):
        super().__init__(daemon=True)
        self.app = app

    def run(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((AS_HOST, AS_PORT))
        srv.listen(16)
        srv.settimeout(1.0)                # تا حلقه بتواند _shutdown را ببیند
        log(f"AudioSocket listening on {AS_HOST}:{AS_PORT}")
        while not _shutdown.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()
        srv.close()

    def _handle_conn(self, conn):
        conn.settimeout(AS_RECV_TIMEOUT)
        try:
            hdr = recv_exact(conn, 3)
        except socket.timeout:
            conn.close()
            return
        if not hdr or hdr[0] != K_ID:
            conn.close()
            return
        length = (hdr[1] << 8) | hdr[2]
        try:
            payload = recv_exact(conn, length)
        except socket.timeout:
            payload = None
        if not payload:
            conn.close()
            return
        try:
            uid = str(uuid.UUID(bytes=payload[:16]))
        except Exception:
            conn.close()
            return
        session = self.app.claim_pending(uid)
        if not session:
            log("audiosocket: no session for", uid)
            conn.close()
            return
        log("audiosocket attached:", uid)
        session.attach_audiosocket(conn)
        try:
            conn.close()
        except Exception:
            pass


# ===================== App =====================
class RadioApp:
    def __init__(self):
        self.ari = Ari()
        self.sessions = {}      # caller chan_id -> Session
        self.pending = {}       # uuid -> Session
        self.plock = threading.Lock()
        self.sources = {}       # url -> StationSource (اشتراکی بین تماس‌ها)
        self.slock = threading.Lock()

    # ---- pending (uuid <-> session) ----
    def register_pending(self, uid, session):
        with self.plock:
            self.pending[uid] = session

    def claim_pending(self, uid):
        with self.plock:
            return self.pending.pop(uid, None)

    # ---- station sources (ffmpeg مشترک) ----
    def get_source(self, name, url, headers):
        with self.slock:
            src = self.sources.get(url)
            if src is None:
                src = StationSource(self, name, url, headers)
                src.start()                    # ممکن است استثنا بدهد -> ثبت نمی‌شود
                self.sources[url] = src
            return src.subscribe()

    def drop_source(self, src):
        with self.slock:
            with src.lock:
                if src.subs or not src.running:
                    return
            if self.sources.get(src.url) is src:
                del self.sources[src.url]
            else:
                return
        src.stop()
        log("station source stopped:", src.name)

    def on_event(self, e):
        t = e.get("type")
        if t == "StasisStart":
            ch = e["channel"]
            # کانال‌های externalMedia را نادیده بگیر
            if ch.get("name", "").startswith(("AudioSocket/", "UnicastRTP/")):
                return
            cid = ch["id"]
            if len(self.sessions) >= MAX_SESSIONS:
                log("session limit reached, rejecting", cid)
                try:
                    self.ari.delete(f"/channels/{cid}")
                except Exception:
                    pass
                return
            s = Session(self, cid)
            self.sessions[cid] = s
            # نکته: پاسخ‌گویی به تماس در dialplan (Answer پیش از Stasis) انجام می‌شود.
            s.start()
        elif t == "ChannelDtmfReceived":
            s = self.sessions.get(e["channel"]["id"])
            if s:
                s.on_dtmf(e["digit"])
        elif t == "PlaybackFinished":
            pb = e.get("playback", {})
            uri = pb.get("target_uri", "")
            if uri.startswith("channel:"):
                s = self.sessions.get(uri.split(":", 1)[1])
                if s and s.playback == pb.get("id"):
                    s.playback = None
        elif t in ("StasisEnd", "ChannelDestroyed"):
            s = self.sessions.pop(e["channel"]["id"], None)
            if s:
                s.destroy()


def main():
    app = RadioApp()
    AudioSocketServer(app).start()

    def _sig(signum, _frame):
        log("signal", signum, "-> shutting down")
        _shutdown.set()

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    ws_url = (f"{ARI_WS}?api_key={ARI_USER}:{ARI_PASS}"
              f"&app={APP_NAME}&subscribeAll=true")
    while not _shutdown.is_set():
        ws = None
        try:
            log("connecting ARI websocket...")
            ws = websocket.create_connection(ws_url, timeout=10)
            ws.settimeout(1.0)
            log("ARI connected.")
            while not _shutdown.is_set():
                try:
                    msg = ws.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                if not msg:
                    break
                try:
                    app.on_event(json.loads(msg))
                except Exception as ex:
                    log("event err:", ex)
        except Exception as ex:
            if _shutdown.is_set():
                break
            log("ws err:", ex)
            time.sleep(3)
        finally:
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass

    log(f"tearing down {len(app.sessions)} session(s)...")
    for s in list(app.sessions.values()):
        try:
            s.destroy()
        except Exception:
            pass
    for src in list(app.sources.values()):
        try:
            src.stop()
        except Exception:
            pass
    log("bye")
    sys.exit(0)


if __name__ == "__main__":
    main()
