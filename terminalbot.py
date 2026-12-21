#!/usr/bin/env python3
"""Legacy entry point; the canonical entry is ``relayx.py``.

Re-exports the canonical dashboard module so old launch commands keep working
with the same implementation and runtime state.
"""
from relayx_dashboard import *  # noqa: F401,F403
from relayx_dashboard import main  # noqa: F401

if __name__ == "__main__":
    main()
