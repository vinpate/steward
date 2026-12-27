"""Watch GitHub for PRs that ask for your review (or are assigned to you) and notify once per PR."""

from __future__ import annotations

import fcntl
import os
import re
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from steward.config import Config, repo_allowed
from steward.github import GhError, GitHub
from steward.notify import Delivery, notify
from steward.store import Store

_REPO_FROM_URL = re.compile(r"^https://[^/]+/([^/]+/[^/]+)/pull/\d+")
UPDATED = "updated since my review"


@dataclass
class Waiting:
    repo: str
    number: int
    reason: str  # "review requested" | "assigned" | "updated since my review"
    title: str
    url: str
    gh_config: str = ""  # the gh config folder of the login that sees this PR ("" = the environment's)
    head: str = ""

    @property
    def key(self) -> str:
        return f"{self.repo}#{self.number}"

    @property
    def seen_key(self) -> str:
        return f"{self.key}@{self.head}" if self.head else self.key


@dataclass
class Snapshot:
    logins: list[str]
    waiting: list[Waiting]
    new: list[Waiting]  # not seen on an earlier run
    first: bool  # no baseline yet


@dataclass
class LoginNeeded:
    config_dir: str
    where: str  # "GH_CONFIG_DIR=... " or ""


@contextmanager
def single_instance(lock_path: Path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("w")
    try:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        fh.write(str(os.getpid()))
        fh.flush()
        yield True
    finally:
        fh.close()


def reviews_itself(cfg: Config, repo: str) -> bool:
    """Whether the watcher reviews this repo's PRs on its own; everywhere else it only notifies."""
    return cfg.watch_mode == "auto" and repo_allowed(repo, cfg.auto_scope)


def cost_note(cost_usd: float, billing: str, engine: str) -> str:
    """What one review cost, for its notification. Only API credits are money: plan usage is an estimate at API
    prices that counts against the plan's limits, and the Antigravity CLI reports no cost."""
    if engine == "agy":
        return "Cost: none reported (Google subscription)."
    if billing == "api":
        return f"Cost: ${cost_usd:.2f} in API credits."
    return f"Cost: ~${cost_usd:.2f} of plan usage, not billed."


def effective_auto_post(cfg: Config, repo: str, visibility: str, *, review_status: str, unverified: int) -> str:
    """'submit' only for complete reviews of private repos in auto_submit_repos; everything else stays a private draft."""
    if cfg.auto_post != "submit":
        return cfg.auto_post
    if review_status == "partial" or unverified:
        return "pending"
    if visibility == "private" and repo_allowed(repo, cfg.auto_submit_repos):
        return "submit"
    return "pending"


def _norm_author(login: str) -> str:
    return login.strip().casefold().removeprefix("app/").removesuffix("[bot]")


def _eligible(it: dict, cfg: Config, me: str, ignored: set[str]) -> tuple[str, int, str, str] | None:
    repo = (it.get("repository") or {}).get("nameWithOwner") or ""
    if not repo:
        m = _REPO_FROM_URL.match(str(it.get("url", "")))
        repo = m.group(1) if m else ""
    number = it.get("number")
    author = str((it.get("author") or {}).get("login") or "")
    if not repo or not isinstance(number, int) or it.get("isDraft") or author == me:
        return None
    if author and _norm_author(author) in ignored:
        return None
    if not repo_allowed(repo, cfg.watch_repos):
        return None
    title = re.sub(r"[\t\r\n]", " ", str(it.get("title", "")))
    return repo, number, title, str(it.get("url", ""))


def collect(gh: GitHub, cfg: Config, me: str) -> list[Waiting]:
    """Raises GhError if any search fails: an outage must never look like 'nothing is waiting'."""
    batches = [("review requested", gh.search("--review-requested=@me"))]
    if cfg.watch_include_assigned:
        batches.append(("assigned", gh.search("--assignee=@me")))
    ignored = {_norm_author(a) for a in cfg.watch_ignore_authors if a.strip()}
    out: dict[str, Waiting] = {}
    for reason, items in batches:
        for it in items:
            info = _eligible(it, cfg, me, ignored)
            if not info:
                continue
            repo, number, title, url = info
            w = Waiting(repo, number, reason, title, url, gh.config_dir)
            out.setdefault(w.key, w)
    for it in gh.search("--reviewed-by=@me"):
        info = _eligible(it, cfg, me, ignored)
        if not info:
            continue
        repo, number, title, url = info
        key = f"{repo}#{number}"
        if key in out:
            continue
        head = str(gh.pr_view(repo, number).get("headRefOid") or "")
        reviewed = gh.open_review_commit(repo, number, me)
        if reviewed and head and head != reviewed:
            out[key] = Waiting(repo, number, UPDATED, title, url, gh.config_dir, head=head)
    return list(out.values())


def collect_all(accounts: list[GitHub], cfg: Config) -> tuple[list[str], list[Waiting]]:
    """(my login on each account, PRs waiting across them, first login first). Raises GhError if any search fails."""
    logins: list[str] = []
    out: dict[str, Waiting] = {}
    for gh in accounts:
        me = gh.whoami()
        logins.append(me)
        for w in collect(gh, cfg, me):
            out.setdefault(w.key, w)
    return list(dict.fromkeys(logins)), list(out.values())


def look(cfg: Config, store: Store, accounts: list[GitHub], log: Callable[[str], None]) -> Snapshot | LoginNeeded | None:
    """What is waiting now. None when a search failed (logged): an outage must never look like 'nothing is waiting'."""
    for gh in accounts:
        if not gh.auth_ok():
            where = f"GH_CONFIG_DIR={gh.config_dir} " if gh.config_dir else ""
            log(f"gh is not logged in ({where or 'default config'})")
            return LoginNeeded(gh.config_dir, where)
    try:
        logins, current = collect_all(accounts, cfg)
    except GhError as e:
        log(f"GitHub query failed: {e}")
        return None
    seen = store.seen_keys()
    return Snapshot(logins, current, [w for w in current if w.seen_key not in seen], store.get("baselined") is None)


def _still_in_scope(cfg: Config, store: Store, queued: list[Waiting], ping: Callable[..., None]) -> list[Waiting]:
    """The queued PRs the watcher still reviews. One whose repo auto_repos no longer names leaves the queue with the
    notification its queueing held back, so narrowing the list never hides a waiting PR."""
    kept = []
    for w in queued:
        if reviews_itself(cfg, w.repo):
            kept.append(w)
            continue
        store.dequeue_auto(w.key)
        ping(f"PR {w.reason}: {w.key}", w.title, w.url)
    return kept


def check(
    cfg: Config,
    store: Store,
    accounts: list[GitHub],
    log: Callable[[str], None],
    review: Callable[[Waiting], tuple[bool, str]] | None = None,  # (ok, outcome or error, one line)
    send: Callable[..., Delivery] = notify,
) -> int:
    def ping(title: str, msg: str, url: str = "") -> None:
        d = send(title, msg, url, cfg.notify_cmd)
        if d.error:
            log(f"notification via {d.backend}: {d.error}")

    snap = look(cfg, store, accounts, log)
    if isinstance(snap, LoginNeeded):
        if store.once_per_day(f"gh-auth:{snap.config_dir}"):
            ping("steward watch: GitHub login needed", f"Run: {snap.where}gh auth login")
        return 1
    if snap is None:
        return 1
    current, new = snap.waiting, snap.new
    store.prune_inbox({w.key for w in current})
    # GitHub drops a PR from review-requested:@me when you review it and lists it again on a re-request
    store.prune_seen({w.seen_key for w in current})
    store.prune_auto_queue({w.key for w in current} - store.done_keys())
    if snap.first:
        for w in current:
            store.add_seen(w.seen_key)
            store.add_inbox(w.key, w.reason, w.title, w.url)
        store.put("baselined", "1")
        log(f"baseline: {len(current)} PR(s) already waiting")
        ping("steward watch is running", f"{len(current)} PR(s) are waiting for you. You will be notified about new ones. List: steward inbox")
        return 0
    for w in new:
        store.forget_done(w.key)
        store.add_seen(w.seen_key)
        store.add_inbox(w.key, w.reason, w.title, w.url)
        log(f"new: {w.key} [{w.reason}] {w.title}")
        if reviews_itself(cfg, w.repo):
            store.enqueue_auto(w.key)  # its review's outcome is the notification
        else:
            ping(f"PR {w.reason}: {w.key}", w.title, w.url)
    if cfg.watch_mode == "auto" and review is not None:
        by_key = {w.key: w for w in current}
        queued = _still_in_scope(cfg, store, [by_key[k] for k in store.auto_queue() if k in by_key], ping)
        ran = 0
        for w in queued:
            if ran >= cfg.auto_max_per_run:
                log("auto: per-run cap reached; the rest stays in the inbox")
                break
            gh = next((a for a in accounts if a.config_dir == w.gh_config), accounts[0]).for_repo(w.repo, cfg.gh_logins)
            try:
                files = int(gh.pr_view(w.repo, w.number).get("changedFiles") or 0)
            except (GhError, ValueError) as e:
                log(f"auto: skipped {w.key} (could not read its size: {e})")
                continue
            if files > cfg.auto_max_files:
                log(f"auto: skipped {w.key} ({files} files > auto_max_files)")
                store.dequeue_auto(w.key)
                ping(f"PR {w.reason}: {w.key}", f"{w.title}. Too large to review automatically ({files} files).", w.url)
                continue
            ran += 1
            store.dequeue_auto(w.key)
            ok, detail = review(w)
            if ok:
                store.mark_done(w.key)
                log(f"auto: reviewed {w.key}: {detail}")
                ping(f"Review ready: {w.key}", f"{w.title}. {detail}", w.url)
            else:
                log(f"auto: review of {w.key} failed: {detail[:300]}")
                ping(f"Review failed: {w.key}", f"{w.title}. Run steward pr {w.key} to see why.", w.url)
    return 0
