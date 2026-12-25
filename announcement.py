"""Site-wide announcement banner shown at the top of the main page.

Stored in a small JSON file next to the config so it survives restarts.
Text is plain text only: the browser renders it with textContent and turns
bare http(s) links into anchors itself, so no HTML from here reaches the page.
"""

import datetime
import hashlib
import json
import os
import threading

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_TEXT = 500
LEVELS = ("info", "warning", "critical")

DEFAULT = {
    "enabled": False,
    "text": "",
    "level": "info",
    "dismissible": True,
    "starts_at": None,
    "ends_at": None,
    "updated_at": None,
}


def _parse_local(value: str | None) -> datetime.datetime | None:
    """Parse an ISO time into an aware UTC datetime.

    The admin page sends UTC ("...Z") converted from the browser's local
    time, so the schedule follows the admin's clock, not the server's
    time zone. A naive value is taken as server-local time.
    """
    if not value:
        return None
    dt = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt.astimezone(datetime.timezone.utc)


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _aware(now: datetime.datetime | None) -> datetime.datetime:
    if now is None:
        return _utcnow()
    if now.tzinfo is None:
        now = now.astimezone()
    return now.astimezone(datetime.timezone.utc)


class AnnouncementUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    text: str = Field(max_length=MAX_TEXT)
    level: str = Field(pattern="^(info|warning|critical)$")
    dismissible: bool = True
    starts_at: str | None = Field(default=None, max_length=32)
    ends_at: str | None = Field(default=None, max_length=32)
    # updated_at of the announcement that was edited; left out: no check
    seen: str | None = Field(default=None, max_length=40)

    @field_validator("text")
    @classmethod
    def _clean_text(cls, value: str) -> str:
        # Keep line breaks out of a one-line banner and drop control chars.
        value = " ".join(value.split())
        return "".join(ch for ch in value if ch.isprintable())

    @field_validator("starts_at", "ends_at")
    @classmethod
    def _valid_time(cls, value: str | None) -> str | None:
        if value in (None, ""):
            return None
        _parse_local(value)  # raises ValueError on bad input
        return value


class AnnouncementConflict(ValueError):
    pass


class AnnouncementStore:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._data = dict(DEFAULT)
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fh:
                data = json.load(fh)
            self._data = {**DEFAULT, **{k: data[k] for k in DEFAULT if k in data}}
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            self._data = dict(DEFAULT)

    def get(self) -> dict:
        with self._lock:
            return dict(self._data)

    def update(self, update: AnnouncementUpdate, now: datetime.datetime | None = None) -> dict:
        values = update.model_dump(exclude={"seen"})
        if values["enabled"] and not values["text"]:
            raise ValueError("Текст оголошення порожній")
        starts, ends = _parse_local(values["starts_at"]), _parse_local(values["ends_at"])
        if starts and ends and ends <= starts:
            raise ValueError("Час завершення має бути пізніше за час початку")
        if values["level"] == "critical":
            values["dismissible"] = False
        values["updated_at"] = _aware(now).isoformat()
        with self._lock:
            if "seen" in update.model_fields_set and update.seen != self._data["updated_at"]:
                raise AnnouncementConflict("Інший адміністратор уже змінив оголошення")
            data = {**DEFAULT, **values}
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
            self._data = data
            return dict(data)

    def public(self, now: datetime.datetime | None = None) -> dict:
        """What the main page may see: only an active announcement."""
        data = self.get()
        now = _aware(now)
        active = bool(data["enabled"] and data["text"])
        try:
            starts, ends = _parse_local(data["starts_at"]), _parse_local(data["ends_at"])
        except ValueError:
            starts = ends = None
        if active and starts and now < starts:
            active = False
        if active and ends and now >= ends:
            active = False
        if not active:
            return {"active": False}
        # Changes to text or level give a new id, so a dismissed banner
        # comes back when the message changes.
        ident = hashlib.sha256(
            f"{data['level']}|{data['text']}".encode("utf-8")
        ).hexdigest()[:16]
        return {
            "active": True,
            "id": ident,
            "text": data["text"],
            "level": data["level"],
            "dismissible": bool(data["dismissible"]) and data["level"] != "critical",
        }
