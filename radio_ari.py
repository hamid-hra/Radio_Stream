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
  - دیکد HLS کاملاً به عهده ffmpeg است (هم iranseda دو مرحله‌ای و هم
    radiomusic یک مرحله‌ای را خودش follow می‌کند).

نیازمندی‌ها:  python3, requests, websocket-client, ffmpeg
هیچ پروسه‌ای قبل از تماس اجرا نمی‌شود؛ ffmpeg فقط هنگام انتخاب یک ایستگاه
spawn می‌شود و موقع بازگشت به منو/قطع تماس kill می‌شود.
"""

import json
import socket
import subprocess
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

# هدرهای لازم برای CDN ایران‌صدا
IRANSEDA_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer":    "http://radio.iranseda.ir/",
}

# منوی اصلی: digit -> (name, url, needs_iranseda_headers)
MAIN_RADIOS = {
    "2": ("radio-javan",   "http://s2.cdn3.iranseda.ir:1935/liveedge/radio-javan/playlist.m3u8",   True),
    "3": ("radio-iran",    "http://s3.cdn1.iranseda.ir:1935/liveedge/radio-iran/playlist.m3u8",    True),
    "4": ("radio-farda",   "https://rferl-ice.streamguys1.com/RFE_Persian",                        False),
    "5": ("radio-avaa",    "http://s3.cdn1.iranseda.ir:1935/liveedge/radio-avaa/playlist.m3u8",    True),
    "6": ("radio-varzesh", "http://s3.cdn1.iranseda.ir:1935/liveedge/radio-varzesh/playlist.m3u8", True),
    "7": ("radio-salamat", "http://s3.cdn1.iranseda.ir:1935/liveedge/radio-salamat/playlist.m3u8", True),
    "8": ("radio-english", "http://s3.cdn1.iranseda.ir:1935/liveedge/radio-english/playlist.m3u8", True),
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

# نام فایل‌های پرامپت (در /var/lib/asterisk/sounds/ ، فرمت .sln/8kHz)
PROMPT_MAIN   = "radio/welcome"
PROMPT_MUSIC1 = "radiomusic/welcome"
PROMPT_MUSIC2 = "radiomusic/welcome2"

# ---- ثابت‌های AudioSocket / صوت ----
FRAME_BYTES = 320            # 20ms * 8000Hz * 2byte
FRAME_SEC   = 0.020
SILENCE     = b"\x00" * FRAME_BYTES
BYTES_PER_SEC   = 16000               # 8000Hz * 2byte (mono s16le)
PREBUFFER_BYTES = BYTES_PER_SEC * 3   # ~۳ ثانیه پیش‌بافر قبل از شروع پخش
MAX_BUFFER      = BYTES_PER_SEC * 8   # سقف ~۸ ثانیه (burst اولیه HLS دور ریخته نشود)

K_HANGUP = 0x00
K_ID     = 0x01
K_DTMF   = 0x03
K_AUDIO  = 0x10
K_ERROR  = 0xff


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        try:
            chunk = sock.recv(n - len(buf))
        except OSError:
            return None
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def as_send_audio(sock, pcm):
    n = len(pcm)
    sock.sendall(bytes([K_AUDIO, (n >> 8) & 0xFF, n & 0xFF]) + pcm)


# ===================== Streamer (ffmpeg -> ring buffer) =====================
class Streamer:
    def __init__(self, name, url, headers):
        self.name = name
        self.url = url
        self.headers = headers
        self.buf = bytearray()
        self.lock = threading.Lock()
        self.running = True
        self.proc = None
        self.ready = False          # حالت بافرینگ؛ تا پر شدن پیش‌بافر پخش شروع نمی‌شود

    def start(self):
        cmd = ["ffmpeg", "-nostdin", "-loglevel", "error"]
        if self.headers:
            cmd += ["-user_agent", self.headers["User-Agent"],
                    "-headers", f"Referer: {self.headers['Referer']}\r\n"]
        cmd += [
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "5",
            "-i", self.url,
            "-vn",
            "-f", "s16le", "-ar", "8000", "-ac", "1", "-acodec", "pcm_s16le",
            "pipe:1",
        ]
        log("ffmpeg start:", self.name)
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        while self.running:
            data = self.proc.stdout.read(4096)
            if not data:
                break
            with self.lock:
                self.buf.extend(data)
                if len(self.buf) > MAX_BUFFER:        # جلوگیری از انباشت تاخیر
                    del self.buf[:len(self.buf) - MAX_BUFFER]

    def read_frame(self):
        with self.lock:
            n = len(self.buf)
            if not self.ready:
                # هنوز در حال پیش‌بافر: تا پر شدن، سکوت بفرست (clock 20ms حفظ شود)
                if n >= PREBUFFER_BYTES:
                    self.ready = True
                else:
                    return SILENCE
            if n >= FRAME_BYTES:
                frame = bytes(self.buf[:FRAME_BYTES])
                del self.buf[:FRAME_BYTES]
                return frame
            # underrun وسط پخش -> برگشت به حالت بافرینگ (به‌جای glitch تک‌فریمی)
            self.ready = False
            return SILENCE

    def stop(self):
        self.running = False
        if self.proc:
            try:
                self.proc.kill()
            except Exception:
                pass
            self.proc = None


# ===================== Session (یک تماس) =====================
class Session:
    def __init__(self, app, chan_id):
        self.app = app
        self.chan = chan_id
        self.state = "MAIN"          # MAIN / MUSIC1 / MUSIC2 / PLAYING
        self.return_state = "MAIN"   # وقتی در حال پخش، با 0 به اینجا برمی‌گردیم
        self.streamer = None
        self.bridge = None
        self.em = None               # external media channel id
        self.as_conn = None
        self.as_running = False
        self.playback = None
        self.pending = None          # برای جمع‌آوری "10"
        self.timer = None
        self.lock = threading.Lock()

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
        if self.playback:
            try:
                self.app.ari.delete(f"/playbacks/{self.playback}")
            except Exception:
                pass
            self.playback = None

    def goto_main(self):
        self.stop_radio()
        self.state = "MAIN"
        self.play(PROMPT_MAIN)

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
        elif self.state == "MUSIC1":
            self._music_dtmf(digit, 1)
        elif self.state == "MUSIC2":
            self._music_dtmf(digit, 2)

    def _main_dtmf(self, digit):
        # اگر منتظر رقم دوم "10" بودیم:
        if self.pending == "1":
            self.pending = None
            if self.timer:
                self.timer.cancel()
            if digit == "0":
                self.goto_music1()
                return
            # در غیر این صورت رقم جدید را عادی پردازش کن
        if digit in MAIN_RADIOS:
            name, url, hdr = MAIN_RADIOS[digit]
            self.return_state = "MAIN"
            self.start_radio(name, url, hdr)
        elif digit == "1":
            self.pending = "1"                 # شاید "10" باشد، منتظر بمان
            self.timer = threading.Timer(2.0, self._clear_pending)
            self.timer.start()
        elif digit == "0":
            self.hangup()                      # مثل dialplan: 0 در منوی اصلی = قطع تماس

    def _clear_pending(self):
        self.pending = None

    def _music_dtmf(self, digit, page):
        if digit == "0":
            self.goto_main()
            return
        if digit == "*":
            self.goto_music2() if page == 1 else self.goto_music1()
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
        self.stop_radio()
        self.stop_playback()
        log("start radio:", name, "->", self.chan)

        hdrs = IRANSEDA_HEADERS if need_headers else None
        self.streamer = Streamer(name, url, hdrs)
        self.streamer.start()
        self.as_running = True

        # bridge + caller
        self.bridge = self.app.ari.post("/bridges", params={"type": "mixing"})["id"]
        self.app.ari.post(f"/bridges/{self.bridge}/addChannel",
                          params={"channel": self.chan})

        # external media (audiosocket) — قبل از ساخت کانال، uuid را register می‌کنیم
        uid = str(uuid.uuid4())
        self.app.register_pending(uid, self)
        em = self.app.ari.post("/channels/externalMedia", params={
            "app": APP_NAME,
            "external_host": f"{AS_HOST}:{AS_PORT}",
            "format": "slin",
            "encapsulation": "audiosocket",
            "transport": "tcp",
            "connection_type": "client",
            "data": uid,
        })
        self.em = em["id"]
        self.app.ari.post(f"/bridges/{self.bridge}/addChannel",
                          params={"channel": self.em})
        self.state = "PLAYING"

    def attach_audiosocket(self, conn):
        """از سرور AudioSocket صدا زده می‌شود وقتی Asterisk وصل شد."""
        self.as_conn = conn
        threading.Thread(target=self._sender, daemon=True).start()
        self._drain(conn)          # تا بسته شدن سوکت بلاک می‌شود

    def _sender(self):
        next_t = time.monotonic()
        while self.as_running and self.streamer and self.as_conn:
            frame = self.streamer.read_frame()
            try:
                as_send_audio(self.as_conn, frame)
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
        while self.as_running:
            hdr = recv_exact(conn, 3)
            if not hdr:
                break
            length = (hdr[1] << 8) | hdr[2]
            if length and recv_exact(conn, length) is None:
                break
            if hdr[0] == K_HANGUP:
                break

    def stop_radio(self):
        self.as_running = False
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.streamer:
            self.streamer.stop()
            self.streamer = None
        if self.as_conn:
            try:
                self.as_conn.close()
            except Exception:
                pass
            self.as_conn = None
        if self.em:
            try:
                self.app.ari.delete(f"/channels/{self.em}")
            except Exception:
                pass
            self.em = None
        if self.bridge:
            try:
                self.app.ari.delete(f"/bridges/{self.bridge}")
            except Exception:
                pass
            self.bridge = None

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
        log(f"AudioSocket listening on {AS_HOST}:{AS_PORT}")
        while True:
            conn, _ = srv.accept()
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        hdr = recv_exact(conn, 3)
        if not hdr or hdr[0] != K_ID:
            conn.close()
            return
        length = (hdr[1] << 8) | hdr[2]
        payload = recv_exact(conn, length)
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

    def register_pending(self, uid, session):
        with self.plock:
            self.pending[uid] = session

    def claim_pending(self, uid):
        with self.plock:
            return self.pending.pop(uid, None)

    def on_event(self, e):
        t = e.get("type")
        if t == "StasisStart":
            ch = e["channel"]
            # کانال‌های externalMedia را نادیده بگیر
            if ch.get("name", "").startswith(("AudioSocket/", "UnicastRTP/")):
                return
            cid = ch["id"]
            s = Session(self, cid)
            self.sessions[cid] = s
            try:
                self.ari.post(f"/channels/{cid}/answer")
            except Exception:
                pass
            s.start()
        elif t == "ChannelDtmfReceived":
            s = self.sessions.get(e["channel"]["id"])
            if s:
                s.on_dtmf(e["digit"])
        elif t in ("StasisEnd", "ChannelDestroyed"):
            s = self.sessions.pop(e["channel"]["id"], None)
            if s:
                s.destroy()


def main():
    app = RadioApp()
    AudioSocketServer(app).start()
    ws_url = (f"{ARI_WS}?api_key={ARI_USER}:{ARI_PASS}"
              f"&app={APP_NAME}&subscribeAll=true")
    while True:
        try:
            log("connecting ARI websocket...")
            ws = websocket.create_connection(ws_url)
            log("ARI connected.")
            while True:
                msg = ws.recv()
                if not msg:
                    break
                try:
                    app.on_event(json.loads(msg))
                except Exception as ex:
                    log("event err:", ex)
        except Exception as ex:
            log("ws err:", ex)
            time.sleep(3)


if __name__ == "__main__":
    main()
