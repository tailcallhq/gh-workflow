#!/usr/bin/env python3
"""Releases the crates of this repository after every merge.

ci.yml runs three commands in order, on a push once CI has passed:

    release.py plan      decide which crates and versions to release
    release.py check     set the versions and run `cargo publish --dry-run`
    release.py publish   push the tags, publish the crates, publish the releases

Pull requests run only `plan` and `check`, to show what a merge would publish.

Version rule, over every commit since the last release tag (strongest wins):

    breaking   `type!:` or a `BREAKING CHANGE:` footer: next minor on 0.x, next
               major from 1.0
    feature    `feat:` or `feature:`: next minor
    the rest   `fix:`, `docs:`, `chore:`, no type, ...: next patch

Both the commit message and the pull request title count, because a squash merge
can drop the title's type.

Versions come from tags and are never committed, so there is no version bump
commit that could trigger another release. The tag is pushed before the first
upload: it reserves the version for one commit, so a rerun of that commit
finishes the same version and a later commit can never complete it with other
code.
"""

import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

REPOSITORY = "tailcallhq/gh-workflow"

# In dependency order: each crate may only depend on the ones before it.
CRATES = ["gh-workflow-macros", "gh-workflow", "gh-workflow-tailcall"]
PRIMARY = "gh-workflow"

PATCH, MINOR, BREAKING = 0, 1, 2
LEVELS = ["patch", "feature", "breaking"]


@dataclass(frozen=True)
class Line:
    """How one branch releases."""

    # True: all crates share one version and one `v1.2.3` tag.
    # False: each crate has its own version and `<crate>-v1.2.3` tag. The
    # primary crate is always released, the others only if they changed.
    shared_version: bool
    # True: an old release line that must stay on its minor version.
    maintenance: bool


LINES = {
    "main": Line(shared_version=True, maintenance=False),
    "0.8.x": Line(shared_version=False, maintenance=True),
}


class ReleaseError(Exception):
    pass


def parse_version(text):
    return tuple(int(part) for part in text.split("."))


def show_version(version):
    return ".".join(str(part) for part in version)


def change_level(titles, body=""):
    """The bump one merged change asks for."""
    level = PATCH
    for title in titles:
        match = re.match(r"(\w+)(\([^)]*\))?(!)?:", title.strip())
        if match and match[3]:
            return BREAKING
        if match and match[1].lower() in ("feat", "feature"):
            level = MINOR
    # A squash commit lists the subjects of its commits as `* subject`.
    if re.search(r"^BREAKING[ -]CHANGE:|^\* \w+(\([^)]*\))?!:", body, re.M):
        return BREAKING
    return level


def next_version(version, level, maintenance=False):
    major, minor, patch = version
    if maintenance:
        if level == BREAKING:
            raise ReleaseError(
                f"a breaking change cannot be released from the {major}.{minor} line; "
                "its next minor version belongs to a newer line"
            )
        return (major, minor, patch + 1)
    if level == BREAKING and major > 0:
        return (major + 1, 0, 0)
    if level >= MINOR:
        return (major, minor + 1, 0)
    return (major, minor, patch + 1)


