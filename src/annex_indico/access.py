# SPDX-FileCopyrightText: 2026 Brett Viren <brett.viren@gmail.com>
# SPDX-License-Identifier: GPL-3.0-or-later

"""Access keys: the shared passwords that open some events.

An event's managers may give it an access key.  Whoever knows the key sees the event, signed in or not.
The site doesn't refuse a program that asks for such an event: it answers that there is none.  Only the
event's own page asks for the key (see :meth:`.client.Client.unlock`).

A key is given for once on the command line or in the environment, first found wins:

1. ``--access-key``, or ``--access-key-pass`` with the name of an entry of ``pass``;
2. ``INDICO_ACCESS_KEY_<HOST>`` or ``INDICO_ACCESS_KEY_PASS_<HOST>``, the host written as for a token.

Events of one category tend to have one key.  So when a key has opened an event, :func:`remember` keeps it
for the event's category, in the repository's own git config, which no clone gets::

    [indico "https://indico.fnal.gov/category/443"]
        accesskeyid = gov/fnal/indico/access-key

``accesskeyid`` is the name of an entry of ``pass``, or what ``accesskeycommand`` is given to print the key,
as with a token.  ``accesskey`` is a key itself, in the clear.  The same settings for the site, without a
category, are tried for every event of it that asks for a key.  They can be written by hand, in
``~/.gitconfig`` too.
"""

from __future__ import annotations

import os
import re
import shlex
import stat
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlsplit

#: What prints an entry of ``pass`` when no ``accesskeycommand`` is set.
PASS = "pass show"

_SETTING = re.compile(r"^indico\.(?P<url>.+)\.(?P<name>accesskey|accesskeyid|accesskeycommand)$", re.DOTALL)
_CATEGORY = re.compile(r"^/category/(\d+)$")


class AccessKeyError(Exception):
    """A key could not be had from where it is kept."""


@dataclass
class AccessKey:
    """One key and where it is from; a command is run only when the key is needed."""

    #: Its settings, as ``remember`` writes them.
    settings: dict[str, str] = field(repr=False)
    #: Where it is from, for people: never the key.
    source: str
    category: int | None = None
    _value: str | None = field(default=None, repr=False)

    def value(self) -> str:
        if self._value is None:
            self._value = self.settings.get("accesskey") or self._run()
        return self._value

    def _run(self) -> str:
        argv = shlex.split(self.settings.get("accesskeycommand") or PASS)
        if self.settings.get("accesskeyid"):
            argv.append(self.settings["accesskeyid"])
        shown = " ".join(argv)
        try:
            done = subprocess.run(argv, capture_output=True, text=True, check=False)
        except OSError as exc:
            raise AccessKeyError(f"cannot run {shown}: {exc}") from exc
        if done.returncode != 0:
            detail = done.stderr.strip().splitlines()[-1:] or [f"exit status {done.returncode}"]
            raise AccessKeyError(f"{shown}: {detail[0]}")
        value = done.stdout.partition("\n")[0].rstrip("\r")
        if not value:
            raise AccessKeyError(f"{shown}: the first line is empty")
        return value


def _key(settings: dict[str, str], where: str, category: int | None = None) -> AccessKey | None:
    if settings.get("accesskey"):
        return AccessKey({"accesskey": settings["accesskey"]}, where, category)
    kept = {k: v for k, v in settings.items() if k in ("accesskeyid", "accesskeycommand") and v}
    if not kept:
        return None
    shown = " ".join(filter(None, (kept.get("accesskeycommand") or PASS, kept.get("accesskeyid"))))
    return AccessKey(kept, f"the command {shown}", category)


@dataclass
class Keys:
    """The access keys there are for one site."""

    given: AccessKey | None = None
    known: list[AccessKey] = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.given is not None or bool(self.known)

    def candidates(self, category: int | str | None = None) -> list[AccessKey]:
        """The keys to try on an event, best first: the one given, its category's, the site's, the others'."""
        def rank(k: AccessKey) -> int:
            if category is not None and str(k.category) == str(category):
                return 0
            return 1 if k.category is None else 2

        out: list[AccessKey] = []
        for k in [*([self.given] if self.given else []), *sorted(self.known, key=rank)]:
            if all(k.settings != o.settings for o in out):
                out.append(k)
        return out

    def categories(self) -> list[int]:
        """The categories known to have events that need a key."""
        return sorted({k.category for k in self.known if k.category is not None})


