"""A fake Indico site on localhost, and real git-annex repositories.

The site serves the few endpoints the client uses, from a dict that a test
may change (to upload a file again, say), and refuses protected events and
files to requests without the token.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

import pytest

TOKEN = "indp_secret-test-token"
#: A token with the scope read:legacy_api only: good for the export API, refused by web pages.
NARROW = "indp_narrow-test-token"
#: What Indico puts in the forms of someone who is not signed in.
CSRF = "00000000-0000-0000-0000-000000000000"


def git(root: Path, *args, input=None) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, text=True,
                          input=input).stdout


class Site:
    """What the fake site holds: events by number, files by path, categories by number."""

    def __init__(self, base: str):
        self.base = base
        self.events: dict[int, dict] = {}
        self.files: dict[str, bytes] = {}
        self.categories: dict[int, dict] = {}
        self.protected: set[int] = set()
        #: The access keys of the events that need one.
        self.keys: dict[int, str] = {}
        #: By session (its cookie): the keys given in it, by event.
        self.sessions: dict[str, dict[int, str]] = {}
        #: The export API's answers for events with a key, which it keeps by who asked and what for, whatever
        #: the session.
        self.cache: dict[tuple, dict] = {}
        self.log: list[str] = []

    def attachment(self, event: int, folder: int, number: int, name: str, data: bytes, where: str = "",
                   checksum=True) -> dict:
        path = f"/event/{event}/{where}attachments/{folder}/{number}/{quote(name)}"
        self.files[path] = data
        record = {"_type": "attachment", "id": number, "type": "file", "title": name, "filename": name,
                  "download_url": self.base + path, "content_type": "application/pdf", "size": len(data),
                  "modified_dt": "2026-10-01T10:00:00+00:00", "is_protected": event in self.protected}
        if checksum:
            record["checksum"] = hashlib.md5(data).hexdigest()
        return record

    def upload(self, record: dict, data: bytes) -> None:
        """Upload a file again: same URL, other bytes."""
        self.files[urlsplit(record["download_url"]).path] = data
        record.update(size=len(data), checksum=hashlib.md5(data).hexdigest())

    def event(self, number: int, title: str, day: str, category: int = 7, files=(), contributions=()) -> dict:
        record = {
            "_type": "Conference", "id": str(number), "title": title, "categoryId": category,
            "category": "Group meetings", "url": f"{self.base}/event/{number}/",
            "startDate": {"date": day, "time": "10:00:00", "tz": "UTC"},
            "endDate": {"date": day, "time": "11:00:00", "tz": "UTC"},
            "description": f'<p>See <a href="{self.base}/event/{number}/contributions/501/">the talk</a>.</p>',
            "chairs": [{"fullName": "Viren, Brett"}], "material": [{"repeat": True}],
            "folders": [{"_type": "folder", "id": 9, "title": None, "attachments": list(files)}],
            "contributions": list(contributions), "sessions": [],
        }
        self.events[number] = record
        return record


class Handler(BaseHTTPRequestHandler):
    site: Site

    def log_message(self, *args):
        pass

    def _send(self, status: int, body: bytes, kind="application/json", head=False):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _json(self, data, status=200):
        self._send(status, json.dumps(data).encode())

    def _authorized(self, web: bool = False) -> bool:
        given = self.headers.get("Authorization")
        return given == f"Bearer {TOKEN}" or (not web and given == f"Bearer {NARROW}")

    def _scope_refused(self, head=False) -> bool:
        """Indico refuses a token without the scope a web page needs, even for a public page."""
        if self.headers.get("Authorization") == f"Bearer {NARROW}":
            body = json.dumps({"message": "The request requires higher privileges than provided by "
                                          "the access token."}).encode()
            self._send(403, body, head=head)
            return True
        return False

    def _session(self) -> str | None:
        m = re.search(r"indico_session=(\w+)", self.headers.get("Cookie") or "")
        return m[1] if m else None

    def _locked(self, number: int, session: str | None = None) -> bool:
        """Whether an event needs an access key that was not given in the session."""
        given = self.site.sessions.get(session or self._session(), {})
        return number in self.site.keys and given.get(number) != self.site.keys[number]

    def _key_form(self, number: int, head=False):
        self._send(200, f"""<html><form action="/event/{number}/key-access" method="post">
            <input type="hidden" value="{CSRF}" name="csrf_token"><input type="password" name="access_key">
            </form></html>""".encode(), "text/html; charset=utf-8", head)

    def do_POST(self):
        path = urlsplit(self.path).path
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()).items()}
        self.site.log.append(f"POST {path}")
        m = re.fullmatch(r"/event/(\d+)/key-access", path)
        if not m:
            return self._json({"message": "not found"}, 404)
        if self.headers.get("Authorization"):  # neither token may write
            return self._json({"message": "The request requires higher privileges than provided"}, 403)
        if form.get("csrf_token") != CSRF:
            return self._json({"message": "It looks like there was a problem with your current session"}, 400)
        session = self._session() or f"s{len(self.site.sessions)}"
        self.site.sessions.setdefault(session, {})[int(m[1])] = form.get("access_key", "")
        body = json.dumps({"valid": not self._locked(int(m[1]), session)}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Set-Cookie", f"indico_session={session}; Path=/; HttpOnly")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _event_page(self, number: int, head: bool):
        if number not in self.site.events:
            return self._send(404, b"<html><title>Not Found</title></html>", "text/html", head)
        if self._locked(number):
            return self._key_form(number, head)
        if number in self.site.protected and not self._authorized(web=True):
            self.send_response(302)
            self.send_header("Location", "/login/")
            self.send_header("Content-Length", "0")
            return self.end_headers()
        return self._send(200, b"<html>The event</html>", "text/html", head)

    def _event_list(self, category: int, query: dict):
        """The events on a category's page: also those the asker may not see."""
        if not query.get("before") and not query.get("after"):
            return self._json({"message": "before or after must be given"}, 400)
        shown = [(n, e) for n, e in self.site.events.items() if e["categoryId"] == category
                 and query.get("after", "0") <= e["startDate"]["date"][:7] < query.get("before", "9")]
        return self._json({"success": True, "html": "".join(
            f'<li><a class="icon-calendar" href="/event/{n}/event.ics"></a>'
            f'<a href="{self.site.base}/event/{n}/">{e["title"]}</a></li>' for n, e in shown)})

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        parts = urlsplit(self.path)
        path, query = parts.path, {k: v[0] for k, v in parse_qs(parts.query).items()}
        self.site.log.append(path)
        if path.startswith("/export/event/"):
            number = int(path.split("/")[-1].removesuffix(".json"))
            if number in self.site.protected and not self._authorized():
                return self._json({"message": "Access denied"}, 403)
            found = [self.site.events[number]] if number in self.site.events and not self._locked(number) else []
            answer = {"count": len(found), "results": found}
            if number in self.site.keys:
                answer = self.site.cache.setdefault((self.headers.get("Authorization"), self.path), answer)
            return self._json(answer)
        if path.startswith("/export/categ/"):
            number = int(path.split("/")[-1].removesuffix(".json"))
            first, last = query.get("from", "0000"), query.get("to", "9999")
            offset, limit = int(query.get("offset", 0)), int(query.get("limit", 1000))
            listed = [{k: v for k, v in e.items() if k not in ("contributions", "sessions")}
                      for e in self.site.events.values()
                      if e["categoryId"] in self.site.categories.get(number, {}).get("below", {number})
                      and first <= e["startDate"]["date"] <= last and int(e["id"]) not in self.site.protected
                      and not self._locked(int(e["id"]))]
            page = listed[offset:offset + limit]
            info = {"eventCategories": [{"categoryId": number, "path": [
                {"id": 0, "name": "Home"}, {"id": number, "name": "Group meetings"}]}]}
            return self._json({"count": len(page), "results": page, "additionalInfo": info})
        if path.startswith("/category/") and path.endswith("/info"):
            if self._scope_refused():
                return
            number = int(path.split("/")[2])
            c = self.site.categories.get(number)
            if not c:
                return self._json({"message": "not found"}, 404)
            return self._json({"category": c["info"], "subcategories": [], "success": True})
        if m := re.fullmatch(r"/category/(\d+)/event-list", path):
            return None if self._scope_refused() else self._event_list(int(m[1]), query)
        if m := re.fullmatch(r"/event/(\d+)/", path):
            return self._event_page(int(m[1]), head)
        if path == "/api/user/":
            return self._json({"full_name": "Brett Viren", "email": "bv@example.org"} if self._authorized() else None)
        if path in self.site.files:
            if self._scope_refused(head):
                return
            number = int(path.split("/")[2])
            if self._locked(number):
                return self._key_form(number, head)
            if number in self.site.protected and not self._authorized(web=True):
                return self._send(403, b"<html><title>Forbidden</title></html>", "text/html", head)
            return self._send(200, self.site.files[path], "application/octet-stream", head)
        if unquote(path) != path and quote(unquote(path)) in self.site.files:
            return self._send(200, self.site.files[quote(unquote(path))], "application/octet-stream", head)
        return self._json({"message": "not found"}, 404)


@pytest.fixture
def site():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    s = Site(base)
    server.RequestHandlerClass = type("H", (Handler,), {"site": s})
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield s
    server.shutdown()


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path_factory):
    """No user git config, a fixed author, and this package's programs on PATH."""
    home = tmp_path_factory.mktemp("home")
    (home / "gitconfig").write_text("[indico]\n\tpause = 0\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "gitconfig"))
    for k, v in (("GIT_AUTHOR_NAME", "t"), ("GIT_AUTHOR_EMAIL", "t@example.org"),
                 ("GIT_COMMITTER_NAME", "t"), ("GIT_COMMITTER_EMAIL", "t@example.org")):
        monkeypatch.setenv(k, v)
    for k in [k for k in os.environ if k.startswith(("INDICO_TOKEN", "INDICO_ACCESS_KEY"))]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])


@pytest.fixture
def repo(tmp_path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q")
    git(r, "annex", "init", "-q", "test")
    return r
