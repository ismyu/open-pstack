#!/usr/bin/env python3
"""Check both follow lines this fork tracks for upstream updates.

Line 1 is Cursor's pstack tree: compare the sync point recorded in
UPSTREAM.md as the single recorded sync state against cursor/main with
path-scoped commit and net-diff comparison. Line 2 is ericlitman's
open-pstack releases: compare the latest release tag against the
open-pstack version recorded in UPSTREAM.md. Each line is judged
independently. An updated line prints its follow materials; unless
--dry-run it also opens one issue per updated line, skipping a line that
already has an open [upstream-check] issue. Every failure exits non-zero
instead of reporting success.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CURSOR_HEAD = "cursor/main"
UPSTREAM_REMOTE = "upstream"
CURSOR_REPO_URL = "https://github.com/cursor/plugins.git"
UPSTREAM_REPO_URL = "https://github.com/ericlitman/open-pstack.git"
UPSTREAM_REPO = "ericlitman/open-pstack"
ISSUE_TITLE_PREFIX = "[upstream-check]"
CURSOR_MARKER = "Cursor pstack"
RELEASE_MARKER = "ericlitman/open-pstack"

EXCLUDED_PREFIXES = (
    "pstack/plugin.json",
    "pstack/.cursor-plugin/",
    "pstack/docs/guide/",
    "pstack/automations/benny/",
)
PORTABLE_PREFIXES = (
    "pstack/skills/",
    "pstack/agents/",
    "pstack/assets/",
    "pstack/README.md",
)


class UpstreamCheckError(Exception):
    pass


def _run(cmd, cwd):
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    except OSError as exc:
        raise UpstreamCheckError(f"{cmd[0]} could not be executed: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise UpstreamCheckError(f"{' '.join(cmd)} failed ({proc.returncode}): {detail}")
    return proc.stdout


def git(*args, cwd=ROOT):
    return _run(["git", *args], cwd)


def gh(*args):
    return _run(["gh", *args], ROOT)


def git_exit_code(*args, cwd=ROOT):
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    return proc.returncode


def retry(fn, attempts=3, delay=5.0):
    for attempt in range(attempts):
        try:
            return fn()
        except UpstreamCheckError:
            if attempt == attempts - 1:
                raise
        time.sleep(delay)
    raise AssertionError("unreachable")


@dataclass(frozen=True)
class SyncPoints:
    commit: str
    upstream_version: str
    port_version: str


def parse_sync_points(text):
    rows = {
        "commit": re.compile(r"^\| Commit \| `([0-9a-f]{40})` \|$", re.MULTILINE),
        "upstream_version": re.compile(r"^\| Upstream version \| `([^`]+)` \|$", re.MULTILINE),
        "port_version": re.compile(r"^\| open-pstack version \| `([^`]+)` \|$", re.MULTILINE),
    }
    found = {}
    for key, pattern in rows.items():
        mo = pattern.search(text)
        if not mo:
            raise UpstreamCheckError(
                "UPSTREAM.md is missing a parseable '%s' sync-point row" % key
            )
        found[key] = mo.group(1)
    return SyncPoints(
        commit=found["commit"],
        upstream_version=found["upstream_version"],
        port_version=found["port_version"],
    )


def classify_path(path):
    if path.startswith(EXCLUDED_PREFIXES):
        return "excluded"
    if path.startswith(PORTABLE_PREFIXES):
        return "portable"
    return "review"


def port_path(path):
    relative = path.removeprefix("pstack/")
    if relative == "README.md":
        return "README-UPSTREAM.md"
    if relative.startswith(("skills/", "agents/", "assets/")):
        return "plugins/pstack/" + relative
    return None


def named_in_doc(sha, doc):
    return sha[:7] in doc


def upstream_version_at(head, cwd=ROOT):
    payload = retry(lambda: git("show", f"{head}:pstack/plugin.json", cwd=cwd))
    try:
        return json.loads(payload)["version"]
    except (json.JSONDecodeError, KeyError) as exc:
        raise UpstreamCheckError(
            f"{head}:pstack/plugin.json has no parseable 'version' field"
        ) from exc


@dataclass(frozen=True)
class CommitInfo:
    sha: str
    subject: str
    named: bool


@dataclass(frozen=True)
class FileEntry:
    path: str
    classification: str
    port_path: str | None


@dataclass(frozen=True)
class CursorResult:
    has_update: bool
    sync_commit: str
    head: str
    commits: list
    files: list
    new_version: str | None = None
    note: str | None = None


def cursor_check(sync_commit, head, doc, cwd=ROOT):
    if git_exit_code("merge-base", "--is-ancestor", sync_commit, head, cwd=cwd) != 0:
        raise UpstreamCheckError(
            f"sync point {sync_commit} is not an ancestor of {head}; "
            "upstream history may have been rewritten"
        )
    raw = git(
        "log",
        "--format=%H%x1f%s%x1e",
        f"{sync_commit}..{head}",
        "--",
        "pstack",
        cwd=cwd,
    )
    commits = []
    for record in raw.split("\x1e"):
        record = record.strip()
        if not record:
            continue
        sha, _, subject = record.partition("\x1f")
        commits.append(CommitInfo(sha=sha, subject=subject, named=named_in_doc(sha, doc)))
    raw_files = git(
        "diff", "--name-only", f"{sync_commit}..{head}", "--", "pstack", cwd=cwd
    )
    files = [
        FileEntry(path=p, classification=classify_path(p), port_path=port_path(p))
        for p in raw_files.splitlines()
        if p
    ]
    has_update = bool(files)
    note = None
    if commits and not files:
        note = (
            "commits touched pstack but the net tree change is empty "
            "(reverted or no-op); nothing to port"
        )
    new_version = upstream_version_at(head, cwd=cwd) if has_update else None
    return CursorResult(
        has_update=has_update,
        sync_commit=sync_commit,
        head=git("rev-parse", head, cwd=cwd).strip(),
        commits=commits,
        files=files,
        new_version=new_version,
        note=note,
    )


def parse_semver(version):
    mo = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", version.strip())
    if not mo:
        raise UpstreamCheckError(f"unexpected version format: {version!r}")
    return (int(mo.group(1)), int(mo.group(2)), int(mo.group(3)))


@dataclass(frozen=True)
class ReleaseResult:
    has_update: bool
    recorded: str
    latest_tag: str | None
    latest_version: str | None
    published_at: str | None
    url: str | None
    commit_range: str | None
    range_note: str | None


def release_check(recorded, cwd=ROOT):
    payload = json.loads(gh("api", f"repos/{UPSTREAM_REPO}/releases/latest"))
    tag = payload.get("tag_name")
    if not tag:
        raise UpstreamCheckError("latest release payload has no tag_name")
    latest_version = parse_semver(tag)
    recorded_version = parse_semver(recorded)
    commit_range = None
    range_note = None
    if latest_version > recorded_version:
        try:
            commit_range = git("log", "--oneline", f"v{recorded}..{tag}", cwd=cwd)
        except UpstreamCheckError:
            range_note = (
                f"commit range unavailable locally; tag v{recorded} may not be fetched"
            )
    return ReleaseResult(
        has_update=latest_version > recorded_version,
        recorded=recorded,
        latest_tag=tag,
        latest_version=".".join(str(p) for p in latest_version),
        published_at=payload.get("published_at"),
        url=payload.get("html_url"),
        commit_range=commit_range,
        range_note=range_note,
    )


def resolve_repo(cwd=ROOT):
    url = git("remote", "get-url", "origin", cwd=cwd).strip()
    mo = re.search(r"[:/]([^/]+)/([^/]+?)(?:\.git)?$", url)
    if not mo:
        raise UpstreamCheckError(f"cannot derive owner/name from origin url: {url}")
    return f"{mo.group(1)}/{mo.group(2)}"


def open_check_issues(repo):
    payload = gh(
        "issue", "list", "--repo", repo, "--state", "open",
        "--json", "number,title", "--limit", "200",
    )
    entries = json.loads(payload)
    return {e["number"]: e["title"] for e in entries if e["title"].startswith(ISSUE_TITLE_PREFIX)}


def line_marker(title):
    if CURSOR_MARKER in title:
        return CURSOR_MARKER
    if RELEASE_MARKER in title:
        return RELEASE_MARKER
    return None


def ensure_issue(repo, title, body_file, existing):
    for number, open_title in existing.items():
        marker = line_marker(title)
        if marker and marker in open_title:
            return (False, number)
    gh("issue", "create", "--repo", repo, "--title", title, "--body-file", body_file)
    return (True, None)


def render_cursor(result, sync):
    lines = []
    lines.append("## Cursor pstack line\n")
    lines.append(
        f"- sync point: `{result.sync_commit[:7]}` ({sync.upstream_version}) "
        f"-> `cursor/main` `{result.head[:7]}`"
    )
    lines.append(
        "- verdict: **UPDATE AVAILABLE**" if result.has_update else "- verdict: no update"
    )
    if result.note:
        lines.append(f"- note: {result.note}")
    if not result.has_update:
        return "\n".join(lines) + "\n"
    lines.append(f"- new upstream version: `{result.new_version}`")
    lines.append(
        f"- {len(result.commits)} commit(s) touch pstack in "
        f"`{result.sync_commit[:7]}..{result.head[:7]}`:"
    )
    for c in result.commits:
        flag = " (named in UPSTREAM.md)" if c.named else ""
        lines.append(f"  - `{c.sha[:7]}` {c.subject}{flag}")
    lines.append("- net changed files under pstack/, pre-screened against UPSTREAM.md:")
    for f in result.files:
        target = f.port_path or "(no direct port target)"
        lines.append(f"  - `{f.path}` -> {f.classification}, port target `{target}`")
    return "\n".join(lines) + "\n"


def render_release(result):
    lines = []
    lines.append("## ericlitman/open-pstack release line\n")
    lines.append(f"- recorded open-pstack version: `{result.recorded}`")
    lines.append(f"- latest release: `{result.latest_tag}` ({result.published_at})")
    lines.append(f"- url: {result.url}")
    lines.append(
        "- verdict: **UPDATE AVAILABLE**" if result.has_update else "- verdict: no update"
    )
    if result.has_update and result.commit_range:
        lines.append(f"- commits in `v{result.recorded}..{result.latest_tag}`:")
        for entry in result.commit_range.splitlines():
            lines.append(f"  - {entry}")
    if result.range_note:
        lines.append(f"- note: {result.range_note}")
    return "\n".join(lines) + "\n"


def issue_title_cursor(result):
    return (
        f"{ISSUE_TITLE_PREFIX} Cursor pstack update available: "
        f"{result.new_version} ({result.sync_commit[:7]}..{result.head[:7]})"
    )


def issue_title_release(result):
    return f"{ISSUE_TITLE_PREFIX} ericlitman/open-pstack release available: {result.latest_tag}"


ISSUE_FOOTER = (
    "Pre-screening is advisory. Confirm every decision against "
    "[UPSTREAM.md](UPSTREAM.md) (exclusions, patch ledger, and the "
    "Incorporate a change steps) before porting."
)


def ensure_remote(name, url, cwd=ROOT):
    if git_exit_code("remote", "get-url", name, cwd=cwd) != 0:
        git("remote", "add", name, url, cwd=cwd)


def fetch(cwd=ROOT):
    ensure_remote("cursor", CURSOR_REPO_URL, cwd=cwd)
    ensure_remote(UPSTREAM_REMOTE, UPSTREAM_REPO_URL, cwd=cwd)
    retry(lambda: git("fetch", "cursor", "main", "--filter=blob:none", cwd=cwd))
    retry(
        lambda: git(
            "fetch", UPSTREAM_REMOTE, "main", "--tags", "--filter=blob:none",
        ),
    )


def run(args):
    doc = args.upstream_file.read_text()
    sync = parse_sync_points(doc)
    if not args.no_fetch:
        fetch()
    cursor = cursor_check(sync.commit, CURSOR_HEAD, doc)
    release = release_check(sync.port_version)
    print(render_cursor(cursor, sync), end="")
    print(render_release(release), end="")
    if not (cursor.has_update or release.has_update):
        return 0
    if args.dry_run:
        print("dry-run: no issues written")
        return 0
    repo = args.repo or resolve_repo()
    existing = open_check_issues(repo)
    for result, render, title_of, marker in (
        (cursor, lambda: render_cursor(cursor, sync),
         lambda: issue_title_cursor(cursor), CURSOR_MARKER),
        (release, lambda: render_release(release),
         lambda: issue_title_release(release), RELEASE_MARKER),
    ):
        if not result.has_update:
            continue
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as handle:
            handle.write(render() + ISSUE_FOOTER)
            body_file = handle.name
        try:
            created, number = ensure_issue(repo, title_of(), body_file, existing)
        finally:
            Path(body_file).unlink(missing_ok=True)
        if created:
            print(f"issue: created ({marker})")
        else:
            print(f"issue: skipped, open issue #{number} already covers {marker}")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    here = ROOT / "UPSTREAM.md"
    parser.add_argument(
        "--dry-run", action="store_true",
        help="report verdicts and materials; write nothing remote",
    )
    parser.add_argument(
        "--no-fetch", action="store_true", help="skip git fetch; use local refs",
    )
    parser.add_argument(
        "--upstream-file", type=Path, default=here,
        help="sync-state document to read (default: UPSTREAM.md at repo root)",
    )
    parser.add_argument(
        "--repo", default=None,
        help="owner/name of the fork whose issues get updated (default: origin)",
    )
    args = parser.parse_args(argv)
    try:
        return run(args)
    except UpstreamCheckError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
