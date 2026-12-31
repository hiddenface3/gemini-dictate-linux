"""X11 helpers: active window tracking, window activation and live typing of
the transcript directly into the focused window via XTest.

The app never copies the transcript to the clipboard and never sends Ctrl+V;
text reaches the target window only as ordinary typed keystrokes.  Keystrokes
are paced like human typing so input methods (IBus), WebKitGTK/Chromium-based
editors and Electron apps keep the characters in order.
"""

from __future__ import annotations

import re
import threading
import time
import unicodedata

from Xlib import X, XK, Xatom, display, protocol
from Xlib.ext import xtest


def common_prefix_len(a: str, b: str) -> int:
    """Length of the common prefix of a and b, never splitting a combining sequence."""
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    while 0 < i < len(b) and unicodedata.combining(b[i]):
        i -= 1
    return i


_WORD_RE = re.compile(r"\w+", re.UNICODE)

# Never erase more than this many characters of already-typed text just because
# Gemini tweaked an early word or punctuation mark in a long paragraph.
MAX_REWRITE_TAIL = 45


def _sanitize_typeable(text: str) -> str:
    """Strip non-typeable control characters so `_typed` matches on-screen length."""
    if not text:
        return ""
    return "".join(
        ch for ch in text
        if ch in ("\n", "\t") or (ord(ch) >= 0x20 and not (0x7F <= ord(ch) < 0xA0))
    )


def _find_tail_anchor(
    t_words: list[re.Match[str]],
    f_words: list[re.Match[str]],
    typed: str,
) -> tuple[int, int] | None:
    """Find the rightmost matching word sequence near the end of `typed` inside `final`.

    Returns ``(t_end_idx, f_end_idx)`` (indices of the last matched word in
    `t_words` and `f_words`) such that erasing after `t_words[t_end_idx]` deletes
    at most ``MAX_REWRITE_TAIL`` characters.  Returns ``None`` if no reliable
    anchor exists.
    """
    t_norm = [m.group(0).casefold() for m in t_words]
    f_norm = [m.group(0).casefold() for m in f_words]
    n_t = len(t_norm)
    n_f = len(f_norm)
    if n_t == 0 or n_f == 0:
        return None

    # Try 3-word, 2-word, then 1-word (only when very close to end) anchors
    # scanning backwards from the end of `typed` within MAX_REWRITE_TAIL.
    for span in (3, 2, 1):
        if n_t < span or n_f < span:
            continue
        min_t_end = n_t - 1 if span == 1 else span - 1
        for t_end in range(n_t - 1, min_t_end - 1, -1):
            tail_chars = len(typed) - t_words[t_end].end()
            if tail_chars > MAX_REWRITE_TAIL:
                break
            if span == 1 and len(t_norm[t_end]) < 4:
                continue  # avoid anchoring on tiny words like "a" or "to"
            needle = t_norm[t_end - span + 1 : t_end + 1]
            # Search from the right side of `final` so repeated phrases match
            # the latest occurrence rather than an earlier sentence.
            for f_end in range(n_f - 1, span - 2, -1):
                if f_norm[f_end - span + 1 : f_end + 1] == needle:
                    return (t_end, f_end)
    return None


