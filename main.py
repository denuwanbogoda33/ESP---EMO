"""
EMO ROBOT v10 - MicroPython port   (ESP32 DevKit V1 + SSD1306 0.96")

WIRING
  OLED SDA -> GPIO21   OLED SCL -> GPIO22
  Speaker  -> GPIO25 (PWM)
  Touch T4 -> GPIO13  T5 -> GPIO12  T6 -> GPIO14
  Touch T7 -> GPIO27  T8 -> GPIO33  T9 -> GPIO32

INSTALL
  1. Flash MicroPython (ESP32_GENERIC) to the board.
  2. Install the OLED driver once (board must be on WiFi), or copy ssd1306.py
     from micropython-lib:
         import mip; mip.install("ssd1306")
  3. Edit the CONFIG block below and upload this file as main.py.
  4. Optional remote REPL / file upload:  import webrepl_setup

TOUCH CONTROLS (same as the Arduino version)
  T4 tap=next page   hold=prev page     T5 tap=cycle mood  hold=random mood
  T6 tap=play/pause  hold=next song     T7 tap=vol up      hold=vol down
  T8 tap=F1 live     hold=sleep/wake    T9 tap=scroll msg  hold=show event
  In Snake: T4=up T5=down T6=left T7=right

PAGES: 0 Eyes, 1 Clock, 2 Weather, 3 F1 Standings, 4 F1 Live, 5 Music,
       6 Stats, 7 WiFi

WEBSOCKET  ws://ESP32_IP:81   (JSON commands, e.g. {"t":"mood","v":"happy"})
  mood, page, msg, notify, song, music, f1live, alarm, event, volume,
  brightness, sleep, wake, game, stopwatch, countdown, ping
HTTP       http://ESP32_IP/update   upload a new main.py (password = OTA_PASSWORD)
           http://ESP32_IP/spotify  Spotify login
"""
import binascii
import gc
import hashlib
import json
import math
import os
import random
import select
import socket
import sys
import time

import framebuf
import machine
import network
import ntptime
import ssd1306
from machine import I2C, PWM, Pin, TouchPad

try:
    import urequests as requests
except ImportError:
    import requests

# ======================================================================
#  CONFIG  - EDIT THESE
# ======================================================================
WIFI_SSID = "your wifi ssid"
WIFI_PASS = "your wifi password"
OTA_PASSWORD = "emo"

NTP1 = "pool.ntp.org"
NTP2 = "time.nist.gov"
WX_LAT = "5.9496"            # Matara, Sri Lanka
WX_LON = "80.5469"
TZ_OFFSET_SEC = 19800        # UTC+5:30

SPOTIFY_CLIENT_ID = ""
SPOTIFY_CLIENT_SECRET = ""
SPOTIFY_REDIRECT_URI = ""    # e.g. http://ESP32_IP/callback  (see notes)

# Hardware
I2C_SDA, I2C_SCL, PIN_SPK = 21, 22, 25
TOUCH_GPIOS = (13, 12, 14, 27, 33, 32)      # T4..T9
TOUCH_THRESH = 300           # ESP32 classic: value DROPS when touched. Calibrate!
TOUCH_HOLD_MS = 800
TOUCH_DEBOUNCE_MS = 600
OLED_ADDR = 0x3C
W, H = 128, 64

# ======================================================================
#  CONSTANTS
# ======================================================================
PAGE_EYES, PAGE_CLOCK, PAGE_WEATHER, PAGE_F1, PAGE_F1LIVE, PAGE_MUSIC, \
    PAGE_STATS, PAGE_WIFI = range(8)
NUM_PAGES = 8

(M_IDLE, M_HAPPY, M_EXCITED, M_SAD, M_SURPRISED, M_SLEEPY, M_ANGRY, M_LOVE,
 M_CURIOUS, M_PROUD, M_SCARED) = range(11)
MOOD_NAMES = ("idle", "happy", "excited", "sad", "surprised", "sleepy",
              "angry", "love", "curious", "proud", "scared")

EW, EH, ER, GAP = 40, 40, 10, 10
BLINK_STEP_MS, BLINK_IV_MS = 18, 4500
IDLE_IV, PAGE_IV = 15000, 10000
SCROLL_MS = 28
BURN_IV = 3 * 60 * 1000
RAND_MSG_IV = 5 * 60 * 1000
TIME_IV = 1000
WX_IV = 10 * 60 * 1000
F1_IV = 30 * 60 * 1000
F1SESS_IV = 5 * 60 * 1000
F1LIVE_IV = 8 * 1000
MUSIC_IV = 15 * 1000
SN_COLS, SN_ROWS, SN_CW, SN_CH, SN_SPEED = 16, 8, 8, 8, 200
GAME_OFF, GAME_RUN, GAME_OVER = 0, 1, 2
SETTINGS_FILE = "emo.json"

RAND_MSGS = ("BOX BOX BOX!", "Beep boop :)", "I love circuits", "Low on snacks",
             "Are we human?", "404: feelings", "Recharging...", "[happy noises]",
             "Vroom vroom!", "Debugging life", "*robot noises*", "Stay curious!",
             "I see you :)", "Calculating...", "Emoji loading", "Need coffee!")
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

# ======================================================================
#  STATE
# ======================================================================
tk = time.ticks_ms
td = time.ticks_diff
tadd = time.ticks_add


class G:                      # global mutable state
    now = 0
    last_loop = 0
    up_ms = 0
    page = 0
    page_user = False
    lx = ly = rx = ry = 0
    ldx = ldy = 0
    mood = 0
    mood_active = False
    mood_pinned = False
    mood_end = 0
    blink = False
    blink_h = EH
    blink_dir = -1
    blink_ms = 0
    sleep = False
    volume = 7
    bright = 2
    tone_end = None
    bq = []
    bq_i = 0
    bq_next = 0
    song = None
    song_i = 0
    song_bpm = 120
    song_next = 0
    song_cur = 0
    scroll = False
    scroll_txt = ""
    scroll_x = W
    scroll_ms = 0
    notify = False
    notify_end = 0
    last_idle = last_blink = last_page = last_burn = last_rand = 0
    burn_on = False
    burn_ms = 0
    stat_moods = stat_msgs = stat_notifs = 0
    # touch
    t_active = [False] * 6
    t_hold = [False] * 6
    t_press = [0] * 6
    t_last = [0] * 6
    # snake
    game = GAME_OFF
    sbody = []
    sdx = 1
    sdy = 0
    sfx = 8
    sfy = 4
    sscore = 0
    smove = 0
    # alarms / events / timers
    alarms = []
    events = []
    sw_run = False
    sw_start = 0
    sw_elapsed = 0
    cd_active = False
    cd_end = 0
    # spotify
    sp_at = ""
    sp_rt = ""
    sp_exp = 0
    authorized = False
    # openf1
    of1_key = 0
    of1_has = False
    net = None
    wlan = None


class Obj:
    def __init__(self, **kw):
        self.__dict__.update(kw)


T = Obj(h=12, m=0, s=0, day="---", valid=False)
WX = Obj(temp=0.0, wind=0.0, code=0, desc="---", valid=False)
F1S = Obj(p1="---", p1pts="---", team="---", p2="---", p2pts="---",
          p3="---", p3pts="---", next_days=0, next_hrs=0, next_name="---",
          valid=False, next_valid=False)
F1L = Obj(p1="---", p2="---", gap="---", lap=0, total=0, sc=False,
          valid=False, session="---", circuit="---")
MU = Obj(title="---", artist="---", playing=False, valid=False, progress=0)


def due(t):
    return td(G.now, t) >= 0


def el(t):
    return td(G.now, t)


def asc(s):
    """Strip non-ASCII (built-in OLED font is ASCII only)."""
    return "".join(c if 32 <= ord(c) < 127 else "?" for c in str(s))


# ======================================================================
#  DISPLAY + GRAPHICS HELPERS
# ======================================================================
i2c = I2C(0, sda=Pin(I2C_SDA), scl=Pin(I2C_SCL), freq=400000)
oled = ssd1306.SSD1306_I2C(W, H, i2c, addr=OLED_ADDR)
_cbuf = bytearray(8)
_cfb = framebuf.FrameBuffer(_cbuf, 8, 8, framebuf.MONO_HLSB)


def clear():
    oled.fill(0)


def show():
    oled.show()


def text(s, x, y, size=1, c=1):
    """Built-in font is 8x8 px per char (16 chars per line at size 1)."""
    if size == 1:
        oled.text(s, x, y, c)
        return
    for i, ch in enumerate(s):
        _cfb.fill(0)
        _cfb.text(ch, 0, 0, 1)
        for yy in range(8):
            for xx in range(8):
                if _cfb.pixel(xx, yy):
                    oled.fill_rect(x + i * 8 * size + xx * size,
                                   y + yy * size, size, size, c)


