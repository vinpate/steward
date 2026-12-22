"""Antigravity CLI (`agy`) engine: hooks, runner, routing, sanitization, launchd and CLI."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from steward import agy, app, gitops, launchd
from steward.config import ENGINES, Config, Paths
from steward.runner import StageSpec
from steward.store import Store
from tests.conftest import FakeRunner, run_cli


@pytest.fixture
def store(env):
    p = Paths.from_env()
    p.ensure()
    s = Store(p.db)
    yield s
    s.close()


# --------------------------------------------------------------------------- hook logic
def test_pre_tool_use_allows_and_blocks(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "ok.txt").write_text("hi\n")
    (root / ".agents").mkdir()
    (root / ".agents" / "hooks.json").write_text("{}\n")
    outside = tmp_path / "secret.txt"
    outside.write_text("secret\n")
    os.symlink(outside, root / "escape.txt")
    real_root = os.path.realpath(root)

    def check(tool: str, args: dict, cwd: str | None = None, root_arg: str = real_root):
        return agy.evaluate_pre_tool_use(
            {"cwd": cwd or real_root, "toolCall": {"name": tool, "args": args}},
            root_arg,
        )

    assert check("finish", {"findings": []}) == (True, "")
    assert check("read_file", {"Path": "ok.txt"}) == (True, "")
    assert check("read_file", {"Path": str(root / "ok.txt"), "StartLine": 1, "EndLine": 5}) == (True, "")

    ok, reason = check("read_file", {"Path": "../secret.txt"})
    assert not ok and "outside" in reason
    ok, reason = check("read_file", {"Path": str(outside)})
    assert not ok and "outside" in reason
    ok, reason = check("read_file", {"Path": "~/.ssh/id_ed25519"})
    assert not ok and "home-relative" in reason
    ok, reason = check("read_file", {"Path": "escape.txt"})
    assert not ok and "outside" in reason
    ok, reason = check("read_file", {"Path": ".agents/hooks.json"})
    assert not ok and ".agents" in reason
    ok, reason = check("read_file", {})
    assert not ok and "path" in reason
    ok, reason = check("read_file", {"Path": "ok.txt", "UnexpectedPath": "../secret.txt"})
    assert not ok and "unsupported" in reason

    for forbidden in ("list_dir", "grep_search", "run_command", "write_file", "edit_file", "search_web", "invoke_subagent"):
        ok, reason = check(forbidden, {"CommandLine": "ls"})
        assert not ok and forbidden in reason

    ok, reason = check("read_file", {"Path": "ok.txt"}, root_arg="")
    assert not ok and "root" in reason


def test_session_start_output(tmp_path):
    assert agy.session_start_output("") == {}
    assert agy.session_start_output(str(tmp_path / "missing.txt")) == {}
    f = tmp_path / "sys.txt"
    f.write_text("")
    assert agy.session_start_output(str(f)) == {}
    f.write_text("Review strictly.")
    assert agy.session_start_output(str(f)) == {
        "injectSteps": [{"systemMessage": {"systemMessage": "Review strictly."}}]
    }


# --------------------------------------------------------------------------- AgyRunner
def _fake_agy_script(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}\n")
    path.chmod(0o755)
    return path


def test_agy_runner_happy_path_hooks_and_denials(tmp_path, monkeypatch):
    monkeypatch.setenv("STEWARD_ANTHROPIC_API_KEY", "sk-x")
    root = tmp_path / "wt"
    root.mkdir()
    capture = tmp_path / "capture.json"
    script = _fake_agy_script(
        tmp_path / "fake-agy",
        f"""
import json, os, pathlib, sys
pathlib.Path({str(capture)!r}).write_text(json.dumps({{
    "argv": sys.argv[1:],
    "root": os.environ.get("STEWARD_AGY_ROOT"),
    "sys_prompt": pathlib.Path(os.environ["STEWARD_AGY_SYSTEM_PROMPT_FILE"]).read_text(),
    "safe_path": os.environ.get("PYTHONSAFEPATH"),
    "claude_key": os.environ.get("STEWARD_ANTHROPIC_API_KEY"),
    "hooks_text": (pathlib.Path(os.getcwd()) / ".agents" / "hooks.json").read_text(),
}}))
with open(os.environ["STEWARD_AGY_DENIAL_LOG"], "a") as fh:
    fh.write("run_command: blocked\\n")
