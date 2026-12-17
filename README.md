# pi-clock

A touchscreen clock for a Raspberry Pi and a 5-inch, 800×480 display. Check the weather, see where the next tram is going, and find out whether there’s a disruption before you leave. Switch between Czech and English, or tap the clock to hear a summary when speech is enabled and a voice is installed.

![Large View showing the time, current weather and four forecast periods](docs/screenshots/large-en-weather.png)

[Try the demo](#try-it-offline) · [Install on a Pi](#install-on-a-raspberry-pi) · [Configure](docs/configuration.md) · [Set up speech](docs/speech.md)

## Four layouts

Choose a theme in Settings. Original puts more detail on screen. Clear Dark uses bold rows, Daylight uses a light background, and Large View puts the clock in a separate column. These screenshots show the same departures in each layout.

| Original | Clear Dark |
| --- | --- |
| ![Original departure board](docs/screenshots/original-en-departures.png) | ![Clear Dark departure board](docs/screenshots/clear-en-departures.png) |
| **Daylight** | **Large View** |
| ![Daylight departure board](docs/screenshots/daylight-en-departures.png) | ![Large View departure board](docs/screenshots/large-en-departures.png) |

The display cycles through panes. Tap a tab to pause rotation, then leave it idle to resume. A ticker shows weather, upcoming departures and incidents. New Prague Integrated Transport (PID) alerts can interrupt rotation.

| Czech disruptions | Service checks |
| --- | --- |
| ![Czech PID alerts](docs/screenshots/clear-cs-pid.png) | ![Health of example services](docs/screenshots/daylight-en-health.png) |
| **Czech forecast** | **Settings** |
| ![Czech weather](docs/screenshots/original-cs-weather.png) | ![Theme, language and sound settings](docs/screenshots/large-en-settings.png) |

All [40 screenshots](docs/screenshots/) come from the app’s offline demo. The stops, times, alerts and service results are illustrations.

## Try it offline

From a downloaded or cloned copy on a Linux desktop, use Python 3.11 or newer with a working display. The first dependency install needs internet access.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m app.main --demo
```

The demo is silent, skips network requests and uses temporary settings. To render every screen without a display, run

```sh
SDL_VIDEODRIVER=dummy SDL_AUDIODRIVER=dummy python -m app.main --demo --screenshot /tmp/pi-clock-demo
```

Keep `--demo` when sharing screenshots. Without it, the app may display your actual location, stops and service names.

## Install on a Raspberry Pi

Start with Raspberry Pi OS, a connected touchscreen and a regular user account. For a dedicated display, use console boot so the desktop leaves the display free. The [installation guide](docs/installation.md) covers dependencies, service startup, updates and rollback.

Copy the HTTPS clone URL from GitHub’s **Code** menu. On the Pi, run the following in Bash from a directory where you want to keep the source.

```bash
read -rp 'Repository URL? ' repo
git clone -- "$repo" pi-clock-source
cd pi-clock-source
bash install.sh
```

The default installation keeps device data under `~/.local/share/pi-clock/shared/`. Edit `config.json` there and restart the service if enabled. Keep the public example unchanged.

- **Weather** uses Open-Meteo. Set your location and time zone.
- **Prague departures** start disabled. Add a Golemio key, select stops and enable departures in your [private configuration](docs/configuration.md). PID alerts use separate public feeds.
- **Service checks** make HTTP requests to the URLs you choose. Set `health.services` to `[]` to skip them.
- **Speech** uses local Piper synthesis. [Install Amy for English or supply Kasandra for Czech](docs/speech.md). The repository includes no voice models.

For updates, return to the source directory and run

```sh
git pull --ff-only
bash update.sh
```

To switch back to the previous installed release, use `bash update.sh --rollback`. See [troubleshooting](docs/troubleshooting.md) for display, transit and audio checks.

## Project notes

[Contributing](CONTRIBUTING.md) · [Privacy and security](SECURITY.md) · [Pi 3 speech benchmarks](docs/benchmarks.md) · [Changelog](CHANGELOG.md)

Original code is available under the [MIT license](LICENSE). See [third-party notices](THIRD_PARTY_NOTICES.md) for fonts, name days, live data providers and optional speech components.
