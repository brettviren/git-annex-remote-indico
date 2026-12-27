# SPDX-FileCopyrightText: 2026 Brett Viren <brett.viren@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later

"""A barebones client of the HTTP API of one Indico site.

Ported from orgface (``orgface.httpclient`` and
``orgface.sources.indico.client``).  Only the standard library is used.

What the site offers is the "legacy" export API:

``export/categ/ID.json``
    The events in a category *and all below it*.  ``detail`` says how much
    of each; ``from``/``to`` bound the days, ``limit``/``offset`` page.
``export/event/ID.json``
    One event; with ``detail=sessions`` also its timetable: sessions with
    their contributions, contributions with their sub-contributions, and
    the folders of attachments of each.
``category/ID/info``
    A category: its title and where it is in the tree of categories.

**A page may be short and a later one not.**  The site applies ``limit``
before it removes the events the caller may not see, so only a few empty
pages in a row mean the end.  See :meth:`Client.events`.

**Credentials** are a personal access token, ``indp_...``, sent as a
bearer token.  ``read:legacy_api`` is the scope the export API needs; files
of protected events are web pages, which need ``read:everything``.  The
token goes to this site only: a redirect to another host drops it.

**An access key** opens an event to whoever knows it, signed in or not.  For
an event that needs one, the export API answers that there is no such event,
and the event's pages and files answer 200 with a form that asks for the key.
What the form sends is kept in a session of the site, which the export API
heeds too, also beside a token.  :meth:`Client.unlock` does what the form
does, in a session used for nothing but the events it opened.  The site keeps
answers of its export API for a while *without* regard to the session, so
what is asked in one has a random parameter: otherwise the site could answer
from before the key, or give the event to anyone who asks next.

Some sites (FNAL's) put a gateway before Indico that refuses the user
agents of programs it does not know, so the user agent is a setting.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import tempfile
import time
from collections.abc import Callable, Iterator
from datetime import date, timedelta
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, Request, build_opener

from . import __version__
from .access import AccessKey, AccessKeyError, Keys, names

log = logging.getLogger(__name__)

USER_AGENT = f"git-annex-remote-indico/{__version__}"

#: HTTP statuses worth another try: too many requests, and a server having a bad moment.
RETRY = frozenset({429, 500, 502, 503, 504})

#: The most events a page can ask for, by ``detail``; the site refuses more.
MAX_PAGE = {"events": 1000, "contributions": 500, "subcontributions": 500, "sessions": 100}

#: Pages in a row with nothing in them that mean there is nothing more.
EMPTY_PAGES = 3


class IndicoError(Exception):
    """The site could not be asked, or did not answer in a way that makes sense.

    ``status`` is the HTTP status it answered with, or None if it did not answer.
    """

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class KeyNeeded(IndicoError):
    """What was asked for is in an event that is opened with an access key."""

    def __init__(self, message: str) -> None:
        super().__init__(message, 403)


#: The event a URL's path is in.
_EVENT = re.compile(r"/event/(\d+)(?:[/.]|$)")

#: As much of a page as is read to see whether it asks for an access key.
_PAGE = 1 << 20

#: Asks for a file's first byte only: whether it is there, without HEAD.
_FIRST_BYTE = {"Range": "bytes=0-0"}

#: Request headers that must not follow a redirect to another host.
_CREDENTIALS = ("authorization", "cookie")


class _SafeRedirect(HTTPRedirectHandler):
    """Follow redirects, but keep credentials from going to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and urlsplit(newurl).netloc != urlsplit(req.full_url).netloc:
            for name in list(redirected.headers):
                if name.lower() in _CREDENTIALS:
                    del redirected.headers[name]
        return redirected


