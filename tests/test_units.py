"""Offline unit tests for the non-GUI parts of Gemini Dictate.

Run with:  python3 tests/test_units.py
"""

from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

TMP = tempfile.mkdtemp(prefix="gdictate-units-")
os.environ["GDICTATE_CONFIG_DIR"] = str(Path(TMP) / "config")
os.environ["GDICTATE_DATA_DIR"] = str(Path(TMP) / "data")

from gdictate import config  # noqa: E402
from gdictate.live import (  # noqa: E402
    _audio_frame,
    _describe_close,
    _describe_http,
    _decode_frame,
    _http_status_from_exc,
    build_setup,
    describe_exception,
    join_text,
    redact_secrets,
)
from gdictate.desktop import LiveTyper, _sanitize_typeable, common_prefix_len, plan_final_merge, plan_live_merge  # noqa: E402
from gdictate.usage import (  # noqa: E402
    UsageStore,
    append_history,
    clear_history,
    load_history,
)


def test_config_roundtrip_and_permissions():
    cfg = config.Config.load()
    assert cfg.hotkey == "Control_R" and cfg.mode == "VERBATIM"
    assert cfg.live_typing is True
    cfg.api_key = 'AIza"quote\\slash'
    cfg.mode = "SMART"
    cfg.language = "ur-PK"
    cfg.custom_vocabulary = ["Kubernetes", "O'Brien & Co", "naïve café"]
    cfg.hotkey = "F9"
    cfg.live_typing = False
    cfg.daily_budget_minutes = 45
    cfg.max_hold_seconds = 90
    cfg.save()
    assert (os.stat(config.config_file()).st_mode & 0o777) == 0o600
    assert (os.stat(config.config_dir()).st_mode & 0o777) == 0o700
    again = config.Config.load()
    assert again.api_key == cfg.api_key
    assert again.mode == "SMART" and again.language == "ur-PK"
    assert again.custom_vocabulary == cfg.custom_vocabulary
    assert again.hotkey == "F9" and again.live_typing is False
    # Older config files (with the removed clipboard "paste" flag and no
    # live_typing) load cleanly and default to direct live typing on.
    config.config_file().write_text('[output]\npaste = true\n')
    old = config.Config.load()
    assert old.live_typing is True
    assert not hasattr(old, "paste")
    again.save()
    assert "paste" not in config.config_file().read_text()
    assert again.daily_budget_minutes == 45 and again.max_hold_seconds == 90

    # Unsafe/invalid values fall back to safe defaults.
    bad = config.Config.load()
    bad.hotkey = "a"
    config.config_file().write_text('[input]\nhotkey = "a"\nmax_hold_seconds = 99999\n')
    loaded = config.Config.load()
    assert loaded.hotkey == "Control_R"
    assert loaded.max_hold_seconds == 600
    # Corrupt file must not crash startup.
    config.config_file().write_text("not toml [[[")
    assert config.Config.load().hotkey == "Control_R"
    # Desktop Exec quoting must leave plain executables unquoted (for Cinnamon/GLib)
    # while still quoting paths containing spaces.
    assert config._desktop_quote("/usr/bin/python3") == "/usr/bin/python3"
    assert config._desktop_quote("/tmp/LOCAL DICTATION/dictate.py") == '"/tmp/LOCAL DICTATION/dictate.py"'
    print("PASS config roundtrip, escaping, permissions and validation")


def test_effective_api_key(monkeypatch=None):
    cfg = config.Config()
    cfg.api_key = ""
    old = os.environ.pop("GEMINI_API_KEY", None), os.environ.pop("GOOGLE_API_KEY", None)
    try:
        assert cfg.effective_api_key() == ""
        os.environ["GEMINI_API_KEY"] = " env-key "
        assert cfg.effective_api_key() == "env-key"
        cfg.api_key = "saved-key"
        assert cfg.effective_api_key() == "saved-key"
    finally:
        for name, val in zip(("GEMINI_API_KEY", "GOOGLE_API_KEY"), old):
            os.environ.pop(name, None)
            if val is not None:
                os.environ[name] = val
    print("PASS effective_api_key precedence")


