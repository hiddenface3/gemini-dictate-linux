"""Offline tests for gdictate.live.LiveSession using a local mock Live API server.

Run with:  python3 tests/test_live.py
No API key or network access needed.
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import websockets

from gdictate.live import LiveSession, test_connection

# A fake microphone: emits 12 x 100 ms of PCM slowly, like parec would.
FAKE_MIC = [
    sys.executable,
    "-c",
    "import sys, time\n"
    "for _ in range(12):\n"
    "    sys.stdout.buffer.write(b'\\x01\\x00' * 1600)\n"
    "    sys.stdout.buffer.flush()\n"
    "    time.sleep(0.04)\n",
]


class MockGemini:
    def __init__(self, scenario="happy"):
        self.scenario = scenario
        self.setup = None
        self.audio_bytes = 0
        self.events = []
        self.close_code = None

    async def handler(self, ws, path=None):
        try:
            raw = await ws.recv()
            msg = json.loads(raw)
            self.setup = msg.get("setup", {})
            self.events.append("setup")
            if self.scenario == "auth_error":
                await ws.send(json.dumps({"error": {"code": 403, "status": "PERMISSION_DENIED",
                                                    "message": "API key not valid."}}))
                await ws.close(1008, "invalid key")
                return
            if self.scenario == "slow_setup":
                await asyncio.sleep(0.45)
            await ws.send(json.dumps({"setupComplete": {}}))
            chunks = 0
            async for raw in ws:
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                msg = json.loads(raw)
                ri = msg.get("realtimeInput", {})
                if "activityStart" in ri:
                    self.events.append("activityStart")
                if "audio" in ri:
                    if chunks == 0:
                        self.events.append("audio")
                    chunks += 1
                    self.audio_bytes += len(base64.b64decode(ri["audio"]["data"]))
                    if self.scenario == "happy":
                        if chunks == 1:
                            await ws.send(json.dumps({"serverContent": {
                                "interimInputTranscription": {"text": "hel"}}}))
                        elif chunks == 3:
                            await ws.send(json.dumps({"serverContent": {
                                "interimInputTranscription": {"text": "hello wor"}}}))
                    elif self.scenario == "multi_segment_timeout":
                        if chunks == 1:
                            await ws.send(json.dumps({"serverContent": {
                                "inputTranscription": {"text": "first part", "languageCode": "en-US"}}}))
                        elif chunks == 3:
                            await ws.send(json.dumps({"serverContent": {
                                "interimInputTranscription": {"text": "second part"}}}))
                    elif self.scenario == "interim_only":
                        await ws.send(json.dumps({"serverContent": {
                            "interimInputTranscription": {"text": "hello from interim"}}}))
                    elif self.scenario == "drop_midstream" and chunks == 3:
                        await ws.close(1011, "internal error")
                        return
                if "activityEnd" in ri:
                    self.events.append("activityEnd")
                    if self.scenario in ("happy", "smart", "slow_setup"):
                        final = "hello world" if self.scenario in ("happy", "slow_setup") else "Hello, world."
                        await ws.send(json.dumps({"serverContent": {
                            "inputTranscription": {"text": final, "languageCode": "en-US"}}}))
                        await ws.send(json.dumps({"serverContent": {"turnComplete": True}}))
                        if self.scenario == "smart":
                            # A second final replaces the buffer in SMART mode.
                            await ws.send(json.dumps({"serverContent": {
                                "inputTranscription": {"text": "Hello, world. Second cleaned part."}}}))
                            await ws.send(json.dumps({"serverContent": {"generationComplete": True}}))
                    elif self.scenario == "interim_only":
                        # Never finalize; client must time out and fall back to interim.
                        pass
        except websockets.exceptions.ConnectionClosed as exc:
            self.close_code = exc.code
            raise


async def with_server(scenario, fn):
    mock = MockGemini(scenario)
    async with websockets.serve(mock.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        url = f"ws://127.0.0.1:{port}/ws"
        await fn(mock, url)


async def run_happy(mock, url):
    interims, finals = [], []
    sess = LiveSession(
        api_key="test-key", url=url, capture_cmd=FAKE_MIC,
        on_interim=interims.append, on_final=finals.append,
    )
    task = asyncio.create_task(sess.run())
    await asyncio.sleep(0.25)          # handshake + setup complete, audio buffered
    sess.set_go()
    await asyncio.sleep(0.45)          # streaming
    sess.finish()
    res = await asyncio.wait_for(task, timeout=5)
    assert res["ok"] and not res["aborted"], res
    assert res["text"] == "hello world", res
    assert res["language"] == "en-US", res
    assert sess.bytes_sent > 0 and abs(res["duration_s"] - sess.bytes_sent / 32000) < 1e-6
    assert mock.setup["model"] == "models/gemini-transcribe-live-1", mock.setup
    assert mock.setup["realtimeInputConfig"]["automaticActivityDetection"]["disabled"] is True
    assert mock.setup["inputAudioTranscription"]["mode"] == "VERBATIM"
    assert mock.setup["generationConfig"]["responseModalities"] == ["TEXT"]
    assert mock.events[:3] == ["setup", "activityStart", "audio"], mock.events
    assert "activityEnd" in mock.events
    assert interims and "hello wor" in interims, interims
    assert finals[-1] == "hello world", finals
    print("PASS happy path (streams, interim, final, clean close)")


async def run_tap_abort(mock, url):
    sess = LiveSession(api_key="test-key", url=url, capture_cmd=FAKE_MIC)
    task = asyncio.create_task(sess.run())
    await asyncio.sleep(0.05)
    sess.abort()                        # key released before the tap guard
    res = await asyncio.wait_for(task, timeout=5)
    assert res["ok"] and res["aborted"], res
    assert res["text"] == "" and sess.bytes_sent == 0
    assert mock.audio_bytes == 0, "no audio may be sent for a tap"
    assert "activityStart" not in mock.events, mock.events
    print("PASS tap abort (zero audio sent)")


async def run_auth_error(mock, url):
    sess = LiveSession(api_key="bad-key", url=url, capture_cmd=FAKE_MIC)
    res = await asyncio.wait_for(sess.run(), timeout=5)
    assert not res["ok"], res
    assert "API key rejected" in res["error"], res
    print("PASS auth error is mapped to a friendly message")


async def run_interim_only(mock, url):
    sess = LiveSession(api_key="test-key", url=url, capture_cmd=FAKE_MIC, final_timeout=0.4)
    task = asyncio.create_task(sess.run())
    await asyncio.sleep(0.25)
    sess.set_go()
    await asyncio.sleep(0.35)
    sess.finish()
    res = await asyncio.wait_for(task, timeout=5)
    assert res["ok"], res
    assert res["text"] == "hello from interim", res
    print("PASS interim fallback when no final arrives")


async def run_drop(mock, url):
    sess = LiveSession(api_key="test-key", url=url, capture_cmd=FAKE_MIC, final_timeout=0.5)
    task = asyncio.create_task(sess.run())
    await asyncio.sleep(0.25)
    sess.set_go()
    await asyncio.sleep(0.4)
    sess.finish()
    res = await asyncio.wait_for(task, timeout=6)
    # Server dropped with 1011; an error must be surfaced (no text was produced).
    assert not res["ok"], res
    assert "1011" in res["error"] or "internal error" in res["error"].lower(), res
    print("PASS mid-stream server drop surfaces error")


async def run_smart(mock, url):
    sess = LiveSession(api_key="test-key", url=url, capture_cmd=FAKE_MIC, mode="SMART")
    task = asyncio.create_task(sess.run())
    await asyncio.sleep(0.25)
    sess.set_go()
    await asyncio.sleep(0.35)
    sess.finish()
    res = await asyncio.wait_for(task, timeout=5)
    assert res["ok"], res
    assert res["text"] == "Hello, world. Second cleaned part.", res
    assert mock.setup["inputAudioTranscription"]["mode"] == "SMART"
    print("PASS SMART mode replaces cumulative transcript")


async def run_short_utterance_slow_handshake(mock, url):
    sess = LiveSession(api_key="test-key", url=url, capture_cmd=FAKE_MIC)
    task = asyncio.create_task(sess.run())
    await asyncio.sleep(0.10)          # tap guard fires BEFORE setupComplete (0.45s)
    sess.set_go()
    await asyncio.sleep(0.15)          # user finishes speaking and releases BEFORE setupComplete
    sess.finish()
    res = await asyncio.wait_for(task, timeout=5)
    assert res["ok"] and not res["aborted"], res
    assert res["text"] == "hello world", res
    assert sess.bytes_sent > 0 and mock.audio_bytes > 0
    assert mock.events[:3] == ["setup", "activityStart", "audio"], mock.events
    assert "activityEnd" in mock.events
    print("PASS short utterance during slow WebSocket handshake is preserved")


async def run_multi_segment_timeout(mock, url):
    sess = LiveSession(api_key="test-key", url=url, capture_cmd=FAKE_MIC, final_timeout=0.35)
    task = asyncio.create_task(sess.run())
    await asyncio.sleep(0.25)
    sess.set_go()
    await asyncio.sleep(0.35)
    sess.finish()
    res = await asyncio.wait_for(task, timeout=5)
    assert res["ok"], res
    assert res["text"] == "first part second part", res
    print("PASS trailing unfinalized interim preserved after earlier final segment")


async def run_capture_failure(mock, url):
    bad_mic = [sys.executable, "-c", "import sys; sys.stderr.write('Connection refused\\n'); sys.exit(1)"]
    sess = LiveSession(api_key="test-key", url=url, capture_cmd=bad_mic)
    task = asyncio.create_task(sess.run())
    await asyncio.sleep(0.15)
    sess.set_go()
    res = await asyncio.wait_for(task, timeout=5)
    assert not res["ok"], res
    assert "Connection refused" in res["error"], res
    print("PASS audio capture failure surfaces stderr error")


async def run_noisy_stderr_no_deadlock(mock, url):
    # Emit >128 KB to stderr while streaming PCM to ensure draining prevents pipe deadlock.
    noisy_mic = [
        sys.executable,
        "-c",
        "import sys, time\n"
        "for _ in range(10):\n"
        "    sys.stderr.write('W' * 16384 + '\\n')\n"
        "    sys.stderr.flush()\n"
        "    sys.stdout.buffer.write(b'\\x01\\x00' * 1600)\n"
        "    sys.stdout.buffer.flush()\n"
        "    time.sleep(0.02)\n",
    ]
    sess = LiveSession(api_key="test-key", url=url, capture_cmd=noisy_mic)
    task = asyncio.create_task(sess.run())
    await asyncio.sleep(0.15)
    sess.set_go()
    await asyncio.sleep(0.30)
    sess.finish()
    res = await asyncio.wait_for(task, timeout=5)
    assert res["ok"] and res["text"] == "hello world", res
    print("PASS noisy audio stderr (>128KB) drains without deadlocking")


async def run_connection_test(mock, url):
    ok, msg = await test_connection("test-key", url=url)
    assert ok, msg
    assert mock.setup["model"] == "models/gemini-transcribe-live-1"
    print("PASS test_connection success:", msg)


async def main():
    for scenario, fn in [
        ("happy", run_happy),
        ("happy", run_tap_abort),
        ("slow_setup", run_short_utterance_slow_handshake),
        ("multi_segment_timeout", run_multi_segment_timeout),
        ("happy", run_capture_failure),
        ("happy", run_noisy_stderr_no_deadlock),
        ("auth_error", run_auth_error),
        ("interim_only", run_interim_only),
        ("drop_midstream", run_drop),
        ("smart", run_smart),
        ("happy", run_connection_test),
    ]:
        await with_server(scenario, fn)
    print("\nAll live-session tests passed.")


if __name__ == "__main__":
    asyncio.run(main())
