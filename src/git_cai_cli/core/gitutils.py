"""
Check git repo and run git diff
"""

import hashlib
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable, Sequence

if TYPE_CHECKING:
    from pathspec import GitIgnoreSpec

log = logging.getLogger(__name__)


# Terminal editors block by default; GUI editors need an explicit flag to
# stop them returning immediately and leaving git-cai with an empty message.
TERMINAL_EDITORS = {
    "vi",
    "vim",
    "nano",
    "nvim",
}

EDITOR_BLOCK_FLAGS = {
    "code": "--wait",
    "code-insiders": "--wait",
    "subl": "--wait",
    "sublime_text": "--wait",
    "atom": "--wait",
    "pycharm": "--wait",
    "pycharm64": "--wait",
    "kate": "--block",
}

# The output is parsed and sent to the LLM, so it must not depend on the user's
# diff settings (external tools, colors, prefixes), and file names must not be
# quoted: by default git writes "\303\234.txt" for "Ü.txt".
_GIT = ["git", "-c", "core.quotePath=false", "-c", "diff.relative=false"]
_PATCH_FLAGS = ["--no-ext-diff", "--no-color", "--src-prefix=a/", "--dst-prefix=b/"]


def commit_direct(commit_message: str, *, amend: bool = False) -> int:
    """
    Commit directly using -m without opening an editor.
    """
    cmd = ["git", "commit"]
    if amend:
        cmd.append("--amend")
    cmd.extend(["-m", commit_message])
    try:
        subprocess.run(cmd, check=True, text=True)
        return 0
    except subprocess.CalledProcessError as e:
        log.error("git commit failed with exit code %d", e.returncode)
        return e.returncode or 1


