"""Configuration, paths and autostart handling for Gemini Dictate."""

from __future__ import annotations

import os
import sys
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import APP_NAME, APP_TITLE, DEFAULT_MODEL

# Keys that are safe to use as push-to-talk triggers.  Letter/typing keys are
# rejected on purpose: a plain letter would start recording whenever you type.
SAFE_KEYSYMS = {
    "Control_R",
    "Alt_R",
    "Super_R",
    "Pause",
    "Scroll_Lock",
    *[f"F{n}" for n in range(1, 13)],
}

HOTKEY_LABELS = {
    "Control_R": "Right Ctrl",
    "Alt_R": "Right Alt",
    "Super_R": "Right Super",
    "Pause": "Pause",
    "Scroll_Lock": "Scroll Lock",
}

# Modifier shortcuts cannot be combined with live typing: the physically held
# modifier would turn injected letters into Ctrl/Alt/Super shortcuts.
MODIFIER_KEYSYMS = {"Control_R", "Alt_R", "Super_R"}


def hotkey_label(name: str) -> str:
    return HOTKEY_LABELS.get(name, name)


def config_dir() -> Path:
    override = os.environ.get("GDICTATE_CONFIG_DIR")
    base = Path(override) if override else _xdg("XDG_CONFIG_HOME", ".config") / APP_NAME
    return base


def data_dir() -> Path:
    override = os.environ.get("GDICTATE_DATA_DIR")
    base = Path(override) if override else _xdg("XDG_DATA_HOME", ".local/share") / APP_NAME
    return base


def _xdg(var: str, fallback: str) -> Path:
    val = os.environ.get(var)
    return Path(val) if val else Path.home() / fallback


def config_file() -> Path:
    return config_dir() / "config.toml"


def usage_file() -> Path:
    return data_dir() / "usage.json"


def history_file() -> Path:
    return data_dir() / "history.jsonl"


@dataclass
class Config:
    api_key: str = ""
    model: str = DEFAULT_MODEL
    language: str = ""  # "" = automatic detection
    mode: str = "VERBATIM"  # VERBATIM | SMART
    custom_vocabulary: list[str] = field(default_factory=list)
    hotkey: str = "Control_R"
    max_hold_seconds: int = 120
    tap_ignore_ms: int = 300
    live_typing: bool = True
    daily_budget_minutes: int = 20
    min_interval_ms: int = 500
    history_limit: int = 200

    # ------------------------------------------------------------------ load
    @classmethod
    def load(cls) -> "Config":
        cfg = cls()
        path = config_file()
        if not path.exists():
            return cfg
        try:
            with path.open("rb") as fh:
                raw = tomllib.load(fh)
        except Exception:
            # A corrupt config must never stop the app from starting.
            return cfg

        def get(section: str, key: str, default):
            sec = raw.get(section)
            if not isinstance(sec, dict):
                return default
            val = sec.get(key, default)
            return default if val is None else val

        try:
            cfg.api_key = str(get("api", "key", cfg.api_key)).strip()
            cfg.model = str(get("api", "model", cfg.model)).strip() or DEFAULT_MODEL
            cfg.language = str(get("transcription", "language", cfg.language)).strip()
            mode = str(get("transcription", "mode", cfg.mode)).strip().upper()
            cfg.mode = mode if mode in ("VERBATIM", "SMART") else "VERBATIM"
            vocab = get("transcription", "custom_vocabulary", [])
            if isinstance(vocab, list):
                cfg.custom_vocabulary = [str(v).strip() for v in vocab if str(v).strip()][:1000]
            hotkey = str(get("input", "hotkey", cfg.hotkey)).strip()
            cfg.hotkey = hotkey if hotkey in SAFE_KEYSYMS else "Control_R"
            cfg.max_hold_seconds = _int(get("input", "max_hold_seconds", cfg.max_hold_seconds), 5, 600)
            cfg.tap_ignore_ms = _int(get("input", "tap_ignore_ms", cfg.tap_ignore_ms), 100, 2000)
            cfg.live_typing = bool(get("output", "live_typing", cfg.live_typing))
            cfg.daily_budget_minutes = _int(
                get("limits", "daily_budget_minutes", cfg.daily_budget_minutes), 1, 1440
            )
            cfg.min_interval_ms = _int(get("limits", "min_interval_ms", cfg.min_interval_ms), 0, 10000)
            cfg.history_limit = _int(get("ui", "history_limit", cfg.history_limit), 10, 5000)
        except Exception:
            return cls()
        return cfg

    # ------------------------------------------------------------------ save
    def save(self) -> None:
        directory = config_dir()
        directory.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
        sections = [
            ("api", [("key", self.api_key), ("model", self.model)]),
            (
                "transcription",
                [
                    ("language", self.language),
                    ("mode", self.mode),
                    ("custom_vocabulary", list(self.custom_vocabulary)),
                ],
            ),
            (
                "input",
                [
                    ("hotkey", self.hotkey),
                    ("max_hold_seconds", int(self.max_hold_seconds)),
                    ("tap_ignore_ms", int(self.tap_ignore_ms)),
                ],
            ),
            ("output", [("live_typing", bool(self.live_typing))]),
            (
                "limits",
                [
                    ("daily_budget_minutes", int(self.daily_budget_minutes)),
                    ("min_interval_ms", int(self.min_interval_ms)),
                ],
            ),
            ("ui", [("history_limit", int(self.history_limit))]),
        ]
        lines = ["# Gemini Dictate configuration. Keep this file private (chmod 600).", ""]
        for name, items in sections:
            lines.append(f"[{name}]")
            for key, value in items:
                lines.append(f"{key} = {_toml_value(value)}")
            lines.append("")
        text = "\n".join(lines)
        fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".toml", dir=str(directory))
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp, config_file())
            os.chmod(config_file(), 0o600)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def effective_api_key(self) -> str:
        return (
            self.api_key.strip()
            or os.environ.get("GEMINI_API_KEY", "").strip()
            or os.environ.get("GOOGLE_API_KEY", "").strip()
        )


