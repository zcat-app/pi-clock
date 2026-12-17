import io
import json
import os
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")
import pygame

from app import theme, ui
from app.main import App
from app.panes import DeparturesPane, PidPane
from app.ticker import entries as ticker_entries
from sources import pid as pid_mod
from sources.pid import PidSource, TZ
from tts import texts


def _make_gtfs_zip(routes_rows, trips_rows):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as z:
        r_out = io.StringIO()
        r_out.write("route_id,route_short_name,route_type\n")
        for rid, short_name, rtype in routes_rows:
            r_out.write(f"{rid},{short_name},{rtype}\n")
        z.writestr("routes.txt", r_out.getvalue())

        t_out = io.StringIO()
        t_out.write("route_id,trip_id,direction_id,trip_headsign\n")
        for rid, tid, direction, headsign in trips_rows:
            t_out.write(f"{rid},{tid},{direction},{headsign}\n")
        z.writestr("trips.txt", t_out.getvalue())
    return buf.getvalue()


def _make_rss(items):
    parts = ["<rss><channel>"]
    for it in items:
        lines_xml = "".join(f"<line>{ln}</line>" for ln in it.get("lines", []))
        parts.append(
            f"<item>"
            f"<guid>{it['guid']}</guid>"
            f"<title>{it['title']}</title>"
            f"<dateFrom>{it.get('start', 0)}</dateFrom>"
            f"<dateTo>{it.get('end', 0)}</dateTo>"
            f"<lines>{lines_xml}</lines>"
            f"</item>"
        )
    parts.append("</channel></rss>")
    return "".join(parts).encode("utf-8")


def _replay_scheduler(
    stop_count,
    poll_seconds,
    req_duration,
    horizon,
    visible_schedule=None,
    fail_plan=None,
    start_time=100.0,
):
    """Deterministically replay PidSource._poll_step() with a simulated monotonic clock."""
    stops = [{"name": f"Stop {i}", "default": (i == 0)} for i in range(stop_count)]
    pid = PidSource({
        "pid": {
            "enabled": True,
            "api_key": "test-key",
            "poll_departures_seconds": poll_seconds,
            "stops": stops,
        }
    })
    pid.set_visible(True)
    pid.set_active(0)

    now = start_time
    trace = []
    waits = []
    attempt_counts = {i: 0 for i in range(stop_count)}
    fail_plan = fail_plan or {}
    visible_schedule = list(visible_schedule or [])

    def apply_visible_changes():
        while visible_schedule and now >= visible_schedule[0][0]:
            _, new_idx = visible_schedule.pop(0)
            pid.set_active(new_idx)

    def fake_fetch(idx):
        nonlocal now
        start = now
        attempt_counts[idx] += 1
        should_fail = attempt_counts[idx] in fail_plan.get(idx, ())
        now += req_duration
        with pid._lock:
            if should_fail:
                pid._fail[idx] = pid._fail.get(idx, 0) + 1
            else:
                pid._fail[idx] = 0
                pid._data[idx] = {"fetched_at": datetime.now(), "departures": []}
        trace.append((round(start - start_time, 2), round(now - start_time, 2), idx, not should_fail))

    with patch("sources.pid.time.monotonic", side_effect=lambda: now), \
         patch.object(pid, "_fetch", side_effect=fake_fetch):
        while now < start_time + horizon:
            apply_visible_changes()
            wait = pid._poll_step()
            if wait > 0:
                waits.append(wait)
                step = wait
                if visible_schedule and now + step > visible_schedule[0][0]:
                    step = max(0.0, visible_schedule[0][0] - now)
                now += step if step > 0 else wait

    per_stop_starts = {i: [] for i in range(stop_count)}
    for start_t, _end_t, idx, _ok in trace:
        per_stop_starts[idx].append(start_t)

    intervals = {}
    worst_gap = 0.0
    for idx, times in per_stop_starts.items():
        gaps = [b - a for a, b in zip(times, times[1:])]
        if times:
            gaps.append(horizon - times[-1])
        else:
            gaps = [horizon]
        intervals[idx] = gaps
        worst_gap = max(worst_gap, max(gaps))

    return pid, trace, per_stop_starts, intervals, worst_gap, waits


