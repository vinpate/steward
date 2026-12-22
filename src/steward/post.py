"""Turn a saved review (JSON) into a PENDING/submitted GitHub review or a single PR comment.

Everything posted reads as your own review: the findings, with no note on how they were found.
"""

from __future__ import annotations

from steward.findings import Finding, comment_body
from steward.report import safe_md
from steward.scrub import strip_footer_only


def _count_phrase(count: int, singular: str, plural: str) -> str:
    return f"1 {singular}" if count == 1 else f"{count} {plural}"


def _finding_bullets(fs: list[Finding]) -> str:
    return "\n".join(
        f"- `{f.file}:{f.line}` **{safe_md(f.label)}: {safe_md(f.short_summary)}** — {safe_md(f.summary)}"
        for f in fs
    )


def review_event(
    data: dict,
    *,
    pr_state: str = "OPEN",
    viewer: str = "",
    is_draft: bool = False,
    blocking_event: str = "REQUEST_CHANGES",
) -> str:
    """GitHub review event ('REQUEST_CHANGES' | 'COMMENT' | 'APPROVE'), or '' when nothing should be submitted.

    Only blocking findings hold a PR back: nits, questions and pre-existing issues ride along as comments on an
    approval, so a fixed PR reaches an approved state without a person. A partial run never approves.
    """
    fs = [Finding.from_dict(f) for f in data["findings"]]
    partial = data["status"] == "partial" or bool(data.get("unverified"))
    if any(f.blocking for f in fs):
        event = blocking_event
    elif partial:
        event = "COMMENT"
    else:
        event = "APPROVE"
    author = str(data.get("change", {}).get("author") or "")
    own_pr = bool(viewer and author and viewer.casefold() == author.casefold())
    if pr_state.upper() != "OPEN":
        return "COMMENT" if (fs or partial) else ""
    if own_pr or (is_draft and event == "APPROVE"):
        return "COMMENT"
    return event


def summary_line(data: dict) -> str:
    """Short plain summary for a submitted review body."""
    fs = [Finding.from_dict(f) for f in data["findings"]]
    partial = data["status"] == "partial" or bool(data.get("unverified"))
    blocking = sum(1 for f in fs if f.blocking)
    nits = sum(1 for f in fs if f.severity == "nit" and f.verdict != "PLAUSIBLE")
    questions = sum(1 for f in fs if f.verdict == "PLAUSIBLE")
    pre = sum(1 for f in fs if f.severity == "pre_existing" and f.verdict != "PLAUSIBLE")
    parts: list[str] = []
    if blocking:
        parts.append(_count_phrase(blocking, "blocking issue", "blocking issues"))
    if nits:
        parts.append(_count_phrase(nits, "nit", "nits"))
    if questions:
        parts.append(_count_phrase(questions, "question", "questions"))
    if pre:
        parts.append(_count_phrase(pre, "pre-existing issue", "pre-existing issues"))
    if parts:
        suffix = " (partial review)" if partial else ""
        return ", ".join(parts) + suffix + "."
    if partial:
        return "Partial review: no verified issues found, but one or more review stages did not complete."
    return "No issues found."


def pending_payload(data: dict) -> tuple[dict, dict]:
    """(inline payload, body-only fallback). No `event` key, so GitHub keeps the review PENDING."""
    head = data["change"]["head"]
    fs = [Finding.from_dict(f) for f in data["findings"]]
    anchored = [f for f in fs if f.anchorable]
    files = set(data["change"]["files"])
    comments = [
        {"path": f.file, "line": f.line, "side": "RIGHT", "body": strip_footer_only(safe_md(comment_body(f)))}
        for f in anchored
        if f.file in files
    ]
    inline = {"commit_id": head, "comments": comments}
    fallback = {"commit_id": head, "body": strip_footer_only(_finding_bullets(fs))}
    return inline, fallback


def submitted_payload(data: dict, event: str) -> tuple[dict, dict]:
    """(inline payload, body-only fallback) with `event` set so GitHub submits the review immediately."""
    head = data["change"]["head"]
    fs = [Finding.from_dict(f) for f in data["findings"]]
    files = set(data["change"]["files"])
    anchored = [f for f in fs if f.anchorable and f.file in files]
    anchored_ids = {id(f) for f in anchored}
    unanchored = [f for f in fs if id(f) not in anchored_ids]
    comments = [
        {"path": f.file, "line": f.line, "side": "RIGHT", "body": strip_footer_only(safe_md(comment_body(f)))}
        for f in anchored
    ]
    summary = summary_line(data)
    inline_body = strip_footer_only(summary + ("\n\n" + _finding_bullets(unanchored) if unanchored else ""))
    inline: dict = {"commit_id": head, "event": event, "body": inline_body}
    if comments:
        inline["comments"] = comments
    fallback_body = strip_footer_only(summary + ("\n\n" + _finding_bullets(fs) if fs else ""))
    fallback: dict = {"commit_id": head, "event": event, "body": fallback_body}
    return inline, fallback


def comment_markdown(data: dict) -> str:
    """The same text a submitted review carries: the summary, then every finding."""
    fs = [Finding.from_dict(f) for f in data["findings"]]
    return strip_footer_only(summary_line(data) + ("\n\n" + _finding_bullets(fs) if fs else ""))
