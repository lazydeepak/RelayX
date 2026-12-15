#!/usr/bin/env python3
"""Compatibility entry point; implementation lives in terminalbot_dashboard."""
from terminalbot_dashboard import *  # noqa: F401,F403

if __name__ == "__main__":
    main()  # noqa: F405 -- re-exported by the star import above
