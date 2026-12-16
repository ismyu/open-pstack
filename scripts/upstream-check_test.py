#!/usr/bin/env python3
import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SCRIPT = Path(__file__).resolve().parent / "upstream-check.py"
_spec = importlib.util.spec_from_file_location("upstream_check", SCRIPT)
upstream_check = importlib.util.module_from_spec(_spec)
sys.modules["upstream_check"] = upstream_check
_spec.loader.exec_module(upstream_check)

mod = upstream_check

SYNC_TABLE = """
| Repository | `https://github.com/cursor/plugins.git` |
| Path | `pstack/` |
| Commit | `%s` |
| Upstream version | `0.15.51` |
| open-pstack version | `1.22.0` |
""" % ("a" * 40)

RELEASE_LATEST = {
    "tag_name": "v1.22.0",
    "name": "Open Pstack 1.22.0",
    "published_at": "2026-12-01T17:07:46Z",
    "html_url": "https://github.com/ericlitman/open-pstack/releases/tag/v1.22.0",
}


class ParseSyncPointsTest(unittest.TestCase):
    def test_reads_the_three_rows(self):
        points = mod.parse_sync_points(SYNC_TABLE)
        self.assertEqual(points.commit, "a" * 40)
        self.assertEqual(points.upstream_version, "0.15.51")
        self.assertEqual(points.port_version, "1.22.0")

    def test_missing_row_is_a_failure(self):
        text = SYNC_TABLE.replace("| Upstream version |", "| Other |")
        with self.assertRaises(mod.UpstreamCheckError):
            mod.parse_sync_points(text)


class ClassifyPathTest(unittest.TestCase):
    CASES = [
        ("pstack/skills/no-prose/SKILL.md", "portable", "plugins/pstack/skills/no-prose/SKILL.md"),
        ("pstack/agents/x.md", "portable", "plugins/pstack/agents/x.md"),
        ("pstack/assets/logo.svg", "portable", "plugins/pstack/assets/logo.svg"),
        ("pstack/README.md", "portable", "README-UPSTREAM.md"),
        ("pstack/plugin.json", "excluded", None),
        ("pstack/.cursor-plugin/plugin.json", "excluded", None),
        ("pstack/docs/guide/09-make-it-yours.md", "excluded", None),
        ("pstack/automations/benny/x.md", "excluded", None),
        ("pstack/automations/other/x.md", "review", None),
        ("pstack/docs/harness/claude-code.md", "review", None),
        ("pstack/LICENSE", "review", None),
    ]

    def test_each_case(self):
        for path, classification, target in self.CASES:
            with self.subTest(path=path):
                self.assertEqual(mod.classify_path(path), classification)
                self.assertEqual(mod.port_path(path), target)


class NamedInDocTest(unittest.TestCase):
    def test_full_sha_matches_by_short_prefix(self):
        sha = "abcdef1234567890" * 2 + "50"
        self.assertTrue(mod.named_in_doc(sha, "recorded `abcdef123` in the ledger"))
        self.assertFalse(mod.named_in_doc("fff0000" + "0" * 33, "no match here"))


class ParseSemverTest(unittest.TestCase):
    def test_variants(self):
        self.assertEqual(mod.parse_semver("1.22.0"), (1, 22, 0))
        self.assertEqual(mod.parse_semver("v1.22.0"), (1, 22, 0))

    def test_bad_format_fails(self):
        with self.assertRaises(mod.UpstreamCheckError):
            mod.parse_semver("release-42")


def run_git(cwd, *args):
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout


class TempRepo:
    def __init__(self):
        self.path = Path(tempfile.mkdtemp())

    def write(self, rel, content):
        target = self.path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)

    def commit(self, message):
        run_git(self.path, "add", "-A")
        run_git(self.path, "-c", "user.email=t@example.com", "-c",
                "user.name=t", "commit", "-q", "-m", message)
        return run_git(self.path, "rev-parse", "HEAD").strip()

    def seed(self):
        run_git(self.path, "init", "-q")
        self.write("pstack/plugin.json", json.dumps({"name": "pstack", "version": "0.15.50"}))
        self.write("pstack/skills/a/SKILL.md", "# a\n")
        self.write("pstack/docs/guide/g.md", "guide\n")
        self.write("other/x.txt", "x\n")
        return self.commit("base 0.15.50")