class _NoRedirect(HTTPRedirectHandler):
    """Take a redirect (to a login page, say) for the answer."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    """Asks one Indico site for JSON, and for the files attached to things.

    ``pause`` is kept before every request, to stay inside a rate limit.
    ``sleep`` is the clock to wait with, so a test need not wait.
    """

    def __init__(
        self,
        base: str,
        *,
        token: str | None = None,
        timeout: float = 60.0,
        retries: int = 4,
        pause: float = 0.2,
        user_agent: str | None = None,
        keys: Keys | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.base = base.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}
        self.timeout = timeout
        self.retries = retries
        self.pause = pause
        self.user_agent = user_agent or USER_AGENT
        self._sleep = sleep
        self._opener = build_opener(_SafeRedirect)
        #: With the session that access keys are given in.
        self._session = build_opener(_SafeRedirect, HTTPCookieProcessor(CookieJar()))
        self.requests = 0
        #: Events that could not be had, by number, and why.
        self.denied: dict[str, str] = {}
        self.keys = keys or Keys()
        #: The events opened with an access key, by number, and with which.
        self.opened: dict[str, AccessKey] = {}
        #: The events that need an access key and were not opened, and why.
        self.locked: dict[str, str] = {}

    @property
    def authenticated(self) -> bool:
        return bool(self.headers)

    # -- one request

    def url(self, path: str, **params: Any) -> str:
        """The URL of ``path`` below the site, with ``params`` encoded (None is left out)."""
        wanted = {k: v for k, v in params.items() if v is not None}
        url = f"{self.base}/{path.strip('/')}"
        if path.endswith("/"):  # `api/user/` is not `api/user` to the site
            url += "/"
        if wanted:
            url += "?" + urlencode(wanted, quote_via=quote, safe=",")
        return url

    def owns(self, url: str) -> bool:
        """Whether ``url`` is on this site (and so may be sent the credentials)."""
        mine, theirs = urlsplit(self.base), urlsplit(url)
        return (theirs.scheme, theirs.netloc) == (mine.scheme, mine.netloc) and (
            theirs.path + "/").startswith(mine.path.rstrip("/") + "/")

    def get(self, path: str, retries: int | None = None, **params: Any) -> Any:
        """The JSON at ``path`` below the site."""
        if self._event_of(f"/{path}") in self.opened:
            params["nonce"] = secrets.token_hex(8)  # see the module's docstring
        url = self.url(path, **params)
        return self._request(url, _json(url), "application/json", retries)

    def head(self, url: str) -> bool:
        """Whether the site would give ``url`` now.

        Asked with a GET of its first byte: some sites (indico.bnl.gov) refuse HEAD.
        """
        def ask() -> bool:
            return self._request(url, lambda r: not _asks_key(r, url), "*/*", 0, extra=_FIRST_BYTE)

        try:
            return ask() or bool(self.unlock(self._event_of(url)) and ask())
        except IndicoError as exc:
            if exc.status in (401, 403, 404, 410):
                return False
            raise

    def public(self, url: str) -> bool:
        """Whether the site gives ``url`` to anyone: asked without credentials, it answers with the
        thing itself, not a refusal, a redirect to its login page or a form for an access key."""
        def itself(response: Any) -> bool:
            return urlsplit(response.geturl()).path == urlsplit(url).path and not _asks_key(response, url)

        try:
            return self._request(url, itself, "*/*", 0, extra=_FIRST_BYTE, bare=True)
        except IndicoError as exc:
            if exc.status in (401, 403, 404, 410):
                return False
            raise

    def download(
        self, url: str, target: Path, progress: Callable[[int], None] | None = None
    ) -> tuple[int, str]:
        """GET a file of this site into ``target``; return its size and MD5.

        The file appears all at once, so there is never a half-written one.
        A file of any other site is refused: the credentials go with the request.
        """
        if not self.owns(url):
            raise IndicoError(f"{url}: not a file of {self.base}")
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)

        def save(response: Any) -> tuple[int, str]:
            chunk = response.read(_PAGE)
            if _is_key_form(response, chunk, url):
                raise KeyNeeded(f"{url}: the event is opened with an access key")
            digest, size = hashlib.md5(usedforsecurity=False), 0
            handle, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
            try:
                with os.fdopen(handle, "wb") as stream:
                    while chunk:
                        stream.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
                        if progress:
                            progress(size)
                        chunk = response.read(1 << 20)
                os.replace(temporary, target)
            except BaseException:
                Path(temporary).unlink(missing_ok=True)
                raise
            return size, digest.hexdigest()

        try:
            return self._request(url, save, "*/*")
        except KeyNeeded as exc:
            number = self._event_of(url)
            if not self.unlock(number):
                raise KeyNeeded(self.locked.get(number) or str(exc)) from None
            return self._request(url, save, "*/*")

    # -- access keys

    def _event_of(self, url: str) -> str:
        """The number of the event that a URL (or a path) is in; empty if in none."""
        m = _EVENT.search(urlsplit(url).path)
        return m[1] if m else ""

    def unlock(self, number: int | str, category: int | str | None = None) -> AccessKey | None:
        """Open an event with one of the access keys there are, and tell which.

        None if a key is not what the event needs, or if none opens it: then ``locked`` says why.  The key of
        the event's category is tried first, if that is known.
        """
        n = str(number)
        if not n or n in self.opened or n in self.locked:
            return self.opened.get(n)
        page = self.url(f"event/{n}/")
        try:
            text = self._request(page, lambda r: r.read(_PAGE).decode("utf-8", "replace"), "text/html", 1,
                                 bare=True, opener=build_opener(_NoRedirect))
        except IndicoError as exc:
            if exc.status is None:
                raise
            return None
        if f"/event/{n}/key-access" not in text:
            return None
        form = next((t for t in re.findall(r"<input[^>]*>", text) if 'name="csrf_token"' in t), "")
        csrf = re.search(r'value="([^"]*)"', form)
        tried: list[AccessKey] = []
        problems: list[str] = []
        for key in self.keys.candidates(category):
            try:
                given = {"access_key": key.value(), "csrf_token": csrf[1] if csrf else ""}
            except AccessKeyError as exc:
                problems.append(str(exc))
                continue
            form_url = self.url(f"event/{n}/key-access")
            answer = self._request(form_url, _json(form_url), "application/json", 1, "POST",
                                   {"X-Requested-With": "XMLHttpRequest"}, bare=True, opener=self._session, data=given)
            if isinstance(answer, dict) and answer.get("valid"):
                self.opened[n] = key
                return key
            tried.append(key)
        why = f"{page}: the event is opened with an access key"
        if tried:
            why += f", and the site does not take the one from {names(tried)}"
        elif not problems:
            why += ", and none was given (--access-key-pass NAME)"
        self.locked[n] = "; ".join([why, *problems])
        return None

    def _request(
        self,
        url: str,
        consume: Callable[[Any], Any],
        accept: str,
        retries: int | None = None,
        method: str = "GET",
        extra: dict[str, str] | None = None,
        *,
        bare: bool = False,
        opener: Any = None,
        data: dict[str, str] | None = None,
    ) -> Any:
        """Ask for ``url`` and give the answer to ``consume``.

        ``bare`` leaves out who is asking: the token, and the session in which access keys were given.
        ``data`` is sent as a form is.
        """
        if opener is None:
            opened = not bare and self.owns(url) and self._event_of(url) in self.opened
            opener = self._session if opened else self._opener
        body = urlencode(data).encode() if data is not None else None
        retries = self.retries if retries is None else retries
        headers = {"Accept": accept, "User-Agent": self.user_agent, **(extra or {})}
        if self.owns(url) and not bare:
            headers.update(self.headers)
        narrow = False  # the token was refused for want of a scope; asking without it
        attempt = -1
        while attempt < retries:
            attempt += 1
            if self.requests:
                self._sleep(self.pause)
            self.requests += 1
            log.debug("%s %s", method, url)
            request = Request(url, data=body, headers=headers, method=method)
            try:
                with opener.open(request, timeout=self.timeout) as response:
                    return consume(response)
            except HTTPError as exc:
                said, own_words = _said(exc)
                if exc.code == 403 and "Authorization" in headers and _short_scope(said):
                    # A token without the scope a web page needs is refused even where no token
                    # is needed at all; what is public can still be had without it.
                    log.info("%s: the token is refused%s; asking without it", url, said)
                    headers = {k: v for k, v in headers.items() if k != "Authorization"}
                    narrow, attempt = True, attempt - 1
                    continue
                # a gateway in front of a site may refuse for a while, and says so in HTML;
                # the site itself says why it refuses in JSON, and that is for good
                again = exc.code in RETRY or (exc.code == 403 and not own_words and method == "GET" and not narrow)
                if not again or attempt == retries:
                    hint = ""
                    if narrow:
                        hint = (" (and the token was refused for want of a scope: files of protected "
                                "events and category pages need a token with the scope read:everything)")
                    elif exc.code == 403 and not own_words:
                        hint = (" (a gateway may be refusing this program's user agent; try: "
                                f"git config --global indico.{self.base}.useragent curl/8.5.0)")
                    raise IndicoError(f"{url}: {exc.code} {exc.reason}{said}{hint}", exc.code) from exc
                wait = _retry_after(exc, attempt)
                log.info("%s answered %d%s; waiting %.1fs", url, exc.code, said, wait)
            except (URLError, TimeoutError, ConnectionError) as exc:
                if attempt == retries:
                    raise IndicoError(f"{url}: {exc}") from exc
                wait = 2.0**attempt
                log.info("%s: %s; waiting %.1fs", url, exc, wait)
            self._sleep(wait)
        raise AssertionError("unreachable")  # pragma: no cover

    # -- the things the site offers

    def who(self) -> dict | None:
        """Who the credentials are for, or None when there are none that work."""
        answer = self.get("api/user/")
        return answer if isinstance(answer, dict) else None

    def category(self, number: int | str) -> dict:
        """A category's own information: ``{"category": {...}, "subcategories": [...], ...}``.

        This is a web endpoint, not the export API: a token needs ``read:everything`` for it
        (without that scope it is asked for without the token, which does for public categories).
        """
        answer = self.get(f"category/{number}/info")
        if not isinstance(answer, dict) or "category" not in answer:
            raise IndicoError(f"{self.base}: category {number}: not what was expected")
        return answer

    def event(self, number: int | str, detail: str = "sessions", category: int | str | None = None) -> dict | None:
        """One event as the site gives it, or None if there is none to be seen: ``denied`` says why.

        If the event needs an access key, those there are are tried, its category's first if that is known.
        """
        n = str(number)
        self.denied.pop(n, None)

        def ask() -> dict | None:
            results = self.get(f"export/event/{n}.json", detail=detail).get("results") or []
            return results[0] if results else None

        try:
            found = ask()
            if found is None and n not in self.opened and self.unlock(n, category):
                found = ask()
        except IndicoError as exc:
            if exc.status is None:
                raise
            self.denied[n] = str(exc)
            return None
        if found is None:
            self.denied[n] = self.locked.get(n) or (
                f"{self.url(f'event/{n}/')}: the site shows you no such event (there is none, or you may not see it)")
        return found

    def numbers(self, category: int | str, since: date | None, until: date | None) -> set[int]:
        """The numbers of the events on a category's own page, in the months from ``since`` to ``until``.

        Unlike :meth:`events`, this has those that are not shown to you, and leaves out those of the categories
        below.  It is a web page: see :meth:`category` for what a token needs.
        """
        after = f"{since:%Y-%m}" if since else None
        before = f"{until.replace(day=1) + timedelta(days=32):%Y-%m}" if until else None
        if not after and not before:
            before = "2100-01"  # the site wants one of them
        url = self.url(f"category/{category}/event-list", after=after, before=before)

        def read(response: Any) -> str:
            try:
                return json.load(response)["html"]
            except (ValueError, KeyError, TypeError) as exc:
                raise IndicoError(f"{url}: not what was expected", 200) from exc

        html = self._request(url, read, "application/json", extra={"X-Requested-With": "XMLHttpRequest"})
        return {int(n) for n in re.findall(r'href="[^"]*/event/(\d+)/', html)}

    def events(
        self,
        category: int | str,
        since: date | None,
        until: date | None,
        detail: str = "events",
        *,
        window: int = 366,
        paths: dict[str, list[dict]] | None = None,
    ) -> Iterator[dict]:
        """The events of a category, and the categories below it, between two days.

        An event is included if any of its days is in the range, so an event
        can come from two windows; the caller keeps one.  Where in the
        category tree each event's category is goes into ``paths``.
        """
        page = MAX_PAGE[detail]
        for first, last in windows(since, until, window):
            offset = empty = 0
            while empty < EMPTY_PAGES:
                answer = self.get(
                    f"export/categ/{category}.json", detail=detail, limit=page, offset=offset,
                    order="asc", **{"from": first.isoformat(), "to": last.isoformat()},
                )
                results = answer.get("results") or []
                empty = 0 if results else empty + 1
                if paths is not None:
                    for found in (answer.get("additionalInfo") or {}).get("eventCategories", ()):
                        paths[str(found["categoryId"])] = [
                            {"id": step["id"], "title": step["name"]}
                            for step in found.get("path", ())
                            if step.get("id") is not None
                        ]
                yield from results
                offset += page


def windows(since: date | None, until: date | None, days: int) -> Iterator[tuple[date, date]]:
    """Cover the days from ``since`` to ``until`` with ranges of about ``days``.

    A missing ``since`` is the beginning of Indico's world: its first events
    are from the 1980s and few, so everything before 2000 is one range.  A
    missing ``until`` is a year from now.  A last range shorter than a
    quarter of ``days`` is joined to the one before it.
    """
    last = until or date.today() + timedelta(days=366)
    first = since
    if first is None:
        end = min(last, date(1999, 12, 31))
        yield date(1970, 1, 1), end
        first = end + timedelta(days=1)
    pieces: list[tuple[date, date]] = []
    while first <= last:
        end = min(last, first + timedelta(days=days - 1))
        pieces.append((first, end))
        first = end + timedelta(days=1)
    if len(pieces) > 1 and (pieces[-1][1] - pieces[-1][0]).days + 1 < days // 4:
        previous = pieces.pop(-2)
        pieces[-1] = (previous[0], pieces[-1][1])
    yield from pieces


def _json(url: str) -> Callable[[Any], Any]:
    def decode(response: Any) -> Any:
        try:
            return json.load(response)
        except json.JSONDecodeError as exc:
            raise IndicoError(f"{url}: the answer is not JSON: {exc}") from exc
    return decode


def _is_key_form(response: Any, start: bytes, url: str) -> bool:
    """Whether an answer, of which ``start`` was read, is the form for the access key of the event ``url`` is in."""
    m = _EVENT.search(urlsplit(url).path)
    return bool(m) and "html" in (response.headers.get("Content-Type") or "") and (
        f"/event/{m[1]}/key-access".encode() in start)


def _asks_key(response: Any, url: str) -> bool:
    return "html" in (response.headers.get("Content-Type") or "") and _is_key_form(response, response.read(_PAGE), url)


def _said(exc: HTTPError) -> tuple[str, bool]:
    """What the site said about its refusal, and whether it said it in its own words (JSON)."""
    try:
        raw = exc.read().decode("utf-8", "replace")
    except OSError:
        raw = ""
    try:
        body = json.loads(raw)
    except ValueError:
        body = None
    message = (
        next((body[k] for k in ("message", "error_description", "error") if body.get(k)), None)
        if isinstance(body, dict)
        else None
    )
    if message:
        return f" ({message})", True
    sender = (exc.headers.get("Server") if exc.headers else None) or ""
    title = re.search(r"<title[^>]*>(.*?)</title>", raw, re.IGNORECASE | re.DOTALL)
    text = (title.group(1) if title else re.sub(r"<[^>]+>", " ", raw)).split()
    summary = " ".join([*([f"from {sender}"] if sender else []), *text[:12]])
    return (f" (not in the site's own words: {summary})" if summary else ""), False


def _short_scope(said: str) -> bool:
    """Whether the site refused a token for want of a scope (not for the user's lack of access)."""
    return "higher privileges" in said or "insufficient_scope" in said or "scope" in said.lower()


def _retry_after(exc: HTTPError, attempt: int) -> float:
    """Seconds to wait: what the server asked for, else a growing wait."""
    asked = exc.headers.get("Retry-After") if exc.headers else None
    try:
        return max(0.0, float(asked)) if asked is not None else 2.0**attempt
    except ValueError:
        return 2.0**attempt
