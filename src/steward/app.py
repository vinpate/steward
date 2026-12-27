"""Glue: resolve a target, build the throwaway checkout, run the pipeline, save, post, clean up."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass, replace
from importlib import resources
from pathlib import Path

from steward import billing as billing_mod
from steward import gitops, report
from steward.billing import Billing, BillingError
from steward.config import Config, Paths, gh_login
from steward.github import GhError, GitHub, gh_config_env, parse_target
from steward.pipeline import Review, run_review
from steward.runner import Runner, SdkRunner
from steward.staging import Change, stage
from steward.store import Store

_REFUSED = re.compile(r"(?:error:|HTTP) 40[34]\b|not granted|repository\b.*not found|could not resolve to a repository", re.I)


class UserError(RuntimeError):
    """A problem the user can fix; printed without a traceback."""


def log(msg: str) -> None:
    print(f"steward: {msg}", file=sys.stderr)


@dataclass(frozen=True)
class ReviewOptions:
    """What the command line (or the watcher) asks of one review; None means the config's default."""

    depth: str = "auto"
    only: list[str] | None = None
    model: str | None = None
    engine: str | None = None
    billing: str | None = None
    keep: bool = False  # keep the temporary checkout for debugging
    auto: bool = False  # started by the watcher: auto_engine and auto_billing apply


def choose(cfg: Config, store: Store, opts: ReviewOptions) -> tuple[str, Billing]:
    """Engine and billing for one review. managed needs API credits; agy uses the Google subscription login."""
    engine = opts.engine or (cfg.auto_engine if opts.auto else cfg.engine)
    if engine == "agy":
        if opts.billing == "api":
            raise UserError("the agy engine runs on your Google subscription login (no Anthropic API billing)")
        b = Billing("plan", {}, None, label_override="Google subscription (Antigravity CLI)")
        billing_mod.prepare_process(b)
        return engine, b
    name = opts.billing or (cfg.auto_billing if opts.auto else cfg.billing)
    if engine == "managed":
        if opts.billing == "plan":
            raise UserError("the managed engine runs on API credits only (Managed Agents takes an API key)")
        name = "api"
    try:
        b = billing_mod.resolve(cfg, store, name, auto=opts.auto and engine != "managed")
    except BillingError as e:
        raise UserError(str(e)) from e
    if b.note:
        log(b.note)
    billing_mod.prepare_process(b)
    return engine, b


def make_runner(engine: str, b: Billing, cfg: Config, store: Store) -> Runner:
    if engine == "agy":
        from steward.agy import AgyRunner

        binary = shutil.which("agy")
        if not binary:
            raise UserError("agy CLI not found on PATH; install Antigravity CLI and run `agy login`")
        return AgyRunner(binary=binary, on_event=log)
    if engine == "managed":
        from steward.managed import ManagedRunner

        token = ""
        if cfg.managed_source == "github" and cfg.github_token_cmd:
            try:
                token = billing_mod.run_secret_cmd(cfg.github_token_cmd, "github_token_cmd")
            except BillingError as e:
                raise UserError(str(e)) from e
        return ManagedRunner(b.api_key, store, token, on_event=log, source=cfg.managed_source)
    return SdkRunner(extra_env=b.env, on_event=log)


def default_rules_file() -> Path:
    return Path(str(resources.files("steward").joinpath("REVIEW.default.md")))


@dataclass
class Outcome:
    review: Review
    md: Path
    json: Path
    data: dict


def _finish(ch: Change, cfg: Config, paths: Paths, store: Store, *, runner: Runner | None, opts: ReviewOptions,
            engine: str, b: Billing) -> Outcome:
    stage(ch, cfg, paths.config / "REVIEW.md", default_rules_file())
    run = runner or make_runner(engine, b, cfg, store)
    cross = cfg.cross_verifier(engine)
    verifier = make_runner(cross, b, cfg, store) if cross and runner is None else None

    async def go() -> Review:
        try:
            return await run_review(ch, cfg, run, depth=opts.depth, only=opts.only, model=opts.model, log=log,
                                    engine=engine, budget_usd=b.budget_usd, verifier=verifier)
        finally:
            await _close(run, verifier)

    rv = asyncio.run(go())
    fallback_model = opts.model or (cfg.agy_model if engine == "agy" else cfg.model)
    md, js, data = report.write(paths.reviews, ch, rv, fallback_model, engine, b.name)
    store.log_run(data, md)
    return Outcome(rv, md, js, data)


async def _close(*runners: Runner | None) -> None:
    """Close every runner that can be closed, the later ones too when an earlier close raises."""
    closers = [r.close() for r in runners if hasattr(r, "close")]
    for err in await asyncio.gather(*closers, return_exceptions=True):
        if isinstance(err, BaseException):
            raise err


def resolve_target(target: str, repo_flag: str | None, gh: GitHub) -> tuple[str, int]:
    """(owner/repo, number); a bare number means the repo given with -R, else the current directory's."""
    try:
        default_repo = repo_flag or (None if "#" in target or target.startswith("https://") else gh.repo_of_cwd())
        return parse_target(target, default_repo)
    except ValueError as e:
        raise UserError(str(e)) from e


@contextlib.contextmanager
def _checkout(repo: Path, head: str, wt: Path, keep: bool) -> Iterator[None]:
    gitops.add_worktree(repo, head, wt)
    try:
        yield
    finally:
        if keep:
            log(f"kept the checkout: {wt}")
        else:
            gitops.remove_worktree(repo, wt)