def plan_final_merge(typed: str, final: str) -> tuple[int, str]:
    """Plan how to turn live-typed `typed` text into the final transcript.

    Returns ``(cut, suffix)``: keep ``typed[:cut]``, then type ``suffix``.
    ``cut == len(typed)`` means nothing is deleted (append-only).

    Gemini's interim hypotheses omit commas/apostrophes and occasionally revise
    a word near the start of a long sentence once more context arrives.
    Rewriting the whole paragraph from an early comma or early word change would
    make the entire text vanish and retype slowly, so:
      * Cosmetic differences (punctuation, case, spacing) are skipped.
      * Divergences near the recent tail (<= MAX_REWRITE_TAIL chars) are
        corrected in place cleanly.
      * Early divergences in long text anchor on the matching tail words so
        already-typed text stays put and only new trailing words are appended.
    """
    if typed == final:
        return (len(typed), "")
    if not typed:
        return (0, final)
    if not final:
        return (0, "")
    if final.startswith(typed):
        return (len(typed), final[len(typed):])

    t_words = list(_WORD_RE.finditer(typed))
    f_words = list(_WORD_RE.finditer(final))
    if not t_words:
        return (0, final)
    j = 0
    while j < len(t_words) and j < len(f_words):
        if t_words[j].group(0).casefold() != f_words[j].group(0).casefold():
            break
        j += 1
    if j == len(t_words):
        if j < len(f_words):
            # All typed words match; the final transcript just has more words.
            start = f_words[j].start()
            suffix = final[start:]
            if typed and not typed[-1].isspace() and suffix and not suffix[0].isspace():
                suffix = " " + suffix
            return (len(typed), suffix)
        # Same words, only punctuation/case/spacing differs.  Keep what is
        # already on screen; at most append final trailing punctuation.
        t_tail = typed[t_words[-1].end():]
        f_tail = final[f_words[-1].end():]
        if f_tail and (not t_tail or f_tail.startswith(t_tail)) and len(f_tail) > len(t_tail):
            return (len(typed), f_tail[len(t_tail):])
        return (len(typed), "")

    # The words diverged at index j.
    cut = t_words[j].start()
    delete_len = len(typed) - cut
    if delete_len <= MAX_REWRITE_TAIL:
        # Recent tail correction: replace cleanly from the first differing word.
        if j < len(f_words):
            suffix = final[f_words[j].start():]
        else:
            suffix = ""
            while cut > 0 and typed[cut - 1].isspace():
                cut -= 1
        return (cut, suffix)

    # Early divergence in a long utterance: anchor on the matching tail words
    # instead of backspacing the entire paragraph.
    anchor = _find_tail_anchor(t_words, f_words, typed)
    if anchor is not None:
        t_end, f_end = anchor
        if t_end == len(t_words) - 1:
            if f_end + 1 < len(f_words):
                suffix = final[f_words[f_end + 1].start():]
                if typed and not typed[-1].isspace() and suffix and not suffix[0].isspace():
                    suffix = " " + suffix
                return (len(typed), suffix)
            t_tail = typed[t_words[-1].end():]
            f_tail = final[f_words[f_end].end():]
            if f_tail and (not t_tail or f_tail.startswith(t_tail)) and len(f_tail) > len(t_tail):
                return (len(typed), f_tail[len(t_tail):])
            return (len(typed), "")
        # Replace only the short tail after the matched anchor word.
        anchor_cut = t_words[t_end + 1].start()
        if f_end + 1 < len(f_words):
            return (anchor_cut, final[f_words[f_end + 1].start():])
        while anchor_cut > 0 and typed[anchor_cut - 1].isspace():
            anchor_cut -= 1
        return (anchor_cut, "")

    # No tail anchor found and erasing would wipe a long paragraph: leave
    # already-typed text intact (the exact transcript stays in Gemini Dictate).
    return (len(typed), "")


def plan_live_merge(typed: str, text: str) -> tuple[int, str]:
    """Plan an incremental live-typing edit while the user is still speaking.

    Uses fast character-level append/tail-edit when only a small recent tail
    changed (e.g. ``"hel"`` -> ``"hello"`` or ``"wrnog"`` -> ``"wrong"``), and
    falls back to ``plan_final_merge`` so cosmetic punctuation/case changes or
    early-word revisions never wipe the whole paragraph mid-speech.
    """
    if typed == text:
        return (len(typed), "")
    if not typed:
        return (0, text)
    if not text:
        return (len(typed), "")  # never wipe live text on an empty interim
    if text.startswith(typed):
        return (len(typed), text[len(typed):])
    n = common_prefix_len(typed, text)
    if len(typed) - n <= 20:
        return (n, text[n:])
    return plan_final_merge(typed, text)


