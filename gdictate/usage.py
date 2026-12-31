"""Daily usage budget and transcript history (all stored under the data dir)."""

from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import date

from . import config


def _today() -> str:
    return date.today().isoformat()


class UsageStore:
    """Tracks audio seconds spent today so a stuck key or bug cannot burn quota."""

    def __init__(self) -> None:
        self.path = config.usage_file()
        self.date = _today()
        self.seconds = 0.0
        self.sessions = 0
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.date = str(data.get("date", self.date))
            self.seconds = float(data.get("seconds", 0.0))
            self.sessions = int(data.get("sessions", 0))
        except Exception:
            pass
        self._roll()

    def _roll(self) -> None:
        today = _today()
        if self.date != today:
            self.date = today
            self.seconds = 0.0
            self.sessions = 0

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".usage-", suffix=".json", dir=str(self.path.parent))
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(
                    {"date": self.date, "seconds": round(self.seconds, 2), "sessions": self.sessions},
                    fh,
                )
            os.replace(tmp, self.path)
        except Exception:
            pass

    def today_seconds(self) -> float:
        self._roll()
        return self.seconds

    def remaining(self, budget_minutes: int) -> float:
        self._roll()
        return max(0.0, float(budget_minutes) * 60.0 - self.seconds)

    def add(self, seconds: float) -> None:
        self._roll()
        self.seconds += max(0.0, float(seconds))
        self.sessions += 1
        self._save()


# --------------------------------------------------------------------- history

def append_history(text: str, duration_s: float, mode: str, language: str = "") -> None:
    try:
        path = config.history_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": time.time(),
            "text": text,
            "duration_s": round(float(duration_s), 2),
            "mode": mode,
            "language": language,
        }
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        try:
            os.chmod(path, 0o600)  # transcripts stay private to the user
        except OSError:
            pass
    except Exception:
        pass


def load_history(limit: int = 200) -> list[dict]:
    path = config.history_file()
    if not path.exists():
        return []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except Exception:
        return []
    out: list[dict] = []
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict) and obj.get("text"):
            out.append(obj)
            if len(out) >= limit:
                break
    return out


def clear_history() -> None:
    try:
        config.history_file().unlink()
    except FileNotFoundError:
        pass
