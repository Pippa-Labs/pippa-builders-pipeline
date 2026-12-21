#!/usr/bin/env python3
"""Cut and promote versioned releases of the hackathon publish workflow.

Builder repositories call `reusable-hack-publish.yml@hack-v1`. A reusable workflow cannot say "my
own ref" for the composite actions it calls, so on `main` it calls them `@main`. A release is
therefore a commit made next to `main` (its parent is the released `main` commit) in which every
`uses: Pippa-Labs/<this repository>/...@main` of the hack workflow and its actions is rewritten to
the release's own tag. Callers on a tag then run one consistent tree: the workflow and every
script under the actions come from the same commit.

Tags (only the code owners of .github/CODEOWNERS may create or move `hack-v*`; see
CHANGE_PROCESS.md):

  hack-vX.Y.Z    immutable, one per release; never moved or deleted
  hack-vX-next   canary channel: the canary repositories call it; `cut` moves it
  hack-vX        everyone else; only `promote` moves it, and only to a released hack-vX.Y.Z

Commands:

  cut X.Y.Z [--from origin/main]   make the release commit, tag hack-vX.Y.Z, move hack-vX-next
  promote X.Y.Z [--rollback]       move hack-vX to hack-vX.Y.Z (--rollback: to an older release,
                                   and hack-vX-next with it, so the canaries stop running the bad one)
  verify [REV]                     check that REV pins its own actions to its release tag (a commit
                                   with an immutable hack-vX.Y.Z tag) or to @main (anything else)
  status                           list the releases and where the channel tags point

Nothing leaves this machine without --push; without it the commands print the exact `git push`
line instead (the release commit already exists locally, so the line works as printed) and no
tag is created. With --push all tags of one command move in one atomic push, each with
--force-with-lease against the value read from the remote at the start, so two people releasing
at once cannot overwrite each other silently; the local tags are updated after the push.

In the public pipeline repository the release commit is public: the script refuses an author or
committer e-mail that is not a GitHub no-reply address (pass --identity "Pippa Labs
<ID+login@users.noreply.github.com>" or set GIT_AUTHOR_*/GIT_COMMITTER_*).

Standard library only, Python 3.9 or later; the same file is used in pippa-common-pipeline and
pippa-builders-pipeline.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

ORG = "Pippa-Labs"
PIPELINE_REPOS = ("pippa-common-pipeline", "pippa-builders-pipeline")
PUBLIC_REPOS = frozenset({"pippa-builders-pipeline"})
WORKFLOW = ".github/workflows/reusable-hack-publish.yml"
#: The files a caller of the hack workflow runs: the workflow and the hack actions.
HACK_FILE_PATTERNS = (WORKFLOW, ".github/actions/hack-*/action.yml", ".github/actions/hack-*/action.yaml")
TAG_PREFIX = "hack-v"
VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
IMMUTABLE_TAG = re.compile(r"^hack-v(\d+)\.(\d+)\.(\d+)$")
NOREPLY = re.compile(r"@users\.noreply\.github\.com$", re.IGNORECASE)
#: `uses: <owner>/<repo>[/<path>]@<ref>` in a workflow or action file (list item or mapping key).
USES = re.compile(r"^(?P<lead>\s*(?:-\s*)?uses:\s*)(?P<target>[^@\s#]+)@(?P<ref>[^\s#]+)", re.MULTILINE)


class ReleaseError(Exception):
    """A refusal: printed without a traceback, exit status 1."""


# ---- what a tree must look like ----

def is_hack_file(path: str) -> bool:
    return any(fnmatchcase(path, pattern) for pattern in HACK_FILE_PATTERNS)


def own_prefix(repo: str) -> str:
    return f"{ORG}/{repo}/.github/"


def repo_of_workflow(text: str) -> str:
    """The pipeline repository a workflow belongs to, from the actions it calls of its own."""
    found = {m.group("target").split("/")[1] for m in USES.finditer(text)
             if m.group("target").startswith(f"{ORG}/") and m.group("target").count("/") >= 2
             and m.group("target").split("/")[1] in PIPELINE_REPOS}
    if len(found) != 1:
        raise ReleaseError(f"{WORKFLOW} must call actions of exactly one pipeline repository, found {sorted(found)}")
    return found.pop()


def pin_own_refs(text: str, repo: str, tag: str) -> tuple[str, int]:
    """Rewrites `uses: Pippa-Labs/<repo>/.github/...@main` to `@<tag>`; returns the text and the count."""
    prefix = own_prefix(repo)
    count = 0

    def replace(match: re.Match) -> str:
        nonlocal count
        if match.group("target").startswith(prefix) and match.group("ref") == "main":
            count += 1
            return f"{match.group('lead')}{match.group('target')}@{tag}"
        return match.group(0)

    return USES.sub(replace, text), count


def problems(files: dict[str, str], repo: str, expected_ref: str) -> list[str]:
    """Why a tree's hack files do not pin `expected_ref` ("main" or a hack-vX.Y.Z tag); empty when they do.

    Every `uses:` of a Pippa-Labs repository must name this repository and `expected_ref`; on a
    release tag no `uses:` at all may name a branch called main (or master).
    """
    found = []
    own = 0
    prefix = own_prefix(repo)
    for path in sorted(files):
        for match in USES.finditer(files[path]):
            target, ref = match.group("target"), match.group("ref")
            line = files[path].count("\n", 0, match.start()) + 1
            where = f"{path}:{line}: {target}@{ref}"
            if target.startswith(f"{ORG}/"):
                if not target.startswith(prefix):
                    found.append(f"{where} calls another Pippa-Labs repository; a release cannot pin it")
                elif ref != expected_ref:
                    found.append(f"{where} should be @{expected_ref}")
                else:
                    own += 1
            elif expected_ref != "main" and ref in ("main", "master"):
                found.append(f"{where} follows a branch; a release must not")
    if WORKFLOW in files and own == 0:
        found.append(f"{WORKFLOW} calls none of this repository's actions; nothing would be pinned")
    return found


def release_tag(tags: list[str]) -> str | None:
    """The immutable hack-vX.Y.Z tag among the tags of one commit (None if there is none)."""
    immutable = sorted((t for t in tags if IMMUTABLE_TAG.match(t)), key=version_key)
    if len(immutable) > 1:
        raise ReleaseError(f"one commit carries several releases: {immutable}")
    return immutable[0] if immutable else None


def version_key(tag: str) -> tuple[int, int, int]:
    match = IMMUTABLE_TAG.match(tag)
    if not match:
        raise ReleaseError(f"{tag} is not a hack-vX.Y.Z tag")
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def parse_version(value: str) -> tuple[str, int]:
    match = VERSION.match(value.removeprefix(TAG_PREFIX))
    if not match:
        raise ReleaseError(f"version {value!r} is not X.Y.Z")
    major = int(match.group(1))
    if major < 1:
        raise ReleaseError("the first major version is 1 (callers use hack-v1)")
    return f"{TAG_PREFIX}{value.removeprefix(TAG_PREFIX)}", major


# ---- git ----

@dataclass
class Git:
    cwd: Path
    env: dict[str, str] | None = None

    def run(self, *args: str, input: bytes | None = None, env: dict[str, str] | None = None,
            check: bool = True) -> subprocess.CompletedProcess:
        merged = {**os.environ, **(self.env or {}), **(env or {})}
        result = subprocess.run(["git", *args], cwd=self.cwd, input=input, capture_output=True, env=merged)
        if check and result.returncode != 0:
            raise ReleaseError(f"git {' '.join(args)} failed: {result.stderr.decode(errors='replace').strip()}")
        return result

    def out(self, *args: str, **kwargs) -> str:
        return self.run(*args, **kwargs).stdout.decode().strip()

    def commit_of(self, rev: str) -> str:
        result = self.run("rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}", check=False)
        if result.returncode != 0:
            raise ReleaseError(f"{rev} is not a commit here (fetch first?)")
        return result.stdout.decode().strip()

    def hack_files(self, rev: str) -> dict[str, tuple[str, str]]:
        """{path: (mode, text)} of the hack files at `rev`."""
        listing = self.out("ls-tree", "-r", "--full-tree", rev, "--", ".github")
        files = {}
        for line in listing.splitlines():
            meta, path = line.split("\t", 1)
            mode, kind, _ = meta.split()
            if kind == "blob" and is_hack_file(path):
                files[path] = (mode, self.run("cat-file", "blob", f"{rev}:{path}").stdout.decode())
        if WORKFLOW not in files:
            raise ReleaseError(f"{rev} has no {WORKFLOW}")
        return files

    def tags_at(self, rev: str) -> list[str]:
        return self.out("tag", "--points-at", rev, "--list", f"{TAG_PREFIX}*").split()

    def local_tag(self, tag: str) -> str | None:
        result = self.run("rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}", check=False)
        return result.stdout.decode().strip() or None

    def remote_refs(self, remote: str) -> Refs:
        """The hack-v* tags on the remote, read once per command."""
        listing = self.out("ls-remote", "--tags", remote, f"refs/tags/{TAG_PREFIX}*")
        objects: dict[str, str] = {}
        commits: dict[str, str] = {}
        for line in listing.splitlines():
            sha, ref = line.split("\t", 1)
            name = ref.removeprefix("refs/tags/")
            if name.endswith("^{}"):
                commits[name[:-3]] = sha
            else:
                objects[name] = sha
        return Refs(objects, {name: commits.get(name, sha) for name, sha in objects.items()})


@dataclass
class Refs:
    """Remote tags: `objects` is what each ref holds (the lease value), `commits` what it points at."""

    objects: dict[str, str]
    commits: dict[str, str]

    def lease(self, tag: str) -> str:
        """The value a push must find on the remote: what was read, or "" (the tag must not exist)."""
        return self.objects.get(tag, "")


def repo_name(git: Git, rev: str) -> str:
    return repo_of_workflow(git.hack_files(rev)[WORKFLOW][1])


def check_identity(git: Git, repo: str) -> None:
    if repo not in PUBLIC_REPOS:
        return
    for var in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        ident = git.out("var", var)
        email = ident[ident.find("<") + 1:ident.find(">")] if "<" in ident else ""
        if not NOREPLY.search(email):
            raise ReleaseError(
                f"{repo} is public and the release commit would carry the e-mail of {var}; use a GitHub "
                "no-reply address: --identity \"Pippa Labs <ID+login@users.noreply.github.com>\""
            )


def identity_env(identity: str | None) -> dict[str, str]:
    if not identity:
        return {}
    match = re.fullmatch(r"\s*(.+?)\s*<([^<>\s]+)>\s*", identity)
    if not match:
        raise ReleaseError("--identity must look like 'Name <email>'")
    name, email = match.groups()
    return {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
            "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}


def verify_rev(git: Git, rev: str, tag: str | None = None) -> str:
    """Checks a commit against its release tag (or @main); returns the expected ref."""
    files = git.hack_files(rev)
    repo = repo_of_workflow(files[WORKFLOW][1])
    expected = tag or release_tag(git.tags_at(rev)) or "main"
    found = problems({path: text for path, (_, text) in files.items()}, repo, expected)
    if found:
        raise ReleaseError(f"{rev} does not pin @{expected}:\n  " + "\n  ".join(found))
    return expected


def push_command(remote: str, updates: list[tuple[str, str, str]]) -> list[str]:
    """One atomic `git push` of (tag, commit, value read from the remote) with a lease on each value:
    all tags move or none does, and a tag someone else moved meanwhile is not overwritten."""
    leases = [f"--force-with-lease=refs/tags/{tag}:{current}" for tag, _, current in updates]
    refspecs = [f"{commit}:refs/tags/{tag}" for tag, commit, _ in updates]
    return ["push", "--atomic", "--porcelain", *leases, remote, *refspecs]


def publish(git: Git, remote: str, updates: list[tuple[str, str, str]], push: bool) -> None:
    command = push_command(remote, updates)
    if push:
        git.run(*command)
        for tag, commit, _ in updates:  # the local tags follow the remote only once it has them
            git.run("tag", "--force", tag, commit)
        print("pushed: " + ", ".join(tag for tag, _, _ in updates))
    else:
        print("would run: git " + " ".join(command))
        print("nothing was pushed; run again with --push to publish these tags")


# ---- commands ----

def cut(git: Git, version: str, source: str, remote: str, push: bool, fetch: bool) -> str:
    tag, major = parse_version(version)
    if fetch:
        git.run("fetch", "--quiet", "--tags", "--force", remote)
    source_commit = git.commit_of(source)
    files = git.hack_files(source_commit)
    repo = repo_of_workflow(files[WORKFLOW][1])
    check_identity(git, repo)

    texts = {path: text for path, (_, text) in files.items()}
    before = problems(texts, repo, "main")
    if before:
        raise ReleaseError(f"{source} does not call its own actions @main, so it cannot be released:\n  "
                           + "\n  ".join(before))

    refs = git.remote_refs(remote)
    if tag in refs.commits or git.local_tag(tag):
        raise ReleaseError(f"{tag} already exists; a release tag is never moved, cut a new version")
    released = sorted({t for t in [*refs.commits, *git.out("tag", "--list", f"{TAG_PREFIX}*").split()]
                       if IMMUTABLE_TAG.match(t)}, key=version_key)
    if released and version_key(tag) <= version_key(released[-1]):
        raise ReleaseError(f"{tag} is not newer than the latest release {released[-1]}")

    rewritten = {}
    pinned = 0
    for path, (mode, text) in files.items():
        new_text, count = pin_own_refs(text, repo, tag)
        if count:
            rewritten[path] = (mode, new_text)
            pinned += count
    after = problems({**texts, **{p: t for p, (_, t) in rewritten.items()}}, repo, tag)
    if after:
        raise ReleaseError(f"the release tree of {tag} would not pin itself:\n  " + "\n  ".join(after))

    with tempfile.TemporaryDirectory() as tmp:
        index = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        git.run("read-tree", source_commit, env=index)
        for path, (mode, text) in rewritten.items():
            blob = git.out("hash-object", "-w", "--stdin", input=text.encode())
            git.run("update-index", "--index-info", input=f"{mode} {blob}\t{path}\n".encode(), env=index)
        tree = git.out("write-tree", env=index)
    message = (f"Release {tag}\n\nReleased from main {source_commit}.\n"
               f"The hack workflow calls its own actions @{tag} instead of @main.\n")
    commit = git.out("commit-tree", tree, "-p", source_commit, "-m", message)
    verify_rev(git, commit, tag)

    channel = f"{TAG_PREFIX}{major}-next"
    print(f"{tag} = {commit} (from {source_commit}); {channel} moves to it")
    print(f"pinned {pinned} reference(s) in {', '.join(sorted(rewritten))}")
    publish(git, remote, [(tag, commit, ""), (channel, commit, refs.lease(channel))], push)
    return commit


def promote(git: Git, version: str, remote: str, push: bool, fetch: bool, rollback: bool) -> str:
    tag, major = parse_version(version)
    if fetch:
        git.run("fetch", "--quiet", "--tags", "--force", remote)
    refs = git.remote_refs(remote)
    commit = refs.commits.get(tag) if push else (refs.commits.get(tag) or git.local_tag(tag))
    if not commit:
        raise ReleaseError(f"{tag} is not released on {remote}; cut it first")
    verify_rev(git, commit, tag)

    channel = f"{TAG_PREFIX}{major}"
    current = refs.commits.get(channel)
    current_release = None
    if current:
        candidates = [t for t, c in refs.commits.items() if c == current and IMMUTABLE_TAG.match(t)]
        current_release = release_tag(candidates)
        if current_release is None:
            raise ReleaseError(f"{channel} points at {current}, which is no release; fix it by hand first")
        if version_key(tag) < version_key(current_release) and not rollback:
            raise ReleaseError(f"{channel} is at {current_release}, newer than {tag}; pass --rollback to go back")
        if version_key(tag) > version_key(current_release) and rollback:
            raise ReleaseError(f"--rollback goes back, but {tag} is newer than {current_release}")
        if current == commit:
            print(f"{channel} is already at {tag}")
            return commit

    updates = [(channel, commit, refs.lease(channel))]
    if rollback:
        canary = f"{channel}-next"
        updates.append((canary, commit, refs.lease(canary)))
    print(f"{channel}: {current_release or 'none'} -> {tag} ({commit})"
          + (f"; {channel}-next too" if rollback else ""))
    publish(git, remote, updates, push)
    return commit


def status(git: Git, remote: str) -> None:
    tags = git.remote_refs(remote).commits
    releases = sorted((t for t in tags if IMMUTABLE_TAG.match(t)), key=version_key)
    by_commit = {tags[t]: t for t in releases}
    for name in sorted(t for t in tags if not IMMUTABLE_TAG.match(t)):
        print(f"{name:16} -> {by_commit.get(tags[name], 'NOT A RELEASE ' + tags[name])}")
    for name in releases:
        print(f"{name:16}    {tags[name]}")
    if not tags:
        print(f"no {TAG_PREFIX}* tags on {remote}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("cut", "promote"):
        command = sub.add_parser(name)
        command.add_argument("version", help="X.Y.Z")
        command.add_argument("--remote", default="origin")
        command.add_argument("--push", action="store_true", help="push the tags (otherwise print the commands)")
        command.add_argument("--no-fetch", dest="fetch", action="store_false")
        command.add_argument("--identity", help="'Name <email>' for the release commit (cut)")
        if name == "cut":
            command.add_argument("--from", dest="source", default="origin/main", help="commit to release")
        else:
            command.add_argument("--rollback", action="store_true", help="move back to an older release")
    verify = sub.add_parser("verify")
    verify.add_argument("rev", nargs="?", default="HEAD")
    show = sub.add_parser("status")
    show.add_argument("--remote", default="origin")
    args = parser.parse_args(argv)

    root = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                               check=False).stdout.strip() or ".")
    git = Git(root, identity_env(getattr(args, "identity", None)))
    try:
        if args.command == "cut":
            cut(git, args.version, args.source, args.remote, args.push, args.fetch)
        elif args.command == "promote":
            promote(git, args.version, args.remote, args.push, args.fetch, args.rollback)
        elif args.command == "verify":
            print(f"{args.rev} pins @{verify_rev(git, git.commit_of(args.rev))}")
        else:
            status(git, args.remote)
    except ReleaseError as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    return 0


def expected_ref(repo_dir: Path) -> str:
    """For tests: the ref the checked-out hack files must pin.

    HACK_RELEASE_TAG (set by CI on a release tag push) wins; otherwise the immutable release tag of
    HEAD if there is one; otherwise "main".
    """
    tag = os.environ.get("HACK_RELEASE_TAG", "").strip()
    if tag:
        if not IMMUTABLE_TAG.match(tag):
            raise ReleaseError(f"HACK_RELEASE_TAG={tag!r} is not a hack-vX.Y.Z tag")
        return tag
    result = subprocess.run(["git", "tag", "--points-at", "HEAD", "--list", f"{TAG_PREFIX}*"], cwd=repo_dir,
                            capture_output=True, text=True, check=False)
    return (release_tag(result.stdout.split()) if result.returncode == 0 else None) or "main"


if __name__ == "__main__":
    sys.exit(main())