def env_names(base: str) -> tuple[str, str]:
    host = re.sub(r"[^A-Z0-9]", "_", urlsplit(base).netloc.upper())
    return f"INDICO_ACCESS_KEY_{host}", f"INDICO_ACCESS_KEY_PASS_{host}"


def keys(base: str, key: str | None = None, entry: str | None = None, cwd: Path | None = None) -> Keys:
    """The keys for the site at ``base``: one given (itself, or an entry of ``pass``), and those in git config."""
    found = Keys()
    if key or entry:
        found.given = _key({"accesskey": key} if key else {"accesskeyid": entry}, "the command line")
    else:
        for name, setting in zip(env_names(base), ("accesskey", "accesskeyid")):
            if os.environ.get(name):
                found.given = _key({setting: os.environ[name]}, f"${name}")
                break
    done = subprocess.run(["git", "config", "-z", "--get-regexp", r"^indico\..*\.accesskey(id|command)?$"],
                          cwd=cwd, capture_output=True, text=True, check=False)
    by_url: dict[str, dict[str, str]] = {}
    for item in filter(None, done.stdout.split("\0")):
        name, _, value = item.partition("\n")
        if m := _SETTING.match(name):
            by_url.setdefault(m["url"].rstrip("/"), {})[m["name"]] = value
    for url, settings in by_url.items():
        if not (url + "/").startswith(base + "/"):
            continue
        rest = url[len(base):]
        m = _CATEGORY.match(rest)
        if rest and not m:
            continue
        category = int(m[1]) if m else None
        if k := _key(settings, f"git config indico.{url}.accesskey", category):
            found.known.append(k)
    return found


def remember(top: Path, base: str, category: int, key: AccessKey, shared: bool = False) -> str | None:
    """Keep a key that opened an event for the event's category; what was done, for people, or None.

    In a repository that others may read, a key itself is not written down, only the name of a ``pass`` entry.
    """
    where = f"indico.{base}/category/{category}"
    if any(k.category == category and k.settings == key.settings for k in keys(base, cwd=top).known):
        return None
    if shared and "accesskey" in key.settings:
        return (f"category {category} needs an access key; it is not remembered, since others may read this "
                f"repository's settings (keep it in pass and give its name, or set {where}.accesskey in ~/.gitconfig)")
    for name in ("accesskey", "accesskeyid", "accesskeycommand"):
        if name in key.settings:
            args = ["--replace-all", f"{where}.{name}", key.settings[name]]
        else:
            args = ["--unset-all", f"{where}.{name}"]
        done = subprocess.run(["git", "config", "--local", *args], cwd=top, capture_output=True, text=True, check=False)
        if done.returncode != 0 and name in key.settings:
            said = done.stderr.strip().splitlines()[-1:] or ["git config failed"]
            return f"category {category} needs an access key, which could not be remembered: {said[0]}"
    told = f"category {category} needs an access key: from now on its events are opened with "
    if "accesskey" not in key.settings:
        return told + key.source
    told += "the one given, kept in the clear in .git/config"
    file = subprocess.run(["git", "rev-parse", "--git-path", "config"], cwd=top, capture_output=True, text=True,
                          check=False).stdout.strip()
    try:
        if file and stat.S_IMODE((top / file).stat().st_mode) & 0o077:
            told += " (which others may read: chmod 600 it, or keep the key in pass)"
    except OSError:
        pass
    return told


def with_category(key: AccessKey, category: int) -> AccessKey:
    return replace(key, category=category)


def names(found: Iterable[AccessKey]) -> str:
    """Where keys are from, for people."""
    return ", ".join(k.source for k in found)
