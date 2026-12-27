# SPDX-License-Identifier: GPL-3.0-or-later

"""Events that are opened with an access key."""

import os
import subprocess
from datetime import date

import pytest
from conftest import NARROW, TOKEN, git
from test_ingest import material, meeting  # noqa: F401

from annex_indico import access, settings, share, tree
from annex_indico.ingest import Options, ingest

KEY = "dune & friends=1"


@pytest.fixture
def entry(tmp_path, monkeypatch):
    """A ``pass`` that knows one entry; the file that tells what it was asked."""
    programs = tmp_path / "bin"
    programs.mkdir()
    (programs / "pass").write_text(f"""#!/bin/sh
echo "$@" >> {tmp_path}/asked
[ "$1 $2" = "show indico/key" ] || {{ echo "Error: $2 is not in the password store." >&2; exit 1; }}
printf '%s\\nnotes\\n' '{KEY}'
""")
    (programs / "pass").chmod(0o755)
    monkeypatch.setenv("PATH", f"{programs}:{os.environ['PATH']}")
    return tmp_path / "asked"


def take(repo, url, **options):
    return ingest(repo, [url], Options(**options))[0]


def setting(repo, site, category, name="accesskeyid"):
    done = subprocess.run(["git", "config", "--local", f"indico.{site.base}/category/{category}.{name}"], cwd=repo,
                          capture_output=True, text=True, check=False)
    return done.stdout.strip() or None


@pytest.mark.parametrize("token", [None, TOKEN, NARROW])
def test_key_from_pass_is_remembered(repo, site, meeting, entry, monkeypatch, token):  # noqa: F811
    site.keys[42] = KEY
    if token:
        monkeypatch.setenv(settings.env_name(site.base), token)
    url = f"{site.base}/event/42/"
    without = take(repo, url)
    assert without.events == 0 and without.locked == {"42"} and "need an access key" in without.summary()
    assert any("--access-key-pass" in w for w in without.warnings)

    got = take(repo, url, access_key_pass="indico/key")
    assert got.events == 1 and got.files == {"new": 2} and not got.denied
    assert any("category 7 needs an access key" in w for w in got.warnings)
    assert setting(repo, site, 7) == "indico/key" and setting(repo, site, 7, "accesskey") is None
    assert KEY not in "".join(got.warnings) + (repo / ".git/config").read_text()

    # from now on without being told, for other events of the category too
    site.event(43, "Another", "2026-11-04")
    site.keys[43] = KEY
    again = take(repo, f"{site.base}/event/43/")
    assert again.events == 1 and not again.warnings

    # and for git annex get: where the key is missing, the site answers with a form in place of the file
    git(repo, "commit", "-qm", "ingest")
    path = str(material(repo, tree.site_prefix(site.base), meeting[2]).relative_to(repo))
    git(repo, "annex", "get", path)
    assert (repo / path).read_bytes() == b"noise talk v1"
    git(repo, "annex", "drop", path)  # the site is asked whether it still has it
    assert not (repo / path).exists()


def test_the_site_does_not_keep_the_event_for_others(repo, site, meeting, entry):  # noqa: F811
    """Indico's export API keeps its answers without regard to the session."""
    site.keys[42] = KEY
    take(repo, f"{site.base}/event/42/")  # an empty answer is kept
    assert take(repo, f"{site.base}/event/42/", access_key_pass="indico/key").events == 1
    shown = [path for (_, path), answer in site.cache.items() if answer["results"]]
    assert shown and all("nonce=" in path for path in shown)


def test_key_itself(repo, site, meeting):  # noqa: F811
    site.keys[42] = KEY
    assert take(repo, f"{site.base}/event/42/", access_key=KEY, dry_run=True).events == 1
    assert setting(repo, site, 7, "accesskey") is None
    got = take(repo, f"{site.base}/event/42/", access_key=KEY)
    assert got.events == 1 and setting(repo, site, 7, "accesskey") == KEY
    assert "in the clear" in got.warnings[0] and KEY not in got.warnings[0]
    assert take(repo, f"{site.base}/event/42/").events == 1


