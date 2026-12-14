#!/usr/bin/env python3
"""phone-scroll: use a phone as a smooth scroll surface for this PC.

The phone opens a small page served here: a native scroller whose position it
streams over a WebSocket. A render thread replays that position through a
jitter buffer and emits touchpad-style scrolling (axis source "finger", pixel
values) on a wlr virtual pointer, so browsers move the page 1:1 instead of
animating wheel clicks.

Extras for reading: two-finger swipes press the site's next/previous keys and
pinches zoom (Hyprland send_shortcut into the window under the mouse),
auto-scroll glides at a steady speed, and an optional read-aloud reader
(`reader` in the config) can be switched from the phone.

Stdlib only: the Wayland wire protocol and WebSocket framing are done by hand.
"""
import asyncio
import base64
import bisect
import collections
import glob
import hashlib
import hmac
import json
import math
import os
import random
import re
import secrets
import shlex
import shutil
import signal
import socket
import statistics
import struct
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
WEB = HERE / 'web'
CONF_DIR = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'phone-scroll'
STATE_DIR = Path(os.environ.get('XDG_STATE_HOME') or Path.home() / '.local/state') / 'phone-scroll'
CONF = CONF_DIR / 'config.json'

DEFAULTS = {
    'port': 8765,
    'speed': 2.0,          # screen CSS px per phone CSS px
    'natural': True,       # finger up = page moves up (iPhone style)
    'px_per_unit': 1.0,    # browser CSS px per virtual-pointer axis unit, measured by calibration
    'calibrated': False,
    'emit_hz': 1000,
    # Keep the browser's touchpad gesture open this long after a stroke. Browsers hold back the
    # first event of every new gesture until the page may cancel it (Zen longer than Chromium),
    # so ending the gesture after each stroke made every stroke start late.
    'hold_ms': 1500,
    'auto_speed': 90.0,        # auto-scroll, screen CSS px per second
    'swipe_right_next': True,  # two fingers pulled right = next chapter
    'keep_awake': True,        # iPhone: keep its screen on while the page is open
    'two_tap': True,           # a two-finger tap on the phone = the reader's "read from here"
    # Keys pressed in the browser window under the mouse ("MODS+key", Hyprland key names).
    # Many reading sites use n / b (or ] / [) for the next / previous chapter.
    'keys': {'next': 'n', 'prev': 'b', 'zoomin': 'CTRL+equal', 'zoomout': 'CTRL+minus'},
    # Optional read-aloud reader, e.g. {"cmd": "my-reader", "proc": "my_reader"}: see Reader.
    'reader': None,
}

# How scrolling feels: tuned live from the Omarchy widget or `phone-scroll set key=value`.
# Numbers are (default, min, max).
FEEL = {
    'speed': (2.0, 0.3, 8.0),
    'hold_ms': (1500.0, 0.0, 3000.0),
    'emit_hz': (1000.0, 100.0, 2000.0),
    'auto_speed': (90.0, 10.0, 600.0),
    # The replay plays the phone's curve back this much later than real time: one phone frame,
    # less the prediction, plus how late samples have been arriving, plus this margin.
    'delay_margin_ms': (2.0, -20.0, 30.0),
    'predict_ms': (8.0, 0.0, 16.0),       # extrapolate past the newest sample by at most this ...
    'follow_ms': (10.0, 0.0, 40.0),       # a gap to the phone's curve closes over about this (0: jump)
    'ease_px': (1.0, 0.0, 4.0),           # at low speed, motion is let out over this much phone travel ...
    'ease_max_ms': (1.0, 0.0, 60.0),      # ... taking at most this long (0: no easing)
    'reverse_px': (1.0, 0.0, 4.0),        # phone px it must turn back before the PC turns with it
}
FEEL_FLAGS = {
    'natural': True,
    'instant': False,        # each phone frame goes out the moment it arrives: no buffer, no smoothing
    'decel_predict': True,   # while a fling slows, the prediction slows too
}
# Starting points for tuning. 'nov16' is the replay as it was before the Nov 17 smoothing, which
# won two blind A/Bs on 2026-11-28 (whole-px iPhone positions made easing cost up to 60 ms).
PRESETS = {
    'instant': {'instant': True},
    'nov16': {'instant': False, 'follow_ms': 0.0, 'ease_max_ms': 0.0, 'reverse_px': 0.0, 'decel_predict': False,
              'predict_ms': 8.0, 'delay_margin_ms': 2.0},
    'smooth': {'instant': False, 'follow_ms': 10.0, 'ease_px': 1.0, 'ease_max_ms': 40.0, 'reverse_px': 1.0,
               'decel_predict': True, 'predict_ms': 8.0, 'delay_margin_ms': 2.0},
}
for _k, _v in FEEL.items():
    DEFAULTS.setdefault(_k, _v[0])
DEFAULTS.update({k: v for k, v in FEEL_FLAGS.items() if k not in DEFAULTS})

# Resampling rules from Chromium's ui/base/prediction/linear_resampling.cc
RESAMPLE_MIN_DT = 2.0      # ms: never extrapolate from two samples closer than this
SEND_DELAY_GUESS = 4.0     # ms from a phone frame to its sample being sent, until measured
WS_MAX = 8 << 20
STATUS = Path(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}') / 'phone-scroll' / 'status.json'


def now_ms():
    return time.monotonic_ns() / 1e6


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


# ---------------------------------------------------------------- config

class Config:
    def __init__(self):
        data = {}
        try:
            data = json.loads(CONF.read_text())
        except FileNotFoundError:
            pass
        except Exception as e:
            log('config unreadable, using defaults:', e)
        self.d = {**DEFAULTS, **data}
        if not isinstance(self.d.get('token'), str) or len(self.d['token']) < 16:
            self.d['token'] = secrets.token_urlsafe(18)
        self.save()

    def __getitem__(self, k):
        return self.d[k]

    def update(self, **kw):
        self.d.update(kw)
        self.save()

    def save(self):
        CONF_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = CONF.with_suffix('.tmp')
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump(self.d, f, indent=2)
            f.write('\n')
        os.replace(tmp, CONF)

    def public(self):
        return {k: self.d[k] for k in ('speed', 'natural', 'calibrated', 'auto_speed', 'swipe_right_next',
                                       'keep_awake', 'two_tap')}

    def feel(self):
        return {k: self.d[k] for k in (*FEEL, *FEEL_FLAGS)}


# ---------------------------------------------------------------- Wayland

def _u32(v):
    return struct.pack('<I', v & 0xffffffff)


def _i32(v):
    return struct.pack('<i', v)


def _str(s):
    b = s.encode() + b'\0'
    return _u32(len(b)) + b + b'\0' * (-len(b) % 4)