def test_usage_store():
    path = config.usage_file()
    if path.exists():
        path.unlink()
    u = UsageStore()
    assert u.today_seconds() == 0.0
    assert u.remaining(20) == 1200.0
    u.add(12.5)
    u.add(7.5)
    assert u.today_seconds() == 20.0 and u.sessions == 2
    u2 = UsageStore()
    assert u2.today_seconds() == 20.0 and u2.sessions == 2
    assert (os.stat(config.usage_file()).st_mode & 0o777) == 0o600
    assert (os.stat(config.data_dir()).st_mode & 0o777) == 0o700
    assert u2.remaining(1) == 40.0
    assert u2.remaining(0) == 0.0
    # Rollover when the stored date is from yesterday.
    data = json.loads(path.read_text())
    data["date"] = "2000-01-01"
    path.write_text(json.dumps(data))
    u3 = UsageStore()
    assert u3.today_seconds() == 0.0 and u3.sessions == 0
    print("PASS usage budget accounting, persistence and daily rollover")


def test_history():
    clear_history()
    assert load_history() == []
    append_history("first line", 1.5, "VERBATIM", "en-US")
    append_history("second line — naïve", 2.5, "SMART", "")
    items = load_history()
    assert [i["text"] for i in items] == ["second line — naïve", "first line"]
    assert items[0]["mode"] == "SMART" and items[1]["duration_s"] == 1.5
    assert (os.stat(config.history_file()).st_mode & 0o777) == 0o600
    assert len(load_history(limit=1)) == 1
    clear_history()
    assert load_history() == []
    print("PASS history append, newest-first read, limit and clear")


def test_join_text():
    assert join_text("", "hello") == "hello"
    assert join_text("hello", "") == "hello"
    assert join_text("hello", "world") == "hello world"
    assert join_text("hello ", "world") == "hello world"
    assert join_text("hello", " world") == "hello world"
    assert join_text("ਹੈਲੋ", "ਦੁਨੀਆ") == "ਹੈਲੋ ਦੁਨੀਆ"
    print("PASS transcript fragment joining")


def test_setup_payload():
    setup = build_setup("gemini-transcribe-live-1", "", "VERBATIM", [])["setup"]
    assert setup["model"] == "models/gemini-transcribe-live-1"
    assert setup["generationConfig"]["responseModalities"] == ["TEXT"]
    assert setup["realtimeInputConfig"]["automaticActivityDetection"]["disabled"] is True
    assert setup["inputAudioTranscription"] == {"languageCodes": [], "mode": "VERBATIM"}
    smart = build_setup("gemini-transcribe-live-1", "hi-IN", "SMART", ["Kubernetes"])["setup"]
    assert smart["inputAudioTranscription"] == {
        "languageCodes": ["hi-IN"],
        "mode": "SMART",
        "customVocabulary": ["Kubernetes"],
    }
    frame = json.loads(_audio_frame(b"\x01\x02" * 1600))
    audio = frame["realtimeInput"]["audio"]
    assert audio["mimeType"] == "audio/pcm;rate=16000"
    assert base64.b64decode(audio["data"]) == b"\x01\x02" * 1600
    assert _decode_frame(b'{"setupComplete": {}}') == {"setupComplete": {}}
    assert _decode_frame("not json") is None
    print("PASS Live API setup and audio frame shapes")


def test_common_prefix():
    assert common_prefix_len("", "abc") == 0
    assert common_prefix_len("abc", "abc") == 3
    assert common_prefix_len("hello wor", "hello world") == 9
    assert common_prefix_len("hello world", "hello there") == 6
    # never split a base character from its combining mark
    assert common_prefix_len("e\u0301x", "e\u0301y") == 2
    # "ex" -> "e\u0301x": the shared 'e' must be re-typed with its new accent
    assert common_prefix_len("ex", "e\u0301x") == 0
    print("PASS live-typing edit prefix calculation")


