# phone-scroll

Use your phone as a smooth scroll wheel for a Linux desktop. Drag and fling
on the phone, and the page under your mouse on the PC scrolls the same way,
momentum included.

## How it works

The phone opens a small page served by this PC. That page is a real native
scroller, so the phone's own browser handles the drag, the fling and the
slow-down. Every frame, the page sends its scroll position over a WebSocket.

The PC replays that position curve with a short, measured delay. It resamples
it with the same rules Chromium uses for touch input (`linear_resampling.cc`:
never extrapolate from samples under 2 ms apart, at most 8 ms ahead) and never
moves against the direction of the current stroke. The result goes out as
touchpad-style scrolling (finger source, pixel values) on a Wayland virtual
pointer, so browsers move the page 1:1 instead of animating wheel clicks.

Measured over USB on an Android phone (medians): 17 ms from the touchscreen to
the PC, and 9 ms from there to the compositor.

Extras: two-finger swipes press next / previous keys in the window under the
mouse, pinches zoom it, and auto-scroll glides at a steady speed. A read-aloud
reader can be switched from the phone too, if you configure one (`reader` in
the config, see `Reader` in `phone_scroll.py`). The phone then shows a "Read
from here" button (hold it for hands-free, skip a line, or stop), and a
two-finger tap does the same; the status pill shows the reader's page and
progress.

## Requirements

- A Wayland compositor with the wlr virtual pointer protocol. Built and tested
  on Hyprland (Omarchy); next / previous keys and pinch zoom use Hyprland's
  socket.
- Python 3, standard library only (the Wayland wire protocol and WebSocket
  framing are done by hand). `jq` and `qrencode` for the launcher.
- **Android:** USB with `adb`; the page is tunnelled with `adb reverse` and
  opened in Chrome.
- **iPhone (or any phone on Wi-Fi):** same network as the PC; open the link
  from `phone-scroll qr` in Safari and add it to the Home Screen.

## Install

```bash
git clone https://github.com/sayed-qutob-work/phone-scroll
cd phone-scroll
./setup.sh          # launcher, systemd user unit, Omarchy bar widget, home-screen icon
phone-scroll        # start it and print the QR code for the phone
```

`phone-scroll calibrate` measures how far the browser moves per scroll unit,
so the phone and the page move the same distance.

## Use

```
phone-scroll on | off | toggle | restart | status
phone-scroll qr | url          the link for the phone
phone-scroll calibrate
phone-scroll tune              current feel settings
phone-scroll set key=value     change one, e.g. speed=3
phone-scroll log
```

The Omarchy bar widget does the same: on and off, and the feel settings.
Settings live in `~/.config/phone-scroll/config.json`, together with the
access key the phone link carries.

## Files

- `phone_scroll.py`: the server, the replay and the Wayland output
- `web/remote.html`: the phone page; `web/cal.html`: calibration
- `bin/phone-scroll`: the launcher; `setup.sh`: install
- `omarchy-widget/`: the bar widget
- `dev/latency.py`: the latency measurement

## License

MIT
