# steward

Reviews the pull requests that ask for your review, and your own branch before you open a PR, with read-only Claude reviewers. A PR is untrusted input: reviewers read only a sanitized copy of it and never run its code.

```
steward 123                       # review a PR (same as: steward pr 123; `review` still works)
steward branch                    # review your branch before you open the PR
steward post 123                  # turn the saved review into a PENDING GitHub review (no new Claude run)
steward watch install             # desktop notification when a PR asks for your review
steward stats                     # what reviews cost and found
steward sentry WEB-1A3            # incident commander for a Sentry issue (the watcher can open them too)
```

## Engines and billing

| Engine | Where it runs | Paid from | When to use it |
|---|---|---|---|
| `steward` (default) | your Mac: specialists (correctness, security, tests, architecture) in parallel, then a verifier | `plan` or `api` | everyday reviews |
| `code-review` | your Mac: Claude Code's own bundled `/code-review` finds; steward's verifier checks | `plan` or `api` | compare with Anthropic's maintained reviewer |
| `managed` | Anthropic's cloud: the same specialists and verifier as Claude Managed Agents sessions (beta), no network, code uploaded | `api` only | untrusted PRs, or keeping work off your laptop |
| `agy` | your Mac: the same specialists and verifier through the Antigravity CLI (`agy`) | Google subscription (`agy` login) | use your Google subscription for manual or watcher reviews |

Billing modes:
- **`plan`**: your Claude login, which uses your Claude Code usage limits. This is the default for reviews you start.
- **`api`**: a Console API key. It never touches your Claude Code limits. Anthropic describes Max plans as including monthly API credits for the linked Console organization that are spent first; steward has not verified this, so check Console > Billing after your first API review. This is the default for watcher auto reviews (it falls back to `plan` when there is no key or the key command fails) and is required for `managed`: with `auto_engine = "managed"` and `auto_billing = "plan"` the watcher reviews nothing, says why in one notification a day, and keeps new PRs queued until the setting is fixed.
- **Spend guards:**
  - `api_max_usd_per_review` (default $2) caps each review, split across its stages.
  - `api_monthly_cap_usd` (default $90) stops API-billed reviews for the month. Keep it under the monthly spend limit you set in the Console: that limit is the only hard stop. steward's caps are client-side estimates from its own log; a stage that started and then failed without reporting a final cost, or a managed stage without a usable final cost (its session had not stopped, or the cost was missing or malformed), counts at its whole budget share; one that never started counts nothing, and two reviews that start at the same moment can each see the same remaining amount.
  - Managed sessions also get a server-side budget cap.
  - `steward stats` shows month-to-date API spend.

API billing is optional. Set `STEWARD_ANTHROPIC_API_KEY` in steward's environment (with 1Password, for example, `op run --env-file <env file> -- steward 123 --billing api`), or set `api_key_cmd`, a command that prints the key, run without a shell. steward never stores the key and hands it only to that review's Claude processes. A key command that fails from launchd (1Password locked, a Keychain dialog) makes watcher auto reviews fall back to `plan`, with a line in the watcher log.
Create the key in Console > Keys.

Examples: `steward 123` (steward engine, plan billing) · `steward 123 --billing api` · `steward 123 --engine code-review` · `steward 123 --engine managed` · `steward 123 --engine agy`.

## How it works

```
gh + git ──► throwaway checkout of the PR head ──► sanitize ──► stage .pr-review/ (diffs per area,
             (cached blobless clone)                            rules from the BASE commit, PR text)
                                                                      │
             ┌────────────── code picks the reviewers ◄───────────────┘
             ▼
   correctness ─┐
   security    ─┼─ in parallel, each a separate Claude run with Read/Grep/Glob only,
   tests       ─┤  returning schema-checked JSON (the SDK validates and re-prompts)
   architecture─┘
             │  code: drop unsafe paths, enforce scope from the diff, cap per reviewer
             ▼
   verifier (batches of 8, in parallel) tries to refute each finding ──► schema-checked verdicts
             │  code: drop refuted / low confidence, dedupe nearby lines, rank, cap, anchor to hunks
             ▼
   report.md (for you) + report.json (for post/show/stats) + a row in the cost log
```

