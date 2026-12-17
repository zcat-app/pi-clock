"""pi-clock main app.

Run modes:
  python -m app.main                      # windowed (dev, default 800x480)
  python -m app.main --fullscreen         # kiosk on the Pi (SDL kmsdrm)
  python -m app.main --screenshot DIR     # render all panes to PNGs, exit
  python -m app.main --demo               # offline demo with synthetic data
  python -m app.main --demo --screenshot DIR  # render deterministic demo PNGs
  flags: --mock-pid  (demo PID alert + red tab + ticker)
         --size WxH
"""
import argparse
import json
import math
import os
import sys
import tempfile
import time
import weakref
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pygame

from app import demo as demo_mode, theme, ui, settings as settings_store
from app.i18n import t
from app.panes import build_panes
from app import skins
from app.ticker import Ticker
from sources import namedays
from sources.health import HealthSource
from sources.pid import PidSource
from sources.weather import WeatherSource
from tts.reader import Reader

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

def _alert_tokens(alerts_active):
    if not alerts_active:
        return set()
    if alerts_active is True:
        return {True}
    if isinstance(alerts_active, str):
        return {alerts_active}
    return {a["id"] if isinstance(a, dict) else a for a in alerts_active}


class Rotator:
    """Auto-rotates panes; manual pick pauses rotation until idle timeout.
    New unacknowledged PID alerts interrupt rotation while preserving the
    normal rotation position for resumption after the PID pane."""

    def __init__(self, panes, idle_seconds, clock=None):
        self.panes = panes
        self.i = 0
        self._clock = clock
        self.last = self._now()
        self.manual_until = None
        self.idle = idle_seconds
        self._resume_i = None
        self._interrupted_alerts = set()
        self.last_transition = "init"

    def _now(self):
        return self._clock() if self._clock is not None else time.monotonic()

    def _next_auto(self, idx):
        for _ in range(len(self.panes)):
            idx = (idx + 1) % len(self.panes)
            if not self.panes[idx].manual_only:
                return idx
        return idx

    def _pid_index(self):
        return next((k for k, p in enumerate(self.panes) if p.id == "pid"), None)

    def pick(self, idx):
        idx = idx % len(self.panes)
        if self.panes[self.i].id != self.panes[idx].id:
            self.panes[self.i].on_deactivate()
        now = self._now()
        self.i = idx
        self._resume_i = None
        self.manual_until = now + self.idle
        self.last = now
        self.last_transition = "manual"
        self.panes[self.i].on_activate()

    def touch(self):
        """Refresh the manual idle deadline after a meaningful interaction."""
        now = self._now()
        self.manual_until = now + self.idle
        self.last = now

    def hold(self):
        """Delay auto-rotation (e.g. while audio is generating/playing)."""
        now = self._now()
        if self.manual_until is not None and now >= self.manual_until:
            self.manual_until = None
        if self.manual_until is None:
            self.last = now

    def mark_alerts_presented(self, alerts_presented):
        """Record alert IDs actually rendered on the PID pane."""
        self._interrupted_alerts.update(_alert_tokens(alerts_presented))

    def active(self, alerts_active):
        now = self._now()
        alert_ids = _alert_tokens(alerts_active)
        self._interrupted_alerts.intersection_update(alert_ids)

        if self.manual_until is not None:
            if now < self.manual_until:
                self.last = now
                return self.panes[self.i]
            self.last = self.manual_until
            self.manual_until = None

        cur = self.panes[self.i]
        # manual-only panes (settings) leave immediately once the user
        # goes idle — no extra dwell wait, slideshow resumes at once
        if cur.manual_only or now - self.last >= cur.dwell:
            pid_idx = self._pid_index()
            unseen_alerts = alert_ids - self._interrupted_alerts
            if unseen_alerts and pid_idx is not None and cur.id != "pid":
                normal_next = self._resume_i if self._resume_i is not None else self._next_auto(self.i)
                self._resume_i = None if normal_next == pid_idx else normal_next
                next_i = pid_idx
                self._interrupted_alerts.update(alert_ids)
            else:
                if self._resume_i is not None:
                    next_i = self._resume_i
                    self._resume_i = None
                else:
                    next_i = self._next_auto(self.i)
                if self.panes[next_i].id == "pid" and alert_ids:
                    self._interrupted_alerts.update(alert_ids)
            if next_i != self.i:
                cur.on_deactivate()
                self.i = next_i
                self.last_transition = "auto"
                self.panes[self.i].on_activate()
            self.last = now
        return self.panes[self.i]


