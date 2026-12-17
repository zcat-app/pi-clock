# Contributing

Use a feature branch and describe the behavior change and how you tested it. Keep examples synthetic and redact logs. Include a regression test for bug fixes.

From the repository root with dependencies installed, run

```sh
SDL_VIDEODRIVER=dummy SDL_AUDIODRIVER=dummy python -B -m unittest discover -s tests -q
```

Check UI changes at 800×480 in both languages and all four themes. Use the [demo instructions](README.md) to regenerate screenshots. Keep numerical data, destinations, stale markers and touch targets legible. Test voice changes with audio disabled as well as enabled. Keep benchmark code in experiments separate from kiosk imports.
