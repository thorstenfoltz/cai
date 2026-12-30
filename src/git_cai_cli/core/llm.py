"""
Use LLMs to generate git commit messages from diffs or multiple commits.
"""

import functools
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Dict
from urllib.parse import urlparse

import requests
from git_cai_cli.core.config import (
    CONFIG_DIR,
    is_custom_provider,
    uses_subscription,
)
from git_cai_cli.core.gitutils import (
    classify_changed_paths,
    paths_from_diff,
    shorten_diff,
)
from git_cai_cli.core.languages import LANGUAGE_MAP
from git_cai_cli.core.prompts_fallback import (
    HARDCODED_CHANGELOG_PROMPT,
    HARDCODED_COMMIT_PROMPT,
    HARDCODED_EXPLAIN_PROMPT,
    HARDCODED_FULL_FILES_PROMPT,
    HARDCODED_PR_PROMPT,
    HARDCODED_RELEASE_PROMPT,
    HARDCODED_SPLIT_PROMPT,
    HARDCODED_SQUASH_PROMPT,
)
from git_cai_cli.core.subscription import (
    SubscriptionError,
    is_input_too_large,
    run_subscription,
)
from git_cai_cli.core.validate import _extract_api_error_message
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger(__name__)


# Models that reject any non-default ``temperature`` (return HTTP 400).
# Pure fast path: it saves the rejected request. Models missing here are
# still handled — ``_http_post`` retries once without the field — so add
# an entry only when a warning shows up in practice.
_TEMPERATURE_UNSUPPORTED_PATTERNS = [
    re.compile(r"^gpt-[5-9]", re.IGNORECASE),  # OpenAI GPT-5+ (incl. mini/nano/luna)
    re.compile(r"^o[134](-|$)", re.IGNORECASE),  # OpenAI o1/o3/o4 reasoning series
    re.compile(r"opus-4-[7-9]", re.IGNORECASE),  # Anthropic Opus 4.7 / 4.8 / 4.9
    re.compile(r"opus-[5-9]", re.IGNORECASE),  # Anthropic Opus 5+
    re.compile(r"haiku-[5-9]", re.IGNORECASE),  # Anthropic Haiku 5+
]


def _model_rejects_temperature(model: str) -> bool:
    """Return True if ``model`` rejects a non-default temperature."""
    return any(pattern.search(model) for pattern in _TEMPERATURE_UNSUPPORTED_PATTERNS)


def _resolve_temperature(model: str, temperature: float | int | None) -> float | None:
    """Resolve the temperature to send for ``model``.

    Returns ``None`` (send no temperature) when unset or when the model
    rejects it, warning in the latter case. Otherwise returns the float.
    """
    if temperature is None:
        return None
    if _model_rejects_temperature(model):
        log.warning(
            "Model '%s' does not support temperature; "
            "ignoring configured temperature=%s.",
            model,
            temperature,
        )
        return None
    return float(temperature)


# Providers speaking the OpenAI ``/chat/completions`` dialect: same request
# body, same response envelope, same Bearer auth — only the endpoint differs.
OPENAI_COMPATIBLE_URLS = {
    "openai": "https://api.openai.com/v1/chat/completions",
    "deepseek": "https://api.deepseek.com/v1/chat/completions",
    "groq": "https://api.groq.com/openai/v1/chat/completions",
    "mistral": "https://api.mistral.ai/v1/chat/completions",
    "xai": "https://api.x.ai/v1/chat/completions",
}


def _endpoint_url(block: Dict[str, Any], default_base: str, path: str) -> str:
    """Join the provider's base URL and API ``path``.

    A ``base_url`` in the provider block (custom providers, or proxies for
    built ins) wins over ``default_base``; ``path`` is appended unless the
    URL already ends with it.
    """
    base = (block.get("base_url") or default_base).rstrip("/")
    return base if base.endswith(path) else base + path


def _require_text(provider: str, text: str | None, reason: str | None) -> str:
    """Strip the reply, or explain why there is none (blocked, cut off, refused)."""
    text = (text or "").strip()
    if not text:
        detail = f" (reason: {reason})" if reason else ""
        raise ValueError(f"{provider} returned an empty response{detail}.")
    return text


_RETRY_STATUS_CODES = (429, 500, 502, 503, 504)
_RETRY_TOTAL = 3
_RETRY_BACKOFF_FACTOR = 0.5


