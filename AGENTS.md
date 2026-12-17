# AGENTS.md

Guidance for contributors and automated coding agents working on `pi-clock`.

## Project Overview

`pi-clock` is an 800×480 touchscreen kiosk application for Raspberry Pi written in Python and Pygame:
- **Panes**: Weather (Open-Meteo), PID Alerts (Prague Integrated Transport RSS feeds), Departures (Golemio API + PID GTFS usual-terminal estimates), Service Health (HTTP checks), and Settings.
- **Themes & Languages**: Four appearances (`original`, `clear`, `daylight`, `large`) and bilingual UI (`cs`, `en`).
- **Speech**: Tap-to-read summaries synthesized via Piper TTS (`tts/reader.py`) with a single-worker queue and bounded WAV cache.

## Repository Layout

- `app/`: Main kiosk loop (`main.py`), panes (`panes.py`), themes (`theme.py`), localization (`i18n.py`), settings persistence (`settings.py`), information ticker (`ticker.py`), drawing helpers (`ui.py`), and screen renderers (`screens/`).
- `sources/`: Background pollers and parsers (`weather.py`, `pid.py`, `health.py`, `namedays.py`).
- `tts/`: Piper TTS worker/cache (`reader.py`) and bilingual spoken summary builders (`texts.py`).
- `assets/`: Bundled fonts, font licenses, and offline Czech name-days data.
- `deploy/`: Systemd unit, device installer, TTS setup script, and allowlist rsync push script.
- `tests/`: Headless unit tests (`SDL_VIDEODRIVER=dummy`, `SDL_AUDIODRIVER=dummy`).

## Privacy & Repository Hygiene

- **Never commit** `config.json`, config variants, API keys, credentials, `.env` files, `state/`, `vendor/`, generated audio/screenshots, or private local notes.
- Keep `config.example.json` strictly generic and public (`pid.enabled: false`, blank `api_key`, public central Prague example stops, `example.com` health check only).
- Do not add personal addresses, local network hosts/IPs, machine-specific paths, or real credentials to code, tests, scripts, or documentation.
- Curated documentation images belong only under `docs/screenshots/`.

## Development & Verification

- Run the full headless test suite from the repository root:
  ```bash
  python3 -m unittest discover -s tests
  ```
- Render offline demo verification frames into a temporary directory outside the repository (always include `--demo` so device-local configuration is not rendered):
  ```bash
  python3 -m app.main --demo --screenshot /tmp/pi-clock-shots
  ```
- Keep UI changes readable and non-overlapping at `800×480` across both languages (`cs`, `en`) and all four appearances (`original`, `clear`, `daylight`, `large`).
- Respect Raspberry Pi 3 (1 GB RAM, 32-bit ARM compatible) resource limits: keep caches bounded, allow at most one Piper subprocess at a time, and avoid dependencies unavailable via Debian `armhf` packages or standard wheels.

## Deployment Safety

- `deploy/push.sh` performs source transfer only: it pushes tracked, non-symlink regular files from the explicit runtime allowlist (`app`, `sources`, `tts`, `assets`, `deploy`, `install.sh`, `update.sh`, `requirements.txt`, `config.example.json`) to `<target>:pi-clock-source/` via `git ls-files` and `rsync --from0 --files-from=-`, leaving any legacy `~/pi-clock` installation untouched.
- Follow `deploy/push.sh` with the installer or updater on the target device to apply dependency changes and restart the service.
- Never add `--delete` to `deploy/push.sh` or overwrite device-local `config.json`, `state/`, `vendor/`, or `.venv/` on a target device.
