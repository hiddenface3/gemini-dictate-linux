"""Global push-to-talk key listener on X11 using the XRecord extension.

XRecord reports key events from every client without grabbing the key, so
holding Right Ctrl does not interfere with normal typing or shortcuts.
Auto-repeat is filtered with a short release debounce.
"""

from __future__ import annotations

import threading
import time

from Xlib import X, XK, display
from Xlib.ext import record
from Xlib.protocol import rq

RELEASE_DEBOUNCE_S = 0.045


class HotkeyListener(threading.Thread):
    def __init__(self, keysym_name: str, on_press, on_release, on_error=None) -> None:
        super().__init__(name="hotkey-listener", daemon=True)
        self._on_press = on_press
        self._on_release = on_release
        self._on_error = on_error
        self._lock = threading.Lock()
        self._keycode = 0
        self._down = False
        self._gen = 0
        self._timer: threading.Timer | None = None
        # Key events already in flight while the shortcut is being changed must
        # not be matched against the new key (e.g. pressing F10 to pick F10).
        self._ignore_until = 0.0
        self.set_hotkey(keysym_name)

    # -------------------------------------------------------------- key mapping
    def set_hotkey(self, keysym_name: str) -> None:
        keysym = XK.string_to_keysym(keysym_name)
        if not keysym:
            raise ValueError(f"Unknown key name: {keysym_name}")
        tmp = display.Display()
        try:
            keycode = tmp.keysym_to_keycode(keysym)
        finally:
            try:
                tmp.close()
            except Exception:
                pass
        if not keycode:
            raise ValueError(f"No keyboard key produces {keysym_name}")
        with self._lock:
            self._keycode = keycode
            self._down = False
            self._gen += 1
            self._ignore_until = time.monotonic() + 0.35
            self._cancel_timer_locked()

    # -------------------------------------------------------------------- thread
    def run(self) -> None:
        try:
            local = display.Display()
            local.set_error_handler(lambda *args: None)
            ctrl = display.Display()
            ctrl.set_error_handler(lambda *args: None)
            if not ctrl.has_extension("RECORD"):
                raise RuntimeError("X11 RECORD extension is not available on this display")
            parse_display = local.display

            def callback(reply) -> None:
                if reply.category == record.StartOfData:
                    return
                if reply.client_swapped or not reply.data:
                    return
                data = reply.data
                while data:
                    try:
                        event, data = rq.EventField(None).parse_binary_value(
                            data, parse_display, None, None
                        )
                    except Exception:
                        break
                    if getattr(event, "send_event", False):
                        continue
                    if event.type == X.KeyPress:
                        self._handle_press(int(event.detail))
                    elif event.type == X.KeyRelease:
                        self._handle_release(int(event.detail))

            ctx = ctrl.record_create_context(
                0,
                [record.AllClients],
                [
                    {
                        "core_requests": (0, 0),
                        "core_replies": (0, 0),
                        "ext_requests": (0, 0, 0, 0),
                        "ext_replies": (0, 0, 0, 0),
                        "delivered_events": (0, 0),
                        "device_events": (X.KeyPress, X.KeyRelease),
                        "errors": (0, 0),
                        "client_started": False,
                        "client_died": False,
                    }
                ],
            )
            ctrl.record_enable_context(ctx, callback)  # blocks until context disabled
        except Exception as exc:  # pragma: no cover - depends on X server
            if self._on_error is not None:
                self._on_error(str(exc))

    # ------------------------------------------------------------------ handlers
    def _handle_press(self, detail: int) -> None:
        with self._lock:
            if detail != self._keycode or time.monotonic() < self._ignore_until:
                return
            self._gen += 1
            self._cancel_timer_locked()
            first = not self._down
            self._down = True
        if first:
            self._on_press()

    def _handle_release(self, detail: int) -> None:
        with self._lock:
            if detail != self._keycode or not self._down:
                return
            self._gen += 1
            gen = self._gen
            self._cancel_timer_locked()
            timer = threading.Timer(RELEASE_DEBOUNCE_S, self._release_fired, args=(gen,))
            timer.daemon = True
            self._timer = timer
            timer.start()

    def _release_fired(self, gen: int) -> None:
        with self._lock:
            if gen != self._gen or not self._down:
                return
            self._down = False
            self._timer = None
        self._on_release()

    def _cancel_timer_locked(self) -> None:
        if self._timer is not None:
            try:
                self._timer.cancel()
            except Exception:
                pass
            self._timer = None
