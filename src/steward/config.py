"""Settings: built-in defaults < ~/.config/steward/config.toml < STEWARD_* environment variables."""

from __future__ import annotations

import dataclasses
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


def _xdg(var: str, fallback: str) -> Path:
    v = os.environ.get(var)
    return Path(v) if v else Path.home() / fallback


@dataclass(frozen=True)
class Paths:
    config: Path
    state: Path
    data: Path
    cache: Path

    @property
    def reviews(self) -> Path:
        return self.data / "reviews"

    @property
    def repos(self) -> Path:
        return self.cache / "repos"

    @property
    def work(self) -> Path:
        return self.cache / "work"

    @property
    def db(self) -> Path:
        return self.state / "steward.db"

    @classmethod
    def from_env(cls) -> Paths:
        return cls(
            config=Path(os.environ.get("STEWARD_CONFIG_DIR") or _xdg("XDG_CONFIG_HOME", ".config") / "steward"),
            state=Path(os.environ.get("STEWARD_STATE_DIR") or _xdg("XDG_STATE_HOME", ".local/state") / "steward"),
            data=Path(os.environ.get("STEWARD_DATA_DIR") or _xdg("XDG_DATA_HOME", ".local/share") / "steward"),
            cache=Path(os.environ.get("STEWARD_CACHE_DIR") or _xdg("XDG_CACHE_HOME", ".cache") / "steward"),
        )

    def ensure(self) -> None:
        for p in (self.config, self.state, self.reviews, self.repos, self.work):
            p.mkdir(parents=True, exist_ok=True)


ENGINES = ("steward", "code-review", "managed", "agy")
VERIFIER_ENGINES = ("", "agy")  # "" = the engine the finders run on
BILLINGS = ("plan", "api")
POST_MODES = ("", "pending", "submit", "comment")
BLOCKING_VERDICTS = ("request_changes", "comment")
EFFORTS = ("", "low", "medium", "high", "xhigh", "max")  # "" = the model's default
SCRUB_MODES = ("", "notify", "auto")
DEFAULT_AREA_ROOTS = ["packages", "apps", "services", "libs", "crates", "modules", "projects", "plugins", "tools"]
DEFAULT_WATCH_IGNORE_AUTHORS = ["dependabot"]
SPECIALISTS = ("correctness", "security", "tests", "architecture")


