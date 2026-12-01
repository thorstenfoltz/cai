"""
CLI entry point for git-cai-cli.
"""

import logging

import typer
from git_cai_cli.cli.helptext import print_help_and_exit
from git_cai_cli.cli.modes import resolve_mode, validate_options
from git_cai_cli.main import run

log = logging.getLogger(__name__)

app = typer.Typer(add_completion=False, help=None, no_args_is_help=False)


@app.callback(invoke_without_command=True)
def callback(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    version: bool = typer.Option(
        False, "-v", "--version", help="Show version", is_eager=True
    ),
    help_flag: bool = typer.Option(
        False, "-h", "--help", help="Show help", is_eager=True
    ),
    install_completion: bool = typer.Option(
        False,
        "--install-completion",
        "-i",
        help="Install shell completion for git-cai",
        is_eager=True,
    ),
    # Called by the installed completion scripts on TAB after --provider.
    complete_providers: bool = typer.Option(
        False, "--complete-providers", hidden=True, is_eager=True
    ),
    amend: bool = typer.Option(
        False, "-A", "--amend", help="Regenerate and amend the last commit message"
    ),
    branch_context: bool | None = typer.Option(
        None,
        "--branch/--no-branch",
        "-b",
        help="Include current branch name as context for the LLM. Use --no-branch to explicitly disable when the persisted config has it enabled.",
    ),
    changelog: bool = typer.Option(
        False,
        "-N",
        "--changelog",
        help="Generate a Keep a Changelog 'Unreleased' section from commits since the last tag.",
    ),
    conventional: bool | None = typer.Option(
        None,
        "--conventional/--no-conventional",
        "-C",
        help="Use Conventional Commits format (type(scope): description). Use --no-conventional to explicitly disable when the persisted config has it enabled.",
    ),
    crazy: bool = typer.Option(
        False, "-c", "--crazy", help="Commit immediately without opening editor"
    ),
    enable_debug: bool = typer.Option(
        False, "--debug", "-d", help="Enable debug logging"
    ),
    explain: bool = typer.Option(
        False,
        "-D",
        "--explain",
        help="Explain a staged diff (or a given commit hash) in plain prose. Read-only.",
    ),
    generate_config: bool = typer.Option(
        False,
        "-g",
        "--generate-config",
        help="Generate default cai_config.yml in the current directory",
    ),
    generate_prompts: bool = typer.Option(
        False,
        "-p",
        "--generate-prompts",
        help="Generate default commit/squash prompt files in the current directory",
    ),
    list_flag: bool = typer.Option(
        False,
        "--list",
        "-l",
        help="List information (e.g. languages, styles, providers, config)",
    ),
    list_arg: str = typer.Argument(
        None, help="Optional argument for --list or --squash (see docs)"
    ),
    stage_tracked: bool = typer.Option(
        False, "--all", "-a", help="Stage all tracked files"
    ),
    split: bool = typer.Option(
        False,
        "-w",
        "--split",
        help="Suggest how to break the staged change into several logical commits (advisory).",
    ),
    squash: bool = typer.Option(
        False, "--squash", "-s", help="Squash commits on this branch"
    ),
    pr: bool = typer.Option(
        False,
        "--PR",
        "-r",
        help="Generate a Pull Request description from the commits on this branch",
    ),
    base: str = typer.Option(
        None,
        "--base",
        help="Explicit base branch for --PR (overrides auto-detection)",
    ),
    update: bool = typer.Option(False, "--update", "-u", help="Check for updates"),
    release: bool = typer.Option(
        False,
        "-R",
        "--release",
        help="Print release notes grouped by change type, plus a suggested version.",
    ),
    set_config: str = typer.Option(
        None,
        "-S",
        "--set",
        help="Set a config value in repo config (key=value). Requires existing repo config.",
    ),
    set_home: str = typer.Option(
        None,
        "-H",
        "--set-home",
        help="Set a config value in home config (key=value). Always targets ~/.config/cai/.",
    ),
    provider: str = typer.Option(
        None, "--provider", "-P", help="Override LLM provider for this invocation"
    ),
    model: str = typer.Option(
        None, "--model", "-m", help="Override model (requires --provider)"
    ),
    context: str = typer.Option(
        None,
        "-x",
        "--context",
        help="Extra context for the LLM (e.g. ticket number, reason for change)",
    ),
    time_flag: bool = typer.Option(
        False, "--time", "-t", help="Measure and log generation time"
    ),
    timeout: int = typer.Option(
        None,
        "-T",
        "--timeout",
        help="HTTP timeout in seconds for this invocation (overrides config; default 30).",
    ),
    full_files: bool | None = typer.Option(
        None,
        "--full-files/--no-full-files",
        "-F",
        help="Send the full contents of affected files alongside the diff. Use --no-full-files to explicitly disable when the persisted config has it enabled.",
    ),
    files: list[str] = typer.Option(
        None,
        "-f",
        "--files",
        help="Limit the diff (and full-file content, if enabled) to these paths. Repeat for multiple files.",
    ),
    sql: str = typer.Option(
        None,
        "--sql",
        "-q",
        help="Override stats writing for this run: --sql true / --sql false. Wins over the persisted `stats` config.",
    ),
    stats: bool = typer.Option(
        False,
        "--stats",
        "-z",
        help="Show local-only usage analytics (commits per provider, token totals, latency).",
    ),
    stats_since: str = typer.Option(
        None,
        "--since",
        help="Filter --stats to events on or after this date (YYYY-MM-DD).",
    ),
    stats_json: bool = typer.Option(
        False,
        "--json",
        help="Render --stats output as JSON instead of text.",
    ),
    stats_reset: bool = typer.Option(
        False,
        "--reset-stats",
        help="Delete all rows from the local stats DB.",
    ),
    init: bool = typer.Option(
        False,
        "--init",
        "-I",
        help="Interactive setup wizard: writes ~/.config/cai/cai_config.yml and tokens.yml.",
    ),
    signoff: bool | None = typer.Option(
        None,
        "--signoff/--no-signoff",
        "-o",
        help="Append a `Signed-off-by:` trailer using git user.name/user.email. Use --no-signoff to disable when the persisted config has it enabled.",
    ),
    branch_trailer: bool | None = typer.Option(
        None,
        "--branch-trailer/--no-branch-trailer",
        "-j",
        help="Append a `Branch:` trailer with the current branch name (before any sign-off). Use --no-branch-trailer to disable when the persisted config has it enabled.",
    ),
    print_only: bool = typer.Option(
        False,
        "--print",
        help="Generate the commit message, print it to stdout, and exit without committing.",
    ),
    temperature: float = typer.Option(
        None,
        "-E",
        "--temperature",
        help="Override the active provider's sampling temperature for this invocation.",
    ),
    style: str = typer.Option(
        None,
        "-y",
        "--style",
        help="Override the commit message style for this invocation (e.g. funny, neutral, none).",
    ),
    language: str = typer.Option(
        None,
        "-L",
        "--language",
        help="Override the commit message language code for this invocation (e.g. de, fr, none).",
    ),
    emoji: bool | None = typer.Option(
        None,
        "-e",
        "--emoji/--no-emoji",
        help="Override emoji usage for this invocation. Use --no-emoji to disable when config enables it.",
    ),
    check: bool = typer.Option(
        False,
        "-k",
        "--check",
        help="Run configuration diagnostics (offline). Add --ping for a live provider probe.",
    ),
    ping: bool = typer.Option(
        False,
        "-n",
        "--ping",
        help="With --check, also send a tiny request to the active provider to confirm reachability.",
    ),
    allow_secrets: bool = typer.Option(
        False,
        "-B",
        "--allow-secrets",
        help="Bypass the local secret scan and send the diff even if a likely secret is detected.",
    ),
    subscription: bool | None = typer.Option(
        None,
        "--subscription/--no-subscription",
        "-U/-K",
        help="Use the Claude, OpenAI or Copilot subscription through its CLI instead of the API. Use --no-subscription to force the API when the persisted config enables it.",
    ),
):
    """
    CLI entry point for git-cai-cli.
    """
    if help_flag:
        print_help_and_exit()

    if version:
        from git_cai_cli._version import __version__

        typer.echo(f"cai version: {__version__}")
        raise typer.Exit()

    if complete_providers:
        from git_cai_cli.core.config import completion_provider_names

        typer.echo("\n".join(completion_provider_names()))
        raise typer.Exit()

    if install_completion:
        from git_cai_cli.core.completion import install_completion as do_install

        do_install()
        raise typer.Exit()

    mode = resolve_mode(
        amend=amend,
        changelog=changelog,
        check=check,
        explain=explain,
        init=init,
        list_flag=list_flag,
        pr=pr,
        release=release,
        split=split,
        squash=squash,
        stats=stats,
        update=update,
    )

    if ping and not check:
        typer.echo("Error: --ping is only valid together with --check.", err=True)
        raise typer.Exit(code=1)

    sql_override: bool | None = None
    if sql is not None:
        normalized = sql.strip().lower()
        if normalized in ("true", "1", "yes", "on"):
            sql_override = True
        elif normalized in ("false", "0", "no", "off"):
            sql_override = False
        else:
            typer.echo(f"Error: --sql expects true/false, got {sql!r}.", err=True)
            raise typer.Exit(code=1)

    validate_options(
        mode=mode,
        stage_tracked=stage_tracked,
        enable_debug=enable_debug,
        help_flag=help_flag,
        version_flag=version,
        provider_override=provider,
        model_override=model,
        time_flag=time_flag,
        context=context,
        files=files,
        print_only=print_only,
        crazy=crazy,
    )

    if generate_config:
        from git_cai_cli.core.options import CliManager

        manager = CliManager(package_name="git-cai-cli")

        try:
            manager.generate_config_here()
            typer.echo("cai_config.yml created in current directory.")
        except RuntimeError as e:
            typer.echo(f"Error: {e}", err=True)
            raise typer.Exit(code=1)

        raise typer.Exit()

    if generate_prompts:
        from git_cai_cli.core.options import CliManager

        manager = CliManager(package_name="git-cai-cli")

        try:
            manager.generate_prompts_here()
            typer.echo(
                "commit_prompt.md, squash_prompt.md, full_files_prompt.md, "
                "and pr_prompt.md created in current directory."
            )
        except RuntimeError as e:
            typer.echo(f"Error: {e}", err=True)
            raise typer.Exit(code=1)

        raise typer.Exit()

    if set_config or set_home:
        from git_cai_cli.core.config import set_config_value
        from git_cai_cli.main import configure_logging

        configure_logging(enable_debug)

        raw = set_home if set_home else set_config
        force_home = set_home is not None

        if "=" not in raw:
            log.error("Invalid format: expected key=value, got '%s'", raw)
            raise typer.Exit(code=1)

        key, value = raw.split("=", 1)

        try:
            target = set_config_value(key, value, force_home=force_home)
            log.info("Configuration updated: %s = %s in %s", key, value, target)
        except ValueError as e:
            log.error("Failed to set config: %s", e)
            raise typer.Exit(code=1)

        raise typer.Exit()

    run(
        mode=mode,
        enable_debug=enable_debug,
        list_arg=list_arg,
        stage_tracked=stage_tracked,
        conventional=conventional,
        branch_context=branch_context,
        crazy=crazy,
        provider_override=provider,
        model_override=model,
        time_flag=time_flag,
        context=context,
        timeout_override=timeout,
        full_files_override=full_files,
        files_override=files,
        base_override=base,
        sql_override=sql_override,
        stats_since=stats_since,
        stats_json=stats_json,
        stats_reset=stats_reset,
        signoff=signoff,
        branch_trailer=branch_trailer,
        print_only=print_only,
        temperature_override=temperature,
        style_override=style,
        language_override=language,
        emoji_override=emoji,
        live_check=ping,
        allow_secrets=allow_secrets,
        subscription_override=subscription,
    )


if __name__ == "__main__":
    app()
