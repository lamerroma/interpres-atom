"""Admin authentication helpers: password hashing, brute-force throttling
and same-origin checks for state-changing admin requests."""

import base64
import hashlib
import hmac
import secrets
import threading
import time
from urllib.parse import urlsplit

# The password that older releases shipped with. It is never accepted.
LEGACY_DEFAULT_PASSWORD = "translate"

_SCRYPT_N = 2 ** 14
_SCRYPT_R = 8
_SCRYPT_P = 1


def hash_password(password: str) -> str:
    """Return a self-describing scrypt hash: scrypt$N$r$p$salt$hash."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt,
        n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=32,
    )
    return "scrypt${}${}${}${}${}".format(
        _SCRYPT_N, _SCRYPT_R, _SCRYPT_P,
        base64.b64encode(salt).decode(), base64.b64encode(digest).decode(),
    )


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt_b64, hash_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(hash_b64)
        digest = hashlib.scrypt(
            password.encode("utf-8"), salt=base64.b64decode(salt_b64),
            n=int(n), r=int(r), p=int(p), dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest, expected)


def check_credentials(user: str, password: str, cfg: dict, env_password: str | None) -> bool:
    """Check admin credentials. Sources, in order: env password, scrypt hash
    in config, legacy plaintext in config. The legacy default never works."""
    expected_user = cfg.get("auth_user") or "admin"
    user_ok = hmac.compare_digest(user.encode("utf-8"), expected_user.encode("utf-8"))
    if env_password:
        pass_ok = hmac.compare_digest(password.encode("utf-8"), env_password.encode("utf-8"))
    elif cfg.get("auth_pass_hash"):
        pass_ok = verify_password(password, cfg["auth_pass_hash"])
    else:
        legacy = cfg.get("auth_pass") or ""
        pass_ok = (
            bool(legacy) and legacy != LEGACY_DEFAULT_PASSWORD
            and hmac.compare_digest(password.encode("utf-8"), legacy.encode("utf-8"))
        )
    return user_ok and pass_ok


def admin_password_configured(cfg: dict, env_password: str | None) -> bool:
    if env_password or cfg.get("auth_pass_hash"):
        return True
    legacy = cfg.get("auth_pass") or ""
    return bool(legacy) and legacy != LEGACY_DEFAULT_PASSWORD


class LoginThrottle:
    """Lock an IP out after too many failed logins within a time window.

    The same wrong name and password count once: an open page may repeat them
    many times, and a repeated guess tells an attacker nothing new.
    """

    def __init__(self, max_failures: int = 10, window: float = 300.0, lockout: float = 300.0):
        self.max_failures = max_failures
        self.window = window
        self.lockout = lockout
        self._failures: dict[str, dict[bytes, float]] = {}   # ip -> guess -> time
        self._key = secrets.token_bytes(32)                  # guesses are kept only as HMAC
        self._locked_until: dict[str, float] = {}
        self._lock = threading.Lock()

    def retry_after(self, ip: str, now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        with self._lock:
            until = self._locked_until.get(ip, 0.0)
            if until > now:
                return int(until - now) + 1
            self._locked_until.pop(ip, None)
            return 0

    def guess(self, credentials: str, cfg: dict) -> bytes:
        """What failure() and failed_before() know a guess by; another one
        after the password was changed."""
        current = f"{cfg.get('auth_user')}\0{cfg.get('auth_pass_hash')}\0{cfg.get('auth_pass')}"
        return hmac.digest(self._key, f"{current}\0{credentials}".encode("utf-8"), "sha256")

    def failed_before(self, ip: str, guess: bytes, now: float | None = None) -> bool:
        """Refuse at once: checking a password is slow on purpose."""
        now = time.monotonic() if now is None else now
        with self._lock:
            return now - self._failures.get(ip, {}).get(guess, float("-inf")) < self.window

    def failure(self, ip: str, guess: bytes | None = None, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            recent = {g: t for g, t in self._failures.get(ip, {}).items() if now - t < self.window}
            recent[secrets.token_bytes(8) if guess is None else guess] = now
            if len(recent) >= self.max_failures:
                self._locked_until[ip] = now + self.lockout
                recent = {}
            self._failures[ip] = recent
            # Keep memory bounded if many IPs probe the server.
            if len(self._failures) > 10000:
                self._failures.clear()

    def success(self, ip: str) -> None:
        with self._lock:
            self._failures.pop(ip, None)


def same_origin(headers, host: str | None) -> bool:
    """Reject browser requests coming from another site.

    Browsers send Origin on every cross-site POST and Sec-Fetch-Site in
    modern versions. Requests without either (curl, scripts) are allowed:
    they cannot ride on the admin's cached Basic-auth credentials.
    """
    site = headers.get("sec-fetch-site")
    if site and site not in ("same-origin", "none"):
        return False
    origin = headers.get("origin")
    if origin is None:
        return True
    if origin == "null" or not host:
        return False
    return urlsplit(origin).netloc.lower() == host.lower()
