"""Ravel's own user accounts: roles, passwords and one-time links.

People join through an invite link that an admin prints with
``ravel user invite``; the link lets them choose a password once. An admin
resets a forgotten password the same way (``ravel user reset-password``):
no email is needed.

Every message in AccountError is written for the person who will read it
(often not technical): it says what's wrong and what to do.
"""
import base64
import getpass
import hashlib
import hmac
import re
import secrets
import socket
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

from . import store

ADMIN = "admin"
POWER_USER = "power_user"
MEMBER = "member"
ROLES = (ADMIN, POWER_USER, MEMBER)
ROLE_LABELS = {ADMIN: "Admin", POWER_USER: "Power user", MEMBER: "Member"}
ROLE_DESCRIPTIONS = {  # follow "you", on the invite page
    ADMIN: "can invite people, set limits and manage everyone's jobs",
    POWER_USER: "can start recipes or type your own commands, and manage your own jobs",
    MEMBER: "can start jobs from recipes and manage your own jobs",
}

INVITE = "invite"
RESET = "reset"
LINK_LIFETIME = timedelta(days=7)

MIN_PASSWORD_LENGTH = 10
MAX_PASSWORD_LENGTH = 1024
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
# Labels ravel uses itself: the owner of jobs no account started
# (store.CLI_OWNER), and the actor behind ravel's own actions (store.RAVEL_ACTOR).
RESERVED_USERNAMES = {store.CLI_OWNER, store.RAVEL_ACTOR}

# scrypt cost: about 50 ms and 16 MiB per hash, the standard interactive setting.
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**14, 8, 1

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
DEFAULT_WEB_URL = "http://127.0.0.1:8000"


class AccountError(ValueError):
    """A problem a person can fix; the message says how."""


# --- Roles -------------------------------------------------------------------

def parse_role(value: str) -> str:
    role = value.strip().lower().replace("-", "_").replace(" ", "_")
    if role not in ROLES:
        raise AccountError(
            f"\"{value}\" isn't a role. Choose admin, power-user or member."
        )
    return role


# --- Passwords ---------------------------------------------------------------

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P
    )
    return "$".join(
        [
            "scrypt",
            str(SCRYPT_N),
            str(SCRYPT_R),
            str(SCRYPT_P),
            base64.b64encode(salt).decode(),
            base64.b64encode(digest).decode(),
        ]
    )


def verify_password(password: str, stored: Optional[str]) -> bool:
    if not stored:
        return False
    try:
        scheme, n, r, p, salt_b64, digest_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(digest_b64)
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=base64.b64decode(salt_b64),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def check_password(password: str, username: str, confirm: Optional[str] = None) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AccountError(
            f"Your password needs at least {MIN_PASSWORD_LENGTH} characters. "
            "A short sentence you'll remember works well."
        )
    if len(password) > MAX_PASSWORD_LENGTH:
        raise AccountError("That password is too long. Please use fewer than 1,000 characters.")
    if password.strip().lower() == username.lower():
        raise AccountError("Your password can't be the same as your username.")
    if confirm is not None and password != confirm:
        raise AccountError("The two passwords don't match. Please type the same password twice.")


# --- Users -------------------------------------------------------------------

def check_username(username: str) -> str:
    name = username.strip()
    if not name:
        raise AccountError("Please enter a username.")
    if not USERNAME_PATTERN.match(name):
        raise AccountError(
            f"\"{name}\" can't be used as a username. Use up to 32 letters, digits, "
            "dots, dashes or underscores, starting with a letter or digit (for example maya.lee)."
        )
    if name.lower() in RESERVED_USERNAMES:
        raise AccountError(
            f"\"{name}\" is used by ravel itself, to label jobs started from the command line "
            "and its own actions. Choose another username."
        )
    return name


def cli_owner() -> str:
    """Who owns a job started from the command line on this machine.

    The ravel account with the same name as the OS user, if there is one;
    otherwise "cli".
    """
    try:
        os_user = getpass.getuser()
    except Exception:  # no login name (e.g. some containers)
        return store.CLI_OWNER
    user = get_user(os_user) if os_user else None
    return user["username"] if user else store.CLI_OWNER


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _row_to_user(row) -> Dict:
    user = dict(row)
    user["has_password"] = bool(user.pop("password_hash", None))
    user["role_label"] = ROLE_LABELS.get(user["role"], user["role"])
    return user


def get_user(username: str) -> Optional[Dict]:
    with store.connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (username.strip(),)
        ).fetchone()
    return _row_to_user(row) if row else None


