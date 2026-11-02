# Terminal Bot Operations Dashboard

Standalone, local-only dashboard for the packaged Terminal Bot controller. It uses only Python's standard library and does not modify or duplicate the relay/controller implementation.

## Start

```sh
cd /Users/lazydeepak/dev/terminal-bot-dashboard
python3 dashboard.py
# or open the printed 127.0.0.1 URL automatically
python3 dashboard.py --open
```

The server binds to `127.0.0.1` and port `0`, then prints the allocated URL. Runtime state defaults to `~/.local/state/terminal-bot-dashboard`; use `--runtime /path` to isolate it. Starting is always an explicit **synthetic** controller action; the dashboard never starts itself and never sends provider messages.

## Safety model

Settings are saved and the mode-0600 binding is activated only while the controller is stopped. Verify is read-only and reports zero provider calls. POST mutations require the per-process CSRF token and an exact same-origin `Origin`. Start/stop operations are serialized server-side and invoke only the packaged `controller.py` with `--mode synthetic`. Pause/resume is intentionally unavailable because the controller has no safe lifecycle primitive for it.

## Checks

```sh
python3 -m unittest -v test_dashboard.py
python3 -m py_compile dashboard.py test_dashboard.py
```