def _int(value, lo: int, hi: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = lo
    return max(lo, min(hi, n))


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v)
    if isinstance(v, str):
        escaped = (
            v.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\r", "\\r")
            .replace("\n", "\\n")
            .replace("\t", "\\t")
        )
        return f'"{escaped}"'
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    raise TypeError(f"Unsupported TOML value: {type(v)!r}")


# --------------------------------------------------------------------- autostart

def autostart_file() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / "autostart" / f"{APP_NAME}.desktop"


def autostart_enabled() -> bool:
    return autostart_file().exists()


def _desktop_quote(path: str) -> str:
    # Freedesktop Exec= forbids unnecessary quotes around the executable path:
    # GLib's find_program_in_path() treats literal quotes in argv[0] as part of
    # the filename and fails to launch the desktop entry.
    if not any(ch in path for ch in ' \t\n"\'\\$`<>~|&;()*?#'):
        return path
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


def set_autostart(enabled: bool, script: Path | None = None, icon: Path | None = None) -> None:
    path = autostart_file()
    if not enabled:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    script = script or Path(sys.argv[0]).resolve()
    icon = icon or (Path(__file__).resolve().parent.parent / "assets" / "icon.png")
    path.parent.mkdir(parents=True, exist_ok=True)
    content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={APP_TITLE}\n"
        "Comment=Push-to-talk dictation with Gemini Transcribe Live\n"
        f"Exec={_desktop_quote(sys.executable or 'python3')} {_desktop_quote(str(script))} --no-window\n"
        f"Icon={icon}\n"
        "Terminal=false\n"
        "StartupNotify=false\n"
        "X-GNOME-Autostart-enabled=true\n"
    )
    path.write_text(content, encoding="utf-8")


def launcher_file() -> Path:
    return _xdg("XDG_DATA_HOME", ".local/share") / "applications" / f"{APP_NAME}.desktop"


def uninstall_launcher() -> Path | None:
    target = launcher_file()
    try:
        target.unlink()
        return target
    except FileNotFoundError:
        return None


def install_launcher(script: Path | None = None, icon: Path | None = None) -> Path:
    """Install an application menu entry (~/.local/share/applications)."""
    script = script or Path(sys.argv[0]).resolve()
    icon = icon or (Path(__file__).resolve().parent.parent / "assets" / "icon.png")
    apps = launcher_file().parent
    apps.mkdir(parents=True, exist_ok=True)
    target = launcher_file()
    target.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={APP_TITLE}\n"
        "Comment=Push-to-talk live dictation (Google Gemini Transcribe Live)\n"
        f"Exec={_desktop_quote(sys.executable or 'python3')} {_desktop_quote(str(script))}\n"
        f"Icon={icon}\n"
        "Terminal=false\n"
        "Categories=Utility;Accessibility;\n"
        "StartupNotify=true\n"
        "StartupWMClass=gemini-dictate\n",
        encoding="utf-8",
    )
    return target