def list_users() -> List[Dict]:
    """Every user, with the state of their newest unused link, if any."""
    with store.connect() as conn:
        rows = conn.execute(
            """
            SELECT u.*,
                   (SELECT l.purpose FROM user_links l
                     WHERE l.user_id = u.id AND l.used_at IS NULL
                     ORDER BY l.created_at DESC LIMIT 1) AS link_purpose,
                   (SELECT l.expires_at FROM user_links l
                     WHERE l.user_id = u.id AND l.used_at IS NULL
                     ORDER BY l.created_at DESC LIMIT 1) AS link_expires_at
            FROM users u
            ORDER BY u.username COLLATE NOCASE
            """
        ).fetchall()
    return [_row_to_user(row) for row in rows]


def describe_status(user: Dict, now: Optional[datetime] = None) -> str:
    """A user's account state in plain words, for `ravel user list`."""
    now = now or _now()
    expires = user.get("link_expires_at")
    if expires:
        remaining = datetime.fromisoformat(expires) - now
        if remaining <= timedelta(0):
            waiting = "Invite" if user.get("link_purpose") == INVITE else "Password reset"
            return f"{waiting} link expired"
        days = -(-remaining // timedelta(days=1))  # round up: 6 days 23 h -> 7 days
        when = "within a day" if days <= 1 else f"in {days} days"
        if user.get("link_purpose") == RESET:
            return f"Password reset pending (link expires {when})"
        return f"Invite pending (link expires {when})"
    if user["has_password"]:
        return "Active"
    return "No password yet"


def has_admin() -> bool:
    """True if an admin account exists that can sign in (has a password)."""
    with store.connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM users WHERE role = ? AND password_hash IS NOT NULL LIMIT 1",
            (ADMIN,),
        ).fetchone()
    return row is not None


