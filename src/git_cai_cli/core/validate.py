"""
Validation utilities for configuration settings
"""

import logging
from typing import Any
from urllib.parse import urlparse

import requests
from git_cai_cli.core.secrets import SecretLeakError

log = logging.getLogger(__name__)

_AUTH_STATUS_CODES = frozenset({401, 403})
_RATE_LIMIT_STATUS_CODES = frozenset({429})

# Every top-level (non-provider) config key git-cai understands. Anything
# here must also exist in ``DEFAULT_CONFIG`` so that ``git cai -g`` writes
# it out; ``test_config.py`` asserts the two stay in sync.
ALLOWED_GLOBAL_KEYS = frozenset(
    {
        "branch_context",
        "conventional",
        "language",
        "default",
        "subscription",
        "style",
        "emoji",
        "load_tokens_from",
        "prompt_file",
        "squash_prompt_file",
        "full_files_prompt_file",
        "token_logging",
        "measure_time",
        "timeout",
        "full_files",
        "max_diff_bytes",
        "pr_to_file",
        "pr_file_name",
        "pr_prompt_file",
        "explain_prompt_file",
        "split_prompt_file",
        "changelog_prompt_file",
        "changelog_to_file",
        "changelog_file_name",
        "release_prompt_file",
        "stats",
        "stats_db_path",
        "signoff",
        "branch_trailer",
        "secret_scan",
        "secret_scan_exclude",
    }
)


def _extract_api_error_message(response: requests.Response | None) -> str:
    """Best-effort extraction of an upstream API error body's human message.

    Most providers return JSON like ``{"error": {"message": "...", ...}}``
    or ``{"error": "..."}``. Falls back to the raw text body if the JSON
    can't be parsed. Returns an empty string on any failure.
    """
    if response is None:
        return ""
    try:
        payload = response.json()
    except (ValueError, requests.exceptions.JSONDecodeError):
        text = (response.text or "").strip()
        return text[:500]

    err = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(err, dict):
        msg = err.get("message") or err.get("type") or ""
        return str(msg).strip()
    if isinstance(err, str):
        return err.strip()
    return ""


def _validate_config_keys(config: dict[str, Any], reference: dict[str, Any]) -> None:
    """
    Validate configuration structure.

    Rules:
    - Only global keys (language, default, style, emoji) are validated explicitly
    - At least one provider block must be present
    - Each provider block must define 'model' ('temperature' is optional)
    - Unknown top-level keys are rejected, except mappings with a
      ``base_url`` (custom OpenAI compatible providers)
    """
    log.debug("Validating configuration keys")

    allowed_global_keys = set(ALLOWED_GLOBAL_KEYS)
    # Internal escape-hatch keys: accepted if a user sets them, but never
    # reported as "missing" — they aren't part of the documented surface.
    internal_only_keys = {"stats_db_path", "secret_scan_exclude"}
    allowed_provider_keys = set(reference.keys()) - allowed_global_keys
    # Custom OpenAI compatible providers: any extra mapping with a base_url.
    allowed_provider_keys |= {
        key
        for key, value in config.items()
        if key not in allowed_global_keys
        and isinstance(value, dict)
        and "base_url" in value
    }

    config_keys = set(config.keys())

    # Reject unknown top-level keys
    unknown_keys = config_keys - allowed_global_keys - allowed_provider_keys
    if unknown_keys:
        log.error("Unknown config keys detected: %s", ", ".join(sorted(unknown_keys)))
        raise KeyError("Unknown config keys: " + ", ".join(sorted(unknown_keys)))

    # Info on missing global keys (non-fatal; defaults or global config will be used)
    missing_globals = allowed_global_keys - config_keys - internal_only_keys
    if missing_globals:
        log.info(
            "Config does not define: %s. Global or default values will be used.",
            ", ".join(sorted(missing_globals)),
        )

    # Validate provider blocks
    provider_keys = config_keys & allowed_provider_keys

    if not provider_keys:
        log.error("No provider configuration found")
        raise KeyError("At least one provider configuration must be defined")

    for provider in sorted(provider_keys):
        provider_block = config.get(provider)

        if not isinstance(provider_block, dict):
            log.error("Provider '%s' configuration must be a mapping", provider)
            raise KeyError("Provider '" + provider + "' must be a mapping")

        missing_provider_keys = {"model"} - provider_block.keys()
        if missing_provider_keys:
            log.error(
                "Provider '%s' missing required keys: %s",
                provider,
                ", ".join(sorted(missing_provider_keys)),
            )
            raise KeyError(
                "Provider '"
                + provider
                + "' missing required keys: "
                + ", ".join(sorted(missing_provider_keys))
            )

        if "base_url" in provider_block:
            base_url = provider_block["base_url"]
            parsed = urlparse(base_url) if isinstance(base_url, str) else None
            if (
                not parsed
                or parsed.scheme not in ("http", "https")
                or not parsed.netloc
            ):
                log.error("Provider '%s' has an invalid base_url", provider)
                raise KeyError(
                    "Provider '"
                    + provider
                    + "' base_url must be an http(s) URL, got: "
                    + repr(base_url)
                )

    log.debug("Configuration key validation completed successfully")


