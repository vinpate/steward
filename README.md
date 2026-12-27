# steward

Reviews GitHub pull requests and local branches using read-only multi-agent reviewers over a sanitized checkout, plus an optional Sentry incident commander. PRs are treated as untrusted input: reviewers never execute PR code or read outside the checkout.

## Setup

Reviews run on Linux and macOS; `steward watch install` requires macOS (`launchd`).

1. Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and [gh](https://github.com/cli/cli#installation), then run `gh auth login`.
2. Sign in to the backend you plan to use: `claude` for `steward`/`code-review`, `agy` for `agy`, or a Console API key (`STEWARD_ANTHROPIC_API_KEY` or `api_key_cmd`) for `--billing api` or `--engine managed`. Optional on macOS: `brew install terminal-notifier` for clickable notifications.
3. Install the CLI:
   ```sh
   make install   # editable install via uv; or: uv tool install .
   ```
4. Verify your setup (the smoke test makes one short real call):
   ```sh
   make doctor && make smoke
   ```
   Pass `steward doctor --engine agy --smoke` to verify the Antigravity engine instead.
5. Optional:
   - `steward config --init` writes `~/.config/steward/config.toml` (personal rules go in `~/.config/steward/REVIEW.md`).
   - `make watch-install` schedules `steward watch` via `launchd` every 10 minutes (macOS).
   - `make skill` installs `/steward` for Claude Code.

## Usage

| Command | What it does |
|---|---|
| `steward 123`, `steward owner/repo#123`, `steward <URL>` | review a PR (same as `steward pr`; `-R owner/repo` for bare numbers) |
| `steward branch [--base main]` | review committed changes on the current branch |
| `--engine steward\|code-review\|managed\|agy` | choose the review engine |
| `--billing plan\|api` | choose Claude plan login or Console API key |
| `--model <id>` | override the model for every stage |
| `--light` / `--deep` / `--agents a,b` | run 2 reviewers, all 4, or an explicit subset |
| `--post pending\|submit\|comment [-y]` | post after reviewing (defaults to local report only) |
| `steward post <PR> [--submit\|--comment] [-y]` | post a saved review (refuses if the PR has new commits) |
| `steward show <PR> [--json]` | print the latest saved review |
| `steward watch [install\|uninstall]` | run or manage the periodic watcher (`--dry-run`, `--reset`, `--queue-inbox`, `--test-notification`) |
| `steward scrub [PR \| --since 24h] [--apply\|--check\|--log]` | find or strip trailing attribution footers on your own GitHub posts (`-R owner/repo` scopes; defaults to dry-run) |
| `steward inbox [clear]` | list or clear PRs waiting for review |
| `steward stats [--days 30]` | show review counts, findings, and estimated spend |
| `steward sentry [ISSUE] [--close]` | open, list, or close a Sentry incident commander session |
| `steward managed cleanup` | archive cloud agents created by the `managed` engine |

Reports are saved in `~/.local/share/steward/reviews/` as `<repo>-<pr>-<sha>.md` and `.json`.

### One GitHub login per owner

`gh_logins` in `~/.config/steward/config.toml` names the gh config folder steward uses for an owner's repositories, or for one repository, in every `gh` and `git` call:

```toml
gh_logins = ["acme=~/.config/gh/acme", "acme/site=~/.config/gh/acme-bot"]
```

To review as a separate bot account, sign it in once with `GH_CONFIG_DIR=<folder> gh auth login`, then name that folder for the owner. Reviews are then posted as the bot.

## Reference

| Area | Where to look |
|---|---|
| Engines (`steward`, `code-review`, `managed`, `agy`) | `src/steward/runner.py`, `src/steward/managed.py`, `src/steward/agy.py` |
| Billing & spend caps | `src/steward/billing.py`, `steward config --init` |
| Configuration & rules | `src/steward/config.py`, `steward config`, `~/.config/steward/REVIEW.md` |
| Pipeline & prompts | `src/steward/pipeline.py`, `src/steward/agents.py`, `src/steward/findings.py`, `src/steward/prompts/` |
| Confinement & safety | `src/steward/gitops.py`, `src/steward/runner.py`, `src/steward/post.py`, `src/steward/report.py` (strips PR configs/symlinks, read-only tools, base-commit rules, markdown neutralization; not an OS sandbox) |
| Watcher & notifications | `src/steward/watch.py`, `src/steward/launchd.py`, `src/steward/notify.py` |
| Attribution hygiene (`scrub`) | `src/steward/scrub.py`, `[scrub]` in `steward config --init` (`scrub_mode`, `scrub_repos`, `scrub_gh_configs`, `scrub_max_per_run`) |
| Sentry incidents | `src/steward/incident.py`, `src/steward/sentry.py` |
| Tests & CI | `Makefile`, `.github/workflows/ci.yml` (`make test`, `make test-fast`, `make lint`) |

## License

[PolyForm Noncommercial 1.0.0](LICENSE.md): free for noncommercial use, with credit. Keep the `Required Notice` line from `LICENSE.md` in any copy. Commercial use needs a separate license from the author. Not an OSI open-source license.