def create_admin(username: str, password: str, confirm: Optional[str] = None) -> Dict:
    """Create an admin with a password straight away (first-run setup)."""
    name = check_username(username)
    check_password(password, name, confirm)
    if get_user(name):
        raise AccountError(f"There's already an account called {name}. Choose another username.")
    now = _iso(_now())
    with store.connect() as conn:
        conn.execute(
            """
            INSERT INTO users (username, role, password_hash, created_at, password_set_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (name, ADMIN, hash_password(password), now, now),
        )
    return get_user(name)


def invite_user(username: str, role: str = MEMBER, invited_by: Optional[str] = None) -> str:
    """Create an account without a password and return its one-time invite token.

    Inviting someone who was invited before but never chose a password gives
    them a fresh link (and updates their role); their older links stop working.
    """
    name = check_username(username)
    role = parse_role(role)
    existing = get_user(name)
    if existing and existing["has_password"]:
        raise AccountError(
            f"{existing['username']} already has an account. To give them a new password, "
            f"run: ravel user reset-password {existing['username']}"
        )
    with store.connect() as conn:
        if existing:
            conn.execute("UPDATE users SET role = ? WHERE id = ?", (role, existing["id"]))
            user_id = existing["id"]
        else:
            cursor = conn.execute(
                "INSERT INTO users (username, role, created_at, invited_by) VALUES (?, ?, ?, ?)",
                (name, role, _iso(_now()), invited_by),
            )
            user_id = cursor.lastrowid
        return _issue_link(conn, user_id, INVITE)


def reset_password(username: str) -> str:
    """Turn off a user's password at once and return a one-time link to choose a new one."""
    user = get_user(username)
    if not user:
        raise AccountError(f"There's no account called {username.strip()}. See everyone with: ravel user list")
    with store.connect() as conn:
        conn.execute("UPDATE users SET password_hash = NULL WHERE id = ?", (user["id"],))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
        purpose = RESET if user["has_password"] or user.get("password_set_at") else INVITE
        return _issue_link(conn, user["id"], purpose)


# --- GPU limits (see gpu_limits.py) -------------------------------------------

MAX_GPU_LIMIT = 1000


def parse_gpu_limit(value) -> Optional[int]:
    """A whole number of GPUs, 0 or more; None for no limit (empty, "none" or "no limit")."""
    if value is None or (isinstance(value, str) and value.strip().lower() in ("", "none", "no limit")):
        return None
    text = str(value).strip()
    if isinstance(value, bool) or not re.fullmatch(r"[0-9]{1,9}", text) or int(text) > MAX_GPU_LIMIT:
        raise AccountError(f"A GPU limit is a whole number from 0 to {MAX_GPU_LIMIT:,}, like 2, or none for no limit.")
    return int(text)


def set_gpu_limit(username: str, value) -> Dict:
    """Set the most GPUs a person's running jobs may hold at once. Returns the account."""
    limit = parse_gpu_limit(value)
    user = get_user(username)
    if not user:
        raise AccountError(f"There's no account called {username.strip()}. See everyone with: ravel user list")
    with store.connect() as conn:
        conn.execute("UPDATE users SET gpu_limit = ? WHERE id = ?", (limit, user["id"]))
    return get_user(username)


def gpu_limits() -> Dict[str, int]:
    """Lowercase username -> limit, for everyone who has one."""
    with store.connect() as conn:
        rows = conn.execute("SELECT username, gpu_limit FROM users WHERE gpu_limit IS NOT NULL").fetchall()
    return {row["username"].lower(): row["gpu_limit"] for row in rows}


def describe_gpu_limit(user: Dict) -> str:
    """A sentence like: maya can use up to 2 GPUs at a time."""
    limit = user["gpu_limit"]
    if limit is None:
        return f"{user['username']} has no GPU limit."
    if limit == 0:
        return f"{user['username']} can only run jobs that need no GPU."
    return f"{user['username']} can use up to {limit} GPU{'' if limit == 1 else 's'} at a time."


# --- One-time links ----------------------------------------------------------

def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _issue_link(conn, user_id: int, purpose: str) -> str:
    """Create a link for ``user_id``, retiring any unused older ones."""
    now = _now()
    conn.execute(
        "UPDATE user_links SET used_at = ? WHERE user_id = ? AND used_at IS NULL",
        (_iso(now), user_id),
    )
    token = secrets.token_urlsafe(32)
    conn.execute(
        """
        INSERT INTO user_links (token_hash, user_id, purpose, created_at, expires_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (_hash_token(token), user_id, purpose, _iso(now), _iso(now + LINK_LIFETIME)),
    )
    return token


EXPIRED_LINK_MESSAGE = (
    "This link has expired. Links work for 7 days. Ask your admin to send you a new one."
)
USED_LINK_MESSAGE = (
    "This link has already been used, or a newer one was sent. If you've already chosen "
    "a password, you're all set. Otherwise, ask your admin for a new link."
)
UNKNOWN_LINK_MESSAGE = (
    "This link doesn't work. Check that you copied all of it, or ask your admin for a new one."
)


def lookup_link(token: str) -> Dict:
    """The user and purpose behind a link; AccountError if it can't be used."""
    with store.connect() as conn:
        row = conn.execute(
            """
            SELECT l.purpose, l.expires_at, l.used_at, u.*
            FROM user_links l JOIN users u ON u.id = l.user_id
            WHERE l.token_hash = ?
            """,
            (_hash_token(token),),
        ).fetchone()
    return _usable_link(row)


def _usable_link(row) -> Dict:
    if row is None:
        raise AccountError(UNKNOWN_LINK_MESSAGE)
    if row["used_at"]:
        raise AccountError(USED_LINK_MESSAGE)
    if datetime.fromisoformat(row["expires_at"]) <= _now():
        raise AccountError(EXPIRED_LINK_MESSAGE)
    link = _row_to_user(row)
    for key in ("expires_at", "used_at"):
        link.pop(key, None)
    return link


def accept_link(token: str, password: str, confirm: str) -> Dict:
    """Set the password a link was issued for; the link then stops working."""
    with store.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")  # so a link can't be used twice at once
        row = conn.execute(
            """
            SELECT l.purpose, l.expires_at, l.used_at, u.*
            FROM user_links l JOIN users u ON u.id = l.user_id
            WHERE l.token_hash = ?
            """,
            (_hash_token(token),),
        ).fetchone()
        link = _usable_link(row)
        check_password(password, link["username"], confirm)
        now = _iso(_now())
        conn.execute(
            "UPDATE users SET password_hash = ?, password_set_at = ? WHERE id = ?",
            (hash_password(password), now, link["id"]),
        )
        conn.execute(
            "UPDATE user_links SET used_at = ? WHERE token_hash = ?", (now, _hash_token(token))
        )
    return get_user(link["username"])


# --- Signing in ------------------------------------------------------------------

SESSION_LIFETIME = timedelta(days=14)
MAX_FAILURES = 5
PAUSE = timedelta(minutes=1)

SIGN_IN_FAILED_MESSAGE = (
    "That username and password don't match. Check for typos, "
    "or ask your admin for a password reset link."
)
SIGN_IN_PAUSED_MESSAGE = (
    "Too many wrong passwords for this username, so sign-in is paused for a minute. "
    "Please wait, then try again."
)

# Checked against when the username doesn't exist, so a wrong username takes
# as long as a wrong password and timing doesn't reveal which accounts exist.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def authenticate(username: str, password: str) -> Dict:
    """Check a sign-in attempt; returns the user or raises AccountError.

    After MAX_FAILURES wrong passwords in a row for a username, sign-in for
    that username pauses for PAUSE, even with the right password. Failures
    are counted for any username typed, so a pause doesn't reveal whether an
    account exists, and neither does the message for a wrong password.
    """
    name = username.strip()
    now = _now()
    with store.connect() as conn:
        row = conn.execute(
            "SELECT failures, paused_until FROM login_failures WHERE username = ?", (name,)
        ).fetchone()
    if row and row["paused_until"] and datetime.fromisoformat(row["paused_until"]) > now:
        raise AccountError(SIGN_IN_PAUSED_MESSAGE)

    with store.connect() as conn:
        user_row = conn.execute(
            "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (name,)
        ).fetchone()
    stored = user_row["password_hash"] if user_row else None
    ok = verify_password(password, stored or _DUMMY_HASH) and stored is not None

    with store.connect() as conn:
        if ok:
            conn.execute("DELETE FROM login_failures WHERE username = ?", (name,))
            return _row_to_user(user_row)
        failures = (row["failures"] if row else 0) + 1
        paused_until = _iso(now + PAUSE) if failures >= MAX_FAILURES else None
        conn.execute(
            """
            INSERT INTO login_failures (username, failures, paused_until) VALUES (?, ?, ?)
            ON CONFLICT(username) DO UPDATE SET failures = excluded.failures,
                                                paused_until = excluded.paused_until
            """,
            (name, 0 if paused_until else failures, paused_until),
        )
    raise AccountError(SIGN_IN_PAUSED_MESSAGE if paused_until else SIGN_IN_FAILED_MESSAGE)


def create_session(user_id: int) -> Dict[str, str]:
    """Start a session; returns its secret ``token`` (for the cookie) and ``csrf_token``."""
    token = secrets.token_urlsafe(32)
    csrf_token = secrets.token_urlsafe(32)
    now = _now()
    with store.connect() as conn:
        conn.execute(
            """
            INSERT INTO sessions (token_hash, user_id, csrf_token, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (_hash_token(token), user_id, csrf_token, _iso(now), _iso(now + SESSION_LIFETIME)),
        )
        # Tidy up: expired sessions are never valid again.
        conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (_iso(now),))
    return {"token": token, "csrf_token": csrf_token}


def get_session(token: Optional[str]) -> Optional[Dict]:
    """The signed-in user for a session cookie, with its ``csrf_token``; None if not valid."""
    if not token:
        return None
    with store.connect() as conn:
        row = conn.execute(
            """
            SELECT s.csrf_token, s.expires_at AS session_expires_at, u.*
            FROM sessions s JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = ?
            """,
            (_hash_token(token),),
        ).fetchone()
    if row is None:
        return None
    if datetime.fromisoformat(row["session_expires_at"]) <= _now() or not row["password_hash"]:
        end_session(token)
        return None
    return _row_to_user(row)


def end_session(token: Optional[str]) -> None:
    if not token:
        return
    with store.connect() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash_token(token),))


def end_all_sessions(user_id: int) -> None:
    with store.connect() as conn:
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


def accounts_exist() -> bool:
    with store.connect() as conn:
        return conn.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None


def anyone_can_sign_in() -> bool:
    with store.connect() as conn:
        return (
            conn.execute("SELECT 1 FROM users WHERE password_hash IS NOT NULL LIMIT 1").fetchone()
            is not None
        )


# --- Links people can open -----------------------------------------------------

def web_url_for(host: str, port: int) -> str:
    """The address teammates should use for a ``ravel web`` listening on host:port."""
    if host in ("0.0.0.0", "::", ""):
        host = socket.getfqdn() or socket.gethostname()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{port}"


def resolve_web_url(explicit: Optional[str] = None) -> str:
    """Where links should point: --url, then RAVEL_WEB_URL, then the last `ravel web`."""
    import os

    url = explicit or os.environ.get("RAVEL_WEB_URL") or store.get_meta("web_url") or DEFAULT_WEB_URL
    return url.rstrip("/")


def is_local_url(url: str) -> bool:
    from urllib.parse import urlparse

    return (urlparse(url).hostname or "") in LOCAL_HOSTS


def link_url(token: str, base_url: str) -> str:
    return f"{base_url.rstrip('/')}/account/{token}"
