"""Sign-in, sessions and CSRF protection for the web UI.

Sign-in is required whenever any account exists, or when the app was started
to listen beyond this computer (``require_sign_in``). A single-user install on
127.0.0.1 with no accounts works as before, with no sign-in.

Sessions live in the database (see ravel.accounts), so signing out, a
password reset or removing an actor ends them at once. The cookie holds a
random secret; the database stores only its hash.

Every request that changes something (anything but GET, HEAD, OPTIONS) needs
a CSRF token, sent as the ``csrf_token`` form field or the ``X-CSRF-Token``
header. A signed-in actor's token belongs to their session; before signing
in, the token is a matching cookie (double submit). Requests from another
site are also refused by their ``Origin`` / ``Sec-Fetch-Site`` headers.
"""
import hmac
import secrets
from typing import Optional
from urllib.parse import urlparse

from flask import (
    Flask,
    g,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)

from ravel import accounts
from ravel_web.errors import error_response

SESSION_COOKIE = "ravel_session"
CSRF_COOKIE = "ravel_csrf"
NOT_FROM_HERE_MESSAGE = "ravel only accepts changes made from its own pages. Open ravel at its usual address and try again there."
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

# Endpoints anyone may open without signing in. The invite/reset link page is
# authorised by the secret in its own URL, so it also skips the CSRF check.
OPEN_ENDPOINTS = {"login", "account_link", "static", "docs_page"}
NO_CSRF_ENDPOINTS = {"account_link"}

EXPIRED_FORM_MESSAGE = "This page was open for a while, so please try again."
STALE_PAGE_MESSAGE = "This page is out of date, maybe because you signed in again somewhere else. Reload it, then try again."
SIGN_IN_AGAIN_MESSAGE = "Please sign in again."


def init_auth(app: Flask, require_sign_in: bool = False) -> None:
    app.config["RAVEL_REQUIRE_SIGN_IN"] = require_sign_in

    @app.before_request
    def _load_actor():
        g.actor = accounts.get_session(request.cookies.get(SESSION_COOKIE))
        g.new_csrf_cookie = None
        g.clear_session_cookie = bool(request.cookies.get(SESSION_COOKIE)) and g.actor is None

        if request.method not in SAFE_METHODS and request.endpoint not in NO_CSRF_ENDPOINTS:
            problem = _cross_site_problem() or _csrf_problem()
            if problem:
                return _refuse(problem)

        if request.endpoint in OPEN_ENDPOINTS or not sign_in_required():
            return None
        if g.actor is None:
            if request.path.startswith("/api/"):
                return jsonify({"error": SIGN_IN_AGAIN_MESSAGE, "sign_in": url_for("login")}), 401
            return redirect(url_for("login", next=_current_path()))
        return None

    @app.after_request
    def _set_cookies(response):
        if g.get("new_csrf_cookie"):
            _set_cookie(response, CSRF_COOKIE, g.new_csrf_cookie, max_age=None)
        if g.get("clear_session_cookie"):
            response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    @app.context_processor
    def _template_globals():
        actor = g.get("actor")
        return {"actor": actor, "csrf_token": csrf_token(), "needs_sign_in": _signed_out(actor)}

    @app.route("/login", methods=["GET", "POST"])
    def login():
        next_path = _safe_next(request.args.get("next"))
        if not sign_in_required():
            return redirect(next_path)
        if g.actor is not None and request.method == "GET":
            return redirect(next_path)

        notice = "You're signed out." if request.args.get("signed_out") else None
        username = request.args.get("username", "")
        if request.method == "POST":
            username = request.form.get("username", "")
            try:
                user = accounts.authenticate(username, request.form.get("password", ""))
            except accounts.AccountError as exc:
                return _login_page(next_path, username=username, error=str(exc)), 401
            if g.actor is not None:
                accounts.end_session(request.cookies.get(SESSION_COOKIE))
            session = accounts.create_session(user["id"])
            response = redirect(next_path)
            _set_cookie(
                response,
                SESSION_COOKIE,
                session["token"],
                max_age=int(accounts.SESSION_LIFETIME.total_seconds()),
            )
            g.clear_session_cookie = False
            return response
        return _login_page(next_path, username=username, notice=notice)

    @app.post("/logout")
    def logout():
        accounts.end_session(request.cookies.get(SESSION_COOKIE))
        g.clear_session_cookie = True
        return redirect(url_for("login", signed_out=1))