def _build_retrying_session() -> requests.Session:
    """Build a requests.Session with urllib3-level retry/backoff.

    Retries idempotent and POST requests on 429 + 5xx with exponential
    backoff. ``raise_for_status`` is still required at the call site so
    final non-retried failures surface as ``requests.HTTPError`` for the
    central error classifier in ``validate.py``.

    ``read=False``: a request that got no answer in time is not repeated. The
    provider may still be working on it, so each repeat can be billed again.
    """
    retry = Retry(
        total=_RETRY_TOTAL,
        read=False,
        backoff_factor=_RETRY_BACKOFF_FACTOR,
        status_forcelist=_RETRY_STATUS_CODES,
        allowed_methods=frozenset({"GET", "POST"}),
        raise_on_status=False,
        respect_retry_after_header=True,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session = requests.Session()
    # http:// adapter is required for local Ollama (http://localhost:11434).
    session.mount(
        "http://",  # nosemgrep: python.lang.security.audit.insecure-transport.requests.request-session-with-http.request-session-with-http
        adapter,
    )
    session.mount("https://", adapter)
    return session


@functools.lru_cache(maxsize=1)
def _get_http_session() -> requests.Session:
    """Process-wide retrying session, built lazily on first use.

    ``lru_cache(maxsize=1)`` is used as a thread-safe singleton holder so
    we avoid the module-level mutable + ``global`` statement pattern.
    """
    return _build_retrying_session()


def _strip_temperature(payload: Any) -> bool:
    """Remove every ``temperature`` key from a request body, in place.

    Providers nest it differently — top level for the OpenAI-compatible
    APIs and Anthropic, ``generationConfig`` for Gemini, ``options`` for
    Ollama — so recurse into nested dicts. Returns True if anything was
    removed.
    """
    if not isinstance(payload, dict):
        return False
    removed = payload.pop("temperature", None) is not None
    for value in payload.values():
        if _strip_temperature(value):
            removed = True
    return removed


def _http_post(*args, **kwargs):
    """POST via the module-level retrying session.

    Single patch-point for tests; never uses ``requests.post`` directly so
    every provider call benefits from urllib3 retry/backoff on transient
    failures (429 / 5xx).

    Models that reject ``temperature`` answer 400 instead of ignoring the
    field, and new ones keep appearing, so a hardcoded model list can only
    ever be a fast path (see ``_TEMPERATURE_UNSUPPORTED_PATTERNS``). When
    the provider's own error names the field, drop it and retry once
    rather than failing the run.
    """
    response = _get_http_session().post(*args, **kwargs)
    if response.status_code == 400 and "temperature" in response.text.lower():
        if _strip_temperature(kwargs.get("json")):
            log.warning(
                "Provider rejected the configured temperature (HTTP 400); "
                "retrying without it. Remove 'temperature' from this "
                "model's config block to skip the extra request."
            )
            response = _get_http_session().post(*args, **kwargs)
    return response


# Model limits change too often for a table, and the provider's rejection
# names them, so an oversized request is shortened and retried instead.
_OVERFLOW_STATUS_CODES = (400, 413, 422)
_OVERFLOW_RE = re.compile(
    r"too (?:long|large)|exceed|maximum (?:context|prompt)|reduce the length",
    re.IGNORECASE,
)
# Skips numbers glued to a name or version, like a date in a model name.
_OVERFLOW_SIZE_RE = re.compile(r"(?<![\w.-])\d[\d,]{2,}\b")
_OVERFLOW_RETRIES = 2


def _overflow_shrink_factor(
    exc: requests.HTTPError | SubscriptionError,
) -> float | None:
    """Return how much to shrink the input after a "too many tokens" rejection.

    ``None`` means ``exc`` is some other error. Providers word the rejection
    differently, but the first two numbers are the limit and the actual size,
    and the smaller one is the limit. Without them, halve the input.
    """
    if isinstance(exc, SubscriptionError):
        return 0.5 if is_input_too_large(exc) else None
    response = exc.response
    if response is None or response.status_code not in _OVERFLOW_STATUS_CODES:
        return None
    message = _extract_api_error_message(response)
    if not _OVERFLOW_RE.search(message):
        return None
    sizes = [int(n.replace(",", "")) for n in _OVERFLOW_SIZE_RE.findall(message)[:2]]
    if len(sizes) < 2 or sizes[0] == sizes[1]:
        return 0.5
    return 0.9 * min(sizes) / max(sizes)


def load_prompt_file(
    config_key: str,
    config: Dict[str, Any],
    default_filename: str,
    hardcoded_fallback: str,
) -> str:
    """
    Load a prompt with a three-tier fallback strategy:

    1. User-defined file path from config (config_key).
    2. Default file in ~/.config/cai/<default_filename>.
    3. Hardcoded fallback string.

    Args:
        config_key: Config key that holds the path (e.g. "prompt_file").
        config: The full configuration dictionary.
        default_filename: Name of the default file (e.g. "commit_prompt.md").
        hardcoded_fallback: Hardcoded prompt string used as last resort.

    Returns:
        The prompt text.
    """
    # 1) Try user-defined path from config
    user_path = config.get(config_key, "")
    if isinstance(user_path, Path):
        user_path = str(user_path)

    if user_path and isinstance(user_path, str) and user_path.strip():
        expanded = os.path.expandvars(user_path.strip())
        path = Path(expanded).expanduser()
        if not path.is_absolute():
            path = path.resolve()

        if path.is_file():
            log.info(
                "Loading prompt from user-defined file: %s (config key: '%s')",
                path,
                config_key,
            )
            content = path.read_text(encoding="utf-8").strip()
            log.debug("User prompt loaded (%d characters).", len(content))
            return content

        log.warning(
            "Prompt file '%s' from config key '%s' not found. Falling back to default.",
            path,
            config_key,
        )

    # 2) Try global config directory (~/.config/cai/)
    log.info("No local prompt file configured for '%s'.", config_key)
    global_path = CONFIG_DIR / default_filename
    if global_path.is_file():
        content = global_path.read_text(encoding="utf-8").strip()
        log.info(
            "Loading prompt from default file: %s",
            global_path,
        )
        log.debug("Default prompt loaded (%d characters).", len(content))
        return content

    # 3) Hardcoded fallback
    log.warning(
        "No prompt file found for config key '%s'. Using hardcoded fallback values.",
        config_key,
    )
    return hardcoded_fallback


class CommitMessageGenerator:
    """
    Generates git commit messages from diffs or from multiple commit messages.
    """

    def __init__(
        self,
        token: str | None,
        config: Dict[str, Any],
        default_model: str,
        *,
        branch_name: str | None = None,
    ):
        self.token = token
        self.config = config
        self.default_model = default_model
        self.branch_name = branch_name

        # Mutated by callers (main / squash / pr) before generation so
        # the resulting stats row carries the right kind/repo. Default
        # "commit" because that is the most common entry point.
        self.kind: str = "commit"
        self.repo: str | None = None

        # Per-run secret-scan bypass: set true by --allow-secrets or after the
        # user confirms an interactive "send anyway".
        self.allow_secrets: bool = False
        # (non_doc, doc) file counts for the active generation, used by
        # ``_classification_instruction``. Set by ``generate`` /
        # ``generate_pr_description`` or by the squash caller.
        self._classification_counts: tuple[int, int] | None = None

        # Set by the provider methods around each HTTP call so
        # ``_log_token_usage`` can persist real latency data.
        # ``_last_event_id`` is the row id from the most recent
        # stats.record() — used by ``record_elapsed`` to patch in the
        # user-perceived elapsed time once the caller knows it.
        self._last_latency_ms: int | None = None
        self._last_event_id: int | None = None

        # Ollama lifecycle tracking (only used when provider == "ollama")
        self._ollama_proc: subprocess.Popen[str] | None = None
        self._ollama_started_by_us: bool = False

    def close(self) -> None:
        """Release resources started by this generator (best-effort)."""
        self._stop_ollama_server_if_started_by_us()

    def _timeout(self, provider: str) -> int:
        """Resolve the HTTP timeout (seconds) for a given provider.

        Per-provider override (e.g. `ollama.timeout: 300`) wins over the global
        `timeout` key. Falls back to 30s for remote providers and 300s for
        Ollama when nothing is configured.
        """
        provider_block = self.config.get(provider)
        if isinstance(provider_block, dict) and "timeout" in provider_block:
            return int(provider_block["timeout"])

        if "timeout" in self.config:
            return int(self.config["timeout"])

        return 300 if provider == "ollama" else 30

    _PROMPT_FILE_KEY_BY_KIND: Dict[str, str] = {
        "commit": "prompt_file",
        "amend": "prompt_file",
        "squash": "squash_prompt_file",
        "pr": "pr_prompt_file",
        "explain": "explain_prompt_file",
        "split": "split_prompt_file",
        "changelog": "changelog_prompt_file",
        "release": "release_prompt_file",
    }

    def _settings_snapshot(self, provider: str) -> Dict[str, Any]:
        """Snapshot of the user-visible generation settings for the
        active call. Empty/missing values become ``None`` so the stats
        row reflects "not set" rather than a default lie."""
        cfg = self.config

        emoji_raw = cfg.get("emoji")
        emoji_val: bool | None
        if emoji_raw is None:
            emoji_val = None
        else:
            emoji_val = bool(emoji_raw)

        temperature_val: float | None = None
        block = cfg.get(provider)
        if isinstance(block, dict) and not uses_subscription(cfg, provider):
            temp = block.get("temperature")
            if isinstance(temp, (int, float)):
                model_name = block.get("model", "")
                temperature_val = _resolve_temperature(str(model_name), temp)

        # Full-files mode swaps the commit prompt file for a dedicated
        # one — surface that when active, regardless of kind.
        if self.kind in ("commit", "amend") and cfg.get("full_files"):
            prompt_key = "full_files_prompt_file"
        else:
            prompt_key = self._PROMPT_FILE_KEY_BY_KIND.get(self.kind, "prompt_file")
        prompt_file_raw = cfg.get(prompt_key)
        prompt_file_val: str | None = None
        if isinstance(prompt_file_raw, (str, Path)):
            text = str(prompt_file_raw).strip()
            prompt_file_val = text or None

        language_raw = cfg.get("language")
        language_val = str(language_raw) if language_raw else None

        style_raw = cfg.get("style")
        style_val = str(style_raw) if style_raw else None

        return {
            "language": language_val,
            "style": style_val,
            "emoji": emoji_val,
            "temperature": temperature_val,
            "prompt_file": prompt_file_val,
        }

    def _log_token_usage(
        self,
        provider: str,
        prompt_tokens: int | None,
        completion_tokens: int | None,
    ) -> None:
        """Log token usage if token_logging is enabled, and record an
        analytics event if `stats: true` is set in config (FB.11)."""
        # Stats recording — best-effort, never raises. Routed before
        # token_logging short-circuit so analytics still capture even
        # when token_logging is off.
        try:
            from git_cai_cli.core import stats

            model = None
            block = self.config.get(provider)
            if isinstance(block, dict):
                model = block.get("model")
            self._last_event_id = stats.record(
                config=self.config,
                kind=self.kind,
                provider=provider,
                model=model,
                tokens_in=prompt_tokens,
                tokens_out=completion_tokens,
                latency_ms=self._last_latency_ms,
                repo=self.repo,
                **self._settings_snapshot(provider),
            )
        except (ImportError, AttributeError, TypeError, KeyError) as exc:
            log.debug("stats.record failed (non-fatal): %s", exc)

        if not self.config.get("token_logging", False):
            return
        if prompt_tokens is None and completion_tokens is None:
            log.debug(  # nosemgrep
                "Token usage not available for provider '%s'.", provider  # nosemgrep
            )  # nosemgrep
            return
        total = (prompt_tokens or 0) + (completion_tokens or 0)
        log.info(  # nosemgrep
            "Token usage [%s]: prompt=%s, completion=%s, total=%d",  # nosemgrep
            provider,  # nosemgrep
            prompt_tokens if prompt_tokens is not None else "n/a",  # nosemgrep
            completion_tokens if completion_tokens is not None else "n/a",  # nosemgrep
            total,  # nosemgrep
        )

    def record_elapsed(self, time_ms: int | None) -> None:
        """Patch the most recent stats event with the user-perceived
        elapsed time. Best-effort no-op when stats are disabled or no
        event has been recorded for this generator yet."""
        try:
            from git_cai_cli.core import stats

            stats.set_time_ms(self.config, self._last_event_id, time_ms)
        except (ImportError, AttributeError, TypeError, KeyError) as exc:
            log.debug("stats.set_time_ms failed (non-fatal): %s", exc)

    def set_changed_files(self, paths: list[str]) -> None:
        """Record changed paths so the mixed code/docs instruction uses real counts.

        Public so squash/PR callers (which know the changed file set from a commit
        range) can supply it without poking at internal state.
        """
        self._classification_counts = classify_changed_paths(paths)

    def _log_target(self) -> None:
        """Log the active provider and model once, up front.

        Call sites run this *before* starting the spinner so this routine
        config noise does not interleave with the spinner's live frames —
        interleaving would break the spinner line and make a single
        generation look like two. The per-provider methods log the same
        detail at DEBUG.
        """
        model = (self.config.get(self.default_model) or {}).get("model")
        via = "subscription" if self._uses_subscription() else "API"
        log.info(
            "Using provider '%s' (model '%s', %s).", self.default_model, model, via
        )

    def _uses_subscription(self) -> bool:
        return uses_subscription(self.config, self.default_model)

    def send(self, content: str, system_prompt: str) -> str:
        """Run the secret scan and dispatch a prebuilt request to the LLM.

        This is the network-bound half of generation — the part worth
        wrapping in a spinner. Prompt building (and its logging) happens
        earlier in the matching ``build_*_request`` method.
        """
        return self._dispatch_generate(content=content, system_prompt=system_prompt)

    def build_commit_request(
        self,
        git_diff: str,
        context: str | None = None,
        previous_message: str | None = None,
    ) -> tuple[str, str]:
        """Build the ``(content, system_prompt)`` pair for a commit message.

        Split out from :meth:`generate` so prompt building runs before the
        spinner starts. ``previous_message`` is used in amend mode.
        """
        self._log_target()
        self.set_changed_files(paths_from_diff(git_diff))
        prompt = self._build_commit_prompt(previous_message=previous_message)
        log.debug("Commit system prompt preview: %r", prompt[:400])

        content = git_diff
        if context:
            content = (
                f"{git_diff}\n\n"
                f"--- Additional context from the author ---\n{context}"
            )
        return content, prompt

    def generate(
        self,
        git_diff: str,
        context: str | None = None,
        previous_message: str | None = None,
    ) -> str:
        """
        Generate a commit message from a diff.

        ``previous_message`` is used in amend mode so the model refines the
        existing message instead of regenerating from scratch.
        """
        content, prompt = self.build_commit_request(
            git_diff, context=context, previous_message=previous_message
        )
        return self.send(content, prompt)

    def build_squash_request(
        self, commit_messages: str, context: str | None = None
    ) -> tuple[str, str]:
        """Build the ``(content, system_prompt)`` pair for a squash summary."""
        self._log_target()
        prompt = self._build_squash_prompt()
        log.debug("Squash system prompt preview: %r", prompt[:400])

        content = commit_messages
        if context:
            content = (
                f"{commit_messages}\n\n"
                f"--- Additional context from the author ---\n{context}"
            )
        return content, prompt

    def summarize_commit_history(
        self, commit_messages: str, context: str | None = None
    ) -> str:
        """
        Summarize multiple commit messages into one high-level commit message.
        """
        content, prompt = self.build_squash_request(commit_messages, context=context)
        return self.send(content, prompt)

    def build_pr_request(
        self,
        commit_log: str,
        changed_files: str,
        context: str | None = None,
    ) -> tuple[str, str]:
        """Build the ``(content, system_prompt)`` pair for a PR description."""
        self._log_target()
        self.set_changed_files(changed_files.splitlines())
        prompt = self._build_pr_prompt()
        log.debug("PR system prompt preview: %r", prompt[:400])

        sections = [
            "--- Commit log ---",
            commit_log.strip() or "(no commits)",
            "",
            "--- Changed files ---",
            changed_files.strip() or "(no files)",
        ]
        content = "\n".join(sections)
        if context:
            content = (
                f"{content}\n\n"
                f"--- Additional context from the author ---\n{context}"
            )
        return content, prompt

    def generate_pr_description(
        self,
        commit_log: str,
        changed_files: str,
        context: str | None = None,
    ) -> str:
        """
        Generate a Markdown Pull Request description from the commit log and
        changed-files list of a feature branch.
        """
        content, prompt = self.build_pr_request(
            commit_log, changed_files, context=context
        )
        return self.send(content, prompt)

    @staticmethod
    def _with_context(content: str, context: str | None) -> str:
        """Append the author's extra context to a request body, if any."""
        if not context:
            return content
        return f"{content}\n\n--- Additional context from the author ---\n{context}"

    def build_explain_request(
        self, diff: str, context: str | None = None
    ) -> tuple[str, str]:
        """Build the ``(content, system_prompt)`` pair for ``--explain``."""
        self._log_target()
        self.set_changed_files(paths_from_diff(diff))
        prompt = self._build_explain_prompt()
        content = diff.strip() or "(empty diff)"
        return self._with_context(content, context), prompt

    def build_split_request(
        self, diff: str, file_list: list[str], context: str | None = None
    ) -> tuple[str, str]:
        """Build the ``(content, system_prompt)`` pair for ``--split``."""
        self._log_target()
        self.set_changed_files(file_list)
        prompt = self._build_split_prompt()
        sections = [
            "--- Staged files ---",
            "\n".join(file_list) or "(no files)",
            "",
            "--- Staged diff ---",
            diff.strip() or "(empty diff)",
        ]
        return self._with_context("\n".join(sections), context), prompt

    def build_changelog_request(
        self, commit_log: str, changed_files: str, context: str | None = None
    ) -> tuple[str, str]:
        """Build the ``(content, system_prompt)`` pair for ``--changelog``."""
        self._log_target()
        self.set_changed_files(changed_files.splitlines())
        prompt = self._build_changelog_prompt()
        sections = [
            "--- Commit log ---",
            commit_log.strip() or "(no commits)",
            "",
            "--- Changed files ---",
            changed_files.strip() or "(no files)",
        ]
        return self._with_context("\n".join(sections), context), prompt

    def build_release_request(
        self, commit_log: str, context: str | None = None
    ) -> tuple[str, str]:
        """Build the ``(content, system_prompt)`` pair for ``--release``."""
        self._log_target()
        prompt = self._build_release_prompt()
        sections = [
            "--- Commit log ---",
            commit_log.strip() or "(no commits)",
        ]
        return self._with_context("\n".join(sections), context), prompt

    def _emoji_instruction(self) -> str:
        """
        Returns an emoji instruction string, or empty string if emoji is set to "none".
        """
        emoji_value = self.config.get("emoji", True)

        if emoji_value is None:
            log.info("Emoji setting is None — no emoji instruction added to prompt.")
            return ""

        if isinstance(emoji_value, str) and emoji_value.strip().lower() == "none":
            log.info("Emoji setting is 'none' — no emoji instruction added to prompt.")
            return ""

        if emoji_value:
            emoji_instruction = (
                "Use relevant emojis at the start of the headline and in bullet points "
                "where they add clarity. Keep emojis purposeful — one per bullet at most."
            )
            log.info("Emojis are enabled for commit messages.")
        else:
            emoji_instruction = "Do not use any emojis in the commit message."
            log.info("Emojis are disabled for commit messages.")
        return emoji_instruction

    def _language_instruction(self) -> str:
        """
        Returns a language instruction string, or empty string if language is "none".
        """
        lang_code = self.config.get("language", "en")

        if lang_code is None:
            log.info(
                "Language setting is None — no language instruction added to prompt."
            )
            return ""

        if isinstance(lang_code, str) and lang_code.strip().lower() == "none":
            log.info(
                "Language setting is 'none' — no language instruction added to prompt."
            )
            return ""

        language_name = self._language_name(lang_code, LANGUAGE_MAP)
        return f"Write the commit message in {language_name}."

    def _style_instruction(self) -> str:
        """
        Returns a style instruction string, or empty string if style is "none".
        """
        style = self.config.get("style", "professional")

        if style is None:
            log.info("Style setting is None — no style instruction added to prompt.")
            return ""

        if isinstance(style, str) and style.strip().lower() == "none":
            log.info("Style setting is 'none' — no style instruction added to prompt.")
            return ""

        return f"Write the commit message in the following tone style: {style}. Apply this tone to both the headline and the bullet points."

    def _conventional_instruction(self) -> str:
        """
        Returns a Conventional Commits instruction string if enabled, else empty.
        """
        if not self.config.get("conventional", False):
            return ""

        log.info("Conventional Commits format enabled.")
        return (
            "Follow the Conventional Commits specification. "
            "The headline MUST be structured as: <type>(<optional scope>): <description>. "
            "Allowed types: feat, fix, docs, style, refactor, perf, test, build, ci, chore, revert. "
            "The scope is optional and describes the section of the codebase affected. "
            "Use a '!' after the type/scope for breaking changes (e.g., 'feat!: ...' or 'feat(api)!: ...'). "
            "The description must be a concise summary in imperative mood, lowercase, no trailing period. "
            "Additional details follow as bullet points in the body after a blank line. "
            "If every changed file in the diff is a documentation file "
            "(a `*.md` file or a file under `docs/`), the type MUST be `docs`."
        )

    def _branch_instruction(self) -> str:
        """
        Returns a branch context instruction string if enabled and branch name is available.
        """
        if not self.config.get("branch_context", False):
            return ""

        branch_name = self.branch_name or ""
        if not branch_name:
            return ""

        log.info("Branch context enabled: '%s'.", branch_name)
        return (
            f"The current Git branch is '{branch_name}'. "
            "Use the branch name as additional context to infer the intent "
            "and scope of the changes — but do not include the branch name in the message."
        )

    def _classification_instruction(self) -> str:
        """Guidance for mixed code+docs diffs so they are not labelled as docs.

        Emitted only for the genuinely mixed case (both code and doc files
        changed); docs-only relies on the existing hardcoded rule and code-only
        needs nothing. The live file counts cannot live in a static prompt, so
        this is injected at build time like the other instructions.
        """
        counts = self._classification_counts
        if not counts:
            return ""
        non_doc, doc = counts
        if non_doc > 0 and doc > 0:
            return (
                f"This change touches {non_doc} non-documentation file(s) and "
                f"{doc} documentation file(s). Classify by the functional change "
                "(feat/fix/refactor and similar), not the documentation. Lead the "
                "subject with the code change and mention documentation updates "
                "only secondarily in the body."
            )
        return ""

    def _amend_instruction(self, previous_message: str) -> str:
        """Instruct the model to refine the existing commit message, not replace it."""
        return (
            "An existing commit message is shown below. Improve its clarity and "
            "accuracy against the diff while preserving its original intent and any "
            "deliberate references (issue IDs, `Co-authored-by`, other trailers). "
            "Refine the wording; do not discard information.\n\n"
            "--- Existing commit message ---\n"
            f"{previous_message.strip()}"
        )

    def _config_instructions(self) -> str:
        """
        Build the config-driven instruction suffix (language, style, emoji, conventional).
        Only non-empty parts are included.
        """
        parts = [
            self._language_instruction(),
            self._style_instruction(),
            self._emoji_instruction(),
            self._conventional_instruction(),
            self._branch_instruction(),
            self._classification_instruction(),
        ]
        return " ".join(p for p in parts if p)

    # ---------------------------
    # PROMPTS
    # ---------------------------

    def _build_commit_prompt(self, previous_message: str | None = None) -> str:
        """
        Build the full commit prompt by loading the base prompt from file
        (with fallback) and appending config-driven instructions.

        When `full_files` is enabled in the config, the full-files prompt
        is used instead of the regular commit prompt so the LLM knows it
        receives complete file contents alongside the diff.

        In amend mode, ``previous_message`` is appended so the model refines
        the existing message rather than regenerating it.
        """
        if self.config.get("full_files", False):
            base = load_prompt_file(
                config_key="full_files_prompt_file",
                config=self.config,
                default_filename="full_files_prompt.md",
                hardcoded_fallback=HARDCODED_FULL_FILES_PROMPT,
            )
        else:
            base = load_prompt_file(
                config_key="prompt_file",
                config=self.config,
                default_filename="commit_prompt.md",
                hardcoded_fallback=HARDCODED_COMMIT_PROMPT,
            )

        parts = [base.rstrip()]
        suffix = self._config_instructions()
        if suffix:
            parts.append(suffix.lstrip())
        if self.kind == "amend" and previous_message and previous_message.strip():
            parts.append(self._amend_instruction(previous_message))
        prompt = "\n\n".join(parts)

        log.debug("Final commit prompt (%d characters).", len(prompt))
        return prompt

    def _build_squash_prompt(self) -> str:
        """
        Build the full squash prompt by loading the base prompt from file
        (with fallback) and appending config-driven instructions.
        """
        base = load_prompt_file(
            config_key="squash_prompt_file",
            config=self.config,
            default_filename="squash_prompt.md",
            hardcoded_fallback=HARDCODED_SQUASH_PROMPT,
        )

        suffix = self._config_instructions()
        if suffix:
            prompt = "\n\n".join([base.rstrip(), suffix.lstrip()])
        else:
            prompt = base

        log.debug("Final squash prompt (%d characters).", len(prompt))
        return prompt

    def _build_pr_prompt(self) -> str:
        """
        Build the PR description prompt by loading the base prompt from file
        (with fallback) and appending universal style instructions.

        Only language/style/emoji are appended. `conventional` and
        `branch_context` are commit-message specific (no `feat(scope):`
        headline; branch intent is irrelevant to summarizing commits) and
        are deliberately excluded.
        """
        base = load_prompt_file(
            config_key="pr_prompt_file",
            config=self.config,
            default_filename="pr_prompt.md",
            hardcoded_fallback=HARDCODED_PR_PROMPT,
        )

        parts = [
            self._language_instruction(),
            self._style_instruction(),
            self._emoji_instruction(),
            self._classification_instruction(),
        ]
        suffix = " ".join(p for p in parts if p)
        prompt = "\n\n".join([base.rstrip(), suffix.lstrip()]) if suffix else base

        log.debug("Final PR prompt (%d characters).", len(prompt))
        return prompt

    def _build_prose_prompt(
        self, config_key: str, default_filename: str, hardcoded_fallback: str
    ) -> str:
        """Load a base prompt and append language/style/emoji instructions.

        Shared by explain/changelog/tag — the same suffix set `--PR` uses,
        minus the code/doc classification line (not meaningful for prose).
        """
        base = load_prompt_file(
            config_key=config_key,
            config=self.config,
            default_filename=default_filename,
            hardcoded_fallback=hardcoded_fallback,
        )

        parts = [
            self._language_instruction(),
            self._style_instruction(),
            self._emoji_instruction(),
        ]
        suffix = " ".join(p for p in parts if p)
        prompt = "\n\n".join([base.rstrip(), suffix.lstrip()]) if suffix else base

        log.debug("Final %s prompt (%d characters).", config_key, len(prompt))
        return prompt

    def _build_explain_prompt(self) -> str:
        """Build the ``--explain`` prompt (base + style instructions)."""
        return self._build_prose_prompt(
            "explain_prompt_file", "explain_prompt.md", HARDCODED_EXPLAIN_PROMPT
        )

    def _build_changelog_prompt(self) -> str:
        """Build the ``--changelog`` prompt (base + style instructions)."""
        return self._build_prose_prompt(
            "changelog_prompt_file", "changelog_prompt.md", HARDCODED_CHANGELOG_PROMPT
        )

    def _build_release_prompt(self) -> str:
        """Build the ``--release`` prompt (base + style instructions)."""
        return self._build_prose_prompt(
            "release_prompt_file", "release_prompt.md", HARDCODED_RELEASE_PROMPT
        )

    def _build_split_prompt(self) -> str:
        """Build the ``--split`` prompt.

        Deliberately bare: the output is a structured grouping of file paths,
        so language/style/emoji instructions would only corrupt the format.
        """
        return load_prompt_file(
            config_key="split_prompt_file",
            config=self.config,
            default_filename="split_prompt.md",
            hardcoded_fallback=HARDCODED_SPLIT_PROMPT,
        )

    # ---------------------------
    # DISPATCH
    # ---------------------------

    def _scan_for_secrets(self, content: str) -> None:
        """Block the send if the exact payload contains likely secrets.

        Skipped when the user bypassed (``--allow-secrets`` / confirmed), when
        scanning is disabled in config, or for tokenless providers where nothing
        leaves the machine.
        """
        if self.allow_secrets:
            return
        if not self.config.get("secret_scan", True):
            return
        from git_cai_cli.core.config import TOKENLESS_PROVIDERS

        if self.default_model in TOKENLESS_PROVIDERS:
            return

        from git_cai_cli.core.secrets import (
            SecretLeakError,
            drop_excluded,
            scan_for_secrets,
        )

        findings = scan_for_secrets(content)

        # Files listed in `secret_scan_exclude` stay part of the payload but
        # are exempt from the scan (false alarms the user already vetted).
        # Matched with gitignore semantics for parity with `.caiignore`.
        excludes = self.config.get("secret_scan_exclude") or []
        if findings and excludes:
            import pathspec

            spec = pathspec.GitIgnoreSpec.from_lines(excludes)
            findings = drop_excluded(findings, spec.match_file)

        if findings:
            raise SecretLeakError(findings)

    def _dispatch_generate(self, content: str, system_prompt: str) -> str:
        """
        Route to the right provider. ``system_prompt`` comes from the
        matching ``_build_*_prompt``; ``content`` is the git output. Input the
        provider rejects as too large is shortened and retried.
        """
        self._scan_for_secrets(content)

        model_dispatch: Dict[str, Callable[..., str]] = {
            "gemini": self.generate_gemini,
            "anthropic": self.generate_anthropic,
            "ollama": self.generate_ollama,
        }

        provider = self.default_model
        openai_compatible = provider in OPENAI_COMPATIBLE_URLS or is_custom_provider(
            self.config, provider
        )
        subscription = self._uses_subscription()
        if (
            not subscription
            and not openai_compatible
            and provider not in model_dispatch
        ):
            raise ValueError(f"Unknown model type: '{provider}'")

        log.debug("Using provider '%s' for generation.", provider)

        def call_provider(text: str) -> str:
            if subscription:
                return self.generate_subscription(text, provider, system_prompt)
            if openai_compatible:
                return self.generate_openai_compatible(
                    text, provider, system_prompt_override=system_prompt
                )
            return model_dispatch[provider](text, system_prompt_override=system_prompt)

        sent = content
        for _ in range(_OVERFLOW_RETRIES):
            try:
                return call_provider(sent)
            except (requests.HTTPError, SubscriptionError) as exc:
                factor = _overflow_shrink_factor(exc)
                if factor is None:
                    raise
            target = int(len(sent.encode("utf-8")) * factor)
            log.warning(
                "The input is too large for this model. Retrying with the largest "
                "files shortened to about %d bytes in total, so the result may "
                "miss details from the cut parts.",
                target,
            )
            sent = shorten_diff(content, target)
        return call_provider(sent)

    # ---------------------------
    # MODEL CALLS
    # ---------------------------

    def generate_subscription(
        self, content: str, provider: str, system_prompt: str
    ) -> str:
        """Call ``provider`` through its CLI, see ``core.subscription``."""
        block = self.config[provider]
        if block.get("temperature") is not None:
            log.warning(
                "Subscriptions do not support temperature; "
                "ignoring configured temperature=%s.",
                block["temperature"],
            )
        start = time.perf_counter()
        text, tokens_in, tokens_out = run_subscription(
            provider, block["model"], content, system_prompt, self._timeout(provider)
        )
        self._last_latency_ms = int((time.perf_counter() - start) * 1000)
        self._log_token_usage(provider, tokens_in, tokens_out)
        return text

    def generate_openai_compatible(
        self,
        content: str,
        provider: str = "openai",
        system_prompt_override: str | None = None,
    ) -> str:
        """Call any provider exposing the OpenAI ``/chat/completions`` shape.

        OpenAI, DeepSeek, Groq, xAI and Mistral all accept the same request
        body and return the same response envelope, so they share one
        implementation and differ only by the endpoint in
        ``OPENAI_COMPATIBLE_URLS``. Custom providers supply ``base_url``.
        """
        block = self.config[provider]
        url = _endpoint_url(
            block, OPENAI_COMPATIBLE_URLS.get(provider, ""), "/chat/completions"
        )
        headers = {"Content-Type": "application/json"}
        # Tokenless custom providers (``requires_token: false``) get no auth.
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        model = block["model"]
        temperature = _resolve_temperature(model, block.get("temperature"))

        log.debug("Using %s model '%s'.", provider, model)

        messages = []
        if system_prompt_override:
            messages.append({"role": "system", "content": system_prompt_override})
        messages.append({"role": "user", "content": content})

        request: dict[str, Any] = {"model": model, "messages": messages}
        if temperature is not None:
            request["temperature"] = temperature
        # Opt in only: some local servers default to tiny outputs. OpenAI
        # itself rejects ``max_tokens`` on reasoning models and wants
        # ``max_completion_tokens``; everyone else knows ``max_tokens``.
        if block.get("max_output_tokens"):
            key = "max_completion_tokens" if provider == "openai" else "max_tokens"
            request[key] = int(block["max_output_tokens"])

        start = time.perf_counter()
        response = _http_post(  # nosec B113
            url, json=request, headers=headers, timeout=self._timeout(provider)
        )
        self._last_latency_ms = int((time.perf_counter() - start) * 1000)
        response.raise_for_status()

        data = response.json()

        usage = data.get("usage") or {}
        self._log_token_usage(
            provider,
            usage.get("prompt_tokens"),
            usage.get("completion_tokens"),
        )

        choice = (data.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content")
        return _require_text(provider, text, choice.get("finish_reason"))

    def generate_anthropic(
        self,
        content: str,
        system_prompt_override: str | None = None,
    ) -> str:
        """
        Shared Anthropic call for commit generation or commit history summarization.
        Uses direct HTTP API instead of the Anthropic SDK.
        """
        url = _endpoint_url(
            self.config["anthropic"], "https://api.anthropic.com", "/v1/messages"
        )
        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.token,
            "anthropic-version": "2023-06-01",
        }

        model = self.config["anthropic"]["model"]
        temperature = _resolve_temperature(
            model, self.config["anthropic"].get("temperature")
        )
        # ``max_output_tokens`` is the canonical config key (consistent
        # naming across providers); ``max_tokens`` is kept for backwards
        # compatibility with existing user configs.
        anthropic_cfg = self.config["anthropic"]
        max_tokens = int(
            anthropic_cfg.get("max_output_tokens")
            or anthropic_cfg.get("max_tokens", 32768)
        )

        log.debug("Using anthropic model '%s'.", model)

        # Anthropic Messages API expects system prompt via the top-level "system" field.
        messages = [{"role": "user", "content": content}]

        request: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": messages,
        }
        if temperature is not None:
            request["temperature"] = temperature

        if system_prompt_override:
            request["system"] = system_prompt_override

        start = time.perf_counter()
        response = _http_post(  # nosec B113
            url, json=request, headers=headers, timeout=self._timeout("anthropic")
        )
        self._last_latency_ms = int((time.perf_counter() - start) * 1000)
        response.raise_for_status()

        data = response.json()

        usage = data.get("usage") or {}
        self._log_token_usage(
            "anthropic",
            usage.get("input_tokens"),
            usage.get("output_tokens"),
        )

        # Newer models think by default, and thinking blocks come first.
        blocks = data.get("content") or []
        text = "".join(block.get("text", "") for block in blocks)
        return _require_text("anthropic", text, data.get("stop_reason"))

    def generate_gemini(
        self,
        content: str,
        system_prompt_override: str | None = None,
    ) -> str:
        """
        Shared Gemini call for commit generation or commit history summarization.
        Uses direct HTTP API instead of the Google SDK.
        """
        model = self.config["gemini"]["model"]
        temperature = _resolve_temperature(
            model, self.config["gemini"].get("temperature")
        )

        log.debug("Using gemini model '%s'.", model)

        url = _endpoint_url(
            self.config["gemini"],
            "https://generativelanguage.googleapis.com",
            f"/v1beta/models/{model}:generateContent",
        )

        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.token,
        }

        text = content
        if system_prompt_override:
            text = f"{system_prompt_override}\n\n{text}"

        generation_config: dict[str, Any] = {}
        if temperature is not None:
            generation_config["temperature"] = temperature
        request = {
            "contents": [{"parts": [{"text": text}]}],
            "generationConfig": generation_config,
        }

        start = time.perf_counter()
        response = _http_post(  # nosec B113
            url, json=request, headers=headers, timeout=self._timeout("gemini")
        )
        self._last_latency_ms = int((time.perf_counter() - start) * 1000)
        response.raise_for_status()

        data = response.json()

        usage = data.get("usageMetadata") or {}
        self._log_token_usage(
            "gemini",
            usage.get("promptTokenCount"),
            usage.get("candidatesTokenCount"),
        )

        # A blocked prompt has no candidates, a blocked or cut off reply no parts.
        candidate = (data.get("candidates") or [{}])[0]
        parts = (candidate.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        reason = candidate.get("finishReason") or (
            data.get("promptFeedback") or {}
        ).get("blockReason")
        return _require_text("gemini", text, reason)

    def _ollama_startup_timeout(self) -> float:
        """Seconds to wait for ``ollama serve`` to come up. Configurable
        per-user since first-load of large models can exceed the default."""
        ollama_cfg = self.config.get("ollama") or {}
        if isinstance(ollama_cfg, dict):
            value = ollama_cfg.get("startup_timeout")
            if isinstance(value, (int, float)) and value > 0:
                return float(value)
        return 8.0

    def _ollama_base_url(self) -> str:
        host = os.environ.get("OLLAMA_HOST", "").strip()
        if not host:
            return "http://localhost:11434"

        # Ollama commonly accepts values like "127.0.0.1:11434" without scheme.
        if "://" not in host:
            host = f"http://{host}"

        return host.rstrip("/")

    def _ollama_is_running(self) -> bool:
        base = self._ollama_base_url()
        for path in ("/api/version", "/api/tags"):
            try:
                r = requests.get(f"{base}{path}", timeout=1)
                if r.status_code == 200:
                    return True
            except requests.RequestException:
                continue
        return False

    def _start_ollama_server_if_needed(self) -> None:
        if self._ollama_is_running():
            return

        base = self._ollama_base_url()
        parsed = urlparse(base)
        hostname = parsed.hostname
        if hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError(
                f"Failed to reach Ollama at {base}. If you set OLLAMA_HOST to a remote host, ensure it is reachable."
            )

        if self._ollama_proc is None or self._ollama_proc.poll() is not None:
            log.info("Ollama is not running; starting 'ollama serve'...")
            popen_kwargs: Dict[str, Any] = {
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "text": True,
            }
            # ``start_new_session`` is POSIX-only; using it on Windows
            # raises ValueError. We need it on POSIX so we can later
            # killpg() the whole process group, but we have no equivalent
            # on Windows — fall back to per-process termination there.
            if sys.platform != "win32":
                popen_kwargs["start_new_session"] = True
            try:
                self._ollama_proc = (
                    subprocess.Popen(  # pylint: disable=consider-using-with
                        ["ollama", "serve"],
                        **popen_kwargs,
                    )
                )
            except OSError as exc:
                raise ValueError("Failed to start Ollama server.") from exc
            self._ollama_started_by_us = True

        startup_timeout = self._ollama_startup_timeout()
        deadline = time.time() + startup_timeout
        while time.time() < deadline:
            if self._ollama_proc is not None and self._ollama_proc.poll() is not None:
                raise ValueError(
                    "Ollama failed to start. Try running `ollama serve` manually to see the error."
                )
            if self._ollama_is_running():
                return
            time.sleep(0.1)

        raise ValueError(
            "Timed out waiting for Ollama to start. Try running `ollama serve` manually."
        )

    def _stop_ollama_server_if_started_by_us(self) -> None:
        if not self._ollama_started_by_us:
            return
        if self._ollama_proc is None:
            return
        if self._ollama_proc.poll() is not None:
            return

        log.info("Stopping Ollama server started by cai...")

        # POSIX: terminate the process group so child workers exit too.
        # Windows: no killpg, just terminate the parent process.
        posix = sys.platform != "win32"
        try:
            if posix:
                os.killpg(self._ollama_proc.pid, signal.SIGTERM)
            else:
                self._ollama_proc.terminate()
        except (ProcessLookupError, PermissionError, OSError):
            try:
                self._ollama_proc.terminate()
            except (ProcessLookupError, OSError):
                return

        try:
            self._ollama_proc.wait(timeout=2)
            log.info("Ollama server stopped successfully.")
        except subprocess.TimeoutExpired:
            try:
                if posix:
                    os.killpg(self._ollama_proc.pid, signal.SIGKILL)
                else:
                    self._ollama_proc.kill()
                log.info("Ollama server killed successfully.")
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    self._ollama_proc.kill()
                    log.info("Ollama server killed successfully (fallback).")
                except (ProcessLookupError, OSError):
                    pass

    def _ensure_ollama_installed(self) -> None:
        if shutil.which("ollama") is None:
            raise ValueError(
                "Ollama is not installed or not on PATH. Install it from https://ollama.com and try again."
            )

    def generate_ollama(
        self,
        content: str,
        system_prompt_override: str | None = None,
    ) -> str:
        """Generate using the local Ollama HTTP API."""
        self._ensure_ollama_installed()
        self._start_ollama_server_if_needed()

        model = self.config["ollama"]["model"]
        temperature = _resolve_temperature(
            model, self.config["ollama"].get("temperature")
        )

        log.debug("Using ollama model '%s'.", model)

        url = f"{self._ollama_base_url()}/api/chat"

        messages: list[dict[str, str]] = []
        if system_prompt_override:
            messages.append({"role": "system", "content": system_prompt_override})
        messages.append({"role": "user", "content": content})

        options: dict[str, Any] = {}
        if temperature is not None:
            options["temperature"] = temperature
        request: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "options": options,
        }

        start = time.perf_counter()
        try:
            response = _http_post(  # nosec B113
                url, json=request, timeout=self._timeout("ollama")
            )
        except requests.RequestException as exc:
            raise ValueError(
                "Failed to reach Ollama. Ensure it is running (try: `ollama serve`)."
            ) from exc
        self._last_latency_ms = int((time.perf_counter() - start) * 1000)

        try:
            response.raise_for_status()
        except requests.RequestException as exc:
            # Try to surface Ollama's error message if possible.
            err = ""
            try:
                err = str(response.json().get("error", "")).strip()
            except ValueError:
                err = response.text.strip()
            suffix = f" ({err})" if err else ""
            raise ValueError(
                f"Ollama request failed with HTTP {response.status_code}{suffix}."
            ) from exc

        data = response.json()

        # Extract token usage from Ollama response
        self._log_token_usage(
            "ollama",
            data.get("prompt_eval_count") if isinstance(data, dict) else None,
            data.get("eval_count") if isinstance(data, dict) else None,
        )

        # /api/chat format
        if isinstance(data, dict) and isinstance(data.get("message"), dict):
            out = str(data["message"].get("content", "")).strip()
            if out:
                return out

        # /api/generate fallback format (some setups proxy this endpoint)
        out = str(data.get("response", "")).strip() if isinstance(data, dict) else ""
        if out:
            return out

        raise ValueError("Ollama returned an empty response.")

    # ---------------------------
    # LANGUAGE HELPER
    # ---------------------------

    def _language_name(self, lang_code: str, allowed_languages: dict[str, str]) -> str:
        return allowed_languages.get(lang_code, "English")