@dataclass
class Config:
    # --- review ---
    model: str = "claude-sonnet-5-5"  # specialists
    verifier_model: str = ""  # empty = same as model
    effort: str = ""  # specialists: low | medium | high | xhigh | max; empty = the model's default
    verifier_effort: str = ""  # empty = same as effort
    agent_models: list[str] = field(default_factory=list)  # "reviewer=model" overrides of `model`, e.g. "tests=sonnet"
    stage_max_turns: int = 30
    stage_timeout: int = 900  # seconds per Claude stage
    max_budget_usd: float = 0.0  # 0 = off; per review, split across stages (client-side estimate)
    light_lines: int = 40  # changes up to this size get 2 specialists
    min_confidence: int = 80  # verifier threshold
    cap_important: int = 10
    cap_nits: int = 5
    cap_pre_existing: int = 2
    area_roots: list[str] = field(default_factory=lambda: list(DEFAULT_AREA_ROOTS))
    max_file_bytes: int = 100_000
    max_area_bytes: int = 200_000
    max_total_bytes: int = 600_000
    max_rule_files: int = 40
    rules_inline_bytes: int = 24_000
    gh_logins: list[str] = field(default_factory=list)  # "OWNER=FOLDER" or "OWNER/REPO=FOLDER": the gh config folder used there
    keep_api_key: bool = False  # True = billing=api may take its key from ANTHROPIC_API_KEY (plan billing always removes it)
    # --- engines and billing ---
    engine: str = "steward"  # steward | code-review | managed | agy  (manual reviews)
    auto_engine: str = "steward"  # engine for reviews the watcher starts in auto mode
    agy_model: str = "gemini-4-neon-medium"  # specialists when engine = agy
    agy_verifier_model: str = ""  # verifier when engine or verifier_engine = agy; empty = same as agy_model
    verifier_engine: str = ""  # "" = the finders' engine | agy: a Google model checks Claude's findings
    billing: str = "plan"  # plan = your Claude login | api = Console API key
    auto_billing: str = "api"  # watcher auto reviews; falls back to plan when no API key is configured
    api_key_cmd: str = ""  # command that prints the Console API key (or set STEWARD_ANTHROPIC_API_KEY)
    api_max_usd_per_review: float = 2.0  # per-review cap on API billing (split across stages)
    api_monthly_cap_usd: float = 90.0  # steward stops API-billed reviews at this month-to-date estimate
    managed_source: str = "upload"  # upload the sanitized checkout (no token in the sandbox) | github (checkout)
    github_token_cmd: str = ""  # managed_source = github + private repo: prints a fine-grained READ-ONLY token
    verify: bool = True  # run steward's verifier on code-review findings too
    # --- watcher ---
    watch_mode: str = "notify"  # notify | auto
    watch_repos: list[str] = field(default_factory=list)  # owners or owner/repo; empty = all
    watch_ignore_authors: list[str] = field(default_factory=lambda: list(DEFAULT_WATCH_IGNORE_AUTHORS))
    watch_include_assigned: bool = False
    watch_gh_configs: list[str] = field(default_factory=list)  # gh config folders to search; empty = the environment's
    watch_interval: int = 600
    auto_repos: list[str] = field(default_factory=list)  # owners or owner/repo reviewed in auto mode; the rest of watch_repos only notifies; empty = all of watch_repos
    auto_max_per_run: int = 2
    auto_max_files: int = 60
    auto_post: str = ""  # "" | pending | submit | comment
    auto_submit_repos: list[str] = field(default_factory=list)  # owners or owner/repo allowed for auto_post = "submit"; empty = all private watch_repos
    blocking_verdict: str = "request_changes"  # GitHub event for blocking findings when submitting: request_changes | comment
    # --- sentry incidents ---
    sentry_org: str = ""  # Sentry organization slug; empty = the incident commander is off
    sentry_projects: list[str] = field(default_factory=list)  # project slugs to watch; empty = all in the org
    sentry_token_cmd: str = ""  # prints an org:read Sentry auth token, with no prompt (the watcher runs unattended)
    incident_vault_id: str = ""  # Console vault holding the Sentry, Linear and GitHub (and Slack) MCP sign-ins
    incident_model: str = "opus"
    incident_slack: bool = False  # true = the agent also runs the incident's Slack thread
    incident_budget_usd: float = 10.0  # hard cap per incident session, enforced by the platform
    incident_update_minutes: int = 15
    incident_max_per_run: int = 1
    # --- scrub ---
    scrub_mode: str = ""  # "" (off) | notify | auto
    scrub_repos: list[str] = field(default_factory=list)  # owners or owner/repo; empty falls back to watch_repos
    scrub_gh_configs: list[str] = field(default_factory=list)  # gh config folders; empty falls back to watch_gh_configs
    scrub_max_per_run: int = 10
    # --- notifications ---
    notify_cmd: str = ""  # executable called as: CMD TITLE MESSAGE URL

    @property
    def agent_model_map(self) -> dict[str, str]:
        """agent_models as {reviewer: model}; load() has already refused malformed entries."""
        return dict(x.split("=", 1) for x in self.agent_models)

    @property
    def auto_refusal(self) -> str:
        """Why the watcher cannot review on its own with these settings, else ''."""
        if self.auto_engine == "managed" and self.auto_billing == "plan":
            # managed takes only an API key: left alone, "plan" was ignored and every auto review billed the API
            return ("auto_engine = 'managed' runs on API credits only: set auto_billing = 'api', or "
                    "auto_engine = 'steward' to review on your Claude plan")
        return ""

    @property
    def auto_scope(self) -> list[str]:
        """The owners or owner/repo the watcher reviews on its own in auto mode."""
        return self.auto_repos or self.watch_repos

    @property
    def scrub_scope(self) -> list[str]:
        """The owners or owner/repo the scrubber inspects."""
        return self.scrub_repos or self.watch_repos

    @property
    def effective_verifier_model(self) -> str:
        return self.verifier_model or self.model

    @property
    def effective_verifier_effort(self) -> str:
        return self.verifier_effort or self.effort

    @property
    def effective_agy_verifier_model(self) -> str:
        return self.agy_verifier_model or self.agy_model

    def cross_verifier(self, engine: str) -> str:
        """The engine that verifies a review on `engine` when that is not the finders' own, else ''."""
        wanted = self.verifier_engine if self.verify else ""
        return "" if wanted == engine else wanted

    @property
    def blocking_event(self) -> str:
        return "COMMENT" if self.blocking_verdict == "comment" else "REQUEST_CHANGES"

    @classmethod
    def load(cls, paths: Paths, env: dict[str, str] | None = None) -> Config:
        env = dict(os.environ) if env is None else env
        cfg = cls()
        f = paths.config / "config.toml"
        values: dict[str, object] = {}
        if f.exists():
            raw = tomllib.loads(f.read_text())
            # accept flat keys or [review]/[engines]/[billing]/[watch]/[notify] tables
            for k, v in raw.items():
                if isinstance(v, dict):
                    values.update(v)
                else:
                    values[k] = v
        for fld in dataclasses.fields(cls):
            key = "STEWARD_" + fld.name.upper()
            if key in env:
                values[fld.name] = env[key]
        for name, value in values.items():
            if not hasattr(cfg, name):
                raise ValueError(f"unknown setting '{name}' in {f} or STEWARD_* environment")
            setattr(cfg, name, _coerce(getattr(cls(), name), value, name))
        if cfg.watch_mode not in ("notify", "auto"):
            raise ValueError("watch_mode must be 'notify' or 'auto'")
        if cfg.watch_mode == "auto":
            _check_auto_scope(cfg.auto_repos, cfg.watch_repos)
        if cfg.auto_post not in POST_MODES:
            raise ValueError("auto_post must be empty, 'pending', 'submit' or 'comment'")
        if cfg.blocking_verdict not in BLOCKING_VERDICTS:
            raise ValueError("blocking_verdict must be 'request_changes' or 'comment'")
        for key in ("engine", "auto_engine"):
            if getattr(cfg, key) not in ENGINES:
                raise ValueError(f"{key} must be one of {', '.join(ENGINES)}")
        for key in ("billing", "auto_billing"):
            if getattr(cfg, key) not in BILLINGS:
                raise ValueError(f"{key} must be one of {', '.join(BILLINGS)}")
        _check_sentry(cfg)
        _check_scrub(cfg)
        _check_agent_models(cfg.agent_models)
        cfg.gh_logins = _parse_gh_logins(cfg.gh_logins)
        _check_verifier_engine(cfg.verifier_engine)
        for key in ("effort", "verifier_effort"):
            if getattr(cfg, key) not in EFFORTS:
                raise ValueError(f"{key} must be empty or one of {', '.join(EFFORTS[1:])}")
        return cfg