class TransportTests(unittest.TestCase):
    def setUp(self):
        ui._FONT_CACHE.clear()
        self.cfg = json.loads(Path("config.example.json").read_text())

    def tearDown(self):
        theme.apply("original")
        pygame.quit()

    # -- F09: route type normalization & actual trip.headsign ----------------
    def test_f09_route_type_filter_normalization(self):
        mixed_payload = {
            "departures": [
                {"route": {"type": 0, "short_name": "22"}, "trip": {"headsign": "Bílá Hora"},
                 "departure_timestamp": {"minutes": 2}},
                {"route": {"type": 1, "short_name": "A"}, "trip": {"headsign": "Nemocnice Motol"},
                 "departure_timestamp": {"minutes": 3}},
                {"route": {"type": 2, "short_name": "S1"}, "trip": {"headsign": "Kolín"},
                 "departure_timestamp": {"minutes": 4}},
                {"route": {"type": 3, "short_name": "101"}, "trip": {"headsign": "Skalka"},
                 "departure_timestamp": {"minutes": 5}},
                {"route": {"type": "3", "short_name": "135"}, "trip": {"headsign": "Chodov"},
                 "departure_timestamp": {"minutes": 6}},
                {"route": {"type": 4, "short_name": "P2"}, "trip": {"headsign": "Podbaba"},
                 "departure_timestamp": {"minutes": 7}},
                {"route": {"type": 7, "short_name": "LD"}, "trip": {"headsign": "Petřín"},
                 "departure_timestamp": {"minutes": 8}},
                {"route": {"type": 11, "short_name": "58"}, "trip": {"headsign": "Palmovka"},
                 "departure_timestamp": {"minutes": 9}},
            ]
        }

        cases = [
            ([3], ["101", "135"]),
            (["3"], ["101", "135"]),
            (["bus"], ["101", "135"]),
            ([" BUS "], ["101", "135"]),
            ([0], ["22"]),
            (["0"], ["22"]),
            (["tram"], ["22"]),
            ([0, "3", "metro"], ["22", "A", "101", "135"]),
            ([11], ["58"]),
            (["11"], ["58"]),
            ([], ["22", "A", "S1", "101", "135", "P2", "LD", "58"]),
            (None, ["22", "A", "S1", "101", "135", "P2", "LD", "58"]),
        ]

        for types_filter, expected_lines in cases:
            with self.subTest(types=types_filter):
                stop_cfg = {"name": "Test Stop"}
                if types_filter is not None:
                    stop_cfg["types"] = types_filter
                pid = PidSource({"pid": {"enabled": True, "api_key": "k", "stops": [stop_cfg]}})
                with patch("sources.pid.requests.get") as get:
                    get.return_value.json.return_value = mixed_payload
                    pid._fetch(0)
                snap, failures = pid.snapshot(0)
                self.assertEqual(failures, 0)
                deps = snap["departures"]
                self.assertEqual([d["line"] for d in deps], expected_lines)
                for d in deps:
                    if d["line"] == "135":
                        self.assertEqual(d["type"], 3)

    def test_f09_preserves_trip_headsign_with_supplementary_gtfs_terminal(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))

        pid = PidSource({"pid": {
            "enabled": True,
            "api_key": "k",
            "stops": [{"name": "Florenc", "types": [3]}],
        }})
        pid._routes = {"101": {"0": "Depo Hostivař", "1": "Zentiva"}}
        pid._trip_dir = {"trip-101-short": "0", "trip-101-rev": "1"}

        payload = {
            "departures": [
                {
                    "route": {"type": 3, "short_name": "101"},
                    "trip": {"id": "trip-101-short", "headsign": "Skalka"},
                    "last_stop": {"name": None},
                    "departure_timestamp": {"minutes": 3},
                },
                {
                    "route": {"type": 3, "short_name": "101"},
                    "trip": {"id": "trip-101-rev", "headsign": "Viktoria Žižkov"},
                    "last_stop": {"name": "Bohdalec"},
                    "departure_timestamp": {"minutes": 7},
                },
            ]
        }
        with patch("sources.pid.requests.get") as get:
            get.return_value.json.return_value = payload
            pid._fetch(0)

        deps = pid.snapshot(0)[0]["departures"]
        self.assertEqual([d["headsign"] for d in deps], ["Skalka", "Viktoria Žižkov"])
        self.assertEqual(pid.terminal_for(deps[0]), "Depo Hostivař")
        self.assertEqual(pid.terminal_for(deps[1]), "Zentiva")

        # Speech and ticker preserve actual trip.headsign, never substituting last_stop or GTFS terminal.
        for lang in ("cs", "en"):
            spoken = texts.departures_text(deps, lang)
            self.assertIn("Skalka", spoken)
            self.assertIn("Viktoria Žižkov", spoken)
            self.assertNotIn("Depo Hostivař", spoken)
            self.assertNotIn("Bohdalec", spoken)

            weather = Mock()
            weather.snapshot.return_value = {"status": "empty", "place": "Praha", "current": None, "fail": 0}
            info, _ = ticker_entries(weather, pid, lang)
            dep_items = [item["text"] for item in info if item["pane"] == "departures"]
            self.assertTrue(any("Skalka" in txt for txt in dep_items))
            self.assertFalse(any("Bohdalec" in txt or "Depo Hostivař" in txt for txt in dep_items))

        # DeparturesPane renders actual headsign AND supplementary usual terminal.
        pane = DeparturesPane("Odjezdy")
        rendered_texts = []
        orig_render = pygame.font.Font.render

        class CapturingFont:
            def __init__(self, f):
                self._f = f

            def render(self, text, *args, **kwargs):
                rendered_texts.append(str(text))
                return orig_render(self._f, text, *args, **kwargs)

            def __getattr__(self, name):
                return getattr(self._f, name)

        orig_get_font = ui.get_font
        ctx = {"pid": pid, "settings": {"lang": "en"}, "reader": Mock(enabled=False, lang="en")}
        with patch.object(ui, "get_font", side_effect=lambda *a, **kw: CapturingFont(orig_get_font(*a, **kw))):
            pane.render(screen, pygame.Rect(0, 80, 800, 360), ctx)
        self.assertTrue(any("Skalka" in s for s in rendered_texts))
        self.assertTrue(any("usually Depo Hostivař" in s for s in rendered_texts))
        self.assertFalse(any("Bohdalec" in s for s in rendered_texts))

    # -- F10: fair due-stop scheduling, visible priority, backoff & controls --
    def test_f10_eight_stops_7s_requests_45s_poll_600s_no_starvation(self):
        _, trace, per_stop, intervals, worst_gap, _ = _replay_scheduler(
            stop_count=8, poll_seconds=45, req_duration=7.0, horizon=600.0
        )
        self.assertGreaterEqual(len(trace), 80)
        for idx in range(8):
            self.assertGreaterEqual(len(per_stop[idx]), 10, f"stop {idx} starved: {per_stop[idx]}")
        # Theoretical minimum cycle for 8 stops * 7s is 56s; every stop should hit 56s cadence.
        self.assertEqual(worst_gap, 56.0, f"worst gap unexpected: {worst_gap}, intervals={intervals}")

    def test_f10_four_stops_10s_requests_20s_poll_visible_changes_and_failures(self):
        # 1. Steady visible stop 0: visible stop gets faster cadence while all 4 stops make repeated progress.
        _, _, per_stop, _, worst_gap, _ = _replay_scheduler(
            stop_count=4, poll_seconds=20, req_duration=10.0, horizon=600.0
        )
        for idx in range(4):
            self.assertGreaterEqual(len(per_stop[idx]), 12, f"stop {idx} starved: {per_stop[idx]}")
        self.assertGreater(len(per_stop[0]), len(per_stop[3]))
        self.assertLessEqual(worst_gap, 60.0)

        # 2. Visible stop changes mid-run (0 -> 2 -> 3 -> 1): no starvation and newly visible stop served promptly.
        _, _, per_stop_chg, _, worst_gap_chg, _ = _replay_scheduler(
            stop_count=4, poll_seconds=20, req_duration=10.0, horizon=600.0,
            visible_schedule=[(120.0, 2), (240.0, 3), (360.0, 1)],
        )
        for idx in range(4):
            self.assertGreaterEqual(len(per_stop_chg[idx]), 12, f"stop {idx} starved after switch")
        self.assertLessEqual(worst_gap_chg, 60.0)

        # 3. Per-stop failure backoff: stop 1 fails twice (backoff 40s, then 80s), then recovers to 20s;
        #    healthy stops 0, 2, 3 remain unaffected.
        _, trace_fail, per_stop_fail, _, _, _ = _replay_scheduler(
            stop_count=4, poll_seconds=20, req_duration=10.0, horizon=600.0,
            fail_plan={1: (2, 3)},
        )
        stop1_events = [(s, e, ok) for s, e, idx, ok in trace_fail if idx == 1]
        self.assertFalse(stop1_events[1][2])
        self.assertFalse(stop1_events[2][2])
        self.assertTrue(stop1_events[3][2])
        # After 1st failure (attempt 2): wait >= 2 * 20s = 40s from completion.
        self.assertGreaterEqual(stop1_events[2][0] - stop1_events[1][1], 40.0)
        # After 2nd failure (attempt 3): wait >= 4 * 20s = 80s from completion.
        self.assertGreaterEqual(stop1_events[3][0] - stop1_events[2][1], 80.0)
        # After recovery (attempt 4): returns to normal cadence (gap < 60s).
        self.assertLess(stop1_events[4][0] - stop1_events[3][1], 60.0)
        for healthy in (0, 2, 3):
            self.assertGreaterEqual(len(per_stop_fail[healthy]), 13)

    def test_f10_healthy_three_stop_control_visible_preference_and_no_busy_loop(self):
        _, _, per_stop, _, worst_gap, waits = _replay_scheduler(
            stop_count=3, poll_seconds=45, req_duration=1.0, horizon=300.0
        )
        for idx in range(3):
            self.assertGreaterEqual(len(per_stop[idx]), 6)
        self.assertLessEqual(worst_gap, 50.0)
        # Idle intervals between 45s polls must sleep in bounded waits, never busy-spinning.
        self.assertTrue(waits)
        self.assertTrue(all(0.05 <= w <= 1.0 for w in waits))

        # When all 3 stops are due together and stop 2 is visible, stop 2 is serviced first.
        pid = PidSource({"pid": {"enabled": True, "api_key": "k", "stops": ["S0", "S1", "S2"]}})
        pid.set_visible(True)
        pid.set_active(2)
        idx, _ = pid._next_due_stop(100.0)
        self.assertEqual(idx, 2)

    # -- F11: complete totals/lines, partial feeds, expiry between polls, ack --
    def test_f11_notice_counts_0_1_3_10_complete_lines_and_concise_czech(self):
        pid = PidSource({})
        pane = PidPane("PID")

        def make_notice(i, line_str, kind="vyluky"):
            return {"id": f"{kind}/{i}", "text": f"Oznámení {i}.", "lines": line_str, "kind": kind}

        # 0 notices, complete feed -> all clear.
        pid._feeds = {"mimoradnosti": [], "vyluky": []}
        self.assertEqual(pane.spoken_text({"pid": pid, "reader": Mock(lang="en")}),
                         "No disruptions or emergencies")
        self.assertEqual(pane.spoken_text({"pid": pid, "reader": Mock(lang="cs")}),
                         "Bez výluk a mimořádných událostí")

        # 1 notice -> singular "1 notice".
        pid._feeds = {"mimoradnosti": [make_notice(1, "22", "mimoradnosti")], "vyluky": []}
        en1 = pane.spoken_text({"pid": pid, "reader": Mock(lang="en")})
        cs1 = pane.spoken_text({"pid": pid, "reader": Mock(lang="cs")})
        self.assertEqual(en1, "Service alerts: 1 notice affecting lines 22. Details are displayed in Czech.")
        self.assertEqual(cs1, "Pozor: Oznámení 1.")

        # 3 notices with distinct lines.
        pid._feeds = {
            "mimoradnosti": [make_notice(1, "9", "mimoradnosti")],
            "vyluky": [make_notice(2, "22"), make_notice(3, "A")],
        }
        en3 = pane.spoken_text({"pid": pid, "reader": Mock(lang="en")})
        cs3 = pane.spoken_text({"pid": pid, "reader": Mock(lang="cs")})
        self.assertIn("3 notices affecting lines 22, 9, A.", en3)
        self.assertNotIn("and other lines", en3)
        self.assertEqual(cs3, "Pozor: Oznámení 1. Oznámení 2. Oznámení 3.")

        # 10 notices with 10 distinct lines (first 3 notices have empty lines to prove full scan!).
        ten = [
            make_notice(1, "", "mimoradnosti"),
            make_notice(2, "", "mimoradnosti"),
            make_notice(3, ""),
            make_notice(4, "101"),
            make_notice(5, "12"),
            make_notice(6, "17"),
            make_notice(7, "22"),
            make_notice(8, "5"),
            make_notice(9, "9, A"),
            make_notice(10, "B, C, S1"),
        ]
        pid._feeds = {"mimoradnosti": ten[:2], "vyluky": ten[2:]}
        en10 = pane.spoken_text({"pid": pid, "reader": Mock(lang="en")})
        cs10 = pane.spoken_text({"pid": pid, "reader": Mock(lang="cs")})
        self.assertIn("Service alerts: 10 notices affecting lines 101, 12, 17, 22, 5, 9 and other lines.", en10)
        # Concise Czech stays capped at the first 3 notices.
        self.assertEqual(cs10, "Pozor: Oznámení 1. Oznámení 2. Oznámení 3.")
        self.assertNotIn("Oznámení 4", cs10)

    def test_f11_partial_feeds_with_and_without_notices_vs_all_clear(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        weather = Mock()
        weather.snapshot.return_value = {"status": "empty", "place": "Praha", "current": None, "fail": 0}

        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = App(self.cfg, mock_pid=False)
            app.reader.set_enabled(False)
            pane = next(p for p in app.panes if p.id == "pid")
            pid_idx = app.panes.index(pane)

            # 1. Partial feed WITHOUT notices (one feed empty, one failed): never reports all-clear.
            app.pid._feeds = {"mimoradnosti": [], "vyluky": None}
            self.assertFalse(app.pid.alerts_complete)
            for lang, expected_speech, expected_ticker in (
                ("en", "Live alerts unavailable", "Partial data"),
                ("cs", "Živé informace o výlukách nejsou k dispozici", "Neúplná data"),
            ):
                self.assertEqual(pane.spoken_text({"pid": app.pid, "reader": Mock(lang=lang)}), expected_speech)
                info, emergencies = ticker_entries(weather, app.pid, lang)
                self.assertEqual(emergencies, [])
                self.assertTrue(any(it["id"] == "feed-status" and expected_ticker in it["text"] for it in info))

            # 2. Partial feed WITH notices (incident present, closures failed): warns partial + keeps notice!
            inc = {"id": "mimoradnosti/inc1", "text": "Nehoda na Andělu", "lines": "9, 12", "kind": "mimoradnosti"}
            app.pid._feeds = {"mimoradnosti": [inc], "vyluky": None}
            self.assertFalse(app.pid.alerts_complete)
            en_partial = pane.spoken_text({"pid": app.pid, "reader": Mock(lang="en")})
            cs_partial = pane.spoken_text({"pid": app.pid, "reader": Mock(lang="cs")})
            self.assertEqual(
                en_partial,
                "Service alerts (partial data): 1 notice affecting lines 12, 9. Details are displayed in Czech.",
            )
            self.assertEqual(cs_partial, "Neúplná data. Pozor: Nehoda na Andělu")

            info_en, em_en = ticker_entries(weather, app.pid, "en")
            self.assertEqual(len(em_en), 1)
            self.assertIn("Nehoda na Andělu", em_en[0]["text"])
            self.assertTrue(any(it["id"] == "feed-status" for it in info_en))

            # Render partial-with-notices and partial-without-notices cleanly across all 4 skins & both langs.
            for feeds in ({"mimoradnosti": [inc], "vyluky": None}, {"mimoradnosti": [], "vyluky": None}):
                app.pid._feeds = feeds
                for skin in theme.SKINS:
                    for lang in ("cs", "en"):
                        app.settings["skin"] = skin
                        app.settings["lang"] = lang
                        app._pane_key = None
                        app.rot.pick(pid_idx)
                        app.draw(screen, datetime(2026, 7, 15, 14, 0, tzinfo=TZ))

    def test_f11_feed_expiry_between_polls_acknowledgement_and_ticker_interleaving(self):
        t0 = 1_780_000_000.0
        inc_rss = _make_rss([
            {"guid": "short", "title": "Krátká nehoda", "start": int(t0 - 60),
             "end": int(t0 + 60), "lines": ["9"]},
            {"guid": "long", "title": "Trvalá nehoda", "start": int(t0 - 120),
             "end": int(t0 + 3600), "lines": ["22"]},
        ])
        vyl_rss = _make_rss([
            {"guid": "plan", "title": "Plánovaná výluka", "start": int(t0 - 300),
             "end": int(t0 + 7200), "lines": ["17"]},
        ])

        pid = PidSource({})
        pane = PidPane("PID")
        weather = Mock()
        weather.snapshot.return_value = {"status": "empty", "place": "Praha", "current": None, "fail": 0}

        now = t0
        with patch("sources.pid.time.time", side_effect=lambda: now), \
             patch("sources.pid.requests.get") as get:
            get.return_value.__enter__.return_value.iter_content.side_effect = [[inc_rss], [vyl_rss]]
            pid._feeds["mimoradnosti"] = pid._fetch_alerts("mimoradnosti")
            pid._feeds["vyluky"] = pid._fetch_alerts("vyluky")

            # At t0: all 3 notices active; ticker interleaves incidents ONLY (closure excluded from emergencies).
            self.assertEqual(len(pid.alerts()), 3)
            self.assertEqual(len(pid.undismissed()), 3)
            info, emergencies = ticker_entries(weather, pid, "cs")
            self.assertEqual(len(emergencies), 2)
            self.assertTrue(all("Plánovaná výluka" not in e["text"] for e in emergencies))
            self.assertFalse(any(it["id"] == "feed-status" for it in info))
            self.assertIn("3 notices affecting lines 17, 22, 9.",
                          pane.spoken_text({"pid": pid, "reader": Mock(lang="en")}))

            # Acknowledgement clears undismissed while keeping alerts visible in PidPane & speech.
            pid.dismiss_all(a["id"] for a in pid.undismissed())
            self.assertEqual(pid.undismissed(), [])
            self.assertEqual(len(pid.alerts()), 3)

            # Between polls (t0 + 61s, NO HTTP fetch): short incident expires automatically!
            now = t0 + 61.0
            active = pid.alerts()
            self.assertEqual(len(active), 2)
            self.assertFalse(any(a["id"] == "mimoradnosti/short" for a in active))
            self.assertIn("2 notices affecting lines 17, 22.",
                          pane.spoken_text({"pid": pid, "reader": Mock(lang="en")}))
            _, emergencies_after = ticker_entries(weather, pid, "cs")
            self.assertEqual(len(emergencies_after), 1)
            self.assertIn("Trvalá nehoda", emergencies_after[0]["text"])

    # -- P02: GTFS load once, 6h checks, expiry, failed refresh, retry, restart & bound --
    def test_p02_gtfs_load_once_six_hour_checks_expiry_failure_retry_restart_and_bound(self):
        with tempfile.TemporaryDirectory() as folder:
            t0 = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
            initial_fetched = t0 - timedelta(days=1)
            routes_path = Path(folder) / "pid_routes.json"
            initial_cache = {
                "fetched": initial_fetched.isoformat(),
                "routes": {"101": {"0": "Depo Hostivař"}, "22": {"0": "Bílá Hora"}},
                "trip_dir": {"t101": "0", "t22": "0"},
            }
            routes_path.write_text(json.dumps(initial_cache), encoding="utf-8")

            now_utc = t0
            parse_count = 0
            real_json_load = json.load

            def counting_json_load(*args, **kwargs):
                nonlocal parse_count
                parse_count += 1
                return real_json_load(*args, **kwargs)

            gtfs_v2 = _make_gtfs_zip(
                [("R101", "101", "3"), ("R22", "22", "0"), ("R135", "135", "3")],
                [
                    ("R101", "t101", "0", "Skalka"),
                    ("R101", "t101b", "0", "Skalka"),
                    ("R22", "t22", "0", "Nádraží Hostivař"),
                    ("R135", "t135", "0", "Chodov"),
                ],
            )

            cfg = {"pid": {"enabled": True, "api_key": "k", "gtfs_refresh_days": 7, "stops": ["Florenc"]}}
            pid = PidSource(cfg, state_dir=folder)

            with patch("sources.pid.datetime") as dt_mock, \
                 patch("sources.pid.json.load", side_effect=counting_json_load), \
                 patch("sources.pid.requests.get") as get:
                dt_mock.now.side_effect = lambda tz=None: now_utc if tz is not None else now_utc.replace(tzinfo=None)

                # 1. Startup + 10 six-hour checks while fresh: parsed ONCE, 0 downloads!
                for step in range(10):
                    now_utc = t0 + timedelta(hours=6 * step)
                    self.assertTrue(pid._check_routes())
                self.assertEqual(parse_count, 1)
                self.assertEqual(get.call_count, 0)
                self.assertEqual(pid.terminal_for({"line": "101", "trip_id": "t101"}), "Depo Hostivař")

                # 2. Advance past 7-day expiry: network failure, oversize stream, and bad ZIP all fail safely
                #    while preserving last usable mapping in memory AND on disk with 0 extra JSON parses.
                now_utc = initial_fetched + timedelta(days=7, hours=1)

                # 2a. Network error.
                get.side_effect = pid_mod.requests.RequestException("offline")
                self.assertFalse(pid._check_routes())
                self.assertEqual(parse_count, 1)
                self.assertEqual(pid.terminal_for({"line": "101", "trip_id": "t101"}), "Depo Hostivař")

                # 2b. Download bound preserved (GTFS_MAX_BYTES).
                oversize_resp = Mock()
                oversize_resp.__enter__ = Mock(return_value=oversize_resp)
                oversize_resp.__exit__ = Mock(return_value=False)
                oversize_resp.iter_content.return_value = [b"x" * 2048]
                get.side_effect = None
                get.return_value = oversize_resp
                with patch.object(pid_mod, "GTFS_MAX_BYTES", 1024):
                    self.assertFalse(pid._check_routes())
                self.assertEqual(pid.terminal_for({"line": "101", "trip_id": "t101"}), "Depo Hostivař")

                # 2c. Corrupt ZIP.
                bad_zip_resp = Mock()
                bad_zip_resp.__enter__ = Mock(return_value=bad_zip_resp)
                bad_zip_resp.__exit__ = Mock(return_value=False)
                bad_zip_resp.iter_content.return_value = [b"not-a-zip"]
                get.return_value = bad_zip_resp
                self.assertFalse(pid._check_routes())
                self.assertEqual(pid.terminal_for({"line": "101", "trip_id": "t101"}), "Depo Hostivař")
                self.assertEqual(json.loads(routes_path.read_text(encoding="utf-8"))["routes"]["101"]["0"],
                                 "Depo Hostivař")

                # 3. Retry 6 hours later succeeds: mapping updated, all routes preserved (no pruning),
                #    subsequent 6-hour checks do 0 downloads and 0 JSON parses.
                now_utc += timedelta(hours=6)
                good_resp = Mock()
                good_resp.__enter__ = Mock(return_value=good_resp)
                good_resp.__exit__ = Mock(return_value=False)
                good_resp.iter_content.return_value = [gtfs_v2]
                get.return_value = good_resp
                self.assertTrue(pid._check_routes())
                self.assertEqual(pid.terminal_for({"line": "101", "trip_id": "t101"}), "Skalka")
                self.assertEqual(pid.terminal_for({"line": "22", "trip_id": "t22"}), "Nádraží Hostivař")
                self.assertEqual(pid.terminal_for({"line": "135", "trip_id": "t135"}), "Chodov")

                downloads_after_success = get.call_count
                for step in range(1, 5):
                    now_utc += timedelta(hours=6)
                    self.assertTrue(pid._check_routes())
                self.assertEqual(get.call_count, downloads_after_success)
                self.assertEqual(parse_count, 1)

                # 4. Restart loads refreshed cache ONCE and serves updated mapping with 0 downloads.
                parse_count = 0
                pid2 = PidSource(cfg, state_dir=folder)
                for step in range(4):
                    now_utc += timedelta(hours=6)
                    self.assertTrue(pid2._check_routes())
                self.assertEqual(parse_count, 1)
                self.assertEqual(get.call_count, downloads_after_success)
                self.assertEqual(pid2.terminal_for({"line": "101", "trip_id": "t101"}), "Skalka")
                self.assertEqual(pid2.terminal_for({"line": "135", "trip_id": "t135"}), "Chodov")

                # 5. Legacy naive timestamp in pid_routes.json also loads once without spurious download.
                naive_local = (now_utc - timedelta(days=1)).astimezone(TZ).replace(tzinfo=None)
                routes_path.write_text(json.dumps({
                    "fetched": naive_local.isoformat(),
                    "routes": {"101": {"0": "Skalka"}},
                    "trip_dir": {"t101": "0"},
                }), encoding="utf-8")
                parse_count = 0
                pid3 = PidSource(cfg, state_dir=folder)
                for step in range(3):
                    now_utc += timedelta(hours=6)
                    self.assertTrue(pid3._check_routes())
                self.assertEqual(parse_count, 1)
                self.assertEqual(get.call_count, downloads_after_success)

    # -- PID-01: upcoming notices retained & filtered on read without refetch --
    def test_pid01_upcoming_notices_retained_and_filtered_before_during_after_without_refetch(self):
        inc_rss = _make_rss([
            {"guid": "up-inc", "title": "Krátká mimořádnost", "start": 110, "end": 115, "lines": ["22"]},
        ])
        vyl_rss = _make_rss([
            {"guid": "up-vyl", "title": "Krátká výluka", "start": 110, "end": 115, "lines": ["101"]},
        ])
        pid = PidSource({})
        pane = PidPane("PID")
        weather = Mock()
        weather.snapshot.return_value = {"status": "empty", "place": "Praha", "current": None, "fail": 0}

        now = 100.0
        with patch("sources.pid.time.time", side_effect=lambda: now), \
             patch("sources.pid.requests.get") as get:
            get.return_value.__enter__.return_value.iter_content.side_effect = [[inc_rss], [vyl_rss]]
            pid._feeds["mimoradnosti"] = pid._fetch_alerts("mimoradnosti")
            pid._feeds["vyluky"] = pid._fetch_alerts("vyluky")
            self.assertEqual(get.call_count, 2)

            # Before start (t=105, no refetch): inactive everywhere.
            now = 105.0
            rows, complete = pid.alerts_snapshot()
            self.assertTrue(complete)
            self.assertEqual(rows, [])
            self.assertEqual(pid.undismissed(), [])
            self.assertEqual(pane.spoken_text({"pid": pid, "reader": Mock(lang="en")}),
                             "No disruptions or emergencies")
            _, em_before = ticker_entries(weather, pid, "en")
            self.assertEqual(em_before, [])

            # During window (t=112, no refetch): both active; incident in ticker, closure in PidPane only.
            now = 112.0
            rows, complete = pid.alerts_snapshot()
            self.assertTrue(complete)
            self.assertEqual(len(rows), 2)
            self.assertEqual(len(pid.undismissed()), 2)
            en_during = pane.spoken_text({"pid": pid, "reader": Mock(lang="en")})
            self.assertIn("2 notices affecting lines 101, 22.", en_during)
            _, em_during = ticker_entries(weather, pid, "cs")
            self.assertEqual(len(em_during), 1)
            self.assertIn("Krátká mimořádnost", em_during[0]["text"])

            # Acknowledgement during window hides from undismissed while keeping visible/spoken.
            pid.dismiss_all(a["id"] for a in pid.undismissed())
            self.assertEqual(pid.undismissed(), [])
            self.assertEqual(len(pid.alerts()), 2)

            # After end (t=116, no refetch): expired automatically everywhere.
            now = 116.0
            rows, complete = pid.alerts_snapshot()
            self.assertTrue(complete)
            self.assertEqual(rows, [])
            self.assertEqual(pid.undismissed(), [])
            self.assertEqual(pane.spoken_text({"pid": pid, "reader": Mock(lang="en")}),
                             "No disruptions or emergencies")
            _, em_after = ticker_entries(weather, pid, "cs")
            self.assertEqual(em_after, [])
            self.assertEqual(get.call_count, 2)

    # -- PID-02: malformed/out-of-range alert dates signal incomplete & recover --
    def test_pid02_malformed_and_out_of_range_alert_dates_signal_incomplete_and_recover(self):
        pid = PidSource({})
        pane = PidPane("PID")
        weather = Mock()
        weather.snapshot.return_value = {"status": "empty", "place": "Praha", "current": None, "fail": 0}
        now = 1_780_000_000.0

        with patch("sources.pid.time.time", side_effect=lambda: now), \
             patch("sources.pid.requests.get") as get:
            pid._feeds["mimoradnosti"] = []
            pid._feed_incomplete["mimoradnosti"] = False

            # 1. Malformed dateFrom alone -> skipped, incomplete coverage, never all-clear.
            bad_from = _make_rss([{"guid": "b1", "title": "Bad from", "start": "not-a-date", "end": 0}])
            get.return_value.__enter__.return_value.iter_content.return_value = [bad_from]
            pid._feeds["vyluky"] = pid._fetch_alerts("vyluky")
            rows, complete = pid.alerts_snapshot()
            self.assertEqual(rows, [])
            self.assertFalse(complete)
            self.assertEqual(pane.spoken_text({"pid": pid, "reader": Mock(lang="en")}),
                             "Live alerts unavailable")
            info, _ = ticker_entries(weather, pid, "en")
            self.assertTrue(any(it["id"] == "feed-status" for it in info))

            # 2. Malformed dateTo alongside valid peer -> peer preserved, bad skipped, still incomplete.
            bad_to_with_peer = _make_rss([
                {"guid": "b2", "title": "Bad to", "start": int(now - 10), "end": "bad", "lines": ["9"]},
                {"guid": "ok1", "title": "Valid peer", "start": 0, "end": 0, "lines": ["22"]},
            ])
            get.return_value.__enter__.return_value.iter_content.return_value = [bad_to_with_peer]
            pid._feeds["vyluky"] = pid._fetch_alerts("vyluky")
            rows, complete = pid.alerts_snapshot()
            self.assertEqual([r["id"] for r in rows], ["vyluky/ok1"])
            self.assertFalse(complete)
            self.assertIn("Service alerts (partial data): 1 notice affecting lines 22.",
                          pane.spoken_text({"pid": pid, "reader": Mock(lang="en")}))

            # 3. Unrepresentable negative start, huge overflow end, and inverted range -> all rejected, incomplete.
            extreme = _make_rss([
                {"guid": "neg", "title": "Neg start", "start": -999999999999999, "end": 0},
                {"guid": "big", "title": "Big end", "start": 0, "end": 99999999999999999999},
                {"guid": "inv", "title": "Inverted", "start": int(now + 100), "end": int(now + 50)},
            ])
            get.return_value.__enter__.return_value.iter_content.return_value = [extreme]
            pid._feeds["vyluky"] = pid._fetch_alerts("vyluky")
            rows, complete = pid.alerts_snapshot()
            self.assertEqual(rows, [])
            self.assertFalse(complete)

            # 4. Missing/empty/zero tags are valid open-ended notices and clear incomplete flag.
            open_ended = (
                b"<rss><channel>"
                b"<item><guid>open</guid><title>Open</title><dateFrom></dateFrom><dateTo>0</dateTo>"
                b"<lines><line>5</line></lines></item>"
                b"</channel></rss>"
            )
            get.return_value.__enter__.return_value.iter_content.return_value = [open_ended]
            pid._feeds["vyluky"] = pid._fetch_alerts("vyluky")
            rows, complete = pid.alerts_snapshot()
            self.assertTrue(complete)
            self.assertEqual([r["id"] for r in rows], ["vyluky/open"])

            # 5. Subsequent valid empty refresh restores all-clear with complete=True.
            empty_rss = _make_rss([])
            get.return_value.__enter__.return_value.iter_content.return_value = [empty_rss]
            pid._feeds["vyluky"] = pid._fetch_alerts("vyluky")
            rows, complete = pid.alerts_snapshot()
            self.assertTrue(complete)
            self.assertEqual(rows, [])
            self.assertEqual(pane.spoken_text({"pid": pid, "reader": Mock(lang="en")}),
                             "No disruptions or emergencies")

    # -- PID-03: atomic (alerts, complete) sampling prevents TOCTOU races --
    def test_pid03_atomic_alerts_snapshot_prevents_recovery_and_failure_toctou(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        closure = {"id": "vyluky/c1", "text": "Výluka 101", "lines": "101", "kind": "vyluky"}
        weather = Mock()
        weather.snapshot.return_value = {"status": "empty", "place": "Praha", "current": None, "fail": 0}

        # 1. Recovery race: starts partial/empty, recovers with closure immediately after snapshot read.
        pid = PidSource({})
        pid._feeds = {"mimoradnosti": [], "vyluky": None}
        pane = PidPane("PID")
        snap_calls = 0
        orig_snapshot = pid.alerts_snapshot

        def race_recover():
            nonlocal snap_calls
            snap_calls += 1
            result = orig_snapshot()
            with pid._lock:
                pid._feeds["vyluky"] = [closure]
            return result

        with patch.object(pid, "alerts_snapshot", side_effect=race_recover):
            en = pane.spoken_text({"pid": pid, "reader": Mock(lang="en")})
            self.assertEqual(snap_calls, 1)
            self.assertEqual(en, "Live alerts unavailable")

            # Reset to partial/empty and verify render() and ticker.entries() each sample once.
            pid._feeds = {"mimoradnosti": [], "vyluky": None}
            snap_calls = 0
            pane.render(screen, pygame.Rect(0, 80, 800, 360),
                        {"pid": pid, "settings": {"lang": "en"}, "reader": Mock(enabled=False, lang="en")})
            self.assertEqual(snap_calls, 1)

            pid._feeds = {"mimoradnosti": [], "vyluky": None}
            snap_calls = 0
            info, em = ticker_entries(weather, pid, "en")
            self.assertEqual(snap_calls, 1)
            self.assertEqual(em, [])
            self.assertTrue(any(it["id"] == "feed-status" for it in info))

        # 2. Failure race: starts complete with 1 closure, fails to None immediately after snapshot read.
        pid._feeds = {"mimoradnosti": [], "vyluky": [closure]}
        snap_calls = 0

        def race_fail():
            nonlocal snap_calls
            snap_calls += 1
            result = orig_snapshot()
            with pid._lock:
                pid._feeds["vyluky"] = None
            return result

        with patch.object(pid, "alerts_snapshot", side_effect=race_fail):
            en = pane.spoken_text({"pid": pid, "reader": Mock(lang="en")})
            self.assertEqual(snap_calls, 1)
            self.assertEqual(en, "Service alerts: 1 notice affecting lines 101. Details are displayed in Czech.")

            pid._feeds = {"mimoradnosti": [], "vyluky": [closure]}
            snap_calls = 0
            info, _ = ticker_entries(weather, pid, "en")
            self.assertEqual(snap_calls, 1)
            self.assertFalse(any(it["id"] == "feed-status" for it in info))

    # -- PID-04: GTFS nested validation, blank trip IDs, preservation & recovery --
    def test_pid04_gtfs_validates_nested_shapes_blank_ids_preserves_good_data_and_recovers(self):
        t0 = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
        cfg = {"pid": {"enabled": True, "api_key": "k", "gtfs_refresh_days": 7, "stops": ["Florenc"]}}

        # 1. Corrupt persisted caches are rejected and never cause terminal_for() AttributeError.
        corrupt_payloads = [
            {"fetched": t0.isoformat(), "routes": {"101": None}, "trip_dir": {"tid": "0"}},
            {"fetched": t0.isoformat(), "routes": {"101": {"0": "Skalka"}}, "trip_dir": {}},
            {"fetched": t0.isoformat(), "routes": {"101": {"0": ""}}, "trip_dir": {"tid": "0"}},
            {"fetched": t0.isoformat(), "routes": {"101": {"0": "Skalka"}}, "trip_dir": {"": "0"}},
        ]
        for idx, bad in enumerate(corrupt_payloads):
            with self.subTest(corrupt_case=idx), tempfile.TemporaryDirectory() as folder:
                (Path(folder) / "pid_routes.json").write_text(json.dumps(bad), encoding="utf-8")
                pid = PidSource(cfg, state_dir=folder)
                self.assertFalse(pid._load_routes())
                self.assertIsNone(pid.terminal_for({"line": "101", "trip_id": "tid"}))

        # Defense-in-depth: direct malformed in-memory _routes never raises AttributeError.
        pid_mem = PidSource(cfg)
        pid_mem._routes = {"101": None}
        pid_mem._trip_dir = {"tid": "0"}
        self.assertIsNone(pid_mem.terminal_for({"line": "101", "trip_id": "tid"}))

        # 2. Blank trip_id ZIP during expired refresh is rejected; working mapping survives in memory & on restart.
        with tempfile.TemporaryDirectory() as folder:
            routes_path = Path(folder) / "pid_routes.json"
            routes_path.write_text(json.dumps({
                "fetched": (t0 - timedelta(days=8)).isoformat(),
                "routes": {"101": {"0": "Depo Hostivař"}, "22": {"0": "Bílá Hora"}},
                "trip_dir": {"t101": "0", "t22": "0"},
            }), encoding="utf-8")

            blank_trip_zip = _make_gtfs_zip(
                [("r", "101", "3")],
                [("r", "", "0", "NoTrip")],
            )
            valid_recovery_zip = _make_gtfs_zip(
                [("r101", "101", "3"), ("r22", "22", "0"), ("r135", "135", "3")],
                [
                    ("r101", "", "0", "IgnoredBlankId"),
                    ("r101", "t101", "0", "Skalka"),
                    ("r22", "t22", "0", "Nádraží Hostivař"),
                    ("r135", "t135", "0", "Chodov"),
                ],
            )

            now_utc = t0
            pid = PidSource(cfg, state_dir=folder)
            with patch("sources.pid.datetime") as dt_mock, \
                 patch("sources.pid.requests.get") as get:
                dt_mock.now.side_effect = lambda tz=None: now_utc if tz is not None else now_utc.replace(tzinfo=None)

                bad_resp = Mock()
                bad_resp.__enter__ = Mock(return_value=bad_resp)
                bad_resp.__exit__ = Mock(return_value=False)
                bad_resp.iter_content.return_value = [blank_trip_zip]
                get.return_value = bad_resp

                # Expired refresh with blank-ID ZIP fails and preserves existing working terminals.
                self.assertFalse(pid._check_routes())
                self.assertEqual(pid.terminal_for({"line": "101", "trip_id": "t101"}), "Depo Hostivař")
                self.assertEqual(pid.terminal_for({"line": "22", "trip_id": "t22"}), "Bílá Hora")

                # Restarting from disk still has the original working mapping intact.
                pid_restart_bad = PidSource(cfg, state_dir=folder)
                pid_restart_bad._load_routes()
                self.assertEqual(pid_restart_bad.terminal_for({"line": "101", "trip_id": "t101"}), "Depo Hostivař")

                # Subsequent valid recovery updates all routes without pruning valid ones, and survives restart.
                good_resp = Mock()
                good_resp.__enter__ = Mock(return_value=good_resp)
                good_resp.__exit__ = Mock(return_value=False)
                good_resp.iter_content.return_value = [valid_recovery_zip]
                get.return_value = good_resp

                self.assertTrue(pid._check_routes())
                self.assertEqual(pid.terminal_for({"line": "101", "trip_id": "t101"}), "Skalka")
                self.assertEqual(pid.terminal_for({"line": "22", "trip_id": "t22"}), "Nádraží Hostivař")
                self.assertEqual(pid.terminal_for({"line": "135", "trip_id": "t135"}), "Chodov")
                self.assertIsNone(pid.terminal_for({"line": "101", "trip_id": ""}))

                downloads = get.call_count
                pid_restart_good = PidSource(cfg, state_dir=folder)
                self.assertTrue(pid_restart_good._check_routes())
                self.assertEqual(get.call_count, downloads)
                self.assertEqual(pid_restart_good.terminal_for({"line": "101", "trip_id": "t101"}), "Skalka")
                self.assertEqual(pid_restart_good.terminal_for({"line": "135", "trip_id": "t135"}), "Chodov")

    # -- PID-05: missing guid/link or blank title marks incomplete via loop --
    def test_pid05_missing_guid_or_blank_title_marks_incomplete_preserves_peers_and_recovers_via_loop(self):
        empty_xml = b"<rss><channel></channel></rss>"
        cycles = [
            # Cycle 1: title without guid or link.
            (empty_xml, b"<rss><channel><item><title>Active closure</title></item></channel></rss>"),
            # Cycle 2: guid with blank title.
            (empty_xml, b"<rss><channel><item><guid>g1</guid><title>   </title></item></channel></rss>"),
            # Cycle 3: invalid item + valid peer using <link> fallback (even with blank <guid>).
            (empty_xml, (
                b"<rss><channel>"
                b"<item><title>Missing id</title></item>"
                b"<item><guid>  </guid><link>https://pid.cz/ok</link>"
                b"<title>Valid link peer</title><lines><line>22</line></lines></item>"
                b"</channel></rss>"
            )),
            # Cycle 4: valid <link> fallback item alone -> complete=True.
            (empty_xml, (
                b"<rss><channel>"
                b"<item><link>https://pid.cz/ok</link>"
                b"<title>Valid link peer</title><lines><line>22</line></lines></item>"
                b"</channel></rss>"
            )),
            # Cycle 5: truly empty feeds -> complete=True, all-clear.
            (empty_xml, empty_xml),
        ]

        pid = PidSource({})
        pane = PidPane("PID")
        observed = []
        cycle_idx = 0

        def fake_get(url, **kwargs):
            inc_xml, vyl_xml = cycles[cycle_idx]
            xml = inc_xml if "mimoradnosti" in url else vyl_xml
            resp = Mock()
            resp.__enter__ = Mock(return_value=resp)
            resp.__exit__ = Mock(return_value=False)
            resp.iter_content.return_value = [xml]
            return resp

        def fake_wait(_timeout):
            nonlocal cycle_idx
            rows, complete = pid.alerts_snapshot()
            speech = pane.spoken_text({"pid": pid, "reader": Mock(lang="en")})
            observed.append(([r["id"] for r in rows], complete, speech))
            cycle_idx += 1

        pid._stop_ev = Mock()
        pid._stop_ev.is_set.side_effect = lambda: cycle_idx >= len(cycles)
        pid._stop_ev.wait.side_effect = fake_wait

        with patch("sources.pid.requests.get", side_effect=fake_get):
            pid._alerts_loop()

        self.assertEqual(len(observed), 5)
        # Cycles 1 & 2: invalid item -> empty, incomplete, never all-clear.
        self.assertEqual(observed[0], ([], False, "Live alerts unavailable"))
        self.assertEqual(observed[1], ([], False, "Live alerts unavailable"))
        # Cycle 3: valid <link> fallback peer preserved, incomplete signaled.
        self.assertEqual(observed[2][0], ["vyluky/https://pid.cz/ok"])
        self.assertFalse(observed[2][1])
        self.assertIn("Service alerts (partial data): 1 notice affecting lines 22.", observed[2][2])
        # Cycle 4: clean <link> fallback item alone -> complete=True.
        self.assertEqual(observed[3][0], ["vyluky/https://pid.cz/ok"])
        self.assertTrue(observed[3][1])
        self.assertIn("Service alerts: 1 notice affecting lines 22.", observed[3][2])
        # Cycle 5: truly empty poll -> complete=True, all-clear.
        self.assertEqual(observed[4], ([], True, "No disruptions or emergencies"))

    # -- PID-06: unknown XML encoding handled cleanly; worker keeps polling --
    def test_pid06_unknown_xml_encoding_survives_alerts_loop_preserves_healthy_feed_and_recovers(self):
        inc_xml = _make_rss([{"guid": "i1", "title": "Nehoda 9", "lines": ["9"]}])
        vyl_ok1 = _make_rss([{"guid": "v1", "title": "Výluka 22", "lines": ["22"]}])
        vyl_bad_charset = b'<?xml version="1.0" encoding="no-such-charset"?><rss><channel/></rss>'
        vyl_ok2 = _make_rss([{"guid": "v2", "title": "Výluka 17", "lines": ["17"]}])

        cycles = [
            (inc_xml, vyl_ok1),
            (inc_xml, vyl_bad_charset),
            (inc_xml, vyl_ok2),
        ]

        pid = PidSource({})
        pane = PidPane("PID")
        observed = []
        cycle_idx = 0

        def fake_get(url, **kwargs):
            m_xml, v_xml = cycles[cycle_idx]
            xml = m_xml if "mimoradnosti" in url else v_xml
            resp = Mock()
            resp.__enter__ = Mock(return_value=resp)
            resp.__exit__ = Mock(return_value=False)
            resp.iter_content.return_value = [xml]
            return resp

        def fake_wait(_timeout):
            nonlocal cycle_idx
            rows, complete = pid.alerts_snapshot()
            speech = pane.spoken_text({"pid": pid, "reader": Mock(lang="en")})
            observed.append(([r["id"] for r in rows], complete, speech))
            cycle_idx += 1

        pid._stop_ev = Mock()
        pid._stop_ev.is_set.side_effect = lambda: cycle_idx >= len(cycles)
        pid._stop_ev.wait.side_effect = fake_wait

        with patch("sources.pid.requests.get", side_effect=fake_get):
            pid._alerts_loop()

        self.assertEqual(len(observed), 3)
        # Cycle 1: both feeds healthy & complete.
        self.assertEqual(observed[0][0], ["mimoradnosti/i1", "vyluky/v1"])
        self.assertTrue(observed[0][1])
        # Cycle 2: unknown charset marks vyluky unavailable without killing loop; healthy mimoradnosti preserved.
        self.assertEqual(observed[1][0], ["mimoradnosti/i1"])
        self.assertFalse(observed[1][1])
        self.assertIn("Service alerts (partial data): 1 notice affecting lines 9.", observed[1][2])
        # Cycle 3: same worker recovers cleanly on next valid poll.
        self.assertEqual(observed[2][0], ["mimoradnosti/i1", "vyluky/v2"])
        self.assertTrue(observed[2][1])
        self.assertIn("Service alerts: 2 notices affecting lines 17, 9.", observed[2][2])

    # -- PID-07: unhashable trip.id retains departure and renders cleanly in Original --
    def test_pid07_unhashable_trip_id_retains_departure_and_renders_original_without_typeerror(self):
        pygame.init()
        screen = pygame.display.set_mode((800, 480))
        cfg = json.loads(json.dumps(self.cfg))
        cfg["pid"] = {
            "enabled": True,
            "api_key": "k",
            "stops": [{"name": "Florenc", "types": [3], "default": True}],
        }

        payload = {
            "departures": [
                {
                    "route": {"type": 3, "short_name": "101"},
                    "trip": {"id": ["tid"], "headsign": "Skalka"},
                    "departure_timestamp": {"minutes": 3},
                },
                {
                    "route": {"type": 3, "short_name": "101"},
                    "trip": {"id": {"nested": "tid"}, "headsign": "Viktoria Žižkov"},
                    "departure_timestamp": {"minutes": 5},
                },
                {
                    "route": {"type": 3, "short_name": "101"},
                    "trip": {"id": "t101", "headsign": "Skalka"},
                    "departure_timestamp": {"minutes": 8},
                },
            ]
        }

        with tempfile.TemporaryDirectory() as folder, patch("app.main.ROOT", folder):
            app = App(cfg, mock_pid=False)
            app.reader.set_enabled(False)
            app.pid._feeds = {"mimoradnosti": [], "vyluky": []}
            app.pid._routes = {"101": {"0": "Depo Hostivař"}}
            app.pid._trip_dir = {"t101": "0"}

            with patch("sources.pid.requests.get") as get:
                get.return_value.json.return_value = payload
                app.pid._fetch(0)

            deps = app.pid.snapshot(0)[0]["departures"]
            self.assertEqual([d["headsign"] for d in deps], ["Skalka", "Viktoria Žižkov", "Skalka"])
            self.assertEqual([d["trip_id"] for d in deps], [None, None, "t101"])
            self.assertEqual([app.pid.terminal_for(d) for d in deps], [None, None, "Depo Hostivař"])

            # Direct defense-in-depth: unhashable list/dict trip_id passed straight to terminal_for() or rendered.
            self.assertIsNone(app.pid.terminal_for({"line": "101", "trip_id": ["tid"]}))
            self.assertIsNone(app.pid.terminal_for({"line": "101", "trip_id": {"k": "v"}}))
            app.pid._data[0]["departures"][0]["trip_id"] = ["tid"]
            app.pid._data[0]["departures"][1]["trip_id"] = {"k": "v"}

            dep_idx = next(i for i, p in enumerate(app.panes) if p.id == "departures")
            app.settings["skin"] = "original"
            app.settings["lang"] = "en"
            app._pane_key = None
            app.rot.pick(dep_idx)

            rendered_texts = []
            orig_render = pygame.font.Font.render

            class CapturingFont:
                def __init__(self, f):
                    self._f = f

                def render(self, text, *args, **kwargs):
                    rendered_texts.append(str(text))
                    return orig_render(self._f, text, *args, **kwargs)

                def __getattr__(self, name):
                    return getattr(self._f, name)

            orig_get_font = ui.get_font
            with patch.object(ui, "get_font", side_effect=lambda *a, **kw: CapturingFont(orig_get_font(*a, **kw))):
                app.draw(screen, datetime(2026, 7, 15, 14, 0, tzinfo=TZ))

            self.assertTrue(any("Skalka" in s for s in rendered_texts))
            self.assertTrue(any("Viktoria Žižkov" in s for s in rendered_texts))
            # Supplementary usual terminal rendered ONLY once (for the valid "t101" row).
            usual_hits = [s for s in rendered_texts if "usually Depo Hostivař" in s]
            self.assertEqual(len(usual_hits), 1)


if __name__ == "__main__":
    unittest.main()
