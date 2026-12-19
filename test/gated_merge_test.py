"""scripts/gated-merge.sh against a fake `gh` that answers from a fixture.

Each test builds a throwaway git checkout holding a copy of the gate, puts a
fake `gh` first on PATH, and runs the gate as an agent would. The fake routes
each `gh api` call to the fixture and applies the gate's own --jq filter with
the real jq, so the filters are tested too. It serves list endpoints one item
per page and returns only the first page unless the call passes --paginate,
so a read that stops paging is caught. It records every call, so a test can
tell whether the merge call ran and with which sha.
"""

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GATE = ROOT / "scripts" / "gated-merge.sh"
REPO = "henrypitmandigital/pr-review"
HEAD = "a" * 40
GRAPHQL_REFUSAL = "GitHub GraphQL is not available from Claude Code sessions"

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, subprocess, sys

state = json.load(open(os.environ["FAKE_GH_STATE"]))
args = sys.argv[1:]
with open(os.environ["FAKE_GH_LOG"], "a") as log:
    log.write(json.dumps(args) + "\n")
if not args or args[0] != "api":
    sys.exit("fake gh: only `gh api` is supported")
method, jq, path, paginate = "GET", None, None, False
i = 1
while i < len(args):
    a = args[i]
    if a in ("-X", "--method"):
        method = args[i + 1]; i += 2
    elif a == "--jq":
        jq = args[i + 1]; i += 2
    elif a in ("-f", "-F"):
        i += 2
    elif a == "--paginate":
        paginate = True; i += 1
    else:
        path = a; i += 1

def one_per_page(items, wrap):
    return [wrap([item]) for item in items] or [wrap([])]

