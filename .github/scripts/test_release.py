"""Tests for release.py: real git repositories, fake crates.io and GitHub."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import release
from release import BREAKING, MINOR, PATCH, ReleaseError, change_level, next_version

MACROS, MAIN_CRATE, TAILCALL = release.CRATES
GIT = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


class World:
    """crates.io, the GitHub API and a git remote."""

    def __init__(self, folder):
        self.remote = folder / "remote.git"
        self.repo = folder / "repo"
        self.crates_io = {(crate, "0.10.0"): "old" for crate in release.CRATES}
        self.crates_io |= {(crate, "0.9.0"): "old" for crate in release.CRATES}
        self.crates_io |= {(MACROS, "0.8.1"): "old", (MAIN_CRATE, "0.8.1"): "old",
                           (TAILCALL, "0.5.7"): "old"}
        self.manifests = {}
        self.releases = []
        self.pulls = {}
        self.fail_on = None
        self.dry_runs = []


class FakeReleaser(release.Releaser):
    def __init__(self, world, env):
        super().__init__(world.repo, env)
        self.world = world

    def run(self, *args, cwd=None):
        if args[0] == "cargo":
            assert "--dry-run" in args, args
            self.world.dry_runs.append([args[i + 1] for i, a in enumerate(args) if a == "-p"])
        else:
            subprocess.run(args, cwd=self.root, check=True, capture_output=True)

    def on_crates_io(self, crate, version):
        return (crate, version) in self.world.crates_io

    def cargo_publish(self, crate):
        if self.world.fail_on == crate:
            raise subprocess.CalledProcessError(101, "cargo publish")
        manifest = (self.root / "crates" / crate / "Cargo.toml").read_text()
        version = manifest.split('version = "')[1].split('"')[0]
        assert (crate, version) not in self.world.crates_io, "uploaded twice"
        self.world.crates_io[crate, version] = self.git("rev-parse", "HEAD")
        self.world.manifests[crate, version] = manifest

    def github(self, path, method="GET", body=None):
        if path.startswith("commits/"):
            return self.world.pulls.get(path.split("/")[1], [])
        if path == "releases/generate-notes":
            return {"body": f"{body['previous_tag_name']}...{body['tag_name']}"}
        if path.startswith("releases?"):
            return self.world.releases
        if method == "PATCH":
            item = next(r for r in self.world.releases if path == f"releases/{r['id']}")
            item.update(body)
        else:
            self.world.releases.append({"id": len(self.world.releases) + 1, **body})
        return {}


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.world = World(Path(temporary.name))
        self.git("init", "-q", "--bare", str(self.world.remote), cwd=temporary.name)
        self.git("init", "-q", "-b", "main", str(self.world.repo), cwd=temporary.name)
        self.git("remote", "add", "origin", str(self.world.remote))
        self.write("Cargo.toml", '[workspace]\nresolver = "2"\nmembers = ["crates/*"]\n\n'
                                 '[workspace.dependencies]\nheck = "0.5.0"\nserde = "1.0.1"\n')
        self.crate(MACROS, "0.8.1", 'heck = { workspace = true }\n')
        self.crate(MAIN_CRATE, "0.8.1", 'serde = { workspace = true }\n'
                   'gh-workflow-macros = { path = "../gh-workflow-macros", version = "0.8.1" }\n')
        self.crate(TAILCALL, "0.5.7",
                   'gh-workflow = { path = "../gh-workflow", version = "0.8.1" }\n')
        self.commit("chore: release")
        for tag in (f"{MACROS}-v0.8.1", f"{MAIN_CRATE}-v0.8.1", f"{TAILCALL}-v0.5.7"):
            self.git("tag", tag)
        self.git("branch", "0.8.x")
        self.commit("feat: newer line")
        self.git("tag", "v0.10.0")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.world.repo, env=GIT, check=True,
                              capture_output=True, text=True).stdout.strip()

    def write(self, path, text):
        file = self.world.repo / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)

    def crate(self, name, version, dependencies):
        self.write(f"crates/{name}/Cargo.toml",
                   f'[package]\nname = "{name}"\nversion = "{version}"\nedition = "2021"\n\n'
                   f"[dependencies]\n{dependencies}")
        self.write(f"crates/{name}/src/lib.rs", "")

    def commit(self, message, path=None, text=None, pull=None):
        if path:
            self.write(path, text or message)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        sha = self.git("rev-parse", "HEAD")
        if pull:
            self.world.pulls[sha] = [{"merge_commit_sha": sha, "title": pull},
                                     {"merge_commit_sha": "other", "title": "feat!: other"}]
        return sha

    def releaser(self, sha, branch="main", **env):
        """A CI job: a clean checkout of the pushed commit."""
        self.git("reset", "-q", "--hard")
        self.git("checkout", "-q", "--detach", sha)
        return FakeReleaser(self.world, {
            "GITHUB_EVENT_NAME": "push", "GITHUB_REPOSITORY": release.REPOSITORY,
            "GITHUB_REF": f"refs/heads/{branch}", "GITHUB_REF_NAME": branch,
            "GITHUB_SHA": sha, **env})

    def release(self, sha, branch="main"):
        job = self.releaser(sha, branch)
        plan = job.plan()
        job.describe(plan)
        job.check(plan)
        job.publish(plan)
        self.git("checkout", "-q", "-f", "-B", "work", sha)
        return {crate["name"]: crate["version"] for crate in plan["crates"]}

    def published(self):
        return {key: sha for key, sha in self.world.crates_io.items() if sha != "old"}

    def remote_tags(self):
        return self.git("tag", cwd=self.world.remote).split()


class VersionRule(unittest.TestCase):
    def test_change_level(self):
        for title in ("fix: a", "docs: a", "chore(deps): a", "ci: a", "replace a with b", "Revert \"feat: a\""):
            self.assertEqual(change_level([title]), PATCH, title)
        for title in ("feat: a", "feat(event): a", "Feature: a"):
            self.assertEqual(change_level([title]), MINOR, title)
        for title in ("feat!: a", "fix(job)!: a", "chore!: a"):
            self.assertEqual(change_level([title]), BREAKING, title)
        self.assertEqual(change_level(["fix: a"], "why\n\nBREAKING CHANGE: b"), BREAKING)
        self.assertEqual(change_level(["fix: a"], "* fix: b\n\n* refactor!: c"), BREAKING)

    def test_pull_request_title_counts_when_the_commit_lost_its_type(self):
        self.assertEqual(change_level(["strategy: allow x (#252)", "feat(strategy): allow x"]), MINOR)

    def test_next_version(self):
        self.assertEqual(next_version((0, 10, 0), PATCH), (0, 10, 1))
        self.assertEqual(next_version((0, 10, 1), MINOR), (0, 11, 0))
        self.assertEqual(next_version((0, 10, 1), BREAKING), (0, 11, 0))
        self.assertEqual(next_version((1, 2, 3), MINOR), (1, 3, 0))
        self.assertEqual(next_version((1, 2, 3), BREAKING), (2, 0, 0))
        self.assertEqual(next_version((0, 8, 1), MINOR, maintenance=True), (0, 8, 2))
        with self.assertRaises(ReleaseError):
            next_version((0, 8, 1), BREAKING, maintenance=True)


class MainBranch(ReleaseTest):
    def test_docs_commit_releases_every_crate_in_order(self):
        sha = self.commit("docs: a", "README.md")
        self.release(sha)
        self.assertEqual(list(self.published().items()),
                         [((crate, "0.10.1"), sha) for crate in release.CRATES])
        self.assertEqual(self.remote_tags(), ["v0.10.1"])
        self.assertEqual(self.git("rev-parse", "v0.10.1", cwd=self.world.remote), sha)
        self.assertEqual([(r["tag_name"], r["make_latest"]) for r in self.world.releases],
                         [("v0.10.1", "true")])

    def test_strongest_unreleased_change_wins(self):
        self.commit("event: a", pull="feat(event): a")
        sha = self.commit("fix: b")
        self.assertEqual(self.release(sha)[MAIN_CRATE], "0.11.0")

    def test_breaking_pull_request_title(self):
        sha = self.commit("fix: b", pull="fix!: b")
        self.assertEqual(self.release(sha)[MAIN_CRATE], "0.11.0")

    def test_reuses_the_draft_release(self):
        self.world.releases.append({"id": 7, "tag_name": "v0.10.1", "draft": True})
        self.release(self.commit("fix: a"))
        self.assertEqual(len(self.world.releases), 1)
        self.assertEqual(self.world.releases[0]["id"], 7)
        self.assertFalse(self.world.releases[0]["draft"])

    def test_release_adds_no_commit(self):
        sha = self.commit("fix: a")
        self.release(sha)
        self.assertEqual(self.git("branch", "--list", cwd=self.world.remote), "")
        self.assertEqual(self.git("rev-parse", "v0.10.1"), sha)

    def test_reports_which_crates_changed(self):
        self.commit("fix: a", f"crates/{MAIN_CRATE}/src/lib.rs")
        sha = self.commit("test: b", f"crates/{TAILCALL}/tests/ci.rs")
        plan = self.releaser(sha).plan()
        self.assertEqual([crate["changed"] for crate in plan["crates"]], [False, True, False])

    def test_two_merges_each_get_a_version(self):
        first = self.commit("fix: a")
        second = self.commit("fix: b")
        self.assertEqual(self.release(first)[MAIN_CRATE], "0.10.1")
        self.assertEqual(self.release(second)[MAIN_CRATE], "0.10.2")

    def test_two_merges_in_the_wrong_order(self):
        first = self.commit("fix: a")
        second = self.commit("fix: b")
        self.release(second)
        before = dict(self.world.crates_io)
        self.assertEqual(self.release(first), {})
        self.assertEqual(self.world.crates_io, before)
        self.assertEqual(self.remote_tags(), ["v0.10.1"])

    def test_rerun_finishes_a_partial_publish(self):
        sha = self.commit("fix: a")
        self.world.fail_on = MAIN_CRATE
        with self.assertRaises(subprocess.CalledProcessError):
            self.release(sha)
        self.assertEqual(list(self.published()), [(MACROS, "0.10.1")])
        self.assertEqual(self.world.releases, [])
        self.world.fail_on = None
        self.release(sha)
        self.assertEqual(self.world.dry_runs[-1], [MAIN_CRATE, TAILCALL])
        self.assertEqual(set(self.published().values()), {sha})
        self.assertEqual(len(self.published()), 3)
        self.assertEqual(self.remote_tags(), ["v0.10.1"])
        self.release(sha)  # a complete release: nothing left to do
        self.assertEqual(len(self.world.releases), 1)

    def test_later_merge_never_completes_a_partial_version(self):
        first = self.commit("fix: a")
        self.world.fail_on = MAIN_CRATE
        with self.assertRaises(subprocess.CalledProcessError):
            self.release(first)
        self.world.fail_on = None
        self.git("checkout", "-q", "-f", first)
        second = self.commit("fix: b")
        self.assertEqual(self.release(second)[MACROS], "0.10.2")
        self.release(first)
        for (_, version), sha in self.published().items():
            self.assertEqual(sha, {"0.10.1": first, "0.10.2": second}[version])
        self.assertEqual({r["tag_name"]: r["make_latest"] for r in self.world.releases},
                         {"v0.10.2": "true", "v0.10.1": "false"})

    def test_skips_a_version_somebody_uploaded_by_hand(self):
        self.world.crates_io[MAIN_CRATE, "0.10.1"] = "old"
        self.assertEqual(self.release(self.commit("fix: a"))[MACROS], "0.10.2")

    def test_failed_check_leaves_nothing_behind(self):
        sha = self.commit("fix: a")
        job = self.releaser(sha)
        job.run = lambda *args: (_ for _ in ()).throw(subprocess.CalledProcessError(101, args))
        with self.assertRaises(subprocess.CalledProcessError):
            job.check(job.plan())
        self.assertEqual((self.published(), self.remote_tags()), ({}, []))

    def test_refuses_to_publish_from_anywhere_else(self):
        sha = self.commit("fix: a")
        plan = self.releaser(sha).plan()
        for env in ({"GITHUB_EVENT_NAME": "pull_request"}, {"GITHUB_REPOSITORY": "fork/gh-workflow"},
                    {"GITHUB_REF": "refs/pull/1/merge"}, {"GITHUB_REF": "refs/heads/0.8.x"},
                    {"GITHUB_SHA": "0" * 40}):
            with self.assertRaises(ReleaseError, msg=env):
                self.releaser(sha, **env).publish(plan)
        with self.assertRaises(ReleaseError):
            self.releaser(sha, branch="feature").plan()
        self.assertEqual((self.published(), self.remote_tags()), ({}, []))

    def test_pull_request_shows_what_the_merge_would_publish(self):
        base = self.commit("fix: a")
        self.git("checkout", "-q", "-b", "topic")
        self.commit("wip")
        self.commit("more")
        self.git("checkout", "-q", "--detach", base)
        self.git("merge", "-q", "--no-ff", "-m", "Merge", "topic")
        event = self.world.repo.parent / "event.json"
        for title, expected in (("docs: b", "0.10.1"), ("feat: b", "0.11.0")):
            event.write_text(json.dumps({"pull_request": {"title": title}}))
            job = self.releaser(self.git("rev-parse", "HEAD"), GITHUB_EVENT_NAME="pull_request",
                                GITHUB_BASE_REF="main", GITHUB_EVENT_PATH=str(event))
            plan = job.plan()
            self.assertEqual(plan["crates"][0]["version"], expected)
            self.assertIn("Would publish", job.describe(plan))


class MaintenanceBranch(ReleaseTest):
    def setUp(self):
        super().setUp()
        self.git("checkout", "-q", "0.8.x")

    def test_releases_only_the_main_crate_and_never_as_latest(self):
        self.commit("fix: a", f"crates/{MAIN_CRATE}/src/lib.rs")
        sha = self.commit("ci: b", f"crates/{TAILCALL}/tests/ci.rs")
        self.assertEqual(self.release(sha, "0.8.x"), {MAIN_CRATE: "0.8.2"})
        self.assertEqual(list(self.published()), [(MAIN_CRATE, "0.8.2")])
        self.assertEqual(self.remote_tags(), [f"{MAIN_CRATE}-v0.8.2"])
        self.assertEqual(self.world.releases[0]["make_latest"], "false")

    def test_crates_that_changed_are_released_too(self):
        sha = self.commit("fix: a", f"crates/{MACROS}/src/lib.rs")
        self.assertEqual(self.release(sha, "0.8.x"), {MACROS: "0.8.2", MAIN_CRATE: "0.8.2"})
        self.assertIn('macros", version = "0.8.2"', self.world.manifests[MAIN_CRATE, "0.8.2"])

    def test_later_release_keeps_requiring_the_newest_macros(self):
        self.release(self.commit("fix: a", f"crates/{MACROS}/src/lib.rs"), "0.8.x")
        sha = self.commit("docs: b")
        self.assertEqual(self.release(sha, "0.8.x"), {MAIN_CRATE: "0.8.3"})
        self.assertIn('macros", version = "0.8.2"', self.world.manifests[MAIN_CRATE, "0.8.3"])

    def test_crate_whose_upload_failed_is_released_by_the_next_merge(self):
        first = self.commit("fix: a", f"crates/{MACROS}/src/lib.rs")
        self.world.fail_on = MACROS
        with self.assertRaises(subprocess.CalledProcessError):
            self.release(first, "0.8.x")
        self.world.fail_on = None
        self.git("checkout", "-q", "-f", first)
        second = self.commit("docs: b")
        self.assertEqual(self.release(second, "0.8.x"), {MACROS: "0.8.3", MAIN_CRATE: "0.8.3"})
        self.assertIn('macros", version = "0.8.3"', self.world.manifests[MAIN_CRATE, "0.8.3"])

    def test_workspace_dependency_counts_only_for_crates_that_use_it(self):
        root = (self.world.repo / "Cargo.toml").read_text()
        sha = self.commit("chore: a", "Cargo.toml", root.replace("0.5.0", "0.5.1"))
        self.assertEqual(list(self.release(sha, "0.8.x")), [MACROS, MAIN_CRATE])

    def test_feature_stays_on_the_line_and_breaking_is_refused(self):
        sha = self.commit("feat: a")
        self.assertEqual(self.release(sha, "0.8.x"), {MAIN_CRATE: "0.8.2"})
        sha = self.commit("fix!: a")
        with self.assertRaises(ReleaseError):
            self.release(sha, "0.8.x")


if __name__ == "__main__":
    unittest.main()