def _check_verifier_engine(name: str) -> None:
    if name not in VERIFIER_ENGINES:
        raise ValueError(f"verifier_engine must be empty or one of {', '.join(VERIFIER_ENGINES[1:])}")


def _check_agent_models(entries: list[str]) -> None:
    for x in entries:
        name, _, model = x.partition("=")
        if name not in SPECIALISTS or not model:
            raise ValueError(f"agent_models entry {x!r}: use reviewer=model with a reviewer from {', '.join(SPECIALISTS)}")


def _parse_gh_logins(entries: list[str]) -> list[str]:
    """The entries with ~ expanded. A relative folder is refused: git and gh run in different folders."""
    parsed = []
    for x in entries:
        name, _, folder = (part.strip() for part in x.partition("="))
        folder = os.path.expanduser(folder)
        if not re.fullmatch(r"[\w.-]+(/[\w.-]+)?", name) or not os.path.isabs(folder):
            raise ValueError(f"gh_logins entry {x!r}: use OWNER=FOLDER or OWNER/REPO=FOLDER with the full path (or ~) "
                             "of a gh config folder")
        parsed.append(f"{name}={folder}")
    return parsed


def gh_login(repo: str, entries: list[str]) -> str:
    """The gh config folder that `entries` (gh_logins) name for `repo`: owner/repo beats owner; '' when none does."""
    folders = {name.casefold(): folder for name, folder in (x.split("=", 1) for x in entries)}
    target = repo.casefold()
    return folders.get(target) or folders.get(target.split("/")[0], "")