def test_a_shared_repository(repo, site, meeting, entry):  # noqa: F811
    site.keys[42] = KEY
    git(repo, "config", "core.sharedRepository", "group")
    got = take(repo, f"{site.base}/event/42/", access_key=KEY)
    assert got.events == 1 and "not remembered" in got.warnings[0]
    assert KEY not in (repo / ".git/config").read_text()
    take(repo, f"{site.base}/event/42/", access_key_pass="indico/key")
    assert setting(repo, site, 7) == "indico/key"
    git(repo, "commit", "-qm", "ingest")

    # its files are not public, though the site answers 200 for them
    path = str(material(repo, tree.site_prefix(site.base), meeting[2]).relative_to(repo))
    assert share.exposure(repo)
    done = subprocess.run(["git", "annex", "get", path], cwd=repo, capture_output=True, text=True, check=False)
    assert done.returncode != 0 and "shareprotected" in done.stderr + done.stdout


def test_wrong_keys(repo, site, meeting, entry):  # noqa: F811
    site.keys[42] = "another"
    url = f"{site.base}/event/42/"
    got = take(repo, url, access_key_pass="indico/key")
    assert got.locked == {"42"} and "does not take the one from the command pass show" in got.denied["42"]
    assert setting(repo, site, 7) is None
    got = take(repo, url, access_key_pass="indico/nothing")
    assert "not in the password store" in got.denied["42"]
    # one of those known opens it, though it is of another category
    git(repo, "config", f"indico.{site.base}/category/9.accesskey", "another")
    git(repo, "config", f"indico.{site.base}/category/9.accesskeycommand", "false")  # the key itself wins
    assert take(repo, url).events == 1 and setting(repo, site, 7, "accesskey") == "another"


def test_events_that_are_not_shown(repo, site, meeting, entry):  # noqa: F811
    site.event(44, "Not for you", "2026-11-04")
    got = take(repo, f"{site.base}/event/999/", access_key_pass="indico/key")
    assert "no such event" in got.denied["999"] and not got.locked
    assert not entry.exists()  # no key was asked for in vain
    assert not [line for line in site.log if line.startswith("POST")]


def test_category(repo, site, entry):
    home, group = {"id": 0, "title": "Home"}, {"id": 7, "title": "Group meetings"}
    site.categories[7] = {"info": {**group, "path": [home, group]}, "below": {7}}
    site.categories[0] = {"info": {**home, "path": [home]}, "below": {0, 7}}
    site.event(50, "Open", "2026-10-07")
    site.event(51, "Open, before", "2026-10-01")
    for n, day in ((52, "2026-10-08"), (53, "2026-10-30"), (54, "2026-11-20")):
        site.event(n, "With a key", day)
        site.keys[n] = KEY
    site.event(55, "Not for you", "2026-10-09")
    site.protected.add(55)
    days = {"since": date(2026, 10, 5), "until": date(2026, 10, 20)}
    url = f"{site.base}/category/7/"
    assert take(repo, url, **days).events == 1
    assert not any("event-list" in line for line in site.log)  # nothing is looked for in vain

    got = take(repo, url, access_key_pass="indico/key", **days)
    assert got.events == 2 and not got.denied and setting(repo, site, 7) == "indico/key"
    listing = (repo / tree.site_prefix(site.base) / "category/7/category.json").read_text()
    assert '"52"' in listing and '"53"' not in listing and '"54"' not in listing
    assert take(repo, url, **days).events == 2  # as remembered
    assert take(repo, f"{site.base}/category/0/", **days).events == 2  # from above, too

    site.keys[52] = "changed"
    got = take(repo, url, **days)
    assert got.events == 1 and got.locked == {"52"}


def test_sources_and_commands(repo, site, entry, monkeypatch):
    base = site.base
    assert not access.keys(base, cwd=repo)
    git(repo, "config", f"indico.{base}.accesskeyid", "indico/key")
    git(repo, "config", f"indico.{base}/category/7.accesskey", "seven")
    git(repo, "config", "indico.https://elsewhere.example.accesskey", "not ours")
    found = access.keys(base, cwd=repo)
    assert [k.value() for k in found.candidates(7)] == ["seven", KEY]
    assert [k.value() for k in found.candidates()] == [KEY, "seven"]
    monkeypatch.setenv(access.env_names(base)[1], "indico/other")
    assert access.keys(base, cwd=repo).candidates()[0].source == "the command pass show indico/other"
    assert "seven" not in repr(found) and KEY not in repr(found)
    done = subprocess.run(["git", "indico", "check", base], cwd=repo, capture_output=True, text=True, check=False)
    assert "access key for category 7: from git config" in done.stdout and "seven" not in done.stdout
    done = subprocess.run(["git", "indico", "ingest", "--access-key", "a", "--access-key-pass", "b", f"{base}/event/1"],
                          cwd=repo, capture_output=True, text=True, check=False)
    assert done.returncode == 2