class Desktop:
    def __init__(self) -> None:
        self.d = display.Display()
        self.d.set_error_handler(lambda *args: None)  # ignore BadWindow etc.
        self.root = self.d.screen().root
        self._atom_active = self.d.intern_atom("_NET_ACTIVE_WINDOW")
        self._atom_ts = self.d.intern_atom("_GDICTATE_TS")
        self._ts_win = None
        try:
            self._ts_win = self.root.create_window(
                0, 0, 1, 1, 0, 0, X.InputOnly, X.CopyFromParent,
                event_mask=X.PropertyChangeMask,
            )
            self.d.sync()
        except Exception:
            self._ts_win = None

    def _server_time(self) -> int:
        """Obtain the current X11 server timestamp to avoid Muffin timestamp-0 warnings."""
        if self._ts_win is None:
            return X.CurrentTime
        try:
            self._ts_win.change_property(self._atom_ts, Xatom.STRING, 8, b"")
            self.d.flush()
            deadline = time.monotonic() + 0.15
            while time.monotonic() < deadline:
                if self.d.pending_events():
                    ev = self.d.next_event()
                    if getattr(ev, "type", 0) == X.PropertyNotify and getattr(ev, "atom", 0) == self._atom_ts:
                        return int(ev.time)
                else:
                    time.sleep(0.002)
        except Exception:
            pass
        return X.CurrentTime

    # ------------------------------------------------------------- active window
    def active_window(self) -> int:
        try:
            prop = self.root.get_full_property(self._atom_active, X.AnyPropertyType)
            if prop is not None and len(prop.value) >= 1:
                return int(prop.value[0])
        except Exception:
            pass
        return 0

    def window_exists(self, wid: int) -> bool:
        if not wid:
            return False
        try:
            obj = self.d.create_resource_object("window", int(wid))
            obj.get_attributes()
            return True
        except Exception:
            return False

    def activate_window(self, wid: int) -> bool:
        """Ask the window manager (Muffin) to focus a window and also set input focus."""
        if not wid:
            return False
        try:
            ts = self._server_time()
            win = self.d.create_resource_object("window", int(wid))
            ev = protocol.event.ClientMessage(
                window=win,
                client_type=self._atom_active,
                data=(32, [2, ts, 0, 0, 0]),
            )
            self.root.send_event(
                ev, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask
            )
            self.d.sync()
            try:
                win.set_input_focus(X.RevertToParent, ts)
                self.d.sync()
            except Exception:
                pass
            return True
        except Exception:
            return False

    def close(self) -> None:
        try:
            if self._ts_win is not None:
                self._ts_win.destroy()
        except Exception:
            pass
        try:
            self.d.close()
        except Exception:
            pass