def sign_in_required() -> bool:
    from flask import current_app

    return bool(current_app.config.get("RAVEL_REQUIRE_SIGN_IN")) or accounts.accounts_exist()


def _signed_out(actor: Optional[dict]) -> bool:
    if actor is not None:
        return False
    try:
        return sign_in_required()
    except Exception:
        return True  # an error page is being shown because the database can't be read


def acting_actor() -> Optional[dict]:
    """Who this request acts for, for permission checks (ravel.permissions).

    The signed-in actor. Without sign-in (a single-user install on localhost,
    no accounts) the web UI acts for the OS user running it, with full rights,
    the same as the command line. None if sign-in is required but missing,
    which permission checks refuse.
    """
    actor = g.get("actor")
    if actor is not None:
        return actor
    if sign_in_required():
        return None
    return {"username": accounts.cli_owner(), "role": accounts.ADMIN, "local": True}


def job_owner() -> str:
    """Who owns a job started by this request: the actor it acts for."""
    actor = acting_actor()
    return actor["username"] if actor else accounts.cli_owner()


def csrf_token() -> str:
    """The token forms and API calls must send back on this request."""
    actor = g.get("actor")
    if actor is not None:
        return actor["csrf_token"]
    token = request.cookies.get(CSRF_COOKIE) or g.get("new_csrf_cookie")
    if not token:
        token = secrets.token_urlsafe(32)
        g.new_csrf_cookie = token
    return token


def _csrf_problem() -> Optional[str]:
    sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""
    actor = g.get("actor")
    expected = actor["csrf_token"] if actor is not None else request.cookies.get(CSRF_COOKIE, "")
    if not sent or not expected or not hmac.compare_digest(sent, expected):
        return EXPIRED_FORM_MESSAGE
    return None


def _cross_site_problem() -> Optional[str]:
    if request.headers.get("Sec-Fetch-Site") == "cross-site":
        return NOT_FROM_HERE_MESSAGE
    origin = request.headers.get("Origin")
    if origin and origin != "null" and urlparse(origin).netloc != request.host:
        return NOT_FROM_HERE_MESSAGE
    return None


def _refuse(message: str):
    if request.endpoint == "login":
        next_path = _safe_next(request.args.get("next"))
        return _login_page(next_path, username=request.form.get("username", ""), error=message), 403
    # Only the sign-in form comes back with a fresh token; other pages need a reload.
    message = STALE_PAGE_MESSAGE if message == EXPIRED_FORM_MESSAGE else message
    return error_response("That didn't work", message, 403)


def _login_page(next_path: str, username: str = "", error: Optional[str] = None, notice: Optional[str] = None):
    response = make_response(
        render_template(
            "login.html",
            page_title="Sign in",
            next_path=next_path,
            username=username,
            error=error,
            notice=notice,
            anyone_can_sign_in=accounts.anyone_can_sign_in(),
        )
    )
    response.headers["Cache-Control"] = "no-store"
    return response


def _set_cookie(response, name: str, value: str, max_age: Optional[int]) -> None:
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        path="/",
        httponly=True,
        samesite="Lax",
        secure=request.is_secure,
    )


def _current_path() -> str:
    path = request.full_path
    return path[:-1] if path.endswith("?") else path


def _safe_next(value: Optional[str]) -> str:
    """Only allow redirects to a path on this site (no //evil.com or http://...)."""
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc:
        return "/"
    return value
