"""The settings file of the server: a crash while saving or a damaged file
must not turn silently into default settings without a password.

Next to ``<file>`` are kept, readable by the service only:
``<file>.previous`` (the version before the last save, with the current
password) and ``<file>.damaged`` (what a damaged file held, for a person).
"""

import json
import os
import shutil
import tempfile

SECRET_KEYS = ("auth_pass", "auth_pass_hash")


def _read(path: str) -> dict | None:
    """The settings; None if the file is not valid. OSError passes through."""
    with open(path, encoding="utf-8") as fh:
        try:
            data = json.load(fh)
        except (ValueError, RecursionError):
            return None
    return data if isinstance(data, dict) else None


def _write(path: str, data: dict) -> None:
    """All or nothing: readers see the old file or the complete new one."""
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp",
                               dir=os.path.dirname(os.path.abspath(path)))  # mode 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def _keep_damaged(path: str) -> None:
    fd = os.open(path + ".damaged", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as out, open(path, "rb") as src:
        shutil.copyfileobj(src, out)


def load(path: str) -> tuple[dict, str | None]:
    """(settings, problem). ``problem``: None, "previous" (the file was
    damaged, the version before it is used and written back) or "lost" (there
    is no usable version: the caller's defaults apply)."""
    try:
        data = _read(path)
        if data is not None:
            return data, None
        damaged = True
    except FileNotFoundError:
        return {}, None
    except UnicodeDecodeError:
        damaged = True
    except OSError:
        damaged = False                      # may be readable again: leave it alone
    try:
        previous = _read(path + ".previous")
    except (OSError, UnicodeDecodeError):
        previous = None
    if previous is None:
        return {}, "lost"
    if damaged:
        try:
            _keep_damaged(path)
            _write(path, previous)
        except OSError:
            pass                             # the settings in memory are right anyway
    return previous, "previous"


def save(path: str, cfg: dict) -> None:
    try:
        old = _read(path)
    except FileNotFoundError:
        old = {}
    except UnicodeDecodeError:
        old = None
    if old is None:
        _keep_damaged(path)
    elif old:
        # a password that was changed must not come back with an old version
        kept = {k: v for k, v in old.items() if k not in SECRET_KEYS}
        kept.update({k: cfg[k] for k in SECRET_KEYS if k in cfg})
        _write(path + ".previous", kept)
    _write(path, cfg)