def _check_sentry(cfg: Config) -> None:
    missing = [k for k in ("sentry_token_cmd", "incident_vault_id") if cfg.sentry_org and not getattr(cfg, k)]
    if missing:
        raise ValueError(f"sentry_org needs {' and '.join(missing)}")


def _check_scrub(cfg: Config) -> None:
    if cfg.scrub_mode not in SCRUB_MODES:
        raise ValueError("scrub_mode must be empty, 'notify' or 'auto'")
    if cfg.scrub_mode == "auto" and not cfg.scrub_scope:
        raise ValueError("scrub_mode = 'auto' needs scrub_repos or watch_repos")
    if cfg.scrub_max_per_run < 1:
        raise ValueError("scrub_max_per_run must be at least 1")


def repo_allowed(repo: str, allow: list[str]) -> bool:
    """Whether `allow` (owners or owner/repo) names `repo`; an empty list names every repo."""
    allowed = {a.strip().casefold() for a in allow if a.strip()}
    if not allowed:
        return True
    target = repo.casefold()
    return target in allowed or target.split("/")[0] in allowed


def _check_auto_scope(auto_repos: list[str], watch_repos: list[str]) -> None:
    """Auto mode reviews untrusted PRs with nobody watching: only in repos you name, and only where the watcher looks."""
    if not (auto_repos or watch_repos):
        raise ValueError("watch_mode = 'auto' needs auto_repos or watch_repos: the owners or owner/repo it may review")
    unseen = [r for r in auto_repos if not repo_allowed(r, watch_repos)]
    if unseen:
        raise ValueError(f"auto_repos names {', '.join(unseen)} outside watch_repos: the watcher would never see its PRs")


def _coerce(default: object, value: object, name: str) -> object:
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    if isinstance(default, int):
        return int(value)  # type: ignore[arg-type]
    if isinstance(default, float):
        return float(value)  # type: ignore[arg-type]
    if isinstance(default, list):
        if isinstance(value, list):
            return [x for x in (str(v).strip() for v in value) if x]  # a blank entry would read as "every repo"
        return [x.strip() for x in str(value).replace(",", " ").split() if x.strip()]
    if isinstance(default, str):
        return str(value)
    raise ValueError(f"cannot set {name}")