class Wayland:
    """Just enough of a Wayland client for one wlr virtual pointer."""
    MGR = 'zwlr_virtual_pointer_manager_v1'
    # zwlr_virtual_pointer_v1 request opcodes
    AXIS, FRAME, AXIS_SOURCE, AXIS_STOP = 3, 4, 5, 6
    FINGER, VERTICAL = 1, 0

    def __init__(self):
        self.sock = None
        self.vp = None
        self.lock = threading.Lock()
        self.last_fail = 0.0

    @staticmethod
    def _msg(obj, op, payload=b''):
        return struct.pack('<II', obj, ((8 + len(payload)) << 16) | op) + payload

    @staticmethod
    def _path():
        rt = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
        name = os.environ.get('WAYLAND_DISPLAY')
        if name:
            return name if name.startswith('/') else os.path.join(rt, name)
        socks = sorted(p for p in glob.glob(os.path.join(rt, 'wayland-[0-9]*')) if not p.endswith('.lock'))
        if not socks:
            raise RuntimeError('no Wayland socket found')
        return socks[0]

    @staticmethod
    def _recv_exact(c, n):
        while len(c[1]) < n:
            chunk = c[0].recv(4096)
            if not chunk:
                raise ConnectionError('compositor closed the connection')
            c[1] += chunk
        out, c[1] = c[1][:n], c[1][n:]
        return out

    def _event(self, c=None):
        c = c or self.conn                   # [socket, read buffer], one per connection
        obj, word = struct.unpack('<II', self._recv_exact(c, 8))
        return obj, word & 0xffff, self._recv_exact(c, (word >> 16) - 8)

    @staticmethod
    def _read_str(data, off):
        n, = struct.unpack_from('<I', data, off)
        return data[off + 4:off + 3 + n].decode(errors='replace'), off + 4 + ((n + 3) & ~3)

    def _check(self, obj, op, data):
        if obj == 1 and op == 0:   # wl_display.error
            oid, code = struct.unpack_from('<II', data, 0)
            msg, _ = self._read_str(data, 8)
            raise RuntimeError(f'Wayland error on object {oid}, code {code}: {msg}')

    def _new_id(self):
        self.last_id += 1
        return self.last_id

    def _roundtrip(self, on_event=None):
        cb = self._new_id()
        self.sock.sendall(self._msg(1, 0, _u32(cb)))   # wl_display.sync
        while True:
            obj, op, data = self._event()
            self._check(obj, op, data)
            if obj == cb and op == 0:
                return
            if on_event:
                on_event(obj, op, data)

    def connect(self):
        self.close()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(self._path())
        self.sock, self.conn, self.last_id = s, [s, b''], 1
        reg = self._new_id()
        s.sendall(self._msg(1, 1, _u32(reg)))         # wl_display.get_registry
        found = {}

        def on_global(obj, op, data):
            if obj == reg and op == 0:
                name, = struct.unpack_from('<I', data, 0)
                found[self._read_str(data, 4)[0]] = name

        self._roundtrip(on_global)
        for iface in ('wl_seat', self.MGR):
            if iface not in found:
                raise RuntimeError(f'compositor does not offer {iface}')
        seat, mgr, vp = self._new_id(), self._new_id(), self._new_id()
        s.sendall(self._msg(reg, 0, _u32(found['wl_seat']) + _str('wl_seat') + _u32(1) + _u32(seat))
                  + self._msg(reg, 0, _u32(found[self.MGR]) + _str(self.MGR) + _u32(1) + _u32(mgr))
                  + self._msg(mgr, 0, _u32(seat) + _u32(vp)))   # create_virtual_pointer(seat)
        self._roundtrip()
        self.vp = vp
        threading.Thread(target=self._reader, args=(s, self.conn), daemon=True, name='wayland').start()

    def _reader(self, s, c):
        try:
            while self.sock is s:
                self._check(*self._event(c))
        except Exception as e:
            if self.sock is s:
                log('wayland:', e)
                self.sock = self.vp = None

    def close(self):
        s, self.sock, self.vp = self.sock, None, None
        if s:
            try:
                s.shutdown(socket.SHUT_RDWR)
                s.close()
            except OSError:
                pass

    def _send(self, build):
        with self.lock:
            for attempt in (0, 1):
                try:
                    if self.vp is None:
                        if attempt == 0 and now_ms() - self.last_fail < 2000:
                            return
                        self.connect()
                    self.sock.sendall(build(self.vp))
                    return
                except Exception as e:
                    self.last_fail = now_ms()
                    log('wayland send failed:', e)
                    self.close()

    def scroll(self, fixed, t):
        """One frame of finger scrolling; fixed = 24.8 axis value."""
        self._send(lambda vp: self._msg(vp, self.AXIS_SOURCE, _u32(self.FINGER))
                   + self._msg(vp, self.AXIS, _u32(t) + _u32(self.VERTICAL) + _i32(fixed))
                   + self._msg(vp, self.FRAME))

    def stop(self, t):
        """Finger lifted: ends the browser's pan gesture."""
        self._send(lambda vp: self._msg(vp, self.AXIS_SOURCE, _u32(self.FINGER))
                   + self._msg(vp, self.AXIS_STOP, _u32(t) + _u32(self.VERTICAL))
                   + self._msg(vp, self.FRAME))


# ---------------------------------------------------------------- desktop actions

class Hypr:
    """Key presses into the window under the mouse (the one the scrolling goes to),
    through Hyprland's send_shortcut, which needs no focus change."""
    KEY_RE = re.compile(r'(code:\d{1,3}|[A-Za-z0-9_]{1,32})')
    MODS_RE = re.compile(r'[A-Z ]{0,40}')

    @staticmethod
    def _sock():
        rt = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
        sig = os.environ.get('HYPRLAND_INSTANCE_SIGNATURE')
        p = os.path.join(rt, 'hypr', sig or '-', '.socket.sock')
        if sig and os.path.exists(p):
            return p
        socks = sorted(glob.glob(os.path.join(rt, 'hypr', '*', '.socket.sock')), key=os.path.getmtime)
        if not socks:
            raise RuntimeError('Hyprland socket not found')
        return socks[-1]                     # Hyprland was restarted since this service started

    def req(self, cmd):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(2)
            s.connect(self._sock())
            s.sendall(cmd.encode())
            out = b''
            while chunk := s.recv(65536):
                out += chunk
        return out.decode(errors='replace')

    def json(self, what):
        return json.loads(self.req('j/' + what) or 'null')

    def window_at_cursor(self):
        cur = self.json('cursorpos')
        x, y = cur['x'], cur['y']
        shown = {}                           # workspace id -> 1 on screen, 2 open scratchpad
        for m in self.json('monitors') or []:
            shown[m['activeWorkspace']['id']] = 1
            sp = (m.get('specialWorkspace') or {}).get('id', 0)
            if sp:
                shown[sp] = 2
        best = None
        for c in self.json('clients') or []:
            layer = shown.get(c['workspace']['id'])
            if not layer or c.get('hidden') or not c.get('mapped', True):
                continue
            (cx, cy), (w, h) = c['at'], c['size']
            if not (cx <= x < cx + w and cy <= y < cy + h):
                continue
            rank = (layer, bool(c.get('fullscreen')), bool(c.get('floating')), -c.get('focusHistoryID', 99))
            if best is None or rank > best[0]:
                best = (rank, c)
        return best[1] if best else self.json('activewindow')

    def layout_index(self):
        kbs = (self.json('devices') or {}).get('keyboards', [])
        main = next((k for k in kbs if k.get('main')), kbs[0] if kbs else {})
        return int(main.get('active_layout_index') or 0)

    def press(self, combo):
        """combo 'MODS+key' -> (ok, what happened)."""
        mods, _, key = combo.rpartition('+')
        mods = mods.replace('+', ' ').upper()
        if not (self.KEY_RE.fullmatch(key) and self.MODS_RE.fullmatch(mods)):
            return False, f'bad key {combo!r}'
        win = self.window_at_cursor()
        if not win or not win.get('address'):
            return False, 'no window under the mouse'
        # The site reads the typed character: with the Arabic layout active, "n" could arrive
        # as an Arabic letter. Type it on the first (US) layout, then switch back.
        idx = self.layout_index()
        if idx:
            self.req('switchxkblayout all 0')
        try:
            out = self.req(f'dispatch hl.dsp.send_shortcut({{ mods = "{mods}", key = "{key}", '
                           f'window = "address:{win["address"]}" }})').strip()
        finally:
            if idx:
                self.req(f'switchxkblayout all {idx}')
        return out in ('', 'ok'), f"{combo} -> {win.get('class')} ({out or 'ok'})"