def test_final_merge_avoids_cosmetic_rewrites():
    def merge(typed, final):
        cut, suffix = plan_final_merge(typed, final)
        return typed[:cut] + suffix

    # Exact match does nothing.
    assert plan_final_merge("hello world", "hello world") == (11, "")
    # Final adds punctuation/case only: keep the live text (optionally appending
    # trailing punctuation), never delete the whole paragraph.
    cut, suffix = plan_final_merge("Okay. So what is happening", "Okay. So, what is happening.")
    assert cut == len("Okay. So what is happening") and suffix == "."
    # Final adds only trailing words: append-only (earlier punctuation skipped).
    typed = "Okay. So what is happening right now"
    final = "Okay. So, what is happening right now, is that it works."
    cut, suffix = plan_final_merge(typed, final)
    assert cut == len(typed)
    assert merge(typed, final) == "Okay. So what is happening right now is that it works."
    # A real word correction rewrites only from the first differing word.
    typed, final = "hello world again", "hello brave world again"
    cut, suffix = plan_final_merge(typed, final)
    assert typed[:cut] == "hello " and suffix == "brave world again"
    # Final is shorter: remove only the missing tail, trimming its leading gap.
    cut, suffix = plan_final_merge("one two three", "one two")
    assert (cut, suffix) == (7, "")
    # Empty typed (modifier-key final path) types the final text in full.
    assert plan_final_merge("", "Hello, world.") == (0, "Hello, world.")
    # Discard path removes everything.
    assert plan_final_merge("hello", "") == (0, "")
    # Punctuation-only typed text is replaced cleanly instead of left dangling.
    assert plan_final_merge("...", "hello") == (0, "hello")
    assert _sanitize_typeable("hello\r\nworld\x07!") == "hello\nworld!"

    # Early-word revision in a long paragraph must NOT erase the whole paragraph:
    # anchor on the matching tail and only append trailing words.
    long_typed = (
        "Is it because Gemini is trying to fix my previous mistake in the "
        "sentence that I am saying right now in this chat box"
    )
    long_final = (
        "Is it because the Gemini is trying to fix my previous mistake in the "
        "sentence that I'm saying right now in this chat box or what?"
    )
    cut, suffix = plan_final_merge(long_typed, long_final)
    assert cut == len(long_typed), (cut, len(long_typed), suffix)
    assert suffix == " or what?", repr(suffix)

    # Live merge during speech: append-only growth, tiny tail typo fix, and
    # zero wipe on early comma or early word change.
    assert plan_live_merge("hel", "hello") == (3, "lo")
    assert plan_live_merge("hello wrnog", "hello wrong") == (8, "ong")
    live_cut, live_suf = plan_live_merge(long_typed, long_final)
    assert live_cut == len(long_typed) and live_suf == " or what?"
    print("PASS final/live merge edge cases, tail anchoring and control-char sanitization")


class _FakeTyper:
    def __init__(self, start=""):
        self.buf = start
        self.ops = []

    def backspace(self, count, abort=None):
        sent = 0
        for _ in range(count):
            if abort is not None and abort():
                break
            if not self.buf:
                break
            self.buf = self.buf[:-1]
            sent += 1
        self.ops.append(("bs", sent))
        return sent

    def type_text(self, text, abort=None):
        typed = 0
        for ch in text:
            if abort is not None and abort():
                break
            self.buf += ch
            typed += 1
        self.ops.append(("type", text[:typed]))
        return typed


class _FakeLiveTyper(LiveTyper):
    def _window_exists(self, wid):
        return True

    def _active_window(self):
        return 7


