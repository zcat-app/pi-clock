# Troubleshooting

## Blank display

Start with the desktop demo to separate application problems from graphics driver issues. On Raspberry Pi OS, check that the screen is connected and that a desktop session is not already using the display.

```sh
cat /sys/class/drm/card*-*/status
systemctl status pi-clock --no-pager
journalctl -u pi-clock -n 40 --no-pager
```

For a dedicated kiosk, select console boot in `sudo raspi-config`. Keep remote access available before changing boot settings. Screen rotation and touch calibration depend on the display driver. For a screen that goes dark after inactivity, check the system's display blanking settings.

## No departures

Verify the API key, exact stop name, route type filter and system clock. A working alerts pane does not confirm that the departure API is configured. The two use different providers. Temporary request failures back off automatically. The kiosk suppresses expired trips.

## No sound

The offline demo is silent. For normal use, check Settings, the selected language and [voice setup](speech.md). Tap the clock on a data pane. On a Pi 3 an uncached announcement can take several seconds. The button for Settings does not trigger speech.

## Slow updates

Check `vcgencmd get_throttled`, CPU temperature and free disk space. Confirm that there is only one kiosk service. Background speech generation uses CPU. Disable sound in Settings to isolate its impact.
