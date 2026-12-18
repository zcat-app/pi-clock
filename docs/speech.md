# Optional speech

Tap the clock on a content pane to hear a summary. Tap again to stop. The Settings screen and offline demo stay silent. Turn off Sound in Settings to stop playback and background synthesis.

## Install Piper and English

Use the installer's `--with-tts` option or run one of these commands later from the source directory. The first run downloads [Piper](https://github.com/rhasspy/piper) and the Amy model. Playback needs ALSA's `aplay` from `alsa-utils`.

For the default managed installation, use

```bash
PI_CLOCK_VENDOR_DIR="$HOME/.local/share/pi-clock/shared/vendor" bash deploy/setup-tts.sh
```

For a development checkout, use

```bash
bash deploy/setup-tts.sh
```

Setup verifies SHA-256 checksums on downloads and refuses conflicting voice files. It expects a real vendor directory. For a custom installation, point the variable at the actual shared directory. Restart the kiosk after setup and select English in Settings.

## Add Czech

Obtain the [Kasandra model](https://github.com/ondrazarici/kasandra-local-voice-cz-piper) separately under the provider’s terms. Place both `kasandra.onnx` and `kasandra.onnx.json` in the vendor directory under `voices/`. Select Czech and enable Sound. No Czech model is included or downloaded automatically. English works independently.

## Background speech

With Sound on, the kiosk prepares announcements for the selected language. After a language switch, the first reading may take a few seconds. The kiosk waits for the initial service checks and alert poll before preparing those summaries. If synthesis fails, automatic retries slow down. You can still tap the clock to retry immediately.

A cold reading can play one sentence while Piper prepares the next. The kiosk reuses those clips for later readings and favors current summaries when clearing space in the cache.

## Troubleshooting

The speaker indicator checks for the Piper executable and model file. Synthesis also needs the matching JSON file. Cached audio lives under `state/tts/` with a 200 MiB limit. If replacing a model under the same name, stop the kiosk before clearing its generated WAVs.

Test playback as the service user with `aplay /usr/share/sounds/alsa/Front_Center.wav`. For Bluetooth, pair and connect with `bluetoothctl` and select the speaker as the default output. On PipeWire, check `wpctl status`, the ALSA bridge and whether the service has access to the user's audio session.