def _validate_language(config: dict[str, Any], allowed_languages: set[str]) -> str:
    """Validate the configured language code.

    - Returns an allowed language code.
    - Returns "none" if language injection should be disabled.

    Notes:
    - Missing/invalid values fall back to a *supported* default language ("en" if
      available, otherwise the first language in the allowed set).
    """

    if not allowed_languages:
        raise ValueError("allowed_languages must not be empty")

    lang_code = config.get("language")

    # Only treat explicit YAML null as "none". Missing key should fall back.
    if "language" in config and lang_code is None:
        log.info("Language set to None — language instruction disabled in prompt.")
        return "none"

    if isinstance(lang_code, str) and lang_code.strip().lower() == "none":
        log.info("Language set to 'none' — language instruction disabled in prompt.")
        return "none"

    fallback = "en" if "en" in allowed_languages else sorted(allowed_languages)[0]

    if not isinstance(lang_code, str) or not lang_code.strip():
        log.warning(
            "Language code '%s' is not supported. Falling back to '%s'.",
            lang_code,
            fallback,
        )
        return fallback

    normalized = lang_code.strip().lower()
    if normalized not in allowed_languages:
        log.warning(
            "Language code '%s' is not supported. Falling back to '%s'.",
            normalized,
            fallback,
        )
        return fallback

    return normalized


def _validate_llm_call(
    fn,
    *args,
    token: str | None,
    requires_token: bool = True,
    **kwargs,
) -> Any:
    """
    Executes an LLM call and converts request failures into ``ValueError``
    with a user-facing message, the only exception callers handle.
    """
    if requires_token and (not token or not token.strip()):
        log.error("LLM API token is missing.")
        log.error(
            "If this is the first run after installation, this is expected. Please configure your API key."
            " Perhaps your chosen model is not able to use certain settings. Run in debug mode for more details."
        )
        raise ValueError("API token is missing. Please configure your API key.")

    try:
        return fn(*args, **kwargs)

    except SecretLeakError:
        # A local secret-scan block is a user-facing decision, not an LLM
        # failure — let the caller handle the confirm/abort flow.
        raise

    except requests.HTTPError as exc:
        response = exc.response
        status = response.status_code if response is not None else None
        api_msg = _extract_api_error_message(response)

        if status in _AUTH_STATUS_CODES:
            log.error(
                "LLM authentication failed (HTTP %s)%s",
                status,
                f": {api_msg}" if api_msg else ".",
            )
            raise ValueError(
                f"API token is invalid or not authorized (HTTP {status}). "
                f"{api_msg or 'Please check your API key and its permissions.'}"
            ) from None

        if status in _RATE_LIMIT_STATUS_CODES:
            log.error(
                "LLM rate limit hit (HTTP %s)%s",
                status,
                f": {api_msg}" if api_msg else ".",
            )
            raise ValueError(
                f"Rate limit exceeded (HTTP {status}). "
                f"{api_msg or 'Please wait a minute and retry.'}"
            ) from None

        log.exception("LLM call failed (HTTP %s).", status)
        raise ValueError(
            f"LLM call failed (HTTP {status})."
            + (f" Upstream message: {api_msg}" if api_msg else "")
        ) from None

    except requests.ConnectionError as exc:
        log.debug("Connection failed.", exc_info=True)
        raise ValueError(
            "Could not reach the provider. Please check your internet connection "
            "and the 'base_url' in cai_config.yml, if you set one."
        ) from exc

    except requests.Timeout as exc:
        log.debug("Request timed out.", exc_info=True)
        raise ValueError(
            "The provider did not answer in time. Allow more time with --timeout "
            "or 'timeout' in cai_config.yml."
        ) from exc

    except requests.RequestException as exc:
        log.debug("Request failed.", exc_info=True)
        raise ValueError(f"LLM call failed: {exc}") from exc

    except ValueError:
        # Already worded for the user (empty reply, subscription errors), a
        # traceback would only bury it.
        log.debug("LLM call failed.", exc_info=True)
        raise

    except Exception:
        # Unexpected non-HTTP error — log and re-raise so debug mode users
        # see the full stack with its original traceback.
        log.exception("Unexpected error during LLM execution.")
        raise


def _validate_style(style: str | None) -> str:
    """
    Validate the commit message tone style.

    Allowed styles:
        - professional : "Refactor logging module to improve reliability."
        - neutral      : "Fix typo in configuration loader."
        - friendly     : "Hey! Just cleaned up the config parsing."
        - funny        : "Fixed the bug that was hiding like a ninja in our config."
        - excited      : "Amazing update! The config loader is now super fast!"
        - sarcastic    : "Oh look, another config bug. Shocking, right?"
        - apologetic   : "Sorry, my bad — this commit fixes the config error."
        - academic     : "This commit introduces a revised configuration parser based on robust principles."
        - None         : "No style instruction will be included in the prompt, allowing the model to choose its own tone".

    Parameters
    ----------
    style : str
        The tone style to validate.

    Returns
    -------
    str
        The validated style.

    Raises
    ------
    ValueError
        If the style is empty or not in the allowed list.
    """

    allowed_styles = {
        "professional",
        "neutral",
        "friendly",
        "funny",
        "excited",
        "sarcastic",
        "apologetic",
        "academic",
    }

    if style is None:
        log.info("Style set to None — style instruction disabled in prompt.")
        return "none"

    if not style or not isinstance(style, str):
        raise ValueError(
            f"Style must be a non-empty string. Allowed styles: {', '.join(sorted(allowed_styles))}, none"
        )

    normalized = style.lower().strip()

    if normalized == "none":
        log.info("Style set to 'none' — style instruction disabled in prompt.")
        return "none"

    if normalized not in allowed_styles:
        raise ValueError(
            f"Invalid style '{style}'. Allowed styles: {', '.join(sorted(allowed_styles))}, none"
        )

    log.info("Using style: %s", normalized)
    return normalized
