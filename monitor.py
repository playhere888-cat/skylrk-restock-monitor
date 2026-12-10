#!/usr/bin/env python3
"""Backward-compatible entry point (GitHub Actions runs `python3 monitor.py`).

The program now lives in the `skylrk_monitor` package:
  python3 -m skylrk_monitor check|watch|status|list|add|remove|test-notify|serve
"""

from skylrk_monitor.cli import main

if __name__ == "__main__":
    main()
