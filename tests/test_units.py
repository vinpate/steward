"""Unit tests for the deterministic core: diff parsing, findings logic, schemas, reviewer selection."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from steward import agents, diffparse, findings, schema
from steward.config import Config, Paths
from steward.findings import Finding
from steward.schema import Candidate, Verdict
from steward.staging import Change, Rule, area_of

DIFF = """diff --git a/a.py b/a.py
index 1..2 100644
--- a/a.py
+++ b/a.py
@@ -1,3 +1,4 @@
 one
-two
+TWO
+three
 four
@@ -20,2 +21,3 @@ def f():
 x
+y
 z
diff --git a/new.py b/new.py
new file mode 100644
--- /dev/null
+++ b/new.py
@@ -0,0 +1,2 @@
+a
+b
\\ No newline at end of file
diff --git a/gone.py b/gone.py
deleted file mode 100644
--- a/gone.py
+++ /dev/null
@@ -1,2 +0,0 @@
-x
-y
diff --git a/del.py b/del.py
--- a/del.py
+++ b/del.py
@@ -5,2 +4,0 @@
-p
-q
"""


def test_diffparse_ranges_and_added_lines():
    d = diffparse.parse(DIFF)
    assert d["a.py"].ranges == [(1, 4), (21, 23)]
    assert d["a.py"].added == {2, 3, 22}
    assert d["new.py"].ranges == [(1, 2)] and d["new.py"].added == {1, 2}
    assert "gone.py" not in d
    assert d["del.py"].ranges == [] and not d["del.py"].in_hunk(4)
    assert d["a.py"].in_hunk(4) and not d["a.py"].in_hunk(5) and d["a.py"].in_hunk(23)


def test_diffparse_nearest_hunk_line():
    d = diffparse.parse(DIFF)["a.py"]
    assert d.nearest_hunk_line(3) == 3
    assert d.nearest_hunk_line(6) == 4  # 2 below the first hunk
    assert d.nearest_hunk_line(19) == 21
    assert d.nearest_hunk_line(12) is None


def cand(**over) -> Candidate:
    base = {"file": "a.py", "line": 2, "severity": "important", "short_summary": "bug", "summary": "it breaks",
            "failure_scenario": "x -> y", "evidence": ["a.py:2 TWO"], "confidence": 90}
    base.update(over)
    return Candidate(**base)


DIFFS = diffparse.parse(DIFF)


def test_normalize_scope_paths_and_cleaning():
    cs = [
        cand(),
        cand(file="../etc/passwd"),
        cand(file="/etc/passwd"),
        cand(file="~/.ssh/id"),
        cand(file="./a.py", line=12, short_summary="far away"),  # outside hunks -> pre-existing
        cand(line=6, short_summary="near"),  # snapped to 4
        cand(evidence=[]),
        cand(summary="  "),
        cand(short_summary="x\x1b[31m" + "y" * 200, confidence=250),
        cand(file="untouched.py", line=3),
    ]
    kept, dropped = findings.normalize("correctness", cs, DIFFS)
    reasons = [d.reason for d in dropped]
    assert sum("unsafe" in r for r in reasons) == 3
    assert any("no evidence" in r for r in reasons) and any("no summary" in r for r in reasons)
    by = {f.short_summary[:8]: f for f in kept}
    assert by["far away"].severity == "pre_existing" and by["far away"].file == "a.py"
    assert by["near"].line == 4 and "moved" in by["near"].note
    long = next(f for f in kept if f.short_summary.startswith("x[31m"))  # the ESC byte is removed
    assert len(long.short_summary) <= 80 and long.confidence == 100
    assert next(f for f in kept if f.file == "untouched.py").severity == "pre_existing"
    assert len({f.id for f in kept}) == len(kept) and all(f.id.startswith("corr-") for f in kept)


def test_normalize_caps_per_specialist():
    cs = [cand(line=1, severity="nit", confidence=99 - i) for i in range(4)] + [cand(line=3, confidence=50 + i) for i in range(5)]
    kept, dropped = findings.normalize("security", cs, DIFFS)
    assert len(kept) == 5
    assert sum(f.severity == "nit" for f in kept) <= 2
    assert all(f.severity == "important" for f in kept[:4])
    assert any("cap" in d.reason for d in dropped)


def mk(id_, line=2, sev="important", file="a.py", conf=90, source="correctness") -> Finding:
    return Finding(id=id_, source=source, file=file, line=line, severity=sev, short_summary=f"s{id_}", summary="s",
                   failure_scenario="f", evidence=[f"{file}:{line} q{id_}"], confidence=conf)


def test_apply_verdicts():
    fs = [mk("a"), mk("b"), mk("c"), mk("d"), mk("e", line=3)]
    vs = [Verdict(id="a", verdict="CONFIRMED", confidence=95, note="ok"),
          Verdict(id="b", verdict="REFUTED", confidence=90, note="guarded upstream"),
          Verdict(id="c", verdict="PLAUSIBLE", confidence=85, note="depends"),
          Verdict(id="e", verdict="CONFIRMED", confidence=60, note="weak"),
          Verdict(id="zzz", verdict="CONFIRMED", confidence=99, note="invented")]
    kept, dropped = findings.apply_verdicts(fs, vs, DIFFS, 80)
    assert [f.id for f in kept] == ["a", "c"]
    assert kept[1].label == "question (non-blocking)" and kept[0].label == "issue (blocking)"
    reasons = {d.finding.id: d.reason for d in dropped}
    assert "refuted" in reasons["b"] and "no verdict" in reasons["d"] and "60 < 80" in reasons["e"]


def test_apply_verdicts_line_correction_only_inside_hunks():
    a, b = mk("a"), mk("b")
    vs = [Verdict(id="a", verdict="CONFIRMED", confidence=95, note="", corrected_line=22),
          Verdict(id="b", verdict="CONFIRMED", confidence=95, note="", corrected_line=12)]
    kept, _ = findings.apply_verdicts([a, b], vs, DIFFS, 80)
    assert kept[0].line == 22 and "corrected" in kept[0].note
    assert kept[1].line == 2


def test_dedupe_rank_cap_anchor():
    fs = [mk("a", line=2, sev="nit", conf=99, source="tests"), mk("b", line=3, conf=80, source="security"),
          mk("c", line=22), mk("d", line=40, sev="pre_existing"), mk("e", file="b.py", line=2)]
    for f in fs:
        f.verdict, f.verifier_confidence = "CONFIRMED", 90
    merged = findings.dedupe(fs)
    first = next(f for f in merged if f.file == "a.py" and f.line in (2, 3))
    assert first.id == "b" and first.severity == "important"  # important beats a nit on a nearby line
    assert any("tests: sa" in x for x in first.also) and "a.py:2 qa" in first.evidence
    assert len(merged) == 4
    kept, over = findings.rank_and_cap(merged, {"important": 1, "nit": 5, "pre_existing": 0})
    assert [f.severity for f in kept] == ["important"]
    assert len(over) == 3 and all("cap" in d.reason for d in over)
    findings.anchor(merged, DIFFS)
    anch = {f.id: f.anchorable for f in merged}
    assert anch["b"] and anch["c"] and not anch["d"] and not anch["e"]


def test_comment_body_is_bounded_and_built_from_fields():
    f = mk("a")
    f.summary = "x" * 2000
    body = findings.comment_body(f)
    assert len(body) <= 900 and body.startswith("**issue (blocking): sa** (Important)")


def test_schema_inlined_and_valid():
    for model in (schema.SpecialistOutput, schema.VerifierOutput, schema.SmokeOutput):
        s = schema.json_schema(model)
        text = json.dumps(s)
        assert "$ref" not in text and "$defs" not in text and "title" not in s
    s = schema.json_schema(schema.SpecialistOutput)
    item = s["properties"]["findings"]["items"]
    assert set(item["required"]) >= {"file", "line", "severity", "summary", "failure_scenario", "evidence"}
    assert item["properties"]["severity"]["enum"] == ["important", "nit", "pre_existing"]
    assert "minimum" not in text and "maxLength" not in text  # limits are enforced in code


def change(files, adds=10, dels=0, roots=None) -> Change:
    ch = Change(label="x", mode="pr", repo="a/b", number=1, url="", head="h", base="b", merge_base="m", wt=Path("/tmp"))
    ch.files = files
    for f in files:
        ch.areas.setdefault(area_of(f, roots or Config().area_roots), []).append(f)
    ch.adds, ch.dels = adds, dels
    return ch


def test_area_of():
    roots = Config().area_roots
    assert area_of("packages/api/src/x.ts", roots) == "packages/api"
    assert area_of("packages/README.md", roots) == "packages"
    assert area_of("docs/a.md", roots) == "docs"
    assert area_of("README.md", roots) == "root"


def test_select_reviewers():
    cfg = Config()
    assert agents.select(change(["packages/api/a.ts"], adds=10), cfg).names == ["correctness", "security"]
    big = agents.select(change(["packages/api/a.ts"], adds=200), cfg)
    assert big.names == ["correctness", "security", "tests"]
    assert "architecture" in agents.select(change(["packages/api/a.ts", "packages/web/b.ts"], adds=200), cfg).names
    assert "architecture" in agents.select(change(["packages/api/src/index.ts"], adds=200), cfg).names
    assert "architecture" in agents.select(change(["db/migrations/001.sql"], adds=200), cfg).names
    assert agents.select(change(["docs/a.md"], adds=200), cfg).names == ["correctness", "security"]
    assert "architecture" not in agents.select(change(["src/a.ts", "tests/a.test.ts", ".github/ci.yml"], adds=200), cfg).names
    assert "architecture" in agents.select(change(["src/a.ts", "db/migrations/001.sql"], adds=200), cfg).names
    assert agents.select(change(["a.ts"], adds=1), cfg, depth="deep").names == list(agents.SPECIALISTS)
    assert agents.select(change(["a.ts"], adds=900), cfg, depth="light").names == ["correctness", "security"]
    assert agents.select(change(["a.ts"]), cfg, only=["tests", "tests"]).names == ["tests"]
    with pytest.raises(ValueError):
        agents.select(change(["a.ts"]), cfg, only=["style"])


def test_prompts_inline_trusted_rules_safely():
    ch = change(["a.ts"])
    ch.rules = [Rule("REVIEW.md", "the whole repo", "REVIEW.md.txt", "Use {braces} and $vars freely")]
    sp = agents.system_prompt("security", ch, Config())
    assert "Use {braces} and $vars freely" in sp and "{rules}" not in sp and "Your focus: security" in sp
    vp = agents.verifier_prompt(ch, [mk("corr-1")])
    assert '"id": "corr-1"' in vp and "untrusted" in vp
    small = Config()
    small.rules_inline_bytes = 10
    assert ".pr-review/rules/REVIEW.md.txt" in agents.system_prompt("correctness", ch, small)


def test_config_layers(tmp_path, monkeypatch):
    paths = Paths(tmp_path / "c", tmp_path / "s", tmp_path / "d", tmp_path / "k")
    paths.ensure()
    (paths.config / "config.toml").write_text('[review]\nmodel = "m1"\nlight_lines = 5\n[watch]\nwatch_repos = ["acme"]\n')
    cfg = Config.load(paths, env={"STEWARD_LIGHT_LINES": "7", "STEWARD_KEEP_API_KEY": "yes"})
    assert cfg.model == "m1" and cfg.light_lines == 7 and cfg.keep_api_key is True and cfg.watch_repos == ["acme"]
    assert Config.load(paths, env={"STEWARD_WATCH_REPOS": "a, b/c"}).watch_repos == ["a", "b/c"]
    cfg = Config.load(paths, env={"STEWARD_EFFORT": "high", "STEWARD_VERIFIER_EFFORT": "max"})
    assert (cfg.effort, cfg.effective_verifier_effort) == ("high", "max")
    assert Config.load(paths, env={"STEWARD_EFFORT": "xhigh"}).effective_verifier_effort == "xhigh"
    with pytest.raises(ValueError):  # a typo would otherwise fail every stage at run time
        Config.load(paths, env={"STEWARD_EFFORT": "hihg"})
    (paths.config / "config.toml").write_text("nonsense = 1\n")
    with pytest.raises(ValueError):
        Config.load(paths, env={})


def test_sanitize_ignores_case(tmp_path):
    from steward import gitops
    (tmp_path / ".Claude").mkdir()
    (tmp_path / ".Claude" / "settings.json").write_text("{}")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "claude.md").write_text("x")
    (tmp_path / ".PR-Review").mkdir()
    (tmp_path / "keep.py").write_text("x")
    assert gitops.sanitize(tmp_path) == [".Claude", ".PR-Review", "sub/claude.md"]
    assert sorted(p.name for p in tmp_path.iterdir()) == ["keep.py", "sub"]


def test_report_name_keeps_dots(tmp_path):
    from steward import report
    ch = Change(mode="pr", repo="vercel/next.js", number=1, head="a" * 40, base="b" * 40, merge_base="b" * 40,
                wt=tmp_path, label="vercel/next.js#1", url="")
    data = {"reviewers": [], "selection_reasons": []}
    import unittest.mock as m
    with m.patch.object(report, "to_json", return_value=data), m.patch.object(report, "to_markdown", return_value=""):
        md, js, _ = report.write(tmp_path, ch, None, "m")
    assert js.name == "vercel__next.js-1-aaaaaaa.json" and md.name == "vercel__next.js-1-aaaaaaa.md"
    assert report.latest_for(tmp_path, "vercel/next.js", 1) == js


def test_auto_mode_needs_watch_repos(env):
    with pytest.raises(ValueError, match="watch_repos"):
        Config.load(Paths.from_env(), env={"STEWARD_WATCH_MODE": "auto"})
    assert Config.load(Paths.from_env(), env={"STEWARD_WATCH_MODE": "auto", "STEWARD_WATCH_REPOS": "acme"}).watch_repos == ["acme"]
    assert Config.load(Paths.from_env(), env={"STEWARD_WATCH_MODE": "auto", "STEWARD_AUTO_REPOS": "acme/api"}).auto_repos == ["acme/api"]
    # the watcher only sees watch_repos, so a repo named outside it would never be reviewed
    scoped = {"STEWARD_WATCH_MODE": "auto", "STEWARD_WATCH_REPOS": "acme"}
    assert Config.load(Paths.from_env(), env=scoped | {"STEWARD_AUTO_REPOS": "Acme/api"}).auto_scope == ["Acme/api"]
    with pytest.raises(ValueError, match="other/repo outside watch_repos"):
        Config.load(Paths.from_env(), env=scoped | {"STEWARD_AUTO_REPOS": "acme/api other/repo"})
    # a blank TOML entry must not read as "every repo"
    paths = Paths.from_env()
    paths.config.mkdir(parents=True)
    (paths.config / "config.toml").write_text('[watch]\nwatch_mode = "auto"\nauto_repos = [""]\n')
    with pytest.raises(ValueError, match="needs auto_repos or watch_repos"):
        Config.load(paths)


def test_blocking_verdict_config(env):
    with pytest.raises(ValueError, match="blocking_verdict"):
        Config.load(Paths.from_env(), env={"STEWARD_BLOCKING_VERDICT": "block"})
    assert Config(blocking_verdict="comment").blocking_event == "COMMENT"
    assert Config(blocking_verdict="request_changes").blocking_event == "REQUEST_CHANGES"


def test_open_review_commit_tracks_latest_unresolved_review(monkeypatch):
    import json

    from steward.github import GitHub

    payloads: list[list[dict]] = []

    def fake_run(cmd, **kw):
        return type("P", (), {"returncode": 0, "stdout": json.dumps(payloads.pop(0)), "stderr": ""})()

    monkeypatch.setattr("steward.github.subprocess.run", fake_run)
    payloads.append([
        {"user": {"login": "me"}, "state": "COMMENTED", "commit_id": "c1"},
        {"user": {"login": "other"}, "state": "APPROVED", "commit_id": "c9"},
        {"user": {"login": "me"}, "state": "APPROVED", "commit_id": "c2"},
        {"user": {"login": "me"}, "state": "COMMENTED", "commit_id": "c3"},
        {"user": {"login": "me"}, "state": "PENDING", "commit_id": "c4"},
    ])
    assert GitHub().open_review_commit("acme/mono", 7, "me") == "c3"

    payloads.append([
        {"user": {"login": "me"}, "state": "CHANGES_REQUESTED", "commit_id": "c1"},
        {"user": {"login": "me"}, "state": "APPROVED", "commit_id": "c2"},
    ])
    assert GitHub().open_review_commit("acme/mono", 7, "me") == ""


def test_safe_md_escapes_math_outside_code_spans():
    from steward import post, report

    evidence = (
        "metal/scripts/on-host.sh:350 if [[ $status -eq 0 && -d /etc/qr-host ]]; then; "
        'metal/scripts/on-host.sh:351 printf \'%s\\n\' "${settings[@]}"'
    )
    escaped = report.safe_md(evidence)
    assert r"\$status" in escaped and r'"\${settings[@]}"' in escaped
    assert report.safe_md("$$") == r"\$\$"
    assert report.safe_md(r"\$a") == r"\$a"
    assert report.safe_md(r"\\$a") == r"\\\$a"
    assert report.safe_md("`$status` and $other") == r"`$status` and \$other"
    assert report.safe_md("```sh\n$a $b\n```\n$c") == "```sh\n$a $b\n```\n\\$c"
    assert report.safe_md("`if [[ $status && $x…") == r"`if [[ \$status && \$x…"

    f = mk("a")
    f.verdict = "CONFIRMED"
    f.anchorable = True
    f.summary = 'runs $status and "${settings[@]}"'
    f.evidence = [evidence]
    data = {
        "status": "ok",
        "change": {"head": "h" * 40, "files": ["a.py"]},
        "findings": [f.to_dict()],
    }
    inline, fallback = post.pending_payload(data)
    assert r"\$status" in inline["comments"][0]["body"]
    assert r'"\${settings[@]}"' in inline["comments"][0]["body"]
    assert r"\$status" in fallback["body"] and r'"\${settings[@]}"' in fallback["body"]
    sub_inline, sub_fallback = post.submitted_payload(data, "REQUEST_CHANGES")
    assert r"\$status" in sub_inline["comments"][0]["body"]
    assert r'"\${settings[@]}"' in sub_inline["comments"][0]["body"]
    assert r"\$status" in sub_fallback["body"] and r'"\${settings[@]}"' in sub_fallback["body"]
    cmt = post.comment_markdown(data)
    assert r"\$status" in cmt and r'"\${settings[@]}"' in cmt