Claude makes the judgment calls. Everything else is plain, tested Python: which reviewers run, ordering, budgets, deduplication, ranking, caps, whether a line can carry a GitHub comment, and the comment text itself.

Reviewers are chosen per change. Correctness and security always run. Tests joins when code files changed. Architecture joins when the change spans more than one package (test, doc and CI folders don't count) or touches a contract-like file (exports, `package.json`, schemas, migrations, routes, protobuf). Changes of up to 40 lines get only the first two. Override with `--light`, `--deep` or `--agents correctness,tests`.

If a verifier batch fails, its findings are not dropped: the report lists them under "Not verified" as leads, and `steward post` never posts them.

## How the code-review and managed engines work

- **`code-review`.** The bundled `/code-review` runs at high effort in steward's sanitized checkout and reads the change through `git diff`/`show`/`grep`. Bash runs single git commands from a fixed list of read-only subcommands, each with a fixed list of options (`SAFE_GIT_OPTS` in `runner.py`); any other option, an abbreviation, shell syntax or a path outside the checkout is refused. The guard was tested with the real binary against a mock API. `/code-review` has no verification step of its own, so steward's verifier runs after it (`verify = false` turns that off).
- **`managed`.** Claude Managed Agents (beta) is Anthropic's hosted agent service: you define an agent (model, system prompt, tools) once, then open sessions that run it in a cloud sandbox. steward's design is based on Anthropic's [PR-review cookbook](https://platform.claude.com/cookbook/managed-agents-cma-review-pull-requests):
  - every built-in tool is off and only read/grep/glob/bash are enabled, inside a sandbox with no network
  - the sanitized checkout and the staged review files are uploaded with the Files API (Anthropic's file storage, mounted read-only into the session), so no GitHub token is involved (`managed_source = "github"` has the sandbox check out the commit from GitHub instead)
  - answers arrive through `report`, a tool steward defines whose input schema is the stage's output schema, so the answer is structured like a local run's
  - each session has a dollar budget and is interrupted on timeout, then archived, and the uploads are deleted afterwards
  - the cloud environment and one agent per stage type are created once and reused. Repo rules are not part of the agent: they travel in each session's first message, and sessions are archived. `steward managed cleanup` archives the agents
- **`agy`.** Runs steward's specialists and verifier locally through the Antigravity CLI (`agy -p --output-format json --json-schema ... --disable-slash-commands`) using your Google subscription login (`agy login`). Any `.agents/`, `.agent/`, `_agents/`, `_agent/`, `.gemini/` or `GEMINI.md` in the PR is removed during sanitization, and `steward` installs a temporary `.agents/hooks.json` in the throwaway checkout: `SessionStart` injects the stage system prompt and `PreToolUse` allows only `finish` (structured output) and read-only file inspection strictly inside the checkout, denying shell commands, edits, outside paths and `.agents/`. Set `engine = "agy"` or `auto_engine = "agy"` (with `agy_model` / `agy_verifier_model`, see `agy models`) to use it for manual reviews or the watcher without touching your Claude limits or Anthropic API credits. Test it end to end with `steward doctor --engine agy --smoke`.

## Set up

Reviews run on Linux and macOS. The watcher (`steward watch install`) needs macOS: it schedules itself with launchd.

1. Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and [gh](https://github.com/cli/cli#installation) (`apt install gh` or `brew install gh`), then `gh auth login`. Make sure `claude` is logged in with your Claude account. The SDK ships its own copy of Claude Code, which uses the same login. On macOS, `brew install terminal-notifier` lets a click on a notification open the PR.
2. In this folder run `make install`. It installs the `steward` command with uv (editable, so changes here apply at once). Without make: `uv tool install .`
3. Run `make doctor`, then `make smoke`. The smoke test makes one short real Claude call (about $0.02 of plan usage). It checks the login, the schema and the path guard on your machine by reading one file inside a temp checkout and trying one outside, which must be blocked. Do this before your first review.
4. Optional, macOS: `make watch-install` for notifications (checks every 10 minutes), and `make skill` to get `/steward 123` inside Claude Code.
5. Optional: `steward config --init` writes `~/.config/steward/config.toml`. Put your personal all-repos rules in `~/.config/steward/REVIEW.md`.

## Use it

| Command | What it does |
|---|---|
| `steward 123`, `steward acme/mono#123`, `steward <PR URL>` | review a PR (`-R owner/repo` when you give only a number) |
| `steward branch [--base main]` | review your branch's commits (commit first; uncommitted work is not reviewed) |
| `--light` / `--deep` / `--agents a,b` | 2 reviewers / all 4 / exactly these |
| `--model claude-opus-5-5` | model for every stage of this run |
| `--post pending` | after the review, create a PENDING review with inline comments that only you can see |
| `--post submit -y` | after the review, submit a GitHub review (`Request changes` for blocking findings—or `Comment` with `blocking_verdict = "comment"`—`Approve` otherwise with nits inline, `Comment` on partial runs/drafts/own PRs; asks first without `-y`) |
| `--post comment -y` | one plain PR comment under your account (asks first without `-y`) |
| `steward post 123 [--submit\|--comment]` | post the saved review; refuses if the PR got new commits since |
| `steward show 123 [--json]` | print the latest saved review |
| `steward inbox [clear]` | PRs the watcher found waiting for you |
| `steward watch [--dry-run\|--reset\|--queue-inbox\|--test-notification]` | one check (what launchd runs) |
| `steward stats [--days 30]` | count, cost and findings from the local log |
| `steward managed cleanup` | archive the cloud agents the managed engine created |

Reports live in `~/.local/share/steward/reviews/` as `<repo>-<pr>-<sha>.md` and `.json`. A pending review is only visible to you: open the PR, delete the comments you disagree with, then submit it yourself.

## How it stays safe

A pull request is untrusted input. The confinement items below were checked with the real Claude Code binary against a mock API (see "Test coverage"):

- **No config from the PR.** Every `.claude/`, `.mcp.json`, `CLAUDE.md`, `CLAUDE.local.md`, `AGENTS.md`, `.agents/`, `.agent/`, `_agents/`, `_agent/`, `.gemini/` and `GEMINI.md` is deleted from the checkout, so a PR cannot add hooks, MCP servers, skills or instructions. On top of that, each Claude stage runs with `setting_sources=[]`, and `agy` runs with `--disable-slash-commands` and a `steward`-owned `PreToolUse` guard.
- **No symlinks.** Every symlink in the checkout is deleted. A link such as `notes.md -> ~/.ssh/id_ed25519` would otherwise let a read leave the checkout.
- **Reads stay inside the checkout.** The only tools are Read, Grep and Glob, with no allow rules and `permission_mode="dontAsk"`. Claude Code then allows reads inside the working directory and denies everything else. A PreToolUse hook also denies any other tool and any path that resolves outside the checkout. **A bare `Read` allow rule would let it read any file on your machine; the tests check that this stays out.**
- **No connectors or memory.** Strict MCP config, claude.ai connectors and auto memory are switched off for review runs.
- **Rules come from the base commit.** `REVIEW.md`, `CLAUDE.md` and `AGENTS.md` for the changed directories are read from the base, never from the PR, and go into the system prompt as trusted rules. Diffs and PR text are data the reviewers read through tools.
- **Billing.** `ANTHROPIC_API_KEY` is always removed from the environment, so `plan` reviews use your Claude login. Only `--billing api` hands a key to Claude, and `keep_api_key = true` lets that mode read it from `ANTHROPIC_API_KEY`.
- **Posting.** Comments are built by code from finding fields, with @mentions, raw HTML and remote images neutralized. Only findings on lines inside the diff are attached. By default no `event` is sent, so the review stays PENDING; `--submit` / `auto_post = "submit"` sends `REQUEST_CHANGES` for blocking findings (or `COMMENT` when `blocking_verdict = "comment"`) and `APPROVE` otherwise (with nits, questions and pre-existing issues as inline comments on the approval; partial runs send `COMMENT`, and drafts and your own PRs never get `APPROVE`). In watcher auto mode it submits only on private repos matching `auto_submit_repos`, falling back to a private PENDING draft everywhere else.
- **Blocked calls are reported.** If a reviewer tries to leave the checkout, the report warns about it, because that can be a sign of prompt injection in the change.

What this does not give you: an OS sandbox. A PR can still steer the model's text, for example toward "no findings". Treat findings as leads and "No findings" as "nothing found", not "safe". For PRs from strangers on a machine with sensitive files, run steward in a VM or container.

## Usage and limits

Plan-billed reviews use your Claude plan's limits, shared with your other Claude Code use. A review is one to four specialist runs plus one verifier run per 8 candidates. `steward stats` shows the real numbers from your own runs. The cost figures are the SDK's client-side estimate; on a Claude plan they measure usage, not a bill. Limits: `stage_max_turns` (30), `stage_timeout` (15 min per stage), `max_budget_usd` (off; when set, it is split across stages). Diffs are capped per file, per area and per PR, and anything skipped is listed under "Not reviewed". Lockfiles, generated, vendored and built paths are excluded from review and listed under "Not reviewed".

The watcher is a user LaunchAgent that runs `steward watch` every 10 minutes while you are logged in, and catches up after sleep. It asks GitHub, through `gh`, for open PRs that request your review (set `watch_include_assigned = true` to add PRs assigned to you), limited to `watch_repos` when set, and skips authors listed in `watch_ignore_authors` (`["dependabot"]` by default; manual `steward <PR>` still reviews them). It reads the first 50 results and sends one notification per review request; a new request after you review notifies again. It also watches open PRs where your latest submitted review is not an approval (Request changes or a Comment) and re-reviews them automatically once the author pushes new commits (no re-request click needed), so a fixed PR ends Approved. `steward inbox` lists the PRs still waiting. If you keep separate `gh` logins (a `GH_CONFIG_DIR` per org, for example set by mise in that org's folder), list every config folder in `watch_gh_configs`, your default `~/.config/gh` included: launchd never enters those folders, so the watcher searches with each login itself, and an auto review uses the login that found the PR. `steward watch install` copies `CLAUDE_CONFIG_DIR` from your shell into the job, which launchd would otherwise start without it: run it again if you move Claude's config folder. The default `notify` mode costs no Claude usage. `watch_mode = "auto"` also reviews new PRs, but only in repos named in `auto_repos`, or in all of `watch_repos` when `auto_repos` is empty (it refuses to start with both empty); PRs in the other watched repos still notify. It reviews at most `auto_max_per_run` (2) per check and `auto_max_files` (60) files each; any overflow stays queued and drains on subsequent checks (`steward watch --queue-inbox` queues existing inbox PRs). In auto mode the notification comes when the review is done, not when the PR arrives: it says what was found, what the review cost and where it went, and a click opens the PR. The cost is money only on API credits; on a plan it is an estimate at API prices of usage that counts against the plan's limits. Set `auto_post = "pending"` to also create a private PENDING GitHub review after each auto review, or `auto_post = "submit"` (with optional `auto_submit_repos`) to submit `APPROVE` / `COMMENT` / `REQUEST_CHANGES` reviews on private repos while falling back to private PENDING drafts on public or out-of-scope repos. Partial reviews (a reviewer or the verifier failed) are never submitted: they stay private PENDING drafts. For reviews while your laptop is closed, use a Claude Code cloud scheduled task with a GitHub trigger instead.

Plan billing is for personal use. For teams or servers, use a Console API key: `billing = "api"` plus `STEWARD_ANTHROPIC_API_KEY` (or `ANTHROPIC_API_KEY` with `keep_api_key = true`). See Anthropic's [Agent SDK overview](https://code.claude.com/docs/en/agent-sdk/overview).

## Incident commander

`steward sentry ISSUE` (a Sentry issue ID or short ID) starts a Claude Managed Agents session built from Anthropic's incident-commander template. The agent reads the issue in Sentry, searches GitHub for the top frame's file and recent commits, and opens a Linear incident ticket with severity, blast radius and a rollback recommendation. `steward sentry` lists incidents; `steward sentry ISSUE --close` posts a closing update and ends the session.

With `sentry_org` set, the watcher also opens incidents on its own: for unresolved fatal and error issues first seen since its last check (a baseline first, like PRs), at most `incident_max_per_run` (1) per check. Every `incident_update_minutes` (15) it asks each open incident's agent for a check-in, and when Sentry shows the issue resolved it asks for a closing update and archives the session. Notifications open the Linear ticket.

- **Access.** The agent uses MCP servers for Sentry, Linear and GitHub (GitHub's read-only endpoint, `https://api.githubcopilot.com/mcp/readonly`). Their sign-ins live in a Console vault: create one under Managed Agents > Vaults, connect the three servers there, and set `incident_vault_id`. steward never sees those tokens. Slack is left out of the agent entirely until `incident_slack = true` (connect `https://mcp.slack.com/mcp` in the vault first).
- **Permissions.** Every MCP tool runs under the `auto` permission policy: the server lets calls it judges safe run with no one reviewing them, denies risky ones, and pauses on the rest. A pause needs you in the Console; steward notifies you and stops checking in on that incident.
- **Sentry.** The watcher reads Sentry's REST API with an `org:read` auth token from `sentry_token_cmd`, which must print it without prompting, since launchd runs it unattended. The Console API key is read only when an incident is opened, checked or closed, so a key command that asks a person (Touch ID, 1Password) asks only then.
- **Cost.** Each session has a hard cap, `incident_budget_usd` ($10), that the platform enforces; at the cap the session pauses and you are notified. Incident costs count toward `api_monthly_cap_usd` with reviews, and no incident opens once the month's cap is reached.

## Configuration

`steward config` prints the effective settings; `steward config --init` writes a commented file. Any key can be overridden for one run as `STEWARD_<KEY>`, for example `STEWARD_MODEL=claude-opus-5-5 steward 123`. The keys you will actually touch:
- `model` and `verifier_model`, with `effort` and `verifier_effort` (`low` to `max`; empty leaves the model's default). The `managed` engine sends the level to the API, which can refuse a level the model does not support. Recommended: a stronger model as the verifier, finders unchanged, so the check that decides what reaches a pending review is independent of the finders. Add one line under `[review]`:

  ```toml
  verifier_model = "fable"
  ```

  `fable` is Claude Code's alias for the latest Fable, so the verifier moves to new releases without a config change. The API behind the `managed` engine takes only full IDs, so that engine turns `opus`, `sonnet`, `haiku` and `fable` into the IDs listed in `MODEL_IDS` in `src/steward/managed.py`. That table follows new releases only when someone edits it; a test fails when an `anthropic` SDK upgrade lists a newer model, which is when to edit it.
- `agent_models`: a different model for some reviewers, as `reviewer=model` pairs. `["tests=sonnet", "architecture=sonnet"]` keeps correctness and security on `model` and runs the two reviewers whose findings are mostly nits on a cheaper model; the verifier still checks every finding. `--model` and the agy engine ignore it.
- `agy_model` and `agy_verifier_model`: models for `--engine agy` / `auto_engine = "agy"` (default `gemini-4-neon-medium`; list available IDs with `agy models`), kept separate from `model` / `verifier_model` so Claude aliases like `opus` and `fable` can coexist with `auto_engine = "agy"`.
- `verifier_engine`: the engine the verifier runs on, when it should differ from the finders' (empty = the same engine). `verifier_engine = "agy"` checks the findings of a Claude engine (`steward`, `code-review` or `managed`) with a Google model (`agy_verifier_model`) through the Antigravity CLI, on your Google subscription. That verifier keeps its own model and `verifier_effort`, since `--model` and `effort` name a model and a level of the finders' engine, and it spends none of the review's budget, which all goes to the finders. `steward doctor` fails when `agy` is named here and not installed.
- `area_roots`: the folders whose subfolders are packages in your monorepo
- `watch_repos` and `auto_repos`: the repos the watcher notifies about, and the ones among them it reviews on its own in auto mode. `auto_repos = ["my-org/api"]` turns automatic reviews on for one repo. Each entry must be covered by `watch_repos` when that is set; a queued PR whose repo you remove from `auto_repos` is announced instead of reviewed.
- `blocking_verdict`: `"request_changes"` (default) or `"comment"` to submit blocking findings without blocking the merge box
- `notify_cmd`: your own script, called with title, message and URL. Use it to forward to Slack, ntfy or a phone push.
- `min_confidence`: the verifier threshold, 80 by default

## Maintaining it

- **Prompts** are in `src/steward/prompts/*.md`. `common.md` holds the rules every reviewer shares; the others hold each focus. Edits apply at once with the editable install.
- **Selection, caps and merging** are in `agents.py`, `findings.py` and `pipeline.py`.
- **CI** (`.github/workflows/ci.yml`) runs ruff, zizmor and the tests as one check, `test`. `main` takes only signed commits on which `test` passed. zizmor runs offline, so it skips the audits that need GitHub's API, such as impostor commits behind a pinned SHA.
- `make test` runs the whole suite, one pytest worker per CPU (`-n0` runs it serially; see "Test coverage"):
  - unit tests for diff parsing, finding logic, schemas, selection and config
  - end-to-end reviews with real git, a fake runner and fake gh: sanitizing, staging, base-branch rules, caps, partial and failed runs, posting payloads, branch mode
  - the watcher, launchd and notifications
  - tests that run the real Claude Code binary through steward against a scripted local mock of the Anthropic API, with no credentials and no network (`pytest -m cli`). They show that:
    - the CLI accepts steward's options
    - reads inside the checkout work
    - escapes are denied: absolute paths, symlinks, `~`, Grep and Glob outside, Bash
    - nothing from outside the checkout reaches the model
    - structured output round-trips
    - a full review (two reviewers plus verifier) works
    - a stage timeout stops the Claude Code process
  - `make test-fast` skips the real-binary tests.
- Next steps:
  - Measure: run Claude Code's `/eval-builder` in one of your repos. It builds a set of your past bug-introducing PRs and scores `/code-review` on them. Run `steward --engine steward` and `--engine code-review` on the same PRs to see which finds more of your real bugs.
  - Import the cookbook's **prove** step: a verifier that writes a failing test and runs it in fresh sessions on the PR and on the base. It's stronger evidence than a read-only verifier, but needs a test runner per language.

## Test coverage

Tested on Linux and macOS with the versions pinned in `uv.lock`:
- **`make test`, `make install` into a clean home, `steward doctor`, ruff, and zizmor on the CI workflow.**
- **Real Claude Code binary against a mock Anthropic API:** the steward engine, the code-review engine (the bundled skill expands and its git access is guarded), the read confinement, timeouts and the smoke test.
- **Real `anthropic` SDK against a mock Managed Agents API:** the managed engine end to end: request shapes, the toolset, uploads, budgets, report-tool handling, rules kept out of agents, archiving and cleanup. The mock follows the SDK's type definitions. Like the API, it rejects model aliases and budget amounts that are not whole cents, and it reports costs in cents. The hosted service was not used.
- **Billing:** the key sources, caps, fallback, routing per engine, and that the key never lands in reports or the database.
- **On macOS:** `steward doctor --smoke` with a real Claude login (the read guard blocked both escape attempts). One managed review against the real service (2026-12-13): four Opus finders and a Fable verifier. All five sessions completed within their caps, and the review cost $1.10 in total.

**Not tested:**
- the quality of a full review with a real model: the mock proves the plumbing, not the findings
- on macOS: launchd firing, real notifications, an `api_key_cmd` run from launchd
- `gh` against private repos

## License

[PolyForm Noncommercial 1.0.0](LICENSE.md): free for noncommercial use, with credit. Keep the `Required Notice` line from `LICENSE.md` in any copy. Commercial use needs a separate license from the author. Not an OSI open-source license.