class CursorCheckTest(unittest.TestCase):
    def setUp(self):
        self.repo = TempRepo()
        self.base = self.repo.seed()

    def commit_update(self):
        self.repo.write("pstack/skills/a/SKILL.md", "# a changed\n")
        self.repo.write("pstack/plugin.json", json.dumps({"name": "pstack", "version": "0.15.51"}))
        self.repo.write("pstack/docs/guide/g.md", "guide changed\n")
        self.repo.write("other/x.txt", "x changed\n")
        return self.repo.commit("feat(pstack): change a")

    def test_update_reports_commits_files_and_version(self):
        head = self.commit_update()
        doc = f"ledger mentions `{head[:7]}` as excluded"
        result = mod.cursor_check(self.base, head, doc, cwd=self.repo.path)
        self.assertTrue(result.has_update)
        self.assertEqual(result.head, head)
        self.assertEqual(len(result.commits), 1)
        self.assertEqual(result.commits[0].sha, head)
        self.assertTrue(result.commits[0].named)
        paths = {f.path: f for f in result.files}
        self.assertEqual(set(paths), {
            "pstack/skills/a/SKILL.md",
            "pstack/plugin.json",
            "pstack/docs/guide/g.md",
        })
        self.assertEqual(paths["pstack/skills/a/SKILL.md"].classification, "portable")
        self.assertEqual(paths["pstack/skills/a/SKILL.md"].port_path,
                         "plugins/pstack/skills/a/SKILL.md")
        self.assertEqual(paths["pstack/plugin.json"].classification, "excluded")
        self.assertEqual(paths["pstack/docs/guide/g.md"].classification, "excluded")
        self.assertEqual(result.new_version, "0.15.51")
        self.assertIsNone(result.note)

    def test_non_pstack_commit_is_no_update(self):
        self.repo.write("other/y.txt", "y\n")
        head = self.repo.commit("third_party: unrelated change")
        result = mod.cursor_check(self.base, head, "", cwd=self.repo.path)
        self.assertFalse(result.has_update)
        self.assertEqual(result.commits, [])
        self.assertEqual(result.files, [])
        self.assertIsNone(result.new_version)

    def test_reverted_change_reports_note_not_update(self):
        self.repo.write("pstack/skills/tmp/SKILL.md", "# tmp\n")
        self.repo.commit("add tmp skill")
        self.repo.write("pstack/skills/tmp/SKILL.md", "")
        (self.repo.path / "pstack/skills/tmp/SKILL.md").unlink()
        run_git(self.repo.path, "add", "-A")
        run_git(self.repo.path, "-c", "user.email=t@example.com", "-c",
                "user.name=t", "commit", "-q", "-m", "revert tmp skill")
        head = run_git(self.repo.path, "rev-parse", "HEAD").strip()
        result = mod.cursor_check(self.base, head, "", cwd=self.repo.path)
        self.assertFalse(result.has_update)
        self.assertEqual(len(result.commits), 2)
        self.assertIn("net tree change is empty", result.note)

    def test_non_ancestor_is_a_failure(self):
        run_git(self.repo.path, "checkout", "-q", "--orphan", "other-root")
        run_git(self.repo.path, "-c", "user.email=t@example.com", "-c",
                "user.name=t", "commit", "-q", "-m", "orphan root", "--allow-empty")
        orphan = run_git(self.repo.path, "rev-parse", "HEAD").strip()
        with self.assertRaises(mod.UpstreamCheckError):
            mod.cursor_check(self.base, orphan, "", cwd=self.repo.path)


class ReleaseCheckTest(unittest.TestCase):
    def test_update_finds_range(self):
        with mock.patch.object(mod, "gh", return_value=json.dumps(RELEASE_LATEST)), \
             mock.patch.object(mod, "git", return_value="9cb9c4a chore: release 1.22.0"):
            result = mod.release_check("1.21.0")
        self.assertTrue(result.has_update)
        self.assertEqual(result.latest_tag, "v1.22.0")
        self.assertEqual(result.latest_version, "1.22.0")
        self.assertEqual(result.commit_range, "9cb9c4a chore: release 1.22.0")

    def test_no_update_when_recorded_matches_latest(self):
        with mock.patch.object(mod, "gh", return_value=json.dumps(RELEASE_LATEST)):
            result = mod.release_check("1.22.0")
        self.assertFalse(result.has_update)
        self.assertIsNone(result.commit_range)

    def test_unfetched_tag_degrades_to_note(self):
        with mock.patch.object(mod, "gh", return_value=json.dumps(RELEASE_LATEST)), \
             mock.patch.object(mod, "git", side_effect=mod.UpstreamCheckError("no tag")):
            result = mod.release_check("1.21.0")
        self.assertTrue(result.has_update)
        self.assertIn("tag v1.21.0", result.range_note)

    def test_bad_tag_format_is_a_failure(self):
        payload = dict(RELEASE_LATEST, tag_name="release-42")
        with mock.patch.object(mod, "gh", return_value=json.dumps(payload)):
            with self.assertRaises(mod.UpstreamCheckError):
                mod.release_check("1.21.0")