class Releaser:
    def __init__(self, root, env):
        self.root = Path(root)
        self.env = env
        self.manifests = {}

    # --- outside world; the tests replace these ---

    def run(self, *args, cwd=None):
        subprocess.run(args, cwd=cwd or self.root, check=True)

    def capture(self, *args, text=True):
        result = subprocess.run(
            args, cwd=self.root, check=True, stdout=subprocess.PIPE, text=text
        )
        return result.stdout

    def github(self, path, method="GET", body=None):
        args = ["gh", "api", "--method", method, f"repos/{REPOSITORY}/{path}"]
        if body is not None:
            args += ["--input", "-"]
        result = subprocess.run(
            args,
            input=None if body is None else json.dumps(body),
            check=True,
            stdout=subprocess.PIPE,
            text=True,
        )
        return json.loads(result.stdout)

    def on_crates_io(self, crate, version):
        request = urllib.request.Request(
            f"https://crates.io/api/v1/crates/{crate}/{version}",
            headers={"User-Agent": f"{REPOSITORY} release script"},
        )
        for attempt in range(4):
            try:
                with urllib.request.urlopen(request, timeout=30):
                    return True
            except urllib.error.HTTPError as error:
                if error.code == 404:
                    return False
                problem = error
            except OSError as error:
                problem = error
            time.sleep(2**attempt)
        raise ReleaseError(f"cannot read {crate} {version} from crates.io: {problem}")

    def cargo_publish(self, crate):
        # `check` has already built this exact tree. Not building it again means
        # no build script or proc macro runs with the registry token in its
        # environment.
        self.run("cargo", "publish", "--allow-dirty", "--no-verify", "-p", crate)

    # --- git ---

    def git(self, *args):
        return self.capture("git", *args).strip()

    def tags(self, prefix, *filters):
        """Release tags with this prefix, as {version: tag}."""
        found = {}
        for tag in self.git("tag", "--list", *filters).splitlines():
            match = re.fullmatch(re.escape(prefix) + r"(\d+\.\d+\.\d+)", tag)
            if match:
                found[parse_version(match[1])] = tag
        return found

    # --- plan ---

    def is_pull_request(self):
        return self.env.get("GITHUB_EVENT_NAME") == "pull_request"

    def branch(self):
        name = "GITHUB_BASE_REF" if self.is_pull_request() else "GITHUB_REF_NAME"
        branch = self.env.get(name, "")
        if branch not in LINES:
            raise ReleaseError(f"branch {branch!r} has no release line")
        return branch

    def merged_changes(self, start, end):
        """(description, level) of every commit after start, up to end."""
        changes = []
        log = self.git("log", "--format=%H%x00%s%x00%b%x01", f"{start}..{end}")
        for entry in log.split("\x01"):
            if not entry.strip():
                continue
            sha, subject, body = entry.strip().split("\0")
            titles = [subject]
            for pull in self.github(f"commits/{sha}/pulls"):
                if pull["merge_commit_sha"] == sha:
                    titles.append(pull["title"])
            level = change_level(titles, body)
            changes.append((f"{sha[:7]} {subject}", level))
        return changes

    def proposed_change(self):
        """The pull request under test, as the squash commit it would become."""
        event = json.loads(Path(self.env["GITHUB_EVENT_PATH"]).read_text())
        pull = event["pull_request"]
        log = self.git("log", "--format=%s%x00%b%x01", "HEAD^1..HEAD^2")
        commits = [entry.strip().split("\0") for entry in log.split("\x01") if entry.strip()]
        titles = [pull["title"]]
        if len(commits) == 1:
            titles.append(commits[0][0])
        body = "\n".join(f"* {subject}\n\n{text}" for subject, text in commits)
        level = change_level(titles, body)
        return (f"this pull request: {pull['title']}", level)

    def packages(self, ref):
        """What each crate's manifest says at a commit, without its version."""
        if ref in self.manifests:
            return self.manifests[ref]
        with tempfile.TemporaryDirectory() as folder:
            archive = self.capture("git", "archive", ref, text=False)
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                tar.extractall(folder, filter="data")
            output = self.capture(
                "cargo", "metadata", "--no-deps", "--format-version", "1",
                "--manifest-path", f"{folder}/Cargo.toml",
            )
        manifests = self.manifests[ref] = {}
        for package in json.loads(output)["packages"]:
            dependencies = [
                {
                    key: dependency[key]
                    for key in ("name", "req", "kind", "optional", "features",
                                "uses_default_features", "target", "rename")
                    # The release sets the version of our own crates.
                    if not (key == "req" and dependency["name"] in CRATES)
                }
                for dependency in package["dependencies"]
                if dependency["kind"] != "dev"
            ]
            dependencies.sort(key=lambda item: json.dumps(item, sort_keys=True))
            manifests[package["name"]] = (
                dependencies, package["features"], package["edition"], package["rust_version"]
            )
        return manifests

    def changed_since(self, crate, tag, head):
        """Whether the code or the dependencies of a crate changed."""
        if self.git("diff", "--name-only", tag, head, "--",
                    f"crates/{crate}/src", f"crates/{crate}/build.rs"):
            return True
        return self.packages(tag).get(crate) != self.packages(head).get(crate)

    def plan(self):
        branch = self.branch()
        line = LINES[branch]
        head = self.git("rev-parse", "HEAD")

        def prefix(crate):
            return "v" if line.shared_version else f"{crate}-v"

        plan = {"branch": branch, "head": head, "resume": False, "superseded_by": None,
                "changes": [], "level": PATCH, "crates": [], "versions": {}}

        released = self.tags(prefix(PRIMARY), "--contains", head)
        at_head = self.tags(prefix(PRIMARY), "--points-at", head)
        if released and not at_head:
            # A later merge was released first and already contains this one.
            plan["superseded_by"] = released[min(released)]
            return plan
        plan["resume"] = bool(at_head)

        before = {
            crate: {
                version: tag
                for version, tag in self.tags(prefix(crate), "--merged", head).items()
                if version not in self.tags(prefix(crate), "--points-at", head)
            }
            for crate in CRATES
        }
        for crate in CRATES:
            if not before[crate]:
                raise ReleaseError(f"no earlier release tag {prefix(crate)}* for {crate}")

        if not plan["resume"]:
            start = before[PRIMARY][max(before[PRIMARY])]
            if self.is_pull_request():
                plan["changes"] = [self.proposed_change()]
                plan["changes"] += self.merged_changes(start, "HEAD^1")
            else:
                plan["changes"] = self.merged_changes(start, head)
            plan["level"] = max(level for _, level in plan["changes"])

        for crate in CRATES:
            last = max(before[crate])
            changed = self.changed_since(crate, before[crate][last], head)
            plan["versions"][crate] = show_version(last)
            if plan["resume"]:
                here = self.tags(prefix(crate), "--points-at", head)
                if not here:
                    continue
                version = max(here)
            else:
                if not (line.shared_version or crate == PRIMARY or changed) and (
                    # Its last release may have stopped before the upload.
                    self.on_crates_io(crate, show_version(last))
                ):
                    continue
                version = next_version(last, plan["level"], line.maintenance)
                # Never reuse a version that belongs to another commit.
                group = CRATES if line.shared_version else [crate]
                taken = self.tags(prefix(crate))
                while version in taken or any(
                    self.on_crates_io(name, show_version(version)) for name in group
                ):
                    version = (*version[:2], version[2] + 1)
            plan["versions"][crate] = show_version(version)
            plan["crates"].append({
                "name": crate,
                "version": show_version(version),
                "tag": prefix(crate) + show_version(version),
                "previous": before[crate][last],
                "changed": changed,
                "published": plan["resume"] and self.on_crates_io(crate, show_version(version)),
            })
        return plan

    def describe(self, plan):
        if plan["superseded_by"]:
            return f"Nothing to do: {plan['superseded_by']} already contains this commit.\n"
        verb = "Would publish" if self.is_pull_request() else "Publishing"
        lines = [f"### {verb} from `{plan['branch']}`", "",
                 "| Crate | Version | Changed since | On crates.io |", "|---|---|---|---|"]
        for crate in plan["crates"]:
            changed = "yes" if crate["changed"] else "no"
            state = "already there, skip" if crate["published"] else "new"
            lines.append(f"| {crate['name']} | {crate['version']} | "
                         f"{crate['previous']}: {changed} | {state} |")
        left_out = [name for name in CRATES if name not in
                    [crate["name"] for crate in plan["crates"]]]
        if left_out:
            lines += ["", f"Unchanged, not released: {', '.join(left_out)}"]
        if plan["resume"]:
            lines += ["", "This commit is already tagged: finishing that release."]
        else:
            lines += ["", f"Strongest change: {LEVELS[plan['level']]}"]
            lines += [f"- {LEVELS[level]}: {text}" for text, level in plan["changes"]]
        return "\n".join(lines) + "\n"

    # --- check ---

    def set_versions(self, versions):
        """Set every crate to its latest version, also in the crates that need it.

        This includes crates that are not released now: the manifests still have
        an old version, and requiring that would allow outdated code.
        """
        for crate, own in versions.items():
            path = self.root / "crates" / crate / "Cargo.toml"
            text, count = re.subn(r'^version = "[^"]*"', f'version = "{own}"',
                                  path.read_text(), count=1, flags=re.M)
            if count != 1:
                raise ReleaseError(f"no version in {path}")
            for name, version in versions.items():
                text = re.sub(rf'^({re.escape(name)} = {{.*\bversion = )"[^"]*"',
                              rf'\g<1>"{version}"', text, flags=re.M)
            path.write_text(text)

    def check(self, plan):
        missing = [crate["name"] for crate in plan["crates"] if not crate["published"]]
        if not missing:
            return
        self.set_versions(plan["versions"])
        selected = [arg for name in missing for arg in ("-p", name)]
        # One command, so crates that need each other's new version can build.
        self.run("cargo", "publish", "--dry-run", "--allow-dirty", *selected)

    # --- publish ---

    def guard(self, plan):
        """Refuse to publish from anything but a push to this release branch."""
        expected = {
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_REPOSITORY": REPOSITORY,
            "GITHUB_REF": f"refs/heads/{plan['branch']}",
            "GITHUB_SHA": plan["head"],
        }
        for name, value in expected.items():
            if self.env.get(name) != value:
                raise ReleaseError(f"refusing to publish: {name} is {self.env.get(name)!r}")
        if self.git("rev-parse", "HEAD") != plan["head"]:
            raise ReleaseError("refusing to publish: the checkout moved since the plan")

    def publish(self, plan):
        self.guard(plan)
        if not plan["crates"]:
            return
        tags = {crate["tag"]: crate for crate in plan["crates"]}
        if not plan["resume"]:
            for tag in tags:
                self.git("tag", tag, plan["head"])
            self.run("git", "push", "--atomic", "origin", *(f"refs/tags/{tag}" for tag in tags))
        for crate in plan["crates"]:
            name, version = crate["name"], crate["version"]
            if self.on_crates_io(name, version):
                print(f"{name} {version} is already on crates.io, skipping", flush=True)
                continue
            try:
                self.cargo_publish(name)
            except subprocess.CalledProcessError:
                # The upload can succeed even if cargo then fails.
                if not self.on_crates_io(name, version):
                    raise
        for tag, crate in tags.items():
            self.publish_release(tag, crate["previous"], self.is_latest(plan, crate))

    def is_latest(self, plan, crate):
        if LINES[plan["branch"]].maintenance:
            return False
        return parse_version(crate["version"]) == max(self.tags("v"))

    def publish_release(self, tag, previous, latest):
        """Publish the GitHub release of a tag, reusing its draft if there is one."""
        existing, page = None, 1
        while existing is None:
            releases = self.github(f"releases?per_page=100&page={page}")
            existing = next((item for item in releases if item["tag_name"] == tag), None)
            if len(releases) < 100:
                break
            page += 1
        if existing and not existing["draft"]:
            print(f"GitHub release {tag} already exists, skipping", flush=True)
            return
        notes = self.github("releases/generate-notes", "POST",
                            {"tag_name": tag, "previous_tag_name": previous})
        body = {"tag_name": tag, "name": tag, "body": notes["body"], "draft": False,
                "prerelease": False, "make_latest": "true" if latest else "false"}
        if existing:
            self.github(f"releases/{existing['id']}", "PATCH", body)
        else:
            self.github("releases", "POST", body)
        print(f"Published GitHub release {tag}", flush=True)


def main():
    releaser = Releaser(Path(__file__).resolve().parents[2], os.environ)
    plan_file = Path(os.environ.get("RUNNER_TEMP", tempfile.gettempdir())) / "release-plan.json"
    command = sys.argv[1] if len(sys.argv) == 2 else ""
    if command == "plan":
        plan = releaser.plan()
        plan_file.write_text(json.dumps(plan))
        summary = releaser.describe(plan)
        print(summary)
        if "GITHUB_STEP_SUMMARY" in os.environ:
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as file:
                file.write(summary)
    elif command in ("check", "publish"):
        getattr(releaser, command)(json.loads(plan_file.read_text()))
    else:
        sys.exit("usage: release.py plan|check|publish")


if __name__ == "__main__":
    try:
        main()
    except (ReleaseError, subprocess.CalledProcessError) as error:
        sys.exit(f"error: {error}")
