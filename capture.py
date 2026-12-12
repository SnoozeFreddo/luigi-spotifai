#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = ["dbus-next"]
# ///
"""Starts spotify-capture from this folder: ./capture.py [--force-volume] [--reroute].

The program itself is the spotify_capture package next to this file; see README.md.
"""

from spotify_capture.cli import main

if __name__ == "__main__":
    main()
