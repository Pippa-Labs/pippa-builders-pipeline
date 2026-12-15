"""Versioned releases (scripts/release-hack.py): a release tag never runs code from @main.

The first test is the CI gate: on main and in pull requests the hack workflow calls its own actions
@main; on a hack-vX.Y.Z tag (CI sets HACK_RELEASE_TAG) it must call them @hack-vX.Y.Z and nothing
@main. The rest drive the release script against throwaway git repositories.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[4]
SCRIPT = REPO / "scripts" / "release-hack.py"

_spec = importlib.util.spec_from_file_location("release_hack", SCRIPT)
release = importlib.util.module_from_spec(_spec)
sys.modules["release_hack"] = release
_spec.loader.exec_module(release)

NOREPLY = "Pippa Labs <1+pippa@users.noreply.github.com>"


def hack_files_of(root: Path) -> dict[str, str]:
    return {path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
            for path in sorted((root / ".github").rglob("*")) if path.is_file()
            and release.is_hack_file(path.relative_to(root).as_posix())}


CHECKOUT = hack_files_of(REPO)
THIS_REPO = release.repo_of_workflow(CHECKOUT[release.WORKFLOW])
OTHER_REPO = next(r for r in release.PIPELINE_REPOS if r != THIS_REPO)
OWN_REF = release.expected_ref(REPO)


def unpin(text: str) -> str:
    """The text as it is on main, also when this checkout is a release."""
    return text.replace(f"@{OWN_REF}\n", "@main\n") if OWN_REF != "main" else text


#: The hack files as main has them: the input of a release.
FILES = {path: unpin(text) for path, text in CHECKOUT.items()}


# ---- the gate ----

def test_the_hack_files_pin_the_ref_of_this_checkout():
    assert release.problems(CHECKOUT, THIS_REPO, OWN_REF) == []


# ---- the checks the gate uses ----

def test_a_release_tree_with_a_main_reference_fails():
    tag = "hack-v1.2.3"
    pinned = {path: release.pin_own_refs(text, THIS_REPO, tag)[0] for path, text in FILES.items()}
    assert release.problems(pinned, THIS_REPO, tag) == []
    workflow = pinned[release.WORKFLOW]
    left = workflow.replace(f"@{tag}", "@main", 1)
    found = release.problems({**pinned, release.WORKFLOW: left}, THIS_REPO, tag)
    assert len(found) == 1 and found[0].endswith(f"should be @{tag}")


def test_a_release_tree_pinned_to_another_release_fails():
    pinned = {path: release.pin_own_refs(text, THIS_REPO, "hack-v1.0.0")[0] for path, text in FILES.items()}
    assert release.problems(pinned, THIS_REPO, "hack-v1.0.1")


def test_another_pipeline_repository_is_never_allowed():
    text = FILES[release.WORKFLOW] + f"\n      - uses: Pippa-Labs/{OTHER_REPO}/.github/actions/x@main\n"
    found = release.problems({release.WORKFLOW: text}, THIS_REPO, "main")
    assert any("another Pippa-Labs repository" in item for item in found)


def test_a_third_party_action_on_a_branch_fails_only_on_a_release():
    text = "steps:\n  - uses: someone/action@main\n" + FILES[release.WORKFLOW]
    assert release.problems({release.WORKFLOW: text}, THIS_REPO, "main") == []
    tagged = release.pin_own_refs(text, THIS_REPO, "hack-v1.0.0")[0]
    assert any("follows a branch" in item for item in release.problems({release.WORKFLOW: tagged}, THIS_REPO,
                                                                          "hack-v1.0.0"))


def test_a_workflow_that_calls_none_of_its_actions_cannot_be_released():
    found = release.problems({release.WORKFLOW: "jobs: {}\n"}, THIS_REPO, "main")
    assert any("nothing would be pinned" in item for item in found)


def test_pinning_touches_only_this_repositorys_main_references():
    text = ("- uses: actions/checkout@0123456789012345678901234567890123456789 # v7\n"
            f"- uses: Pippa-Labs/{THIS_REPO}/.github/actions/hack-x@main\n"
            f"  uses: Pippa-Labs/{THIS_REPO}/.github/actions/hack-y@main # comment\n"
            f"- uses: Pippa-Labs/{THIS_REPO}/.github/actions/hack-z@other\n")
    pinned, count = release.pin_own_refs(text, THIS_REPO, "hack-v2.0.0")
    assert count == 2
    assert pinned.splitlines() == [
        "- uses: actions/checkout@0123456789012345678901234567890123456789 # v7",
        f"- uses: Pippa-Labs/{THIS_REPO}/.github/actions/hack-x@hack-v2.0.0",
        f"  uses: Pippa-Labs/{THIS_REPO}/.github/actions/hack-y@hack-v2.0.0 # comment",
        f"- uses: Pippa-Labs/{THIS_REPO}/.github/actions/hack-z@other",
    ]


@pytest.mark.parametrize("value", ["1", "1.2", "v1.2.3", "1.2.3-rc1", "0.9.0", "01.2.3x", ""])
def test_bad_versions_are_refused(value):
    with pytest.raises(release.ReleaseError):
        release.parse_version(value)


def test_versions_and_channels():
    assert release.parse_version("1.4.0") == ("hack-v1.4.0", 1)
    assert release.parse_version("hack-v2.0.1") == ("hack-v2.0.1", 2)
    assert release.release_tag(["hack-v1", "hack-v1-next", "hack-v1.3.0"]) == "hack-v1.3.0"
    assert release.release_tag(["hack-v1"]) is None
    assert release.version_key("hack-v1.10.0") > release.version_key("hack-v1.9.9")


def test_unpin_gives_main_back():
    assert release.problems(FILES, THIS_REPO, "main") == []


def test_expected_ref_follows_the_ci_variable(monkeypatch, tmp_path):
    monkeypatch.setenv("HACK_RELEASE_TAG", "hack-v1.0.0")
    assert release.expected_ref(tmp_path) == "hack-v1.0.0"
    monkeypatch.setenv("HACK_RELEASE_TAG", "hack-v1")
    with pytest.raises(release.ReleaseError):
        release.expected_ref(tmp_path)
    monkeypatch.delenv("HACK_RELEASE_TAG")
    assert release.expected_ref(tmp_path) == "main", "not a git checkout: main"


# ---- the script against throwaway repositories ----

@pytest.fixture
def git_env(tmp_path, monkeypatch):
    """No global or system git configuration (signing, hooks, templates) leaks into the tests."""
    empty = tmp_path / "gitconfig"
    empty.write_text("")
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.delenv("HACK_RELEASE_TAG", raising=False)
    values = {"GIT_CONFIG_GLOBAL": str(empty), "GIT_CONFIG_NOSYSTEM": "1",
              "GIT_AUTHOR_NAME": "Releaser", "GIT_AUTHOR_EMAIL": "releaser@example.com",
              "GIT_COMMITTER_NAME": "Releaser", "GIT_COMMITTER_EMAIL": "releaser@example.com"}
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return values


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def make_pipeline(tmp_path: Path, files: dict[str, str] | None = None) -> tuple[Path, Path]:
    """A bare `origin` and a clone of it whose main holds the hack files plus one other file."""
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "init", "-q", "-b", "main", str(work))
    for path, text in (files or FILES).items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text(text, encoding="utf-8", newline="\n")
    (work / "README.md").write_text("pipeline\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "main")
    git(work, "remote", "add", "origin", str(origin))
    git(work, "push", "-q", "origin", "main")
    git(work, "fetch", "-q", "origin")
    return origin, work


def run(work: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args], cwd=work, capture_output=True, text=True)


def remote_tags(origin: Path) -> dict[str, str]:
    out = git(origin, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/tags")
    return dict(line.split() for line in out.splitlines())


def identity(public: bool) -> list[str]:
    return ["--identity", NOREPLY] if public else []


PUBLIC = THIS_REPO in release.PUBLIC_REPOS


def test_cut_makes_a_release_commit_next_to_main_and_moves_only_the_canary_channel(tmp_path, git_env):
    origin, work = make_pipeline(tmp_path)
    main = git(work, "rev-parse", "origin/main")

    result = run(work, "cut", "1.0.0", "--push", *identity(PUBLIC))
    assert result.returncode == 0, result.stderr

    tags = remote_tags(origin)
    assert set(tags) == {"hack-v1.0.0", "hack-v1-next"}, "hack-v1 moves only on promote"
    commit = tags["hack-v1.0.0"]
    assert tags["hack-v1-next"] == commit
    assert git(origin, "rev-parse", "main") == main, "main is never changed"
    assert git(origin, "rev-parse", f"{commit}^") == main
    changed = git(origin, "diff", "--name-only", main, commit).splitlines()
    assert changed and all(release.is_hack_file(path) for path in changed)
    released = {path: git(origin, "show", f"{commit}:{path}") + "\n" for path in FILES}
    assert release.problems(released, THIS_REPO, "hack-v1.0.0") == []
    assert "@main" not in released[release.WORKFLOW].replace("refs/heads/main", "")
    assert run(work, "verify", "hack-v1.0.0").returncode == 0


def test_without_push_nothing_leaves_the_machine(tmp_path, git_env):
    origin, work = make_pipeline(tmp_path)
    result = run(work, "cut", "1.0.0", *identity(PUBLIC))
    assert result.returncode == 0, result.stderr
    assert remote_tags(origin) == {}
    assert git(work, "tag", "--list") == "", "no local tag either"
    line = next(text for text in result.stdout.splitlines() if text.startswith("would run: git "))
    commit = line.rsplit(":refs/tags/hack-v1-next", 1)[0].rsplit(" ", 1)[1]
    assert line == (f"would run: git push --atomic --porcelain --force-with-lease=refs/tags/hack-v1.0.0: "
                    f"--force-with-lease=refs/tags/hack-v1-next: origin {commit}:refs/tags/hack-v1.0.0 "
                    f"{commit}:refs/tags/hack-v1-next")
    git(work, *line.removeprefix("would run: git ").split())  # the printed line works as it is
    assert remote_tags(origin) == {"hack-v1.0.0": commit, "hack-v1-next": commit}
    assert run(work, "verify", "hack-v1.0.0").returncode == 1, "not fetched yet"
    git(work, "fetch", "-q", "--tags", "origin")
    assert run(work, "verify", "hack-v1.0.0").returncode == 0


def test_promote_then_release_then_rollback(tmp_path, git_env):
    origin, work = make_pipeline(tmp_path)
    assert run(work, "cut", "1.0.0", "--push", *identity(PUBLIC)).returncode == 0
    assert run(work, "promote", "1.0.0", "--push").returncode == 0
    first = remote_tags(origin)["hack-v1.0.0"]
    assert remote_tags(origin)["hack-v1"] == first

    (work / "README.md").write_text("pipeline, changed\n")
    git(work, "commit", "-q", "-am", "change")
    git(work, "push", "-q", "origin", "main")
    assert run(work, "cut", "1.1.0", "--push", *identity(PUBLIC)).returncode == 0
    tags = remote_tags(origin)
    second = tags["hack-v1.1.0"]
    assert tags["hack-v1-next"] == second and tags["hack-v1"] == first, "canaries first"

    assert run(work, "promote", "1.1.0", "--push").returncode == 0
    assert remote_tags(origin)["hack-v1"] == second

    refused = run(work, "promote", "1.0.0", "--push")
    assert refused.returncode == 1 and "--rollback" in refused.stderr
    assert run(work, "promote", "1.0.0", "--push", "--rollback").returncode == 0
    tags = remote_tags(origin)
    assert tags["hack-v1"] == first and tags["hack-v1-next"] == first, "canaries leave the bad release too"
    assert tags["hack-v1.1.0"] == second, "a release tag is never moved"


def test_a_version_is_cut_once_and_only_upwards(tmp_path, git_env):
    origin, work = make_pipeline(tmp_path)
    assert run(work, "cut", "1.1.0", "--push", *identity(PUBLIC)).returncode == 0
    again = run(work, "cut", "1.1.0", "--push", *identity(PUBLIC))
    assert again.returncode == 1 and "already exists" in again.stderr
    older = run(work, "cut", "1.0.5", "--push", *identity(PUBLIC))
    assert older.returncode == 1 and "not newer" in older.stderr


def test_a_tag_that_was_not_cut_by_the_script_is_never_promoted(tmp_path, git_env):
    origin, work = make_pipeline(tmp_path)
    git(work, "tag", "hack-v1.0.0", "origin/main")
    git(work, "push", "-q", "origin", "refs/tags/hack-v1.0.0")
    result = run(work, "promote", "1.0.0", "--push")
    assert result.returncode == 1 and "should be @hack-v1.0.0" in result.stderr
    assert "hack-v1" not in remote_tags(origin)
    assert run(work, "verify", "hack-v1.0.0").returncode == 1


def test_main_that_already_pins_something_else_is_not_released(tmp_path, git_env):
    broken = dict(FILES)
    broken[release.WORKFLOW] = release.pin_own_refs(FILES[release.WORKFLOW], THIS_REPO, "hack-v9.9.9")[0]
    origin, work = make_pipeline(tmp_path, broken)
    result = run(work, "cut", "1.0.0", "--push", *identity(PUBLIC))
    assert result.returncode == 1 and "cannot be released" in result.stderr
    assert remote_tags(origin) == {}


def test_a_tag_moved_by_someone_else_meanwhile_is_not_overwritten_and_nothing_is_pushed(tmp_path, git_env,
                                                                                          monkeypatch):
    origin, work = make_pipeline(tmp_path)
    assert run(work, "cut", "1.0.0", "--push", *identity(PUBLIC)).returncode == 0
    main = git(origin, "rev-parse", "main")
    read_remote = release.Git.remote_refs

    def racing(self, remote):
        refs = read_remote(self, remote)
        git(origin, "tag", "-f", "hack-v1-next", main)  # another release moves it after this one read it
        return refs

    monkeypatch.setattr(release.Git, "remote_refs", racing)
    releaser = release.Git(work, release.identity_env(NOREPLY))
    with pytest.raises(release.ReleaseError, match="git push"):
        release.cut(releaser, "1.1.0", "origin/main", "origin", True, True)
    tags = remote_tags(origin)
    assert tags["hack-v1-next"] == main
    assert "hack-v1.1.0" not in tags, "the push is atomic"


def test_promote_refuses_a_channel_that_points_at_no_release(tmp_path, git_env):
    origin, work = make_pipeline(tmp_path)
    assert run(work, "cut", "1.0.0", "--push", *identity(PUBLIC)).returncode == 0
    git(origin, "tag", "hack-v1", git(origin, "rev-parse", "main"))  # moved by hand to main
    result = run(work, "promote", "1.0.0", "--push")
    assert result.returncode == 1 and "is no release" in result.stderr


def test_the_public_repository_refuses_a_personal_e_mail(tmp_path, git_env):
    files = {path: text.replace(f"Pippa-Labs/{THIS_REPO}/", "Pippa-Labs/pippa-builders-pipeline/")
             for path, text in FILES.items()}
    origin, work = make_pipeline(tmp_path, files)
    refused = run(work, "cut", "1.0.0", "--push")
    assert refused.returncode == 1 and "no-reply" in refused.stderr
    assert remote_tags(origin) == {}
    assert run(work, "cut", "1.0.0", "--push", "--identity", NOREPLY).returncode == 0
    commit = remote_tags(origin)["hack-v1.0.0"]
    assert git(origin, "log", "-1", "--format=%an <%ae>|%cn <%ce>", commit) == f"{NOREPLY}|{NOREPLY}"


def test_status_lists_the_channels(tmp_path, git_env):
    origin, work = make_pipeline(tmp_path)
    assert run(work, "cut", "1.0.0", "--push", *identity(PUBLIC)).returncode == 0
    out = run(work, "status").stdout
    assert "hack-v1-next     -> hack-v1.0.0" in out