class XTextTyper:
    """Type arbitrary text into whatever window has X input focus (XTest).

    Printable ASCII from the current layout is sent through its normal keycode
    (with Shift when needed).  Every other character is typed by temporarily
    mapping an unused keycode to that character's Unicode keysym — the same
    technique xdotool uses, so it works for any language.

    Pacing matters more than raw speed: injecting keys every few milliseconds
    makes IBus and browser/Electron editors reorder characters, drop Shift or
    coalesce edits.  The pauses below are deliberately close to fast human
    typing; the live-typing worker still keeps up with speech comfortably.
    """

    CHAR_PAUSE = 0.014        # gap after each character
    KEY_HOLD = 0.004          # key down -> key up
    SHIFT_PAUSE = 0.007       # settle time after Shift press and after Shift release
    BACKSPACE_HOLD = 0.003    # Backspace down -> up
    BACKSPACE_PAUSE = 0.007   # gap after each Backspace
    UNICODE_SETTLE = 0.060    # let clients process MappingNotify
    RESTORE_SETTLE = 0.025

    def __init__(self, d: display.Display | None = None) -> None:
        self._own_display = d is None
        self.d = d or display.Display()
        self.d.set_error_handler(lambda *args: None)
        self._kc_shift = self.d.keysym_to_keycode(XK.string_to_keysym("Shift_L")) or 0
        self._kc_backspace = self.d.keysym_to_keycode(XK.string_to_keysym("BackSpace")) or 0
        self._kc_return = self.d.keysym_to_keycode(XK.string_to_keysym("Return")) or 0
        self._kc_tab = self.d.keysym_to_keycode(XK.string_to_keysym("Tab")) or 0
        self._direct: dict[str, tuple[int, bool]] = {}
        self._spare = 0
        self._spare_orig: list[int] = [0, 0, 0, 0]
        self._remapped = False
        self._scan_layout()

    def refresh_layout(self) -> None:
        """Re-read the active X11 keyboard mapping (handles OS layout switches)."""
        self._restore_spare()
        self._direct.clear()
        self._kc_shift = self.d.keysym_to_keycode(XK.string_to_keysym("Shift_L")) or 0
        self._kc_backspace = self.d.keysym_to_keycode(XK.string_to_keysym("BackSpace")) or 0
        self._kc_return = self.d.keysym_to_keycode(XK.string_to_keysym("Return")) or 0
        self._kc_tab = self.d.keysym_to_keycode(XK.string_to_keysym("Tab")) or 0
        self._scan_layout()

    def _scan_layout(self) -> None:
        try:
            mapping = self.d.get_keyboard_mapping(8, 248)
        except Exception:
            mapping = []
        spare_candidates: list[int] = []
        for idx, syms in enumerate(mapping):
            kc = 8 + idx
            ints = [int(s) for s in syms]
            if not ints or all(s == 0 for s in ints):
                if kc >= 9:  # keycode 8 is reserved for odd layouts
                    spare_candidates.append(kc)
                continue
            for level, sym in enumerate(ints[:2]):
                if 0x20 <= sym <= 0x7E:
                    ch = chr(sym)
                    prev = self._direct.get(ch)
                    if prev is None or (prev[1] and level == 0):
                        self._direct[ch] = (kc, level == 1)
        if spare_candidates:
            self._spare = spare_candidates[-1]
        else:
            self._spare = 248
        try:
            orig = self.d.get_keyboard_mapping(self._spare, 1)
            self._spare_orig = [int(s) for s in orig[0]][:4] if orig else [0, 0, 0, 0]
            while len(self._spare_orig) < 4:
                self._spare_orig.append(0)
        except Exception:
            self._spare_orig = [0, 0, 0, 0]

    # ------------------------------------------------------------------ helpers
    def _key(self, kc: int, shift: bool = False, pause: float | None = None) -> None:
        """Send one complete keystroke (with Shift if needed), then pause."""
        if not kc:
            return
        pause = self.CHAR_PAUSE if pause is None else pause
        if shift and self._kc_shift:
            self.d.xtest_fake_input(X.KeyPress, self._kc_shift)
            self.d.sync()
            if self.SHIFT_PAUSE:
                time.sleep(self.SHIFT_PAUSE)
        self.d.xtest_fake_input(X.KeyPress, kc)
        self.d.sync()
        if self.KEY_HOLD:
            time.sleep(self.KEY_HOLD)
        self.d.xtest_fake_input(X.KeyRelease, kc)
        self.d.sync()
        if shift and self._kc_shift:
            if self.SHIFT_PAUSE:
                time.sleep(self.SHIFT_PAUSE)
            self.d.xtest_fake_input(X.KeyRelease, self._kc_shift)
            self.d.sync()
        if pause:
            time.sleep(pause)

    def _type_unicode(self, ch: str) -> None:
        cp = ord(ch)
        keysym = cp if cp < 0x100 else (0x01000000 | cp)
        syms = [keysym, keysym, keysym, keysym]
        self.d.change_keyboard_mapping(self._spare, [syms])
        self.d.sync()
        self._remapped = True
        # Give clients (and IBus) time to process the MappingNotify.
        time.sleep(self.UNICODE_SETTLE)
        self._key(self._spare)

    def _restore_spare(self) -> None:
        if not self._remapped:
            return
        try:
            self.d.change_keyboard_mapping(self._spare, [self._spare_orig])
            self.d.sync()
            time.sleep(self.RESTORE_SETTLE)
        except Exception:
            pass
        self._remapped = False

    # -------------------------------------------------------------------- public
    def type_text(self, text: str, abort=None) -> int:
        """Type `text`; returns how many leading characters were actually sent.

        `abort` is polled between characters; if it returns True the remaining
        characters are skipped (the current key press is always completed so a
        modifier is never left stuck down).
        """
        typed = 0
        try:
            for ch in text:
                if abort is not None and abort():
                    break
                if ch == "\n":
                    self._key(self._kc_return)
                elif ch == "\t":
                    self._key(self._kc_tab)
                else:
                    mapped = self._direct.get(ch)
                    if mapped is not None:
                        self._key(mapped[0], shift=mapped[1])
                    elif ord(ch) >= 0x20 and not (0x7F <= ord(ch) < 0xA0):
                        if not self._spare:
                            continue
                        self._type_unicode(ch)
                    else:
                        continue
                typed += 1
        finally:
            self._restore_spare()
        return typed

    def backspace(self, count: int, abort=None) -> int:
        """Send up to `count` Backspace keystrokes; returns how many were sent."""
        if not self._kc_backspace or count <= 0:
            return 0
        sent = 0
        for _ in range(count):
            if abort is not None and abort():
                break
            self.d.xtest_fake_input(X.KeyPress, self._kc_backspace)
            self.d.sync()
            if self.BACKSPACE_HOLD:
                time.sleep(self.BACKSPACE_HOLD)
            self.d.xtest_fake_input(X.KeyRelease, self._kc_backspace)
            self.d.sync()
            if self.BACKSPACE_PAUSE:
                time.sleep(self.BACKSPACE_PAUSE)
            sent += 1
        return sent

    def close(self) -> None:
        if self._own_display:
            try:
                self._restore_spare()
                self.d.close()
            except Exception:
                pass


