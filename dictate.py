#!/usr/bin/env python3
"""Gemini Dictate — push-to-talk live dictation for Linux Mint Cinnamon (X11).

Hold the shortcut key (default: Right Ctrl; Scroll Lock / Pause / F1–F12 for
live typing as you speak) and talk.  Words appear live and are typed straight
into the focused window via XTest without touching the clipboard.

Run `python3 dictate.py --help` for options.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="dictate.py",
        description="Gemini Dictate — push-to-talk live dictation (Google Gemini Transcribe Live 1)",
    )
    parser.add_argument(
        "--no-window",
        action="store_true",
        help="start minimized to the tray (no window opened)",
    )
    parser.add_argument(
        "--install",
        action="store_true",
        help="install the app-menu entry and enable 'start when I log in', then exit",
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="remove the app-menu entry and the 'start when I log in' entry, then exit",
    )
    parser.add_argument("--version", action="version", version="Gemini Dictate 1.0.0")
    args = parser.parse_args()

    from gdictate import config

    script = Path(__file__).resolve()
    icon = ROOT / "assets" / "icon.png"

    if args.install:
        target = config.install_launcher(script, icon)
        config.set_autostart(True, script, icon)
        print(f"App menu entry installed: {target}")
        print(f"Autostart enabled:        {config.autostart_file()}")
        print(f"Start it now with:        python3 \"{script}\"")
        return 0
    if args.uninstall:
        config.set_autostart(False)
        removed = config.uninstall_launcher()
        print(f"Autostart removed:        {config.autostart_file()}")
        if removed:
            print(f"App menu entry removed:   {removed}")
        return 0

    if not os.environ.get("DISPLAY"):
        print("Gemini Dictate needs an X11 session (DISPLAY is not set).", file=sys.stderr)
        return 1
    if os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland":
        print(
            "Warning: Wayland session detected. Global hotkeys (XRecord) and direct typing "
            "(XTest) require an X11 session to work across native apps.",
            file=sys.stderr,
        )

    from gdictate.app import DictateApplication

    app = DictateApplication(start_hidden=args.no_window)
    code = app.run([sys.argv[0]])
    return int(code or 0)


if __name__ == "__main__":
    raise SystemExit(main())
