"""
Regression tests that run the real git, because the bugs they cover were in how
git was called and mocks would have agreed with the wrong call. The LLM is mocked.
"""

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
import typer
from git_cai_cli.cli.modes import Mode
from git_cai_cli.core import squash
from git_cai_cli.core.gitutils import (
    append_to_caiignore,
    changed_files_range,
    collect_staged_file_contents,
    commit_log_range,
    detect_base_branch,
    get_commit_diff,
    get_last_commit_diff,
    git_diff_excluding,
    merge_base,
    paths_from_diff,
    staged_file_names,
)
from git_cai_cli.core.secrets import scan_for_secrets

CONFIG = {
    "default": "ollama",
    "ollama": {"model": "m"},
    "language": "en",
    "style": "none",
}


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(message: str, path: str = "f.txt") -> None:
    with Path(path).open("a", encoding="utf-8") as f:
        f.write(message + "\n")
    _git("add", path)
    _git("commit", "-m", message)


def _write(path: str, text: str = "x\n") -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text, encoding="utf-8")


def _subjects(rev: str = "HEAD") -> list[str]:
    return _git("log", "--pretty=%s", rev).splitlines()


@pytest.fixture(name="repo")
def _repo(tmp_path, monkeypatch) -> Path:
    """An empty repo on `main`, isolated from the developer's git config."""
    config = tmp_path / "gitconfig"
    config.write_text(
        "[user]\nname = Test\nemail = test@example.com\n[init]\ndefaultBranch = main\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    _git("init")
    return repo


@pytest.fixture(name="editor")
def _editor(tmp_path, monkeypatch):
    """Install a shell script as the git editor; `$1` is the message file."""

    def install(body: str, name: str = "test-editor") -> None:
        script = tmp_path / name
        script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        script.chmod(0o755)
        monkeypatch.setenv("GIT_EDITOR", str(script))

    return install


@pytest.fixture(name="run_squash")
def _run_squash():
    """Run squash with a mocked LLM and return its exit code."""

    def run(arg: str | None = None) -> int:
        with (
            patch.object(squash, "load_config", return_value=dict(CONFIG)),
            patch.object(
                squash.CommitMessageGenerator, "send", return_value="Squashed"
            ),
        ):
            try:
                squash.squash_branch(squash_arg=arg)
            except SystemExit as exc:
                return int(exc.code or 0)
        return 0

    return run


# ---- .caiignore ----


def test_caiignore_follows_gitignore_rules_in_the_diff(repo):
    ignored = ["package-lock.json", "web/package-lock.json", "web/secret/k.txt"]
    ignored += ["conf/drop.env", "anchored.txt"]
    kept = ["conf/keep.env", "sub/anchored.txt", "src/app.py"]
    for path in ignored + kept:
        _write(path)
    _write(
        ".caiignore", "package-lock.json\nsecret/\n*.env\n!keep.env\n/anchored.txt\n"
    )
    _git("add", "-A")

    sent = paths_from_diff(git_diff_excluding(repo))

    assert sorted(sent) == sorted([".caiignore", *kept])


def test_caiignore_hides_the_deletion_of_an_ignored_file(repo):
    _write("web/secret.env", "hidden\n")
    _write("app.py")
    _write(".caiignore", "*.env\n")
    _git("add", "-A")
    _git("commit", "-m", "base")
    _git("rm", "web/secret.env")
    _write("app.py", "changed\n")
    _git("add", "-A")

    assert paths_from_diff(git_diff_excluding(repo)) == ["app.py"]


def test_caiignore_applies_to_amend_and_explain(repo):
    _commit("base")
    _write(".caiignore", "*.lock\n")
    _write("web/app.lock", "hidden\n")
    _write("app.py")
    _git("add", "-A")
    _git("commit", "-m", "change")
    _git("tag", "-a", "v1", "-m", "tag message")

    for diff in (
        get_last_commit_diff(repo),
        get_commit_diff(repo, "HEAD"),
        get_commit_diff(repo, "v1"),
    ):
        assert paths_from_diff(diff) == [".caiignore", "app.py"]
        assert "hidden" not in diff


@pytest.mark.parametrize("path", ["config.py", "pages/[id].tsx", "#notes.txt"])
def test_remembered_false_alarm_ignores_exactly_that_file(repo, path):
    _write(path)
    _write("deeper/config.py")
    _write("pages/i.tsx")
    append_to_caiignore(repo, path)
    append_to_caiignore(repo, path)
    _git("add", "-A")

    sent = paths_from_diff(git_diff_excluding(repo))

    assert path not in sent
    assert {"deeper/config.py", "pages/i.tsx"} <= set(sent)
    assert len((repo / ".caiignore").read_text(encoding="utf-8").splitlines()) == 1


def test_amend_of_the_first_commit_fails_cleanly_with_caiignore(repo):
    _write(".caiignore", "*.lock\n")
    _commit("base", ".caiignore")

    assert get_last_commit_diff(repo) == ""


# ---- file names and the user's diff settings ----


def test_non_ascii_file_names_are_understood_everywhere(repo):
    _commit("base")
    _write("docs/Übersicht.txt", "AKIAZ2Q7K9PLMN3WX1VD\n")
    _write("a.py")
    _git("add", "-A")
    names = ["a.py", "docs/Übersicht.txt"]

    diff = git_diff_excluding(repo)

    assert paths_from_diff(diff) == names
    assert staged_file_names(repo) == names
    assert "--- File: docs/Übersicht.txt ---" in collect_staged_file_contents(repo)
    assert [f.path for f in scan_for_secrets(diff)] == ["docs/Übersicht.txt"]
    _git("commit", "-m", "add")
    assert changed_files_range("HEAD~1..HEAD").splitlines() == names


@pytest.mark.parametrize(
    "key,value",
    [
        ("diff.mnemonicPrefix", "true"),
        ("diff.noprefix", "true"),
        ("diff.external", "echo EXTERNAL"),
        ("color.ui", "always"),
        ("diff.relative", "true"),
    ],
)
def test_diff_is_independent_of_user_diff_settings(repo, monkeypatch, key, value):
    _commit("base")
    _write("sub/a.py")
    _write("b.py")
    _write("sub/c.lock")
    _write(".caiignore", "/sub/*.lock\n")
    _git("add", "-A")
    _git("config", key, value)
    monkeypatch.chdir(repo / "sub")
    expected = [".caiignore", "b.py", "sub/a.py"]

    assert paths_from_diff(git_diff_excluding(repo)) == expected
    _git("commit", "-m", "change")
    assert paths_from_diff(get_last_commit_diff(repo)) == expected
    assert paths_from_diff(get_commit_diff(repo, "HEAD")) == expected


# ---- base branch ----


@pytest.fixture(name="clone")
def _clone(repo, tmp_path, monkeypatch) -> Path:
    """A clone of `repo`, which has four commits on `main`."""
    for i in range(1, 5):
        _commit(f"main{i}")
    clone = tmp_path / "clone"
    _git("clone", str(repo), str(clone))
    monkeypatch.chdir(clone)
    return clone


def test_squash_without_remote_stops_at_local_main(repo, editor, run_squash):
    for i in range(1, 5):
        _commit(f"main{i}")
    _git("checkout", "-b", "feature/x")
    _commit("feat1")
    _commit("feat2")
    editor('echo edited >> "$1"')

    assert run_squash() == 0
    assert len(_subjects()) == 5
    assert _subjects()[1:] == ["main4", "main3", "main2", "main1"]


def test_squash_stops_at_merge_base_when_there_is_no_fork_point(
    clone, editor, run_squash
):
    _git("checkout", "-b", "hotfix/y", "HEAD~1")
    _commit("hot1")
    _commit("hot2")
    editor('echo edited >> "$1"')

    assert run_squash() == 0
    assert _subjects()[1:] == ["main3", "main2", "main1"]


def test_squash_refuses_to_guess_without_a_base_branch(repo, run_squash, caplog):
    _git("checkout", "-b", "trunk")
    _commit("one")
    _commit("two")

    assert run_squash() == 1
    assert _subjects() == ["two", "one"]
    assert "git cai -s N" in caplog.text


def test_squash_by_number_works_without_a_base_branch(repo, editor, run_squash):
    _git("checkout", "-b", "trunk")
    for name in ("one", "two", "three"):
        _commit(name)
    editor('echo edited >> "$1"')

    assert run_squash("2") == 0
    assert len(_subjects()) == 2


def test_squash_on_the_base_branch_needs_a_number(four_commits, run_squash, caplog):
    assert run_squash() == 1
    assert len(_subjects()) == 4
    assert "You are on the base branch 'main'" in caplog.text


def test_pr_base_is_the_remote_branch_not_a_stale_local_one(clone, repo, monkeypatch):
    monkeypatch.chdir(repo)
    _commit("by others")
    monkeypatch.chdir(clone)
    _git("fetch")
    _git("checkout", "-b", "feature/z", "origin/main")
    _commit("mine")

    assert commit_log_range(f"{merge_base(detect_base_branch())}..HEAD") == "mine"

    # Same without origin/HEAD, and without any local main.
    _git("remote", "set-head", "origin", "--delete")
    _git("branch", "-D", "main")
    assert detect_base_branch() == "origin/main"


# ---- squash must not lose commits ----


@pytest.fixture(name="four_commits")
def _four_commits(repo) -> Path:
    for i in range(1, 5):
        _commit(f"c{i}")
    return repo


def test_squash_restores_the_branch_when_the_commit_is_rejected(
    four_commits, editor, run_squash, caplog
):
    hook = four_commits / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    editor('echo edited >> "$1"')
    head = _git("rev-parse", "HEAD")

    assert run_squash("2") == 1
    assert _git("rev-parse", "HEAD") == head
    assert _git("status", "--porcelain") == ""
    assert "restored" in caplog.text


def test_squash_is_cancelled_by_an_empty_message(four_commits, editor, run_squash):
    editor(': > "$1"')
    head = _git("rev-parse", "HEAD")

    assert run_squash("2") == 1
    assert _git("rev-parse", "HEAD") == head


def test_squash_waits_for_gui_editors(four_commits, editor, run_squash):
    """`code` returns at once without --wait, which looked like a cancel."""
    editor('[ "$1" = --wait ] && echo edited >> "$2"', name="code")

    assert run_squash("2") == 0
    assert len(_subjects()) == 3


def test_cancelled_staged_commit_does_not_suggest_a_reset(
    four_commits, editor, run_squash, caplog
):
    _write("f.txt", "staged\n")
    _git("add", "f.txt")
    editor("exit 1")

    assert run_squash("2") == 1
    assert len(_subjects()) == 4
    assert _git("diff", "--cached", "--name-only") == "f.txt"
    assert "git reset" not in caplog.text


def test_cancelled_squash_after_staged_commit_explains_the_rollback(
    four_commits, tmp_path, editor, run_squash, caplog
):
    _write("f.txt", "staged\n")
    _git("add", "f.txt")
    # Accept the first message (staged changes), cancel the second (squash).
    seen = tmp_path / "seen"
    editor(f'[ -e "{seen}" ] && exit 1; touch "{seen}"; echo accepted > "$1"')

    assert run_squash("2") == 1
    assert _subjects()[0] == "accepted"
    assert "git reset HEAD~1 --soft" in caplog.text


# ---- exit code ----


@pytest.mark.parametrize("body,code", [("exit 1", 1), ('echo ok > "$1"', 0)])
def test_commit_mode_reports_an_aborted_commit(repo, editor, monkeypatch, body, code):
    from git_cai_cli import main

    _commit("base")
    _write("f.txt", "changed\n")
    _git("add", "f.txt")
    editor(body)
    monkeypatch.setattr("sys.argv", ["git-cai"])

    with (
        patch("git_cai_cli.core.config.load_config", return_value=dict(CONFIG)),
        patch(
            "git_cai_cli.core.llm.CommitMessageGenerator.send", return_value="message"
        ),
        pytest.raises(typer.Exit) as exc,
    ):
        main.run(
            mode=Mode.COMMIT,
            enable_debug=False,
            list_arg=None,
            stage_tracked=False,
            crazy=False,
        )

    assert exc.value.exit_code == code
