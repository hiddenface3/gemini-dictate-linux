"""GTK3 tray application and push-to-talk controller for Gemini Dictate."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("Pango", "1.0")

AppIndicator = None
for _ind_ns in ("AyatanaAppIndicator3", "AppIndicator3"):
    try:
        gi.require_version(_ind_ns, "0.1")
        if _ind_ns == "AyatanaAppIndicator3":
            from gi.repository import AyatanaAppIndicator3 as AppIndicator  # noqa: E402
        else:
            from gi.repository import AppIndicator3 as AppIndicator  # noqa: E402
        break
    except (ValueError, ImportError):
        continue

from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango  # noqa: E402

try:
    gi.require_version("GdkX11", "3.0")
    from gi.repository import GdkX11  # noqa: E402
except Exception:
    GdkX11 = None
from Xlib import XK  # noqa: E402

from . import APP_TITLE, DEFAULT_MODEL  # noqa: E402
from .config import (  # noqa: E402
    Config,
    MODIFIER_KEYSYMS,
    SAFE_KEYSYMS,
    autostart_enabled,
    hotkey_label,
    set_autostart,
)
from .desktop import Desktop, LiveTyper  # noqa: E402
from .hotkey import HotkeyListener  # noqa: E402
from .live import LiveSession, redact_secrets, test_connection  # noqa: E402
from .usage import (  # noqa: E402
    UsageStore,
    append_history,
    clear_history,
    load_history,
)

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
ICON_APP = ASSETS / "icon.png"

APP_ID = os.environ.get("GDICTATE_APP_ID", "io.github.geminidictate.Dictate")
LANGUAGE_RE = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*$")

# BCP-47 codes taken from the Gemini Transcribe Live 1 supported-language table.
COMMON_LANGUAGES = [
    "en-US", "en-GB", "en-IN", "hi-IN", "ar-EG", "es-ES", "es-419", "fr-FR",
    "de-DE", "it-IT", "pt-BR", "pt-PT", "ru-RU", "tr-TR", "id-ID", "ms-MY",
    "cmn-Hans-CN", "yue-Hant-HK", "ja-JP", "ko-KR", "bn-IN", "bn-BD", "fa-IR",
    "te-IN", "mr-IN", "gu-IN", "kn-IN", "ml-IN", "pa-IN", "ta-IN", "th-TH",
    "vi-VN", "fil-PH", "sw-KE", "ha-NG", "nl-NL", "pl-PL", "sv-SE", "uk-UA",
    "ro-RO", "cs-CZ", "el-GR", "he-IL", "hu-HU", "fi-FI", "da-DK", "nb-NO",
]

KIND_COLORS = {
    "idle": "#78909c",
    "busy": "#f9a825",
    "recording": "#e53935",
    "finalizing": "#1e88e5",
    "ok": "#43a047",
    "error": "#e53935",
}

KIND_ICON = {
    "idle": "tray-idle",
    "ok": "tray-idle",
    "error": "tray-idle",
    "busy": "tray-processing",
    "finalizing": "tray-processing",
    "recording": "tray-recording",
}


def _markup_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


class Controller:
    """Owns config, the tray icon, the window, the hotkey listener and the session."""

    def __init__(self, app: Gtk.Application) -> None:
        self.app = app
        self.cfg = Config.load()
        self.usage = UsageStore()
        try:
            self.desktop = Desktop()
        except Exception:
            self.desktop = None

        # Machine state: idle -> armed -> recording -> finalizing -> idle
        self.state = "idle"
        self.session: LiveSession | None = None
        self._down_active = False
        self._arm_timer = 0
        self._limit_timer = 0
        self._deliver_timer = 0
        self._cooldown_until = 0.0
        self._remaining_at_start = 0.0
        self._target_window = 0
        self._session_committed = ""
        self._session_interim = ""
        self._last_text = ""
        self._last_duration = 0.0
        self._history_items: list[dict] = []
        self._notify_ts = 0.0
        self._own_windows: set[int] = set()
        self._hotkey_suspended = False
        self._hotkey_resume_at = 0.0
        self.livetyper: LiveTyper | None = None
        self._live_gen = 0
        self._live_target = 0
        self._typing_final = False
        self._showing_window_until = 0.0

        self.win: Gtk.Window | None = None
        self.indicator = None
        self.tray_status_item = None
        self.tray_hotkey_item = None
        self.hotkey: HotkeyListener | None = None

        # Asyncio loop in its own thread (WebSocket + parec live here).
        self.loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(target=self._run_loop, name="asyncio-loop", daemon=True)
        self._loop_thread.start()

    # =================================================================== setup
    def _run_loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def start(self) -> None:
        self._apply_css()
        self._build_window()
        self._build_tray()
        try:
            self.livetyper = LiveTyper()
            self.livetyper.start()
        except Exception:
            self.livetyper = None
        self._refresh_history()
        self._update_static_labels()
        self._update_usage_label()
        self.render_transcript("", "", placeholder=self._placeholder())
        self._start_hotkey_listener()
        if not self.cfg.effective_api_key():
            self._set_status("idle", "Add your Google AI Studio API key in Settings to get started.")
            self.stack.set_visible_child_name("settings")
        elif os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland":
            self._set_status(
                "error",
                "Wayland session detected — global hotkey & direct typing require an X11 session.",
            )
        else:
            self._set_status("idle", f"Idle — hold {hotkey_label(self.cfg.hotkey)} and speak")

    def _apply_css(self) -> None:
        try:
            settings = Gtk.Settings.get_default()
            if settings is not None:
                settings.set_property("gtk-application-prefer-dark-theme", False)
            css = Gtk.CssProvider()
            css.load_from_data(
                b"""
                window.gdictate-win,
                dialog.gdictate-dialog {
                    background-color: #f6f8fb;
                    color: #0f172a;
                }
                window.gdictate-win headerbar {
                    background-color: #ffffff;
                    background-image: none;
                    color: #0f172a;
                    border-bottom: 1px solid #e2e8f0;
                    box-shadow: none;
                    padding: 6px 12px;
                    min-height: 46px;
                }
                window.gdictate-win headerbar .title {
                    color: #0f172a;
                    font-weight: 700;
                }
                .brand-title {
                    color: #0f172a;
                    font-weight: 700;
                    font-size: 11pt;
                }
                .nav-switcher {
                    background-color: #f1f5f9;
                    border-radius: 10px;
                    padding: 3px;
                    border: 1px solid #e2e8f0;
                }
                .nav-switcher button {
                    background-color: transparent;
                    background-image: none;
                    border: 1px solid transparent;
                    border-radius: 7px;
                    box-shadow: none;
                    color: #475569;
                    font-weight: 600;
                    padding: 5px 16px;
                    min-height: 26px;
                }
                .nav-switcher button:hover {
                    color: #0f172a;
                    background-color: #e2e8f0;
                }
                .nav-switcher button:checked {
                    background-color: #ffffff;
                    color: #1a73e8;
                    border-color: #dbe3ee;
                    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.08);
                }
                .card {
                    background-color: #ffffff;
                    border: 1px solid #e2e8f0;
                    border-radius: 12px;
                    box-shadow: 0 1px 3px rgba(15, 23, 42, 0.04);
                }
                .status-card {
                    background-color: #ffffff;
                    border: 1px solid #e2e8f0;
                    border-radius: 10px;
                    padding: 10px 14px;
                }
                .status-card.status-recording {
                    background-color: #fef2f2;
                    border-color: #fecaca;
                }
                .status-card.status-busy,
                .status-card.status-finalizing {
                    background-color: #eff6ff;
                    border-color: #bfdbfe;
                }
                .status-card.status-error {
                    background-color: #fef2f2;
                    border-color: #fca5a5;
                }
                .status-card.status-ok {
                    background-color: #f0fdf4;
                    border-color: #bbf7d0;
                }
                .transcript-frame {
                    background-color: #ffffff;
                    border: 1px solid #e2e8f0;
                    border-radius: 12px;
                }
                #transcript,
                #transcript text {
                    background-color: #ffffff;
                    color: #0f172a;
                    font-size: 14.5pt;
                }
                .section-title {
                    color: #0f172a;
                    font-weight: 700;
                    font-size: 11pt;
                }
                .field-label {
                    color: #334155;
                    font-weight: 600;
                    font-size: 9.8pt;
                }
                .dictate-title {
                    color: #0f172a;
                    font-weight: 600;
                    font-size: 10.5pt;
                }
                .dictate-dim {
                    color: #64748b;
                    font-size: 9.3pt;
                }
                .dictate-error {
                    color: #dc2626;
                }
                .dictate-ok {
                    color: #16a34a;
                }
                .lang-pill {
                    background-color: #eff6ff;
                    color: #1d4ed8;
                    border: 1px solid #bfdbfe;
                    border-radius: 999px;
                    padding: 2px 10px;
                    font-weight: 600;
                    font-size: 8.8pt;
                }
                window.gdictate-win button,
                dialog.gdictate-dialog button {
                    background-color: #ffffff;
                    background-image: none;
                    color: #1e293b;
                    border: 1px solid #cbd5e1;
                    border-radius: 8px;
                    padding: 6px 14px;
                    box-shadow: 0 1px 1px rgba(15, 23, 42, 0.03);
                }
                window.gdictate-win button:hover,
                dialog.gdictate-dialog button:hover {
                    background-color: #f8fafc;
                    border-color: #94a3b8;
                }
                window.gdictate-win button:active {
                    background-color: #f1f5f9;
                }
                window.gdictate-win button.btn-primary {
                    background-color: #1a73e8;
                    background-image: none;
                    color: #ffffff;
                    border: 1px solid #1a73e8;
                    font-weight: 600;
                    padding: 7px 18px;
                }
                window.gdictate-win button.btn-primary:hover {
                    background-color: #1557b0;
                    border-color: #1557b0;
                }
                window.gdictate-win button.btn-hotkey {
                    background-color: #eff6ff;
                    color: #1a73e8;
                    border: 1px solid #bfdbfe;
                    font-weight: 700;
                    padding: 6px 16px;
                }
                window.gdictate-win button.btn-hotkey:hover {
                    background-color: #dbeafe;
                    border-color: #93c5fd;
                }
                window.gdictate-win button.link {
                    background-color: transparent;
                    border-color: transparent;
                    box-shadow: none;
                    color: #1a73e8;
                    padding: 2px 0;
                }
                window.gdictate-win button.link:hover {
                    color: #1557b0;
                }
                window.gdictate-win entry,
                window.gdictate-win spinbutton {
                    background-color: #ffffff;
                    background-image: none;
                    color: #0f172a;
                    border: 1px solid #cbd5e1;
                    border-radius: 8px;
                    padding: 6px 10px;
                    box-shadow: none;
                }
                window.gdictate-win entry:focus,
                window.gdictate-win spinbutton:focus {
                    border-color: #1a73e8;
                    box-shadow: 0 0 0 2px rgba(26, 115, 232, 0.16);
                }
                window.gdictate-win spinbutton entry {
                    border: none;
                    box-shadow: none;
                    padding: 0 4px;
                }
                window.gdictate-win spinbutton button {
                    border: none;
                    border-left: 1px solid #e2e8f0;
                    border-radius: 0;
                    padding: 4px 8px;
                    box-shadow: none;
                }
                window.gdictate-win checkbutton {
                    color: #1e293b;
                }
                window.gdictate-win checkbutton check {
                    background-color: #ffffff;
                    background-image: none;
                    border: 1px solid #94a3b8;
                    border-radius: 4px;
                    min-width: 16px;
                    min-height: 16px;
                }
                window.gdictate-win checkbutton check:checked {
                    background-color: #1a73e8;
                    border-color: #1a73e8;
                    color: #ffffff;
                }
                progressbar.usage-bar trough {
                    background-color: #e2e8f0;
                    border: none;
                    border-radius: 999px;
                    min-height: 6px;
                }
                progressbar.usage-bar progress {
                    background-color: #1a73e8;
                    background-image: none;
                    border: none;
                    border-radius: 999px;
                    min-height: 6px;
                }
                progressbar.usage-bar.usage-warn progress {
                    background-color: #f59e0b;
                }
                progressbar.usage-bar.usage-full progress {
                    background-color: #dc2626;
                }
                list.history-list {
                    background-color: #ffffff;
                    color: #0f172a;
                }
                list.history-list row {
                    background-color: #ffffff;
                    color: #0f172a;
                    border-bottom: 1px solid #f1f5f9;
                    padding: 4px 6px;
                }
                list.history-list row:hover {
                    background-color: #f8fafc;
                }
                list.history-list row:selected {
                    background-color: #eff6ff;
                    color: #0f172a;
                }
                window.gdictate-win scrolledwindow {
                    background-color: transparent;
                }
                window.gdictate-win viewport {
                    background-color: transparent;
                }
                """
            )
            Gtk.StyleContext.add_provider_for_screen(
                Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_USER
            )
        except Exception:
            pass

    def _start_hotkey_listener(self) -> None:
        try:
            self.hotkey = HotkeyListener(
                self.cfg.hotkey,
                self._hotkey_thread_press,
                self._hotkey_thread_release,
                on_error=lambda msg: GLib.idle_add(
                    self._main_cb(self._set_status, "error", f"Global shortcut listener failed: {msg}")
                ),
            )
            self.hotkey.start()
        except Exception as exc:
            self.hotkey = None
            self._set_status("error", f"Global shortcut unavailable: {exc}")

    # ============================================================== main-thread helpers
    def _main_cb(self, fn, *args):
        """Wrap fn so it runs on the GTK main thread via GLib.idle_add."""

        def run():
            try:
                fn(*args)
            except Exception as exc:  # keep the UI alive on unexpected errors
                traceback.print_exc()
                try:
                    self._set_status("error", f"Internal error: {redact_secrets(str(exc))}")
                except Exception:
                    pass
            return False

        return run

    def _later(self, fn, *args) -> None:
        GLib.idle_add(self._main_cb(fn, *args))

    def _hotkey_thread_press(self) -> None:
        GLib.idle_add(self._main_cb(self._on_press))

    def _hotkey_thread_release(self) -> None:
        GLib.idle_add(self._main_cb(self._on_release))

    # ================================================================== status
    def _set_status(self, kind: str, text: str) -> None:
        color = KIND_COLORS.get(kind, KIND_COLORS["idle"])
        try:
            self.lbl_dot.set_markup(f'<span foreground="{color}" size="large">●</span>')
            self.lbl_status.set_text(text)
            ctx = self.status_card.get_style_context()
            for name in ("status-idle", "status-busy", "status-recording", "status-finalizing", "status-ok", "status-error"):
                ctx.remove_class(name)
            ctx.add_class(f"status-{kind}")
        except Exception:
            pass
        if self.tray_status_item is not None:
            short = text if len(text) <= 64 else text[:61] + "…"
            self.tray_status_item.set_label(short)
        self._set_indicator(KIND_ICON.get(kind, "tray-idle"))

    def _set_lang_badge(self, lang: str) -> None:
        lang = (lang or "").strip()
        try:
            self.lbl_langinfo.set_text(lang)
            if lang:
                self.lbl_langinfo.show()
            else:
                self.lbl_langinfo.hide()
        except Exception:
            pass

    def _set_indicator(self, name: str) -> None:
        if self.indicator is None:
            return
        try:
            self.indicator.set_icon_full(name, name)
        except Exception:
            pass

    def _notify(self, title: str, body: str = "") -> None:
        try:
            subprocess.Popen(
                [
                    "notify-send",
                    "-a",
                    APP_TITLE,
                    "-i",
                    str(ICON_APP),
                    "--",
                    str(title),
                    _markup_escape(redact_secrets(body or "")),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception:
            pass

    def _notify_once(self, title: str, body: str = "", gap: float = 2.5) -> None:
        now = time.monotonic()
        if now - self._notify_ts < gap:
            return
        self._notify_ts = now
        self._notify(title, body)

    # ============================================================ transcript view
    def _placeholder(self) -> str:
        key = hotkey_label(self.cfg.hotkey)
        if self.cfg.live_typing:
            tail = (
                f"While you hold {key}, the words are typed straight into the window you are "
                "dictating into and corrected in place when you release."
            )
        else:
            tail = (
                "Live typing into other windows is off — words appear only here in Gemini Dictate."
            )
        return f"Hold {key} and start speaking…\n\nWords appear here live as you talk. {tail}"

    def render_transcript(self, committed: str, interim: str, placeholder: str | None = None) -> None:
        buf = self.textbuffer
        buf.set_text("")
        if not committed and not interim:
            text = self._placeholder() if placeholder is None else placeholder
            if text:
                buf.insert_with_tags_by_name(buf.get_end_iter(), text, "placeholder")
            return
        if committed:
            buf.insert(buf.get_end_iter(), committed)
        if interim:
            if committed and not committed[-1].isspace() and not interim[0].isspace():
                buf.insert(buf.get_end_iter(), " ")
            buf.insert_with_tags_by_name(buf.get_end_iter(), interim, "interim")
        buf.place_cursor(buf.get_end_iter())
        mark = buf.get_insert()
        self.textview.scroll_mark_onscreen(mark)

    def _update_static_labels(self) -> None:
        key = _markup_escape(hotkey_label(self.cfg.hotkey))
        mode = "typed live into the active window" if self.cfg.live_typing else "live typing off"
        self.lbl_hint.set_markup(
            f"Hold <b>{key}</b> to dictate · {mode} · "
            f"budget {self.cfg.daily_budget_minutes} min/day · {_markup_escape(self.cfg.mode)} mode"
        )
        self.btn_hotkey.set_label(hotkey_label(self.cfg.hotkey))

    def _update_usage_label(self) -> None:
        used = self.usage.today_seconds()
        budget = self.cfg.daily_budget_minutes
        budget_s = max(1.0, float(budget) * 60.0)
        remaining = max(0.0, budget_s - used)
        ratio = min(1.0, max(0.0, used / budget_s))
        text = f"Daily usage: {used / 60.0:.1f} / {budget} min"
        if remaining < 60:
            text += f"  ·  {int(remaining)}s left"
        self.lbl_usage.set_text(text)
        try:
            self.usage_bar.set_fraction(ratio)
            ctx = self.usage_bar.get_style_context()
            ctx.remove_class("usage-warn")
            ctx.remove_class("usage-full")
            if ratio >= 1.0:
                ctx.add_class("usage-full")
            elif ratio >= 0.8:
                ctx.add_class("usage-warn")
        except Exception:
            pass

    # ================================================================== window
    def _build_window(self) -> None:
        self.win = Gtk.Window(title=APP_TITLE)
        self.win.get_style_context().add_class("gdictate-win")
        self.win.set_default_size(860, 650)
        self.win.set_position(Gtk.WindowPosition.CENTER)
        if ICON_APP.exists():
            try:
                self.win.set_icon_from_file(str(ICON_APP))
            except Exception:
                pass
        self.win.connect("delete-event", self._on_delete_event)
        self.win.connect("window-state-event", self._on_window_state)

        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.set_transition_duration(140)
        self.stack.add_titled(self._build_dictate_page(), "dictate", "Dictate")
        self.stack.add_titled(self._build_settings_page(), "settings", "Settings")
        self.stack.add_titled(self._build_history_page(), "history", "History")

        header = Gtk.HeaderBar()
        header.set_show_close_button(True)

        brand = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        if ICON_APP.exists():
            try:
                pb = GdkPixbuf.Pixbuf.new_from_file_at_scale(str(ICON_APP), 22, 22, True)
                brand.pack_start(Gtk.Image.new_from_pixbuf(pb), False, False, 0)
            except Exception:
                pass
        brand_lbl = Gtk.Label(label=APP_TITLE)
        brand_lbl.get_style_context().add_class("brand-title")
        brand.pack_start(brand_lbl, False, False, 0)
        header.pack_start(brand)

        switcher = Gtk.StackSwitcher()
        switcher.set_stack(self.stack)
        switcher.get_style_context().add_class("nav-switcher")
        header.set_custom_title(switcher)
        self.win.set_titlebar(header)

        self.win.add(self.stack)
        self.app.add_window(self.win)
        self.win.show_all()
        self.win.hide()
        try:
            self._own_windows = {self.win.get_window().get_xid()}
        except Exception:
            self._own_windows = set()

    def _build_dictate_page(self) -> Gtk.Widget:
        page = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=12,
            margin_start=18, margin_end=18, margin_top=16, margin_bottom=16,
        )

        self.status_card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.status_card.get_style_context().add_class("status-card")
        self.lbl_dot = Gtk.Label()
        self.lbl_dot.set_markup(f'<span foreground="{KIND_COLORS["idle"]}" size="large">●</span>')
        self.lbl_status = Gtk.Label(label="Starting…")
        self.lbl_status.set_xalign(0)
        self.lbl_status.set_ellipsize(Pango.EllipsizeMode.END)
        self.lbl_status.get_style_context().add_class("dictate-title")
        self.lbl_langinfo = Gtk.Label(label="")
        self.lbl_langinfo.set_xalign(1)
        self.lbl_langinfo.set_no_show_all(True)
        self.lbl_langinfo.get_style_context().add_class("lang-pill")
        self.status_card.pack_start(self.lbl_dot, False, False, 0)
        self.status_card.pack_start(self.lbl_status, True, True, 0)
        self.status_card.pack_end(self.lbl_langinfo, False, False, 0)
        page.pack_start(self.status_card, False, False, 0)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_shadow_type(Gtk.ShadowType.NONE)
        scroller.set_vexpand(True)
        scroller.set_hexpand(True)
        scroller.get_style_context().add_class("transcript-frame")
        self.textview = Gtk.TextView()
        self.textview.set_name("transcript")
        self.textview.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.textview.set_editable(False)
        self.textview.set_cursor_visible(False)
        self.textview.set_left_margin(20)
        self.textview.set_right_margin(20)
        self.textview.set_top_margin(16)
        self.textview.set_bottom_margin(16)
        self.textview.set_pixels_below_lines(6)
        self.textbuffer = self.textview.get_buffer()
        self.textbuffer.create_tag("placeholder", foreground="#64748b", style=Pango.Style.ITALIC)
        self.textbuffer.create_tag("interim", foreground="#64748b", style=Pango.Style.ITALIC)
        scroller.add(self.textview)
        page.pack_start(scroller, True, True, 0)

        bottom = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        usage_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        usage_box.set_valign(Gtk.Align.CENTER)
        usage_box.set_hexpand(True)
        self.lbl_usage = Gtk.Label(label="")
        self.lbl_usage.set_xalign(0)
        self.lbl_usage.get_style_context().add_class("dictate-dim")
        self.usage_bar = Gtk.ProgressBar()
        self.usage_bar.set_size_request(180, -1)
        self.usage_bar.set_halign(Gtk.Align.START)
        self.usage_bar.get_style_context().add_class("usage-bar")
        usage_box.pack_start(self.lbl_usage, False, False, 0)
        usage_box.pack_start(self.usage_bar, False, False, 0)

        self.btn_copy = Gtk.Button(label="Copy transcript")
        self.btn_copy.get_style_context().add_class("btn-primary")
        self.btn_copy.connect("clicked", lambda *_: self._on_copy_clicked())
        self.btn_clear = Gtk.Button(label="Clear")
        self.btn_clear.connect("clicked", lambda *_: self._on_clear_clicked())
        bottom.pack_start(usage_box, True, True, 0)
        bottom.pack_end(self.btn_clear, False, False, 0)
        bottom.pack_end(self.btn_copy, False, False, 0)
        page.pack_start(bottom, False, False, 0)

        self.lbl_hint = Gtk.Label(label="")
        self.lbl_hint.set_xalign(0)
        self.lbl_hint.set_line_wrap(True)
        self.lbl_hint.set_max_width_chars(78)
        self.lbl_hint.get_style_context().add_class("dictate-dim")
        page.pack_start(self.lbl_hint, False, False, 0)
        return page

    def _make_card(self, title: str) -> tuple[Gtk.Box, Gtk.Grid]:
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card.get_style_context().add_class("card")
        inner = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=10,
            margin_start=18, margin_end=18, margin_top=14, margin_bottom=16,
        )
        hdr = Gtk.Label(label=title)
        hdr.set_xalign(0)
        hdr.get_style_context().add_class("section-title")
        inner.pack_start(hdr, False, False, 0)
        grid = Gtk.Grid(column_spacing=16, row_spacing=10)
        grid.set_hexpand(True)
        inner.pack_start(grid, False, False, 0)
        card.pack_start(inner, True, True, 0)
        return card, grid

    def _grid_label(self, grid: Gtk.Grid, row: int, text: str, widget: Gtk.Widget) -> int:
        lbl = Gtk.Label(label=text)
        lbl.set_xalign(0)
        lbl.set_valign(Gtk.Align.CENTER)
        lbl.set_size_request(150, -1)
        lbl.get_style_context().add_class("field-label")
        widget.set_hexpand(True)
        grid.attach(lbl, 0, row, 1, 1)
        grid.attach(widget, 1, row, 1, 1)
        return row + 1

    def _dim_note(self, text: str) -> Gtk.Label:
        lbl = Gtk.Label(label=text)
        lbl.set_xalign(0)
        lbl.set_line_wrap(True)
        lbl.set_max_width_chars(70)
        lbl.set_hexpand(True)
        lbl.get_style_context().add_class("dictate-dim")
        return lbl

    def _key_placeholder(self) -> str:
        if not self.cfg.api_key.strip() and self.cfg.effective_api_key():
            return "Using GEMINI_API_KEY from the environment (leave empty to keep)"
        return "AIza…"

    def _build_settings_page(self) -> Gtk.Widget:
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_shadow_type(Gtk.ShadowType.NONE)
        scroller.set_vexpand(True)
        scroller.set_hexpand(True)
        outer.pack_start(scroller, True, True, 0)

        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=14,
            margin_start=18, margin_end=18, margin_top=16, margin_bottom=18,
        )
        scroller.add(box)

        # ---- Card 1: API key
        card_api, grid = self._make_card("Google AI Studio API Key")
        r = 0
        self.entry_key = Gtk.Entry()
        self.entry_key.set_visibility(False)
        self.entry_key.set_input_purpose(Gtk.InputPurpose.PASSWORD)
        self.entry_key.set_placeholder_text(self._key_placeholder())
        self.entry_key.set_text(self.cfg.api_key)
        self.entry_key.connect("changed", lambda *_: self._set_test_result(None, ""))
        self.entry_key.connect("activate", lambda *_: self._on_save_clicked())
        self.check_show_key = Gtk.CheckButton(label="Show")
        self.check_show_key.connect(
            "toggled", lambda b: self.entry_key.set_visibility(b.get_active())
        )
        key_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        key_row.pack_start(self.entry_key, True, True, 0)
        key_row.pack_start(self.check_show_key, False, False, 0)
        r = self._grid_label(grid, r, "API key", key_row)

        link_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        link = Gtk.LinkButton.new_with_label(
            "https://aistudio.google.com/apikey", "Get a free key at aistudio.google.com/apikey ↗"
        )
        self.btn_test = Gtk.Button(label="Test connection")
        self.btn_test.connect("clicked", lambda *_: self._on_test_connection())
        link_row.pack_start(link, False, False, 0)
        link_row.pack_end(self.btn_test, False, False, 0)
        r = self._grid_label(grid, r, "", link_row)

        self.lbl_test = Gtk.Label(label="")
        self.lbl_test.set_xalign(0)
        self.lbl_test.set_line_wrap(True)
        self.lbl_test.set_max_width_chars(70)
        self.lbl_test.set_hexpand(True)
        grid.attach(self.lbl_test, 1, r, 1, 1)
        r += 1

        note = self._dim_note(
            "Stored locally in ~/.config/gemini-dictate/config.toml (readable only by you), "
            "or set GEMINI_API_KEY in the environment. The free tier costs $0 and needs no billing; "
            "Google may use free-tier audio to improve its products, so don't dictate passwords or secrets. "
            "Tip: restrict the key to the Generative Language API in AI Studio and keep billing unlinked."
        )
        grid.attach(note, 1, r, 1, 1)
        box.pack_start(card_api, False, False, 0)

        # ---- Card 2: Shortcut & Transcription
        card_tx, grid = self._make_card("Shortcut & Transcription")
        r = 0
        self.btn_hotkey = Gtk.Button(label=hotkey_label(self.cfg.hotkey))
        self.btn_hotkey.get_style_context().add_class("btn-hotkey")
        self.btn_hotkey.set_halign(Gtk.Align.START)
        self.btn_hotkey.set_hexpand(False)
        self.btn_hotkey.set_tooltip_text("Click to choose the key you hold while speaking")
        self.btn_hotkey.connect("clicked", lambda *_: self._capture_hotkey())
        r = self._grid_label(grid, r, "Push-to-talk key", self.btn_hotkey)
        note = self._dim_note(
            "Hold to record, release to transcribe. Scroll Lock, Pause, or F1–F12 type live while you speak; "
            "Right Ctrl, Right Alt, and Right Super type on release."
        )
        grid.attach(note, 1, r, 1, 1)
        r += 1

        self.combo_lang = Gtk.ComboBoxText.new_with_entry()
        self.combo_lang.append_text("Auto-detect")
        for code in COMMON_LANGUAGES:
            self.combo_lang.append_text(code)
        if self.cfg.language:
            self.combo_lang.get_child().set_text(self.cfg.language)
        else:
            self.combo_lang.set_active(0)
        r = self._grid_label(grid, r, "Language", self.combo_lang)
        note = self._dim_note("Leave as Auto-detect, or type any supported BCP-47 code (e.g. en-US, hi-IN, ar-EG).")
        grid.attach(note, 1, r, 1, 1)
        r += 1

        self.combo_mode = Gtk.ComboBoxText()
        self.combo_mode.append("VERBATIM", "VERBATIM — exact words as spoken (default)")
        self.combo_mode.append("SMART", "SMART — removes filler words, fixes punctuation, spoken edits")
        self.combo_mode.set_active_id(self.cfg.mode)
        r = self._grid_label(grid, r, "Transcript mode", self.combo_mode)

        self.entry_vocab = Gtk.Entry()
        self.entry_vocab.set_placeholder_text("Optional: names, brands, jargon — comma separated")
        self.entry_vocab.set_text(", ".join(self.cfg.custom_vocabulary))
        r = self._grid_label(grid, r, "Custom vocabulary", self.entry_vocab)
        note = self._dim_note("Up to 1,000 terms; helps spell proper nouns and technical words correctly.")
        grid.attach(note, 1, r, 1, 1)
        box.pack_start(card_tx, False, False, 0)

        # ---- Card 3: Output & Limits
        card_out, grid = self._make_card("Output & Limits")
        r = 0
        self.check_live = Gtk.CheckButton(
            label="Type words straight into the active window (no clipboard, no Ctrl+V)"
        )
        self.check_live.set_active(bool(self.cfg.live_typing))
        r = self._grid_label(grid, r, "Direct typing", self.check_live)
        note = self._dim_note(
            "With Scroll Lock, Pause or F1–F12 words appear live in the target window while you speak "
            "and finalize on release. With Right Ctrl / Right Alt / Right Super the preview stays here "
            "while held and types on release."
        )
        grid.attach(note, 1, r, 1, 1)
        r += 1

        self.spin_budget = Gtk.SpinButton.new_with_range(1, 1440, 1)
        self.spin_budget.set_digits(0)
        self.spin_budget.set_value(self.cfg.daily_budget_minutes)
        self.spin_budget.set_halign(Gtk.Align.START)
        self.spin_budget.set_hexpand(False)
        self.spin_budget.set_tooltip_text("Maximum audio minutes sent per day; the app refuses to record after this.")
        r = self._grid_label(grid, r, "Daily budget (min)", self.spin_budget)

        self.spin_maxhold = Gtk.SpinButton.new_with_range(5, 540, 5)
        self.spin_maxhold.set_digits(0)
        self.spin_maxhold.set_value(self.cfg.max_hold_seconds)
        self.spin_maxhold.set_halign(Gtk.Align.START)
        self.spin_maxhold.set_hexpand(False)
        self.spin_maxhold.set_tooltip_text("A single hold is stopped automatically after this many seconds.")
        r = self._grid_label(grid, r, "Max hold (seconds)", self.spin_maxhold)

        self.check_autostart = Gtk.CheckButton(label="Start in the tray when I log in")
        self.check_autostart.set_active(autostart_enabled())
        r = self._grid_label(grid, r, "Startup", self.check_autostart)
        box.pack_start(card_out, False, False, 0)

        # ---- Save footer
        save_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        save_row.set_margin_top(2)
        self.btn_save = Gtk.Button(label="Save settings")
        self.btn_save.get_style_context().add_class("btn-primary")
        self.btn_save.connect("clicked", lambda *_: self._on_save_clicked())
        self.lbl_saved = Gtk.Label(label="")
        self.lbl_saved.set_xalign(0)
        self.lbl_saved.set_line_wrap(True)
        self.lbl_saved.set_hexpand(True)
        save_row.pack_start(self.btn_save, False, False, 0)
        save_row.pack_start(self.lbl_saved, True, True, 0)
        box.pack_start(save_row, False, False, 0)
        return outer

    def _build_history_page(self) -> Gtk.Widget:
        page = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=12,
            margin_start=18, margin_end=18, margin_top=16, margin_bottom=16,
        )
        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        hint = Gtk.Label(label="Recent dictations — click any entry to copy it to the clipboard.")
        hint.set_xalign(0)
        hint.set_hexpand(True)
        hint.get_style_context().add_class("dictate-dim")
        btn_clear_hist = Gtk.Button(label="Clear history")
        btn_clear_hist.connect("clicked", lambda *_: self._on_clear_history())
        top.pack_start(hint, True, True, 0)
        top.pack_end(btn_clear_hist, False, False, 0)
        page.pack_start(top, False, False, 0)

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_shadow_type(Gtk.ShadowType.NONE)
        scroller.set_vexpand(True)
        scroller.get_style_context().add_class("transcript-frame")
        self.history_list = Gtk.ListBox()
        self.history_list.get_style_context().add_class("history-list")
        self.history_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.history_list.set_activate_on_single_click(True)
        self.history_list.connect("row-activated", self._on_history_activated)
        scroller.add(self.history_list)
        page.pack_start(scroller, True, True, 0)
        return page

    def _refresh_history(self) -> None:
        for child in self.history_list.get_children():
            self.history_list.remove(child)
        self._history_items = load_history(self.cfg.history_limit)
        if not self._history_items:
            row = Gtk.ListBoxRow()
            row.set_activatable(False)
            row.set_selectable(False)
            lbl = Gtk.Label(label="No dictations yet.")
            lbl.set_margin_top(28)
            lbl.set_margin_bottom(28)
            lbl.get_style_context().add_class("dictate-dim")
            row.add(lbl)
            self.history_list.add(row)
        else:
            for item in self._history_items:
                row = Gtk.ListBoxRow()
                try:
                    ts = datetime.fromtimestamp(float(item.get("ts", 0))).strftime("%d %b %Y · %H:%M")
                except Exception:
                    ts = ""
                dur = float(item.get("duration_s", 0) or 0)
                mode = str(item.get("mode", "") or "")
                lang = str(item.get("language") or "")
                meta = f"{ts}  ·  {dur:.1f}s" + (f"  ·  {mode}" if mode else "") + (f"  ·  {lang}" if lang else "")
                lbl = Gtk.Label()
                lbl.set_markup(
                    f"<small><span foreground='#64748b'>{_markup_escape(meta)}</span></small>\n"
                    f"<span foreground='#0f172a'>{_markup_escape(str(item.get('text', '')))}</span>"
                )
                lbl.set_xalign(0)
                lbl.set_line_wrap(True)
                lbl.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
                lbl.set_max_width_chars(76)
                lbl.set_selectable(False)
                lbl.set_margin_start(14)
                lbl.set_margin_end(14)
                lbl.set_margin_top(10)
                lbl.set_margin_bottom(10)
                row.add(lbl)
                self.history_list.add(row)
        self.history_list.show_all()

    # ==================================================================== tray
    def _build_tray(self) -> None:
        if os.environ.get("GDICTATE_NO_TRAY") or AppIndicator is None:
            return  # headless test harness or system without AppIndicator
        try:
            menu = Gtk.Menu()
            open_item = Gtk.MenuItem(label=f"Open {APP_TITLE}")
            open_item.connect("activate", lambda *_: self.show_window())
            self.tray_status_item = Gtk.MenuItem(label="Idle")
            self.tray_status_item.set_sensitive(False)
            self.tray_hotkey_item = Gtk.MenuItem(
                label=f"Hold {hotkey_label(self.cfg.hotkey)} to dictate"
            )
            self.tray_hotkey_item.set_sensitive(False)
            settings_item = Gtk.MenuItem(label="Settings…")
            settings_item.connect("activate", lambda *_: self.show_settings())
            quit_item = Gtk.MenuItem(label="Quit")
            quit_item.connect("activate", lambda *_: self.quit())
            for item in (
                open_item,
                self.tray_status_item,
                self.tray_hotkey_item,
                Gtk.SeparatorMenuItem(),
                settings_item,
                Gtk.SeparatorMenuItem(),
                quit_item,
            ):
                menu.append(item)
            menu.show_all()
            self._tray_menu = menu

            ind = AppIndicator.Indicator.new(
                "gemini-dictate",
                "audio-input-microphone",
                AppIndicator.IndicatorCategory.APPLICATION_STATUS,
            )
            try:
                ind.set_icon_theme_path(str(ASSETS))
            except Exception:
                pass
            ind.set_title(APP_TITLE)
            ind.set_menu(menu)
            ind.set_status(AppIndicator.IndicatorStatus.ACTIVE)
            self.indicator = ind
            self._set_indicator("tray-idle")
        except Exception as exc:
            self.indicator = None
            print(f"Tray icon unavailable: {exc}", file=sys.stderr)

    # ============================================================ window events
    def _on_delete_event(self, *_args) -> bool:
        if self.indicator is not None or os.environ.get("GDICTATE_NO_TRAY"):
            self.win.hide()
            return True
        # Without a tray icon, hiding would leave the user with no way to
        # reopen or quit the app.
        self.quit()
        return False

    def _on_window_state(self, _widget, event) -> bool:
        if self.indicator is None or time.monotonic() < self._showing_window_until:
            return False
        try:
            if (event.changed_mask & Gdk.WindowState.ICONIFIED) and (
                event.new_window_state & Gdk.WindowState.ICONIFIED
            ):
                GLib.idle_add(self._hide_iconified)
        except Exception:
            pass
        return False

    def _hide_iconified(self) -> bool:
        if time.monotonic() < self._showing_window_until:
            return False
        try:
            self.win.hide()
        except Exception:
            pass
        return False

    def show_window(self) -> None:
        if self.win is None:
            return
        self._showing_window_until = time.monotonic() + 0.5
        self.win.deiconify()
        self.win.show()
        ts = Gdk.CURRENT_TIME
        try:
            gdk_win = self.win.get_window()
            if GdkX11 is not None and gdk_win is not None:
                ts = GdkX11.x11_get_server_time(gdk_win)
        except Exception:
            ts = Gdk.CURRENT_TIME
        self.win.present_with_time(ts)
        try:
            gdk_win = self.win.get_window()
            if self.desktop is not None and gdk_win is not None:
                self.desktop.activate_window(gdk_win.get_xid())
        except Exception:
            pass

    def show_settings(self) -> None:
        self.show_window()
        self.stack.set_visible_child_name("settings")

    # ============================================================ hotkey events
    def _on_press(self) -> None:
        if self.state != "idle" or self._hotkey_suspended or self._typing_final:
            return
        if time.monotonic() < self._hotkey_resume_at:
            return
        now = time.monotonic()
        if now < self._cooldown_until:
            return

        cfg = self.cfg
        key = cfg.effective_api_key()
        if not key:
            self._notify_once("Gemini Dictate", "No API key set. Open Settings to add your Google AI Studio key.")
            self.show_settings()
            self._set_status("error", "No API key — open Settings to add your Google AI Studio key.")
            return
        if not shutil.which("parec"):
            self._notify_once("Gemini Dictate", "parec was not found. Install pulseaudio-utils or pipewire-pulse.")
            self._set_status("error", "parec not found — audio capture is unavailable.")
            return

        remaining = self.usage.remaining(cfg.daily_budget_minutes)
        if remaining < 1.0:
            self._notify_once(
                "Gemini Dictate",
                "Daily dictation budget reached. Raise it in Settings if you need more.",
            )
            self._set_status("error", "Daily budget reached — raise it in Settings (or wait until tomorrow).")
            return

        self._down_active = True
        self._remaining_at_start = remaining
        self._target_window = self.desktop.active_window() if self.desktop else 0
        self._session_committed = ""
        self._session_interim = ""
        self._live_gen = 0
        self._live_target = 0
        # Live typing injects real key presses into the target window.  That is
        # only safe with a non-modifier shortcut (a held Right Ctrl / Alt /
        # Super would turn injected letters into shortcuts) and when the target
        # is another application.
        can_live = (
            bool(cfg.live_typing)
            and cfg.hotkey not in MODIFIER_KEYSYMS
            and bool(self._target_window)
            and self._target_window not in self._own_windows
            and self.desktop is not None
            and self.livetyper is not None
        )
        if can_live:
            gen = self.livetyper.begin(self._target_window)
            if gen:
                self._live_gen = gen
                self._live_target = self._target_window
        self.state = "armed"
        self._set_lang_badge("")
        self.render_transcript("", "", placeholder="Listening…")

        sess: LiveSession

        def on_interim(text: str, s: LiveSession) -> None:
            GLib.idle_add(self._main_cb(self._on_interim, s, text))

        def on_final(text: str, s: LiveSession) -> None:
            GLib.idle_add(self._main_cb(self._on_final, s, text))

        sess = LiveSession(
            api_key=key,
            model=cfg.model,
            language=cfg.language,
            mode=cfg.mode,
            vocabulary=list(cfg.custom_vocabulary),
            on_interim=lambda text: on_interim(text, sess),
            on_final=lambda text: on_final(text, sess),
        )
        self.session = sess
        self._arm_timer = GLib.timeout_add(int(cfg.tap_ignore_ms), self._on_arm_timeout)
        self._set_status("busy", "Connecting…")

        fut = asyncio.run_coroutine_threadsafe(sess.run(), self.loop)
        fut.add_done_callback(lambda f, s=sess: GLib.idle_add(self._main_cb(self._on_session_done, s, f)))

    def _on_arm_timeout(self) -> bool:
        self._arm_timer = 0
        try:
            if self.state != "armed" or not self._down_active or self.session is None:
                return False
            self.state = "recording"
            self.session.set_go()
            limit = min(float(self.cfg.max_hold_seconds), self._remaining_at_start)
            self._limit_timer = GLib.timeout_add(max(50, int(limit * 1000)), self._on_limit_timeout)
            self._set_status("recording", "Listening… release to transcribe")
        except Exception as exc:
            traceback.print_exc()
            self._set_status("error", f"Internal error: {exc}")
        return False

    def _on_limit_timeout(self) -> bool:
        self._limit_timer = 0
        try:
            if self.state == "recording":
                self._down_active = False  # ignore the physical release that follows
                self._finish_current(auto=True)
        except Exception as exc:
            traceback.print_exc()
        return False

    def _on_release(self) -> None:
        if not self._down_active:
            return
        self._down_active = False
        if self.state == "armed":
            # Released before the tap guard: discard silently, no audio was sent.
            if self._arm_timer:
                GLib.source_remove(self._arm_timer)
                self._arm_timer = 0
            sess, self.session = self.session, None
            if sess is not None:
                sess.abort()
            self._cancel_live()
            self.state = "idle"
            self.render_transcript("", "")
            self._set_status("idle", f"Idle — hold {hotkey_label(self.cfg.hotkey)} and speak")
        elif self.state == "recording":
            self._finish_current()

    def _finish_current(self, auto: bool = False) -> None:
        if self._limit_timer:
            GLib.source_remove(self._limit_timer)
            self._limit_timer = 0
        self.state = "finalizing"
        self._set_status(
            "finalizing",
            "Hold limit reached — finishing…" if auto else "Finishing…",
        )
        if self.session is not None:
            self.session.finish()

    def _live_desired_text(self) -> str:
        committed, interim = self._session_committed, self._session_interim
        if not committed:
            return interim
        if not interim:
            return committed
        if committed[-1].isspace() or interim[0].isspace():
            return committed + interim
        return committed + " " + interim

    def _push_live_text(self) -> None:
        if self._live_gen and self.livetyper is not None:
            self.livetyper.update(self._live_gen, self._live_desired_text())

    # ============================================================ session events
    def _on_interim(self, sess: LiveSession, text: str) -> None:
        if sess is not self.session or self.state not in ("recording", "finalizing"):
            return
        self._session_interim = text
        self.render_transcript(self._session_committed, self._session_interim)
        self._push_live_text()

    def _on_final(self, sess: LiveSession, cumulative: str) -> None:
        if sess is not self.session:
            return
        self._session_committed = cumulative
        self._session_interim = ""
        self.render_transcript(self._session_committed, "")
        # While finalizing (key already released), wait for _on_session_done()
        # to run finish() -> _sync_final() instead of queueing an interim update
        # that could race ahead and rewrite punctuation.
        if self.state != "finalizing":
            self._push_live_text()

    def _on_session_done(self, sess: LiveSession, fut) -> None:
        if sess is not self.session:
            return
        self.session = None
        self._down_active = False
        if self._arm_timer:
            GLib.source_remove(self._arm_timer)
            self._arm_timer = 0
        if self._limit_timer:
            GLib.source_remove(self._limit_timer)
            self._limit_timer = 0
        try:
            result = fut.result()
        except Exception as exc:
            result = {
                "ok": False,
                "aborted": False,
                "error": f"Unexpected error: {redact_secrets(str(exc))}",
                "duration_s": 0.0,
                "text": "",
            }

        duration = float(result.get("duration_s") or 0.0)
        self._last_duration = duration
        if duration > 0:
            self.usage.add(duration)
            self._update_usage_label()
        self.state = "idle"
        self._cooldown_until = time.monotonic() + self.cfg.min_interval_ms / 1000.0
        live_gen, live_target = self._live_gen, self._live_target or self._target_window
        self._live_gen = 0
        self._live_target = 0

        if result.get("aborted"):
            if live_gen and self.livetyper is not None:
                self.livetyper.cancel(live_gen)
            self.render_transcript("", "")
            self._set_status("idle", f"Idle — hold {hotkey_label(self.cfg.hotkey)} and speak")
            return

        if result.get("ok"):
            text = str(result.get("text") or "").strip()
            if text:
                self._last_text = text
                self._session_committed = text
                self._session_interim = ""
                self.render_transcript(text, "")
                lang = result.get("language") or self.cfg.language or ""
                self._set_lang_badge(lang)
                append_history(text, duration, self.cfg.mode, lang)
                self._refresh_history()
                target_ok = (
                    bool(self._target_window)
                    and self._target_window not in self._own_windows
                    and self.desktop is not None
                    and self.livetyper is not None
                )
                if self.cfg.live_typing and target_ok:
                    if live_gen:
                        self._set_status("ok", f"Done in {duration:.1f}s — updating text…")
                        self._typing_final = True
                        self._schedule_live_finish(live_gen, live_target, text)
                    elif self.cfg.hotkey in MODIFIER_KEYSYMS:
                        # A held modifier would have turned live letters into
                        # shortcuts, so we kept the preview in our own window and
                        # type the final text directly now that the key is up.
                        gen = self.livetyper.begin(self._target_window)
                        if gen:
                            self._set_status("ok", f"Done in {duration:.1f}s — typing text…")
                            self._typing_final = True
                            self._schedule_live_finish(gen, self._target_window, text)
                        else:
                            self._set_status("ok", f"Done in {duration:.1f}s — transcript ready")
                    else:
                        self._set_status("ok", f"Done in {duration:.1f}s — transcript ready")
                else:
                    if live_gen and self.livetyper is not None:
                        self.livetyper.cancel(live_gen)
                    self._set_status("ok", f"Done in {duration:.1f}s — transcript ready")
            else:
                self._discard_live_text(live_gen, live_target)
                self.render_transcript("", "")
                self._set_status("idle", "No speech detected — hold the key and speak.")
            return

        self._discard_live_text(live_gen, live_target)
        error = redact_secrets(str(result.get("error") or "Transcription failed."))
        self.render_transcript("", "", placeholder=error)
        self._set_status("error", error)
        self._notify("Dictation failed", error)

    # ================================================================== output
    def _copy_text(self, text: str) -> None:
        try:
            cb = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            cb.set_text(text, -1)
            cb.store()
        except Exception:
            pass

    def _cancel_live(self) -> None:
        if self._live_gen and self.livetyper is not None:
            self.livetyper.cancel(self._live_gen)
        self._live_gen = 0
        self._live_target = 0

    def _discard_live_text(self, gen: int, target: int) -> None:
        """Remove any live interim words we typed when there is no final text."""
        if gen and self.livetyper is not None:
            self._typing_final = True

            def cleared(*_args):
                GLib.idle_add(self._main_cb(self._clear_typing_final))

            try:
                self.livetyper.finish(gen, target, "", cleared)
            except Exception:
                self.livetyper.cancel(gen)
                self._typing_final = False

    def _clear_typing_final(self) -> None:
        self._typing_final = False

    def _schedule_live_finish(self, gen: int, target: int, text: str) -> None:
        """Make the target window's text match the final transcript exactly."""

        def deliver():
            self._deliver_timer = 0
            try:
                if self.livetyper is None or self.desktop is None or not target or target in self._own_windows:
                    if self.livetyper is not None:
                        self.livetyper.cancel(gen)
                    self._live_finished(False, False, "no target")
                    return False
                if not self.desktop.window_exists(target):
                    self.livetyper.cancel(gen)
                    self._live_finished(False, False, "closed")
                    return False
                if self.desktop.active_window() != target:
                    self.desktop.activate_window(target)
                    self._deliver_timer = GLib.timeout_add(180, do_finish)
                else:
                    do_finish()
            except Exception:
                traceback.print_exc()
                if self.livetyper is not None:
                    self.livetyper.cancel(gen)
                self._live_finished(False, False, "error")
            return False

        def do_finish():
            self._deliver_timer = 0

            def done(typed_any: bool, synced: bool, error):
                GLib.idle_add(self._main_cb(self._live_finished, typed_any, synced, error))

            try:
                if self.livetyper is not None:
                    self.livetyper.finish(gen, target, text, done)
            except Exception as exc:
                self._live_finished(False, False, str(exc))
            return False

        if self._deliver_timer:
            GLib.source_remove(self._deliver_timer)
        self._deliver_timer = GLib.timeout_add(120, deliver)

    def _live_finished(self, typed_any: bool, synced: bool, error) -> None:
        self._typing_final = False
        # The transcript already lives in the app window; if the target could
        # not be updated we deliberately do NOT touch the clipboard or send a
        # paste shortcut — the user can select/copy manually if wanted.
        if synced:
            self._set_status("ok", f"Done in {self._last_duration:.1f}s — typed into the active window")
        elif typed_any:
            self._set_status(
                "ok",
                f"Done in {self._last_duration:.1f}s — some text was typed; the full transcript is in Gemini Dictate",
            )
        else:
            self._set_status("ok", f"Done in {self._last_duration:.1f}s — transcript ready in Gemini Dictate")

    # ================================================================= buttons
    def _on_copy_clicked(self) -> None:
        text = self._session_committed.strip()
        if not text:
            self._set_status("idle", "Nothing to copy yet.")
            return
        self._copy_text(text)
        self._set_status("ok", "Transcript copied to clipboard.")

    def _on_clear_clicked(self) -> None:
        if self.state != "idle":
            return
        self._session_committed = ""
        self._session_interim = ""
        self.render_transcript("", "")
        self._set_status("idle", f"Idle — hold {hotkey_label(self.cfg.hotkey)} and speak")

    def _on_clear_history(self) -> None:
        clear_history()
        self._refresh_history()
        self._set_status("idle", "History cleared.")

    def _on_history_activated(self, _listbox, row) -> None:
        try:
            idx = row.get_index()
            if 0 <= idx < len(self._history_items):
                text = str(self._history_items[idx].get("text", ""))
                if text:
                    self._copy_text(text)
                    self._last_text = text
                    self._set_status("ok", "History entry copied to clipboard.")
        except Exception:
            pass

    # ================================================================= settings
    def _set_test_result(self, ok: bool | None, message: str) -> None:
        if ok is None:
            self.lbl_test.set_markup("")
            return
        color = "#2e7d32" if ok else "#d32f2f"
        self.lbl_test.set_markup(
            f'<span foreground="{color}">{_markup_escape(message)}</span>'
        )

    def _on_test_connection(self) -> None:
        key = self.entry_key.get_text().strip() or self.cfg.effective_api_key()
        if not key:
            self._set_test_result(False, "Enter an API key first.")
            return
        if any(ch.isspace() for ch in key):
            self._set_test_result(False, "The API key must not contain spaces.")
            return
        self.btn_test.set_sensitive(False)
        self.lbl_test.set_markup('<span foreground="#8a8a8a">Testing connection…</span>')
        fut = asyncio.run_coroutine_threadsafe(test_connection(key, self.cfg.model), self.loop)
        fut.add_done_callback(lambda f: GLib.idle_add(self._main_cb(self._test_done, f)))

    def _test_done(self, fut) -> None:
        self.btn_test.set_sensitive(True)
        try:
            ok, msg = fut.result()
        except Exception as exc:
            ok, msg = False, str(exc)
        self._set_test_result(ok, msg)

    def _capture_hotkey(self) -> None:
        dlg = Gtk.Dialog(title="Choose push-to-talk key", transient_for=self.win, modal=True)
        dlg.get_style_context().add_class("gdictate-dialog")
        dlg.add_button("Cancel", Gtk.ResponseType.CANCEL)
        dlg.set_default_size(430, 150)
        area = dlg.get_content_area()
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=10,
            margin_start=18, margin_end=18, margin_top=18, margin_bottom=12,
        )
        area.add(box)
        title = Gtk.Label()
        title.set_markup("<b>Press the key you want to hold to dictate</b>")
        title.set_xalign(0)
        box.pack_start(title, False, False, 0)
        info = Gtk.Label(
            label="Prefer right-side keys (Right Ctrl, Right Alt, Right Super) or function keys (F1–F12)."
        )
        info.set_xalign(0)
        info.set_line_wrap(True)
        info.set_max_width_chars(50)
        info.get_style_context().add_class("dictate-dim")
        box.pack_start(info, False, False, 0)
        msg = Gtk.Label(label="")
        msg.set_xalign(0)
        msg.set_line_wrap(True)
        msg.set_max_width_chars(50)
        box.pack_start(msg, False, False, 0)
        box.show_all()
        chosen = {"name": None}

        def on_key(_widget, event) -> bool:
            keyval = event.keyval
            name = Gdk.keyval_name(keyval)
            if keyval == Gdk.KEY_Escape:
                dlg.response(Gtk.ResponseType.CANCEL)
                return True
            if not name:
                return True
            if name not in SAFE_KEYSYMS:
                if name in ("Control_L", "Alt_L", "Shift_L", "Super_L"):
                    msg.set_markup(
                        '<span foreground="#d32f2f">Use the right-side key instead (e.g. Right Ctrl) — '
                        "left-side modifiers are used in normal shortcuts.</span>"
                    )
                else:
                    msg.set_markup(
                        '<span foreground="#d32f2f">That key is not allowed. Choose Right Ctrl, Right Alt, '
                        "Right Super, F1–F12, Pause or Scroll Lock.</span>"
                    )
                return True
            try:
                if not XK.string_to_keysym(name):
                    raise ValueError(name)
            except Exception:
                msg.set_markup('<span foreground="#d32f2f">This key cannot be used.</span>')
                return True
            chosen["name"] = name
            dlg.response(Gtk.ResponseType.OK)
            return True

        dlg.connect("key-press-event", on_key)
        dlg.show_all()
        # Pressing the current shortcut to re-select it must not start a dictation.
        self._hotkey_suspended = True
        try:
            response = dlg.run()
        finally:
            self._hotkey_suspended = False
            self._hotkey_resume_at = time.monotonic() + 0.45
        dlg.destroy()
        if response == Gtk.ResponseType.OK and chosen["name"]:
            self._apply_hotkey(chosen["name"])

    def _apply_hotkey(self, name: str) -> None:
        if name not in SAFE_KEYSYMS:
            return
        try:
            if self.hotkey is not None:
                self.hotkey.set_hotkey(name)
        except Exception as exc:
            self._set_status("error", f"Could not register shortcut: {exc}")
            return
        self.cfg.hotkey = name
        try:
            self.cfg.save()
        except Exception as exc:
            self._set_status("error", f"Could not save settings: {exc}")
            return
        self._update_static_labels()
        if self.tray_hotkey_item is not None:
            self.tray_hotkey_item.set_label(f"Hold {hotkey_label(name)} to dictate")
        self.lbl_saved.set_markup(
            f'<span foreground="#2e7d32">Shortcut set to “Hold {_markup_escape(hotkey_label(name))}”. Saved.</span>'
        )
        if self.state == "idle":
            self.render_transcript("", "")
            self._set_status("ok", f"Shortcut set to “Hold {hotkey_label(name)}”.")

    def _on_save_clicked(self) -> None:
        cfg = self.cfg
        lang = (self.combo_lang.get_active_text() or "").strip()
        if lang.lower() in ("auto-detect", "auto"):
            lang = ""
        if lang and not LANGUAGE_RE.match(lang):
            self.lbl_saved.set_markup(
                '<span foreground="#d32f2f">Language must be a BCP-47 code such as en-US, '
                "or empty / Auto-detect.</span>"
            )
            return
        key = self.entry_key.get_text().strip()
        if any(ch.isspace() for ch in key):
            self.lbl_saved.set_markup('<span foreground="#d32f2f">The API key must not contain spaces.</span>')
            return
        vocab = [v.strip() for v in self.entry_vocab.get_text().split(",") if v.strip()][:1000]

        cfg.api_key = key
        self.entry_key.set_placeholder_text(self._key_placeholder())
        cfg.language = lang
        cfg.mode = self.combo_mode.get_active_id() or "VERBATIM"
        cfg.custom_vocabulary = vocab
        cfg.live_typing = bool(self.check_live.get_active())
        cfg.daily_budget_minutes = int(self.spin_budget.get_value())
        cfg.max_hold_seconds = int(self.spin_maxhold.get_value())
        try:
            cfg.save()
        except Exception as exc:
            self.lbl_saved.set_markup(
                f'<span foreground="#d32f2f">Could not save settings: {_markup_escape(str(exc))}</span>'
            )
            return

        want_autostart = bool(self.check_autostart.get_active())
        try:
            if want_autostart != autostart_enabled():
                set_autostart(want_autostart, script=ROOT / "dictate.py", icon=ICON_APP)
        except Exception as exc:
            self.lbl_saved.set_markup(
                f'<span foreground="#d32f2f">Settings saved, but autostart could not be updated: '
                f"{_markup_escape(str(exc))}</span>"
            )
            return

        self._update_static_labels()
        self._update_usage_label()
        if self.state == "idle":
            self.render_transcript("", "")
            if cfg.effective_api_key():
                self._set_status("ok", f"Settings saved — hold {hotkey_label(cfg.hotkey)} and speak.")
            else:
                self._set_status("error", "Settings saved, but no API key is set yet.")
        self.lbl_saved.set_markup('<span foreground="#2e7d32">Settings saved.</span>')

    # ================================================================== shutdown
    def shutdown(self) -> None:
        for attr in ("_arm_timer", "_limit_timer", "_deliver_timer"):
            timer = getattr(self, attr, 0)
            if timer:
                try:
                    GLib.source_remove(timer)
                except Exception:
                    pass
                setattr(self, attr, 0)
        if self.session is not None:
            try:
                self.session.abort()
            except Exception:
                pass
            self.session = None
        if self.livetyper is not None:
            try:
                self.livetyper.cancel()
                self.livetyper.shutdown()
            except Exception:
                pass
        if self.indicator is not None and AppIndicator is not None:
            try:
                self.indicator.set_status(AppIndicator.IndicatorStatus.PASSIVE)
            except Exception:
                pass
        if self.desktop is not None:
            try:
                self.desktop.close()
            except Exception:
                pass
        try:
            self.loop.call_soon_threadsafe(self.loop.stop)
        except Exception:
            pass

    def quit(self) -> None:
        self.app.quit()


class DictateApplication(Gtk.Application):
    def __init__(self, start_hidden: bool = False) -> None:
        super().__init__(application_id=APP_ID, flags=0)
        self.start_hidden = start_hidden
        self.controller: Controller | None = None

    def do_activate(self) -> None:
        if self.controller is None:
            self.hold()
            self.controller = Controller(self)
            self.connect("shutdown", lambda *_: self.controller.shutdown() if self.controller else None)
            self.controller.start()
            show = (not self.start_hidden) or (
                self.controller.indicator is None and not os.environ.get("GDICTATE_NO_TRAY")
            )
            self.start_hidden = False
        else:
            show = True
        if show:
            self.controller.show_window()

    def do_startup(self) -> None:
        Gtk.Application.do_startup(self)
        GLib.set_prgname("gemini-dictate")
        GLib.set_application_name(APP_TITLE)
