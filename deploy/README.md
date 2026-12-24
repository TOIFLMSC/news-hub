# Operations

The News Hub adapter manages one SQLite file. Use a dedicated application
identity, controller, loopback port and restricted SSH tunnels. Provide tokens
only to the application via /etc/pull-cd/news-hub/app.env (root, mode 0600).
Set NEWS_HUB_UI_TOKEN and NEWS_HUB_WORKER_TOKEN to distinct random values
of at least 32 characters. The installer wires this file into the app unit. The worker
does not receive a Telegram session or a browser credential.

Use project.example.json as a template outside the source tree. The project
uses a public release mirror, so the generic kit instructions for github-token
do not apply. Set up a dedicated backup location, a public age recipient and
a protected rclone backend. The private age identity must stay off the VPS.
Follow the [installer and recovery procedure](pull-cd/README.md) for the
first release. Keep timers off until a downloaded encrypted backup has passed
a restore drill on a separate machine. Verify restored data using the adapter
and never run it in place. Deployment scripts are root-managed, independently
of the application archive. Review controller changes before manual upgrades.