EXAMPLE_TOML = """\
# ~/.config/steward/config.toml - every key is optional. STEWARD_<KEY> environment variables win
# (for example STEWARD_MODEL=claude-opus-5-5 steward pr 123).

[review]
# model = "claude-sonnet-5-5"        # specialists
# verifier_model = "fable"           # recommended: a stronger, independent verifier; empty = same as model
# effort = ""                       # specialists: low | medium | high | xhigh | max; empty = the model's default
# verifier_effort = ""              # empty = same as effort
# agent_models = ["tests=sonnet", "architecture=sonnet"]   # per-reviewer model overrides (Claude engines; not agy, not --model)
# stage_max_turns = 30
# stage_timeout = 900                # seconds per Claude stage
# max_budget_usd = 0                 # 0 = off; client-side estimate, split across stages
# light_lines = 40                   # changes up to this size get correctness + security only
# min_confidence = 80                # verifier threshold
# area_roots = ["packages", "apps", "services", "libs", "crates", "modules", "projects", "plugins", "tools"]
# gh_logins = ["acme=~/.config/gh/acme", "acme/site=~/.config/gh/acme-bot"]   # the gh login (GH_CONFIG_DIR) for these repos; empty = current
#   To review as a separate bot account, sign it in once with `GH_CONFIG_DIR=<folder> gh auth login`, then name that
#   folder for the owner. Reviews are then posted as the bot.
# keep_api_key = false               # true = billing=api may read its key from ANTHROPIC_API_KEY

[engines]
# engine = "steward"                      # steward | code-review | managed | agy
# auto_engine = "steward"                 # what the watcher uses in auto mode (steward | code-review | managed | agy)
# agy_model = "gemini-4-neon-medium"  # specialists when engine = agy (see `agy models`)
# agy_verifier_model = ""             # verifier when engine or verifier_engine = agy; empty = same as agy_model
# verifier_engine = ""                # "" = the finders' engine | agy: check Claude's findings with agy_verifier_model
# verify = true                       # also verify code-review findings with steward's verifier

[billing]
# billing = "plan"                    # manual reviews: plan = your Claude login | api = Console API key
# auto_billing = "api"                # watcher auto reviews (falls back to plan without an API key)
# api_key_cmd = ""                   # a command that prints the key; or set STEWARD_ANTHROPIC_API_KEY
# api_max_usd_per_review = 2.0
# api_monthly_cap_usd = 90            # keep under the monthly spend limit set in the Console
# managed_source = "upload"          # upload the sanitized checkout (default) | github (cloud checkout)
# github_token_cmd = ""               # managed_source = github + private repos: a fine-grained read-only token

[watch]
# watch_mode = "notify"              # notify (free) | auto (also reviews new PRs in auto_repos, capped)
# watch_repos = ["my-org", "me/side-project"]   # empty = all repos
# auto_repos = ["my-org/api"]         # auto mode reviews only these; the rest of watch_repos notifies (empty = all of watch_repos)
# watch_ignore_authors = ["dependabot"]         # skipped by watch/auto (manual steward <PR> still reviews them)
# watch_include_assigned = false   # true = also PRs merely assigned to you
# watch_gh_configs = ["~/.config/gh", "~/.config/gh/work"]   # search with each gh login (GH_CONFIG_DIR); empty = current
# watch_interval = 600
# auto_max_per_run = 2
# auto_max_files = 60
# auto_post = ""                      # "" (local report only) | "pending" | "submit" (complete reviews on private repos only; others get pending) | "comment"
# auto_submit_repos = []              # limit auto_post = "submit" to these owners or owner/repo (empty = any private repo in watch_repos)
# blocking_verdict = "request_changes"   # or "comment": blocking findings never block a merge; a fixed PR is still re-reviewed and approved

[sentry]
# sentry_org = ""                     # Sentry organization slug; empty = no incident commander
# sentry_projects = []                # project slugs; empty = every project in the org
# sentry_token_cmd = ""               # prints an org:read token without prompting (the watcher runs unattended)
# incident_vault_id = ""              # Console vault with the Sentry, Linear and GitHub (and Slack) MCP sign-ins
# incident_model = "opus"
# incident_slack = false              # true = also run the incident's Slack thread (connect Slack in the vault)
# incident_budget_usd = 10.0          # hard cap per incident session
# incident_update_minutes = 15        # check-in interval for open incidents
# incident_max_per_run = 1

[scrub]
# scrub_mode = ""                     # "" (off) | "notify" (alert only) | "auto" (strip trailing footers, alert on prose)
# scrub_repos = []                    # owners or owner/repo; empty falls back to watch_repos
# scrub_gh_configs = []               # gh config folders; empty falls back to watch_gh_configs
# scrub_max_per_run = 10

[notify]
# notify_cmd = "/Users/me/.local/bin/my-notify"  # called as: CMD TITLE MESSAGE URL
"""
