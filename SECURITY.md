# Security and privacy

Keep the kiosk on a network you trust. Run the app as an unprivileged user. Configure only service endpoints you trust. Health checks make HTTP GET requests from the device and may follow redirects. Avoid embedding credentials in URLs.

Treat the device configuration, service addresses, API key, location, selected stops, logs, generated audio and cached data as private. Restrict access to the device account. Use the offline demo for public screenshots and bug reports. Review staged files before committing. Ignoring a file cannot remove it from an existing commit.

For a suspected vulnerability, use GitHub's private vulnerability reporting option if enabled. If unavailable, open a public issue asking for a private contact channel without including exploit details, logs or credentials. Revoke exposed keys immediately.