class Reader:
    """An optional read-aloud reader, set in the config as "reader": {"cmd": ..., "proc": ...}.

    Its CLI takes `mode follow|handsfree` and `stop`, and for the phone's quick buttons
    `reread` (read again from what is on screen now) and `skip --now` (never read the line
    being read). It keeps `pid` and `status.json` in $XDG_RUNTIME_DIR/<cmd>; status.json may
    carry `page` (a title) and `progress` (0..1), shown on the phone. `proc` (default: cmd)
    is part of its process command line, which tells a live reader from a reused pid."""

    def __init__(self, conf):
        conf = conf if isinstance(conf, dict) else {}
        cmd = str(conf.get('cmd') or '')
        # it ends up inside a Hyprland exec string, so only plain command names
        self.cmd = cmd if re.fullmatch(r'[\w.+-]+', cmd) else ''
        self.proc = str(conf.get('proc') or self.cmd).encode()
        rt = os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'
        self.dir = Path(rt) / (self.cmd or 'none')

    @property
    def ok(self):
        return bool(self.cmd) and shutil.which(self.cmd) is not None

    def state(self):
        try:
            pid = int((self.dir / 'pid').read_text().strip())
            os.kill(pid, 0)
            if self.proc not in Path(f'/proc/{pid}/cmdline').read_bytes():
                return 'off'
        except (OSError, ValueError):
            return 'off'
        try:
            mode = json.loads((self.dir / 'status.json').read_text()).get('mode')
        except (OSError, ValueError):
            mode = None
        return 'handsfree' if mode == 'handsfree' else 'follow'

    def info(self):
        """What the phone's status pill shows while the reader runs: {'page', 'progress'}."""
        try:
            d = json.loads((self.dir / 'status.json').read_text())
        except (OSError, ValueError):
            return None
        page, prog = d.get('page'), d.get('progress')
        return {'page': page[:80] if isinstance(page, str) else '',
                'progress': round(prog, 2) if isinstance(prog, (int, float)) and not isinstance(prog, bool) else None}

    def set(self, hypr, mode):
        self.run(hypr, 'stop' if mode == 'off' else f'mode {mode}')

    def run(self, hypr, args):
        # Started by Hyprland, like its key binding, not as a child of this service:
        # restarting phone-scroll must not take the reader down with it.
        out = hypr.req(f'dispatch hl.dsp.exec_cmd("{self.cmd} {args}")').strip()
        if out not in ('', 'ok'):
            log(f'reader {args}:', out[:300])


# ---------------------------------------------------------------- timing

class Clock:
    """Maps one phone's timestamps onto this PC's monotonic clock.

    offset = arrival - phone_time. The smallest recent offset is the fastest
    delivery seen, so offset - min is how late a sample arrived.

    Scroll samples are placed on the timeline at their frame time, but the page only
    sends them a few ms later (the frame callback runs late), so how late they arrive
    after their frame time is tracked on its own: that is what the replay delay covers."""

    def __init__(self):
        self.s = collections.deque()
        self.frames = collections.deque(maxlen=240)

    def add(self, arrival, t):
        self.s.append((arrival, arrival - t))
        while arrival - self.s[0][0] > 4000:
            self.s.popleft()

    def add_frame(self, arrival, t):
        self.frames.append(arrival - t - self.base())

    def base(self):
        return min(o for _, o in self.s)

    def late(self, pct=0.95):
        b = self.base()
        lat = sorted(o - b for _, o in self.s)
        return lat[min(len(lat) - 1, int(pct * len(lat)))]

    def frame_late(self, pct=0.9):
        if len(self.frames) < 8:
            return self.late(pct) + SEND_DELAY_GUESS
        lat = sorted(self.frames)
        return lat[min(len(lat) - 1, int(pct * len(lat)))]


