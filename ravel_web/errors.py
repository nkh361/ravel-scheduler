"""What people see when something goes wrong: plain words and a next step.

Refusals that ravel expects ("Only maya can stop this job") are answered where
they happen. This module catches everything else:

- problems with a known cause, such as a busy database or a full disk, say
  what it is and what to do (``KNOWN`` below);
- anything else gets a short code. The page shows only the code; the time, the
  request and the full traceback go to ``web.log`` in ravel's folder under it.

No exception text ever goes into a response: it can hold paths, and it means
nothing to the person reading it.
"""
import errno
import json
import os
import secrets
import sqlite3
import sys
import threading
import time
import traceback
from datetime import datetime
from typing import Dict, Iterable, Iterator, NamedTuple, Optional, Tuple

from flask import Flask, g, has_request_context, jsonify, make_response, render_template, request
from werkzeug.exceptions import HTTPException

from ravel import accounts, store

LOG_NAME = "web.log"
MAX_LOG_BYTES = 2 * 1024 * 1024  # then it becomes web.log.1, replacing the last one
CODE_CHARS = "ABCDEFGHJKMNPQRTUVWXYZ2346789"  # none that look alike, as people read codes out
CODE_LENGTH = 6
SAME_CODE_SECONDS = 600  # pages ask every few seconds: one lasting problem keeps one code

BUSY = "ravel is busy right now. Wait a few seconds, then try again."
DISK_FULL = "The disk ravel uses is full. Once your admin has freed some space on the machine ravel runs on, try again."
CANT_OPEN = (
    "ravel can't use its own files. Your admin can check that ravel's folder is still there "
    "and that ravel is allowed to change it."
)
DAMAGED = "ravel's database is damaged, so it can't be read. Your admin will need to restore it from a backup."

BAD_REQUEST = "ravel couldn't understand that request. Reload the page, then try again."
HTTP_MESSAGES = {
    404: ("There's no page here", "The link may be old or mistyped. Your jobs are on the Jobs page."),
    405: ("That can't be done here", "This address doesn't do that. Go to the Jobs page and start again from there."),
    413: ("That's too much at once", "What you sent is too big. Make it shorter, then try again."),
}

_lock = threading.Lock()
_recent: Dict[Tuple, Tuple[str, float]] = {}


class Problem(NamedTuple):
    message: str
    status: int
    code: Optional[str]  # None if the message already says all there is to know


def init_errors(app: Flask) -> None:
    @app.errorhandler(HTTPException)
    def _http_error(exc: HTTPException):
        original = getattr(exc, "original_exception", None)
        if original is not None or (exc.code or 500) >= 500:
            return _crashed(original or exc)
        if exc.code < 400:
            return exc  # a redirect
        title, message = HTTP_MESSAGES.get(exc.code, ("That didn't work", BAD_REQUEST))
        response = error_response(title, message, exc.code)
        if getattr(exc, "valid_methods", None):
            response.headers["Allow"] = ", ".join(exc.valid_methods)
        return response

    @app.errorhandler(Exception)
    def _crashed(exc: Exception):
        problem = describe(exc)
        title = "Something went wrong" if problem.code else "ravel is busy"
        return error_response(title, problem.message, problem.status, problem.code)


def error_response(title: str, message: str, status: int, code: Optional[str] = None):
    """A problem as JSON for the API, or as a page. Must work without the database."""
    if request.path.startswith("/api/"):
        body = {"error": message}
        if code:
            body["code"] = code
        response = jsonify(body)
    else:
        retry = status >= 500 and request.method == "GET"
        response = make_response(render_template("error.html", page_title=title, message=message, retry=retry))
    response.status_code = status
    response.headers["Cache-Control"] = "no-store"
    return response


