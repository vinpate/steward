"""Command line: steward pr | branch | post | show | inbox | watch | scrub | stats | doctor | config."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from steward import __version__, app, doctor, incident, launchd, post, report, scrub, watch
from steward import billing as billing_mod
from steward.config import BILLINGS, ENGINES, EXAMPLE_TOML, Config, Paths, repo_allowed
from steward.github import GhError, GitHub
from steward.gitops import GitError
from steward.runner import Runner
from steward.sentry import Sentry, SentryError
from steward.store import Store, now

COMMANDS = {"pr", "PR", "review", "branch", "post", "show", "inbox", "watch", "scrub", "stats", "doctor", "config", "managed", "sentry", "version", "-h", "--help"}


def _review_opts(p: argparse.ArgumentParser) -> None:
    g = p.add_mutually_exclusive_group()
    g.add_argument("--light", action="store_const", dest="depth", const="light", help="correctness + security only")
    g.add_argument("--deep", action="store_const", dest="depth", const="deep", help="all four reviewers")
    g.add_argument("--agents", help="comma list from: correctness,security,tests,architecture")
    p.add_argument("--model", help="model for every stage (default from config)")
    p.add_argument("--engine", choices=list(ENGINES), help="steward | code-review | managed | agy (default from config)")
    p.add_argument("--billing", choices=list(BILLINGS), help="plan = your Claude login | api = Console API key")
    p.add_argument("-q", "--quiet", action="store_true", help="print only the final REPORT: line")
    p.add_argument("--keep", action="store_true", help="keep the temporary checkout for debugging")
    p.set_defaults(depth="auto")


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="steward", description="Local, read-only, multi-agent PR review.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("pr", aliases=["PR", "review"], help="review a pull request (also: steward <PR>)")
    r.set_defaults(cmd="review")
    r.add_argument("target", help="123 | owner/repo#123 | https://github.com/o/r/pull/123")
    r.add_argument("-R", "--repo", help="owner/repo when the target is only a number")
    r.add_argument("--post", choices=["pending", "submit", "comment"], help="post after the review (default: do not post)")
    r.add_argument("-y", "--yes", action="store_true", help="do not ask before --post submit or comment")
    _review_opts(r)
    b = sub.add_parser("branch", help="review the current branch's commits (before you open a PR)")
    b.add_argument("--base", help="base branch (default: origin's default branch)")
    _review_opts(b)
    p = sub.add_parser("post", help="post the SAVED review of a PR (no new Claude run)")
    p.add_argument("target")
    p.add_argument("-R", "--repo")
    pm = p.add_mutually_exclusive_group()
    pm.add_argument("--submit", action="store_true", help="submit the GitHub review (Approve / Comment / Request changes)")
    pm.add_argument("--comment", action="store_true", help="one PR comment instead of a pending review")
    p.add_argument("-y", "--yes", action="store_true")
    s = sub.add_parser("show", help="print the latest saved review of a PR")
    s.add_argument("target")
    s.add_argument("-R", "--repo")
    s.add_argument("--json", action="store_true")
    i = sub.add_parser("inbox", help="PRs waiting for you (found by steward watch)")
    i.add_argument("action", nargs="?", choices=["clear"])
    w = sub.add_parser("watch", help="check GitHub once and notify about new review requests")
    w.add_argument("action", nargs="?", choices=["install", "uninstall"], help="schedule or unschedule it with launchd")
    w.add_argument("--interval", type=int, help="seconds between checks (install)")
    w.add_argument("--dry-run", action="store_true")
    w.add_argument("--reset", action="store_true", help="forget what was seen; the next run is a fresh baseline")
    w.add_argument("--queue-inbox", action="store_true", help="queue unreviewed inbox PRs for auto review")
    w.add_argument("--test-notification", action="store_true")
    st = sub.add_parser("stats", help="what reviews cost and found (from the local log)")
    st.add_argument("--days", type=int, default=30)
    d = sub.add_parser("doctor", help="check the setup")
    d.add_argument("--smoke", action="store_true", help="also make one tiny real model call")
    d.add_argument("--engine", choices=list(ENGINES), help="engine to check/smoke (default from config)")
    c = sub.add_parser("config", help="print the effective settings")
    c.add_argument("--init", action="store_true", help="write a commented config.toml if there is none")
    m = sub.add_parser("managed", help="managed engine upkeep")
    m.add_argument("action", choices=["cleanup"], help="archive the cloud agents steward created")
    se = sub.add_parser("sentry", help="incident commander: open, list or close incidents for Sentry issues")
    se.add_argument("issue", nargs="?", help="Sentry issue ID or short ID (PROJECT-1A3); none = list incidents")
    se.add_argument("--close", action="store_true", help="post a closing update and end the incident's session")
    sc = sub.add_parser("scrub", help="find or strip trailing attribution footers on your GitHub posts")
    sc.add_argument("target", nargs="?", help="123 | owner/repo#123 | https://github.com/o/r/pull/123")
    sc.add_argument("-R", "--repo", help="owner/repo filter or repo for a bare PR number")
    sc.add_argument("--since", help="sweep recent activity (e.g. 24h, 7d, 2026-12-01)")
    sc.add_argument("--apply", action="store_true", help="edit Tier 1 footers (default is dry-run)")
    sc.add_argument("--check", action="store_true", help="exit 1 if any finding exists; never writes")
    sc.add_argument("--log", action="store_true", help="print recent scrub backups from the local log")
    sub.add_parser("version")
    return ap


def _confirm(question: str) -> bool:
    if not sys.stdin.isatty():
        return False
    print(question + " [y/N] ", end="", file=sys.stderr, flush=True)
    return sys.stdin.readline().strip().lower() in ("y", "yes")


def _submit_review(data: dict, meta: dict, gh: GitHub, yes: bool, blocking_event: str = "REQUEST_CHANGES") -> int:
    ch = data["change"]
    repo, num = ch["repo"], int(ch["number"])
    pr_state = str(meta.get("state") or "OPEN")
    live_author = str((meta.get("author") or {}).get("login") or ch.get("author") or "")
    try:
        viewer = gh.whoami()
    except GhError:
        viewer = ""
    view = {**data, "change": {**ch, "author": live_author}}
    event = post.review_event(
        view, pr_state=pr_state, viewer=viewer, is_draft=bool(meta.get("isDraft")), blocking_event=blocking_event
    )
    if not event:
        app.log(f"{ch['label']} is {pr_state.lower()} with no findings; nothing to submit")
        return 0
    if not yes and not _confirm(f"Submit a {event} review on {ch['url']} under your GitHub account?"):
        app.log("not submitted (use --yes when there is no terminal)")
        return 1 if not sys.stdin.isatty() else 0
    inline, fallback = post.submitted_payload(data, event)
    ok, err = gh.create_review(repo, num, inline)
    if not ok and "own pull request" in err.lower() and event != "COMMENT":
        event = "COMMENT"
        inline, fallback = post.submitted_payload(data, event)
        ok, err = gh.create_review(repo, num, inline)
    if ok:
        n_comments = len(inline.get("comments", []))
        app.log(f"submitted {event} review with {n_comments} inline comment(s) on {ch['url']}")
        return 0
    if "comments" in inline:
        app.log(f"inline comments were rejected ({err[:160]}); submitting a body-only {event} review instead")
        ok, err = gh.create_review(repo, num, fallback)
        if ok:
            app.log(f"submitted body-only {event} review on {ch['url']}")
            return 0
    raise app.UserError(f"could not submit {event} review: {err[:300]}")


def _posted_where(data: dict, mode: str) -> str:
    """Where an auto review ended up, for its notification."""
    if mode == "pending" and not post.pending_payload(data)[0]["comments"]:
        return "nothing to post on the PR"
    return {"pending": "draft review on the PR, only you see it until you submit it",
            "submit": "review submitted", "comment": "posted as a comment"}[mode]


def _post(data: dict, gh: GitHub, mode: str, yes: bool, blocking_event: str = "REQUEST_CHANGES") -> int:
    ch = data["change"]
    if ch["mode"] != "pr":
        raise app.UserError("only pull request reviews can be posted")
    if data["status"] == "failed":
        raise app.UserError("this review failed; there is nothing to post")
    repo, num = ch["repo"], int(ch["number"])
    meta = gh.pr_view(repo, num)
    current = meta.get("headRefOid")
    if current != ch["head"]:
        raise app.UserError(f"{ch['label']} has new commits since that review "
                            f"(reviewed {ch['head'][:7]}, now {str(current)[:7]}); run the review again")
    if mode == "comment":
        if not yes and not _confirm(f"Post this review as a comment on {ch['url']} under your GitHub account?"):
            app.log("not posted (use --yes when there is no terminal)")
            return 1 if not sys.stdin.isatty() else 0
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
            fh.write(post.comment_markdown(data))
        gh.comment(repo, num, Path(fh.name))
        Path(fh.name).unlink(missing_ok=True)
        app.log(f"posted a comment on {ch['url']}")
        return 0
    if gh.has_pending_review(repo, num):  # GitHub would answer 422 to both a new draft and a submitted review
        raise app.UserError(f"you already have a pending review on {ch['url']} (an earlier post): submit or delete it "
                            "under Files changed > Review changes, then post again")
    if mode == "submit":
        return _submit_review(data, meta, gh, yes, blocking_event)
    inline, fallback = post.pending_payload(data)
    if not inline["comments"]:
        app.log("no anchorable findings; nothing to post")
        return 0
    ok, err = gh.create_review(repo, num, inline)
    if ok:
        app.log(f"created a PENDING review with {len(inline['comments'])} comment(s) on {ch['url']} "
                "(only you see it until you submit it: Files changed > Review changes)")
        return 0
    app.log(f"inline comments were rejected ({err[:160]}); creating a body-only pending review instead")
    ok, err = gh.create_review(repo, num, fallback)
    if not ok:
        raise app.UserError(f"could not create a pending review: {err[:300]}")
    app.log(f"created a body-only PENDING review on {ch['url']}")
    return 0


def _load_saved(paths: Paths, gh: GitHub, target: str, repo_flag: str | None) -> dict:
    repo, num = app.resolve_target(target, repo_flag, gh)
    f = report.latest_for(paths.reviews, repo, num)
    if not f:
        raise app.UserError(f"no saved review for {repo}#{num}; run: steward pr {repo}#{num}")
    return json.loads(f.read_text())


def main(argv: list[str] | None = None, *, runner: Runner | None = None, gh: GitHub | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] not in COMMANDS:
        argv = ["review", *argv]  # steward 123 == steward pr 123
    args = parser().parse_args(argv)
    paths = Paths.from_env()
    paths.ensure()
    try:
        cfg = Config.load(paths)
    except (ValueError, OSError) as e:
        print(f"steward: error: bad config: {e}", file=sys.stderr)
        return 2
    gh = gh or GitHub()
    store = Store(paths.db)
    try:
        return _dispatch(args, cfg, paths, gh, store, runner)
    except (app.UserError, GhError, GitError) as e:
        print(f"steward: error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("steward: interrupted", file=sys.stderr)
        return 130
    finally:
        store.close()


def _dispatch(args: argparse.Namespace, cfg: Config, paths: Paths, gh: GitHub, store: Store, runner: Runner | None) -> int:
    if args.cmd == "version":
        print(f"steward {__version__}")
        return 0
    if args.cmd == "config":
        f = paths.config / "config.toml"
        if args.init and not f.exists():
            f.write_text(EXAMPLE_TOML)
            print(f"wrote {f}")
        for k, v in cfg.__dict__.items():
            print(f"{k} = {v!r}")
        return 0
    if args.cmd in ("review", "branch"):
        opts = app.ReviewOptions(depth=args.depth, only=[x.strip() for x in args.agents.split(",")] if args.agents else None,
                                 model=args.model, engine=args.engine, billing=args.billing, keep=args.keep)
        try:
            if args.cmd == "review":
                out = app.review_pr(args.target, cfg, paths, gh, runner, store, opts=opts, repo_flag=args.repo)
            else:
                out = app.review_branch(cfg, paths, runner, store, opts=opts, base=args.base)
        except ValueError as e:
            raise app.UserError(str(e)) from e
        if not args.quiet:
            print(report.body_of(out.md.read_text()))
        rc = 0
        if out.review.status == "failed":
            app.log("the review failed (usage limit or spend cap reached? run: steward doctor). Details in the report.")
            rc = 1
        elif args.cmd == "review" and args.post:
            rc = _post(out.data, gh, args.post, args.yes, cfg.blocking_event)
        print(f"REPORT: {out.md}")
        return rc
    if args.cmd == "post":
        mode = "comment" if args.comment else ("submit" if args.submit else "pending")
        return _post(_load_saved(paths, gh, args.target, args.repo), gh, mode, args.yes, cfg.blocking_event)
    if args.cmd == "show":
        data = _load_saved(paths, gh, args.target, args.repo)
        print(json.dumps(data, indent=1) if args.json else report.to_markdown(data))
        return 0
    if args.cmd == "inbox":
        if args.action == "clear":
            print(f"cleared {store.clear_inbox()} PR(s)")
            return 0
        rows = store.inbox()
        if not rows:
            print("inbox is empty" + ("" if store.get("baselined") else " (is the watcher running? steward watch install)"))
            return 0
        for key, reason, title, url, _ in rows:
            print(f"{key:<34} {'[' + reason + ']':<19} {title}\n    {url}")
        print("\nreview one with:  steward pr owner/repo#N")
        return 0
    if args.cmd == "watch":
        return _watch(args, cfg, paths, gh, store, runner)
    if args.cmd == "stats":
        s = store.stats(args.days)
        print(f"last {args.days} days: {s['reviews']} review(s), {s['failed_or_partial']} failed or partial")
        if s["reviews"]:
            print(f"cost estimate: total ${s['total_usd']:.2f}, average ${s['avg_usd']:.3f}, max ${s['max_usd']:.3f}"
                  " (billing=plan rows are usage of your plan limits, not money)")
            print(f"average {s['avg_seconds']:.0f}s per review, {s['avg_lines']:.0f} changed lines; "
                  f"found {s['important']} important and {s['nits']} nits")
            for row in s["by_engine"]:
                print(f"  {row['engine']:<24} {row['reviews']:>4} review(s)  avg ${row['avg_usd']:.3f}  total ${row['total_usd']:.2f}")
        spent = billing_mod.month_to_date(store)
        cap = f" of your ${cfg.api_monthly_cap_usd:.2f} api_monthly_cap_usd" if cfg.api_monthly_cap_usd > 0 else ""
        print(f"API credits spent by steward this month (estimate): ${spent:.2f}{cap}")
        return 0
    if args.cmd == "doctor":
        return doctor.run(cfg, paths, gh, args.smoke, runner, engine=args.engine)
    if args.cmd == "managed":
        return _managed_cleanup(cfg, store)
    if args.cmd == "sentry":
        return _sentry(args, cfg, store)
    if args.cmd == "scrub":
        return _scrub(args, cfg, gh, store)
    raise app.UserError(f"unknown command {args.cmd}")


def _managed_cleanup(cfg: Config, store: Store) -> int:
    from steward.managed import ManagedRunner

    b = billing_mod.resolve(cfg, store, "api")
    n = asyncio.run(ManagedRunner(b.api_key, store).cleanup())
    print(f"archived {n} managed agent(s)")
    return 0


def _queue_inbox(cfg: Config, store: Store) -> int:
    """Queue the inbox PRs in the repos auto mode reviews, whatever the mode is now; how many."""
    keys = [key for key, *_ in store.inbox() if repo_allowed(key.rsplit("#", 1)[0], cfg.auto_scope)]
    for key in keys:
        store.enqueue_auto(key)
    return len(keys)


def _usable_reviewer(cfg: Config, store: Store, review: Callable, wlog: Callable[[str], None]) -> Callable | None:
    """The watcher's reviewer, or None while the settings cannot run one: it says why once a day and leaves the
    queue alone, so the waiting PRs are reviewed once the settings are fixed."""
    if cfg.watch_mode != "auto" or not cfg.auto_refusal:
        return review
    wlog(f"auto: reviews are off: {cfg.auto_refusal}")
    if store.once_per_day("auto-refusal"):
        watch.notify("steward watch: auto reviews are off", f"New PRs wait in the queue. {cfg.auto_refusal}", "", cfg.notify_cmd)
    return None


def _watch(args: argparse.Namespace, cfg: Config, paths: Paths, gh: GitHub, store: Store, runner: Runner | None) -> int:
    if args.action == "install":
        if not shutil.which("launchctl"):
            raise app.UserError("steward watch install needs macOS (launchd)")
        carry = {k: os.environ[k] for k in launchd.CARRIED_ENV if os.environ.get(k)}
        p = launchd.install(Path.home(), paths.state, args.interval or cfg.watch_interval, carry=carry)
        print(f"scheduled every {args.interval or cfg.watch_interval}s: {p}")
        print("The first run records what is already waiting (one summary notification); then one per new PR.")
        print("Test it: steward watch --test-notification    Queue: steward inbox")
        return 0
    if args.action == "uninstall":
        print("unscheduled" if launchd.uninstall(Path.home()) else "was not scheduled")
        return 0
    if args.test_notification:
        d = watch.notify("steward test", "Notifications work. A new review request looks like this.",
                         "https://github.com/pulls/review-requested", cfg.notify_cmd)
        if d.error:
            print(f"notification problem: {d.error}", file=sys.stderr)
        if d.backend == "stderr":
            return 1
        print(f"handed to macOS via {d.backend}" + (" (it appears as Script Editor)" if d.backend == "osascript" else ""))
        print("No banner? A Focus may be silencing it: allow that app under System Settings > Focus, and check\n"
              "System Settings > Notifications. Muted notifications still land in Notification Center.")
        return 0
    if args.reset:
        store.reset_watch()
        print("forgot seen PRs; the next run records a fresh baseline")
        return 0
    if args.queue_inbox:
        print(f"queued {_queue_inbox(cfg, store)} inbox PR(s) for auto review")
        return 0
    log_file = paths.state / "watch.log"
    if log_file.exists() and log_file.stat().st_size > 1_000_000:
        log_file.write_text("\n".join(log_file.read_text().splitlines()[-500:]) + "\n")

    def wlog(msg: str) -> None:
        with log_file.open("a") as fh:
            fh.write(f"{now()} {msg}\n")
        if sys.stderr.isatty():
            print(msg, file=sys.stderr)

    accounts = [gh.for_config(os.path.expanduser(d)) for d in cfg.watch_gh_configs] or [gh]

    def auto_review(w: watch.Waiting) -> tuple[bool, str]:
        pr_gh = gh.for_config(w.gh_config) if w.gh_config else gh
        try:
            # git's credential helper is `gh auth git-credential`: it must see the same login as gh
            with _gh_config_env(w.gh_config):
                out = app.review_pr(w.key, cfg, paths, pr_gh, runner, store, opts=app.ReviewOptions(auto=True))
        except Exception as e:  # keep the watcher alive whatever happens in one review
            return False, f"{type(e).__name__}: {e}"
        cost = watch.cost_note(float(out.data["cost_usd"]), str(out.data["billing"]), str(out.data["engine"]))
        if out.review.status == "failed":
            return False, f"the review failed. {cost} Report: {out.md}"
        where = f"saved locally: steward show {w.key}"
        if cfg.auto_post:
            try:
                visibility = "unknown"
                if cfg.auto_post == "submit":
                    try:
                        visibility = pr_gh.repo_visibility(w.repo)
                    except GhError as e:
                        wlog(f"auto: could not check visibility of {w.repo} ({e}); falling back to pending")
                review_status = str(out.data["status"])
                unverified = len(out.data.get("unverified") or [])
                mode = watch.effective_auto_post(
                    cfg, w.repo, visibility, review_status=review_status, unverified=unverified
                )
                if cfg.auto_post == "submit" and mode == "pending":
                    if review_status == "partial" or unverified:
                        wlog(f"auto: {w.key} review is partial (a stage or the verifier failed); posting pending review instead")
                    elif visibility != "unknown":
                        wlog(f"auto: {w.repo} is {visibility} or outside auto_submit_repos; posting pending review instead")
                _post(out.data, pr_gh, mode, yes=True, blocking_event=cfg.blocking_event)
                where = _posted_where(out.data, mode)
            except (app.UserError, GhError) as e:
                wlog(f"auto: could not post {w.key}: {e}")
                where = f"not posted: steward post {w.key}"
        return True, f"{post.summary_line(out.data)} {cost} {where[:1].upper()}{where[1:]}."

    if args.dry_run:
        return _watch_preview(cfg, store, accounts, wlog)
    with watch.single_instance(paths.state / "watch.lock") as got:
        if not got:
            return 0
        rc = watch.check(cfg, store, accounts, wlog, review=_usable_reviewer(cfg, store, auto_review, wlog))
        if cfg.sentry_org:
            rc = max(rc, _sentry_watch(cfg, store, wlog))
        if cfg.scrub_mode:
            rc = max(rc, _scrub_watch(cfg, store, gh, wlog))
        return rc


def _keyed_incident_agent(cfg: Config, store: Store, settings: incident.AgentSettings) -> incident.Agent:
    """Read the Console API key and build the agent that uses it. Raises UserError."""
    try:
        key = billing_mod.api_key(cfg)
    except billing_mod.BillingError as e:
        raise app.UserError(str(e)) from e
    if not key:
        raise app.UserError("incidents need a Console API key: set api_key_cmd or STEWARD_ANTHROPIC_API_KEY")
    return incident.ManagedIncidents(key, store, settings)


def _incident_deps(cfg: Config, store: Store, log, ping) -> tuple[incident.Deps, incident.Policy]:
    """Build the collaborators the incident logic is handed. The Sentry token is read now; the API key only when an
    incident is opened, checked or closed. Raises UserError."""
    if not cfg.sentry_org:
        raise app.UserError("set sentry_org, sentry_token_cmd and incident_vault_id in ~/.config/steward/config.toml")
    try:
        token = billing_mod.run_secret_cmd(cfg.sentry_token_cmd, "sentry_token_cmd")
    except billing_mod.BillingError as e:
        raise app.UserError(str(e)) from e
    from steward.managed import MODEL_IDS

    settings = incident.AgentSettings(model=MODEL_IDS.get(cfg.incident_model, cfg.incident_model),
                                      servers=incident.servers(cfg.incident_slack), vault_id=cfg.incident_vault_id)
    agent = incident.OnDemandAgent(lambda: _keyed_incident_agent(cfg, store, settings))
    deps = incident.Deps(sentry=Sentry(token, cfg.sentry_org), agent=agent, store=store, ping=ping, log=log)
    left = cfg.api_monthly_cap_usd - billing_mod.month_to_date(store) if cfg.api_monthly_cap_usd > 0 else float("inf")
    policy = incident.Policy(projects=cfg.sentry_projects, budget_usd=cfg.incident_budget_usd,
                             update_every=timedelta(minutes=cfg.incident_update_minutes),
                             max_per_run=cfg.incident_max_per_run, monthly_left_usd=left)
    return deps, policy


def _sentry_watch(cfg: Config, store: Store, log) -> int:
    def ping(title: str, msg: str, url: str) -> None:
        d = watch.notify(title, msg, url, cfg.notify_cmd)
        if d.error:
            log(f"notification via {d.backend}: {d.error}")

    try:
        deps, policy = _incident_deps(cfg, store, log, ping)
    except app.UserError as e:
        if store.once_per_day("sentry-setup"):
            log(f"sentry: {e}")
        return 1
    return incident.run_watch(deps, policy, datetime.now(UTC))


def _scrub_accounts(cfg: Config, gh: GitHub) -> list[GitHub]:
    dirs = cfg.scrub_gh_configs or cfg.watch_gh_configs
    return [gh.for_config(os.path.expanduser(d)) for d in dirs] or [gh]


def _single_pr_accounts(cfg: Config, gh: GitHub) -> list[GitHub]:
    accounts = [gh]
    seen = {gh.config_dir}
    for cand in _scrub_accounts(cfg, gh):
        if cand.config_dir not in seen:
            accounts.append(cand)
            seen.add(cand.config_dir)
    return accounts


def _scrub_watch(cfg: Config, store: Store, gh: GitHub, log) -> int:
    return scrub.run_watch(cfg, store, _scrub_accounts(cfg, gh), log, now_dt=datetime.now(UTC))


def _print_scrub_log(store: Store) -> int:
    rows = store.recent_scrubs()
    if not rows:
        print("no scrub edits recorded")
        return 0
    for r in rows:
        first_line = str(r["matched"]).splitlines()[0] if r["matched"] else ""
        print(f"{r['at']}  {r['kind']:<14}  {r['url']}\n    matched: {first_line[:120]}")
    return 0


def _scrub(args: argparse.Namespace, cfg: Config, gh: GitHub, store: Store) -> int:
    if args.check and args.apply:
        raise app.UserError("--check and --apply cannot be used together")
    if args.log:
        return _print_scrub_log(store)
    if args.since and args.target:
        raise app.UserError("pass either a PR target or --since, not both")
    if args.since:
        try:
            since_iso = scrub.parse_since(args.since, datetime.now(UTC))
        except ValueError as e:
            raise app.UserError(str(e)) from e
        accounts = _scrub_accounts(cfg, gh)
        scope = [args.repo] if args.repo else cfg.scrub_scope
        targets = scrub.collect_targets(accounts, scope, since_iso, repo_filter=args.repo)
    else:
        if args.target:
            repo, num = app.resolve_target(args.target, args.repo, gh)
        else:
            current = gh.current_branch_pr()
            if current is None:
                raise app.UserError("pass a PR target or --since (e.g. 24h), or run on a branch with a PR")
            repo, num = current
        accounts = _single_pr_accounts(cfg, gh)
        targets = scrub.collect_pr_targets(accounts, repo, num)
    accounts_by_cfg = {a.config_dir: a for a in accounts}
    actions: list[scrub.Action] = []
    for target in targets:
        if target.title:
            tf = scrub.analyze_title(target.title)
            if tf is not None:
                actions.append(scrub.Action(target, "alert", tf.reason, tf.matched, target.title))
        bf = scrub.analyze_body(target.body)
        if bf is None:
            continue
        if bf.tier == "alert":
            actions.append(scrub.Action(target, "alert", bf.reason, bf.matched, target.body))
        elif args.apply:
            act = scrub.apply_target(target, accounts_by_cfg, store)
            actions.append(act)
            if act.residual_alert is not None:
                ra = act.residual_alert
                actions.append(scrub.Action(target, "alert", ra.reason, ra.matched, act.new_body))
        else:
            actions.append(scrub.Action(target, "dry_run", bf.reason, bf.matched, bf.new_body))
    if not actions:
        print("clean (0 findings)")
        return 0
    for act in actions:
        snippet = act.matched.splitlines()[0][:100] if act.matched else ""
        print(f"{act.status:<8} {act.target.kind:<14} {act.target.url}  [{act.reason}]  {snippet}")
    if args.check:
        return 1 if any(a.status in ("dry_run", "alert") for a in actions) else 0
    if args.apply:
        return 1 if any(a.status == "error" for a in actions) else 0
    return 0


def _print_incidents(store: Store) -> int:
    rows = store.incidents()
    for r in rows:
        print(f"{r['status']:7} {r['short_id']:20} ${r['cost_usd'] or 0:6.2f}  {r['ticket'] or r['sentry_url']}")
    if not rows:
        print("no incidents")
    return 0


def _sentry(args: argparse.Namespace, cfg: Config, store: Store) -> int:
    if not args.issue:
        return _print_incidents(store)
    deps, policy = _incident_deps(cfg, store, app.log, lambda t, m, u: print(f"{t}: {m}\n{u}"))
    known = store.incident(args.issue)
    at = datetime.now(UTC)
    if args.close:
        if not known or known["status"] == incident.Status.CLOSED:
            raise app.UserError(f"{args.issue} has no open incident")
        incident.close_incident(known, deps, at, "closed by hand")
        return 0
    if known:  # one incident per issue, closed ones included: their cost stays on the month
        print(f"{known['short_id']} already has an incident ({known['status']}): {known['ticket'] or known['sentry_url']}")
        return 0
    try:
        issue = deps.sentry.issue(args.issue)
    except SentryError as e:
        raise app.UserError(str(e)) from e
    return 0 if incident.open_incident(issue, deps, policy, at) else 1


def _watch_preview(cfg: Config, store: Store, accounts: list[GitHub], log) -> int:
    snap = watch.look(cfg, store, accounts, log)
    if not isinstance(snap, watch.Snapshot):
        return 1
    listed = snap.waiting if snap.first else snap.new
    print(f"me: {', '.join(snap.logins)}   waiting: {len(snap.waiting)}   new: {len(listed)}   first run: {int(snap.first)}")
    for w in listed:
        print(f"{w.key}\t{w.reason}\t{w.title}\t{w.url}")
    return 0


@contextlib.contextmanager
def _gh_config_env(config_dir: str):
    """Set GH_CONFIG_DIR for one review's gh and git calls, then put it back."""
    if not config_dir:
        yield
        return
    old = os.environ.get("GH_CONFIG_DIR")
    os.environ["GH_CONFIG_DIR"] = config_dir
    try:
        yield
    finally:
        if old is None:
            os.environ.pop("GH_CONFIG_DIR", None)
        else:
            os.environ["GH_CONFIG_DIR"] = old
