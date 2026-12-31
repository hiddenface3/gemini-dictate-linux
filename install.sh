#!/usr/bin/env bash
# Installer for Gemini Dictate (Linux X11)
# Usage: bash install.sh [--no-menu] [--no-test]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_MENU=1
RUN_TESTS=1

for arg in "$@"; do
  case "$arg" in
    --no-menu) INSTALL_MENU=0 ;;
    --no-test) RUN_TESTS=0 ;;
    -h|--help)
      echo "Usage: bash install.sh [--no-menu] [--no-test]"
      echo "  --no-menu   Skip installing app-menu launcher and login autostart"
      echo "  --no-test   Skip running offline self-tests after install"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

echo "==> Checking environment..."
if [[ "$(uname -s)" != "Linux" ]]; then
  echo "Error: Gemini Dictate requires Linux (X11)." >&2
  exit 1
fi

if [[ "${XDG_SESSION_TYPE:-}" == "wayland" ]]; then
  echo "Warning: Wayland session detected. Global hotkeys (XRecord) and direct typing"
  echo "         (XTest) require an X11 session to work across native apps."
fi

check_python_deps() {
  python3 - <<'PY' >/dev/null 2>&1
import sys
assert sys.version_info >= (3, 11)
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk
import websockets
import Xlib
PY
}

check_tray_dep() {
  python3 - <<'PY' >/dev/null 2>&1
import gi
for ns in ("AyatanaAppIndicator3", "AppIndicator3"):
    try:
        gi.require_version(ns, "0.1")
        __import__("gi.repository." + ns)
        raise SystemExit(0)
    except Exception:
        pass
raise SystemExit(1)
PY
}

need_sys_install=0
if ! command -v python3 >/dev/null 2>&1; then
  need_sys_install=1
elif ! check_python_deps; then
  need_sys_install=1
fi
if ! command -v parec >/dev/null 2>&1; then
  need_sys_install=1
fi
if ! command -v notify-send >/dev/null 2>&1; then
  need_sys_install=1
fi
if ! check_tray_dep; then
  need_sys_install=1
fi

if [[ "$need_sys_install" -eq 1 ]]; then
  echo "==> Installing missing Linux dependencies..."
  if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update
    sudo apt-get install -y \
      python3 \
      python3-gi \
      gir1.2-gtk-3.0 \
      gir1.2-ayatanaappindicator3-0.1 \
      python3-websockets \
      python3-xlib \
      libnotify-bin
    if ! command -v parec >/dev/null 2>&1; then
      sudo apt-get install -y pulseaudio-utils || sudo apt-get install -y pipewire-pulse
    fi
  elif command -v dnf >/dev/null 2>&1; then
    sudo dnf install -y \
      python3 \
      python3-gobject \
      gtk3 \
      libayatana-appindicator-gtk3 \
      python3-websockets \
      python3-xlib \
      pulseaudio-utils \
      libnotify
  elif command -v pacman >/dev/null 2>&1; then
    sudo pacman -S --needed --noconfirm \
      python \
      python-gobject \
      gtk3 \
      libayatana-appindicator \
      python-websockets \
      python-xlib \
      libpulse \
      libnotify
  else
    echo "Unsupported package manager. Please install manually:" >&2
    echo "  Python >= 3.11, GTK 3 + PyGObject, AyatanaAppIndicator3 (optional)," >&2
    echo "  websockets, python-xlib, parec (pulseaudio-utils/pipewire-pulse), notify-send." >&2
    exit 1
  fi
else
  echo "==> All required system dependencies are already installed."
fi

# Fallback: install pure-Python deps via pip if distro packages didn't provide them
if ! python3 -c "import websockets, Xlib" >/dev/null 2>&1; then
  echo "==> Installing Python packages from requirements.txt..."
  python3 -m pip install --user -r "$ROOT/requirements.txt" \
    || python3 -m pip install --user --break-system-packages -r "$ROOT/requirements.txt"
fi

echo "==> Verifying imports..."
if ! check_python_deps; then
  echo "Error: Required Python/GTK dependencies are still missing (need Python 3.11+, GTK 3, websockets, python-xlib)." >&2
  exit 1
fi
if ! command -v parec >/dev/null 2>&1; then
  echo "Error: 'parec' not found. Install pulseaudio-utils or pipewire-pulse." >&2
  exit 1
fi

if [[ "$RUN_TESTS" -eq 1 ]]; then
  echo "==> Running offline self-tests..."
  python3 "$ROOT/tests/test_units.py"
  python3 "$ROOT/tests/test_live.py"
fi

if [[ "$INSTALL_MENU" -eq 1 ]]; then
  echo "==> Installing app-menu entry and login autostart..."
  python3 "$ROOT/dictate.py" --install
fi

echo ""
echo "Gemini Dictate is ready!"
echo "  Run now:       python3 \"$ROOT/dictate.py\""
echo "  Run in tray:   python3 \"$ROOT/dictate.py\" --no-window"
echo "  Uninstall menu: python3 \"$ROOT/dictate.py\" --uninstall"
echo ""
echo "On first launch, paste your free Google AI Studio API key in Settings:"
echo "  https://aistudio.google.com/apikey"
