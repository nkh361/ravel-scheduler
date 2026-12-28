"""The help pages at /docs: how to use ravel's web pages, and how to run them for a team.

Each page is a template in ``templates/docs/`` named after its slug, holding
only the page's own text. ``PAGES`` sets the order, which the sidebar and the
Previous and Next links follow. To add a page, add a line here and the template.

Anyone who can reach ravel can read them, signed in or not, so nothing about
this machine (paths, people, jobs) may go in them.
"""
import re
from typing import Dict, List, NamedTuple

from flask import Flask, abort, render_template
from markupsafe import Markup

from ravel import accounts, jobspec, permissions, starter, store
from ravel_web import server


class Page(NamedTuple):
    slug: str
    title: str
    group: str
    summary: str  # one line, for the welcome page


USING = "Using ravel"
RUNNING = "Running ravel for a team"

PAGES = (
    Page("welcome", "Welcome", USING, "What ravel does and where to start."),
    Page("first-job", "Start your first job", USING, "From your invite link to a finished job, with pictures."),
    Page("manage-jobs", "Follow and manage jobs", USING, "Read the log, stop, undo, run again and find old jobs."),
    Page("waiting", "Why is my job waiting?", USING, "What each reason means and who goes next."),
    Page("commands", "Type your own commands", USING, "For power users and admins: jobs without a recipe."),
    Page("setup", "Set up ravel for your team", RUNNING, "Install it, open it to your network and invite people."),
    Page("recipes", "Write a recipe", RUNNING, "Turn a command into a form your team can fill in."),
    Page("people", "People and GPU limits", RUNNING, "Roles, forgotten passwords and sharing the GPUs."),
    Page("problems", "When something goes wrong", RUNNING, "Codes, logs and the usual fixes."),
    Page("command-line", "Command line reference", RUNNING, "The commands and settings in one place."),
)
_SECTION = re.compile(r'<h2 id="([^"]+)">(.*?)</h2>', re.S)


def init_docs(app: Flask) -> None:
    @app.get("/docs")
    @app.get("/docs/<slug>")
    def docs_page(slug: str = PAGES[0].slug):
        position = next((i for i, page in enumerate(PAGES) if page.slug == slug), None)
        if position is None:
            abort(404)
        body = render_template(f"docs/{slug}.html", pages=PAGES, **_facts())
        return render_template(
            "docs/_layout.html",
            page=PAGES[position],
            groups=_groups(),
            body=Markup(body),
            sections=[(anchor, Markup(title)) for anchor, title in _SECTION.findall(body)],
            previous=PAGES[position - 1] if position else None,
            next=PAGES[position + 1] if position + 1 < len(PAGES) else None,
        )


def _groups() -> Dict[str, List[Page]]:
    groups: Dict[str, List[Page]] = {}
    for page in PAGES:
        groups.setdefault(page.group, []).append(page)
    return groups


def _facts() -> dict:
    """Numbers the pages mention, from the code that uses them, so they stay true."""
    return {
        "min_password": accounts.MIN_PASSWORD_LENGTH,
        "link_days": accounts.LINK_LIFETIME.days,
        "session_days": accounts.SESSION_LIFETIME.days,
        "max_failures": accounts.MAX_FAILURES,
        "undo_seconds": store.UNDO_CANCEL_SECONDS,
        "restore_days": store.RESTORE_DAYS,
        "max_priority": permissions.MEMBER_MAX_PRIORITY,
        "default_hours": jobspec.DEFAULT_TIME_LIMIT // 3600,
        "threads": server.DEFAULT_THREADS,
        "sample_recipe": starter.original("feature-pipeline.yaml"),
    }
