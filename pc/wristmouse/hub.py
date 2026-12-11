"""Glue between the watch links, the gesture engine and voice typing. Everything here runs on the
core asyncio loop (one thread), so no locking is needed.

Protocol (UTF-8 lines):
  watch -> pc   HELLO <ver> <model...>        on connect
                s <t_ms> ax ay az gx gy gz     sensors; accel in mm/s^2, gyro in mrad/s
                a <base64 mu-law 16kHz>        mic audio
                ae                             mic stopped
                p                              keepalive
                info <text>                    message to show
  pc -> watch   mic 1 | mic 0                  start / stop the mic
                vib <ms>[,<pause>,<ms>...]     vibrate
                msg <text>                     show text on the watch
                state <on|off>                 mouse active state
                act                            the user just used the mouse (restarts idle timer)
                idle <minutes>                 watch turns itself off after this long unused (0 = never)
                p                              keepalive
"""
import asyncio
import collections
import logging
import queue
import time

from .engine import Engine
from .voice import Voice

log = logging.getLogger("wristmouse")


class Hub:
    def __init__(self, cfg, out, transcriber=None):
        self.cfg = cfg
        self.out = out
        self.loop = None
        self.engine = Engine(cfg, out, self._on_engine)
        self.voice = Voice(cfg, self, transcriber)
        self.links = []
        self.active_link = None
        self.watch_model = ""
        self.events = collections.deque(maxlen=50)
        self.overlay = queue.Queue()    # (kind, text, sticky) for the on-screen action label
        self.last_event = "Waiting for the watch…"
        self.samples = 0
        self.rate = 0.0
        self._rate_t = time.monotonic()
        self._rate_n = 0
        self._last_ping = 0.0
        self._last_act = 0.0
        self.vib_until = 0.0
        self._feed_errors = 0
        self.recording = collections.deque(maxlen=12000)   # last ~2 min of raw motion
        self._last_stats = time.monotonic()
        self.engine.pinch_blocked = lambda: time.monotonic() < self.vib_until

    # ---------------------------------------------------------------- links
    def link_up(self, link):
        self.links.append(link)
        self.event("Watch connected over %s" % link.kind)
        log.info("link up: %s", link)

    def link_down(self, link):
        if link in self.links:
            self.links.remove(link)
            self.event("Watch disconnected (%s)" % link.kind)
            log.info("link down: %s", link)
        if self.active_link is link:
            self.active_link = self.links[-1] if self.links else None
            self.engine.reset()
            if self.voice.state == "listening":
                self.voice.cancel("watch disconnected")

    @property
    def connected(self):
        return bool(self.links)

    def connection_label(self):
        if not self.links:
            return None
        l = self.active_link or self.links[-1]
        return l.kind

    def send(self, line: str):
        link = self.active_link or (self.links[-1] if self.links else None)
        if link:
            try:
                link.send(line)
            except Exception as e:
                log.debug("send failed: %s", e)

    def haptic(self, *pattern_ms):
        if self.cfg["haptics"] and self.links:
            # ignore pinches until the buzz is over (plus margin for Bluetooth/Wi-Fi delay),
            # otherwise the vibration itself looks like a pinch and clicks loop forever
            dur = sum(int(x) for x in pattern_ms) / 1000.0
            self.vib_until = max(self.vib_until, time.monotonic() + dur + 0.45)
            self.send("vib " + ",".join(str(int(x)) for x in pattern_ms))

    def watch_msg(self, text: str):
        self.send("msg " + text.replace("\n", " "))

    def flash(self, kind: str, text: str, sticky: bool = False):
        """Show an action in the on-screen overlay. sticky = stays until the next flash."""
        self.overlay.put((kind, text, sticky))

    def event(self, text: str):
        self.last_event = text
        self.events.append((time.time(), text))
        log.info(text)

    # ------------------------------------------------------------- incoming
    def on_line(self, link, line: str):
        if not line:
            return
        if link is not self.active_link:
            if self.active_link is not None:
                self.engine.reset()
            self.active_link = link
        if line.startswith("s "):
            p = line.split()
            if len(p) != 8:
                return
            try:
                t = int(p[1])
                a = (int(p[2]) / 1000.0, int(p[3]) / 1000.0, int(p[4]) / 1000.0)
                w = (int(p[5]) / 1000.0, int(p[6]) / 1000.0, int(p[7]) / 1000.0)
            except ValueError:
                return
            self.samples += 1
            self._rate_n += 1
            self.recording.append((time.monotonic(), line))
            try:
                self.engine.feed(t, a, w)
            except Exception:
                self._feed_errors += 1
                if self._feed_errors <= 5 or self._feed_errors % 1000 == 0:
                    log.exception("gesture engine error #%d (line %r)", self._feed_errors, line)
                self.engine.reset()
        elif line.startswith("a "):
            self.voice.on_audio(line[2:])
        elif line == "ae":
            self.voice.on_audio_end()
        elif line.startswith("HELLO"):
            self.watch_model = line[6:].strip()
            self.send("state " + ("on" if self.engine.active else "off"))
            self.send_idle_setting()
        elif line.startswith("info "):
            self.event("Watch: " + line[5:])

    # ---------------------------------------------------------- engine events
    def send_idle_setting(self):
        self.send("idle %d" % int(self.cfg["watch_idle_min"]))

    def activity(self, force=False):
        """Tell the watch it's being used, so its idle auto-off timer restarts (max every 5 s)."""
        now = time.monotonic()
        if force or now - self._last_act >= 5.0:
            self._last_act = now
            self.send("act")

    def _on_engine(self, ev, **kw):
        if ev != "lowered":
            self.activity(force=True)
        if ev == "active":
            on = kw["active"]
            self.event("Mouse " + ("ON" if on else "PAUSED"))
            self.flash("on" if on else "off", "Mouse on" if on else "Mouse paused")
            self.haptic(80) if on else self.haptic(50, 80, 50)
            self.send("state " + ("on" if on else "off"))
        elif ev == "click":
            b = kw["button"]
            self.event(b.capitalize() + " click")
            self.flash(b, b.capitalize() + " click")
            self.haptic(15) if b == "left" else self.haptic(15, 60, 15)
        elif ev == "scroll":
            up = kw["notches"] > 0
            self.event("Scroll " + ("up" if up else "down"))
            self.flash("scroll", "Scroll up" if up else "Scroll down")
        elif ev == "drag":
            self.event("Drag started")
            self.flash("drag", "Dragging. Pinch to drop", sticky=True)
            self.haptic(30, 50, 30)
        elif ev == "drop":
            why = kw.get("why", "")
            self.event("Dropped (%s)" % why)
            self.flash("drop", {"pinch": "Dropped", "voice": "Dropped", "paused": "Dropped (mouse paused)",
                                "timeout": "Dropped (held too long)"}.get(why, "Dropped"))
            self.haptic(30)
        elif ev == "mode":
            label = "Table mode" if kw["mode"] == "table" else "Air mode"
            self.event(label)
            self.flash("mode", label)
            try:
                self.cfg.save()
            except Exception:
                pass
        elif ev == "dictate":
            self.voice.start()
        elif ev == "lowered":
            self.voice.on_lowered()

    # ----------------------------------------------------------------- loop
    def tick(self):
        now = time.monotonic()
        self.voice.tick()
        if self.engine.activity_px >= 40:   # the cursor is really being moved
            self.engine.activity_px = 0.0
            self.activity()
        elif now - self._last_act >= 5.0:
            self.engine.activity_px = 0.0     # forget small jitter
        if now - self._rate_t >= 1.0:
            self.rate = self._rate_n / (now - self._rate_t)
            self._rate_n = 0
            self._rate_t = now
        if now - self._last_stats >= 30.0:
            self._last_stats = now
            if self.links:
                e = self.engine
                log.info("stats: via=%s rate=%.0f/s active=%s gravity=%s errors=%d",
                         self.connection_label(), self.rate, e.active,
                         [round(x, 1) for x in (e.g or [])], self._feed_errors)
        if now - self._last_ping >= 2.0:
            self._last_ping = now
            for l in list(self.links):
                try:
                    l.send("p")
                except Exception:
                    pass

    def run_blocking(self, fn, arg, done):
        """Run fn(arg) on a worker thread, then done(result, error) back on the loop."""
        loop = self.loop or asyncio.get_event_loop()

        async def runner():
            try:
                res = await loop.run_in_executor(None, fn, arg)
            except Exception as e:
                log.exception("worker failed")
                done(None, e)
                return
            done(res, None)

        loop.create_task(runner())

    def save_recording(self, path):
        """Write the last ~2 minutes of raw motion (with arrival times) for tuning."""
        rows = list(self.recording)
        with open(path, "w", encoding="utf-8") as f:
            f.write("# pc_ms watch_ms ax ay az gx gy gz (mm/s^2, mrad/s)\n")
            for pc, line in rows:
                f.write("%d %s\n" % (pc * 1000, line[2:]))
        return len(rows)