def rrect(x, y, w, h, r, c=1):
    if w <= 0 or h <= 0:
        return
    r = min(r, w // 2, h // 2)
    for dy in range(h):
        d = min(dy, h - 1 - dy)
        ins = 0
        if d < r:
            ins = r - int(math.sqrt(r * r - (r - d - 0.5) ** 2) + 0.5)
        oled.hline(x + ins, y + dy, w - 2 * ins, c)


def rrect_outline(x, y, w, h, r, c=1):
    rrect(x, y, w, h, r, c)
    rrect(x + 1, y + 1, w - 2, h - 2, max(r - 1, 0), 1 - c)


def circle(cx, cy, r, c=1):
    for dy in range(-r, r + 1):
        dx = int(math.sqrt(r * r - dy * dy))
        oled.hline(cx - dx, cy + dy, 2 * dx + 1, c)


def tri(x0, y0, x1, y1, x2, y2, c=1):
    (ya, xa), (yb, xb), (yc, xc) = sorted(((y0, x0), (y1, x1), (y2, x2)))
    for y in range(max(ya, 0), min(yc, H - 1) + 1):
        e1 = xa + (xc - xa) * (y - ya) // (yc - ya) if yc != ya else xa
        if y < yb:
            e2 = xa + (xb - xa) * (y - ya) // (yb - ya)
        else:
            e2 = xb + (xc - xb) * (y - yb) // (yc - yb) if yc != yb else xb
        oled.hline(min(e1, e2), y, abs(e1 - e2) + 1, c)


def set_brightness(v):
    G.bright = max(1, min(4, v))
    oled.contrast(10 if G.bright <= 2 else 255)


# ======================================================================
#  SETTINGS (replaces EEPROM)
# ======================================================================
def cfg_load():
    try:
        with open(SETTINGS_FILE) as f:
            d = json.load(f)
    except Exception:
        d = {}
    v = d.get("vol", 7)
    G.volume = v if isinstance(v, int) and 0 <= v <= 10 else 7
    set_brightness(d.get("bright", 2))
    G.sp_rt = d.get("rt", "")
    G.authorized = len(G.sp_rt) > 20


def cfg_save():
    try:
        with open(SETTINGS_FILE, "w") as f:
            json.dump({"vol": G.volume, "bright": G.bright, "rt": G.sp_rt}, f)
    except Exception as e:
        print("cfg save err", e)


# ======================================================================
#  AUDIO  (PWM on GPIO25)
# ======================================================================
buz = PWM(Pin(PIN_SPK), freq=1000, duty=0)


def duty(v):
    try:
        buz.duty_u16(v)
    except AttributeError:
        buz.duty(v // 64)


def tone(f, d):
    if G.volume == 0 or f <= 0:
        no_tone()
        return
    buz.freq(int(f))
    duty(G.volume * G.volume * 327)
    G.tone_end = tadd(tk(), int(d))


def no_tone():
    duty(0)
    G.tone_end = None


SFX = {
    "boot": [(440, 70), (554, 70), (659, 70), (880, 70), (1108, 150)],
    "wifiok": [(800, 60), (1000, 60), (1200, 60), (1600, 150)],
    "wififail": [(800, 100), (600, 100), (400, 200)],
    "happy": [(1200, 65), (1600, 65), (2000, 100)],
    "excited": [(1800, 50), (2100, 50), (2400, 50), (2800, 100)],
    "sad": [(800, 150), (600, 150), (400, 250)],
    "surprised": [(600, 40), (2600, 150)],
    "love": [(1046, 80), (1318, 80), (1568, 80), (1318, 80), (1046, 180)],
    "angry": [(250, 120), (200, 120), (160, 120), (130, 200)],
    "sleepy": [(800, 100), (600, 150), (400, 200), (300, 300)],
    "wake": [(400, 80), (600, 80), (900, 80), (1200, 120)],
    "curious": [(800, 60), (900, 60), (1050, 60), (1200, 150)],
    "proud": [(784, 80), (988, 80), (1175, 80), (1568, 200), (0, 60), (1568, 100)],
    "scared": [(2800, 30), (0, 20), (2800, 30), (0, 20), (2800, 30), (0, 20),
               (2200, 80), (1600, 150)],
    "notify": [(1318, 80), (1568, 80), (1760, 80), (2093, 150)],
    "msg": [(880, 60), (1100, 90)],
    "alarm": [(1000, 100), (0, 50), (1000, 100), (0, 50), (1000, 100), (0, 50), (1500, 300)],
    "f1": [(1000, 80), (0, 200), (1000, 80), (0, 200), (1000, 80), (0, 200),
           (1000, 80), (0, 200), (1000, 400)],
    "page": [(1760, 35), (2200, 55)],
    "volup": [(1500, 40), (2000, 60)],
    "voldown": [(2000, 40), (1500, 60)],
    "over": [(400, 200), (300, 200), (200, 400)],
    "eat": [(1800, 30), (2200, 40)],
}


def snd(name):
    if G.volume == 0:
        return
    G.bq = SFX[name][:16]
    G.bq_i = 0
    G.bq_next = G.now


def snd_click():
    tone(2800, 20)


def tick_beeps():
    if G.bq_i >= len(G.bq) or not due(G.bq_next):
        return
    f, d = G.bq[G.bq_i]
    if f > 0 and G.volume > 0:
        tone(f, d)
    G.bq_next = tadd(G.now, d + 28)
    G.bq_i += 1


# Songs: "NOTE:DIV" ; negative DIV = dotted ; R = rest ; S = sharp (AS4 = A#4)
SONGS = (
    ("tetris", 144,
     "E5:4 B4:8 C5:8 D5:4 C5:8 B4:8 A4:4 A4:8 C5:8 E5:4 D5:8 C5:8 "
     "B4:-4 C5:8 D5:4 E5:4 C5:4 A4:4 A4:8 R:8 R:4 D5:-4 F5:8 A5:4 G5:8 F5:8 "
     "E5:-4 C5:8 E5:4 D5:8 C5:8 B4:4 B4:8 C5:8 D5:4 E5:4 C5:4 A4:4 A4:4 R:4"),
    ("mario", 200,
     "E5:8 E5:8 R:8 E5:8 R:8 C5:8 E5:8 R:8 G5:4 R:4 G4:4 R:4 "
     "C5:-4 G4:8 R:4 E4:-4 A4:4 B4:4 AS4:8 A4:4 "
     "G4:-8 E5:-8 G5:-8 A5:4 F5:8 G5:8 R:8 E5:4 C5:8 D5:8 B4:-4"),
    ("imperial", 120,
     "A4:4 A4:4 A4:4 F4:-8 C5:16 A4:4 F4:-8 C5:16 A4:2 "
     "E5:4 E5:4 E5:4 F5:-8 C5:16 A4:4 F4:-8 C5:16 A4:2"),
    ("nokia", 225,
     "E5:8 D5:8 FS4:4 GS4:4 CS5:8 B4:8 D4:4 E4:4 B4:8 A4:8 CS4:4 E4:4 A4:2"),
    ("birthday", 140,
     "C4:4 C4:8 D4:4 C4:4 F4:4 E4:2 C4:4 C4:8 D4:4 C4:4 G4:4 F4:2 "
     "C4:4 C4:8 C5:4 A4:4 F4:4 E4:4 D4:2 AS4:4 AS4:8 A4:4 F4:4 G4:4 F4:2"),
    ("pacman", 105,
     "B4:16 B5:16 FS5:16 DS5:16 B5:32 FS5:-16 DS5:8 C5:16 "
     "C6:16 G6:16 E6:16 C6:32 G6:-16 E6:8"),
    ("pinkpanther", 120,
     "R:4 DS4:8 E4:-4 R:8 FS4:8 G4:-4 R:8 DS4:8 E4:-8 FS4:8 "
     "B4:8 D5:8 C5:-4 AS4:8 A4:4 R:4"),
    ("godfather", 80, "A4:8 A4:4 A4:8 F4:8 A4:4 A4:8 A4:8 AS4:8 A4:8 G4:2"),
    ("doom", 160,
     "E3:8 E3:8 E4:8 E3:8 E3:8 D4:8 E3:8 E3:8 C4:8 E3:8 E3:8 AS3:8"),
    ("got", 85,
     "G4:8 C4:4 DS4:8 F4:8 G4:8 C4:4 DS4:8 F4:4 D4:8 F4:4 AS3:8 C4:4"),
)
NUM_SONGS = len(SONGS)
_NOTE_BASE = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


def note_freq(n):
    midi = 12 * (int(n[-1]) + 1) + _NOTE_BASE[n[0]] + (1 if "S" in n[1:-1] else 0)
    return int(440 * 2 ** ((midi - 69) / 12) + 0.5)


def song_play(idx):
    if G.volume == 0 or not 0 <= idx < NUM_SONGS:
        return
    no_tone()
    notes = []
    for tokn in SONGS[idx][2].split():
        n, d = tokn.split(":")
        notes.append((0 if n == "R" else note_freq(n), int(d)))
    G.song = notes
    G.song_bpm = SONGS[idx][1]
    G.song_i = 0
    G.song_next = G.now
    G.song_cur = idx


def song_stop():
    G.song = None
    no_tone()


def song_by_name(name):
    for i, s in enumerate(SONGS):
        if s[0] == name:
            song_play(i)
            return
    if name == "stop":
        song_stop()


def tick_song():
    if not G.song or not due(G.song_next):
        return
    if G.song_i >= len(G.song):
        song_stop()
        return
    f, dv = G.song[G.song_i]
    dv = dv or 4
    whole = (60000 // G.song_bpm) * 4
    dur = whole // dv if dv > 0 else int(whole // (-dv) * 1.5)
    if dur <= 0:
        dur = 100
    if f and G.volume:
        tone(f, int(dur * 0.9))
    else:
        no_tone()
    G.song_next = tadd(G.now, int(dur * 1.3))
    G.song_i += 1


def tick_audio():
    if G.tone_end is not None and due(G.tone_end):
        no_tone()
    tick_beeps()
    tick_song()


def wait(ms):
    """Blocking delay that keeps audio running (use during setup)."""
    end = tadd(tk(), ms)
    while td(end, tk()) > 0:
        G.now = tk()
        tick_audio()
        time.sleep_ms(4)


# ======================================================================
#  WEBSOCKET SEND  (server defined further below)
# ======================================================================
def ws_send(msg):
    if G.net:
        G.net.ws_send(msg)


def wsj(**kw):
    ws_send(json.dumps(kw))


# ======================================================================
#  EYES
# ======================================================================
def reset_eyes():
    G.lx = W // 2 - EW // 2 - GAP // 2
    G.ly = H // 2
    G.rx = W // 2 + EW // 2 + GAP // 2
    G.ry = H // 2
    G.ldx = G.ldy = 0


def draw_base():
    clear()
    rrect(G.lx - EW // 2 + G.ldx, G.ly - EH // 2 + G.ldy, EW, EH, ER)
    rrect(G.rx - EW // 2 + G.ldx, G.ry - EH // 2 + G.ldy, EW, EH, ER)


def show_eyes():
    draw_base()
    show()


def eyes_home():
    reset_eyes()
    show_eyes()


def eye_happy():
    draw_base()
    circle(G.lx, G.ly + 24, 18, 0)      # cut lower half -> "^ ^" smile eyes
    circle(G.rx, G.ry + 24, 18, 0)
    show()


def eye_sad():
    clear()
    lx, ly, rx, ry = G.lx, G.ly, G.rx, G.ry
    rrect(lx - EW // 2, ly - EH // 2 + 8, EW, EH - 8, ER)
    rrect(rx - EW // 2, ry - EH // 2 + 8, EW, EH - 8, ER)
    tri(lx - EW // 2, ly - EH // 2 + 8, lx, ly - EH // 2 + 8,
        lx - EW // 2, ly - EH // 2 + 20, 0)
    tri(rx + EW // 2, ry - EH // 2 + 8, rx, ry - EH // 2 + 8,
        rx + EW // 2, ry - EH // 2 + 20, 0)
    show()


def eye_angry():
    draw_base()
    lx, ly, rx, ry = G.lx, G.ly, G.rx, G.ry
    tri(lx - EW // 2, ly - EH // 2, lx + EW // 2, ly - EH // 2,
        lx - EW // 2, ly - EH // 2 + EH // 3, 0)
    tri(rx + EW // 2, ry - EH // 2, rx - EW // 2, ry - EH // 2,
        rx + EW // 2, ry - EH // 2 + EH // 3, 0)
    show()


def eye_surprised():
    clear()
    for cx, cy in ((G.lx, G.ly), (G.rx, G.ry)):
        rrect_outline(cx - EW // 2 - 5, cy - EH // 2 - 5, EW + 10, EH + 10, ER)
        rrect(cx - EW // 2, cy - EH // 2, EW, EH, ER)
    show()


def eye_sleepy():
    clear()
    rrect(G.lx - EW // 2, G.ly - EH // 4, EW, EH // 2, ER)
    rrect(G.rx - EW // 2, G.ry - EH // 4, EW, EH // 2, ER)
    text("z", G.rx + EW // 2 + 3, G.ry - 8)
    text("Z", G.rx + EW // 2 + 9, G.ry - 18)
    show()


def eye_excited():
    clear()
    for cx, cy in ((G.lx, G.ly), (G.rx, G.ry)):
        tri(cx, cy - 19, cx - 8, cy, cx + 8, cy)
        tri(cx, cy + 19, cx - 8, cy, cx + 8, cy)
        tri(cx - 19, cy, cx, cy - 8, cx, cy + 8)
        tri(cx + 19, cy, cx, cy - 8, cx, cy + 8)
    show()


def eye_love():
    clear()
    for cx, cy in ((G.lx, G.ly), (G.rx, G.ry)):
        circle(cx - 6, cy - 8, 9)
        circle(cx + 6, cy - 8, 9)
        tri(cx - 14, cy - 3, cx + 14, cy - 3, cx, cy + 13)
    show()


def eye_curious():
    draw_base()
    text("?", G.rx - 8, G.ry - 8, 2, 0)
    oled.hline(G.lx - EW // 2, G.ly - EH // 2 - 4, EW // 2, 1)
    show()


def eye_proud():
    draw_base()
    for cx, cy in ((G.lx, G.ly), (G.rx, G.ry)):
        oled.fill_rect(cx - EW // 2, cy - EH // 2, EW, EH // 3, 0)
        for i in range(3):
            oled.hline(cx - EW // 2 + i, cy - EH // 2 - 3 - i, EW - i * 2, 1)
    show()


def eye_scared():
    clear()
    for cx, cy in ((G.lx, G.ly), (G.rx, G.ry)):
        rrect(cx - EW // 2 - 5, cy - EH // 2 - 5, EW + 10, EH + 10, ER)
        circle(cx + 8, cy + 8, 6, 0)
    show()


def eye_wink():
    clear()
    rrect(G.lx - EW // 2, G.ly - EH // 2, EW, EH, ER)
    oled.hline(G.rx - EW // 2, G.ry, EW, 1)
    show()


def eye_thinking():
    clear()
    rrect(G.lx - EW // 2, G.ly, EW, EH // 2, ER)
    rrect(G.rx - EW // 2, G.ry - EH // 2, EW, EH, ER)
    oled.fill_rect(G.rx - EW // 2, G.ry - EH // 2, EW, EH // 3, 0)
    circle(G.rx + EW // 2 + 4, G.ry - EH // 2 + 2, 2)
    circle(G.rx + EW // 2 + 10, G.ry - EH // 2 - 4, 3)
    circle(G.rx + EW // 2 + 18, G.ry - EH // 2 - 10, 4)
    show()


def eye_look(dx, dy):
    G.ldx, G.ldy = dx, dy
    draw_base()
    show()
    time.sleep_ms(350)
    G.ldx = G.ldy = 0


def start_blink():
    if G.blink or G.mood_active or G.game != GAME_OFF:
        return
    G.blink = True
    G.blink_h = EH
    G.blink_dir = -1
    G.blink_ms = G.now


def tick_blink():
    if not G.blink or el(G.blink_ms) < BLINK_STEP_MS:
        return
    G.blink_ms = G.now
    clear()
    rrect(G.lx - EW // 2, G.ly - G.blink_h // 2, EW, G.blink_h, ER)
    rrect(G.rx - EW // 2, G.ry - G.blink_h // 2, EW, G.blink_h, ER)
    show()
    G.blink_h += G.blink_dir * 8
    if G.blink_h <= 2:
        G.blink_h = 2
        G.blink_dir = 1
    if G.blink_h >= EH:
        G.blink = False
        eyes_home()


# ======================================================================
#  MOODS
# ======================================================================
MOOD_TABLE = {
    M_HAPPY: (eye_happy, "happy", 2500),
    M_EXCITED: (eye_excited, "excited", 3000),
    M_SAD: (eye_sad, "sad", 3000),
    M_SURPRISED: (eye_surprised, "surprised", 2000),
    M_SLEEPY: (eye_sleepy, "sleepy", 5000),
    M_ANGRY: (eye_angry, "angry", 2500),
    M_LOVE: (eye_love, "love", 4000),
    M_CURIOUS: (eye_curious, "curious", 3000),
    M_PROUD: (eye_proud, "proud", 2500),
    M_SCARED: (eye_scared, "scared", 2000),
}


def mood_from_str(s):
    try:
        return MOOD_NAMES.index(s)
    except ValueError:
        return M_IDLE


def apply_mood(m, snd_on=True, pin=False):
    G.mood = m
    G.mood_active = m != M_IDLE
    G.mood_pinned = pin
    G.blink = False
    reset_eyes()
    e = MOOD_TABLE.get(m)
    if not e:
        show_eyes()
        G.mood_active = False
        G.mood = M_IDLE
        return
    fn, sfx, hold = e
    fn()
    if snd_on:
        snd(sfx)
    G.stat_moods += 1
    G.mood_end = None if pin else tadd(G.now, hold)
    wsj(s="mood", m=m)


def tick_mood():
    if not G.mood_active or G.mood_pinned:
        return
    if due(G.mood_end):
        G.mood_active = False
        G.mood = M_IDLE
        eyes_home()
        if G.page_user and G.page != PAGE_EYES:
            show_page()


def enter_sleep():
    if G.sleep:
        return
    G.sleep = True
    snd("sleepy")
    apply_mood(M_SLEEPY, False, True)
    wsj(s="sleep")


def exit_sleep():
    if not G.sleep:
        return
    G.sleep = False
    G.mood_active = False
    G.mood_pinned = False
    G.mood = M_IDLE
    snd("wake")
    eyes_home()
    wsj(s="wake")


def do_idle():
    c = random.randint(0, 7)
    if c == 0:
        eye_look(-8, 0)
    elif c == 1:
        eye_look(8, 0)
    elif c == 2:
        eye_look(0, -6)
    elif c == 3:
        eye_look(0, 6)
    elif c == 4:
        eye_wink()
        time.sleep_ms(500)
        eyes_home()
    elif c == 5:
        eye_thinking()
        time.sleep_ms(1200)
        eyes_home()
    elif c == 6:
        start_blink()
    elif c == 7 and el(G.last_rand) > RAND_MSG_IV:
        G.last_rand = G.now
        start_scroll(random.choice(RAND_MSGS))


# ======================================================================
#  SCROLL + NOTIFY
# ======================================================================
def start_scroll(txt):
    G.scroll_txt = asc(txt)[:63]
    G.scroll_x = W
    G.scroll = True
    G.scroll_ms = G.now
    snd("msg")
    G.stat_msgs += 1


def tick_scroll():
    if not G.scroll or el(G.scroll_ms) < SCROLL_MS:
        return
    G.scroll_ms = G.now
    clear()
    rrect(38, 2, 22, 16, 4)
    rrect(68, 2, 22, 16, 4)
    text("> MSG:", 2, 22)
    text(G.scroll_txt, G.scroll_x, 38)
    show()
    G.scroll_x -= 2
    if G.scroll_x < -len(G.scroll_txt) * 8:
        G.scroll = False
        eyes_home()
        if G.page_user and G.page != PAGE_EYES:
            show_page()


NOTIFY_TITLES = {"f1": "[ F1 UPDATE ]", "music": "[ NOW PLAYING ]",
                 "alarm": "!! ALARM !!", "event": "[ EVENT ]"}


def show_notify(txt, icon="info"):
    txt = asc(txt)[:30]
    G.notify = True
    G.notify_end = tadd(G.now, 4500)
    snd("notify")
    G.stat_notifs += 1
    clear()
    oled.rect(0, 0, W, H, 1)
    oled.rect(2, 2, W - 4, H - 4, 1)
    text(NOTIFY_TITLES.get(icon, "[ INFO ]"), 4, 5)
    oled.hline(4, 15, W - 8, 1)
    if len(txt) <= 15:
        text(txt, (W - len(txt) * 8) // 2, 30)
    else:
        text(txt[:15], 4, 24)
        text(txt[15:30], 4, 36)
    show()


def tick_notify():
    if G.notify and due(G.notify_end):
        G.notify = False
        eyes_home()
        if G.page_user and G.page != PAGE_EYES:
            show_page()


# ======================================================================
#  PAGES
# ======================================================================
def page_eyes():
    eyes_home()


def page_clock():
    if not T.valid:
        eyes_home()
        return
    clear()
    rrect(W // 2 - 29, 10, 24, 16, 4)
    rrect(W // 2 + 5, 10, 24, 16, 4)
    text("%02d:%02d" % (T.h, T.m), (W - 80) // 2, 30, 2)
    text(T.day, 2, H - 9)
    if T.s % 2 == 0:
        circle(W - 5, H - 4, 2)
    if G.alarms:
        text("[A%d]" % len(G.alarms), W - 40, H - 9)
    show()


def page_weather():
    if not WX.valid:
        eyes_home()
        return
    clear()
    text("WEATHER", 0, 0)
    text("%.1f C" % WX.temp, 0, 12, 2)
    text(WX.desc[:16], 0, 32)
    text("Wind:%.0fkm/h" % WX.wind, 0, 44)
    oled.rect(0, 55, W, 8, 1)
    oled.fill_rect(1, 56, max(0, min(int(WX.wind / 60.0 * 126), 126)), 6, 1)
    show()


def page_f1():
    if not F1S.valid:
        eyes_home()
        return
    clear()
    text("F1 STANDINGS", 0, 0)
    oled.hline(0, 9, W, 1)
    text("P1 %-3s %s pts" % (F1S.p1, F1S.p1pts), 0, 12)
    text("P2 %-3s %s" % (F1S.p2, F1S.p2pts), 0, 23)
    text("P3 %-3s %s" % (F1S.p3, F1S.p3pts), 0, 33)
    text(F1S.team[:16], 0, 43)
    if F1S.next_valid:
        nm = F1S.next_name.replace(" Grand Prix", "")[:9]
        text("%dd%dh %s" % (F1S.next_days, F1S.next_hrs, nm), 0, 54)
    show()


def page_f1live():
    clear()
    if not F1L.valid:
        text("F1 LIVE", 0, 0)
        oled.hline(0, 9, W, 1)
        text(F1L.session[:16], 0, 18)
        text("No session now", 0, 30)
        text("or race weekend", 0, 42)
        show()
        return
    if F1L.sc:
        text("!SC! F1 LIVE", 0, 0)
    elif F1L.total > 0:
        text(("LAP %d/%d %s" % (F1L.lap, F1L.total, F1L.circuit))[:16], 0, 0)
    else:
        text(("LAP %d %s" % (F1L.lap, F1L.circuit))[:16], 0, 0)
    oled.hline(0, 9, W, 1)
    text("P1 " + F1L.p1, 0, 13, 2)
    text(("P2 %-3s %s" % (F1L.p2, F1L.gap))[:16], 0, 34)
    if F1L.sc:
        rrect(0, 44, W, 17, 2)
        text("* SAFETY CAR *", 8, 49, 1, 0)
    elif F1L.total > 0:
        bw = max(0, min(int(88.0 * F1L.lap / F1L.total), 88))
        text("PROGRESS:", 0, 46)
        oled.rect(0, 55, 90, 8, 1)
        oled.fill_rect(1, 56, bw, 6, 1)
        text("%d%%" % int(100.0 * F1L.lap / F1L.total), 92, 55)
    show()


def page_music():
    clear()
    if not MU.valid:
        text("MUSIC", 0, 0)
    elif MU.playing:
        text("> NOW PLAYING", 0, 0)
    else:
        text("|| PAUSED", 0, 0)
    oled.hline(0, 9, W, 1)
    oled.fill_rect(W - 12, 1, 2, 8, 1)
    circle(W - 12, 9, 3)
    if MU.valid:
        text(MU.title[:16], 0, 13)
        text(MU.artist[:16], 0, 24)
        if MU.playing:
            oled.rect(0, 35, W, 5, 1)
            oled.fill_rect(1, 36, int(MU.progress * 126 / 100), 3, 1)
    else:
        text("No track data", 0, 18)
        text("Go to /spotify", 0, 30)
    for i in range(16):
        ph = (G.now // 80 + i * 18) * 0.1
        h = 4 + int(8.0 * abs(math.sin(ph)))
        oled.fill_rect(i * 8, H - h, 6, h, 1)
    show()


def page_stats():
    clear()
    text("SESSION STATS", 0, 0)
    oled.hline(0, 9, W, 1)
    text("MOODS:  %d" % G.stat_moods, 0, 12)
    text("MSGS:   %d" % G.stat_msgs, 0, 23)
    text("NOTIFS: %d" % G.stat_notifs, 0, 34)
    text("ALARMS: %d" % len(G.alarms), 0, 45)
    up = G.up_ms // 1000
    text("UP: %dh %dm" % (up // 3600, (up % 3600) // 60), 0, 56)
    show()


def page_wifi():
    clear()
    text("WIFI + OTA", 0, 0)
    oled.hline(0, 9, W, 1)
    if G.wlan and G.wlan.isconnected():
        text(G.wlan.ifconfig()[0], 0, 12)
        text("WS :81 HTTP :80", 0, 23)
        try:
            text("RSSI: %d dBm" % G.wlan.status("rssi"), 0, 34)
        except Exception:
            pass
        text("UPD: /update", 0, 45)
        text("WS CLIENT: " + ("OK" if G.net and G.net.ws else "NONE"), 0, 56)
    else:
        text("DISCONNECTED", 0, 18)
        text(WIFI_SSID[:16], 0, 32)
    show()


PAGES = (page_eyes, page_clock, page_weather, page_f1, page_f1live,
         page_music, page_stats, page_wifi)


def show_page():
    if G.notify or G.scroll or G.mood_active:
        return
    snd("page")
    if 0 <= G.page < NUM_PAGES:
        PAGES[G.page]()
    else:
        G.page = 0
        eyes_home()


# ======================================================================
#  SNAKE
# ======================================================================
def snake_rand_food():
    G.sfx = random.randint(1, SN_COLS - 2)
    G.sfy = random.randint(1, SN_ROWS - 2)


def snake_init():
    G.sdx, G.sdy, G.sscore = 1, 0, 0
    G.sbody = [(4 - i, 4) for i in range(4)]
    snake_rand_food()
    G.game = GAME_RUN


def snake_draw():
    clear()
    oled.rect(0, 0, W, H, 1)
    if (G.now // 300) % 2 == 0:
        oled.fill_rect(G.sfx * SN_CW, G.sfy * SN_CH, SN_CW, SN_CH, 1)
    for i, (x, y) in enumerate(G.sbody):
        if i == 0:
            oled.fill_rect(x * SN_CW, y * SN_CH, SN_CW, SN_CH, 1)
        else:
            oled.rect(x * SN_CW, y * SN_CH, SN_CW, SN_CH, 1)
    text(str(G.sscore), 2, 1)
    show()


def snake_dir(i):
    if i == 0 and G.sdy != 1:
        G.sdx, G.sdy = 0, -1
    elif i == 1 and G.sdy != -1:
        G.sdx, G.sdy = 0, 1
    elif i == 2 and G.sdx != 1:
        G.sdx, G.sdy = -1, 0
    elif i == 3 and G.sdx != -1:
        G.sdx, G.sdy = 1, 0


def tick_snake():
    if G.game != GAME_RUN or el(G.smove) < SN_SPEED:
        return
    G.smove = G.now
    hx, hy = G.sbody[0]
    nx, ny = hx + G.sdx, hy + G.sdy
    dead = nx < 0 or nx >= SN_COLS or ny < 0 or ny >= SN_ROWS or (nx, ny) in G.sbody[1:]
    if dead:
        snd("over")
        G.game = GAME_OVER
        clear()
        text("GAME OVER", 28, 8)
        text(str(G.sscore), 48, 24, 2)
        text("Tap to retry", 16, 50)
        show()
        return
    G.sbody.insert(0, (nx, ny))
    if nx == G.sfx and ny == G.sfy:
        snd("eat")
        G.sscore += 10
        snake_rand_food()
        if len(G.sbody) > 63:
            G.sbody.pop()
    else:
        G.sbody.pop()
    snake_draw()


# ======================================================================
#  ALARMS / NIGHT MODE / BURN PROTECTION
# ======================================================================
def check_alarms():
    if not T.valid or T.s != 0:
        return
    for a in G.alarms:
        if a["armed"] and a["h"] == T.h and a["m"] == T.m:
            snd("alarm")
            show_notify(a["label"] or "ALARM!", "alarm")
            apply_mood(M_EXCITED, False, False)
            a["armed"] = False


def check_night():
    if not T.valid:
        return
    night = T.h >= 22 or T.h < 6
    if night and not G.sleep:
        enter_sleep()
    elif not night and G.sleep:
        exit_sleep()


def tick_burn():
    if not G.burn_on and el(G.last_burn) >= BURN_IV:
        G.last_burn = G.now
        if not (G.mood_active or G.scroll or G.notify) and G.game == GAME_OFF:
            oled.invert(1)
            G.burn_on = True
            G.burn_ms = G.now
    if G.burn_on and el(G.burn_ms) >= 120:
        oled.invert(0)
        G.burn_on = False


# ======================================================================
#  TOUCH
# ======================================================================
TP = [TouchPad(Pin(g)) for g in TOUCH_GPIOS]


def is_touched(i):
    try:
        return TP[i].read() < TOUCH_THRESH
    except Exception:
        return False


def on_hold(i):
    snd_click()
    if G.game == GAME_RUN:
        snake_dir(i)
        return
    if i == 0:
        G.page = (G.page + NUM_PAGES - 1) % NUM_PAGES
        G.page_user = True
        show_page()
    elif i == 1:
        apply_mood(random.randint(1, 10))
    elif i == 2:
        song_stop()
        G.song_cur = (G.song_cur + 1) % NUM_SONGS
        song_play(G.song_cur)
    elif i == 3:
        G.volume = max(0, G.volume - 1)
        cfg_save()
        snd("voldown")
    elif i == 4:
        exit_sleep() if G.sleep else enter_sleep()
    elif i == 5:
        show_notify(G.events[0] if G.events else "No events set", "event")


def on_tap(i):
    snd_click()
    if G.game == GAME_OVER:
        snake_init()
        return
    if G.game == GAME_RUN:
        snake_dir(i)
        return
    if i == 0:
        G.page = (G.page + 1) % NUM_PAGES
        G.page_user = True
        show_page()
    elif i == 1:
        m = G.mood + 1
        apply_mood(1 if m > 10 else m)
    elif i == 2:
        if G.song:
            song_stop()
        else:
            song_play(G.song_cur)
    elif i == 3:
        G.volume = min(10, G.volume + 1)
        cfg_save()
        snd("volup")
    elif i == 4:
        if G.page == PAGE_F1LIVE:
            G.page = PAGE_EYES
            G.page_user = False
            show_eyes()
        else:
            G.page = PAGE_F1LIVE
            G.page_user = True
            show_page()
            apply_mood(M_EXCITED, True, False)
    elif i == 5:
        start_scroll(random.choice(RAND_MSGS))


def handle_touch():
    now = G.now
    for i in range(6):
        t = is_touched(i)
        if t and not G.t_active[i] and td(now, G.t_last[i]) > TOUCH_DEBOUNCE_MS:
            G.t_active[i] = True
            G.t_press[i] = now
            G.t_hold[i] = False
        if G.t_active[i] and not G.t_hold[i] and td(now, G.t_press[i]) > TOUCH_HOLD_MS:
            G.t_hold[i] = True
            on_hold(i)
        if not t and G.t_active[i]:
            if not G.t_hold[i]:
                on_tap(i)
            G.t_active[i] = False
            G.t_last[i] = now


# ======================================================================
#  JSON COMMANDS  (WebSocket + serial)
# ======================================================================
def parse_cmd(txt):
    try:
        d = json.loads(txt)
        t = d.get("t")
    except Exception:
        return
    if not t:
        return
    if t == "ping":
        ws_send('{"s":"pong"}')
        print('{"s":"pong"}')
    elif t == "mood":
        v = d.get("v")
        if v:
            apply_mood(mood_from_str(v), True, bool(d.get("pin", False)))
    elif t == "page":
        v = d.get("v", 0)
        if 0 <= v < NUM_PAGES:
            G.page, G.page_user = v, True
            show_page()
    elif t == "msg":
        if d.get("text"):
            start_scroll(d["text"])
    elif t == "notify":
        if d.get("text"):
            show_notify(d["text"], d.get("icon", "info"))
    elif t == "song":
        if d.get("name"):
            song_by_name(d["name"])
    elif t == "music":
        ti = d.get("title")
        if ti:
            MU.title = asc(ti)[:31]
        if d.get("artist"):
            MU.artist = asc(d["artist"])[:23]
        MU.playing = bool(d.get("playing", False))
        MU.valid = True
        if ti:
            show_notify(MU.title, "music")
        if G.page == PAGE_MUSIC:
            page_music()
    elif t == "f1live":
        prev = F1L.sc
        F1L.p1 = str(d.get("driver", F1L.p1))[:7]
        F1L.p2 = str(d.get("p2", F1L.p2))[:7]
        F1L.gap = str(d.get("gap", F1L.gap))[:15]
        F1L.lap = d.get("lap", 0)
        F1L.total = d.get("total", 0)
        F1L.sc = bool(d.get("sc", False))
        F1L.valid = True
        if F1L.sc and not prev:
            apply_mood(M_SURPRISED, True, False)
        if G.page == PAGE_F1LIVE:
            page_f1live()
    elif t == "alarm":
        if len(G.alarms) < 4:
            a = {"h": d.get("h", 7), "m": d.get("m", 0), "armed": True,
                 "label": asc(d.get("label", "ALARM"))[:19]}
            G.alarms.append(a)
            show_notify("Alarm set %02d:%02d" % (a["h"], a["m"]), "alarm")
    elif t == "event":
        if len(G.events) < 4 and d.get("text"):
            G.events.append(asc(d["text"])[:31])
            show_notify(d["text"], "event")
    elif t == "volume":
        G.volume = max(0, min(10, int(d.get("v", 7))))
        cfg_save()
    elif t == "brightness":
        set_brightness(int(d.get("v", 2)))
        cfg_save()
    elif t == "sleep":
        enter_sleep()
    elif t == "wake":
        exit_sleep()
    elif t == "game":
        v = d.get("v", "snake")
        if v == "snake":
            G.page, G.page_user = PAGE_EYES, False
            snake_init()
        elif v == "stop":
            G.game = GAME_OFF
            eyes_home()
    elif t == "stopwatch":
        act = d.get("action", "start")
        if act == "start" and not G.sw_run:
            G.sw_start, G.sw_run = G.now, True
        elif act == "stop" and G.sw_run:
            G.sw_elapsed += el(G.sw_start)
            G.sw_run = False
        elif act == "reset":
            G.sw_elapsed, G.sw_run = 0, False
    elif t == "countdown":
        G.cd_end = tadd(G.now, int(d.get("seconds", 60)) * 1000)
        G.cd_active = True


_poll = select.poll()
_poll.register(sys.stdin, select.POLLIN)
_sbuf = ""


def tick_serial():
    """Read JSON lines from USB serial (only useful when REPL is not in use)."""
    global _sbuf
    while _poll.poll(0):
        ch = sys.stdin.read(1)
        if ch in ("\n", "\r"):
            if _sbuf:
                parse_cmd(_sbuf)
                _sbuf = ""
        elif len(_sbuf) < 511:
            _sbuf += ch


# ======================================================================
#  HTTP HELPERS + DATA FETCHERS
# ======================================================================
def wifi_ok():
    return G.wlan is not None and G.wlan.isconnected()


def fetch(url, method="GET", headers=None, data=None):
    """Returns (status_code, parsed_json_or_None). Never raises."""
    gc.collect()
    r = None
    try:
        r = requests.request(method, url, headers=headers or {}, data=data)
        code = r.status_code
        js = None
        if code == 200:
            try:
                js = r.json()
            except Exception:
                js = None
        return code, js
    except Exception as e:
        print("HTTP error:", e)
        return -1, None
    finally:
        if r:
            try:
                r.close()
            except Exception:
                pass
        gc.collect()


def urlq(s):
    out = ""
    for ch in s:
        if ch.isalpha() or ch.isdigit() or ch in "-_.~":
            out += ch
        else:
            out += "%%%02X" % ord(ch)
    return out


def urlunq(s):
    parts = s.replace("+", " ").split("%")
    out = parts[0]
    for p in parts[1:]:
        try:
            out += chr(int(p[:2], 16)) + p[2:]
        except ValueError:
            out += "%" + p
    return out


def iso_epoch(s):
    try:
        return time.mktime((int(s[0:4]), int(s[5:7]), int(s[8:10]),
                            int(s[11:13]), int(s[14:16]), int(s[17:19]), 0, 0))
    except Exception:
        return 0


def iso_utc(t):
    y, mo, d, h, mi, s = time.gmtime(t)[:6]
    return "%04d-%02d-%02dT%02d:%02d:%02d" % (y, mo, d, h, mi, s)


# ---- time ------------------------------------------------------------
def sync_ntp():
    for host in (NTP1, NTP2):
        ntptime.host = host
        for _ in range(2):
            try:
                ntptime.settime()
                return True
            except OSError:
                time.sleep_ms(300)
    return False


def update_time():
    lt = time.localtime(time.time() + TZ_OFFSET_SEC)
    if lt[0] < 2024:
        return
    T.h, T.m, T.s, T.day, T.valid = lt[3], lt[4], lt[5], DAYS[lt[6]], True
    if T.s == 0:
        check_alarms()
        if T.m == 0:
            check_night()
        wsj(s="time", h=T.h, m=T.m, day=T.day)


# ---- weather (Open-Meteo) ---------------------------------------------
def fetch_weather():
    if not wifi_ok():
        return
    url = ("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
           "&current_weather=true&wind_speed_unit=kmh" % (WX_LAT, WX_LON))
    code, js = fetch(url)
    try:
        cw = js["current_weather"]
        WX.temp = float(cw["temperature"])
        WX.wind = float(cw["windspeed"])
        WX.code = c = int(cw["weathercode"])
    except Exception:
        return
    WX.valid = True
    if c == 0:
        WX.desc = "Clear sky"
    elif c <= 2:
        WX.desc = "Partly cloudy"
    elif c <= 3:
        WX.desc = "Overcast"
    elif c <= 9:
        WX.desc = "Fog"
    elif c <= 29:
        WX.desc = "Drizzle/Rain"
    elif c <= 67:
        WX.desc = "Rain"
    elif c <= 77:
        WX.desc = "Snow"
    elif c <= 82:
        WX.desc = "Showers"
    elif c <= 99:
        WX.desc = "Thunderstorm"
    else:
        WX.desc = "Unknown"
    wm = M_IDLE
    if c == 0:
        wm = M_HAPPY
    elif c <= 3:
        wm = M_IDLE
    elif c <= 67:
        wm = M_SAD
    elif c <= 77:
        wm = M_SURPRISED
    elif c >= 95:
        wm = M_ANGRY
    if wm != M_IDLE:
        apply_mood(wm, False, False)
    wsj(s="wx", t=WX.temp, w=WX.wind, c=WX.code, d=WX.desc)


# ---- F1 standings (Jolpica / Ergast) ----------------------------------
def fetch_f1_standings():
    if not wifi_ok():
        return
    code, js = fetch("http://api.jolpi.ca/ergast/f1/current/driverStandings.json")
    try:
        lst = js["MRData"]["StandingsTable"]["StandingsLists"][0]["DriverStandings"]
        if len(lst) >= 3:
            F1S.p1 = lst[0]["Driver"].get("code", "---")
            F1S.p1pts = str(lst[0]["points"])
            F1S.team = lst[0]["Constructors"][0]["name"]
            F1S.p2 = lst[1]["Driver"].get("code", "---")
            F1S.p2pts = str(lst[1]["points"])
            F1S.p3 = lst[2]["Driver"].get("code", "---")
            F1S.p3pts = str(lst[2]["points"])
            F1S.valid = True
    except Exception:
        pass
    time.sleep_ms(200)
    code, js = fetch("http://api.jolpi.ca/ergast/f1/current/next.json")
    try:
        race = js["MRData"]["RaceTable"]["Races"][0]
        F1S.next_name = race["raceName"]
        y, mo, d = [int(x) for x in race["date"].split("-")]
        hh = mm = 0
        if race.get("time"):
            hh, mm = [int(x) for x in race["time"].split(":")[:2]]
        diff = time.mktime((y, mo, d, hh, mm, 0, 0, 0)) - time.time()
        if diff > 0:
            F1S.next_days = diff // 86400
            F1S.next_hrs = (diff % 86400) // 3600
            F1S.next_valid = True
    except Exception:
        pass
    snd("f1")
    apply_mood(M_EXCITED, False, False)
    if F1S.valid:
        wsj(s="f1stand", p1=F1S.p1, p1pts=F1S.p1pts, team=F1S.team, p2=F1S.p2,
            p2pts=F1S.p2pts, p3=F1S.p3, p3pts=F1S.p3pts, nextName=F1S.next_name,
            nextDays=F1S.next_days, nextHrs=F1S.next_hrs)


# ---- F1 live (OpenF1) --------------------------------------------------
OF1 = "https://api.openf1.org/v1/"


def fetch_openf1_session():
    if not wifi_ok():
        return
    code, js = fetch(OF1 + "sessions?session_key=latest")
    G.of1_has = False
    F1L.valid = False
    try:
        s = js[0]
        st = iso_epoch(s.get("date_start") or "")
        en = iso_epoch(s.get("date_end") or "")
        F1L.session = (s.get("session_name") or "---")[:19]
        F1L.circuit = (s.get("circuit_short_name") or "---")[:15]
        n = time.time()
        if st and en and st - 1800 <= n <= en + 900:
            G.of1_key = s.get("session_key", 0)
            G.of1_has = True
        else:
            F1L.session = "No session now"
    except Exception:
        F1L.session = "No session now"


def fetch_openf1_live():
    if not wifi_ok() or not G.of1_has or not G.of1_key:
        return
    k = G.of1_key
    win = iso_utc(time.time() - 120)          # only ask for the last 2 minutes
    win5 = iso_utc(time.time() - 300)

    # latest lap number of car #1
    code, js = fetch(OF1 + "laps?session_key=%d&driver_number=1&date_start%%3E%%3D%s" % (k, win5))
    try:
        if js:
            F1L.lap = js[-1].get("lap_number", F1L.lap) or F1L.lap
    except Exception:
        pass
    time.sleep_ms(100)

    # top positions
    code, js = fetch(OF1 + "position?session_key=%d&position%%3C%%3D3&date%%3E%%3D%s" % (k, win))
    try:
        for pos in js or []:
            if pos.get("position") == 1:
                F1L.p1 = str(pos.get("driver_number"))
            elif pos.get("position") == 2:
                F1L.p2 = str(pos.get("driver_number"))
    except Exception:
        pass
    time.sleep_ms(100)

    # gap of P2 to leader
    if F1L.p2.isdigit():
        code, js = fetch(OF1 + "intervals?session_key=%d&driver_number=%s&date%%3E%%3D%s"
                         % (k, F1L.p2, win))
        try:
            g = js[-1].get("gap_to_leader")
            F1L.gap = "+%.3fs" % g if isinstance(g, (int, float)) else str(g)[:15]
        except Exception:
            pass
    F1L.valid = True

    # safety car
    prev = F1L.sc
    F1L.sc = False
    code, js = fetch(OF1 + "race_control?session_key=%d&category=SafetyCar" % k)
    try:
        if js and "DEPLOYED" in js[-1].get("message", "").upper():
            F1L.sc = True
    except Exception:
        pass
    if F1L.sc and not prev:
        apply_mood(M_SURPRISED, True, False)
    if G.page == PAGE_F1LIVE:
        page_f1live()
    wsj(s="f1live", p1=F1L.p1, p2=F1L.p2, gap=F1L.gap, lap=F1L.lap, sc=F1L.sc,
        session=F1L.session, circuit=F1L.circuit)


# ---- Spotify (direct on ESP32) -----------------------------------------
def sp_exchange(code_or_refresh, mode):
    """mode 0 = authorization code, 1 = refresh token."""
    if not wifi_ok():
        return False
    cred = ("%s:%s" % (SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET)).encode()
    auth = "Basic " + binascii.b2a_base64(cred).decode().strip()
    if mode == 0:
        body = "grant_type=authorization_code&code=%s&redirect_uri=%s" % (
            urlq(code_or_refresh), urlq(SPOTIFY_REDIRECT_URI))
    else:
        body = "grant_type=refresh_token&refresh_token=" + urlq(code_or_refresh)
    code, js = fetch("https://accounts.spotify.com/api/token", "POST",
                     {"Content-Type": "application/x-www-form-urlencoded",
                      "Authorization": auth}, body)
    if code == 200 and js and js.get("access_token"):
        G.sp_at = js["access_token"]
        G.sp_exp = tadd(tk(), (int(js.get("expires_in", 3600)) - 60) * 1000)
        G.authorized = True
        rt = js.get("refresh_token")
        if rt and len(rt) > 5:
            G.sp_rt = rt
            cfg_save()
        return True
    return False


def fetch_spotify():
    if not wifi_ok() or not G.authorized:
        return
    if not G.sp_at or td(tk(), G.sp_exp) >= 0:
        if not G.sp_rt or not sp_exchange(G.sp_rt, 1):
            return
    code, js = fetch("https://api.spotify.com/v1/me/player/currently-playing"
                     "?market=LK&additional_types=track",
                     headers={"Authorization": "Bearer " + G.sp_at})
    if code == 200 and js:
        item = js.get("item") or {}
        title = asc(item.get("name", "---"))[:31]
        try:
            artist = asc(item["artists"][0]["name"])[:23]
        except Exception:
            artist = "---"
        dur = item.get("duration_ms", 1) or 1
        changed = title != MU.title
        MU.title, MU.artist = title, artist
        MU.progress = int(100.0 * js.get("progress_ms", 0) / dur)
        MU.playing = bool(js.get("is_playing", False))
        MU.valid = True
        if MU.playing and changed:
            show_notify(title, "music")
            apply_mood(M_HAPPY, False, False)
        if G.page == PAGE_MUSIC:
            page_music()
        wsj(s="music", title=title, artist=artist, playing=MU.playing, pct=MU.progress)
    elif code == 204:
        MU.playing = False
        if G.page == PAGE_MUSIC:
            page_music()
    elif code == 401:
        G.sp_at = ""


# ======================================================================
#  HTTP + WEBSOCKET SERVER  (non-blocking, polled from main loop)
# ======================================================================
CSS = ("body{background:#06060f;color:#dde1ff;font-family:monospace;padding:30px;"
       "max-width:480px;margin:auto}h2{color:#7b4fff}.sp h2{color:#1DB954}"
       "p{color:#888}.btn{display:inline-block;background:#1DB954;color:#000;"
       "padding:12px 28px;border-radius:24px;text-decoration:none;font-weight:bold;"
       "margin-top:16px}.red{background:#c0392b;color:#fff}"
       "input,button{display:block;width:100%;margin:12px 0;padding:10px;"
       "background:#111;color:#dde1ff;border:1px solid #2a2a4a;border-radius:6px}"
       "button{background:#7b4fff;color:#fff;border:0;cursor:pointer}")


def html(body, extra=""):
    return ('<!DOCTYPE html><html><head><meta charset="utf-8"><title>Emo Robot</title>'
            "<style>" + CSS + "</style>" + extra + "</head><body>" + body + "</body></html>")


def send(cl, body, status="200 OK", ctype="text/html"):
    b = body.encode() if isinstance(body, str) else body
    cl.send(("HTTP/1.1 %s\r\nContent-Type: %s\r\nContent-Length: %d\r\n"
             "Connection: close\r\n\r\n" % (status, ctype, len(b))).encode() + b)


UPDATE_JS = ("<script>async function up(){let f=document.getElementById('f').files[0];"
             "if(!f)return;let p=prompt('Password');"
             "let r=await fetch('/update?pw='+encodeURIComponent(p),{method:'POST',"
             "body:await f.text()});document.getElementById('o').innerText=await r.text()}"
             "</script>")


def route(cl, method, path, args, rest, clen):
    """Returns an optional callable to run after the socket is closed."""
    if path in ("/", "/update") and method == "GET":
        send(cl, html("<h2>&#129302; Emo Robot v10 (MicroPython)</h2>"
                      "<p>Upload a new <code>main.py</code>. The board reboots after upload.</p>"
                      "<input type='file' id='f' accept='.py'>"
                      "<button onclick='up()'>&#9889; Upload &amp; Reboot</button>"
                      "<p id='o'></p><a href='/reboot' style='color:#ff4fa3'>Reboot</a> | "
                      "<a href='/spotify' style='color:#1DB954'>Spotify</a>", UPDATE_JS))
    elif path == "/update" and method == "POST":
        if args.get("pw") != OTA_PASSWORD:
            send(cl, "Bad password", "403 Forbidden", "text/plain")
            return
        got = len(rest)
        with open("main.py.new", "wb") as f:
            f.write(rest)
            while got < clen:
                c = cl.recv(min(1024, clen - got))
                if not c:
                    break
                f.write(c)
                got += len(c)
        if got != clen:
            os.remove("main.py.new")
            send(cl, "Upload incomplete", "400 Bad Request", "text/plain")
            return
        os.rename("main.py.new", "main.py")
        send(cl, "Flash OK! Rebooting...", ctype="text/plain")
        return lambda: (time.sleep_ms(500), machine.reset())
    elif path == "/reboot":
        send(cl, "Rebooting...", ctype="text/plain")
        return lambda: (time.sleep_ms(500), machine.reset())
    elif path == "/spotify":
        if G.authorized:
            send(cl, html("<h2>&#9654; Spotify Connected</h2><p>Polling every 15s</p>"
                          "<p>Now: <b>%s</b> by <b>%s</b></p>"
                          "<a class='btn red' href='/spotify/logout'>Disconnect Spotify</a>"
                          % (MU.title if MU.valid else "---", MU.artist if MU.valid else "---"))
                 .replace("<body>", "<body class='sp'>"))
        else:
            url = ("https://accounts.spotify.com/authorize?response_type=code&client_id=%s"
                   "&scope=%s&redirect_uri=%s&show_dialog=true"
                   % (SPOTIFY_CLIENT_ID, urlq("user-read-currently-playing user-read-playback-state"),
                      urlq(SPOTIFY_REDIRECT_URI)))
            send(cl, html("<h2>&#129302; Emo Robot &mdash; Spotify</h2>"
                          "<p>Connect Spotify to show now-playing on the OLED. Only needed once.</p>"
                          "<a class='btn' href='%s'>&#9654; Login with Spotify</a>" % url)
                 .replace("<body>", "<body class='sp'>"))
    elif path == "/callback":
        code, err = args.get("code", ""), args.get("error", "")
        if err or not code:
            send(cl, "<h2 style='color:red'>Spotify auth failed: %s</h2>" % err)
            return
        send(cl, html("<h2>&#9654; Authorising...</h2><p>Exchanging token, please wait...</p>",
                      "<meta http-equiv='refresh' content='5;url=/spotify'>")
             .replace("<body>", "<body class='sp'>"))

        def finish():
            if sp_exchange(code, 0):
                clear()
                text("Spotify", 32, 20)
                text("connected!", 24, 32)
                show()
                snd("happy")
                wait(1500)
                eyes_home()
        return finish
    elif path == "/spotify/logout":
        G.sp_at = G.sp_rt = ""
        G.authorized = False
        G.sp_exp = 0
        cfg_save()
        MU.valid = MU.playing = False
        send(cl, "<meta http-equiv='refresh' content='2;url=/spotify'><p>Disconnected.</p>")
    else:
        send(cl, "Not found", "404 Not Found", "text/plain")


class Server:
    def __init__(self):
        self.http = self._listen(80)
        self.wsl = self._listen(81)
        self.ws = None
        self.buf = b""

    @staticmethod
    def _listen(port):
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("0.0.0.0", port))
        s.listen(2)
        s.setblocking(False)
        return s

    # -- polling ---------------------------------------------------------
    def poll(self):
        try:
            cl, _ = self.http.accept()
            self.handle_http(cl)
        except OSError:
            pass
        try:
            cl, _ = self.wsl.accept()
            self.ws_handshake(cl)
        except OSError:
            pass
        if self.ws:
            self.ws_read()

    # -- HTTP ------------------------------------------------------------
    def handle_http(self, cl):
        post = None
        try:
            cl.settimeout(3)
            d = b""
            while b"\r\n\r\n" not in d and len(d) < 4096:
                c = cl.recv(512)
                if not c:
                    break
                d += c
            head, _, rest = d.partition(b"\r\n\r\n")
            lines = head.decode().split("\r\n")
            method, url, _ = lines[0].split(" ", 2)
            path, _, qs = url.partition("?")
            args = {}
            for kv in qs.split("&"):
                if "=" in kv:
                    k, v = kv.split("=", 1)
                    args[k] = urlunq(v)
            clen = 0
            for ln in lines[1:]:
                if ln.lower().startswith("content-length:"):
                    clen = int(ln.split(":", 1)[1])
            post = route(cl, method, path, args, rest, clen)
        except Exception as e:
            print("http err:", e)
        try:
            cl.close()
        except Exception:
            pass
        if post:
            post()

    # -- WebSocket ---------------------------------------------------------
    def ws_handshake(self, cl):
        try:
            cl.settimeout(2)
            req = cl.recv(1024).decode()
            key = None
            for ln in req.split("\r\n"):
                if ln.lower().startswith("sec-websocket-key:"):
                    key = ln.split(":", 1)[1].strip()
            if not key:
                cl.close()
                return
            acc = binascii.b2a_base64(hashlib.sha1(
                (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode().strip()
            cl.send(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                     "Connection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n" % acc).encode())
            cl.setblocking(False)
            self.ws_close()
            self.ws = cl
            self.buf = b""
            self.ws_send('{"s":"ok","v":10}')
        except Exception as e:
            print("ws hs err:", e)
            try:
                cl.close()
            except Exception:
                pass

    def ws_close(self):
        if self.ws:
            try:
                self.ws.close()
            except Exception:
                pass
        self.ws = None
        self.buf = b""

    def ws_send(self, msg):
        if not self.ws:
            return
        p = msg.encode()
        n = len(p)
        h = bytes([0x81, n]) if n < 126 else bytes([0x81, 126, n >> 8, n & 255])
        try:
            self.ws.send(h + p)
        except OSError:
            self.ws_close()

    def ws_read(self):
        try:
            d = self.ws.recv(512)
        except OSError:
            return
        if d is None:
            return
        if not d:
            self.ws_close()
            return
        self.buf += d
        if len(self.buf) > 2048:
            self.buf = b""
            return
        while len(self.buf) >= 2:
            b = self.buf
            op, ln, masked, i = b[0] & 15, b[1] & 127, b[1] & 128, 2
            if ln == 126:
                if len(b) < 4:
                    break
                ln, i = (b[2] << 8) | b[3], 4
            elif ln == 127:
                self.ws_close()
                return
            if masked:
                if len(b) < i + 4 + ln:
                    break
                mk = b[i:i + 4]
                i += 4
                pl = bytes(b[i + j] ^ mk[j & 3] for j in range(ln))
            else:
                if len(b) < i + ln:
                    break
                pl = b[i:i + ln]
            self.buf = b[i + ln:]
            if op == 1:
                parse_cmd(pl.decode())
            elif op == 8:
                self.ws_close()
                return
            elif op == 9:
                try:
                    self.ws.send(b"\x8a" + bytes([len(pl)]) + pl)
                except OSError:
                    self.ws_close()
                    return


# ======================================================================
#  BOOT
# ======================================================================
def wakeup_anim():
    reset_eyes()
    for h in range(0, EH + 1, 4):
        clear()
        rrect(G.lx - EW // 2, G.ly - h // 2, EW, h, ER)
        rrect(G.rx - EW // 2, G.ry - h // 2, EW, h, ER)
        show()
        time.sleep_ms(40)


def boot_screen():
    clear()
    text("EMO ROBOT  v10", 0, 0)
    oled.hline(0, 10, W, 1)
    text("ESP32 + SSD1306", 0, 14)
    text("Open-Meteo wx", 0, 24)
    text("F1: Jolpica+OF1", 0, 34)
    text("Spotify + WS", 0, 44)
    text("WebREPL /update", 0, 54)
    show()


def msg_screen(*lines):
    clear()
    for i, ln in enumerate(lines):
        text(ln[:16], 0, i * 12)
    show()


def setup():
    G.now = tk()
    G.last_loop = G.now
    cfg_load()
    reset_eyes()
    clear()
    show()
    snd("boot")
    wait(300)
    boot_screen()
    wait(1400)
    wakeup_anim()
    wait(200)
    eye_happy()
    wait(700)
    eyes_home()

    msg_screen("CONNECTING WiFi", WIFI_SSID, "Please wait...")
    G.wlan = network.WLAN(network.STA_IF)
    G.wlan.active(True)
    G.wlan.connect(WIFI_SSID, WIFI_PASS)
    tries = 0
    while not G.wlan.isconnected() and tries < 40:
        wait(500)
        tries += 1

    if G.wlan.isconnected():
        ip = G.wlan.ifconfig()[0]
        snd("wifiok")
        msg_screen("WiFi CONNECTED!", ip, "WS :81 HTTP :80", "/update /spotify")
        print('{"s":"wifi_ok","ip":"%s"}' % ip)
        sync_ntp()
        update_time()
        G.net = Server()
        gc.collect()
        fetch_weather()
        fetch_f1_standings()
        fetch_openf1_session()
        fetch_spotify()
    else:
        snd("wififail")
        msg_screen("WiFi FAILED", "Check credentials")
        print('{"s":"wifi_fail"}')

    wait(2500)
    eyes_home()
    G.now = tk()
    G.last_loop = G.last_blink = G.last_idle = G.last_page = G.now
    G.last_burn = G.last_rand = G.now
    G.t_last = [tadd(G.now, -10000)] * 6
    print('{"s":"ready","v":10}')


# ======================================================================
#  MAIN LOOP
# ======================================================================
def main():
    setup()
    t_time = t_wx = t_f1 = t_sess = t_live = t_music = t_gc = G.now
    while True:
        try:
            G.now = tk()
            G.up_ms += el(G.last_loop)
            G.last_loop = G.now

            if G.net:
                G.net.poll()
            tick_serial()
            tick_audio()
            tick_blink()
            tick_mood()
            handle_touch()
            tick_scroll()
            tick_notify()
            tick_snake()
            tick_burn()

            if el(t_time) >= TIME_IV:
                t_time = G.now
                update_time()
                if G.page == PAGE_CLOCK and not (G.mood_active or G.scroll or G.notify):
                    page_clock()

            if G.cd_active and due(G.cd_end):
                G.cd_active = False
                snd("alarm")
                show_notify("TIME'S UP!", "alarm")
                apply_mood(M_EXCITED, False, False)

            if el(t_gc) > 30000:
                t_gc = G.now
                gc.collect()

            if not G.sleep:
                if not G.mood_active and el(G.last_blink) > BLINK_IV_MS:
                    G.last_blink = G.now
                    if G.mood == M_IDLE and G.game == GAME_OFF:
                        start_blink()
                if not G.mood_active and el(G.last_idle) > IDLE_IV and G.game == GAME_OFF:
                    G.last_idle = G.now
                    do_idle()
                if not (G.mood_active or G.blink or G.scroll or G.notify) and G.game == GAME_OFF:
                    if el(G.last_page) > PAGE_IV:
                        G.last_page = G.now
                        if G.page != PAGE_EYES:
                            show_page()

                if wifi_ok():
                    if el(t_wx) >= WX_IV:
                        t_wx = G.now
                        fetch_weather()
                    if el(t_f1) >= F1_IV:
                        t_f1 = G.now
                        fetch_f1_standings()
                    if el(t_sess) >= F1SESS_IV:
                        t_sess = G.now
                        fetch_openf1_session()
                    if G.of1_has and el(t_live) >= F1LIVE_IV:
                        t_live = G.now
                        fetch_openf1_live()
                    if el(t_music) >= MUSIC_IV:
                        t_music = G.now
                        fetch_spotify()
            time.sleep_ms(5)
        except Exception as e:           # keep the robot alive; Ctrl-C still works
            sys.print_exception(e)
            gc.collect()
            time.sleep_ms(200)


main()
