"""
Squash all commits in the current branch into a single commit with an LLM-generated message.
"""

import logging
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import NoReturn

import typer
from git_cai_cli.core.config import (
    apply_provider_overrides,
    load_config,
    load_token,
    provider_requires_token,
)
from git_cai_cli.core.gitutils import (
    _has_upstream,
    _normalize_editor,
    append_branch,
    append_signoff,
    apply_diff_limit,
    changed_files_range,
    commit_with_edit_template,
    detect_base_branch,
    find_git_root,
    get_current_branch,
    get_git_editor,
    git_diff_excluding,
    repo_name_from_root,
    sha256_of_file,
)
from git_cai_cli.core.llm import CommitMessageGenerator
from git_cai_cli.core.secrets import SecretLeakError, format_findings
from git_cai_cli.core.spinner import Spinner
from git_cai_cli.core.validate import _validate_llm_call

log = logging.getLogger(__name__)


def _get_branch_base() -> str:
    """Return the commit where the branch diverged from its base branch.

    Raises ValueError if it cannot be determined. There is no fallback on
    purpose: a base that is too old squashes commits of other branches.
    """
    base_branch = detect_base_branch()
    if base_branch == get_current_branch():
        raise ValueError(f"You are on the base branch '{base_branch}' itself.")
    log.info("Using base branch: %s", base_branch)

    # --fork-point also copes with a rewritten base branch, but it relies on
    # the reflog and finds nothing if the branch started at an older commit.
    for option in (["--fork-point"], []):
        try:
            return subprocess.check_output(
                ["git", "merge-base", *option, base_branch, "HEAD"], text=True
            ).strip()
        except subprocess.CalledProcessError as e:
            log.debug("No merge base with options %s: %r", option, e)

    raise ValueError(f"This branch has no commit in common with '{base_branch}'.")


def _count_commits_on_branch(merge_base: str) -> int:
    """Count how many commits exist between the merge base and HEAD."""
    output = subprocess.check_output(
        ["git", "rev-list", "--count", f"{merge_base}..HEAD"], text=True
    ).strip()
    return int(output)


def _count_total_commits() -> int:
    """Count the total number of commits in the repository."""
    output = subprocess.check_output(
        ["git", "rev-list", "--count", "HEAD"], text=True
    ).strip()
    return int(output)


def _is_shallow_clone() -> bool:
    """Return True if the current repo is a shallow clone.

    Squash relies on traversing branch history (``HEAD~N``,
    ``merge-base``); a shallow clone may lack the commits required and
    git emits cryptic ``unknown revision`` errors. We pre-flight this
    check so the user gets a clear message.
    """
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--is-shallow-repository"], text=True
        ).strip()
    except subprocess.CalledProcessError:
        return False
    return out == "true"


