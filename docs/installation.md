# Raspberry Pi installation

Use Raspberry Pi OS with Python 3.11 or newer, a working display driver and a regular account. Connect an 800×480 screen and confirm that touch input works. The kiosk uses SDL's KMSDRM video driver for direct display access. For a dedicated Pi, use console boot and keep SSH available while testing.

## First install

1. Install Git if needed with `sudo apt-get install git`. Clone the project using the [README instructions](../README.md#install-on-a-raspberry-pi). Run the following commands **on the Pi** in that source directory.
2. Preview the changes with `bash install.sh --dry-run`. Start the guided installation with `bash install.sh`. Run the installer as your regular user. It requests sudo for missing system packages and for the optional service.
3. Choose whether to download [Piper and Amy](speech.md) and whether to run the kiosk on boot. The installer uses Raspberry Pi OS packages for Pygame, Pillow and Requests so 32-bit Pi systems can use the system Python.
4. When prompted, edit the [device configuration](configuration.md). Check the time zone, weather coordinates and services. To use Prague departure boards, set your stops and API key in the local file. Keep the key out of your shell history.
5. If you enabled the service, check it with `systemctl status pi-clock --no-pager`. For display and audio issues see [troubleshooting](troubleshooting.md).

To skip prompts and start the service without speech, run `bash install.sh --non-interactive --service` on a fresh install. Add `--with-tts` to include speech. Without the service, run a windowed session from the managed directory in a graphical desktop with

```sh
cd ~/.local/share/pi-clock/current
/usr/bin/python3 -m app.main
```

## Where files live

The source checkout stays separate. The installed files live under `~/.local/share/pi-clock`. Use `--target PATH` consistently for a different destination.

| Path | Contents |
| --- | --- |
| `current` | Link to an installed version under `releases/` |
| `shared/config.json` | Private configuration initialized from the public example |
| `shared/state/` | Preferences, downloaded data and speech cache |
| `shared/vendor/` | Optional Piper installation and voices |
| `backups/` | Private configuration and settings snapshots taken during updates |

Keep the entire installation directory private. Editing the example in the source checkout does not reconfigure a managed installation. After editing the private JSON, run `sudo systemctl restart pi-clock` if using the service.

**Existing kiosk owners** should leave their current checkout and service in place. Use a separate target and decline service setup while evaluating the new version. The installer does not migrate an older in-place installation or replace an existing unit. Back up your private files before any manual migration.

## Update and rollback

From the source checkout, fetch a version you trust. Review the changes, especially installation scripts, before running them.

```sh
git pull --ff-only
bash update.sh --dry-run
bash update.sh
```

The updater stages a copy, compiles Python modules and renders a headless demo before switching the current release. If a matching active service fails its startup check, the updater attempts to restore the previous release and restart it. The startup check cannot detect every display or sound issue. Inspect the screen after updating.

To return to the last installed version, run `bash update.sh --rollback`. Rollback changes the code. Your current configuration, settings, voices, OS packages and systemd overrides remain in place. Keep your own backup before making changes to those files.

## Isolated test

With the Python dependencies installed, test the scripts in a temporary directory. This mode skips package installation, voice downloads and systemd. The example runs from the source checkout.

```sh
test_dir=$(mktemp -d)
bash install.sh --offline-test --target "$test_dir"
bash update.sh --offline-test --target "$test_dir"
bash update.sh --offline-test --target "$test_dir" --rollback
```