class Replay(threading.Thread):
    """Replays the phone's own scroll position on the PC.

    The phone page is a native scroller, so Chrome's or Safari's own drag, fling and
    deceleration produce the motion. Every frame while it is touched or moving, the
    page sends (frame time, scroll position). This thread resamples that curve to its
    1 kHz ticks the way Chromium's LinearResampling resamples input to frame time:
    interpolate between the samples around the render time, and past the newest one
    extrapolate by at most min(8 ms, half the last interval), never from samples under
    2 ms apart; while the scroll is slowing down, the extrapolation keeps slowing too.
    The render time trails real time by D: one phone frame minus that prediction, plus
    how late recent samples arrived after their frame time.

    The PC follows that curve at the curve's own speed, closing any gap (a prediction
    that missed, data that came late) over follow_ms rather than in one jump or by
    stopping dead. At low speed the motion is let out a little more slowly still, so
    the steps the phone reports its position in (a physical pixel, or a whole CSS
    pixel, times the speed setting) come out as a steady glide."""

    def __init__(self, cfg, wl):
        super().__init__(daemon=True, name='replay')
        self.cfg, self.wl = cfg, wl
        self.inbox = collections.deque()
        self.wake = threading.Event()
        self.clocks = {}
        self.S = collections.deque()        # (pc_time, position) samples of the current stream
        self.ivs = collections.deque(maxlen=240)
        self.ivc = 16.7                     # median phone frame interval (ms)
        self.lane_lags = collections.deque(maxlen=4096)
        self.lane_wins = collections.Counter()
        self.active = False
        self.owner = self.base = None
        self.D = 12.0
        self.end_t = None
        self.pos = 0.0                      # phone position the PC has followed to
        self.goal = None                    # where the phone's curve is at the render time
        self.dir = 0                        # the way the current stream scrolls (+1, -1, 0 not yet)
        self.peak = 0.0                     # furthest the phone has gone that way
        self.recent = collections.deque(maxlen=8)   # newest samples of the stream (pc_time, position)
        self.easing = 0.0                   # axis units followed but not let out yet
        self.ease_ms = 0.0
        self.last_tick = None
        self.last_phone_t = None
        self.pending = 0.0
        self.emitted = 0.0
        self.open = False
        self.last_emit = 0.0
        self.cal_on = False
        self.g = None
        self.trace = None                   # latency measurement: samples and output, timestamped
        self.last_stroke = None             # the newest stream's stats (as logged), for the status file
        # Auto-scroll: a steady glide at cfg['auto_speed'], eased in and out. A real scroll
        # on the phone (moving, or a finger held down) takes over and switches it off.
        self.auto = False
        self.auto_v = 0.0                   # current speed, screen px/s
        self.auto_last = None
        self.stream0 = None                 # (phone time, position) where the current stream began
        self.on_auto = None                 # callback(bool) when the engine itself changes auto

    def tr(self, line):
        f = self.trace
        if f:
            try:
                f.write(line)
            except ValueError:
                pass

    # -- input (any thread)
    def push(self, conn, kind, t=0.0, y=0.0, extra=None):
        self.inbox.append((now_ms(), conn, kind, t, y, extra))
        self.wake.set()

    def busy(self):
        return bool(self.active or self.open or self.inbox or self.auto or self.auto_v > 0 or self.easing
                    or (self.goal is not None and (self.goal - self.pos) * self.dir > 0))

    def set_auto(self, on):
        self.push(None, 'auto', extra=bool(on))

    # -- replay thread
    def run(self):
        nxt = now_ms()
        while True:
            period = 1000.0 / max(100, min(2000, self.cfg['emit_hz']))
            if not self.busy():
                self.wake.wait()
                self.wake.clear()
                nxt = now_ms()
            now = now_ms()
            try:
                self.drain(now)
                self.tick(now)
            except Exception as e:
                log('replay error:', repr(e))
                self.active, self.end_t, self.goal = False, None, None
                self.S.clear()
            nxt += period
            delay = nxt - now_ms()
            if delay > 0:
                time.sleep(delay / 1000)
            elif delay < -20:
                nxt = now_ms()

    def drain(self, now):
        while self.inbox:
            arrival, conn, kind, t, y, sent = self.inbox.popleft()
            if kind == 'cal':
                self.run_cal(sent)
                continue
            if kind == 'auto':
                self.auto = sent
                continue
            if kind == 'bye':
                self.clocks.pop(conn, None)
                if conn == self.owner and self.active and self.end_t is None:
                    self.end_t = self.S[-1][0] if self.S else now - self.D
                continue
            if self.cal_on and conn != 'synthetic':
                continue
            if sent is None:
                sent = t
            clock = self.clocks.setdefault(conn, Clock())
            clock.add(arrival, sent)
            if kind not in ('s', 'e'):
                continue                         # pings (and touch messages from an old page)
            if kind == 's':
                clock.add_frame(arrival, t)
            if not self.active:
                if kind == 'e':
                    continue
                # A new scroll stream: anchor its timeline to this PC's clock.
                self.owner, self.base = conn, clock.base()
                late = clock.frame_late(0.9)
                pred = min(self.cfg['predict_ms'], self.ivc / 2)
                self.D = 0.0 if self.cfg['instant'] else \
                    min(80.0, max(0.0, self.ivc - pred + late + self.cfg['delay_margin_ms']))
                self.S.clear()
                self.recent.clear()
                self.active, self.end_t, self.pos, self.last_phone_t = True, None, y, None
                self.goal, self.dir, self.peak = y, 0, y
                self.lane_lags.clear()
                self.lane_wins.clear()
                self.g = {'D': round(self.D, 1), 'iv': round(self.ivc, 1), 'n': 0, 'net': [],
                          'held': 0, 'back_px': 0.0, 'px': 0.0}
                self.stream0 = (t, y)
            elif conn != self.owner:
                continue
            if self.auto and kind == 's' and self.stream0 and conn != 'synthetic':
                # The finger moved, or stayed down: the reader is scrolling by hand. A two-finger
                # chapter swipe ends its stream within a frame or two, so it leaves auto-scroll on.
                t0, y0 = self.stream0
                if abs(y - y0) > 8 or t - t0 > 300:
                    self.auto, self.auto_v = False, 0.0
                    if self.on_auto:
                        self.on_auto(False)
            if self.last_phone_t is not None and t <= self.last_phone_t:
                continue                         # out of order or a repeated frame time
            if kind == 's' and self.last_phone_t is not None and t - self.last_phone_t < 100:
                self.ivs.append(t - self.last_phone_t)
                if len(self.ivs) % 16 == 0:
                    self.ivc = statistics.median(self.ivs)
            self.last_phone_t = t
            self.g['n'] += 1
            self.g['net'].append(arrival - (sent + self.base))
            self.S.append((t + self.base, y))
            self.recent.append((t + self.base, y))
            self.tr(f'{kind}\t{arrival:.3f}\t{t:.3f}\t{y:.3f}\t{sent:.3f}\n')
            if kind == 'e':
                self.end_t = t + self.base

    def position(self, tau):
        """Scroll position at render time tau (Chromium-style linear resampling), the speed of
        the curve there (phone px per ms), and whether the data ran out past the prediction cap."""
        S = self.S
        while len(S) >= 3 and S[1][0] <= tau:
            S.popleft()
        if not S:
            return self.pos, 0.0, False
        if len(S) == 1 or tau <= S[0][0]:
            return S[0][1], 0.0, False
        (ta, ya), (tb, yb) = S[0], S[1]
        if tau < tb:                             # between two samples: interpolate
            v = (yb - ya) / (tb - ta)
            return ya + v * (tau - ta), v, False
        (ta, ya), (tb, yb) = S[-2], S[-1]        # past the newest sample
        dt = tb - ta
        if dt < RESAMPLE_MIN_DT:
            return yb, 0.0, True
        cap = min(self.cfg['predict_ms'], dt / 2)
        h = min(tau, tb + cap) - tb
        v = (yb - ya) / dt
        t0, y0 = self.recent[-3] if len(self.recent) >= 3 else (ta, ya)
        if self.cfg['decel_predict'] and ya != y0 and ta - t0 >= RESAMPLE_MIN_DT:
            # Slowing down, as at the end of a fling: assume it goes on slowing at the same
            # rate. Running on at the last speed overshoots, and the PC then stalls until the
            # phone's curve catches up, a stop-and-go you can see.
            r = v * (ta - t0) / (ya - y0)
            if 0 < r < 1:
                v *= r ** ((h + dt) / (2 * dt))
        held = tau > tb + cap
        return yb + v * h, 0.0 if held else v, held

    def tick(self, now):
        dt = min(50.0, now - self.last_tick) if self.last_tick is not None else 1.0
        self.last_tick = now
        if self.active and self.cfg['instant']:
            # No replay: the newest phone frame goes out now, whichever way it moved.
            tau = now
            if self.S:
                self.move_to(self.S[-1][1])
                while len(self.S) > 2:
                    self.S.popleft()
            self.goal = self.pos
            if self.end_t is not None:
                self.active = False
                self.S.clear()
                self.log_stream()
            elif self.S and tau - self.S[-1][0] > 1000:
                self.active = False
                self.S.clear()
                self.log_stream()
        elif self.active:
            tau = now - self.D
            p, v, held = self.position(tau)
            if held and self.end_t is None and self.g:
                self.g['held'] += 1                  # data late: holding instead of guessing
            self.follow(p, v, dt)
            if self.end_t is not None and tau >= self.end_t:
                self.active = False
                self.S.clear()
                self.log_stream()
            elif self.S and tau - self.S[-1][0] > 1000:
                self.active = False                  # the phone went quiet without saying so
                self.S.clear()
                self.log_stream()
        elif self.goal is not None:
            self.follow(self.goal, 0.0, dt)          # close what is left of the gap
        self.glide(now)
        self.ease(dt)
        self.flush(now)
        if self.open and not self.active and now - self.last_emit >= self.cfg['hold_ms']:
            self.wl.stop(int(now))
            self.open = False

    def glide(self, now):
        """Auto-scroll: always down the page, whatever the Direction setting (that one is
        about how the finger maps). Eases in and out over ~0.35 s instead of jerking."""
        if self.cal_on or not (self.auto or self.auto_v > 0):
            self.auto_last = None
            return
        dt = min(50.0, now - self.auto_last) if self.auto_last is not None else 1.0
        self.auto_last = now
        target = max(5.0, float(self.cfg['auto_speed'])) if self.auto else 0.0
        step = max(target, self.auto_v) / 350.0 * dt
        self.auto_v = min(target, self.auto_v + step) if self.auto_v < target else max(target, self.auto_v - step)
        self.pending += self.auto_v * dt / 1000.0 / self.cfg['px_per_unit']

    def follow(self, p, v, dt):
        """Move toward the phone's position p at its own speed v. Only ever the way the stream
        scrolls: a prediction that ran a little past a stop stays put instead of being pulled back."""
        self.goal = p
        s = (v > 0) - (v < 0)
        if s and s != self.dir:
            if not self.dir:
                self.dir, self.peak = s, p
            elif (self.peak - p) * self.dir > self.cfg['reverse_px']:
                # The phone really turned back: follow it from here. A smaller step back is
                # the browser settling its fling on a whole pixel.
                self.dir, self.peak, self.pos = s, p, p
                return
        if (p - self.peak) * self.dir > 0:
            self.peak = p
        fm = self.cfg['follow_ms']
        x = self.pos + v * dt
        x += (p - x) * (1 - math.exp(-dt / fm)) if fm > 0 else p - x
        if abs(p - x) < 1e-3:
            x = p
        if (x - self.pos) * self.dir > 0:
            self.move_to(x)

    def speed(self):
        """How fast the phone is scrolling (phone px per ms) over its newest ~50 ms of samples."""
        R = self.recent
        if not self.active or len(R) < 2:
            return 0.0
        tn, yn = R[-1]
        tk, yk = next((t, y) for t, y in R if tn - t <= 50)
        if tk >= tn:
            tk, yk = R[-2]
        return abs(yn - yk) / (tn - tk)

    def ease(self, dt):
        """Let followed motion out to the compositor: at once when fast, over about ease_px of
        phone travel when slow, taking at most ease_max_ms. The pace quickens as soon as the
        scroll does, and relaxes gradually as it slows."""
        if not self.easing:
            return
        c = self.cfg
        cap, dist = c['ease_max_ms'], c['ease_px']
        if c['instant'] or cap <= 0 or dist <= 0:
            self.pending += self.easing
            self.easing = 0.0
            return
        v = self.speed()
        ms = min(cap, dist / v) if v > 0 else cap
        if ms < self.ease_ms or self.ease_ms <= 0:
            self.ease_ms = ms
        else:
            self.ease_ms += (ms - self.ease_ms) * (1 - math.exp(-dt / cap))
        out = self.easing * (1 - math.exp(-dt / self.ease_ms))
        if abs(self.easing - out) < 1 / 2048:
            out = self.easing
        self.easing -= out
        self.pending += out

    def move_to(self, p):
        d = p - self.pos
        if not d:
            return
        if self.g is not None:
            self.g['px'] += d
            if d * self.g['px'] < 0:
                self.g['back_px'] += abs(d)          # motion against the stream's direction
        self.pos = p
        c = self.cfg
        self.easing += d * (1.0 if c['natural'] else -1.0) * c['speed'] / c['px_per_unit']

    def flush(self, now):
        f = int(round(self.pending * 256))
        if f:
            f = max(-(1 << 31), min((1 << 31) - 1, f))
            self.pending -= f / 256
            self.emitted += f / 256
            self.wl.scroll(f, int(now))
            self.tr(f'o\t{now:.3f}\t{f / 256:.5f}\n')
            self.open = True
            self.last_emit = now

    def log_stream(self):
        g = self.g
        if not g or self.owner == 'synthetic' or g['n'] < 3:
            return
        net = sorted(g.pop('net'))
        out = {**g, 'px': round(g['px'], 1), 'back_px': round(g['back_px'], 1),
               'net_p50_p90_max': [round(net[len(net) // 2], 1), round(net[int(0.9 * (len(net) - 1))], 1),
                                   round(net[-1], 1)]}
        if self.lane_wins:
            out['first_via'] = dict(self.lane_wins)
        lags = list(self.lane_lags)
        if lags:
            out['lane_rescues'] = sum(1 for x in lags if x > 30)
        self.last_stroke = out
        log('scroll', json.dumps(out))

    # -- calibration (runs in the replay thread while idle)
    def run_cal(self, notify):
        if self.active or self.open:
            notify(['calerr', 'busy: a phone is scrolling'])
            return
        self.cal_on = True
        time.sleep(0.6)                      # let the hand that clicked settle
        passes = [(1000, 0.5, 700), (500, 0.5, 700), (250, 0.5, 700)]
        for i, (hz, upm, dur) in enumerate(passes):
            notify(['pass', i, {'mode': 'const', 'hz': hz, 'upm': upm, 'dur': dur}])
            self.const_pass(hz, upm, dur)
            time.sleep(0.25)
            self.wl.stop(int(now_ms()))
            time.sleep(0.15)
        threading.Thread(target=self.synthetic_stream, args=(notify, len(passes)), daemon=True).start()

    def const_pass(self, hz, upm, dur):
        period = 1000.0 / hz
        t0 = last = nxt = now_ms()
        acc = 0.0
        while True:
            now = now_ms()
            if now - t0 >= dur:
                break
            acc += (now - last) * upm
            last = now
            f = int(round(acc * 256))
            if f:
                acc -= f / 256
                self.wl.scroll(f, int(now))
            nxt += period
            d = nxt - now_ms()
            if d > 0:
                time.sleep(d / 1000)

    def synthetic_stream(self, notify, idx):
        """A phone-like 60 Hz scroll stream (drag, then an iOS-style fling) with Wi-Fi-like jitter."""
        rnd = random.Random(7)
        off = 123456.0
        t0 = now_ms() + 30
        evs = [(t0 + i * 50, 'p', 0.0) for i in range(20)]
        ts, dt, v, pos = t0 + 1000, 1000 / 60, 0.8, 1000.0
        for i in range(25):                  # 400 ms drag
            evs.append((ts + i * dt, 's', pos + v * i * dt))
        tf, p0 = ts + 24 * dt, pos + v * 24 * dt
        k = 1
        while True:                          # fling: v * 0.998^ms
            tt = k * dt
            p = p0 + v * (0.998 ** tt - 1) / math.log(0.998)
            evs.append((tf + tt, 's', p))
            if v * 0.998 ** tt < 0.01:
                break
            k += 1
        evs.append((tf + tt + 130, 'e', p))
        e0 = self.emitted
        prev = 0.0
        for j, (pt, kind, y) in enumerate(evs):
            arrival = max(prev, pt + 4 + min(25.0, rnd.expovariate(1 / 3)))
            prev = arrival
            d = arrival - now_ms()
            if d > 0:
                time.sleep(d / 1000)
            if kind == 's' and evs[j - 1][1] == 'p':
                notify(['pass', idx, {'mode': 'pipeline', 'touch_hz': 60, 'finger_v': v}])
            self.push('synthetic', kind, pt - off, y)
        time.sleep(0.05)
        deadline = now_ms() + 6000
        while self.busy() and now_ms() < deadline:
            time.sleep(0.02)
        time.sleep(0.3)
        self.cal_on = False
        notify(['calend', {'pipe_units': self.emitted - e0}])


# ---------------------------------------------------------------- Android over USB

class AdbSource(threading.Thread):
    """Android phone over USB: tunnels the scroll page to it with `adb reverse` and opens it
    in Chrome, so the page's scroll stream travels over the cable instead of Wi-Fi."""

    def __init__(self, server):
        super().__init__(daemon=True, name='adb')
        self.srv = server
        self.serial = None

    @staticmethod
    def adb(*args, timeout=6):
        return subprocess.run(['adb', *args], capture_output=True, text=True, timeout=timeout)

    def devices(self):
        try:
            out = self.adb('devices').stdout
        except (OSError, subprocess.TimeoutExpired):
            return []
        return [ln.split()[0] for ln in out.splitlines()[1:] if ln.split()[1:2] == ['device']]

    def run(self):
        while True:
            try:
                devs = self.devices()
                if self.serial not in devs:
                    if self.serial:
                        log('android: disconnected')
                    self.serial = devs[0] if devs else None
                    if self.serial:
                        self.attach(self.serial)
            except Exception as e:
                log('android:', repr(e))
            time.sleep(3)

    def attach(self, serial):
        port = self.srv.cfg['port']
        self.adb('-s', serial, 'reverse', f'tcp:{port}', f'tcp:{port}')
        model = self.adb('-s', serial, 'shell', 'getprop', 'ro.product.model').stdout.strip()
        log(f'android: {model} ({serial}) on USB, page tunnelled to 127.0.0.1:{port}')
        time.sleep(2.5)
        if self.srv.adb_pages == 0:
            url = f"http://127.0.0.1:{port}/?k={self.srv.cfg['token']}&src=adb"
            # One quoted string: the phone's shell would otherwise cut the URL at '&'.
            self.adb('-s', serial, 'shell',
                     f'am start -a android.intent.action.VIEW -p com.android.chrome -d {shlex.quote(url)}')


# ---------------------------------------------------------------- analysis

def judder(s):
    """RMS deviation of per-frame steps from their 5-frame average, relative to the step size."""
    if len(s) < 9:
        return None
    sm = [sum(s[i - 2:i + 3]) / 5 for i in range(2, len(s) - 2)]
    res = [s[i] - sm[i - 2] for i in range(2, len(s) - 2)]
    mean = sum(abs(x) for x in sm) / len(sm)
    if mean < 1e-6:
        return None
    return round(100 * math.sqrt(sum(r * r for r in res) / len(res)) / mean, 1)


def analyze(tr):
    frames = sorted(tr.get('frames') or [])
    wheel = sorted(tr.get('wheel') or [])
    marks = tr.get('marks') or []
    end = float(tr.get('end') or (frames[-1][0] if frames else 0))
    if len(frames) < 10 or not marks:
        return {'error': 'not enough data (was the mouse over the page?)'}
    ft = [f[0] for f in frames]
    dts = sorted(b - a for a, b in zip(ft, ft[1:]) if b > a)
    P = dts[len(dts) // 2]

    def scroll_at(t):
        i = bisect.bisect_right(ft, t) - 1
        return frames[max(0, i)][1]

    def wheel_judder(t0, t1):
        evs = [w for w in wheel if t0 <= w[0] < t1]
        if not evs:
            return None, 0
        n = int((t1 - t0) // P)
        b = [0.0] * n
        for w in evs:
            i = int((w[0] - t0) // P)
            if 0 <= i < n:
                b[i] += w[1]
        return judder(b[1:-1]), len(evs)

    def frame_judder(t0, t1):
        fr = [f for f in frames if t0 <= f[0] < t1]
        return judder([b[1] - a[1] for a, b in zip(fr, fr[1:])])

    rows = []
    bounds = [m[0] for m in marks] + [end]
    for j, (mt, idx, info) in enumerate(marks):
        t1 = bounds[j + 1]
        dy = scroll_at(t1 - 1) - scroll_at(mt)
        mode = info.get('mode')
        if mode == 'const':
            units = info['upm'] * info['dur']
            win = (mt + 80, mt + info['dur'] - 30)
        else:
            units = (tr.get('extra') or {}).get('pipe_units')
            win = (mt + 40, mt + 600)        # the drag part of the stroke
        wj, nev = wheel_judder(*win)
        rows.append({'pass': idx, **info, 'scrolled_px': round(dy, 1),
                     'px_per_unit': round(dy / units, 4) if units else None,
                     'input_judder_pct': wj, 'wheel_events': nev,
                     'frame_judder_pct': frame_judder(*win)})
        if mode == 'pipeline':
            rows[-1]['glide_frame_judder_pct'] = frame_judder(mt + 620, min(t1, mt + 1400))
            rows[-1]['glide_input_judder_pct'] = wheel_judder(mt + 620, min(t1, mt + 1400))[0]
    ppus = [r['px_per_unit'] for r in rows if r.get('mode') == 'const' and r['px_per_unit']]
    ppu = statistics.median(ppus) if ppus else None
    ok = bool(ppu) and abs(ppu) > 0.01 and all(abs(p - ppu) <= 0.1 * abs(ppu) for p in ppus)
    return {'refresh_hz': round(1000 / P, 1), 'px_per_unit': ppu, 'consistent': ok, 'passes': rows,
            'wheel_modes': sorted({w[2] for w in wheel}) if wheel else [],
            'ua': tr.get('ua'), 'gesture': (tr.get('extra') or {}).get('gesture')}


def analyze_live(tr):
    """Judder of real phone scrolling, over each stretch of continuous motion."""
    frames = sorted(tr.get('frames') or [])
    wheel = sorted(tr.get('wheel') or [])
    if len(frames) < 10:
        return {'error': 'no frames recorded'}
    ft = [f[0] for f in frames]
    dts = sorted(b - a for a, b in zip(ft, ft[1:]) if b > a)
    P = dts[len(dts) // 2]
    out = {'refresh_hz': round(1000 / P, 1), 'segments': []}
    if wheel:
        t0 = wheel[0][0]
        n = int((wheel[-1][0] - t0) // P) + 1
        b = [0.0] * n
        for w in wheel:
            b[int((w[0] - t0) // P)] += w[1]
        seg = []
        for i, v in enumerate(b + [0.0]):
            if v:
                seg.append(v)
            elif seg:
                if len(seg) >= 12:
                    out['segments'].append({'frames': len(seg), 'px': round(sum(seg), 1),
                                            'input_judder_pct': judder(seg[1:-1])})
                seg = []
    return out


# ---------------------------------------------------------------- web

def unmask(data, mask):
    n = len(data)
    m = (mask * (n // 4 + 1))[:n]
    return (int.from_bytes(data, 'little') ^ int.from_bytes(m, 'little')).to_bytes(n, 'little')


class WebSocket:
    def __init__(self, reader, writer):
        self.r, self.w = reader, writer
        self.sock = writer.get_extra_info('socket')

    def quickack(self):
        # ACK right away: a delayed ACK can make the phone's TCP hold its next small message.
        if self.sock is not None:
            try:
                self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_QUICKACK, 1)
            except OSError:
                pass

    async def recv(self):
        parts = []
        while True:
            h = await self.r.readexactly(2)
            fin, op, n = h[0] & 0x80, h[0] & 0x0f, h[1] & 0x7f
            if n == 126:
                n, = struct.unpack('>H', await self.r.readexactly(2))
            elif n == 127:
                n, = struct.unpack('>Q', await self.r.readexactly(8))
            if n > WS_MAX:
                raise ValueError('message too large')
            mask = await self.r.readexactly(4) if h[1] & 0x80 else None
            data = await self.r.readexactly(n)
            self.quickack()
            if mask:
                data = unmask(data, mask)
            if op == 8:
                await self.send(8, data[:2])
                return None
            if op == 9:
                await self.send(10, data)
            elif op in (0, 1, 2):
                parts.append(data)
                if fin:
                    return b''.join(parts).decode(errors='replace')

    async def send(self, op, data):
        n = len(data)
        if n < 126:
            h = struct.pack('BB', 0x80 | op, n)
        elif n < 65536:
            h = struct.pack('>BBH', 0x80 | op, 126, n)
        else:
            h = struct.pack('>BBQ', 0x80 | op, 127, n)
        self.w.write(h + data)
        await self.w.drain()

    async def send_json(self, obj):
        try:
            await self.send(1, json.dumps(obj, separators=(',', ':')).encode())
        except (ConnectionError, RuntimeError):
            pass


def usb_addrs():
    """IPv4 addresses this PC has on iPhone USB links (Personal Hotspot over a cable)."""
    out = []
    for drv in glob.glob('/sys/class/net/*/device/driver'):
        if os.path.basename(os.path.realpath(drv)) != 'ipheth':
            continue
        ifname = drv.split('/')[4]
        try:
            info = json.loads(subprocess.run(['ip', '-j', '-4', 'addr', 'show', 'dev', ifname],
                                             capture_output=True, text=True, timeout=2).stdout or '[]')
        except (OSError, ValueError, subprocess.TimeoutExpired):
            continue
        out += [a['local'] for e in info for a in e.get('addr_info', []) if a.get('local')]
    return sorted(out)


def num(v):
    v = float(v)
    if not math.isfinite(v):
        raise ValueError
    return v


class Server:
    def __init__(self):
        self.cfg = Config()
        self.wl = Wayland()
        self.engine = Replay(self.cfg, self.wl)
        self.clients = set()
        self.sessions = {}      # phone page id -> {'lanes', 'seq', 'first'}
        self.usb = []
        self.adb_pages = 0
        self.adb = AdbSource(self)
        self.loop = None
        self.hypr = Hypr()
        self.reader = Reader(self.cfg['reader'])
        self.reader_state = None            # None: no reader configured or installed
        self.reader_info = None             # its page and progress, for the phone's pill
        self.reader_busy = False
        self.keys_pool = ThreadPoolExecutor(1, thread_name_prefix='keys')   # one at a time, in order
        self.reader_pool = ThreadPoolExecutor(1, thread_name_prefix='reader')
        self.acts = collections.OrderedDict()   # action ids already done (each comes on every lane)
        self.phones = 0                     # phone pages connected (each on one or more lanes)
        self.engine.on_auto = lambda on: self.loop.call_soon_threadsafe(
            lambda: asyncio.ensure_future(self.broadcast(['auto', on])))

    def token_ok(self, k):
        return hmac.compare_digest(k.encode(), self.cfg['token'].encode())

    @staticmethod
    async def respond(w, status, body=b'', ctype='text/plain; charset=utf-8'):
        if isinstance(body, str):
            body = body.encode()
        w.write((f'HTTP/1.1 {status}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\n'
                 'Cache-Control: no-store\r\nReferrer-Policy: no-referrer\r\n'
                 'X-Content-Type-Options: nosniff\r\nConnection: close\r\n\r\n').encode() + body)
        try:
            await w.drain()
        finally:
            w.close()

    @staticmethod
    def version():
        return hashlib.sha1((WEB / 'remote.html').read_bytes()).hexdigest()[:12]

    def page(self, name):
        return (WEB / name).read_text().replace('__TOKEN__', self.cfg['token']).replace('__VERSION__', self.version())

    async def handle(self, reader, writer):
        sock = writer.get_extra_info('socket')
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 15)
            lines = head.decode('latin-1').split('\r\n')
            method, target, _ = lines[0].split(' ', 2)
            headers = {k.strip().lower(): v.strip() for k, v in
                       (ln.split(':', 1) for ln in lines[1:] if ':' in ln)}
        except Exception:
            writer.close()
            return
        u = urlsplit(target)
        q = parse_qs(u.query)
        if method != 'GET' and not (method == 'POST' and u.path == '/tune'):
            return await self.respond(writer, '405 Method Not Allowed')
        if u.path == '/apple-touch-icon.png':
            try:
                return await self.respond(writer, '200 OK', (WEB / 'apple-touch-icon.png').read_bytes(), 'image/png')
            except FileNotFoundError:
                return await self.respond(writer, '404 Not Found')
        if u.path == '/favicon.ico':
            return await self.respond(writer, '404 Not Found')
        if not self.token_ok(q.get('k', [''])[0]):
            return await self.respond(writer, '403 Forbidden',
                                      'This link is missing its key. Run "phone-scroll qr" on the PC and scan the code again.\n')
        if u.path == '/':
            return await self.respond(writer, '200 OK', self.page('remote.html'), 'text/html; charset=utf-8')
        if u.path == '/tune':
            return await self.tune(writer, method, reader, headers)
        if u.path == '/cal':
            return await self.respond(writer, '200 OK', self.page('cal.html'), 'text/html; charset=utf-8')
        if u.path == '/manifest.webmanifest':
            man = {'name': 'Scroll', 'short_name': 'Scroll', 'start_url': f"/?k={self.cfg['token']}", 'scope': '/',
                   'display': 'standalone', 'orientation': 'portrait', 'background_color': '#000000',
                   'theme_color': '#000000',
                   'icons': [{'src': '/apple-touch-icon.png', 'sizes': '180x180', 'type': 'image/png'}]}
            return await self.respond(writer, '200 OK', json.dumps(man), 'application/manifest+json')
        if u.path == '/ws' and headers.get('upgrade', '').lower() == 'websocket' and 'sec-websocket-key' in headers:
            acc = base64.b64encode(hashlib.sha1(
                (headers['sec-websocket-key'] + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            writer.write(('HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                          f'Sec-WebSocket-Accept: {acc}\r\n\r\n').encode())
            await writer.drain()
            role = q.get('role', ['phone'])[0]
            sid = q.get('sid', [''])[0]
            sid = sid if sid.isalnum() and len(sid) <= 32 else ''
            via = 'usb' if q.get('via', [''])[0] == 'usb' else 'adb' if q.get('src', [''])[0] == 'adb' else 'wifi'
            try:
                await self.session(WebSocket(reader, writer), role if role in ('phone', 'cal') else 'phone', sid, via)
            except (asyncio.IncompleteReadError, ConnectionError, ValueError):
                pass
            finally:
                writer.close()
            return
        return await self.respond(writer, '404 Not Found')

    def notify(self, ws, msg):
        self.loop.call_soon_threadsafe(lambda: asyncio.ensure_future(ws.send_json(msg)))

    async def broadcast(self, msg):
        for c in list(self.clients):
            await c.send_json(msg)

    async def broadcast_cfg(self):
        await self.broadcast(['cfg', self.cfg.public()])

    def apply_settings(self, s):
        """Settings from a phone page or the widget. 'reset' puts the feel back to the defaults
        and 'preset' applies one of PRESETS, before any single settings sent with them."""
        kw = {}
        keep = ('speed', 'natural', 'auto_speed')            # preferences, not feel: reset leaves them
        if s.get('reset') is True:
            kw.update({k: v[0] for k, v in FEEL.items() if k not in keep})
            kw.update({k: v for k, v in FEEL_FLAGS.items() if k not in keep})
        if isinstance(s.get('preset'), str):
            kw.update(PRESETS.get(s['preset'], {}))
        for k, (_, lo, hi) in FEEL.items():
            if k in s and not isinstance(s[k], bool):
                try:
                    kw[k] = round(max(lo, min(hi, num(s[k]))), 2)
                except (TypeError, ValueError):
                    pass
        for k in ('swipe_right_next', 'keep_awake', 'two_tap', *FEEL_FLAGS):
            if isinstance(s.get(k), bool):
                kw[k] = s[k]
        if kw:
            self.cfg.update(**kw)
            self.write_status()
        return bool(kw)

    def write_status(self):
        """$XDG_RUNTIME_DIR/phone-scroll/status.json, for the Omarchy widget: refreshed every 2 s
        while the server runs (a stale 't' means it stopped), and at once when something changes."""
        d = {'t': round(time.time(), 1), 'phones': self.phones, 'feel': self.cfg.feel(),
             'presets': PRESETS, 'ranges': {k: v[1:] for k, v in FEEL.items()},
             'defaults': {**{k: v[0] for k, v in FEEL.items()}, **FEEL_FLAGS},
             'last': self.engine.last_stroke}
        try:
            STATUS.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = STATUS.with_suffix('.tmp')
            tmp.write_text(json.dumps(d))
            os.replace(tmp, STATUS)
        except OSError as e:
            log('status file:', e)

    async def heartbeat(self):
        while True:
            self.write_status()
            await asyncio.sleep(2)

    async def tune(self, writer, method, reader, headers):
        """GET or POST /tune from this PC only: the feel settings as JSON; POST a JSON object to
        change them (what `phone-scroll set` sends)."""
        peer = writer.get_extra_info('peername') or ('',)
        if peer[0] not in ('127.0.0.1', '::1', '::ffff:127.0.0.1'):
            return await self.respond(writer, '403 Forbidden')
        if method == 'POST':
            try:
                n = int(headers.get('content-length') or 0)
                body = json.loads(await asyncio.wait_for(reader.readexactly(n), 5)) if 0 < n <= 8192 else None
            except (ValueError, asyncio.IncompleteReadError, asyncio.TimeoutError):
                body = None
            if not isinstance(body, dict):
                return await self.respond(writer, '400 Bad Request', 'send a JSON object\n')
            if self.apply_settings(body):
                await self.broadcast_cfg()
        return await self.respond(writer, '200 OK', json.dumps(self.cfg.feel()) + '\n', 'application/json')

    async def act(self, ws, name):
        """One action from a phone page: a key press in the browser, auto-scroll, or read-aloud."""
        loop = asyncio.get_running_loop()
        if name in ('next', 'prev', 'zoomin', 'zoomout'):
            combo = self.cfg['keys'].get(name) or DEFAULTS['keys'][name]
            try:
                ok, info = await loop.run_in_executor(self.keys_pool, self.hypr.press, combo)
            except Exception as e:
                ok, info = False, repr(e)
            log(f'{name}: {info}')
            await ws.send_json(['did', name, ok])
        elif name in ('auto:on', 'auto:off'):
            on = name == 'auto:on'
            self.engine.set_auto(on)
            await self.broadcast(['auto', on])
            if on and self.reader_state == 'handsfree':      # two things scrolling the page would fight
                await self.set_reader('follow')
        elif name.startswith('read:') and name[5:] in ('off', 'follow', 'handsfree') and self.reader_state:
            mode = name[5:]
            if mode == 'handsfree' and self.engine.auto:
                self.engine.set_auto(False)
                await self.broadcast(['auto', False])
            await self.set_reader(mode)
        elif name in ('read:again', 'read:skip') and self.reader_state:
            if self.reader_state == 'off':
                if name == 'read:again':                     # not running: start it, it reads from here
                    await self.set_reader('follow')
                return
            args = 'reread' if name == 'read:again' else 'skip --now'
            await loop.run_in_executor(self.reader_pool, self.reader.run, self.hypr, args)
            log(f'read-aloud: {args}')

    async def set_reader(self, mode):
        loop = asyncio.get_running_loop()
        self.reader_busy = True
        try:
            await loop.run_in_executor(self.reader_pool, self.reader.set, self.hypr, mode)
            st = None
            for _ in range(24):                  # starting takes a moment: wait for it to show
                st = self.reader.state()
                if st == mode:
                    break
                await asyncio.sleep(0.25)
            log(f'read-aloud: {mode} requested, now {st}')
            self.reader_state = st
            await self.broadcast(['reader', st])
        except Exception as e:
            log('read-aloud:', repr(e))
        finally:
            self.reader_busy = False

    async def watch_reader(self):
        # The reader is also switched from its keys and its bar widget: keep the phones in step.
        while True:
            await asyncio.sleep(1.5)
            if not self.clients or self.reader_busy:
                continue
            st = self.reader.state() if self.reader.ok else None
            if st != self.reader_state:
                self.reader_state = st
                await self.broadcast(['reader', st])
            info = self.reader.info() if st not in (None, 'off') else None
            if info != self.reader_info:
                self.reader_info = info
                await self.broadcast(['rinfo', info])

    async def session(self, ws, role, sid='', via='wifi'):
        # A phone page opens two connections ("lanes") and sends every touch on both;
        # whichever copy arrives first is used, so one stalled TCP connection can't freeze scrolling.
        cid = sid or f'{role}-{id(ws)}'
        sess = self.sessions.setdefault(cid, {'lanes': 0, 'seq': -1, 'first': {}})
        sess['lanes'] += 1
        self.clients.add(ws)
        if via == 'adb':
            self.adb_pages += 1
        if role == 'phone' and (sess['lanes'] == 1 or via == 'usb'):
            log(f'phone connected via {via}')
        if role == 'phone' and sess['lanes'] == 1:
            self.phones += 1
            self.write_status()
        if self.reader.ok and not self.reader_busy:
            self.reader_state = self.reader.state()
        elif not self.reader.ok:
            self.reader_state = None
        await ws.send_json(['hello', {'host': socket.gethostname(), 'cfg': self.cfg.public(),
                                      'version': self.version(), 'usb': self.usb,
                                      'auto': self.engine.auto, 'reader': self.reader_state,
                                      'rinfo': self.reader_info}])
        try:
            while True:
                txt = await ws.recv()
                if txt is None:
                    break
                try:
                    m = json.loads(txt)
                    k = m[0]
                    if k in ('s', 'e'):
                        sent = num(m[4]) if len(m) > 4 else None
                        if len(m) > 3:
                            seq = int(m[3])
                            if seq <= sess['seq']:          # the slower lane's copy
                                first = sess['first'].pop(seq, None)
                                if first is not None:
                                    self.engine.lane_lags.append(now_ms() - first)
                                continue
                            sess['seq'] = seq
                            sess['first'][seq] = now_ms()
                            self.engine.lane_wins[via] += 1
                            if len(sess['first']) > 512:
                                for old in sorted(sess['first'])[:256]:
                                    del sess['first'][old]
                        self.engine.push(cid, k, num(m[1]), num(m[2]), sent)
                    elif k == 'p':
                        self.engine.push(cid, 'p', num(m[1]))
                        await ws.send_json(['P', m[1]])
                    elif k == 'set':
                        self.apply_settings(m[1])
                        await self.broadcast_cfg()
                    elif k == 'act' and role == 'phone':
                        aid, name = str(m[1])[:32], str(m[2])[:32]
                        if aid in self.acts:
                            continue                         # the same action on the other lane
                        self.acts[aid] = True
                        while len(self.acts) > 256:
                            self.acts.popitem(last=False)
                        asyncio.ensure_future(self.act(ws, name))
                    elif k == 'tracing' and role == 'cal':    # latency measurement on/off
                        old, self.engine.trace = self.engine.trace, None
                        if old:
                            old.close()
                        if m[1]:
                            STATE_DIR.mkdir(parents=True, exist_ok=True)
                            self.engine.trace = open(STATE_DIR / 'trace.tsv', 'w', buffering=1)
                        await ws.send_json(['tracing', bool(m[1])])
                    elif k == 'cal' and role == 'cal':
                        self.engine.push(cid, 'cal', extra=lambda msg, ws=ws: self.notify(ws, msg))
                    elif k == 'trace' and role == 'cal':
                        tr = m[1]
                        rep = analyze_live(tr) if tr.get('live') else analyze(tr)
                        if not tr.get('live') and rep.get('consistent'):
                            self.cfg.update(px_per_unit=rep['px_per_unit'], calibrated=True)
                            rep['saved'] = True
                            await self.broadcast_cfg()
                        STATE_DIR.mkdir(parents=True, exist_ok=True)
                        name = ('live-' if tr.get('live') else 'cal-') + time.strftime('%Y%m%d-%H%M%S') + '.json'
                        (STATE_DIR / name).write_text(json.dumps({'report': rep, 'trace': tr}))
                        log('report', name, json.dumps(rep)[:600])
                        await ws.send_json(['report', rep])
                except (ValueError, TypeError, KeyError, IndexError):
                    continue
        finally:
            self.clients.discard(ws)
            if via == 'adb':
                self.adb_pages -= 1
            sess['lanes'] -= 1
            if sess['lanes'] <= 0:
                self.sessions.pop(cid, None)
                self.engine.push(cid, 'bye')
                if role == 'phone':
                    log('phone disconnected')
                    self.phones = max(0, self.phones - 1)
                    self.write_status()

    async def watch_usb(self):
        # Tell open phone pages when a USB link appears or goes, so they add or drop the cable lane.
        while True:
            addrs = await asyncio.to_thread(usb_addrs)
            if addrs != self.usb:
                self.usb = addrs
                log('usb link:', ', '.join(addrs) or 'none')
                for c in list(self.clients):
                    await c.send_json(['usb', addrs])
            await asyncio.sleep(2)

    async def serve(self):
        self.loop = asyncio.get_running_loop()
        self.usb = usb_addrs()
        asyncio.ensure_future(self.watch_usb())
        asyncio.ensure_future(self.watch_reader())
        asyncio.ensure_future(self.heartbeat())
        srv = await asyncio.start_server(self.handle, '0.0.0.0', self.cfg['port'], reuse_address=True)
        log(f"listening on port {self.cfg['port']} (run 'phone-scroll qr' for the phone link)")
        async with srv:
            await srv.serve_forever()


def main():
    def stop(*_):
        raise SystemExit(0)                  # unwind, so the finally below runs
    signal.signal(signal.SIGTERM, stop)
    s = Server()
    try:
        s.wl.connect()
        log('virtual pointer ready')
    except Exception as e:
        log('Wayland not ready yet:', e)
    s.engine.start()
    s.adb.start()
    try:
        asyncio.run(s.serve())
    finally:
        try:
            STATUS.unlink()                  # last, after the sessions closing have written it: "off" at once
        except OSError:
            pass


if __name__ == '__main__':
    main()