class App:
    def __init__(self, cfg=None, mock_pid=False, demo=False, settings_dir=None):
        self.demo = bool(demo)
        self.debug = bool(os.environ.get("PI_CLOCK_DEBUG"))
        self._temp_dir = None
        if self.demo:
            cfg = demo_mode.demo_config()
            self.cfg = cfg
            self._demo_now = demo_mode.DEMO_NOW
            self._demo_started = time.monotonic()
            if settings_dir is not None:
                self._settings_root = settings_dir
            else:
                self._temp_dir = tempfile.TemporaryDirectory(prefix="pi-clock-demo-")
                self._settings_root = self._temp_dir.name
                weakref.finalize(self, self._temp_dir.cleanup)
            self.tz = ZoneInfo(cfg["location"].get("timezone", "Europe/Prague"))
            self.weather = demo_mode.DemoWeatherSource(cfg, now=self._demo_now)
            self.health = demo_mode.DemoHealthSource(cfg, now=self._demo_now)
            self.pid = demo_mode.DemoPidSource(cfg, now=self._demo_now)
            self.settings = demo_mode.demo_settings()
            self.reader = demo_mode.DemoReader(lang=self.settings["lang"])
        else:
            self.cfg = cfg
            self._demo_now = None
            self._demo_started = None
            self._settings_root = settings_dir
            state_dir = os.path.join(ROOT, "state")
            os.makedirs(state_dir, exist_ok=True)
            self.tz = ZoneInfo(cfg["location"].get("timezone", "Europe/Prague"))
            self.weather = WeatherSource(cfg, state_dir)
            self.health = HealthSource(cfg)
            self.pid = PidSource(cfg, state_dir)
            if mock_pid:
                self.pid.set_mock(True)
            self.settings = settings_store.load(ROOT)
            self.reader = Reader()
            self.reader.set_lang(self.settings.get("lang", "cs"))
            self.reader.set_enabled(self.settings.get("sound", True))
        self.panes = build_panes(cfg)
        for pane in self.panes:
            if pane.id == "departures":
                pane._pid = self.pid
        self.rot = Rotator(self.panes, cfg.get("ui", {}).get("idle_resume_seconds", 60))
        self.tab_rects = []
        self.voice_rect = pygame.Rect(0, 0, 0, 0)
        self.clock_rect = pygame.Rect(0, 0, 0, 0)
        self.ticker = Ticker()
        self._touch = None
        self._last_pane = None
        self._last_nav_manual = False
        self._pane_visible_alerts = ()
        self._shell_key = None
        self._shell_surface = None
        self._shell_rect = None
        self._shell_clock_rect = pygame.Rect(0, 0, 0, 0)
        self._shell_tab_rects = []
        self._last_screen = None
        self.ctx = {
            "cfg": cfg, "weather": self.weather,
            "health": self.health, "pid": self.pid,
            "reader": self.reader, "settings": self.settings,
            "save_settings": self._save_settings,
            "pregen_all": self.pregen_all,
        }

    def close(self):
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None

    def _current_time(self):
        if self.demo and self._demo_now is not None:
            return self._demo_now + timedelta(seconds=time.monotonic() - self._demo_started)
        return datetime.now(self.tz)

    def _save_settings(self, st):
        saved = dict(st)
        if self.demo:
            saved["sound"] = False
        self.settings = saved
        self.ctx["settings"] = self.settings
        root = self._settings_root if self._settings_root is not None else ROOT
        settings_store.save(root, self.settings)

    def pregen_all(self):
        """Warm every pane's spoken audio: ACTIVE language first (what a
        tap would play), then the second language in the background so a
        future switch isn't cold. Coalesced by pane/stop/language without
        mutating active language state."""
        if not self.reader.enabled:
            return
        active_lang = self.settings.get("lang", "cs")
        langs = [active_lang, "en" if active_lang == "cs" else "cs"]
        for lang in langs:
            for pane in self.panes:
                if pane.manual_only:
                    continue
                try:
                    txt = pane.spoken_text(self.ctx, lang=lang)
                    self.reader.pregen(
                        txt, lang, active_lang=active_lang, slot=pane.speech_slot(lang)
                    )
                except Exception:
                    pass

    def start_sources(self):
        self.weather.start()
        self.health.start()
        self.pid.start()

    def draw_header(self, screen, now, active_id, alert_active):
        from app.screens.original import draw_header
        draw_header(self, screen, now, active_id, alert_active)

    def _on_pane_change(self, old_pane, new_pane, manual):
        """Handle pane transitions; cancel foreground only on manual navigation."""
        self._last_nav_manual = manual
        if manual:
            self.reader.stop_playback(reason="manual_nav")

    def _pick_pane(self, idx, stop=None, reason="manual_nav"):
        old_pane = self.panes[self.rot.i]
        old_stop = getattr(old_pane, "sub_idx", None)
        target = self.panes[idx % len(self.panes)]
        if stop is not None and target.id == "departures":
            target._pending_stop = stop
        self.rot.pick(idx)
        new_pane = self.panes[self.rot.i]
        new_stop = getattr(new_pane, "sub_idx", None)
        if new_pane.id != old_pane.id:
            self.reader.stop_playback(reason=reason)
        elif new_pane.id == "departures" and new_stop != old_stop:
            self.reader.stop_playback(reason="stop_change" if stop is not None else "stop_reset")

    def _shell_key_for(self, now, active_id, alert_active, size):
        skin = theme.current
        lang = self.settings.get("lang", "cs")
        d = now.date()
        time_key = (
            (d, now.hour, now.minute, now.second)
            if skin == "original"
            else (d, now.hour, now.minute)
        )
        holiday = namedays.holiday_today(d)
        nameday = namedays.nameday_today(d) if lang == "cs" else ""
        return (
            skin, lang, size, active_id, alert_active, time_key,
            holiday, nameday, ui.icons_available(), ui.get_font, ui.get_icon_font,
        )

    def _pane_data_key(self, active):
        pid = active.id
        if pid == "weather":
            snap = self.weather.snapshot()
            cur = snap.get("current")
            td = snap.get("today")
            return (
                snap.get("status"), snap.get("stale"), snap.get("fail"),
                snap.get("fetched_at"), snap.get("place"),
                tuple(sorted(cur.items())) if isinstance(cur, dict) else cur,
                tuple((f.get("label"), f.get("dt"), f.get("temp"), f.get("rain"), f.get("code"))
                      for f in (snap.get("forecast") or ())),
                tuple(sorted(td.items())) if isinstance(td, dict) else td,
                tuple((n.get("dt"), n.get("precip")) for n in (snap.get("nowcast") or ())),
            )
        if pid == "health":
            rows = self.health.snapshot()
            return (
                self.cfg.get("health", {}).get("poll_seconds", 60),
                tuple((r.get("name"), r.get("url"), r.get("local"), r.get("ok"), r.get("checked_at"))
                      for r in rows),
            )
        if pid == "pid":
            return (int(time.time()), frozenset(self.pid._dismissed))
        if pid == "departures":
            sub_idx = getattr(active, "sub_idx", 0)
            snap, fail = self.pid.snapshot(sub_idx)
            deps = (snap or {}).get("departures") or ()
            return (
                self.pid.enabled, self.pid.mock, fail,
                tuple((s.get("label"), s.get("name")) for s in self.pid.stops),
                snap.get("fetched_at") if snap else None,
                bool(snap.get("stale")) if snap else False,
                tuple((d.get("line"), d.get("headsign"), d.get("minutes"), d.get("time"),
                       d.get("delay_min"), d.get("canceled"), d.get("type"),
                       d.get("substitute"), d.get("night"), d.get("platform"),
                       self.pid.terminal_for(d)) for d in deps),
                getattr(self.pid, "_routes_fetched_at", None),
            )
        return None

    def draw(self, screen, now):
        theme.apply(self.settings.get("skin", "original"))
        alerts = self.pid.undismissed()
        if self.reader.status()[0] is not None:
            self.rot.hold()  # don't rotate away mid-generation/playback
        active = self.rot.active(alerts)
        self._active_pane = active
        if self._last_pane is not None and self._last_pane.id != active.id:
            self._on_pane_change(self._last_pane, active, self.rot.last_transition == "manual")
        self._last_pane = active
        # keep both languages warm: retry pregen whenever weather data
        # changes (also recovers jobs lost to interruptions)
        wf = self.weather.fetched_at
        if wf != getattr(self, "_last_wf", None):
            self._last_wf = wf
            self.pregen_all()

        renderer = skins.get(theme.current)
        size = screen.get_size()
        alert_active = bool(alerts)

        # -- cached shell (clock, date/nameday, navigation chrome) ------------
        shell_key = self._shell_key_for(now, active.id, alert_active, size)
        shell_dirty = (
            shell_key != self._shell_key
            or self._shell_surface is None
            or self._shell_surface.get_size() != size
        )
        if shell_dirty:
            shell_surf = self._shell_surface
            if shell_surf is None or shell_surf.get_size() != size:
                shell_surf = pygame.Surface(size)
                self._shell_surface = shell_surf
            shell_surf.fill(theme.BG)
            rect = renderer.shell(self, shell_surf, now, active.id, alert_active)
            self._shell_rect = rect.copy()
            self._shell_clock_rect = self.clock_rect.copy()
            self._shell_tab_rects = [r.copy() for r in self.tab_rects]
            self._shell_key = shell_key
        else:
            rect = self._shell_rect.copy()
            self.clock_rect = self._shell_clock_rect.copy()
            self.tab_rects = [r.copy() for r in self._shell_tab_rects]

        self.ctx["now"] = now
        self.content_rect = rect.copy()

        # -- cached pane surface invalidated by real data/UI state ------------
        pane_key = (
            active.id, tuple(rect), tuple(sorted(self.settings.items())),
            getattr(active, "_scroll", 0), getattr(active, "sub_idx", 0),
            size, ui.icons_available(), ui.get_font, ui.get_icon_font,
            self.reader.enabled, self.reader.lang,
            self._pane_data_key(active),
        )
        pane_dirty = pane_key != getattr(self, "_pane_key", None)
        pregen_tick = (
            (int(time.time()), active.id, getattr(active, "sub_idx", 0),
             self.settings.get("lang", "cs"), bool(self.reader.available()))
            if self.reader.enabled else None
        )
        if pane_dirty:
            surface = getattr(self, "_pane_surface", None)
            if surface is None or surface.get_size() != size:
                surface = pygame.Surface(size)
                self._pane_surface = surface
            surface.fill(theme.BG)
            surface.set_clip(rect)
            renderer.render(self, active, surface, rect)
            surface.set_clip(None)
            self._pane_key = pane_key
            self._last_pregen_tick = pregen_tick
            if active.id == "pid":
                self._pane_visible_alerts = getattr(active, "_rendered_alert_ids", ())
                if alerts and self._pane_visible_alerts:
                    undismissed_ids = {a["id"] for a in alerts}
                    self.rot.mark_alerts_presented(
                        aid for aid in self._pane_visible_alerts if aid in undismissed_ids
                    )
            else:
                self._pane_visible_alerts = ()
        elif pregen_tick is None:
            self._last_pregen_tick = None
        elif pregen_tick != getattr(self, "_last_pregen_tick", None):
            self._last_pregen_tick = pregen_tick
            if not active.manual_only and not (
                active.id == "departures" and not self.pid.enabled and not self.pid.mock
            ):
                active._auto_pregen(self.ctx, None)

        # -- incremental screen composition -----------------------------------
        same_screen = (screen is self._last_screen)
        full_redraw = (not same_screen) or shell_dirty
        changed = False
        if full_redraw:
            screen.blit(self._shell_surface, (0, 0))
            screen.blit(self._pane_surface, rect, rect)
            changed = True
        elif pane_dirty:
            screen.blit(self._pane_surface, rect, rect)
            changed = True

        speech_in_pane = theme.current in ("original", "daylight")
        backdrop = self._pane_surface if speech_in_pane else self._shell_surface
        force_speech = full_redraw or (pane_dirty and speech_in_pane)
        footer_changed = renderer.footer(
            self, screen, active,
            force_ticker=full_redraw,
            force_speech=force_speech,
            backdrop=backdrop,
        )
        self._last_screen = screen
        return bool(changed or footer_changed)

    # -- events -------------------------------------------------------------
    @staticmethod
    def _finger_key(ev):
        return (getattr(ev, "touch_id", None), getattr(ev, "finger_id", None))

    def process_events(self, events):
        """Process a batch of SDL events, stopping immediately on exit."""
        for ev in events:
            if not self.handle_event(ev):
                return False
        return True

    def handle_event(self, ev):
        if ev.type == pygame.QUIT:
            return False
        if ev.type == pygame.KEYDOWN:
            if ev.key in (pygame.K_ESCAPE, pygame.K_q):
                return False
            if pygame.K_1 <= ev.key <= pygame.K_9:
                idx = ev.key - pygame.K_1
                if idx < len(self.panes):
                    self._pick_pane(idx, reason="manual_nav")
                    if self.panes[idx].id == "pid":
                        self.pid.dismiss_all(a["id"] for a in self.pid.undismissed())
        elif ev.type == pygame.MOUSEBUTTONDOWN and ev.button == 1:
            touch_mouse_id = getattr(pygame, "TOUCH_MOUSEID", None)
            if getattr(ev, "touch", False) or (
                touch_mouse_id is not None and getattr(ev, "which", None) == touch_mouse_id
            ):
                return True  # Native finger events handle this synthesized mouse click.
            if self.debug:
                print(f"[touch] mouse at {ev.pos}", file=sys.stderr, flush=True)
            self._hit(ev.pos)
        elif ev.type == pygame.FINGERDOWN:
            finger_key = self._finger_key(ev)
            if self._touch is not None and self._touch["id"] != finger_key:
                return True  # Ignore secondary fingers while initiating touch is active.
            surf = pygame.display.get_surface()
            if surf:
                w, h = surf.get_size()
                pos = (int(ev.x * w), int(ev.y * h))
                self._touch = {
                    "id": finger_key,
                    "start": pos,
                    "last": (ev.x * w, ev.y * h),
                    "moved_x": 0.0,
                    "moved_y": 0.0,
                    "moved": 0.0,
                    "scrolled": False,
                }
                if self.debug:
                    print(f"[touch] finger at {pos}", file=sys.stderr, flush=True)
        elif ev.type == pygame.FINGERMOTION and self._touch is not None:
            if self._finger_key(ev) != self._touch["id"]:
                return True
            surf = pygame.display.get_surface()
            if not surf:
                return True
            w, h = surf.get_size()
            last_x, last_y = self._touch["last"]
            has_xy = hasattr(ev, "x") and hasattr(ev, "y")
            if has_xy:
                cur_x, cur_y = ev.x * w, ev.y * h
            else:
                cur_x = last_x + (ev.dx * w if hasattr(ev, "dx") else 0.0)
                cur_y = last_y + (ev.dy * h if hasattr(ev, "dy") else 0.0)
            dx = ev.dx * w if hasattr(ev, "dx") else (cur_x - last_x)
            dy = ev.dy * h if hasattr(ev, "dy") else (cur_y - last_y)
            self._touch["last"] = (cur_x, cur_y)
            self._touch["moved_x"] += abs(dx)
            self._touch["moved_y"] += abs(dy)
            self._touch["moved"] += math.hypot(dx, dy)
            pane = getattr(self, "_active_pane", None)
            if (
                pane is not None
                and dy
                and (
                    self._touch["scrolled"]
                    or (self._touch["moved_y"] > 20 and self._touch["moved_y"] >= self._touch["moved_x"])
                )
            ):
                if pane.handle_scroll(dy):
                    self._touch["scrolled"] = True
                    self.rot.touch()
        elif ev.type == pygame.FINGERUP and self._touch is not None:
            if self._finger_key(ev) != self._touch["id"]:
                return True
            touch = self._touch
            self._touch = None
            surf = pygame.display.get_surface()
            if surf:
                w, h = surf.get_size()
                if hasattr(ev, "x") and hasattr(ev, "y"):
                    end_x, end_y = ev.x * w, ev.y * h
                else:
                    end_x, end_y = touch["last"]
                start_x, start_y = touch["start"]
                release_disp = math.hypot(end_x - start_x, end_y - start_y)
                if not touch["scrolled"] and touch["moved"] <= 20 and release_disp <= 20:
                    self._hit(touch["start"])
        return True

    def _hit(self, pos):
        if self.clock_rect.collidepoint(pos):
            pane = getattr(self, "_active_pane", None)
            if pane is not None and pane.id != "settings" and self.reader.enabled and self.reader.available():
                pane.read_aloud(self.ctx)
                self.rot.touch()
            return
        if self.voice_rect.collidepoint(pos):
            return  # The speaker is a status indicator, not a touch action.
        item = self.ticker.hit(pos)
        if item:
            index = next(i for i, pane in enumerate(self.panes) if pane.id == item["pane"])
            self._pick_pane(index, stop=item["stop"], reason="ticker_nav")
            return
        for i, r in enumerate(self.tab_rects):
            if r.collidepoint(pos):
                self._pick_pane(i, reason="manual_nav")
                if self.panes[i].id == "pid":
                    self.pid.dismiss_all(a["id"] for a in self.pid.undismissed())
                return
        pane = getattr(self, "_active_pane", None)
        if pane is not None and pane.handle_tap(pos):
            self.rot.touch()

    # -- run -------------------------------------------------------------------
    def run(self, fullscreen=False, size=(800, 480)):
        pygame.init()
        flags = pygame.FULLSCREEN if fullscreen else 0
        screen = pygame.display.set_mode(size, flags)
        pygame.mouse.set_visible(False)  # kiosk: no cursor on the touchscreen
        pygame.display.set_caption("pi-clock (demo)" if self.demo else "pi-clock")
        clock = pygame.time.Clock()
        fps = self.cfg.get("ui", {}).get("fps", 30)
        running = True
        pending_events = []
        while running:
            events = pending_events + pygame.event.get()
            pending_events = []
            if not self.process_events(events):
                running = False
                break
            changed = self.draw(screen, self._current_time())
            if changed:
                pygame.display.flip()
            if changed or self._touch is not None or self.ticker.is_scrolling():
                clock.tick(fps)
            else:
                try:
                    ev = pygame.event.wait(50)
                    if ev.type != pygame.NOEVENT:
                        pending_events.append(ev)
                except TypeError:
                    clock.tick(fps)
        ui.clear_caches()
        pygame.quit()

    def screenshots(self, out_dir, size=(800, 480)):
        """Render every pane to PNGs (incl. a PID-alert demo frame)."""
        os.makedirs(out_dir, exist_ok=True)
        pygame.init()
        screen = pygame.display.set_mode(size)
        shots = []
        # normal frames
        for pane in self.panes:
            self.rot.pick(self.panes.index(pane))
            self.draw(screen, datetime.now(self.tz))
            pygame.display.flip()
            name = f"{self.panes.index(pane):02d}_{pane.id}.png"
            pygame.image.save(screen, os.path.join(out_dir, name))
            shots.append(name)
            time.sleep(0.05)
        # alert frame (mock)
        was_mock = self.pid.mock
        self.pid.set_mock(True)
        self.rot.pick(next(i for i, p in enumerate(self.panes) if p.id == "pid"))
        self.draw(screen, datetime.now(self.tz))
        pygame.display.flip()
        pygame.image.save(screen, os.path.join(out_dir, "90_pid_alert.png"))
        shots.append("90_pid_alert.png")
        self.pid.set_mock(was_mock)
        ui.clear_caches()
        pygame.quit()
        return shots

    def demo_screenshots(self, out_dir, size=(800, 480)):
        """Render deterministic demo PNGs for all skins, languages, and panes."""
        return demo_mode.render_demo_screenshots(self, out_dir, size=size)