def _resolve_squash_target(squash_arg: str) -> str:
    """
    Resolve the squash target from a user-provided argument.

    The argument can be:
    - A number: squash the last N commits (returns the parent of the Nth commit)
    - A commit hash: squash up to and including that commit (returns its parent)

    Returns the commit hash to reset to.
    """
    # Try as a number first
    try:
        count = int(squash_arg)
        if count < 1:
            log.error("Commit count must be a positive number.")
            sys.exit(1)

        total_commits = _count_total_commits()
        if count > total_commits:
            log.error(
                "Cannot squash %d commits — the repository only has %d commits in total.",
                count,
                total_commits,
            )
            sys.exit(1)

        try:
            branch_commits = _count_commits_on_branch(_get_branch_base())
        except ValueError as e:
            log.debug("Not checking the number of commits on the branch: %s", e)
            branch_commits = count

        if count > branch_commits:
            log.warning(
                "You requested to squash %d commits, but this branch only has %d commits "
                "since it diverged from the base branch.",
                count,
                branch_commits,
            )
            if not typer.confirm("Continue anyway?", default=None):
                log.info("Squash cancelled.")
                sys.exit(0)

        # HEAD~N is the parent of the Nth-to-last commit
        target = subprocess.check_output(
            ["git", "rev-parse", f"HEAD~{count}"], text=True
        ).strip()
        return target

    except ValueError:
        pass

    # Treat as a commit hash
    try:
        full_hash = subprocess.check_output(
            ["git", "rev-parse", "--verify", squash_arg], text=True
        ).strip()
    except subprocess.CalledProcessError:
        log.error("Invalid commit reference: %s", squash_arg)
        sys.exit(1)

    # Verify the commit is in the current branch history
    rc = subprocess.run(
        ["git", "merge-base", "--is-ancestor", full_hash, "HEAD"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    ).returncode
    if rc != 0:
        log.error("Commit %s is not in the current branch history.", squash_arg)
        sys.exit(1)

    # Return the commit itself as the reset target (squash up to and including it,
    # so we reset to its parent)
    try:
        parent = subprocess.check_output(
            ["git", "rev-parse", f"{full_hash}~1"], text=True
        ).strip()
        return parent
    except subprocess.CalledProcessError:
        log.error("Commit %s is the root commit — cannot squash past it.", squash_arg)
        sys.exit(1)


def _has_commits() -> bool:
    """
    Check if the current Git repository has any commits.
    """
    return (
        subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode
        == 0
    )


def _edit_message(message: str) -> str | None:
    """Let the user edit ``message``; None means the squash is cancelled."""
    with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8") as tf:
        tf.write(message)
        tf.flush()
        tf_name = Path(tf.name)

    try:
        original_hash = sha256_of_file(tf_name)

        editor = get_git_editor()
        argv = _normalize_editor(editor)
        if not shutil.which(argv[0]):
            log.error(
                "Editor %r not found in PATH; please set GIT_EDITOR properly.",
                editor,
            )
            return None

        if subprocess.run(argv + [str(tf_name)], check=False).returncode != 0:
            log.info("Editor exited non-zero — squash cancelled.")
            return None

        if sha256_of_file(tf_name) == original_hash:
            log.info("Squash cancelled (user did not save message).")
            return None

        edited = tf_name.read_text(encoding="utf-8").strip()
        if not edited:
            log.info("Squash cancelled (empty message).")
            return None
        return edited
    finally:
        tf_name.unlink(missing_ok=True)


def _exit_without_squash(staged_were_committed: bool) -> NoReturn:
    """Exit with an error code, so `git cai -s && git push` stops here."""
    if staged_were_committed:
        log.warning(
            "Your staged changes were already committed before the squash step "
            "ran. To roll that commit back into the staging area without losing "
            "any work, run:\n\n"
            "    git reset HEAD~1 --soft\n"
        )
    sys.exit(1)


def squash_branch(
    provider_override: str | None = None,
    model_override: str | None = None,
    temperature_override: float | None = None,
    time_flag: bool = False,
    squash_arg: str | None = None,
    context: str | None = None,
    sql_override: bool | None = None,
    signoff: bool | None = None,
    branch_trailer: bool | None = None,
    allow_secrets: bool = False,
    subscription_override: bool | None = None,
) -> None:
    """
    Squash commits in the current branch into a single commit with an LLM-generated message.

    Args:
        squash_arg: Optional. A number (squash last N commits) or a commit hash
                    (squash up to and including that commit). If None, squash all
                    commits since the branch diverged.
        subscription_override: Optional. Subscription (True) or API (False).
        context: Optional. Extra context for the LLM (e.g. ticket number, reason for change).
    """
    repo_root = find_git_root()
    if not repo_root:
        log.error("Not inside a Git repository.")
        return

    if _is_shallow_clone():
        log.error(
            "This repository is a shallow clone. Squash needs full branch "
            "history (HEAD~N and merge-base). Run "
            "`git fetch --unshallow` (or `git fetch --depth=<N>`) to fetch "
            "the missing commits, then retry."
        )
        return

    staged = subprocess.check_output(
        ["git", "diff", "--cached", "--name-only"], text=True
    ).strip()
    unstaged = subprocess.check_output(
        ["git", "diff", "--name-only"], text=True
    ).strip()

    config = load_config()

    # Apply provider/model/temperature/subscription overrides
    apply_provider_overrides(
        config,
        provider_override,
        model_override,
        temperature_override,
        subscription_override,
    )

    # `--sql true|false` honored in squash mode too: stats writing
    # must behave consistently across `git cai`, `git cai -s`, and
    # `git cai -r`.
    from git_cai_cli.core.config import apply_cli_overrides

    apply_cli_overrides(config, sql_override=sql_override)

    apply_signoff = signoff if signoff is not None else config.get("signoff", False)
    apply_branch = (
        branch_trailer
        if branch_trailer is not None
        else config.get("branch_trailer", False)
    )

    from git_cai_cli.core import stats as stats_module

    stats_module.log_state(config)

    provider = config["default"]
    token = load_token(config=config)

    if provider_requires_token(config, provider) and not token:
        log.error(
            "Missing %s token in %s/.config/cai/tokens.yml",  # nosemgrep
            provider,
            Path.home(),
        )
        sys.exit(1)
    generator = CommitMessageGenerator(token, config, provider)
    generator.repo = repo_name_from_root(repo_root)
    generator.allow_secrets = allow_secrets

    measure = time_flag or config.get("measure_time", False)

    try:
        # 1) Working tree handling
        if staged:
            log.info(
                "Staged changes detected — committing them first before squashing..."
            )
            diff = git_diff_excluding(repo_root)

            if not diff.strip():
                log.error("Staged changes detected, but diff is empty. Aborting.")
                return

            diff = apply_diff_limit(diff, config)

            start = time.perf_counter() if measure else None

            generator.kind = "commit"
            content, system_prompt = generator.build_commit_request(diff)
            try:
                with Spinner("Generating commit message for staged changes"):
                    msg = _validate_llm_call(
                        generator.send,
                        content,
                        system_prompt,
                        token=token,
                        requires_token=provider_requires_token(config, provider),
                    )
            except SecretLeakError as leak:
                log.error("%s", format_findings(leak.findings))
                log.error("Aborting squash. Re-run with --allow-secrets to override.")
                sys.exit(1)
            except ValueError as e:
                log.error("%s", e)
                sys.exit(1)

            if start is not None:
                elapsed = time.perf_counter() - start
                log.info("Commit message generated in %.2fs", elapsed)
                generator.record_elapsed(int(elapsed * 1000))

            if apply_branch:
                msg = append_branch(msg)
            if apply_signoff:
                try:
                    msg = append_signoff(msg)
                except RuntimeError as e:
                    log.error("%s", e)
                    sys.exit(1)

            if commit_with_edit_template(msg) != 0:
                log.warning("Squash cancelled. Your changes are still staged.")
                sys.exit(1)

        else:
            if unstaged:
                log.error(
                    "Unstaged changes present. Please stage or discard them before squashing."
                )
                return
            log.info("Working tree clean — proceeding to squash history.")

        # 2) Determine squash target
        if not _has_commits():
            log.info("Repository has no commits — nothing to squash.")
            return

        if squash_arg:
            merge_base = _resolve_squash_target(squash_arg)
        else:
            try:
                merge_base = _get_branch_base()
            except ValueError as e:
                log.error(
                    "%s Pass the number of commits to squash instead: git cai -s N", e
                )
                sys.exit(1)

        # 3) Summarize commit history
        commit_log = subprocess.check_output(
            [
                "git",
                "--no-pager",
                "log",
                f"{merge_base}..HEAD",
                "--pretty=format:%B",
            ],
            text=True,
        ).strip()

        if not commit_log:
            log.info("Nothing to squash — no commits since %s.", merge_base[:10])
            return

        commit_log = apply_diff_limit(commit_log, config)

        log.info("Summarizing commit history using LLM...")

        # File counts across the squashed range, so a mixed code+docs squash is
        # classified by the functional change rather than as docs.
        changed = changed_files_range(f"{merge_base}..HEAD")
        generator.set_changed_files(changed.splitlines())

        start = time.perf_counter() if measure else None

        generator.kind = "squash"
        content, system_prompt = generator.build_squash_request(
            commit_log, context=context
        )
        try:
            with Spinner("Summarizing commit history"):
                summary_message = _validate_llm_call(
                    generator.send,
                    content,
                    system_prompt,
                    token=token,
                    requires_token=provider_requires_token(config, provider),
                )
        except SecretLeakError as leak:
            log.error("%s", format_findings(leak.findings))
            log.error("Aborting squash. Re-run with --allow-secrets to override.")
            sys.exit(1)
        except ValueError as e:
            log.error("%s", e)
            sys.exit(1)

        if start is not None:
            elapsed = time.perf_counter() - start
            log.info("Squash summary generated in %.2fs", elapsed)
            generator.record_elapsed(int(elapsed * 1000))

        # 4) Let user edit the summary without making a commit yet.
        # The trailer is added before the editor opens — same as commit mode,
        # so the user sees (and can drop) it instead of it appearing only
        # after the squash commit was already written.
        if apply_branch:
            summary_message = append_branch(summary_message)
        if apply_signoff:
            try:
                summary_message = append_signoff(summary_message)
            except RuntimeError as e:
                log.error("%s", e)
                sys.exit(1)

        log.info(
            "Opening editor for final squash commit message. Save = continue, exit w/o save = cancel."
        )

        final_message = _edit_message(summary_message)
        if final_message is None:
            _exit_without_squash(bool(staged))

        # 5) Perform squash
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        subprocess.run(["git", "reset", "--soft", merge_base], check=True)
        try:
            subprocess.run(["git", "commit", "-m", final_message], check=True)
        except (subprocess.CalledProcessError, KeyboardInterrupt):
            # A hook or signing failed, or the user interrupted it. Without this
            # the original commits would only be left in the reflog.
            subprocess.run(["git", "reset", "--soft", head], check=True)
            log.error("The squash commit failed. The branch was restored.")
            _exit_without_squash(bool(staged))

        log.info("🎉 Branch successfully squashed into one commit. ✅")

        if _has_upstream():
            log.warning(
                "Your branch has a remote upstream.\n"
                "Since squashing rewrites commit history, your next push will require:\n\n"
                "    git push --force-with-lease\n\n"
                "This is a safe force-push that prevents overwriting others' commits.\n\n"
            )
            if typer.confirm("Shall I execute it for you now?", default=None):
                push_result = subprocess.run(
                    ["git", "push", "--force-with-lease"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if push_result.returncode == 0:
                    log.info("✅ Successfully pushed the squashed branch to remote.")
                else:
                    log.debug("git push failed:\n%s", push_result.stderr.strip())
                    log.error(
                        "❌ Push failed. The remote branch may have been merged and "
                        "deleted.\nCheck whether the remote branch still exists "
                        "(e.g. `git branch -r`), then push manually if needed."
                    )
        else:
            log.info(
                "No upstream branch detected. Normal `git push` will work as expected."
            )

    finally:
        generator.close()