def describe(exc: BaseException) -> Problem:
    """What to tell people about an unexpected exception. Logs it too."""
    code = record(exc)
    message = known_cause(exc)
    if message == BUSY:
        return Problem(BUSY, 503, None)
    if message:
        return Problem(f"{message} (Code {code}.)", 503, code)
    if has_request_context() and request.endpoint == "start_job":
        # It may have got as far as queueing the job: don't invite a second one.
        first = "Something went wrong in ravel, and your job may not have started. Look for it on the Jobs page before you run it again."
        again = "If it isn't there"
    else:
        first, again = "Something went wrong in ravel. Try again in a moment.", "If it keeps happening"
    if _is_admin():
        return Problem(f"{first} {again}, look for code {code} in {log_path()} to see why.", 500, code)
    return Problem(f"{first} {again}, give your admin this code: {code}.", 500, code)


def known_cause(exc: BaseException) -> Optional[str]:
    """Plain words for a problem whose cause ravel recognises, or None."""
    if isinstance(exc, sqlite3.Error):
        text = str(exc).lower()
        if "locked" in text or "busy" in text:
            return BUSY
        if "is full" in text:
            return DISK_FULL
        if "unable to open" in text or "readonly" in text:
            return CANT_OPEN
        if "malformed" in text or "not a database" in text:
            return DAMAGED
        return None
    if isinstance(exc, OSError):
        if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)):
            return DISK_FULL
        if exc.errno in (errno.EMFILE, errno.ENFILE):
            return BUSY
        if isinstance(exc, PermissionError):
            return CANT_OPEN
    return None


# --- The log -----------------------------------------------------------------

def log_path() -> str:
    return os.path.join(store.state_dir(), LOG_NAME)


def record(exc: BaseException, where: Optional[str] = None) -> str:
    """Write an exception's full details to the log; returns the code they're under.

    The same problem in the same place within SAME_CODE_SECONDS keeps its code
    and isn't written again. Never raises: a full disk must not hide the answer.
    """
    where = where or request_line()
    frames = traceback.extract_tb(exc.__traceback__)
    spot = (frames[-1].filename, frames[-1].lineno) if frames else None
    key = (log_path(), where, type(exc), str(exc), spot)
    now = time.monotonic()
    with _lock:
        for old in [k for k, (_, at) in _recent.items() if now - at > SAME_CODE_SECONDS]:
            del _recent[old]
        if key in _recent:
            return _recent[key][0]
        code = "".join(secrets.choice(CODE_CHARS) for _ in range(CODE_LENGTH))
        _recent[key] = (code, now)
        details = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        entry = f"[{datetime.now().isoformat(timespec='seconds')}] code {code}: {where}\n{details}\n"
        try:
            _write(entry)
            note = f"ravel web: something went wrong (code {code}). Details: {log_path()}\n"
        except OSError:
            note = entry  # nowhere else to keep it
    try:
        sys.stderr.write(note)
    except (OSError, ValueError, AttributeError, UnicodeError):
        pass  # no terminal
    return code


def _write(entry: str) -> None:
    path = log_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        if os.path.getsize(path) > MAX_LOG_BYTES:
            os.replace(path, f"{path}.1")
    except OSError:
        pass  # not there yet, or open in another program
    # Tracebacks can hold what someone typed: only ravel's own user may read them.
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace") as log:
        log.write(entry)


def request_line() -> str:
    """The current request, for the log. Leaves out the query, and an account link's secret."""
    if not has_request_context():
        return "outside a request"
    path = "/account/..." if request.path.startswith("/account/") else request.path
    actor = g.get("actor")
    return f"{request.method} {ascii(path)}" + (f" by {actor['username']}" if actor else "")


def _is_admin() -> bool:
    from ravel_web.auth import acting_actor

    try:
        return (acting_actor() or {}).get("role") == accounts.ADMIN
    except Exception:
        return False  # the database may be what's broken


# --- Log streams ---------------------------------------------------------------

def guard_stream(events: Iterable[str]) -> Iterator[str]:
    """Server-sent events that end with a ``problem`` event, ``{"error"}``, if
    something goes wrong: by then the response has started, so it's too late
    for an error answer."""
    where = request_line()  # the request is over by the time the stream runs

    def guarded():
        try:
            yield from events
        except Exception as exc:
            busy = known_cause(exc) == BUSY
            code = record(exc, where)
            why = "ravel is busy" if busy else f"Something went wrong, code {code}"
            yield f"event: problem\ndata: {json.dumps({'error': f'{why}. Trying again…'})}\n\n"

    return guarded()
