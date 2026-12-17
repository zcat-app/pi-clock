"""Service health checker: red/green dots for local + remote services."""
import threading
from datetime import datetime

import requests


def _close_redirect(response, **kwargs):
    # Requests otherwise consumes the redirect body before following Location.
    if response.is_redirect:
        response.close()


class HealthSource:
    def __init__(self, cfg):
        h = cfg.get("health", {})
        self.services = h.get("services", [])
        self.poll = max(15, h.get("poll_seconds", 60))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._statuses = {s["name"]: {"ok": None} for s in self.services}

    def start(self):
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        self._stop.wait(1)
        while not self._stop.is_set():
            for svc in self.services:
                if self._stop.is_set():
                    break
                self._check(svc)
            self._stop.wait(self.poll)

    def _check(self, svc):
        local = svc.get("local", False)
        expect = svc.get("expect_status")
        try:
            with requests.get(svc["url"], timeout=3 if local else 8, stream=True,
                              hooks={"response": _close_redirect}) as response:
                status = response.status_code
                ok = status == expect if expect is not None else 200 <= status < 400
        except requests.RequestException:
            ok, status = False, None
        with self._lock:
            self._statuses[svc["name"]] = {
                "ok": ok, "status": status,
                "local": local, "url": svc["url"],
                "checked_at": datetime.now(),
            }

    def snapshot(self):
        with self._lock:
            return [dict(v, name=k) for k, v in self._statuses.items()]