@contextlib.contextmanager
def _login_hint(repo: str, logins: list[str]) -> Iterator[None]:
    """When GitHub refuses `repo` and no gh_logins entry names it, say which setting to add."""
    try:
        yield
    except (GhError, gitops.GitError) as e:
        if gh_login(repo, logins) or not _REFUSED.search(str(e)):
            raise
        raise UserError(f'this gh login cannot read {repo}: add gh_logins = ["{repo.split("/")[0]}=<gh config folder>"] '
                        f"to config.toml ({' '.join(str(e).split())})") from e


def review_pr(target: str, cfg: Config, paths: Paths, gh: GitHub, runner: Runner | None, store: Store, *,
              opts: ReviewOptions, repo_flag: str | None = None) -> Outcome:
    engine, b = choose(cfg, store, opts)
    log(f"engine: {engine}; billing: {b.label}" + (f"; cap ${b.budget_usd:.2f}" if b.budget_usd else ""))
    repo, num = resolve_target(target, repo_flag, gh)
    gh = gh.for_repo(repo, cfg.gh_logins)
    # git's credential helper is `gh auth git-credential`: it must see the same login as gh
    with gh_config_env(gh.config_dir), _login_hint(repo, cfg.gh_logins):
        meta = gh.pr_view(repo, num)
        if meta.get("isDraft"):
            log(f"{repo}#{num} is a draft")
        if meta.get("state", "OPEN") != "OPEN":
            log(f"{repo}#{num} is {meta.get('state')}")
        bare = gitops.ensure_bare_clone(repo, paths.repos, gh.clone_bare)
        head, base = gitops.fetch_pr(bare, num, str(meta.get("baseRefOid") or ""), str(meta.get("baseRefName") or ""))
        mb = gitops.merge_base(bare, base, head)
        wt = paths.work / f"{gitops.slug(repo)}-{num}-{os.getpid()}"
        with _checkout(bare, head, wt, opts.keep):
            ch = Change(
                label=f"{repo}#{num}", mode="pr", repo=repo, number=num, url=str(meta["url"]), head=head, base=base,
                merge_base=mb, wt=wt, title=str(meta.get("title") or ""), body=str(meta.get("body") or ""),
                author=str((meta.get("author") or {}).get("login") or ""),
                labels=[str(x.get("name")) for x in meta.get("labels") or []],
            )
            out = _finish(ch, cfg, paths, store, runner=runner, opts=opts, engine=engine, b=b)
            if out.review.status != "failed":
                store.mark_done(ch.label)
            return out


def review_branch(cfg: Config, paths: Paths, runner: Runner | None, store: Store, *, opts: ReviewOptions,
                  base: str | None = None, cwd: Path | None = None) -> Outcome:
    engine = opts.engine or ("steward" if cfg.engine == "managed" else cfg.engine)
    if engine == "managed":
        raise UserError("the managed engine reviews GitHub pull requests; for your branch use steward or code-review")
    engine, b = choose(cfg, store, replace(opts, engine=engine))
    cwd = cwd or Path.cwd()
    try:
        root = Path(gitops.git("rev-parse", "--show-toplevel", cwd=cwd).strip())
    except gitops.GitError as e:
        raise UserError("not inside a git repository") from e
    if not base:
        base = gitops.git("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", cwd=root, check=False).strip()
        for cand in ("main", "master"):
            if not base and gitops.ok("rev-parse", "--verify", "--quiet", cand, cwd=root):
                base = cand
    if not base or not gitops.valid_ref(base):
        raise UserError("cannot find a base branch; pass --base")
    try:
        base_sha = gitops.git("rev-parse", "--verify", f"{base}^{{commit}}", cwd=root).strip()
    except gitops.GitError as e:
        raise UserError(f"unknown base: {base}") from e
    head = gitops.git("rev-parse", "HEAD", cwd=root).strip()
    mb = gitops.merge_base(root, base_sha, head)
    if mb == head:
        raise UserError(f"nothing to review: HEAD has no commits beyond {base}")
    if gitops.git("status", "--porcelain", cwd=root).strip():
        log("uncommitted changes are NOT reviewed (only commits on this branch); commit or stash first")
    branch = gitops.git("rev-parse", "--abbrev-ref", "HEAD", cwd=root, check=False).strip() or "detached"
    commits = gitops.git("log", "--format=- %s", f"{mb}..{head}", cwd=root, check=False)
    wt = paths.work / f"{gitops.slug(root.name)}-branch-{os.getpid()}"
    login = gh_login(gitops.origin_repo(root), cfg.gh_logins)  # a partial clone fetches the blobs it lacks from GitHub
    with gh_config_env(login), _checkout(root, head, wt, opts.keep):
        ch = Change(label=f"{root.name} (branch {branch})", mode="branch", repo=root.name, number=None, url="",
                    head=head, base=base_sha, merge_base=mb, wt=wt, title=branch, body=commits[:4000],
                    author=gitops.git("config", "user.name", cwd=root, check=False).strip())
        return _finish(ch, cfg, paths, store, runner=runner, opts=opts, engine=engine, b=b)


def open_file(path: Path) -> None:
    opener = "open" if sys.platform == "darwin" else "xdg-open"
    subprocess.run([opener, str(path)], check=False, capture_output=True)
