#!/usr/bin/env python3
"""Measure where the delay goes, stage by stage, while scrolling on an Android phone over USB.

Reads the phone's raw touchscreen (read-only, over adb) next to the service's own trace of
scroll samples and of what it sends to the compositor, then lines the curves up:
  finger (touchscreen) -> scroll sample arrives at the PC  = phone browser + USB
  scroll sample arrives -> scroll sent to the compositor   = the PC replay buffer
Everything is timed on this PC's monotonic clock. Usage: dev/latency.py [seconds]
"""
import base64, json, os, re, select, socket, statistics, struct, subprocess, sys, threading, time
from pathlib import Path

CONF = Path.home() / '.config/phone-scroll/config.json'
STATE = Path.home() / '.local/state/phone-scroll'
now_ms = lambda: time.monotonic_ns() / 1e6


def ws_client(port, token):
    s = socket.create_connection(('127.0.0.1', port))
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall((f'GET /ws?k={token}&role=cal HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
               f'Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n').encode())
    s.recv(4096)
    def send(obj):
        d = json.dumps(obj).encode(); m = os.urandom(4)
        s.sendall(bytes([0x81, 0x80 | len(d)]) + m + bytes(b ^ m[i % 4] for i, b in enumerate(d)))
    return s, send


def touch_device():
    dev, axes, cur = None, {}, None
    for line in subprocess.run(['adb', 'shell', 'getevent', '-lp'], capture_output=True, text=True).stdout.splitlines():
        if line.startswith('add device'):
            cur, axes = line.split(':', 1)[1].strip(), {}
        m = re.search(r'(ABS_MT_POSITION_[XY])\s*:.*\bmax (\d+)', line)
        if m and cur:
            axes[m.group(1)] = int(m.group(2))
            if dev is None and len(axes) == 2:
                dev = cur
    dens = re.findall(r'density: (\d+)', subprocess.run(['adb', 'shell', 'wm', 'density'], capture_output=True, text=True).stdout)
    return dev, (int(dens[-1]) if dens else 440) / 160


def capture_touches(dev, scale, out, stop):
    """First finger only: (pc arrival ms, kernel ms, y in dp, down?) per touchscreen frame."""
    p = subprocess.Popen(['adb', 'exec-out', 'cat', dev], stdout=subprocess.PIPE, bufsize=0)
    fd, buf, slot, slots, track = p.stdout.fileno(), b'', 0, {}, None
    while not stop.is_set():
        if not select.select([fd], [], [], 0.2)[0]:
            continue
        chunk = os.read(fd, 4096)
        if not chunk:
            break
        arr = now_ms()
        buf += chunk
        n = len(buf) // 24
        for i in range(n):
            sec, usec, typ, code, val = struct.unpack_from('<qqHHi', buf, i * 24)
            if typ == 3:
                if code == 0x2f: slot = val
                elif code == 0x39:
                    if val < 0: slots.pop(slot, None)
                    else: slots[slot] = [val, None]
                elif code == 0x36: slots.setdefault(slot, [None, None])[1] = val
            elif typ == 0 and code == 0:
                k = sec * 1000 + usec / 1000
                if track is not None and track not in slots:
                    out.append((arr, k, out[-1][2] if out else 0, False)); track = None
                if track is None:
                    for sl, (tid, y) in slots.items():
                        if tid is not None and y is not None:
                            track = sl; break
                if track is not None and slots[track][1] is not None:
                    out.append((arr, k, slots[track][1] / scale, True))
        buf = buf[n * 24:]
    p.kill()


def interp(xs, ys, x):
    import bisect
    i = bisect.bisect_right(xs, x)
    if i == 0: return ys[0]
    if i >= len(xs): return ys[-1]
    x0, x1 = xs[i - 1], xs[i]
    return ys[i - 1] + (ys[i] - ys[i - 1]) * (x - x0) / (x1 - x0) if x1 > x0 else ys[i]


def best_lag(a_t, a_y, b_t, b_y, t0, t1, lo=0, hi=160):
    """Shift L (ms) so that b(t + L) best matches a(t) over [t0, t1], ignoring a constant offset."""
    ts = [t0 + 2 * i for i in range(int((t1 - t0) / 2))]
    if len(ts) < 30:
        return None, None
    best = (1e18, None)
    for L in range(lo, hi + 1):
        r = [interp(b_t, b_y, t + L) - interp(a_t, a_y, t) for t in ts]
        med = statistics.median(r)
        cost = sum(abs(x - med) for x in r) / len(r)
        if cost < best[0]:
            best = (cost, L)
    return best[1], best[0]