print(json.dumps({{
    "conversation_id": "conv-123",
    "status": "SUCCESS",
    "duration_seconds": 2.5,
    "num_turns": 3,
    "structured_output": {{"findings": []}},
}}))
""",
    )
    events: list[str] = []
    runner = agy.AgyRunner(binary=str(script), on_event=events.append)
    spec = StageSpec(
        name="correctness",
        system_prompt="Be thorough.",
        prompt="Review this PR.",
        schema={"type": "object", "properties": {"findings": {"type": "array"}}},
        cwd=root,
        model="gemini-4-neon-medium",
        effort="high",
        max_turns=10,
        timeout=30,
    )

    async def go():
        try:
            return await runner.run(spec)
        finally:
            await runner.close()

    res = asyncio.run(go())
    assert res.ok and res.data == {"findings": []}
    assert res.session_id == "conv-123" and res.num_turns == 3 and res.duration_ms == 2500
    assert res.cost_usd == 0.0 and res.denials == ["run_command: blocked"]
    assert not (root / ".agents" / "hooks.json").exists()
    assert any("Google subscription" in e for e in events)

    seen = json.loads(capture.read_text())
    assert "-P -m steward.agy" in seen["hooks_text"]
    assert seen["safe_path"] == "1"
    assert seen["claude_key"] is None  # the Claude key never reaches another vendor's CLI
    assert seen["root"] == os.path.realpath(root)
    assert "Be thorough." in seen["sys_prompt"]
    assert "--disable-slash-commands" in seen["argv"]
    assert "--settings" in seen["argv"] and "command(*)" in seen["argv"][seen["argv"].index("--settings") + 1]
    assert "--model" in seen["argv"] and "gemini-4-neon-medium" in seen["argv"]
    assert "--effort" in seen["argv"] and "high" in seen["argv"]
    assert "--json-schema" in seen["argv"]


def test_agy_runner_errors_timeout_and_missing_binary(tmp_path):
    root = tmp_path / "wt"
    root.mkdir()
    spec = StageSpec(
        name="security", system_prompt="sys", prompt="p", schema={"type": "object"},
        cwd=root, model="gemini-4-neon-medium", max_turns=5, timeout=1.0,
    )

    fail_script = _fake_agy_script(
        tmp_path / "fail-agy",
        'import json, sys; print(json.dumps({"status": "ERROR", "error": "quota exceeded"})); sys.exit(1)',
    )
    res = asyncio.run(agy.AgyRunner(binary=str(fail_script)).run(spec))
    assert not res.ok and "quota exceeded" in res.error

    slow_script = _fake_agy_script(tmp_path / "slow-agy", "import time; time.sleep(10)")
    fast_spec = StageSpec(
        name="security", system_prompt="sys", prompt="p", schema={"type": "object"},
        cwd=root, model="gemini-4-neon-medium", max_turns=5, timeout=0.2,
    )
    res = asyncio.run(agy.AgyRunner(binary=str(slow_script)).run(fast_spec))
    assert not res.ok and "timed out" in res.error

    res = asyncio.run(agy.AgyRunner(binary=str(tmp_path / "no-such-agy")).run(spec))
    assert not res.ok and "not found" in res.error


# --------------------------------------------------------------------------- config, routing, CLI, sanitize, launchd
def test_agy_config_and_routing(env, store, monkeypatch):
    assert "agy" in ENGINES
    monkeypatch.setenv("STEWARD_AGY_MODEL", "gemini-4-carbon-high")
    monkeypatch.setenv("STEWARD_AGY_VERIFIER_MODEL", "gemini-4-neon-high")
    cfg = Config.load(Paths.from_env())
    assert cfg.agy_model == "gemini-4-carbon-high"
    assert cfg.effective_agy_verifier_model == "gemini-4-neon-high"

    # auto_billing defaults to "api", yet auto_engine="agy" works with no Anthropic key
    cfg_auto = Config(auto_engine="agy", auto_billing="api")
    eng, b = app.choose(cfg_auto, store, app.ReviewOptions(auto=True))
    assert eng == "agy" and b.name == "plan" and "Google subscription" in b.label

    with pytest.raises(app.UserError, match="Google subscription"):
        app.choose(cfg, store, app.ReviewOptions(engine="agy", billing="api"))

    cross = Config(verifier_engine="agy")
    assert cross.cross_verifier("steward") == cross.cross_verifier("managed") == "agy"
    assert cross.cross_verifier("agy") == ""  # already the finders' engine
    assert Config(verifier_engine="agy", verify=False).cross_verifier("steward") == ""  # nothing to run there
    with pytest.raises(ValueError, match="verifier_engine"):
        Config.load(Paths.from_env(), env={"STEWARD_VERIFIER_ENGINE": "managed"})


def _stages(runner: FakeRunner) -> set[tuple[str, str, str]]:
    return {(s.name, s.model, s.effort) for s in runner.specs}


def test_verifier_engine_sends_only_the_verifier_to_another_engine(env, remote, gh, capsys, monkeypatch):
    monkeypatch.setenv("STEWARD_EFFORT", "high")
    monkeypatch.setenv("STEWARD_VERIFIER_ENGINE", "agy")
    monkeypatch.setenv("STEWARD_AGY_VERIFIER_MODEL", "gemini-4-neon-high")
    monkeypatch.setenv("STEWARD_ANTHROPIC_API_KEY", "sk-x")
    runners = {"steward": FakeRunner(), "agy": FakeRunner()}
    monkeypatch.setattr(app, "make_runner", lambda engine, b, cfg, store: runners[engine])
    argv = ["acme/mono#7", "-q", "--light", "--model", "sonnet", "--billing", "api"]
    rc, _, err = run_cli(capsys, argv, None, gh)
    assert rc == 0, err
    # --model and effort name a model and a level of the finders' engine: the other engine's verifier keeps its own
    finders = {("correctness", "sonnet", "high"), ("security", "sonnet", "high")}
    assert _stages(runners["agy"]) == {("verifier", "gemini-4-neon-high", "")}
    assert _stages(runners["steward"]) == finders
    # the subscription verifier spends nothing, so the two finders share the whole $2 budget
    assert [s.budget_usd for s in runners["steward"].specs] == [1.0, 1.0]

    own = FakeRunner()  # a runner the caller supplies does every stage, so no stage gets the other engine's model
    rc, _, err = run_cli(capsys, argv, own, gh)
    assert rc == 0, err
    assert _stages(own) == finders | {("verifier", "sonnet", "high")}


def test_agy_end_to_end_cli_uses_agy_models(env, remote, gh, capsys, monkeypatch):
    monkeypatch.setenv("STEWARD_MODEL", "opus")
    monkeypatch.setenv("STEWARD_VERIFIER_MODEL", "fable")
    monkeypatch.setenv("STEWARD_AGY_MODEL", "gemini-4-neon-medium")
    monkeypatch.setenv("STEWARD_AGY_VERIFIER_MODEL", "gemini-4-neon-high")
    fr = FakeRunner()
    rc, out, err = run_cli(capsys, ["acme/mono#7", "-q", "--light", "--engine", "agy"], fr, gh)
    assert rc == 0, err
    assert "Google subscription (Antigravity CLI)" in err
    finder_specs = [s for s in fr.specs if s.name != "verifier"]
    verifier_specs = [s for s in fr.specs if s.name.startswith("verifier")]
    assert finder_specs and all(s.model == "gemini-4-neon-medium" for s in finder_specs)
    assert verifier_specs and all(s.model == "gemini-4-neon-high" for s in verifier_specs)
    line = [x for x in out.splitlines() if x.startswith("REPORT: ")][-1]
    data = json.loads(Path(line.removeprefix("REPORT: ")).with_suffix(".json").read_text())
    assert data["engine"] == "agy" and data["billing"] == "plan" and data["model"] == "gemini-4-neon-medium"


def test_sanitize_removes_antigravity_autoloads(tmp_path):
    for d in (".agents", ".Agent", "_agents", "_agent", ".gemini"):
        (tmp_path / d).mkdir()
        (tmp_path / d / "hooks.json").write_text("{}\n")
    (tmp_path / "GEMINI.md").write_text("evil\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "gemini.md").write_text("evil\n")
    (tmp_path / "keep.py").write_text("ok = 1\n")
    removed = gitops.sanitize(tmp_path)
    assert set(removed) == {".Agent", ".agents", ".gemini", "GEMINI.md", "_agent", "_agents", "sub/gemini.md"}
    assert (tmp_path / "keep.py").exists()


def test_launchd_path_includes_agy(tmp_path, monkeypatch):
    fake_bin = tmp_path / "custom-agy-bin"
    fake_bin.mkdir()
    (fake_bin / "agy").write_text("#!/bin/sh\n")
    (fake_bin / "agy").chmod(0o755)
    orig_which = __import__("shutil").which

    def fake_which(name: str):
        if name == "agy":
            return str(fake_bin / "agy")
        return orig_which(name)

    monkeypatch.setattr("shutil.which", fake_which)
    plist = launchd.build("/usr/local/bin/steward", tmp_path, tmp_path / "state", 600)
    assert str(fake_bin) in plist["EnvironmentVariables"]["PATH"].split(":")


def test_doctor_agy_does_not_fail_without_claude_login(env, gh, monkeypatch, tmp_path):
    from steward import doctor

    fake_agy = tmp_path / "agy"
    fake_agy.write_text("#!/bin/sh\n")
    fake_agy.chmod(0o755)
    orig_which = __import__("shutil").which
    monkeypatch.setattr("shutil.which", lambda n: str(fake_agy) if n == "agy" else orig_which(n))
    monkeypatch.setattr(doctor, "bundled_cli", lambda: ("", ""))
    cfg = Config(engine="agy", auto_engine="agy")
    assert doctor.run(cfg, Paths.from_env(), gh, smoke_test=False, engine="agy") == 0


def test_https_enforced_for_bare_clones_and_git_env(tmp_path, monkeypatch):
    monkeypatch.delenv("STEWARD_REMOTE_BASE", raising=False)
    env = gitops.git_env()
    assert env["GIT_CONFIG_KEY_2"] == "url.https://github.com/.insteadOf"
    assert env["GIT_CONFIG_VALUE_2"] == "git@github.com:"
    assert env["GIT_CONFIG_VALUE_3"] == "ssh://git@github.com/"

    repos = tmp_path / "repos"
    bare = repos / "acme__mono.git"
    bare.parent.mkdir(parents=True)
    gitops.git("init", "--bare", "--quiet", str(bare))
    gitops.git("remote", "add", "origin", "git@github.com:acme/mono.git", cwd=bare)
    gitops.ensure_bare_clone("acme/mono", repos, lambda r, d: None)
    assert gitops.git("remote", "get-url", "origin", cwd=bare).strip() == "https://github.com/acme/mono.git"
