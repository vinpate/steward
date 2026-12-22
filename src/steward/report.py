"""Write the review as markdown (for people) and JSON (for steward post, stats and later tooling)."""

from __future__ import annotations

import json
import re
from pathlib import Path

from steward import __version__, gitops
from steward.findings import SEVERITY_WORD, Dropped, Finding
from steward.pipeline import Review
from steward.staging import Change
from steward.store import now

REPORT_VERSION = 1

_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)", re.DOTALL)
_UNESCAPED_DOLLAR = re.compile(r"(?<!\\)((?:\\\\)*)\$")


def _escape_math(s: str) -> str:
    """Escape unescaped `$` outside balanced code spans so GitHub does not parse prose as LaTeX."""
    out: list[str] = []
    pos = 0
    for m in _CODE_SPAN.finditer(s):
        out.append(_UNESCAPED_DOLLAR.sub(r"\1\\$", s[pos : m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(_UNESCAPED_DOLLAR.sub(r"\1\\$", s[pos:]))
    return "".join(out)


def safe_md(s: str) -> str:
    """Neutralise markup in model-written text: no @mentions, raw HTML, remote images or LaTeX math."""
    s = s.replace("<", "&lt;").replace("![", "!\\[")
    s = re.sub(r"@(?=\w)", "@​", s)
    return _escape_math(s)


def base_name(ch: Change) -> str:
    sha7 = ch.head[:7]
    if ch.mode == "pr":
        return f"{gitops.slug(ch.repo)}-{ch.number}-{sha7}"
    return f"{gitops.slug(ch.repo)}-branch-{sha7}"


def to_json(ch: Change, review: Review, model: str, engine: str = "steward", billing: str = "plan") -> dict:
    """`model` is the configured finder model, used only when no stage recorded the model it ran on."""
    return {
        "version": REPORT_VERSION,
        "steward": __version__,
        "generated": now(),
        "model": next((s.model for s in review.stages if s.model), model),  # the first stage is a finder
        "engine": engine,
        "billing": billing,
        "change": {
            "label": ch.label, "mode": ch.mode, "repo": ch.repo, "number": ch.number, "url": ch.url,
            "head": ch.head, "base": ch.base, "merge_base": ch.merge_base,
            "title": ch.title, "author": ch.author, "adds": ch.adds, "dels": ch.dels,
            "files": ch.files, "files_all": ch.files_all, "areas": ch.areas,
            "skipped": [{"file": p, "reason": r} for p, r in ch.skipped],
            "rules": [{"path": r.path, "applies_to": r.applies_to} for r in ch.rules],
            "removed_from_checkout": ch.removed,
        },
        "status": review.status,
        "reviewers": review.selection.names,
        "selection_reasons": review.selection.reasons,
        "warnings": review.warnings,
        "findings": [f.to_dict() for f in review.findings],
        "unverified": [f.to_dict() for f in review.unverified],
        "dropped": [{"reason": d.reason, "finding": d.finding.to_dict()} for d in review.dropped],
        "stages": [s.to_dict() for s in review.stages],
        "denials": review.denials,
        "cost_usd": review.cost_usd,
        "duration_ms": review.duration_ms,
    }


def _item(n: int, f: Finding) -> str:
    lines = [
        f"{n}. **{safe_md(f.label)}: {safe_md(f.short_summary)}** - `{f.file}:{f.line}`"
        + ("" if f.anchorable or f.severity == "pre_existing" else " (not anchorable)"),
        f"   {safe_md(f.summary)}",
        f"   Failure scenario: {safe_md(f.failure_scenario)}",
        f"   Evidence: {safe_md('; '.join(f.evidence))}",
        f"   _{f.source} reviewer, confidence {f.confidence}; verifier {f.verdict} {f.verifier_confidence}: {safe_md(f.verifier_note)}_",
    ]
    if f.note:
        lines.append(f"   _note: {safe_md(f.note)}_")
    if f.also:
        lines.append(f"   _also flagged nearby: {safe_md('; '.join(f.also))}_")
    return "\n".join(lines)


def _left_out(dropped: list[Dropped], limit: int = 12) -> list[str]:
    out = [f"- `{d.finding.file}:{d.finding.line}` {safe_md(d.finding.short_summary)} ({d.finding.source}): {safe_md(d.reason)}"
           for d in dropped[:limit]]
    if len(dropped) > limit:
        out.append(f"- ...and {len(dropped) - limit} more (see the JSON report)")
    return out


def to_markdown(data: dict) -> str:
    ch = data["change"]
    fs = [Finding.from_dict(f) for f in data["findings"]]
    counts = {s: sum(1 for f in fs if f.severity == s) for s in SEVERITY_WORD}
    summary = ", ".join(f"{n} {SEVERITY_WORD[s].lower()}" for s, n in counts.items() if n) or "No findings."
    head = [
        "---",
        f"change: {ch['label']}",
        *( [f"url: {ch['url']}"] if ch.get("url") else [] ),
        f"head: {ch['head']}",
        f"base: {ch['base']}",
        f"model: {data['model']}",
        f"reviewers: {', '.join(data['reviewers'])}",
        f"engine: {data.get('engine', 'steward')}",
        f"billing: {data.get('billing', 'plan')}",
        f"status: {data['status']}",
        f"cost_usd: {data['cost_usd']}  # estimate; on billing=plan this is usage, not a bill",
        f"generated: {data['generated']}",
        "note: AI-generated draft from a local run; verify before acting on it",
        "---",
        "",
        f"# Review: {ch['label']}",
        "",
        f"**Summary:** {summary}",
        f"**Reviewers:** {', '.join(data['reviewers'])} ({safe_md('; '.join(data['selection_reasons']))})",
        f"**Not reviewed:** {', '.join(safe_md(json.dumps(s['file'])) for s in ch['skipped']) or 'none'}",
    ]
    if data["status"] in ("partial", "failed", "empty") or data["warnings"]:
        head += ["", "> **Warnings**"] + [f"> - {safe_md(w)}" for w in data["warnings"]]
    body: list[str] = []
    for sev, title in (("important", "Important"), ("nit", "Nits"), ("pre_existing", "Pre-existing")):
        items = [f for f in fs if f.severity == sev]
        if items:
            body += ["", f"## {title}", ""] + [_item(i, f) for i, f in enumerate(items, 1)]
    unverified = [Finding.from_dict(f) for f in data.get("unverified", [])]
    if unverified:
        body += ["", "## Not verified (the verifier failed; leads only, not postable)", ""]
        body += [_item(i, f) for i, f in enumerate(unverified, 1)]
    dropped = [Dropped(Finding.from_dict(d["finding"]), d["reason"]) for d in data["dropped"]]
    if dropped:
        body += ["", "## Left out", ""] + _left_out(dropped)
    return "\n".join(head + body) + "\n"


def body_of(md: str) -> str:
    """The markdown without its YAML front matter, which is for the local file."""
    if md.startswith("---\n"):
        md = md.split("\n---\n", 1)[1]
    return md.lstrip("\n")


def write(reviews_dir: Path, ch: Change, review: Review, model: str, engine: str = "steward",
          billing: str = "plan") -> tuple[Path, Path, dict]:
    data = to_json(ch, review, model, engine, billing)
    base = base_name(ch)  # with_suffix would cut "acme__next.js-1-abc" at its dot
    jpath = reviews_dir / f"{base}.json"
    mpath = reviews_dir / f"{base}.md"
    jpath.write_text(json.dumps(data, indent=1))
    mpath.write_text(to_markdown(data))
    return mpath, jpath, data


def latest_for(reviews_dir: Path, repo: str, number: int) -> Path | None:
    files = sorted(reviews_dir.glob(f"{gitops.slug(repo)}-{number}-*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None
