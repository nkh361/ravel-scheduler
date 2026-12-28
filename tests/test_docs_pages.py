"""The help pages: all there, linked in order, readable without an account, and private."""
import os
import re

import pytest

from ravel import accounts
from ravel_web import docs
from ravel_web.app import create_app

SLUGS = [page.slug for page in docs.PAGES]


@pytest.fixture(autouse=True)
def _state(monkeypatch, tmp_path):
    monkeypatch.setenv("RAVEL_STATE_DIR", str(tmp_path / "private-folder"))
    monkeypatch.delenv("RAVEL_DB_PATH", raising=False)


def _page(slug, client=None):
    answer = (client or create_app().test_client()).get(f"/docs/{slug}")
    assert answer.status_code == 200
    return answer.text


def test_docs_opens_on_the_first_page():
    client = create_app().test_client()
    assert "<h1>Welcome</h1>" in client.get("/docs").text


@pytest.mark.parametrize("slug", SLUGS)
def test_sidebar_and_sections(slug):
    text = _page(slug)
    sidebar = text[text.index('class="pages"'):text.index("</details>")]
    assert re.findall(r'href="/docs/([^"]+)"', sidebar) == SLUGS
    assert re.findall(r'href="/docs/([^"]+)" aria-current="page"', sidebar) == [slug]
    article = text[text.index("<article>"):text.index("</article>")]
    ids = re.findall(r'<h2 id="([^"]+)">', article)
    assert ids and len(ids) == len(set(ids)) == article.count("<h2")
    toc = text[text.index('class="toc"'):text.index("<script>")]
    assert re.findall(r'href="#([^"]+)"', toc) == ids


def test_previous_and_next_go_through_every_page():
    seen, slug = [], SLUGS[0]
    while slug:
        text = _page(slug)
        previous = re.search(r'rel="prev" href="/docs/([^"]+)"', text)
        assert (previous.group(1) if previous else None) == (seen[-1] if seen else None)
        seen.append(slug)
        following = re.search(r'rel="next" href="/docs/([^"]+)"', text)
        slug = following.group(1) if following else None
    assert seen == SLUGS


@pytest.mark.parametrize("slug", SLUGS)
def test_links_and_pictures_work(slug):
    client = create_app().test_client()
    text = _page(slug, client)
    for link in set(re.findall(r'(?:href|src)="(/(?:docs|static)[^"]*)"', text)):
        path, _, anchor = link.partition("#")
        answer = client.get(path)
        assert answer.status_code == 200, link
        assert not anchor or f'id="{anchor}"' in answer.text, link
        answer.close()
    assert all(alt.strip() for alt in re.findall(r'<img [^>]*alt="([^"]*)"', text))
    assert text.count("<img ") == text.count(' alt="')


def test_every_picture_is_used():
    used = "".join(_page(slug) for slug in SLUGS)
    for name in os.listdir(os.path.join(os.path.dirname(docs.__file__), "static", "docs")):
        assert f"/static/docs/{name}" in used


@pytest.mark.parametrize("slug", SLUGS)
def test_open_without_signing_in_and_says_nothing_about_this_machine(slug, tmp_path):
    accounts.create_admin("zelda-q", "correct horse battery")
    client = create_app(require_sign_in=True).test_client()
    text = _page(slug, client)
    assert "zelda-q" not in text and "private-folder" not in text
    assert os.path.expanduser("~") not in text
    assert '<a href="/login">Sign in</a>' in text and 'href="/new"' not in text


def test_unknown_page():
    answer = create_app().test_client().get("/docs/nope")
    assert answer.status_code == 404
    assert "There&#39;s no page here" in answer.text or "There's no page here" in answer.text


@pytest.mark.parametrize("path", ["/", "/new", "/people", "/jobs/nope", "/docs"])
def test_every_page_links_to_help(path):
    assert 'href="/docs"' in create_app().test_client().get(path).text


def test_numbers_come_from_the_code(monkeypatch):
    monkeypatch.setattr(accounts, "MIN_PASSWORD_LENGTH", 77)
    assert "at least 77 characters" in _page("first-job")