class RunFlowTest(unittest.TestCase):
    def no_update_cursor(self):
        return mod.CursorResult(has_update=False, sync_commit="a" * 40, head="b" * 40,
                                commits=[], files=[])

    def update_cursor(self):
        return mod.CursorResult(
            has_update=True, sync_commit="a" * 40, head="b" * 40,
            commits=[mod.CommitInfo(sha="c" * 40, subject="feat(pstack): add skill", named=False)],
            files=[mod.FileEntry(path="pstack/skills/new/SKILL.md", classification="portable",
                                 port_path="plugins/pstack/skills/new/SKILL.md")],
            new_version="0.15.52",
        )

    def setUp(self):
        self.release_no = mod.ReleaseResult(
            has_update=False, recorded="1.22.0", latest_tag="v1.22.0",
            latest_version="1.22.0", published_at="2026-12-01T17:07:46Z",
            url="https://example.com/release", commit_range=None, range_note=None)

    def run_main(self, argv, cursor, release, gh_side_effect):
        if isinstance(gh_side_effect, list):
            calls = gh_side_effect
            gh_side_effect = lambda *a: calls.append(a)
        stdout = io.StringIO()
        with mock.patch.object(mod, "fetch", lambda: None), \
             mock.patch.object(mod, "cursor_check", lambda *a, **k: cursor), \
             mock.patch.object(mod, "release_check", lambda *a, **k: release), \
             mock.patch.object(mod, "gh", side_effect=gh_side_effect), \
             mock.patch.object(mod, "resolve_repo", lambda: "ismyu/open-pstack"), \
             contextlib.redirect_stdout(stdout):
            code = mod.main(argv)
        return code, stdout.getvalue()

    def test_quiet_no_update_writes_nothing(self):
        calls = []
        code, out = self.run_main(["--dry-run", "--no-fetch"], self.no_update_cursor(),
                                  self.release_no, calls)
        self.assertEqual(code, 0)
        self.assertEqual(out.count("no update"), 2)
        self.assertNotIn("issue:", out)
        self.assertEqual(calls, [])

    def test_update_dry_run_writes_nothing_remote(self):
        calls = []
        code, out = self.run_main(["--dry-run", "--no-fetch"], self.update_cursor(),
                                  self.release_no, calls)
        self.assertEqual(code, 0)
        self.assertIn("verdict: **UPDATE AVAILABLE**", out)
        self.assertIn("dry-run: no issues written", out)
        self.assertEqual(calls, [])

    def test_update_skips_existing_open_issue(self):
        calls = []
        listing = json.dumps([{"number": 7, "title": "[upstream-check] Cursor pstack update available: 0.15.51"}])
        def gh_fake(*args):
            calls.append(args)
            return listing
        code, out = self.run_main(["--no-fetch"], self.update_cursor(), self.release_no, gh_fake)
        self.assertEqual(code, 0)
        self.assertIn("issue: skipped, open issue #7", out)
        creates = [c for c in calls if c and c[0] == "issue" and "create" in c]
        self.assertEqual(creates, [])

    def test_update_creates_one_issue_per_updated_line(self):
        calls = []
        listing = json.dumps([])
        def gh_fake(*args):
            calls.append(args)
            return listing if args and args[0] == "issue" else "https://example.com/issue/9"
        release_yes = mod.ReleaseResult(
            has_update=True, recorded="1.22.0", latest_tag="v1.23.0",
            latest_version="1.23.0", published_at="2026-12-16T00:00:00Z",
            url="https://example.com/v1.23.0",
            commit_range="deadbee new release commit", range_note=None)
        with mock.patch.object(mod, "git", return_value=""):
            code, out = self.run_main(["--no-fetch"], self.update_cursor(), release_yes, gh_fake)
        self.assertEqual(code, 0)
        self.assertEqual(out.count("issue: created"), 2)
        titles = [c[5] for c in calls if c and c[0] == "issue" and "create" in c]
        self.assertTrue(titles[0].startswith("[upstream-check] Cursor pstack"))
        self.assertTrue(titles[1].startswith("[upstream-check] ericlitman/open-pstack"))


class EnsureRemoteTest(unittest.TestCase):
    def test_adds_missing_remote_and_is_idempotent(self):
        repo = TempRepo()
        repo.seed()
        mod.ensure_remote("cursor", "https://github.com/cursor/plugins.git", cwd=repo.path)
        self.assertEqual(run_git(repo.path, "remote", "get-url", "cursor").strip(),
                         "https://github.com/cursor/plugins.git")
        mod.ensure_remote("cursor", "https://github.com/other/plugins.git", cwd=repo.path)
        self.assertEqual(run_git(repo.path, "remote", "get-url", "cursor").strip(),
                         "https://github.com/cursor/plugins.git")


class ResolveRepoTest(unittest.TestCase):
    def test_https_origin(self):
        with mock.patch.object(mod, "git", return_value="https://github.com/ismyu/open-pstack.git\n"):
            self.assertEqual(mod.resolve_repo(), "ismyu/open-pstack")

    def test_ssh_origin(self):
        with mock.patch.object(mod, "git", return_value="git@github.com:ismyu/open-pstack.git\n"):
            self.assertEqual(mod.resolve_repo(), "ismyu/open-pstack")


if __name__ == "__main__":
    unittest.main()