def test_final_sync_avoids_full_rewrite():
    # Mirror a real Gemini final: interims lack commas, final adds them plus
    # one trailing word.  The already-typed text must stay put.
    typed = ("Okay. So what is happening right now is that when I dictate into "
             "another application the text appears correctly but then at the "
             "end it goes back and retypes")
    final = ("Okay. So, what is happening right now is that when I dictate into "
             "another application, the text appears correctly, but then at the "
             "end, it goes back and retypes everything.")
    lt = _FakeLiveTyper()
    ft = _FakeTyper(typed)
    lt._typer = ft
    lt._gen = lt._active_gen = 1
    lt._typed = typed
    assert lt._sync_final(7, final, 1)
    assert ("bs", 0) not in ft.ops and not any(op[0] == "bs" for op in ft.ops)
    assert ft.buf == typed + " everything."
    assert lt._typed == ft.buf

    # A genuine corrected word still updates the target.
    lt2 = _FakeLiveTyper()
    ft2 = _FakeTyper("hello wrnog world")
    lt2._typer = ft2
    lt2._gen = lt2._active_gen = 1
    lt2._typed = "hello wrnog world"
    assert lt2._sync_final(7, "hello brave world", 1)
    assert ft2.buf == "hello brave world"
    assert ("bs", len("wrnog world")) in ft2.ops
    assert ("type", "brave world") in ft2.ops

    # A shorter final removes only the missing tail, not the whole text.
    lt3 = _FakeLiveTyper()
    ft3 = _FakeTyper("one two three")
    lt3._typer = ft3
    lt3._gen = lt3._active_gen = 1
    lt3._typed = "one two three"
    assert lt3._sync_final(7, "one two", 1)
    assert ft3.buf == "one two"
    assert ("bs", len(" three")) in ft3.ops

    # Focus lost mid-final-typing must return False so UI reports partial typing.
    class _FocusLostLiveTyper(_FakeLiveTyper):
        def __init__(self):
            super().__init__()
            self.checks = 0

        def _active_window(self):
            self.checks += 1
            return 7 if self.checks <= 4 else 99

    lt4 = _FocusLostLiveTyper()
    ft4 = _FakeTyper("hello")
    lt4._typer = ft4
    lt4._gen = lt4._active_gen = 1
    lt4._typed = "hello"
    assert lt4._sync_final(7, "hello wonderful world", 1) is False
    assert len(ft4.buf) > len("hello") and ft4.buf != "hello wonderful world"
    assert lt4._typed == ft4.buf

    # Stale or cancelled finish() must still invoke on_done so UI never deadlocks.
    lt5 = LiveTyper()
    gen = lt5.begin(7)
    lt5.cancel(gen)
    called = []
    lt5.finish(gen, 7, "hello", on_done=lambda typed, synced, err: called.append((typed, synced, err)))
    assert called == [(False, False, "cancelled")], called
    print("PASS final sync focus-loss reporting and finish callback safety")


def test_error_messages():
    assert "API key rejected" in _describe_http(403)
    assert "429" in _describe_http(429)
    assert "1011" in _describe_close(1011, "internal error")
    assert "1008" in _describe_close(1008, "policy violation")
    assert "429" in describe_exception(RuntimeError("x")) or "x" in describe_exception(RuntimeError("x"))

    class _FakeResp:
        status_code = 429

    class _FakeV14Exc(Exception):
        response = _FakeResp()

    assert _http_status_from_exc(_FakeV14Exc()) == 429

    # Secret redaction must scrub both query-string ?key=... and bare AIza... keys.
    leaked = "Failed connecting to wss://host/ws?key=AIzaSySecret1234567890&alt=json"
    scrubbed = describe_exception(OSError(leaked))
    assert "AIzaSySecret1234567890" not in scrubbed, scrubbed
    assert "key=REDACTED" in scrubbed, scrubbed
    assert "AIzaSyBareKey987654321" not in redact_secrets("bad key AIzaSyBareKey987654321 here")
    print("PASS friendly error descriptions and API key redaction")


def main():
    test_config_roundtrip_and_permissions()
    test_effective_api_key()
    test_usage_store()
    test_history()
    test_join_text()
    test_common_prefix()
    test_final_merge_avoids_cosmetic_rewrites()
    test_final_sync_avoids_full_rewrite()
    test_setup_payload()
    test_error_messages()
    print("\nAll unit tests passed.")


if __name__ == "__main__":
    main()