class LiveTyper(threading.Thread):
    """Worker thread that mirrors the live transcript into the target window.

    The GTK thread posts "show this text now" updates; the worker computes the
    smallest edit (Backspace over the changed tail + type the new suffix) and
    sends it with paced XTest keystrokes — only while the original target
    window still has focus, so words can never leak into a different
    application.

    A newer update (or the final text) interrupts an in-flight interim edit
    between keystrokes: the worker records exactly what was typed and moves on
    to the newest text instead of wasting time typing stale hypotheses.
    """

    REVISION_SETTLE = 0.35  # let speculative interim corrections settle first

    def __init__(self) -> None:
        super().__init__(name="live-typer", daemon=True)
        self._cv = threading.Condition()
        self._cmd: tuple | None = None
        self._gen = 0
        self._target = 0
        self._active_gen = 0
        self._typed = ""
        self._stop = False
        self._typer: XTextTyper | None = None
        self._root = None
        self._atom_active = None

    # --------------------------------------------------------- GTK-thread API
    def begin(self, target: int) -> int:
        with self._cv:
            self._gen += 1
            self._cmd = None
            self._target = int(target or 0)
            return self._gen

    def update(self, gen: int, text: str) -> None:
        with self._cv:
            if gen != self._gen:
                return
            if self._cmd is not None and self._cmd[0] == "finish":
                return  # never drop / override the final text
            self._cmd = ("update", gen, text)
            self._cv.notify()

    def finish(self, gen: int, target: int, text: str, on_done=None) -> None:
        rejected = False
        with self._cv:
            if self._stop or gen != self._gen:
                rejected = True
            else:
                self._cmd = ("finish", gen, int(target or 0), text, on_done)
                self._cv.notify()
        if rejected and on_done is not None:
            try:
                on_done(False, False, "cancelled")
            except Exception:
                pass

    def cancel(self, gen: int | None = None) -> None:
        dropped_done = None
        with self._cv:
            if gen is None or gen == self._gen:
                if self._cmd is not None and self._cmd[0] == "finish":
                    dropped_done = self._cmd[4]
                self._gen += 1
                self._cmd = None
        if dropped_done is not None:
            try:
                dropped_done(False, False, "cancelled")
            except Exception:
                pass

    def shutdown(self) -> None:
        dropped_done = None
        with self._cv:
            self._stop = True
            if self._cmd is not None and self._cmd[0] == "finish":
                dropped_done = self._cmd[4]
            self._cmd = None
            self._cv.notify()
        if dropped_done is not None:
            try:
                dropped_done(False, False, "shutdown")
            except Exception:
                pass

    # ---------------------------------------------------------- worker thread
    def _active_window(self) -> int:
        try:
            prop = self._root.get_full_property(self._atom_active, X.AnyPropertyType)
            if prop is not None and len(prop.value) >= 1:
                return int(prop.value[0])
        except Exception:
            pass
        return 0

    def _window_exists(self, wid: int) -> bool:
        try:
            obj = self._typer.d.create_resource_object("window", int(wid))
            obj.get_attributes()
            return True
        except Exception:
            return False

    def _make_abort(self, gen: int, target: int, honor_pending: bool):
        """Return an abort callback polled between keystrokes."""

        def abort() -> bool:
            with self._cv:
                if self._stop or gen != self._gen:
                    return True
                if honor_pending and self._cmd is not None:
                    return True
            return self._active_window() != target

        return abort

    def _sync(self, target: int, text: str, expected_gen: int, honor_pending: bool = True) -> bool:
        """Make the target window's text match `text`.

        Returns False if the target is missing/not focused; True otherwise
        (even if a newer update interrupted typing part-way, in which case
        `self._typed` records exactly what is currently in the target).
        """
        if not target or self._typer is None:
            return False
        with self._cv:
            if expected_gen != self._gen:
                return False
        if not self._window_exists(target):
            return False
        if self._active_window() != target:
            return False
        text = _sanitize_typeable(text)
        if text == self._typed:
            return True

        abort = self._make_abort(expected_gen, target, honor_pending)
        cut, suffix = plan_live_merge(self._typed, text)
        delete_n = len(self._typed) - cut
        if delete_n > 0:
            done = self._typer.backspace(delete_n, abort=abort)
            if done:
                self._typed = self._typed[: len(self._typed) - done]
            if done < delete_n:
                # Interrupted (new text arrived / focus moved): keep the exact
                # state we now have and let the caller decide what to do next.
                return True
        if suffix:
            if len(self._typed) != cut:
                cut = len(self._typed)
            typed = self._typer.type_text(suffix, abort=abort)
            if typed:
                self._typed = self._typed[:cut] + suffix[:typed]
            if typed < len(suffix):
                return True
        return True

    def _sync_final(self, target: int, text: str, expected_gen: int) -> bool:
        """Apply the final transcript with a minimum of visible rewriting."""
        if not target or self._typer is None:
            return False
        with self._cv:
            if expected_gen != self._gen:
                return False
        if not self._window_exists(target):
            return False
        if self._active_window() != target:
            return False
        text = _sanitize_typeable(text)
        if text == self._typed:
            return True
        cut, suffix = plan_final_merge(self._typed, text)
        abort = self._make_abort(expected_gen, target, False)
        if cut < len(self._typed):
            delete_n = len(self._typed) - cut
            done = self._typer.backspace(delete_n, abort=abort)
            if done:
                self._typed = self._typed[: len(self._typed) - done]
            if done < delete_n:
                return False
        if suffix:
            if len(self._typed) != cut:
                cut = len(self._typed)
            typed = self._typer.type_text(suffix, abort=abort)
            if typed:
                self._typed = self._typed[:cut] + suffix[:typed]
            if typed < len(suffix):
                return False
        return True

    def _ensure_worker(self) -> None:
        if self._typer is not None:
            return
        d = display.Display()
        d.set_error_handler(lambda *args: None)
        self._root = d.screen().root
        self._atom_active = d.intern_atom("_NET_ACTIVE_WINDOW")
        self._typer = XTextTyper(d)

    def _do_finish(self, cmd: tuple) -> None:
        _, gen, ftarget, text, on_done = cmd
        error: str | None = None
        synced = False
        try:
            synced = self._sync_final(ftarget, text, gen)
            if not synced:
                error = "target window is not focused"
        except Exception as exc:
            error = str(exc)
        if on_done is not None:
            try:
                on_done(bool(self._typed), synced, error)
            except Exception:
                pass

    def run(self) -> None:
        while True:
            with self._cv:
                while self._cmd is None and not self._stop:
                    self._cv.wait()
                if self._stop:
                    break
                cmd = self._cmd
                self._cmd = None
                target = self._target
            kind = cmd[0]
            gen = cmd[1]
            cancelled = False
            with self._cv:
                if gen != self._gen or self._stop:
                    cancelled = True
            if cancelled:
                if kind == "finish" and cmd[4] is not None:
                    try:
                        cmd[4](bool(self._typed), False, "cancelled")
                    except Exception:
                        pass
                continue  # superseded or cancelled before we got to it
            try:
                self._ensure_worker()
                if gen != self._active_gen:
                    self._active_gen = gen
                    self._typed = ""
                    if self._typer is not None:
                        try:
                            self._typer.refresh_layout()
                        except Exception:
                            pass
                if kind == "update":
                    text = _sanitize_typeable(cmd[2])
                    cut, _ = plan_live_merge(self._typed, text)
                    if cut < len(self._typed):
                        # A speculative correction that would need Backspaces.
                        # Interim hypotheses flicker, so give the newest one a
                        # moment to settle before touching already-typed text.
                        # Append-only growth still goes out immediately, and a
                        # final transcript skips this wait entirely.
                        deadline = time.monotonic() + self.REVISION_SETTLE
                        superseded = False
                        while True:
                            with self._cv:
                                if self._stop or gen != self._gen:
                                    superseded = True
                                    break
                                if self._cmd is not None:
                                    nxt = self._cmd
                                    self._cmd = None
                                    if nxt[0] == "finish":
                                        cmd = nxt
                                        kind = "finish"
                                        break
                                    if nxt[0] == "update" and nxt[1] == gen:
                                        text = _sanitize_typeable(nxt[2])
                                        cut, _ = plan_live_merge(self._typed, text)
                                        if cut >= len(self._typed):
                                            break
                                        deadline = time.monotonic() + self.REVISION_SETTLE
                                    continue
                                remaining = deadline - time.monotonic()
                                if remaining <= 0:
                                    break
                                self._cv.wait(min(remaining, 0.05))
                        if superseded:
                            continue
                    if kind == "update":
                        self._sync(target, text, gen, honor_pending=True)
                    else:
                        self._do_finish(cmd)
                else:
                    self._do_finish(cmd)
            except Exception as exc:
                if kind == "finish":
                    on_done = cmd[4]
                    if on_done is not None:
                        try:
                            on_done(bool(self._typed), False, str(exc))
                        except Exception:
                            pass
                # A transient error must not kill the worker thread.
        if self._typer is not None:
            self._typer.close()
