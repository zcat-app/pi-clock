# Configuration and data flow

For a development checkout, copy the [example](../config.example.json) to a local config.json only if none exists. The app falls back to the example by default. Pass `--config PATH` to select a different JSON file. For a service installation, edit the private configuration created by the [installer](installation.md). Restart after changes.

| Section | What to set |
| --- | --- |
| location | Display name, decimal latitude and longitude, and an IANA timezone such as Europe/Prague. |
| weather | Poll interval in minutes and forecast offsets in hours. |
| health | Set services to an empty list to skip checks. Each entry needs a name and a URL. An optional expect_status requires an exact HTTP status. Otherwise 2xx or 3xx is healthy. The local flag shortens the timeout. |
| pid | For departure boards, set enabled to true, supply a Golemio API key and configure stops. Keep the key private. |
| ui | Target frame rate and inactivity timeout before returning to automatic rotation. |
| rotation | Seconds to spend on each automatic pane. Settings opens manually. |

## Prague transport

Obtain an API key from the [Golemio developer portal](https://developer.golemio.cz/). Use the official stop spelling. A stop may be a name or an object with a name, optional label, transport types and a default flag. For example, inside the stops list use

```json
{"name": "Muzeum", "label": "Muzeum", "types": ["metro", "tram"], "default": true}
```

The device polls each configured stop, including when another pane is visible. The displayed destination comes from the trip headsign. A secondary usual destination estimated from PID GTFS can differ on branches or diversions. Scheduled times substitute for unavailable predictions. The clock reads up to two trips, including cancellations.

The departure board looks six hours ahead, including across midnight. A longer gap in service can still leave the board empty. The board and ticker show waits of an hour or more in hours and minutes, such as `3 h 54 min`. Speech gives the departure time. Only trips without a clock time use a spoken countdown. This lets the Pi reuse the same recording while the displayed wait changes.

## Privacy

Normal operation sends forecast coordinates to Open-Meteo and contacts configured health endpoints. Public PID incident and planned disruption feeds can be fetched even when departure boards are disabled. Enabling departure boards sends the key and stop queries to Golemio and enables PID GTFS downloads. Speech runs locally after setup.

Local state includes saved preferences, weather and route caches and potentially spoken announcements as WAV files. Keep this data off GitHub. Avoid posting real screenshots, service URLs or raw logs. Use the offline demo for examples. See [security guidance](../SECURITY.md).
