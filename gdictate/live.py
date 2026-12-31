"""Live transcription session against the Gemini Live API.

Model: gemini-transcribe-live-1 (Google's dedicated streaming speech-to-text
model, reached through the same BidiGenerateContent WebSocket the Gemini Live
API uses).

Design rules that keep usage (and cost) minimal:

* One WebSocket per key hold.  On press we open the socket and start capturing
  audio in parallel (buffering locally while the handshake completes).  On
  release we flush, send activityEnd, wait for the finalized transcript, then
  close the socket with code 1000.  Nothing is ever streamed while idle.
* Manual voice activity detection (push-to-talk): activityStart / activityEnd
  are controlled by the client, so no audio is sent before the key has been
  held past the tap guard.
* No silence keep-alives, no reconnects in the background, no pre-warmed
  sockets (an idle Live API socket is killed by the server after 120 s anyway
  and streaming silence would be billed as audio input).
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
import urllib.parse

import websockets
from websockets.exceptions import ConnectionClosed, InvalidHandshake

try:
    from websockets.exceptions import InvalidStatusCode
except ImportError:  # websockets >= 14
    InvalidStatusCode = ()  # type: ignore[assignment,misc]

try:
    from websockets.exceptions import InvalidStatus
except ImportError:  # websockets < 14
    InvalidStatus = ()  # type: ignore[assignment,misc]

from . import DEFAULT_MODEL

WS_URL_TEMPLATE = (
    "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage."
    "v1beta.GenerativeService.BidiGenerateContent?key={key}"
)
SAMPLE_RATE = 16000
BYTES_PER_SECOND = SAMPLE_RATE * 2  # s16le mono
CHUNK_BYTES = 3200  # 100 ms of audio
FINAL_TIMEOUT = 8.0


class TranscribeError(Exception):
    """User-presentable transcription error."""


def join_text(a: str, b: str) -> str:
    """Join two transcript fragments without creating double or missing spaces."""
    if not a:
        return b or ""
    if not b:
        return a
    if a[-1].isspace() or b[0].isspace():
        return a + b
    return a + " " + b


def build_setup(model: str, language: str, mode: str, vocabulary: list[str]) -> dict:
    transcription: dict = {
        "languageCodes": [language] if language else [],
        "mode": "SMART" if mode == "SMART" else "VERBATIM",
    }
    if vocabulary:
        transcription["customVocabulary"] = list(vocabulary)[:1000]
    return {
        "setup": {
            "model": f"models/{model or DEFAULT_MODEL}",
            "generationConfig": {"responseModalities": ["TEXT"]},
            "realtimeInputConfig": {"automaticActivityDetection": {"disabled": True}},
            "inputAudioTranscription": transcription,
        }
    }


def _resolve_url(api_key: str, url: str | None = None) -> str:
    if url:
        return url
    override = os.environ.get("GDICTATE_WS_URL", "").strip()
    if override:
        return override
    return WS_URL_TEMPLATE.format(key=urllib.parse.quote(api_key, safe=""))


def _audio_frame(chunk: bytes) -> str:
    return json.dumps(
        {
            "realtimeInput": {
                "audio": {
                    "data": base64.b64encode(chunk).decode("ascii"),
                    "mimeType": f"audio/pcm;rate={SAMPLE_RATE}",
                }
            }
        }
    )


def _decode_frame(raw) -> dict | None:
    try:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", errors="replace")
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


# ------------------------------------------------------------------ error text

def _describe_http(status: int) -> str:
    if status == 400:
        return "The request was rejected (HTTP 400). Check the model name in Settings."
    if status in (401, 403):
        return (
            f"API key rejected (HTTP {status}). Make sure it is a valid Google AI Studio key "
            "and that the Generative Language API is enabled for it."
        )
    if status == 404:
        return "Model not found (HTTP 404). Check the model name in Settings."
    if status == 429:
        return (
            "Rate limit or quota exceeded (HTTP 429). Wait a moment and try again, "
            "or check your limits in Google AI Studio."
        )
    if status >= 500:
        return f"Google's service had a temporary problem (HTTP {status}). Try again in a moment."
    return f"Connection rejected (HTTP {status})."


_KEY_QUERY_RE = re.compile(r"([?&]key=)[^&\s\"'<>]+", re.IGNORECASE)
_GOOGLE_KEY_RE = re.compile(r"AIza[0-9A-Za-z_\-]{10,}")


def redact_secrets(text: str) -> str:
    """Scrub API keys from any error string before showing or logging it."""
    if not text:
        return ""
    out = _KEY_QUERY_RE.sub(r"\1REDACTED", str(text))
    return _GOOGLE_KEY_RE.sub("[REDACTED_API_KEY]", out)


def _describe_close(code: int, reason: str = "") -> str:
    reason = redact_secrets((reason or "").strip())
    detail = f": {reason}" if reason else ""
    if code in (1000, 1001, 1005):
        return "Connection closed."
    if code in (1007, 1008):
        return (
            f"The service closed the connection (code {code}{detail}). This usually means "
            "the API key is invalid or restricted, or the request was rejected."
        )
    if code == 1011:
        return f"Google's service reported an internal error (code 1011{detail}). Try again."
    if code == 1013:
        return "The service is busy or rate limited (code 1013). Try again in a moment."
    return f"Connection closed unexpectedly (code {code}{detail})."


def _error_from_frame(obj: dict) -> str:
    err = obj.get("error")
    if isinstance(err, dict):
        code = err.get("code")
        status = str(err.get("status") or "").strip()
        message = redact_secrets(str(err.get("message") or "").strip())
        if code == 429 or status == "RESOURCE_EXHAUSTED":
            return (
                "Rate limit or quota exceeded (429). Wait a bit before trying again, "
                "or check your limits in Google AI Studio."
            )
        if code in (401, 403) or status in ("PERMISSION_DENIED", "UNAUTHENTICATED", "API_KEY_INVALID"):
            return f"API key rejected: {message or status}. Check your key in Settings."
        if code == 404 or status == "NOT_FOUND":
            return f"Model not found: {message or status}. Check the model name in Settings."
        parts = [p for p in (str(code) if code else "", status, message) if p]
        return "Service error: " + " — ".join(parts)
    return f"Service error: {redact_secrets(str(err))}"


def _http_status_from_exc(exc: BaseException) -> int:
    code = getattr(exc, "status_code", None)
    if code is not None:
        return int(code)
    resp = getattr(exc, "response", None)
    code = getattr(resp, "status_code", None)
    return int(code) if code is not None else 0


def _close_info(exc: ConnectionClosed) -> tuple[int, str]:
    rcvd = getattr(exc, "rcvd", None)
    code = getattr(rcvd, "code", None) if rcvd is not None else None
    reason = getattr(rcvd, "reason", None) if rcvd is not None else None
    if code is None:
        code = getattr(exc, "code", 0) or 0
    if reason is None:
        reason = getattr(exc, "reason", "") or ""
    return int(code), str(reason)


def describe_exception(exc: BaseException) -> str:
    if isinstance(exc, TranscribeError):
        return redact_secrets(str(exc))
    if InvalidStatusCode and isinstance(exc, InvalidStatusCode):
        return _describe_http(_http_status_from_exc(exc))
    if InvalidStatus and isinstance(exc, InvalidStatus):
        return _describe_http(_http_status_from_exc(exc))
    if isinstance(exc, ConnectionClosed):
        code, reason = _close_info(exc)
        return _describe_close(code, reason)
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "Connection timed out. Check your internet connection and try again."
    if isinstance(exc, InvalidHandshake):
        return "Could not establish a secure connection to Google. Check your internet connection."
    if isinstance(exc, OSError):
        return f"Network error: {redact_secrets(str(exc))}"
    return f"Connection failed: {redact_secrets(str(exc))}"


# ------------------------------------------------------------------ live session

class LiveSession:
    """One push-to-talk transcription session (one WebSocket per key hold)."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str = DEFAULT_MODEL,
        language: str = "",
        mode: str = "VERBATIM",
        vocabulary: list[str] | None = None,
        on_interim=None,
        on_final=None,
        final_timeout: float = FINAL_TIMEOUT,
        url: str | None = None,
        capture_cmd: list[str] | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model or DEFAULT_MODEL
        self.language = (language or "").strip()
        self.mode = "SMART" if str(mode).upper() == "SMART" else "VERBATIM"
        self.vocabulary = [str(v).strip() for v in (vocabulary or []) if str(v).strip()][:1000]
        self.on_interim = on_interim or (lambda _text: None)
        self.on_final = on_final or (lambda _text: None)
        self.final_timeout = final_timeout
        self.url = url
        self.capture_cmd = capture_cmd

        # Cross-thread control flags (read/written from the GTK thread).
        self.finish_req = False
        self.abort_req = False
        self.loop: asyncio.AbstractEventLoop | None = None
        self.go: asyncio.Event | None = None
        self._go_pending = False

        # Loop-thread state.
        self.proc: asyncio.subprocess.Process | None = None
        self.q: asyncio.Queue | None = None
        self.final_text = ""
        self.have_final = False
        self.last_interim = ""
        self.language_detected: str | None = None
        self.bytes_sent = 0
        self._reader_error: str | None = None
        self._closed: ConnectionClosed | None = None
        self._capture_error: str | None = None

    # -------------------------------------------------- thread-safe controls
    def set_go(self) -> None:
        """Called on the GTK thread once the key has been held past the tap guard."""
        self._go_pending = True
        loop, go = self.loop, self.go
        if loop is not None and go is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(go.set)
            except RuntimeError:
                pass

    def finish(self) -> None:
        """Graceful end: stop capturing, flush buffered audio, finalize, close."""
        self.finish_req = True
        self._call_on_loop(self._terminate_capture)

    def abort(self) -> None:
        """Discard without finalizing (short tap or shutdown)."""
        self.abort_req = True
        self._call_on_loop(self._terminate_capture)

    def _call_on_loop(self, fn) -> None:
        loop = self.loop
        if loop is not None and loop.is_running():
            try:
                loop.call_soon_threadsafe(fn)
            except RuntimeError:
                pass

    # -------------------------------------------------------------- audio side
    def _default_capture_cmd(self) -> list[str]:
        return [
            "parec",
            "--format=s16le",
            f"--rate={SAMPLE_RATE}",
            "--channels=1",
            "--latency-msec=40",
            "--client-name=Gemini Dictate",
        ]

    async def _capture(self) -> None:
        cmd = self.capture_cmd or self._default_capture_cmd()
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except Exception as exc:
            self._capture_error = f"Could not start audio capture: {exc}"
            await self.q.put(None)
            return
        self.proc = proc
        stderr_chunks: list[bytes] = []

        async def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            kept = 0
            try:
                while True:
                    chunk = await proc.stderr.read(4096)
                    if not chunk:
                        break
                    if kept < 512:
                        take = chunk[: 512 - kept]
                        stderr_chunks.append(take)
                        kept += len(take)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

        stderr_task = asyncio.create_task(_drain_stderr())
        if self.finish_req or self.abort_req:
            self._terminate_capture()
        got_audio = False
        try:
            while True:
                try:
                    data = await proc.stdout.readexactly(CHUNK_BYTES)
                except asyncio.IncompleteReadError as exc:
                    data = exc.partial
                    if data:
                        if len(data) % 2:
                            data = data[:-1]
                        if data:
                            got_audio = True
                            await self.q.put(data)
                    break
                got_audio = True
                await self.q.put(data)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            await self._reap()
            try:
                await asyncio.wait_for(stderr_task, timeout=0.5)
            except Exception:
                stderr_task.cancel()
                try:
                    await asyncio.gather(stderr_task, return_exceptions=True)
                except Exception:
                    pass
            if (
                not got_audio
                and not self.finish_req
                and not self.abort_req
                and proc.returncode not in (0, -15, -9, None)
            ):
                err_detail = ""
                if stderr_chunks:
                    lines = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip().splitlines()
                    if lines:
                        err_detail = redact_secrets(lines[0])
                self._capture_error = (
                    f"Audio capture failed: {err_detail}"
                    if err_detail
                    else f"Audio capture failed (exit code {proc.returncode})."
                )
            await self.q.put(None)

    async def _reap(self) -> None:
        proc = self.proc
        if proc is None:
            return
        if proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=2)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                await proc.wait()
            except Exception:
                pass

    def _terminate_capture(self) -> None:
        proc = self.proc
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            loop = self.loop
            if loop is not None and loop.is_running():
                loop.call_later(1.0, self._kill_capture)

    def _kill_capture(self) -> None:
        proc = self.proc
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass

    # ------------------------------------------------------------- server side
    async def _reader(self, ws) -> None:
        try:
            async for raw in ws:
                msg = _decode_frame(raw)
                if msg is None:
                    continue
                if "error" in msg:
                    self._reader_error = _error_from_frame(msg)
                    self._set_turn_done()
                    return
                sc = msg.get("serverContent")
                if not isinstance(sc, dict):
                    continue
                interim = sc.get("interimInputTranscription")
                if isinstance(interim, dict) and "text" in interim:
                    text = interim.get("text") or ""
                    self.last_interim = text
                    if text:
                        try:
                            self.on_interim(text)
                        except Exception:
                            pass
                final = sc.get("inputTranscription")
                if isinstance(final, dict):
                    text = final.get("text") or ""
                    lang = final.get("languageCode")
                    if lang:
                        self.language_detected = lang
                    if self.mode == "SMART":
                        self.final_text = text
                    else:
                        self.final_text = join_text(self.final_text, text)
                    self.last_interim = ""
                    self.have_final = True
                    self._final_seen.set()
                    try:
                        self.on_final(self.final_text)
                    except Exception:
                        pass
                if sc.get("turnComplete"):
                    self._set_turn_done()
                elif sc.get("generationComplete") and (self.have_final or self.final_text):
                    self._set_turn_done()
        except asyncio.CancelledError:
            raise
        except ConnectionClosed as exc:
            self._closed = exc
            code, reason = _close_info(exc)
            if code not in (1000, 1001, 1005):
                self._reader_error = _describe_close(code, reason)
            self._set_turn_done()
        except Exception as exc:
            self._reader_error = describe_exception(exc)
            self._set_turn_done()

    def _set_turn_done(self) -> None:
        ev = self._turn_done
        if ev is not None:
            ev.set()

    def _closed_message(self) -> str:
        if self._reader_error:
            return self._reader_error
        if self._closed is not None:
            code, reason = _close_info(self._closed)
            return _describe_close(code, reason)
        return "Connection closed unexpectedly."

    def _should_abort_before_stream(self) -> bool:
        """True if session was aborted (or ended before the tap guard fired)."""
        if self.abort_req:
            return True
        if self.finish_req and not (self._go_pending or (self.go is not None and self.go.is_set())):
            return True
        return False

    # --------------------------------------------------------------------- run
    async def run(self) -> dict:
        """Run the whole session.  Never raises; always returns a result dict."""
        self.loop = asyncio.get_running_loop()
        self.go = asyncio.Event()
        self._final_seen = asyncio.Event()
        self._turn_done = asyncio.Event()
        self.q = asyncio.Queue()
        if self._go_pending:
            self.go.set()

        capture = asyncio.create_task(self._capture())
        ws = None
        reader: asyncio.Task | None = None
        aborted = False
        error: str | None = None

        try:
            if self._should_abort_before_stream():
                aborted = True
                raise asyncio.CancelledError()  # skip network entirely
            url = _resolve_url(self.api_key, self.url)
            ws = await asyncio.wait_for(
                websockets.connect(url, open_timeout=8, close_timeout=2, max_size=4 * 1024 * 1024),
                timeout=10,
            )
            if self._should_abort_before_stream():
                aborted = True
                raise asyncio.CancelledError()

            await ws.send(
                json.dumps(build_setup(self.model, self.language, self.mode, self.vocabulary))
            )

            # 1) Wait for setupComplete (or an error frame).
            deadline = self.loop.time() + 8.0
            while True:
                remaining = deadline - self.loop.time()
                if remaining <= 0:
                    raise TranscribeError("Timed out waiting for the transcription service.")
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
                except asyncio.TimeoutError:
                    raise TranscribeError("Timed out waiting for the transcription service.") from None
                msg = _decode_frame(raw)
                if msg is None:
                    continue
                if "error" in msg:
                    raise TranscribeError(_error_from_frame(msg))
                if "setupComplete" in msg:
                    break

            if self._should_abort_before_stream():
                aborted = True
            else:
                # 2) Wait until the key has been held long enough to count as speech.
                while (
                    not (self.go.is_set() or self._go_pending)
                    and not self.abort_req
                    and not self.finish_req
                ):
                    await asyncio.sleep(0.01)
                if self._should_abort_before_stream():
                    aborted = True
                else:
                    reader = asyncio.create_task(self._reader(ws))
                    await ws.send(json.dumps({"realtimeInput": {"activityStart": {}}}))

                    # 3) Stream the locally buffered + live audio, 100 ms at a time.
                    while True:
                        chunk = await self.q.get()
                        if chunk is None:
                            break
                        if self.abort_req:
                            break
                        try:
                            await ws.send(_audio_frame(chunk))
                        except ConnectionClosed:
                            raise TranscribeError(self._closed_message()) from None
                        self.bytes_sent += len(chunk)

                    if self.abort_req:
                        aborted = True
                    elif self.bytes_sent == 0:
                        # Nothing was captured/sent — no point waiting for a transcript.
                        if self._capture_error:
                            error = self._capture_error
                    else:
                        # 4) Tell the server the utterance is over and wait for the
                        #    finalized transcript, then close cleanly.
                        try:
                            await ws.send(json.dumps({"realtimeInput": {"activityEnd": {}}}))
                        except ConnectionClosed:
                            pass
                        try:
                            await asyncio.wait_for(self._turn_done.wait(), timeout=self.final_timeout)
                        except asyncio.TimeoutError:
                            pass
                        if not self._final_seen.is_set():
                            try:
                                await asyncio.wait_for(self._final_seen.wait(), timeout=0.35)
                            except asyncio.TimeoutError:
                                pass
                        if (
                            self._reader_error
                            and not self.have_final
                            and not self.final_text
                            and not self.last_interim.strip()
                        ):
                            error = self._reader_error
        except asyncio.CancelledError:
            pass
        except TranscribeError as exc:
            error = str(exc)
        except ConnectionClosed as exc:
            if not (self.have_final or self.final_text or self.last_interim.strip()):
                code, reason = _close_info(exc)
                error = _describe_close(code, reason)
        except Exception as exc:
            if not (self.have_final or self.final_text or self.last_interim.strip()):
                error = describe_exception(exc)
        finally:
            if self.proc is not None and self.proc.returncode is None:
                self._terminate_capture()
            if reader is not None:
                reader.cancel()
                try:
                    await asyncio.gather(reader, return_exceptions=True)
                except Exception:
                    pass
            if ws is not None:
                try:
                    await asyncio.wait_for(ws.close(1000, "done"), timeout=2)
                except Exception:
                    pass
            try:
                await asyncio.wait_for(capture, timeout=3)
            except Exception:
                capture.cancel()
                try:
                    await asyncio.gather(capture, return_exceptions=True)
                except Exception:
                    pass

        duration = self.bytes_sent / float(BYTES_PER_SECOND)
        base = {
            "duration_s": duration,
            "language": self.language_detected,
        }

        if aborted:
            return {"ok": True, "aborted": True, "text": "", **base}

        if self._capture_error and self.bytes_sent == 0 and error is None:
            error = self._capture_error

        if error is None and self.last_interim.strip() and (
            not self.have_final or not self._turn_done.is_set()
        ):
            # Final transcript never arrived (or timed out after earlier segment):
            # keep unfinalized trailing interim words where safe.
            if self.mode == "VERBATIM":
                text = join_text(self.final_text, self.last_interim).strip()
            else:
                text = self.final_text.strip()
        else:
            text = self.final_text.strip()

        if text:
            # Some speech was transcribed even if the socket ended roughly.
            return {"ok": True, "aborted": False, "text": text, "warning": error, **base}
        if error is not None:
            return {"ok": False, "aborted": False, "error": error, "text": "", **base}
        return {"ok": True, "aborted": False, "text": "", **base}


# ------------------------------------------------------------------ key test

async def test_connection(
    api_key: str, model: str = DEFAULT_MODEL, url: str | None = None
) -> tuple[bool, str]:
    """Open a Live session, wait for setupComplete, close.  Sends no audio."""
    ws = None
    try:
        ws = await asyncio.wait_for(
            websockets.connect(_resolve_url(api_key, url), open_timeout=8, close_timeout=2),
            timeout=10,
        )
        await ws.send(json.dumps(build_setup(model, "", "VERBATIM", [])))
        deadline = time.monotonic() + 8.0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False, "Timed out waiting for the service. Check your connection."
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            except asyncio.TimeoutError:
                return False, "Timed out waiting for the service. Check your connection."
            msg = _decode_frame(raw)
            if msg is None:
                continue
            if "error" in msg:
                return False, _error_from_frame(msg)
            if "setupComplete" in msg:
                return True, f"Connection works — {model or DEFAULT_MODEL} is ready."
    except Exception as exc:
        return False, describe_exception(exc)
    finally:
        if ws is not None:
            try:
                await asyncio.wait_for(ws.close(1000, "test done"), timeout=2)
            except Exception:
                pass