def get_last_commit_diff(
    repo_root: Path,
    run_cmd: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str:
    """Get the diff of the most recent commit, honoring `.caiignore`."""
    diff = ["diff", "HEAD~1..HEAD"]
    try:
        excludes = _ignored_pathspecs(repo_root, diff, run_cmd)
        return run_cmd(
            [*_GIT, *diff, *_PATCH_FLAGS, "--", ":/", *excludes],
            capture_output=True,
            text=True,
            check=True,
            cwd=repo_root,
        ).stdout
    except subprocess.CalledProcessError as exc:
        log.error("Failed to get last commit diff: %s", (exc.stderr or "").strip())
        return ""


def get_last_commit_message(
    repo_root: Path,
    run_cmd: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str:
    """Get the full message (subject + body + trailers) of the most recent commit."""
    result = run_cmd(
        ["git", "log", "-1", "--pretty=%B"],
        capture_output=True,
        text=True,
        check=False,
        cwd=repo_root,
    )
    if result.returncode != 0:
        log.debug("Failed to get last commit message: %s", result.stderr.strip())
        return ""
    return result.stdout.strip()


def merge_base(base_branch: str) -> str:
    """Return the merge-base between ``base_branch`` and HEAD."""
    return subprocess.check_output(
        ["git", "merge-base", base_branch, "HEAD"], text=True
    ).strip()


def commit_log_range(rev_range: str) -> str:
    """Return the concatenated commit messages (%B) for a git rev range."""
    return subprocess.check_output(
        ["git", "--no-pager", "log", rev_range, "--pretty=format:%B"],
        text=True,
    ).strip()


def changed_files_range(rev_range: str) -> str:
    """Return the newline-joined list of files changed over a git rev range."""
    return subprocess.check_output(
        [*_GIT, "diff", "--name-only", rev_range], text=True
    ).strip()


def last_git_tag() -> str | None:
    """Return the most recent tag reachable from HEAD, or None if there is none."""
    try:
        out = subprocess.check_output(
            ["git", "describe", "--tags", "--abbrev=0"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except subprocess.CalledProcessError:
        return None
    return out or None


def get_commit_diff(repo_root: Path, rev: str) -> str:
    """Return the patch for a single commit-ish, honoring `.caiignore`.

    The commit header is left out, and so is the message of an annotated tag:
    ``^{commit}`` resolves the tag to its commit.
    """
    show = ["show", "--format=", f"{rev}^{{commit}}"]
    excludes = _ignored_pathspecs(repo_root, show)
    return subprocess.check_output(
        [*_GIT, *show, "--patch", *_PATCH_FLAGS, "--", ":/", *excludes],
        text=True,
        cwd=repo_root,
    ).strip()


def staged_file_names(repo_root: Path) -> list[str]:
    """Return the list of staged (cached) file paths."""
    out = subprocess.check_output(
        [*_GIT, "diff", "--cached", "--name-only"],
        text=True,
        cwd=repo_root,
    )
    return [line for line in out.splitlines() if line.strip()]


_DIFF_GIT_RE = re.compile(r"^diff --git a/.+ b/(.+)$")


def paths_from_diff(diff: str) -> list[str]:
    """Extract the changed file paths from a unified ``git diff``.

    Reads the ``diff --git a/<path> b/<path>`` headers, which are unambiguous
    (unlike ``+++``/``---`` lines that can appear inside full-file dumps).
    """
    paths: list[str] = []
    for line in diff.splitlines():
        match = _DIFF_GIT_RE.match(line)
        if match:
            paths.append(match.group(1).strip())
    return paths


def _is_doc_path(path: str) -> bool:
    """A doc file is a ``*.md`` file or anything under a ``docs/`` directory."""
    p = path.strip().lower()
    return p.endswith(".md") or p.startswith("docs/") or "/docs/" in p


def classify_changed_paths(paths: Sequence[str]) -> tuple[int, int]:
    """Return ``(non_doc_count, doc_count)`` for the given changed paths."""
    non_doc = doc = 0
    for path in paths:
        if not path or not path.strip():
            continue
        if _is_doc_path(path):
            doc += 1
        else:
            non_doc += 1
    return non_doc, doc


def _editor_executable(argv: list[str]) -> str:
    """
    Extract the executable name from an argv list.
    """
    exe = os.path.basename(argv[0])
    return os.path.splitext(exe)[0]


def find_git_root(
    run_cmd: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> Path | None:
    """Returns the root directory of the current Git repository, or None if not in a Git repo."""
    try:
        result = run_cmd(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
        )
        return Path(result.stdout.strip())
    except subprocess.CalledProcessError:
        return None


def get_git_identity(
    run_cmd: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> tuple[str, str]:
    """Return the configured git ``user.name`` and ``user.email``.

    Raises ``RuntimeError`` if either is missing or empty — the caller
    surfaces a friendly message instead of producing a malformed
    ``Signed-off-by:`` trailer.
    """

    def _query(key: str) -> str:
        try:
            result = run_cmd(
                ["git", "config", "--get", key],
                capture_output=True,
                text=True,
                check=False,
            )
        except (FileNotFoundError, OSError) as exc:
            raise RuntimeError("Git is not available on PATH.") from exc
        return (result.stdout or "").strip()

    name = _query("user.name")
    email = _query("user.email")
    if not name or not email:
        raise RuntimeError("--signoff requires git user.name and user.email to be set.")
    return name, email


_TRAILER_LINE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]*:\s")


def append_signoff(message: str, identity: tuple[str, str] | None = None) -> str:
    """Append a ``Signed-off-by:`` trailer to ``message``.

    Idempotent: if the exact trailer for the active git identity is
    already present, the message is returned unchanged. When the
    message already ends in a trailer block (any ``Key: value`` line
    such as ``Co-authored-by:`` or another ``Signed-off-by:``), the new
    one is appended directly to that block; otherwise a blank-line
    separator is inserted between body and trailer.

    No trailing newline is appended: the editor flow uses a hash check
    to decide whether the user saved the message, and vim's default of
    adding a final newline on write is what tells us the user accepted.
    Pre-adding ``\\n`` here would defeat that signal.
    """
    name, email = identity if identity is not None else get_git_identity()
    return _append_trailer(message, f"Signed-off-by: {name} <{email}>")


def append_branch(message: str, branch: str | None = None) -> str:
    """Append a ``Branch: <name>`` trailer for the current branch.

    Runs before ``append_signoff`` so the sign-off stays the last line.
    A detached HEAD has no branch name, so the message is returned as is.
    """
    branch = branch if branch is not None else get_current_branch()
    if not branch:
        return message
    return _append_trailer(message, f"Branch: {branch}")


def _append_trailer(message: str, trailer: str) -> str:
    """Append ``trailer`` to ``message`` (idempotent); see ``append_signoff``."""
    if trailer in message:
        return message

    stripped = message.rstrip()
    if not stripped:
        return trailer

    # Only join an existing trailer block directly: a block is the final
    # paragraph and must consist solely of ``Key: value`` lines. A message
    # with a single paragraph never qualifies — a lone conventional subject
    # ("feat: add x") looks like a trailer line, and gluing the trailer to
    # it makes git stop recognizing the trailer at all.
    paragraphs = stripped.split("\n\n")
    if len(paragraphs) > 1 and all(
        _TRAILER_LINE_RE.match(line) for line in paragraphs[-1].splitlines()
    ):
        return f"{stripped}\n{trailer}"

    return f"{stripped}\n\n{trailer}"


def repo_name_from_root(repo_root: Path | None) -> str | None:
    """Return the basename of a git root path, or None if unset/empty."""
    if repo_root is None:
        return None
    name = repo_root.name
    return name or None


def _load_caiignore(repo_root: Path) -> "GitIgnoreSpec | None":
    """Parse `.caiignore` from the repo root; None if there is nothing to ignore."""
    ignore_file = repo_root / ".caiignore"
    if not ignore_file.exists():
        return None

    with open(ignore_file, "r", encoding="utf-8") as f:
        patterns = [
            line.strip()
            for line in f
            if line.strip() and not line.strip().startswith("#")
        ]

    if not patterns:
        log.info("%s is empty. No files excluded.", ignore_file)
        return None

    import pathspec

    return pathspec.GitIgnoreSpec.from_lines(patterns)


def append_to_caiignore(repo_root: Path, path: str) -> Path:
    """Append ``path`` to ``<repo>/.caiignore`` if not already present.

    The line matches exactly this file: a name without a slash would match in
    every directory, and names such as ``[id].tsx`` contain pattern characters.
    Idempotent; creates the file if missing. Returns the ignore-file path.
    """
    pattern = re.sub(r"([\\*?\[\]!#])", r"\\\1", path)
    if "/" not in pattern:
        pattern = f"/{pattern}"

    ignore_file = repo_root / ".caiignore"
    lines: list[str] = []
    if ignore_file.exists():
        lines = ignore_file.read_text(encoding="utf-8").splitlines()

    if pattern in (line.strip() for line in lines):
        return ignore_file

    lines.append(pattern)
    ignore_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log.info("Added %s to %s", path, ignore_file)
    return ignore_file


def _ignored_root(path: str, spec: "GitIgnoreSpec") -> str | None:
    """Return the topmost part of ``path`` that ``spec`` matches, if any.

    That is a parent directory (``vendor/``) or the file itself. Checking the
    parents first is what git does: a file below an ignored directory cannot be
    included again with ``!``.
    """
    # All parents except ".", topmost first.
    parents = [f"{parent}/" for parent in PurePosixPath(path).parents][-2::-1]
    return next((part for part in [*parents, path] if spec.match_file(part)), None)


def _ignored_pathspecs(
    repo_root: Path,
    git_args: Sequence[str],
    run_cmd: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> list[str]:
    """Return pathspecs that exclude what `.caiignore` matches from a diff.

    Git's own pathspecs are not gitignore patterns (``foo`` matches at the root
    only, ``!foo`` means nothing), so the changed files are matched here and
    handed to git as literal paths. ``git_args`` is the ``diff`` or ``show``
    command. Raises CalledProcessError if git fails.
    """
    spec = _load_caiignore(repo_root)
    if spec is None:
        return []

    # --no-renames lists the old name of a renamed file too.
    list_names = [*git_args, "--name-only", "--no-renames", "-z", "--", ":/"]
    result = run_cmd(
        [*_GIT, "-C", str(repo_root), *list_names],
        capture_output=True,
        text=True,
        check=True,
    )
    roots = {_ignored_root(name, spec) for name in result.stdout.split("\0")}
    return [f":(top,exclude,literal){root}" for root in sorted(filter(None, roots))]


def git_diff_excluding(
    repo_root: Path,
    run_cmd: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    exit_func: Callable[[int], None] = sys.exit,
    files: Sequence[str] | None = None,
) -> str:
    """Run `git diff --cached` honoring `.caiignore` and an optional file whitelist."""
    # `:/` is the repo root, so running from a subdirectory still sees every
    # staged file (the commit includes them all). `files` stay relative to the
    # user's cwd, as typed.
    diff = ["diff", "--cached"]
    output = ""
    try:
        excludes = _ignored_pathspecs(repo_root, diff, run_cmd)
        output = run_cmd(
            [*_GIT, *diff, *_PATCH_FLAGS, "--", *(files or [":/"]), *excludes],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except subprocess.CalledProcessError as exc:
        log.error("git diff failed: %s", (exc.stderr or "").strip())
        exit_func(1)
    return output


# Where an independently trimmable part of an LLM payload starts: one file's
# diff, or a block appended after the diff. A stray match inside file content
# only creates one more part, which is harmless.
_PAYLOAD_PART_RE = re.compile(
    r"^(?=diff --git "
    r"|--- (?:Full file contents|Additional context from the author) ---)",
    re.MULTILINE,
)


def shorten_diff(diff: str, max_bytes: int) -> str:
    """Cut ``diff`` to about ``max_bytes`` UTF-8 bytes, largest parts first.

    Parts below their fair share stay whole and the others split what is left,
    so every file keeps its header and the start of its changes. Text without
    file headers (a commit log) is one part, which makes this a plain tail cut.
    Each cut adds a short marker, so the result can slightly exceed the limit.
    """
    parts = [part.encode("utf-8") for part in _PAYLOAD_PART_RE.split(diff) if part]
    remaining = max_bytes
    shares = [0] * len(parts)
    by_size = sorted(range(len(parts)), key=lambda i: len(parts[i]))
    for position, index in enumerate(by_size):
        shares[index] = min(len(parts[index]), remaining // (len(parts) - position))
        remaining -= shares[index]

    shortened = []
    for part, share in zip(parts, shares):
        # errors="ignore" drops a multibyte character split by the byte slice.
        text = part[:share].decode("utf-8", errors="ignore")
        if share < len(part):
            text += f"\n[... {len(part) - share} bytes omitted ...]\n"
        shortened.append(text)
    return "".join(shortened)


def truncate_diff(diff: str, max_bytes: int) -> tuple[str, bool]:
    """Truncate ``diff`` to about ``max_bytes`` UTF-8 bytes.

    A ``max_bytes`` of 0 (or negative) means "no limit" and the diff is
    returned unchanged — preserving the default behavior. When truncation
    occurs, a marker line is appended so both the LLM and the user know the
    input was cut. Returns ``(possibly_truncated_diff, was_truncated)``.
    """
    if max_bytes <= 0 or len(diff.encode("utf-8")) <= max_bytes:
        return diff, False

    marker = f"\n\n[... diff truncated: exceeded max_diff_bytes={max_bytes} ...]"
    return shorten_diff(diff, max_bytes) + marker, True


def apply_diff_limit(text: str, config: dict, *, label: str = "Input") -> str:
    """Truncate ``text`` per the ``max_diff_bytes`` config, warning if it hit.

    Every mode that sends git output to the LLM funnels through here so the
    limit and its warning stay identical across commit/squash/pr and the
    read-only modes.
    """
    max_bytes = int(config.get("max_diff_bytes", 0) or 0)
    text, was_truncated = truncate_diff(text, max_bytes)
    if was_truncated:
        log.warning(
            "%s exceeded max_diff_bytes=%d and was truncated before sending "
            "to the LLM. Raise max_diff_bytes if you need the full context.",
            label,
            max_bytes,
        )
    return text


def _is_binary_file(path: Path) -> bool:
    """Heuristic binary-file check: look for a NUL byte in the first 8KB."""
    try:
        with path.open("rb") as f:
            return b"\x00" in f.read(8192)
    except OSError:
        return True


def collect_staged_file_contents(
    repo_root: Path,
    run_cmd: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    files: Sequence[str] | None = None,
) -> str:
    """Collect the full working-tree contents of staged files.

    Honors `.caiignore` exclusions and an optional `files` whitelist. Skips
    files that have been deleted from the working tree and binary files.
    Returns an empty string if nothing qualifies.
    """
    ignored = _load_caiignore(repo_root)

    # Same pathspec rules as git_diff_excluding: whole repo by default,
    # `files` relative to the user's cwd. Output names are root-relative.
    cmd = [*_GIT, "diff", "--cached", "--name-only", "--", *(files or [":/"])]
    result = run_cmd(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        log.error("git diff --name-only failed: %s", result.stderr.strip())
        return ""

    staged_names = [n for n in result.stdout.splitlines() if n.strip()]
    if not staged_names:
        return ""

    chunks: list[str] = []
    included: list[str] = []
    for name in staged_names:
        if ignored and _ignored_root(name, ignored):
            log.debug("Skipping %s (matches .caiignore)", name)
            continue

        abs_path = repo_root / name
        if not abs_path.is_file():
            log.debug("Skipping %s (not a file in the working tree)", name)
            continue

        if _is_binary_file(abs_path):
            log.debug("Skipping %s (binary)", name)
            continue

        try:
            body = abs_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            log.debug("Skipping %s (read error: %s)", name, exc)
            continue

        chunks.append(f"--- File: {name} ---\n{body}")
        included.append(name)

    if included:
        log.info(
            "Full file contents attached for %d file(s): %s",
            len(included),
            ", ".join(included),
        )
    else:
        log.info(
            "No staged files qualified for full-file content "
            "(all skipped or excluded)."
        )

    return "\n\n".join(chunks)


def get_current_branch(
    run_cmd: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str | None:
    """Return the current Git branch name, or None if detached/not in a repo."""
    try:
        result = run_cmd(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        branch = result.stdout.strip()
        return branch if branch and branch != "HEAD" else None
    except subprocess.CalledProcessError:
        return None


def detect_base_branch(
    run_cmd: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str:
    """Resolve the repository's base branch.

    Order of attempts:
    1. `origin/HEAD` (the remote's default branch, such as `origin/main`).
    2. `origin/main`, then local `main`.
    3. `origin/master`, then local `master`.

    The remote branch wins because a local one is often outdated or missing.

    Raises ValueError if none of these are present.
    """
    try:
        result = run_cmd(
            ["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"],
            capture_output=True,
            text=True,
            check=True,
        )
        ref = result.stdout.strip()
        if ref:
            return ref
    except subprocess.CalledProcessError:
        log.debug("origin/HEAD not set; trying the usual names.")

    for candidate in ("origin/main", "main", "origin/master", "master"):
        namespace = "remotes" if candidate.startswith("origin/") else "heads"
        rc = run_cmd(
            ["git", "show-ref", "--verify", "--quiet", f"refs/{namespace}/{candidate}"],
            capture_output=True,
            text=True,
            check=False,
        ).returncode
        if rc == 0:
            log.debug("Using '%s' as base branch.", candidate)
            return candidate

    raise ValueError(
        "Could not determine base branch: found neither origin/HEAD, main nor master."
    )


def _has_upstream() -> bool:
    try:
        subprocess.check_output(
            ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        return True
    except subprocess.CalledProcessError:
        return False


def get_git_editor() -> str:
    """Return the editor git would use (GIT_EDITOR, core.editor, VISUAL, EDITOR, fallback)."""
    # Ask git for its editor; falls back if git returns nothing or error
    try:
        p = subprocess.run(
            ["git", "var", "GIT_EDITOR"], capture_output=True, text=True, check=True
        )
        editor = p.stdout.strip()
        if editor:
            return editor
    except subprocess.CalledProcessError:
        pass

    # fallback lookup similar to git's precedence
    for env in ("GIT_EDITOR", "VISUAL", "EDITOR"):
        val = os.environ.get(env)
        if val:
            return val

    return shutil.which("vi") or shutil.which("nano") or "vi"


def _normalize_editor(editor: str) -> list[str]:
    parts = shlex.split(editor)
    exe = os.path.basename(parts[0])

    block_flag = EDITOR_BLOCK_FLAGS.get(exe)
    if block_flag and block_flag not in parts:
        parts.insert(1, block_flag)

    return parts


def sha256_of_file(path: Path) -> str:
    """Compute SHA256 hash of a file."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(8192)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def commit_with_edit_template(commit_message: str, *, amend: bool = False) -> int:
    """Open git commit editor with a pre-filled commit message template."""

    # 1. Resolve editor
    editor = get_git_editor()
    argv = _normalize_editor(editor)

    if not shutil.which(argv[0]):
        log.error(
            "Editor %r not found in PATH; please set GIT_EDITOR properly.", argv[0]
        )
        return 1

    editor_exe = _editor_executable(argv)

    # 2. Create temp file with correct semantics
    with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8") as tf:
        if editor_exe not in TERMINAL_EDITORS:
            tf.write("# DELETE THIS LINE TO ACCEPT THE COMMIT\n\n")
        tf.write(commit_message)
        tf.flush()
        tf_name = Path(tf.name)

    try:
        original_hash = sha256_of_file(tf_name)

        # 3. Launch editor
        rc = subprocess.run(argv + [str(tf_name)], check=False).returncode
        if rc != 0:
            log.error("Editor exited with non-zero status -> aborting commit.")
            return rc or 1

        # 4. Evaluate result
        new_hash = sha256_of_file(tf_name)
        content = tf_name.read_text(encoding="utf-8")

        if editor_exe in TERMINAL_EDITORS:
            # vim / nano behavior
            if new_hash == original_hash:
                log.warning("Aborting commit: message not saved.")
                return 1
        else:
            # GUI editor behavior
            if content.lstrip().startswith("# DELETE THIS LINE"):
                log.warning("Aborting commit: commit not explicitly accepted.")
                return 1

        # 5. Commit
        cmd = ["git", "commit"]
        if amend:
            cmd.append("--amend")
        cmd.extend(["-F", str(tf_name)])
        subprocess.run(cmd, check=True)
        return 0

    except subprocess.CalledProcessError as e:
        log.error("git commit failed with exit code %d", e.returncode)
        return e.returncode or 1

    finally:
        try:
            os.remove(tf_name)
        except OSError as e:
            log.warning(
                "Failed to remove temporary commit message file %s: %r", tf_name, e
            )
