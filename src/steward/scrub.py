"""Find and strip trailing attribution footers from your GitHub PRs, issues, reviews and comments."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from steward.config import Config, repo_allowed
from steward.github import GhError, GitHub
from steward.gitops import valid_repo
from steward.notify import Delivery, notify
from steward.store import Store, parse_utc, utc

Kind = Literal["pr", "issue", "issue_comment", "review", "review_comment"]

_FENCE_OPEN_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
_QUOTE_RE = re.compile(r"^\s*>")
_HR_RE = re.compile(r"^\s*(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,}|<hr\s*/?>)\s*$", re.IGNORECASE)
_WRAPPER_TAG_RE = re.compile(r"^(?:<(?:sub|em|i|small)>)+|(?:</(?:sub|em|i|small)>)+$", re.IGNORECASE)
_EMOJI_PREFIX_RE = re.compile(r"^(?:[🤖✨⚡🪄🔧🧠📝]\ufe0f?\s*)+")

_FOOTER_VERBS = r"(?:generated|created|written|authored|drafted|reviewed|co-authored|powered)"
_FOOTER_TOOLS = (
    r"(?:claude(?:\s*code)?|anthropic|gemini|antigravity|opencode|codex|"
    r"openai|chatgpt|copilot|github\s+copilot|cursor|windsurf|aider|devin|"
    r"codeium|cody|amazon\s+q)"
)
_FOOTER_LINK_RE = re.compile(
    rf"^{_FOOTER_VERBS}\s+(?:with|by)\s+\[[^\]]+\]\(https?://[^)]+\)"
    r"(?:\s*(?:[·|—-]|by|with)\s*(?:\[[^\]]+\]\(https?://[^)]+\)|https?://\S+))?\s*\.?$",
    re.IGNORECASE,
)
_FOOTER_LINK_SEARCH_RE = re.compile(
    rf"{_FOOTER_VERBS}\s+(?:with|by)\s+\[[^\]]+\]\(https?://[^)]+\)",
    re.IGNORECASE,
)
_FOOTER_TOOL_RE = re.compile(
    rf"^{_FOOTER_VERBS}\s+(?:with|by)\s+{_FOOTER_TOOLS}"
    r"(?:\s*\([^)\n]{1,40}\))?(?:\s+https?://\S+)?\s*\.?$",
    re.IGNORECASE,
)
_FOOTER_TOOL_SEARCH_RE = re.compile(
    rf"{_FOOTER_VERBS}\s+(?:with|by)\s+{_FOOTER_TOOLS}\b",
    re.IGNORECASE,
)
_SESSION_LINE_RE = re.compile(
    r"^(?:"
    r"(?:(?:claude(?:\s+code)?|codex|opencode|gemini|antigravity|cursor|copilot|agent|view|open)\s+)?"
    r"session(?:\s+(?:link|url))?\s*:\s*(?:https?://\S+|\[[^\]]+\]\(https?://[^)]+\))"
    r"|"
    r"\[(?:(?:view|open|claude(?:\s+code)?|codex|opencode|gemini|antigravity|cursor|copilot|agent)\s+)?"
    r"session(?:\s+(?:link|url))?\]\(https?://[^)]+\)"
    r")\s*\.?$",
    re.IGNORECASE,
)
_TRAILER_KEY_RE = re.compile(
    r"^\s*(?:co-authored-by|generated-by|assisted-by|reviewed-by)\s*:\s*(.+)$",
    re.IGNORECASE,
)
_TRAILER_BOT_RE = re.compile(
    r"noreply@anthropic\.com|\[bot\]"
    r"|\b(?:claude|anthropic|copilot|cursor|gemini|openai|chatgpt|codex|opencode|antigravity|aider|windsurf|devin)\b",
    re.IGNORECASE,
)
_OTHER_TRAILER_RE = re.compile(r"^\s*[A-Za-z][A-Za-z0-9-]*(?:-by|-off-by)\s*:\s*.+$", re.IGNORECASE)

_PROSE_RE = re.compile(
    r"(^|[^a-z0-9_])("
    r"(?:generated|created|written|authored|co-authored|assisted|coded|drafted|produced|built|made|edited|reviewed|powered)"
    r"\s+(?:with|by|using|via)\s+"
    r"(?:(?:an?\s+)?(?:ai|llm|agent|assistant|bot|copilot|github\s+copilot|claude(?:\s*code)?|anthropic|gemini|openai|"
    r"chatgpt|gpt|codex|opencode|cursor|antigravity|windsurf|aider|devin|codeium|cody|amazon\s+q))"
    r"|(?:ai|llm)[\s-]+(?:generated|assisted|authored|written|coded)"
    r")([^a-z0-9_]|$)",
    re.IGNORECASE,
)
_ROBOT_KEYWORD_RE = re.compile(
    r"(?:generated|created|written|authored|co-authored|assisted|drafted|reviewed|powered|"
    r"claude|anthropic|gemini|antigravity|opencode|codex|openai|chatgpt|copilot|cursor|windsurf|aider|devin|"
    r"\bai\b|\bllm\b|\bagent\b|\bbot\b)",
    re.IGNORECASE,
)

_REPO_API_RE = re.compile(r"^https://[^/]+/repos/([^/]+/[^/]+)$")
_REPO_HTML_RE = re.compile(r"^https://[^/]+/([^/]+/[^/]+)/(?:pull|issues)/\d+")
_RELATIVE_SINCE_RE = re.compile(r"^(\d+)([mhdw])$", re.IGNORECASE)
_PERM_OR_MISSING_RE = re.compile(r"\b(?:403|404)\b|forbidden|not found|resource not accessible", re.IGNORECASE)
_PERM_ONLY_RE = re.compile(r"\b403\b|forbidden|resource not accessible", re.IGNORECASE)

MAX_REMOVED_CHARS = 500
MAX_REMOVED_NONBLANK_LINES = 4
SHORT_BODY_LIMIT = 40
SHORT_BODY_MAX_RATIO = 0.60


@dataclass(frozen=True)
class Target:
    repo: str
    kind: Kind
    number: int
    item_id: int
    url: str
    author: str
    title: str
    body: str
    updated_at: str
    gh_configs: tuple[str, ...] = ("",)


@dataclass(frozen=True)
class Finding:
    tier: Literal["footer", "alert"]
    reason: str
    matched: str
    new_body: str


@dataclass(frozen=True)
class Action:
    target: Target
    status: Literal["scrubbed", "alert", "dry_run", "skipped", "error"]
    reason: str
    matched: str
    new_body: str = ""
    residual_alert: Finding | None = None


def endpoint_for(target: Target) -> tuple[str, str]:
    """(HTTP write method, REST path) for a target. Raises ValueError on bad repo."""
    if not valid_repo(target.repo):
        raise ValueError(f"bad repository name: {target.repo!r}")
    if target.kind == "pr":
        return "PATCH", f"repos/{target.repo}/pulls/{target.number}"
    if target.kind == "issue":
        return "PATCH", f"repos/{target.repo}/issues/{target.number}"
    if target.kind == "issue_comment":
        return "PATCH", f"repos/{target.repo}/issues/comments/{target.item_id}"
    if target.kind == "review":
        return "PUT", f"repos/{target.repo}/pulls/{target.number}/reviews/{target.item_id}"
    if target.kind == "review_comment":
        return "PATCH", f"repos/{target.repo}/pulls/comments/{target.item_id}"
    raise ValueError(f"unknown target kind: {target.kind!r}")


def parse_since(spec: str, now_dt: datetime) -> str:
    """Turn '24h', '7d', '2026-12-01' or an ISO timestamp into a UTC Z string. Raises ValueError."""
    s = spec.strip()
    if not s:
        raise ValueError("empty --since value")
    m = _RELATIVE_SINCE_RE.match(s)
    if m:
        amount = int(m.group(1))
        if amount <= 0:
            raise ValueError(f"--since duration must be positive: {spec!r}")
        unit = m.group(2).lower()
        deltas = {
            "m": timedelta(minutes=amount),
            "h": timedelta(hours=amount),
            "d": timedelta(days=amount),
            "w": timedelta(weeks=amount),
        }
        return utc(now_dt.astimezone(UTC) - deltas[unit])
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        dt = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=UTC)
        return utc(dt)
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError as e:
        raise ValueError(f"invalid --since value: {spec!r} (use e.g. 24h, 7d, 2026-12-01)") from e
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return utc(dt.astimezone(UTC))


def _active_lines(lines: list[str]) -> list[bool]:
    """True for each line outside fenced code blocks and not a blockquote line."""
    active: list[bool] = []
    fence: tuple[str, int] | None = None
    for line in lines:
        if fence is not None:
            active.append(False)
            ch, length = fence
            if re.match(rf"^\s{{0,3}}{re.escape(ch)}{{{length},}}\s*$", line):
                fence = None
            continue
        m = _FENCE_OPEN_RE.match(line)
        if m:
            marker, info = m.group(1), m.group(2)
            if not (marker[0] == "`" and "`" in info):
                fence = (marker[0], len(marker))
                active.append(False)
                continue
        active.append(not bool(_QUOTE_RE.match(line)))
    return active


def _unwrap_footer_line(line: str) -> str:
    """Peel outer markdown emphasis, inline footer HTML tags, and leading attribution emojis."""
    s = line.strip()
    while True:
        prev = s
        s = _WRAPPER_TAG_RE.sub("", s).strip()
        if len(s) >= 2 and s[0] == s[-1] and s[0] in ("*", "_"):
            marker = s[0]
            count = 2 if len(s) >= 4 and s.startswith(marker * 2) and s.endswith(marker * 2) else 1
            s = s[count:-count].strip()
        s = _EMOJI_PREFIX_RE.sub("", s).strip()
        if s == prev:
            break
    return s


def _is_footer_line(line: str) -> bool:
    unwrapped = _unwrap_footer_line(line)
    return bool(_FOOTER_LINK_RE.match(unwrapped) or _FOOTER_TOOL_RE.match(unwrapped))


def _is_session_line(line: str) -> bool:
    return bool(_SESSION_LINE_RE.match(_unwrap_footer_line(line)))


def _is_bot_trailer_line(line: str) -> bool:
    m = _TRAILER_KEY_RE.match(line)
    return bool(m and _TRAILER_BOT_RE.search(m.group(1)))


def _is_other_trailer_line(line: str) -> bool:
    return bool(_OTHER_TRAILER_RE.match(line))


def _is_hr_line(line: str) -> bool:
    return bool(_HR_RE.match(line))


def _classify_trailing(line: str) -> str | None:
    if not line.strip():
        return "blank"
    if _is_footer_line(line):
        return "footer"
    if _is_bot_trailer_line(line):
        return "bot_trailer"
    if _is_session_line(line):
        return "session"
    if _is_other_trailer_line(line):
        return "human_trailer"
    return None


def _attach_sessions(kinds: dict[int, str], removable: set[int]) -> None:
    if "footer" not in kinds.values():
        return
    ordered = sorted(kinds)
    changed = True
    while changed:
        changed = False
        for pos, idx in enumerate(ordered):
            if idx in removable or kinds[idx] != "session":
                continue
            neighbors = [ordered[p] for p in (pos - 1, pos + 1) if 0 <= p < len(ordered)]
            if any(n in removable and kinds[n] in ("footer", "session") for n in neighbors):
                removable.add(idx)
                changed = True


def _build_stripped_body(lines: list[str], removable: set[int], block_start: int, sep: str) -> str:
    kept: list[str] = []
    for idx, line in enumerate(lines):
        if idx in removable:
            continue
        if idx >= block_start and not line.strip() and kept and not kept[-1].strip():
            continue
        kept.append(line)
    while kept and not kept[-1].strip():
        kept.pop()
    return sep.join(kept)


def strip_footer(body: str) -> Finding | None:
    """Detect and strip a Tier 1 trailing attribution block, or downgrade to Tier 2 alert on safety guards."""
    if not body or not body.strip():
        return None
    lines = body.splitlines()
    active = _active_lines(lines)
    kinds: dict[int, str] = {}
    block_start = len(lines)
    for idx in range(len(lines) - 1, -1, -1):
        if not lines[idx].strip():
            block_start = idx
            continue
        if not active[idx]:
            break
        cls = _classify_trailing(lines[idx])
        if cls is None:
            break
        kinds[idx] = cls
        block_start = idx
    removable = {idx for idx, cls in kinds.items() if cls in ("footer", "bot_trailer")}
    if not removable:
        return None
    _attach_sessions(kinds, removable)
    first_rem = min(removable)
    prev_nb = next((i for i in range(first_rem - 1, -1, -1) if lines[i].strip()), None)
    if (
        prev_nb is not None
        and active[prev_nb]
        and _is_hr_line(lines[prev_nb])
        and all(i in removable or not lines[i].strip() for i in range(prev_nb + 1, len(lines)))
    ):
        removable.add(prev_nb)
    sep = "\r\n" if "\r\n" in body else "\n"
    new_body = _build_stripped_body(lines, removable, block_start, sep)
    matched_lines = [lines[i].strip() for i in sorted(removable) if lines[i].strip() and not _is_hr_line(lines[i])]
    matched = "\n".join(matched_lines)
    orig_stripped = body.strip()
    new_stripped = new_body.strip()
    removed_chars = max(0, len(orig_stripped) - len(new_stripped))
    removed_nonblank = sum(1 for i in removable if lines[i].strip())
    if not new_stripped:
        return Finding("alert", "guard: stripping footer would leave empty body", matched, body)
    if removed_chars > MAX_REMOVED_CHARS or removed_nonblank > MAX_REMOVED_NONBLANK_LINES:
        return Finding("alert", "guard: removal exceeds safe auto-strip size", matched, body)
    if orig_stripped and (removed_chars / len(orig_stripped) > SHORT_BODY_MAX_RATIO and len(new_stripped) < SHORT_BODY_LIMIT):
        return Finding("alert", "guard: removal exceeds 60% of a short body", matched, body)
    reason = "trailing attribution footer" if any(kinds.get(i) == "footer" for i in removable) else "trailing attribution trailer"
    return Finding("footer", reason, matched, new_body)


def strip_footer_only(text: str) -> str:
    """Strip a safe Tier 1 trailing footer if present and non-empty; leave everything else untouched."""
    finding = strip_footer(text)
    if finding and finding.tier == "footer" and finding.new_body.strip():
        return finding.new_body
    return text


def _tier2_line_reason(line: str) -> str | None:
    if _PROSE_RE.search(line):
        return "attribution prose"
    if _FOOTER_LINK_SEARCH_RE.search(line):
        return "mid-body attribution footer"
    if _is_bot_trailer_line(line):
        return "mid-body attribution trailer"
    if "🤖" in line and _ROBOT_KEYWORD_RE.search(line):
        return "robot emoji with attribution keyword"
    return None


def analyze_body(body: str) -> Finding | None:
    """Inspect a Markdown body: returns Tier 1 'footer' (safe to edit), Tier 2 'alert', or None."""
    if not body or not body.strip():
        return None
    tier1 = strip_footer(body)
    if tier1 is not None:
        return tier1
    lines = body.splitlines()
    for line, is_active in zip(lines, _active_lines(lines), strict=True):
        if not is_active or not line.strip():
            continue
        reason = _tier2_line_reason(line)
        if reason is not None:
            return Finding("alert", reason, line.strip(), body)
    return None


def analyze_title(title: str) -> Finding | None:
    """Inspect a PR or issue title. Always Tier 2 alert-only (titles are never auto-edited)."""
    s = title.strip()
    if not s:
        return None
    reason = _tier2_line_reason(s)
    if reason is None and _FOOTER_TOOL_SEARCH_RE.search(s):
        reason = "attribution phrasing"
    if reason is not None:
        return Finding("alert", f"title: {reason}", s, title)
    return None


def is_permission_error(err: str | Exception) -> bool:
    return bool(_PERM_ONLY_RE.search(str(err)))


def _is_perm_or_missing(err: GhError) -> bool:
    return bool(_PERM_OR_MISSING_RE.search(str(err)))


def _repo_from_item(item: dict[str, Any]) -> str:
    m = _REPO_API_RE.match(str(item.get("repository_url") or ""))
    if m and valid_repo(m.group(1)):
        return m.group(1)
    m = _REPO_HTML_RE.match(str(item.get("html_url") or ""))
    if m and valid_repo(m.group(1)):
        return m.group(1)
    return ""


def _fetch_with_fallback(path: str, candidates: list[GitHub]) -> Any:
    last_err: GhError | None = None
    for idx, gh in enumerate(candidates):
        try:
            return gh.api_get(path)
        except GhError as e:
            last_err = e
            if _is_perm_or_missing(e) and idx + 1 < len(candidates):
                continue
            raise
    if last_err is not None:
        raise last_err
    return []


def _configs_for_author(seen: list[tuple[GitHub, str]], author: str) -> tuple[str, ...]:
    cfgs = [gh.config_dir for gh, login in seen if login.casefold() == author.casefold()]
    return tuple(dict.fromkeys(cfgs))


def _target_if_authored(
    repo: str,
    kind: Kind,
    number: int,
    raw: dict[str, Any],
    seen: list[tuple[GitHub, str]],
    *,
    default_url: str = "",
    title: str = "",
    updated_key: str = "updated_at",
) -> Target | None:
    author = str((raw.get("user") or {}).get("login") or "")
    cfgs = _configs_for_author(seen, author)
    if not cfgs:
        return None
    return Target(
        repo=repo,
        kind=kind,
        number=number,
        item_id=int(raw.get("id") or number),
        url=str(raw.get("html_url") or default_url),
        author=author,
        title=title,
        body=str(raw.get("body") or ""),
        updated_at=str(raw.get(updated_key) or ""),
        gh_configs=cfgs,
    )


def _collect_item_targets(
    repo: str,
    number: int,
    is_pr: bool,
    item: dict[str, Any],
    seen: list[tuple[GitHub, str]],
    since_iso: str | None,
    *,
    errors: list[str] | None = None,
) -> list[Target]:
    """Gather all authored targets (item body, conversation comments, PR reviews and inline comments)."""
    accounts = [gh for gh, _ in seen]
    out: list[Target] = []
    seg = "pull" if is_pr else "issues"
    root = _target_if_authored(
        repo, "pr" if is_pr else "issue", number, item, seen,
        default_url=f"https://github.com/{repo}/{seg}/{number}", title=str(item.get("title") or ""),
    )
    if root is not None:
        out.append(root)

    def fetch_list(path: str) -> list[dict[str, Any]]:
        try:
            return list(_fetch_with_fallback(path, accounts) or [])
        except GhError as e:
            if errors is None:
                raise
            errors.append(f"{repo}#{number} ({path}): {e}")
            return []

    since_q = f"since={since_iso}&" if since_iso else ""
    for comment in fetch_list(f"repos/{repo}/issues/{number}/comments?{since_q}per_page=100"):
        t = _target_if_authored(repo, "issue_comment", number, comment, seen)
        if t is not None:
            out.append(t)
    if not is_pr:
        return out
    for review in fetch_list(f"repos/{repo}/pulls/{number}/reviews?per_page=100"):
        if review.get("state") == "PENDING" or not str(review.get("body") or "").strip():
            continue
        t = _target_if_authored(
            repo, "review", number, review, seen,
            default_url=f"https://github.com/{repo}/pull/{number}#pullrequestreview-{review['id']}",
            updated_key="submitted_at",
        )
        if t is not None:
            out.append(t)
    for rcomment in fetch_list(f"repos/{repo}/pulls/{number}/comments?{since_q}per_page=100"):
        t = _target_if_authored(repo, "review_comment", number, rcomment, seen)
        if t is not None:
            out.append(t)
    return out


def collect_targets(
    accounts: list[GitHub],
    scope: list[str],
    since_iso: str,
    *,
    repo_filter: str | None = None,
    errors: list[str] | None = None,
) -> list[Target]:
    """Search recent activity across all accounts and return authored targets, deduplicated with candidate configs."""
    discovered: dict[tuple[str, int, bool], tuple[dict[str, Any], list[tuple[GitHub, str]]]] = {}
    for gh in accounts:
        me = gh.whoami()
        for qualifier in ("is:pull-request", "is:issue"):
            items = gh.search_issues(f"{qualifier} involves:{me} updated:>={since_iso}", per_page=50)
            for item in items:
                repo = _repo_from_item(item)
                number = item.get("number")
                if not repo or not isinstance(number, int):
                    continue
                if not repo_allowed(repo, scope):
                    continue
                if repo_filter and not repo_allowed(repo, [repo_filter]):
                    continue
                is_pr = qualifier == "is:pull-request" or "pull_request" in item
                key = (repo, number, is_pr)
                if key not in discovered:
                    discovered[key] = (item, [(gh, me)])
                elif not any(g.config_dir == gh.config_dir and login == me for g, login in discovered[key][1]):
                    discovered[key][1].append((gh, me))
    targets: list[Target] = []
    for (repo, number, is_pr), (item, seen) in discovered.items():
        targets.extend(_collect_item_targets(repo, number, is_pr, item, seen, since_iso, errors=errors))
    return targets


def collect_pr_targets(accounts: GitHub | list[GitHub], repo: str, number: int) -> list[Target]:
    """Inspect a single PR across candidate accounts (falling back on 403/404): body, comments, reviews, inline comments."""
    if not valid_repo(repo):
        raise ValueError(f"bad repository name: {repo!r}")
    candidates = [accounts] if isinstance(accounts, GitHub) else list(accounts)
    seen: list[tuple[GitHub, str]] = []
    pr_data: dict[str, Any] | None = None
    last_err: GhError | None = None
    for gh in candidates:
        try:
            pr = gh.api_get(f"repos/{repo}/pulls/{number}")
            me = gh.whoami()
        except GhError as e:
            if _is_perm_or_missing(e):
                last_err = e
                continue
            raise
        if pr_data is None:
            pr_data = pr
        seen.append((gh, me))
    if pr_data is None or not seen:
        if last_err is not None:
            raise last_err
        raise GhError(f"could not read {repo}#{number}")
    return _collect_item_targets(repo, number, True, pr_data, seen, since_iso=None)


def apply_target(target: Target, accounts_by_cfg: dict[str, GitHub], store: Store) -> Action:
    """Re-fetch, verify ownership, back up original body in SQLite, edit Tier 1 footer, and verify result."""
    method, path = endpoint_for(target)
    candidates = [accounts_by_cfg[c] for c in (target.gh_configs or ("",)) if c in accounts_by_cfg]
    if not candidates:
        return Action(target, "error", "no matching gh account", "")
    logged_backup = False
    had_author_mismatch = False
    for idx, gh in enumerate(candidates):
        has_next = idx + 1 < len(candidates)
        try:
            current = gh.api_get(path)
            me = gh.whoami()
        except GhError as e:
            if _is_perm_or_missing(e) and has_next:
                continue
            return Action(target, "error", str(e), "")
        fetched_author = str((current.get("user") or {}).get("login") or "")
        if fetched_author.casefold() != me.casefold():
            had_author_mismatch = True
            if has_next:
                continue
            return Action(target, "skipped", "author mismatch", "")
        fetched_body = str(current.get("body") or "")
        finding = analyze_body(fetched_body)
        if finding is None:
            return Action(target, "skipped", "already clean", "")
        if finding.tier == "alert":
            return Action(target, "alert", finding.reason, finding.matched, fetched_body)
        if not logged_backup:
            store.log_scrub(
                repo=target.repo,
                kind=target.kind,
                url=target.url,
                matched=finding.matched,
                original_body=fetched_body,
                new_body=finding.new_body,
            )
            logged_backup = True
        try:
            updated = gh.api_write(method, path, {"body": finding.new_body})
        except GhError as e:
            if _is_perm_or_missing(e) and has_next:
                continue
            return Action(target, "error", str(e), finding.matched, finding.new_body)
        returned_body = str(updated.get("body") or "")
        after = analyze_body(returned_body)
        if after is not None and after.tier == "footer":
            return Action(target, "error", "footer still present after write", after.matched, returned_body)
        residual = after if after is not None and after.tier == "alert" else None
        return Action(target, "scrubbed", finding.reason, finding.matched, returned_body, residual_alert=residual)
    if had_author_mismatch:
        return Action(target, "skipped", "author mismatch", "")
    return Action(target, "error", "all candidate gh accounts failed", "")


def _alert_key(url: str, matched: str) -> str:
    digest = hashlib.sha256(matched.encode("utf-8")).hexdigest()[:12]
    return f"scrub-alert:{url}:{digest}"


def run_watch(
    cfg: Config,
    store: Store,
    accounts: list[GitHub],
    log: Callable[[str], None],
    *,
    now_dt: datetime | None = None,
    send: Callable[..., Delivery] = notify,
) -> int:
    """One periodic attribution-hygiene sweep for the watcher."""
    now_dt = (now_dt or datetime.now(UTC)).astimezone(UTC)
    started_iso = utc(now_dt)
    prev = store.get("scrub_since")
    since_iso = utc(now_dt - timedelta(hours=24)) if prev is None else utc(parse_utc(prev) - timedelta(minutes=5))

    def ping(title: str, msg: str, url: str = "") -> None:
        d = send(title, msg, url, cfg.notify_cmd)
        if d.error:
            log(f"notification via {d.backend}: {d.error}")

    def alert_once(target: Target, title: str, msg: str, matched: str) -> None:
        key = _alert_key(target.url, matched)
        if store.get(key) is not None:
            return
        store.put(key, started_iso)
        ping(title, msg, target.url)

    def notify_alert(target: Target, reason: str, matched: str, prefix: str = "alert") -> None:
        log(f"scrub: {prefix} {target.kind} {target.url} ({reason})")
        alert_once(
            target,
            f"steward scrub: attribution alert on {target.repo}#{target.number}",
            f"{reason}: {matched[:120]}",
            matched,
        )

    for gh in accounts:
        if not gh.auth_ok():
            where = f"GH_CONFIG_DIR={gh.config_dir} " if gh.config_dir else ""
            log(f"scrub: gh is not logged in ({where or 'default config'})")
            if store.once_per_day(f"scrub-auth:{gh.config_dir}"):
                ping("steward scrub: GitHub login needed", f"Run: {where}gh auth login")
            return 1

    item_errors: list[str] = []
    try:
        targets = collect_targets(accounts, cfg.scrub_scope, since_iso, errors=item_errors)
    except GhError as e:
        log(f"scrub: search failed: {e}")
        return 1
    had_error = bool(item_errors)
    for err in item_errors:
        log(f"scrub: fetch failed: {err}")

    accounts_by_cfg = {a.config_dir: a for a in accounts}
    applied = 0
    cap_logged = False
    scrubbed: list[Action] = []

    for target in targets:
        if target.title:
            tf = analyze_title(target.title)
            if tf is not None:
                notify_alert(target, tf.reason, tf.matched)
        bf = analyze_body(target.body)
        if bf is None:
            continue
        if bf.tier == "alert":
            notify_alert(target, bf.reason, bf.matched)
            continue
        if cfg.scrub_mode == "notify":
            log(f"scrub: footer found on {target.kind} {target.url}")
            alert_once(
                target,
                f"steward scrub: footer found on {target.repo}#{target.number}",
                f"{bf.matched[:120]} (run: steward scrub {target.repo}#{target.number} --apply)",
                bf.matched,
            )
            continue
        if applied >= cfg.scrub_max_per_run:
            if not cap_logged:
                log(f"scrub: per-run cap ({cfg.scrub_max_per_run}) reached")
                cap_logged = True
            continue
        act = apply_target(target, accounts_by_cfg, store)
        if act.status == "scrubbed":
            applied += 1
            scrubbed.append(act)
            log(f"scrub: scrubbed {target.kind} {target.url} ({act.reason})")
            if act.residual_alert is not None:
                notify_alert(target, act.residual_alert.reason, act.residual_alert.matched, prefix="residual alert")
        elif act.status == "alert":
            notify_alert(target, act.reason, act.matched)
        elif act.status == "error":
            had_error = True
            log(f"scrub: error on {target.url}: {act.reason}")
            if is_permission_error(act.reason) and store.once_per_day(f"scrub-perm:{target.repo}"):
                ping(f"steward scrub: no write access to {target.repo}", act.reason[:200], target.url)

    if scrubbed:
        labels = [f"{a.target.repo}#{a.target.number} ({a.target.kind})" for a in scrubbed[:5]]
        extra = f" (+{len(scrubbed) - 5} more)" if len(scrubbed) > 5 else ""
        ping(
            f"steward scrub: cleaned {len(scrubbed)} post(s)",
            ", ".join(labels) + extra,
            scrubbed[0].target.url,
        )

    if not cap_logged and not had_error:
        store.put("scrub_since", started_iso)
    return 1 if had_error else 0