repo = state["repo"]
pr = str(state["pr"]["number"])
sha = state["pr"]["head"]["sha"]
if path == "graphql":
    if state["graphql"] == "unavailable":
        sys.stderr.write("HTTP 403: " + "''' + GRAPHQL_REFUSAL + r'''" + "\n"); sys.exit(1)
    if state["graphql"] == "error":
        sys.stderr.write("HTTP 502: Bad Gateway\n"); sys.exit(1)
    nodes = [{"isResolved": t["resolved"], "comments": {"totalCount": len(t["comment_ids"])}} for t in state["threads"]]
    pages = one_per_page(nodes, lambda n: {"data": {"repository": {"pullRequest": {"reviewThreads": {
        "nodes": n, "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}})
elif method == "PUT" and path == f"repos/{repo}/pulls/{pr}/merge":
    pages = [{"sha": "m" * 40, "merged": True}]
elif path == f"repos/{repo}/commits/main":
    pages = [{"sha": state["base_sha"]}]
elif path == f"repos/{repo}/pulls/{pr}":
    pages = [state["pr"]]
elif path == f"repos/{repo}/compare/{state['base_sha']}...{sha}":
    pages = [{"behind_by": state["behind_by"]}]
elif path == f"repos/{repo}/commits/{sha}/check-runs?per_page=100":
    pages = one_per_page(state["check_runs"], lambda r: {"total_count": len(state["check_runs"]), "check_runs": r})
elif path == f"repos/{repo}/commits/{sha}/status":
    pages = [state["status"]]
elif path == f"repos/{repo}/pulls/{pr}/reviews?per_page=100":
    pages = one_per_page(state["reviews"], lambda r: r)
elif path == f"repos/{repo}/pulls/{pr}/ccr/review_threads":
    pages = [state["threads"]]
else:
    sys.exit(f"fake gh: no route for {method} {path}")
if not paginate:
    pages = pages[:1]
for page in pages:
    if jq is None:
        print(json.dumps(page)); continue
    out = subprocess.run(["jq", "-r", jq], input=json.dumps(page), capture_output=True, text=True)
    sys.stdout.write(out.stdout); sys.stderr.write(out.stderr)
    if out.returncode:
        sys.exit(out.returncode)
'''


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def make_checkout(path: Path, gate_text: str) -> str:
    (path / "scripts").mkdir(parents=True)
    (path / "scripts" / "gated-merge.sh").write_text(gate_text)
    (path / "README.md").write_text("readme\n")
    git(path, "init", "-q")
    git(path, "add", ".")
    git(path, "commit", "-qm", "main")
    return git(path, "rev-parse", "HEAD")


def run_check(name: str, conclusion: str = "success", status: str = "completed") -> dict:
    return {"name": name, "status": status, "conclusion": conclusion}


# Skipped locally without jq; in CI (CI=true) it runs, so a runner without jq fails rather than skips.
@unittest.skipUnless(os.environ.get("CI") or (shutil.which("jq") and shutil.which("git")), "needs jq and git")
class GatedMergeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.checkout = self.tmp / "gate"
        base_sha = make_checkout(self.checkout, GATE.read_text())
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "gh"
        fake.write_text(FAKE_GH)
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.log = self.tmp / "gh.log"
        self.state_file = self.tmp / "state.json"
        self.env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                    "FAKE_GH_STATE": str(self.state_file), "FAKE_GH_LOG": str(self.log)}
        # A PR that passes every gate; each test breaks one thing.
        self.state = {
            "repo": REPO,
            "base_sha": base_sha,
            "behind_by": 0,
            "pr": {"number": 58, "state": "open", "draft": False, "mergeable": True,
                   "base": {"ref": "main", "repo": {"full_name": REPO}}, "head": {"sha": HEAD}},
            "check_runs": [run_check("test")],
            "status": {"state": "pending", "total_count": 0},
            "reviews": [],
            "threads": [],
            "graphql": "available",
        }

    def run_gate(self, *args: str, script: str = "scripts/gated-merge.sh") -> subprocess.CompletedProcess:
        self.state_file.write_text(json.dumps(self.state))
        self.log.write_text("")
        return subprocess.run(["bash", "-c", f'bash {script} 58 "$@"', "gate", *(args or ("--sha", HEAD))],
                              cwd=self.checkout, env=self.env, capture_output=True, text=True)

    def merge_calls(self) -> list:
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [c for c in calls if any(a.endswith("/merge") for a in c)]

    def assert_refused(self, result: subprocess.CompletedProcess, reason: str) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("REFUSED", result.stderr)
        self.assertRegex(result.stderr, reason)
        self.assertEqual(self.merge_calls(), [], "a refused PR must not be merged")

    def assert_passes(self) -> None:
        result = self.run_gate("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)

    # --- Merging ------------------------------------------------------------

    def test_merges_a_passing_pr_pinned_to_the_head_it_checked(self) -> None:
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("every gate passed", result.stdout)
        self.assertIn("Merged #58 as " + "m" * 40, result.stdout)
        [call] = self.merge_calls()
        self.assertIn(f"repos/{REPO}/pulls/58/merge", call)
        self.assertIn("merge_method=squash", call)
        self.assertIn(f"sha={HEAD}", call)

    def test_dry_run_does_not_merge(self) -> None:
        result = self.run_gate("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"would squash-merge #58 pinned to {HEAD}", result.stdout)
        self.assertEqual(self.merge_calls(), [])

    def test_bad_arguments_exit_2(self) -> None:
        for args in (["--sha"], ["--sha", "xyz"], ["--sha", "abc"], ["--sha", HEAD, "59"]):
            self.assertEqual(self.run_gate(*args).returncode, 2, args)
        # A real merge must name the head the agent checked.
        result = subprocess.run(["bash", "scripts/gated-merge.sh", "58"], cwd=self.checkout,
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)
        result = subprocess.run(["bash", "scripts/gated-merge.sh", "five", "--dry-run"], cwd=self.checkout,
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 2)

    # --- The pull request -----------------------------------------------------

    def test_refuses_a_pr_that_is_not_open_ready_and_mergeable(self) -> None:
        fork = {"ref": "main", "repo": {"full_name": "someone/pr-review"}}
        for change, reason in [({"state": "closed"}, r"is closed, not open"),
                               ({"draft": True}, r"is a draft"),
                               ({"mergeable": None}, r"still being checked for conflicts"),
                               ({"mergeable": False}, r"merge conflict"),
                               ({"base": {"ref": "dev", "repo": {"full_name": REPO}}}, r"targets .*:dev"),
                               ({"base": fork}, r"targets someone/pr-review:main")]:
            with self.subTest(change=change):
                saved = json.loads(json.dumps(self.state["pr"]))
                self.state["pr"].update(change)
                self.assert_refused(self.run_gate(), reason)
                self.state["pr"] = saved

    def test_refuses_a_moved_head(self) -> None:
        self.assert_refused(self.run_gate("--sha", "b" * 40), r"head is aaaaaaa, not bbbbbbb: it moved")

    def test_refuses_a_branch_behind_main(self) -> None:
        self.state["behind_by"] = 2
        self.assert_refused(self.run_gate(), r"2 commit\(s\) behind main")

    # --- Checks and statuses ----------------------------------------------------

    def test_refuses_unless_the_required_check_succeeded(self) -> None:
        for runs, reason in [([run_check("test", "failure")], r"no successful 'test' check"),
                             ([run_check("test", None, "in_progress")], r"no successful 'test' check"),
                             ([run_check("test", "skipped")], r"no successful 'test' check"),
                             ([run_check("other")], r"no successful 'test' check"),
                             ([], r"no successful 'test' check")]:
            with self.subTest(runs=runs):
                self.state["check_runs"] = runs
                self.assert_refused(self.run_gate(), reason)

    def test_refuses_any_other_check_that_did_not_pass_on_any_page(self) -> None:
        for conclusion in ("failure", "cancelled", "neutral", "timed_out", "action_required"):
            with self.subTest(conclusion=conclusion):
                # The failing run is on the second page, so the read must page.
                self.state["check_runs"] = [run_check("test"), run_check("lint", conclusion)]
                self.assert_refused(self.run_gate(), rf"check 'lint' .* completed/{conclusion}")
        self.state["check_runs"] = [run_check("test"), run_check("lint", None, "queued")]
        self.assert_refused(self.run_gate(), r"check 'lint' .* queued/null")
        self.state["check_runs"] = [run_check("test"), run_check("optional", "skipped")]
        self.assert_passes()

    def test_refuses_a_failing_or_pending_commit_status(self) -> None:
        for state in ("failure", "error", "pending"):
            with self.subTest(state=state):
                self.state["status"] = {"state": state, "total_count": 1}
                self.assert_refused(self.run_gate(), rf"commit status '{state}'")
        self.state["status"] = {"state": "success", "total_count": 1}
        self.assert_passes()

    # --- Reviews and threads ------------------------------------------------------

    def test_refuses_changes_requested_until_that_reviewer_approves(self) -> None:
        self.state["reviews"] = [{"user": {"login": "rev"}, "state": "CHANGES_REQUESTED"},
                                 {"user": {"login": "rev"}, "state": "COMMENTED"}]
        self.assert_refused(self.run_gate(), r"changes requested by rev")
        self.state["reviews"].append({"user": {"login": "rev"}, "state": "APPROVED"})
        self.assert_passes()
        self.state["reviews"].append({"user": {"login": "rev"}, "state": "CHANGES_REQUESTED"})
        self.assert_refused(self.run_gate(), r"changes requested by rev")

    def test_reads_every_page_of_reviews(self) -> None:
        self.state["reviews"] = [{"user": {"login": "one"}, "state": "APPROVED"},
                                 {"user": {"login": "two"}, "state": "CHANGES_REQUESTED"}]
        self.assert_refused(self.run_gate(), r"changes requested by two")

    def test_refuses_an_unanswered_review_thread_over_graphql_and_the_session_route(self) -> None:
        # The unanswered thread comes last, so the GraphQL read must page.
        self.state["threads"] = [{"resolved": True, "comment_ids": [4]},
                                 {"resolved": False, "comment_ids": [2, 3]},
                                 {"resolved": False, "comment_ids": [1]}]
        for graphql in ("available", "unavailable"):
            with self.subTest(graphql=graphql):
                self.state["graphql"] = graphql
                self.assert_refused(self.run_gate(), r"has 1 review thread\(s\) with no reply")
                self.state["threads"][2]["comment_ids"] = [1, 5]
                self.assert_passes()
                self.state["threads"][2]["comment_ids"] = [1]

    def test_refuses_when_the_threads_cannot_be_read(self) -> None:
        self.state["graphql"] = "error"
        self.assert_refused(self.run_gate(), r"could not read its review threads")

    # --- The checkout the gate runs from --------------------------------------------

    def test_runs_only_from_a_checkout_at_mains_head(self) -> None:
        self.state["base_sha"] = "c" * 40
        self.assert_refused(self.run_gate(), r"not at main's head")

    def test_refuses_local_changes_of_every_kind(self) -> None:
        gate = self.checkout / "scripts" / "gated-merge.sh"
        loosened = gate.read_text().replace("required_checks=(test)", "required_checks=()")
        readme = self.checkout / "README.md"
        cases = {
            "edited gate": lambda: gate.write_text(loosened),
            "untracked file": lambda: (self.checkout / "scripts" / "extra.sh").write_text("x\n"),
            "hidden edit to another file": lambda: (
                git(self.checkout, "update-index", "--assume-unchanged", "README.md"), readme.write_text("y\n")),
            "hidden edit to the gate": lambda: (
                git(self.checkout, "update-index", "--skip-worktree", "scripts/gated-merge.sh"),
                gate.write_text(loosened)),
        }
        for name, make_change in cases.items():
            with self.subTest(change=name):
                make_change()
                self.assert_refused(self.run_gate(), r"local changes|is not main's own")
                for flag in ("--no-assume-unchanged", "--no-skip-worktree"):
                    git(self.checkout, "update-index", flag, "README.md", "scripts/gated-merge.sh")
                git(self.checkout, "checkout", "--", ".")
                git(self.checkout, "clean", "-fdq")
                self.assert_passes()

    def test_hidden_edit_in_a_large_checkout_is_refused_every_time(self) -> None:
        # `ls-files | grep -q` under pipefail lost this match: grep exits at the
        # first line, git is killed by SIGPIPE with more than a pipe's worth of
        # output still to write, and the check read as false. Over 64 KB follows
        # the hidden file here, so the old form misses it on most runs.
        for i in range(3000):
            (self.checkout / f"b{i:04}-{'x' * 40}.txt").write_text("x\n")
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-qm", "more files")
        self.state["base_sha"] = git(self.checkout, "rev-parse", "HEAD")
        hidden = self.checkout / f"b0000-{'x' * 40}.txt"
        git(self.checkout, "update-index", "--assume-unchanged", hidden.name)
        hidden.write_text("changed\n")
        for _ in range(5):
            self.assert_refused(self.run_gate(), r"local changes")

    def test_judges_the_checkout_the_script_is_in_not_the_current_folder(self) -> None:
        # A PR branch's loosened copy, run from inside the clean gate checkout.
        branch = self.tmp / "branch"
        make_checkout(branch, GATE.read_text().replace("required_checks=(test)", "required_checks=()"))
        self.state["check_runs"] = []
        self.assert_refused(self.run_gate(script=str(branch / "scripts" / "gated-merge.sh")),
                            r"not at main's head")
        # A loosened copy committed elsewhere in main's own clean checkout is still not the gate.
        loose = self.checkout / "tools" / "loose-gate.sh"
        loose.parent.mkdir()
        loose.write_text(GATE.read_text().replace("required_checks=(test)", "required_checks=()"))
        git(self.checkout, "add", ".")
        git(self.checkout, "commit", "-qm", "a loosened copy")
        self.state["base_sha"] = git(self.checkout, "rev-parse", "HEAD")
        self.assert_refused(self.run_gate(script="tools/loose-gate.sh"), r"is not main's own scripts/gated-merge.sh")
        # The same copy fed in through a pipe has no checkout at all.
        self.assert_refused(self.run_gate(script=f"<(cat {branch / 'scripts' / 'gated-merge.sh'})"),
                            r"not in a git checkout|could not find|is not main's own")

    def test_an_exported_cdpath_does_not_change_which_gate_is_judged(self) -> None:
        decoy = self.tmp / "decoy"
        (decoy / "scripts").mkdir(parents=True)
        self.env["CDPATH"] = str(decoy)
        self.assert_passes()


class GateSettingsTest(unittest.TestCase):
    def test_required_checks_are_jobs_the_pr_workflow_runs(self) -> None:
        settings = re.search(r"^required_checks=\((.*)\)$", GATE.read_text(), re.M)
        self.assertIsNotNone(settings)
        required = settings.group(1).split()
        self.assertTrue(required, "the gate must require at least one check")
        workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
        jobs = re.search(r"^jobs:\n((?:[ \t].*\n|\n)*)", workflow, re.M).group(1)
        job_ids = re.findall(r"^  ([A-Za-z0-9_-]+):", jobs, re.M)
        for name in required:
            self.assertIn(name, job_ids, f"required check '{name}' is not a job in ci.yml")
        self.assertIn(f'repo="{REPO}"', GATE.read_text())


if __name__ == "__main__":
    unittest.main()