def main():
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 30
    cfg = json.loads(CONF.read_text())
    dev, scale = touch_device()
    if not dev:
        sys.exit('no Android touchscreen found over adb')
    s, send = ws_client(cfg['port'], cfg['token'])
    send(['tracing', True])
    touches, stop = [], threading.Event()
    th = threading.Thread(target=capture_touches, args=(dev, scale, touches, stop), daemon=True)
    th.start()
    print(f'Recording: scroll the phone for {secs:.0f} s (waiting up to 15 min for the first touch)…', flush=True)
    deadline = now_ms() + 15 * 60 * 1000
    while not touches and now_ms() < deadline:
        time.sleep(0.2)
    first = now_ms()
    while now_ms() - first < secs * 1000:
        time.sleep(0.2)
    time.sleep(1.5)
    stop.set()
    send(['tracing', False])
    time.sleep(0.3)
    s.close()

    samples, outs = [], []
    for line in (STATE / 'trace.tsv').read_text().splitlines():
        f = line.split('\t')
        if f[0] in ('s', 'e'):
            samples.append((float(f[1]), float(f[2]), float(f[3])))
        elif f[0] == 'o':
            outs.append((float(f[1]), float(f[2])))
    k = (1 if cfg['natural'] else -1) * cfg['speed'] / cfg['px_per_unit']
    o_t, o_y, c = [], [], 0.0
    for t, u in outs:
        c += u / k
        o_t.append(t); o_y.append(c)
    s_t, s_y = [x[0] for x in samples], [x[2] for x in samples]

    # strokes: finger down .. up, with real movement
    strokes, cur = [], []
    for ev in touches:
        if ev[3]:
            cur.append(ev)
        elif cur:
            strokes.append(cur); cur = []
    if cur:
        strokes.append(cur)
    lag_phone, lag_pc = [], []
    for st in strokes:
        if len(st) < 20 or abs(st[-1][2] - st[0][2]) < 40:
            continue
        f_t = [e[0] for e in st]
        f_y = [-e[2] for e in st]                    # finger up = page scrolls down
        L, _ = best_lag(f_t, f_y, s_t, s_y, f_t[0] + 120, f_t[-1] - 30)
        if L is not None:
            lag_phone.append(L)
        L2, _ = best_lag(s_t, s_y, o_t, o_y, f_t[0] + 120, f_t[-1] + 400, 0, 60)
        if L2 is not None:
            lag_pc.append(L2)
    # phone frame pacing: gaps between consecutive scroll samples (dropped frames)
    gaps = [b[1] - a[1] for a, b in zip(samples, samples[1:]) if 0 < b[1] - a[1] < 200]
    # touchscreen rate and transport jitter
    t_iv = [b[1] - a[1] for a, b in zip(touches, touches[1:]) if b[3] and a[3] and 0 < b[1] - a[1] < 50]
    tj = sorted((e[0] - e[1]) for e in touches)
    rep = {
        'strokes_measured': len(lag_phone),
        'finger_to_scroll_sample_at_pc_ms': {'median': statistics.median(lag_phone), 'min': min(lag_phone), 'max': max(lag_phone)} if lag_phone else None,
        'scroll_sample_to_compositor_ms': {'median': statistics.median(lag_pc), 'min': min(lag_pc), 'max': max(lag_pc)} if lag_pc else None,
        'touchscreen_hz': round(1000 / statistics.median(t_iv), 1) if t_iv else None,
        'phone_scroll_fps': round(1000 / statistics.median(gaps), 1) if gaps else None,
        'phone_dropped_frames_pct': round(100 * sum(1 for g in gaps if g > 25) / len(gaps), 1) if gaps else None,
        'adb_touch_transport_jitter_ms': round(tj[int(0.9 * (len(tj) - 1))] - tj[0], 1) if tj else None,
    }
    STATE.mkdir(parents=True, exist_ok=True)
    out = STATE / time.strftime('latency-%Y%m%d-%H%M%S.json')
    out.write_text(json.dumps({'report': rep, 'touches': touches, 'samples': samples, 'outs': outs}))
    print(json.dumps(rep, indent=1))
    print('saved', out)


if __name__ == '__main__':
    main()
