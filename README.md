# cai

![Python](https://img.shields.io/pypi/pyversions/git-cai-cli)
[![MegaLinter](https://img.shields.io/github/actions/workflow/status/thorstenfoltz/cai/python-tests.yml?label=MegaLinter)](https://github.com/thorstenfoltz/cai/actions/workflows/python-tests.yml)
![License](https://img.shields.io/github/license/thorstenfoltz/cai?label=License)
[![CI](https://img.shields.io/github/actions/workflow/status/thorstenfoltz/cai/python-tests.yml?label=Tests)](https://github.com/thorstenfoltz/cai/actions/workflows/python-tests.yml)

cai is a Git extension that automates the creation of commit messages.  
Simply run `git cai` to generate a meaningful, context-aware commit message based on the changes in your repository.

cai uses a Large Language Model (LLM) to analyse diffs and new files, producing concise and informative commit messages.

Currently supported providers:

- OpenAI
- Gemini
- Anthropic
- Groq
- xAI
- Mistral
- DeepSeek
- Ollama (local)
- GitHub Copilot (subscription only)
- Any OpenAI compatible API (OpenRouter, Together, Cerebras, LM Studio, vLLM, llama.cpp, LiteLLM, ...) via `base_url`

Anthropic and OpenAI can also run on a Claude or ChatGPT subscription instead of an API key.

---

## Prerequisites

- Python 3.11 or higher
- [pipx](https://pypi.org/project/pipx/)
- Either:
  - Ollama installed and running locally, or
  - A local OpenAI compatible server such as LM Studio or vLLM, or
  - A Claude, ChatGPT or GitHub Copilot subscription with the command line tool of the vendor installed and logged in, or
  - An API key for at least one of the following providers:
  - OpenAI
  - Gemini (free tier available)
  - Anthropic
  - Groq (free tier available)
  - xAI
  - Mistral
  - DeepSeek

---

## Features

- Automatically detects added, modified, and deleted files
- Generates meaningful, context-aware commit messages using an LLM
- Seamless integration with Git
- Supports multiple LLM providers and models, plus any OpenAI compatible endpoint
- Claude, ChatGPT or GitHub Copilot subscription instead of an API key (`--subscription`)
- Global configuration with per-repository overrides
- Interactive `--init` wizard for first-time setup (provider, token, language, style)
- Repository-specific language, style, and model selection
- Amend mode refines the existing commit message instead of regenerating it from scratch, preserving trailers and intent
- Conventional Commits format support
- `Signed-off-by:` (DCO) trailer support via `--signoff`
- Optional `Branch:` trailer with the current branch name via `--branch-trailer`
- `--print` mode that emits the generated message to stdout for scripting
- Change configuration from the command line
- Optional commit squashing with automatic summary generation (all, last N, or up to a specific commit)
- Pull Request description generator (`--PR`) that summarizes the commits between the current branch and its base
- Read only helpers that never commit: explain a change in prose (`--explain`), suggest how to split a staged change (`--split`), generate a Keep a Changelog section (`--changelog`) and release notes (`--release`) from the commits since the last tag
- List providers, models, active config, and file paths
- Token usage logging for API calls
- Branch name as LLM context
- Extra context for the LLM
- Per-invocation overrides for temperature, style, language, and emoji
- Optional large-diff guard (`max_diff_bytes`) that truncates oversized diffs before sending
- Generation time measurement
- Local-only usage analytics (per-provider commits, tokens, latency) with opt-in SQLite storage
- Shell completion for bash, zsh, and fish (including custom providers from your config)
- Local secret scan that blocks the diff before it reaches the provider when likely credentials are detected
- Configuration doctor (`--check`) that validates your setup offline, with an optional live provider probe (`--ping`)
- Mixed code and documentation diffs are classified by the functional change rather than mislabelled as docs

---

## Installation

Install cai using pipx:

```sh
pipx install git-cai-cli
```

Ensure that pipx binaries are available in your PATH:

```sh
pipx ensurepath
```

**Restart your shell after installation.**

If you are running Arch Linux or an Arch-based distribution such as EndeavourOS, CachyOS, etc.,
you can install the package from the AUR using a package manager like Paru.

```sh
paru -S cai
```

---

## Usage

Once installed, cai works like a standard Git command:

```sh
git cai
```

cai uses the output of `git diff` to generate a commit message or, if optional, with the complete file content.
The generated message is opened in your configured Git editor, allowing you to review or edit it before committing.

In short: it behaves like `git commit`, but the commit message is pre-filled.

### Ignoring files

To exclude specific files or directories from being considered when generating commit messages, create a `.caiignore` file in the root of your repository.

- Files listed in `.gitignore` are **always excluded**
- `.caiignore` is intended for tracked files that should **not** influence commit messages

The syntax is identical to `.gitignore`. It applies to every mode that sends a
diff, including `--amend`, `--explain` and `--split`.

---

## Configuration

The fastest way to get started is the interactive wizard:

```sh
git cai --init     # or: git cai -I
```

It asks for a default provider, language, style, and emoji preference,
and for Claude and OpenAI whether to use a subscription. It then collects
the API key if one is needed (input is hidden while you type). The wizard
writes `~/.config/cai/cai_config.yml` and, for providers that need one,
`~/.config/cai/tokens.yml` with mode `0600`. Existing entries for other
providers in `tokens.yml` are preserved. `--init` only writes home-scope
files — use `-g` / `--generate-config` to bootstrap a repo-level config.

On first execution, cai automatically creates the base configuration in your home directory.

- Global configuration:  
  ~/.config/cai/cai_config.yml

- API tokens:  
  ~/.config/cai/tokens.yml

It also creates three Markdown prompt files:

- Default commit prompt:  
  ~/.config/cai/commit_prompt.md
- Default squash prompt:  
  ~/.config/cai/squash_prompt.md
- Default full-files prompt (used with `-F` / `--full-files`):  
  ~/.config/cai/full_files_prompt.md

Don't be scared the first run will show an error. It only misses a token.
Add your provider API keys to `tokens.yml`. Once configured, cai will reuse them automatically.
Optional for each repository a file containing tokens can be set.
Set your preferred LLM in `cai_config.yml` (Anthropic by default).

If you want to use Ollama, install it, set `default: ollama` and configure the `ollama:` block (model/temperature). Ollama is automatically started when used.

### Custom OpenAI compatible providers

Any service speaking the OpenAI `/chat/completions` API can be added as a provider.
Pick a name, add a block with `base_url` and `model`, and set `default:` to that name:

```yaml
default: openrouter
openrouter:
  base_url: https://openrouter.ai/api/v1
  model: meta-llama/llama-3.3-70b-instruct:free
lmstudio:
  base_url: http://localhost:1234/v1
  model: qwen2.5-coder
  requires_token: false
```

The API key goes into `tokens.yml` under the same name (`openrouter: sk-or-...`).
With `requires_token: false` no key is needed. `/chat/completions` is appended to
`base_url` unless it is already there. The name works with `-P` / `--provider`
and shows up in `git cai -l provider` and shell completion.

### Subscription instead of an API key

A Claude, OpenAI (ChatGPT) or GitHub Copilot subscription can be used instead
of an API token. cai then calls the official command line tool of the vendor,
which must be installed and logged in:

| Provider    | Command   | Log in with         |
|-------------|-----------|---------------------|
| `anthropic` | `claude`  | `claude auth login` |
| `openai`    | `codex`   | `codex login`       |
| `copilot`   | `copilot` | `copilot login`     |

```sh
git cai -H subscription=true     # enable persistently in the home config
git cai -U                       # use the subscription for this run
git cai -U -P openai             # with another provider
git cai -P copilot               # Copilot always uses the subscription
git cai -K                       # use the API for this run despite subscription: true
```

`copilot` has no API, so it always uses the subscription and `-K` is an error
for it. Providers without a subscription ignore `subscription: true`, but `-U`
with them is an error. If the command is not installed, cai stops and explains
how to install it; it never switches to the API or to another provider on its
own. API credentials in the environment (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`,
`CODEX_API_KEY`, `COPILOT_PROVIDER_*`) are hidden from the command, so the API
account is not billed. `temperature`, `base_url` and `max_output_tokens` do not
apply, the secret scan stays active, and every request counts against the usage
limits of the subscription.

### Custom prompts (Markdown)

The generated commit message is guided by prompt files.

- By default, `cai_config.yml` points to the auto-created prompt files in `~/.config/cai/`.
- To use your own prompts in a repository, generate templates at the root of the repository:

```sh
git cai -p
```

This creates:

- `commit_prompt.md`
- `squash_prompt.md`
- `pr_prompt.md`
- `full_files_prompt.md`
  so the LLM knows the full working-tree contents of each changed file are
  attached and can reason about *why* each edit was made, not just what
  the diff shows.

Then set `prompt_file`, `squash_prompt_file`, `pr_prompt_file`, and/or `full_files_prompt_file` in your `cai_config.yml` (also repo) to point to those files.

### Repository-specific configuration

Each repository can be configured independently.

If a `cai_config.yml` file exists in the root of a repository, cai will use it instead of the global configuration.  
This allows different projects to use different providers, models, languages, and styles.

Examples of per-repository customization:

- Different LLM providers or models
- Different commit message languages
- Different writing styles or tones
- Emojis enabled or disabled per project

To create a repository-specific configuration:

```sh
cp ~/.config/cai/cai_config.yml .
```

Modify the copied file as needed.
As an alternative execute:

```sh
git cai -g
```

### Available configuration options

Every config file cai generates (first run, `git cai -g`, `git cai --init`) lists all of these settings with a short comment above each one. `-S` and `-H` keep those comments when they rewrite the file; comments you add yourself are not kept.

- `default` – default LLM provider
- `subscription` – use the Claude, OpenAI or Copilot subscription through the command line tool of the vendor instead of the API; default `false`. Ignored by providers without a subscription
- `model` – model to use for the selected provider  
  (note: not all models may be compatible)
- `temperature` – controls how creative the generated messages are
- `language` – language used for commit messages
- `style` – tone or style of the commit message
- `emoji` – enable or disable emojis
- `load_tokens_from` – path to the file where API tokens are stored
- `base_url` – per provider block: endpoint of a custom OpenAI compatible provider, or a proxy/gateway for a built in one.
OpenAI style providers include the version (`https://gateway.example/v1`); `anthropic` and `gemini` take the host without it (`https://gateway.example`)
- `requires_token` – per provider block: set to `false` for custom providers that need no API key; default `true`
- `max_output_tokens` – per provider block: cap on the reply length for Anthropic and OpenAI compatible providers; only sent when set
- `timeout` (per provider) – per provider block: HTTP timeout in seconds for that provider, overriding the global `timeout` (`ollama` defaults to `300`, `gemini` and `copilot` to `60`)
- `startup_timeout` – `ollama` block only: seconds to wait for `ollama serve` to come up when cai starts it itself (default `8`)
- `prompt_file` - path to the file where the prompt for the commit is stored
- `squash_prompt_file` - path to the file where the prompt for the squash is stored
- `full_files_prompt_file` - path to the prompt used when `-F` / `--full-files` attaches full file contents
- `full_files` – attach always the full working-tree contents of affected files alongside the diff
- `max_diff_bytes` – maximum size (in UTF-8 bytes) of the diff/commit-log sent to the LLM; oversized input is truncated with a marker. `0` (default) means no limit
- `timeout` – HTTP timeout for LLM calls in seconds
- `branch_context` – include current branch name as LLM context
- `conventional` – use Conventional Commits format
- `token_logging` – log token usage after each LLM call
- `measure_time` – log generation time
- `pr_to_file` – when `--PR` is used, write the generated description to a Markdown file in the repo root instead of stdout (default `false`)
- `pr_file_name` – filename used when `pr_to_file` is `true` (default `PR_DESCRIPTION.md`)
- `pr_prompt_file` – optional path to a custom Markdown prompt for `--PR` (falls back to `~/.config/cai/pr_prompt.md`, then a built-in default)
- `explain_prompt_file` – custom prompt for `--explain`, which describes a change (the staged diff or a given commit) in plain prose without committing. Empty uses `~/.config/cai/explain_prompt.md` if present, otherwise the built in prompt
- `split_prompt_file` – custom prompt for `--split`, which suggests how to break a large staged change into several smaller commits. Empty uses `~/.config/cai/split_prompt.md` if present, otherwise the built in prompt
- `changelog_prompt_file` – custom prompt for `--changelog`, which writes a Keep a Changelog section (Added, Changed, Fixed, …) from the commits since the last tag. Empty uses `~/.config/cai/changelog_prompt.md` if present, otherwise the built in prompt
- `changelog_to_file` – write the `--changelog` output into the changelog file in the repo root instead of printing it; the new section goes on top, existing content stays below (default `false`)
- `changelog_file_name` – name of that changelog file, used when `changelog_to_file` is `true` (default `CHANGELOG.md`)
- `release_prompt_file` – custom prompt for `--release`, which writes release notes grouped by change type (Features, Bug fixes, …) from the commits since the last tag. Empty uses `~/.config/cai/release_prompt.md` if present, otherwise the built in prompt
- `stats` – opt in to local-only usage analytics (per-run row in a SQLite DB at `~/.local/share/git-cai/stats.db`); default `false`.
No diff content, commit messages, or file paths are stored — only metadata (provider, model, kind, repo name, token counts, latency, settings)
- `stats_db_path` – custom location of the stats database; empty (default) means `$XDG_DATA_HOME/git-cai/stats.db`, usually `~/.local/share/git-cai/stats.db`
- `signoff` – append a `Signed-off-by:` trailer (built from git `user.name` / `user.email`) to every commit message; default `false`
- `branch_trailer` – append a `Branch: <name>` trailer with the current branch name, placed above any sign-off; default `false`
- `secret_scan` – scan the outgoing diff for likely secrets and ask before sending; default `true`. Bypass once with `-B` / `--allow-secrets`,
or disable entirely by setting it to `false`. Skipped for tokenless providers (Ollama), where nothing leaves the machine.
Custom providers are always scanned, even with `requires_token: false`, since the diff may leave the machine
- `secret_scan_exclude` – list of repo relative paths (gitignore patterns, like `.caiignore`) that are still sent to the LLM but skipped by the secret scan; useful for test fixtures that trigger false alarms. Default empty

---

## CLI

In addition to `git cai`, the following options are available:

- `-A`, `--amend` – refine the last commit message against its diff and amend it (preserves trailers and original intent)
- `-a`, `--all` – stage all tracked modified and deleted files
- `-B`, `--allow-secrets` – bypass the local secret scan and send the diff even if a likely secret is detected
- `-b`, `--branch` / `--no-branch` – include current branch name as context for the LLM
- `-C`, `--conventional` / `--no-conventional` – use Conventional Commits format (`type(scope): description`)
- `-c`, `--crazy` – Trust the LLM and commit without checking
- `-D`, `--explain` `[HASH]` – explain the staged diff (or the diff of commit HASH) in plain prose on stdout; nothing is committed
- `-d`, `--debug` – enable debug logging
- `-E`, `--temperature` `TEMPERATURE` – override the active provider's sampling temperature for this invocation (provider scoped, like `-m`)
- `-F`, `--full-files` / `--no-full-files` – attach the full contents of affected files alongside the diff (uses `full_files_prompt.md`)
- `-f`, `--files` `PATH` – limit the diff (and full-file content, if enabled) to PATH; repeat for multiple files
- `-g`, `--generate-config` – generate the default `cai_config.yml` in the current directory
- `-H`, `--set-home` – set a config value in home config (`key=value`), always targets `~/.config/cai/`
- `-h`, `--help` – show help and available commands
- `-I`, `--init` – interactive setup wizard (writes home config and tokens.yml)
- `-i`, `--install-completion` – install shell completion for bash, zsh, or fish. Rerun after upgrading to get custom provider completion
- `-j`, `--branch-trailer` / `--no-branch-trailer` – append a `Branch: <name>` trailer with the current branch name (above any sign-off; skipped on a detached HEAD); applies to commit, amend, and squash modes
- `-K`, `--no-subscription` – use the API for this invocation even when the config has `subscription: true` (error for `copilot`)
- `-k`, `--check` – run configuration diagnostics offline (config source, provider, token, prompts, editor, style)
- `-l`, `--list` – list available information. Valid types: `config`, `editor`, `language`, `model`, `path`, `provider`, `style`
- `-m`, `--model` – override the model for this invocation (requires `-P`)
- `-N`, `--changelog` – generate a Keep a Changelog section from the commits since the most recent tag (whole history if there is none); prints to stdout by default, set `changelog_to_file=true` to prepend it to the changelog file (`changelog_file_name`)
- `-n`, `--ping` – with `--check`, also send a tiny request to the active provider to confirm reachability
- `-o`, `--signoff` / `--no-signoff` – append a `Signed-off-by:` trailer (uses git `user.name` / `user.email`); applies to commit, amend, and squash modes
- `-P`, `--provider` – override the LLM provider for this invocation (built in or custom; tab completion lists both)
- `-p`, `--generate-prompts` – generate default `commit_prompt.md`, `squash_prompt.md`, `full_files_prompt.md` and `pr_prompt.md` in the current directory (for customization)
- `--print` – print the generated commit message to stdout and exit without committing (commit/amend modes only; mutually exclusive with `-c`)
- `-q`, `--sql true|false` – override stats writing for this run (wins over the persisted `stats` config)
- `-z`, `--stats` – show local-only usage analytics (commits/squashes/PRs per provider, tokens, average latency)
  - `--since YYYY-MM-DD` – filter `--stats` to events on or after this date
  - `--json` – render `--stats` output as JSON
  - `--reset-stats` – delete all rows from the local stats DB
- `-R`, `--release` – print release notes for the commits since the most recent tag, grouped by change type; output is only the notes, so it pipes into a file or `git tag -a -F -`
- `-r`, `--PR` – generate a Pull Request description from the commits between the current branch and its base (prints to stdout by default; set `pr_to_file=true` to write a Markdown file)
- `--base` `BRANCH` – explicit base branch for `--PR` (overrides auto-detection: `origin/HEAD` → `origin/main` → `main` → `origin/master` → `master`)
- `-S`, `--set` – set a config value (`key=value`) in repo config (requires existing repo config)
- `-s`, `--squash` `[N|HASH]` – squash commits on the current branch and summarize them. Without argument: all since the branch left its base (detected as for `--PR`). With a number: the last N commits. With a commit hash: up to and including that commit
- `-y`, `--style` `STYLE` – override the commit message style for this invocation (e.g. `funny`, `neutral`, `none`); validated against the supported styles
- `-L`, `--language` `CODE` – override the commit message language for this invocation (e.g. `de`, `fr`, `none`); validated against supported codes
- `-e`, `--emoji` / `--no-emoji` – override emoji usage for this invocation (use `--no-emoji` to disable when config enables it)
- `-T`, `--timeout` `SECONDS` – HTTP timeout for this invocation (overrides config)
- `-t`, `--time` – measure and log commit message generation time
- `-U`, `--subscription` – use the Claude, OpenAI or Copilot subscription for this invocation instead of the API (no token needed)
- `-u`, `--update` – check for updates
- `-v`, `--version` – show the installed version
- `-w`, `--split` – suggest how to break the staged change into several smaller commits (whole files per group, each with a suggested message); advisory only, nothing is executed
- `-x`, `--context` – provide extra context for the LLM (e.g. ticket number, reason for change)

## Examples

### Amend

To refine the last commit message and amend it:

```sh
git cai -A
```

This reads the diff from the most recent commit and sends both the diff and the
existing message to the LLM, which improves the wording while keeping the
original intent and any trailers (issue IDs, `Co-authored-by`). The result opens
in the editor for review. Use with `-c` to amend immediately without the editor:
`git cai -A -c`.

### Conventional Commits

To generate commit messages in [Conventional Commits](https://www.conventionalcommits.org/) format:

```sh
git cai -C
```

This enforces the `type(scope): description` structure. Allowed types: `feat`, `fix`, `docs`, `style`, `refactor`, `perf`, `test`, `build`, `ci`, `chore`, `revert`. Use `!` after the type/scope for breaking changes.

To enable it permanently:

```sh
git cai -S conventional=true
```

### Attaching full file contents and restricting to specific files

Sometimes the diff alone is too little context for the LLM to explain *why* a
change was made. `-F` / `--full-files` attaches the complete working-tree
contents of every staged file alongside the diff and switches to a dedicated
prompt (`full_files_prompt.md`) that instructs the LLM to use that full
context to infer intent rather than just describe the mechanical edit.

```sh
git cai -F                         # attach full contents of all staged files
git cai -F -f src/foo.py -f src/bar.py   # only these files
git cai -f docs/README.md          # restrict diff to one file (no full files)
```

Both flags log the affected files at INFO level as paths relative to the
repository root, so you can see exactly what ends up in the prompt — binaries,
deleted files, and paths matched by `.caiignore` are filtered out and skipped.

Persist the default:

```sh
git cai -S full_files=true
```

### Pull Request descriptions

`-r` / `--PR` generates a Markdown Pull Request description from the commits
between the current branch and its base branch. The output has two sections —
`## Summary` (bullet list following the same best practices as commit messages:
imperative mood, capitalized, no trailing period, 72-char wrap) and
`## Test plan` (a checklist a reviewer can run).

This mode never modifies git state — no commit, no reset, no force push.

```sh
git cai -r                      # print to stdout (default)
git cai --PR                    # long form
git cai -r --base develop       # explicit base branch
git cai -r -x "Closes JIRA-1234"  # add extra context
```

The base branch is auto-detected in this order: `origin/HEAD`, `origin/main`,
local `main`, `origin/master`, local `master`. The remote branch comes first
because a local one is often outdated. Use `--base` if your base branch has
another name.

By default the description is printed to stdout. To write it to a file in the
repository root instead, set `pr_to_file: true`:

```sh
git cai -S pr_to_file=true
git cai -S pr_file_name=PR.md   # optional: change the filename
git cai -r                       # writes ./PR.md (or PR_DESCRIPTION.md by default)
```

Configuration follows the usual precedence: repo `cai_config.yml` wins,
otherwise `~/.config/cai/cai_config.yml`, otherwise the built-in defaults.

### Local usage analytics

Opt in by setting `stats: true` in `cai_config.yml` (or pass `-q true` for a single run). Each generation appends one row to a local SQLite DB at `~/.local/share/git-cai/stats.db` with metadata only — no diff, message, or file content.

```sh
git cai -S stats=true            # enable persistently in the repo config
git cai -H stats=true            # or in the home config
git cai -q true                  # one-off opt-in regardless of config
git cai -q false                 # one-off opt-out

git cai -z                       # text summary
git cai -z --json                # machine-readable
git cai --stats --since 2026-01-01  # date filter
git cai --stats --reset-stats    # wipe all rows
```

Rows are split by `kind` (`commit`, `amend`, `squash`, `pr`) and capture provider, model, repo name, token counts, real LLM latency, and a snapshot of the active settings (language, style, emoji, temperature, prompt file).

### DCO sign-off

Projects that require Developer Certificate of Origin sign-off (Linux
kernel, many CNCF projects) can have cai append the trailer
automatically:

```sh
git cai --signoff                # one-off
git cai -o -A                    # short flag, with amend
git cai -S signoff=true          # enable persistently in the repo config
```

The trailer is built from your git `user.name` and `user.email`. When
the message already ends in a trailer block (e.g. an existing
`Co-authored-by:` or another `Signed-off-by:` line), the new sign-off
is appended to that block without an extra blank line. Re-running with
`--signoff` on a message that already carries the same trailer is a
no-op.

### Branch trailer

cai can also record the branch a commit was made on as a `Branch:`
trailer. It goes at the bottom of the message, directly above the
`Signed-off-by:` line when sign-off is active:

```sh
git cai -j                       # one-off
git cai -j -o                    # with sign-off
git cai -S branch_trailer=true   # enable persistently in the repo config
```

```text
feat: add login timeout

Body.

Branch: feature/login-timeout
Signed-off-by: Alice <alice@example.com>
```

On a detached HEAD there is no branch name, so nothing is added.

### Print-only output (no commit)

`--print` generates the commit message and writes it to stdout instead
of opening the editor or committing. Useful for scripting:

```sh
MSG=$(git cai --print)
git cai --print --conventional --signoff
```

Diagnostic output (spinner, `--time`, `--debug`) goes to stderr, so the
command substitution above captures only the message. Limited to commit
and amend modes. Mutually exclusive with `-c` / `--crazy` (which
commits immediately).

### Changing configuration from the CLI

Instead of editing YAML files manually, use `--set` or `--set-home` to update config values.

`--set` (`-S`) targets the **repo config** (requires an existing `cai_config.yml` in the repo root):

```sh
git cai -S default=anthropic           # change the default provider
git cai -S emoji=false                 # disable emojis
git cai -S groq.model=llama-3.3-70b    # nested key (dot notation)
git cai -S openai.temperature=0.7      # set temperature as float
```

If no repo config exists, an error is shown. Use `git cai -g` to create one first.

`--set-home` (`-H`) always targets the **home (default) config** (`~/.config/cai/`):

```sh
git cai -H language=de
git cai -H emoji=false
```

### Configuration check (doctor)

`-k` / `--check` runs a set of offline diagnostics so you can confirm cai is
set up correctly without contacting any provider. It reports the authoritative
config source, validates the config keys, checks the active provider block, the
token and `tokens.yml` permissions, prompt resolution, the editor on your PATH,
and the configured style.

```sh
git cai -k                       # offline diagnostics only
git cai --check                  # long form
git cai -k -n                    # also probe the provider for reachability
git cai --check --ping           # long form
```

Add `-n` / `--ping` to send one tiny synthetic diff to the active provider and
confirm it is reachable (this consumes a minimal request). The command exits
non-zero if any check fails, so it works in scripts and CI.

### Secret scanning

Before any diff leaves your machine, cai scans it for likely credentials
(private keys and AWS, Anthropic, OpenAI, OpenRouter, Groq, xAI, GitHub, Slack,
and Google keys). Mistral keys have no recognizable format and are not detected.
When something is found, the location is shown as `path:line` with a masked value and you are
asked to confirm before anything is sent.

```sh
git cai                          # scan runs automatically, prompts on a hit
git cai -B                       # bypass the scan for this run
git cai --allow-secrets          # long form
git cai -S secret_scan=false     # disable the scan persistently
```

Obvious placeholders (`example`, `dummy`, repeated filler, and similar) are
ignored to keep the noise down, and the scan is skipped entirely for tokenless
providers such as Ollama, where nothing leaves the machine. Custom providers are
always scanned, even with `requires_token: false`. In non-interactive
runs (`-c` / `--crazy`, or no TTY) a detection aborts the send instead of
prompting; re-run with `-B` to override.

---

## License

This project is licensed under the MIT License.