def main(argv=None):
    ap = argparse.ArgumentParser(description="pi-clock kiosk")
    ap.add_argument("--config", default=None)
    ap.add_argument("--fullscreen", action="store_true")
    ap.add_argument("--size", default="800x480", help="WxH, e.g. 800x480")
    ap.add_argument("--screenshot", metavar="DIR", help="render panes to PNGs and exit")
    ap.add_argument("--mock-pid", action="store_true", help="demo PID alert (red tab + ticker)")
    ap.add_argument("--demo", action="store_true", help="offline demo mode with synthetic data")
    args = ap.parse_args(argv)
    size = tuple(int(x) for x in args.size.split("x"))

    if args.demo:
        app = App(demo=True)
        try:
            app.start_sources()
            if args.screenshot:
                shots = app.demo_screenshots(args.screenshot, size=size)
                print("saved:", ", ".join(shots))
                return
            app.run(fullscreen=args.fullscreen, size=size)
        finally:
            app.close()
        return

    config_path = args.config or os.path.join(ROOT, "config.json")
    if args.config is None and not os.path.exists(config_path):
        config_path = os.path.join(ROOT, "config.example.json")
    with open(config_path, encoding="utf-8") as f:
        cfg = json.load(f)

    app = App(cfg, mock_pid=args.mock_pid)
    app.start_sources()

    if args.screenshot:
        shots = app.screenshots(args.screenshot, size)
        print("saved:", ", ".join(shots))
        return

    app.run(fullscreen=args.fullscreen, size=size)


if __name__ == "__main__":
    main()
