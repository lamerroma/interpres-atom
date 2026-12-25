"""One JSON file with the settings, own glossary terms and announcement.

Never in it: the administrator's name and password, tokens (they are files
or variables of the stack), statistics and the journal (they hold IPs).
"""

import json
from urllib.parse import urlsplit

import glossary as glossary_mod
from announcement import AnnouncementUpdate

FORMAT = "interpres-atom-backup"
VERSION = 1
MAX_MB = 20


class BackupError(ValueError):
    """The message is shown to the administrator."""


def build(settings: dict, names, terms, announcement: dict, app_version: str, created_at: str) -> dict:
    """``names``: the settings that may leave the server."""
    chosen = {n: settings[n] for n in names if n in settings}
    if _has_secret(chosen.get("base_url", "")):
        del chosen["base_url"]
    return {
        "format": FORMAT, "version": VERSION, "app_version": app_version, "created_at": created_at,
        "settings": chosen,
        "glossary": [{"en": e.en, "uk": e.uk, "domain": e.domain, "note": e.note} for e in terms],
        "announcement": {k: v for k, v in announcement.items() if k != "updated_at"},
    }


def _has_secret(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return "@" in parts.netloc or bool(parts.query)
    except ValueError:
        return True


def parse(data: bytes, settings_model, defaults: dict):
    """(settings, terms, announcement), all checked before anything is changed."""
    try:
        content = json.loads(data.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        raise BackupError("Файл пошкоджено або це не резервна копія") from None
    if not isinstance(content, dict) or content.get("format") != FORMAT:
        raise BackupError("Це не резервна копія Interpres-Atom")
    if content.get("version") != VERSION:
        raise BackupError("Копію створено іншою версією програми, її формат не підтримується")
    settings, terms, announcement = (content.get(k) for k in ("settings", "glossary", "announcement"))
    if not (isinstance(settings, dict) and isinstance(terms, list) and isinstance(announcement, dict)):
        raise BackupError("У копії бракує налаштувань, глосарія або оголошення")

    names = settings_model.model_fields
    if set(settings) - set(names):
        raise BackupError("У копії є невідомі налаштування")
    base = {n: defaults[n] for n in names}
    try:
        checked = settings_model.model_validate({**base, **settings}).model_dump()
    except ValueError:
        raise BackupError("У копії є недопустимі значення налаштувань") from None

    entries = []
    for t in terms:
        if not isinstance(t, dict) or not all(isinstance(t.get(k, ""), str) for k in glossary_mod.FIELDS):
            raise BackupError("Глосарій у копії пошкоджено")
        entries.append(glossary_mod.Entry(*(t.get(k, "") for k in glossary_mod.FIELDS)))
    try:
        good = glossary_mod.validated(entries)
    except glossary_mod.GlossaryError as e:
        raise BackupError(str(e)) from None
    if len(good) != len(entries):
        raise BackupError("Глосарій у копії пошкоджено")

    try:
        # an old announcement must not reach the users by itself
        notice = AnnouncementUpdate(**{**announcement, "enabled": False})
    except (ValueError, TypeError):
        raise BackupError("Оголошення в копії пошкоджено") from None
    return {n: checked[n] for n in settings}, good, notice
