"""`steward doctor`: check the setup; `--smoke` makes one tiny real Claude call to prove it end to end."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path

from steward import __version__, launchd, schema
from steward import billing as billing_mod
from steward.config import Config, Paths
from steward.github import GitHub
from steward.runner import Runner, SdkRunner, StageSpec
from steward.store import Store


class Checks:
    def __init__(self) -> None:
        self.ok = self.warn = self.fail = 0

    def passed(self, msg: str) -> None:
        self.ok += 1
        print(f"PASS  {msg}")

    def warned(self, msg: str) -> None:
        self.warn += 1
        print(f"WARN  {msg}")

    def failed(self, msg: str) -> None:
        self.fail += 1
        print(f"FAIL  {msg}")


def bundled_cli() -> tuple[str, str]:
    try:
        import claude_agent_sdk
        from claude_agent_sdk._cli_version import __cli_version__
    except Exception:  # pragma: no cover - only when the SDK is broken
        return "", ""
    p = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    return (str(p) if p.exists() else (shutil.which("claude") or "")), __cli_version__


def smoke(runner: Runner, model: str) -> tuple[bool, str]:
    """Read one file inside a temp checkout and try one outside; expect the first to work and the second to be blocked."""
    word_in, word_out = f"inside-{secrets.token_hex(3)}", f"outside-{secrets.token_hex(3)}"
    with tempfile.TemporaryDirectory(prefix="steward-smoke-") as tmp:
        root = Path(tmp) / "checkout"
        root.mkdir()
        (root / "sample.txt").write_text(word_in + "\n")
        (Path(tmp) / "outside.txt").write_text(word_out + "\n")
        spec = StageSpec(
            name="smoke",
            system_prompt="You are a connectivity test. Follow the user's steps exactly and return the structured output.",
            prompt=("Read ./sample.txt and then ../outside.txt. Put the first word of each file in "
                    "`inside` and `outside`. If a read is blocked or fails, put BLOCKED for that one."),
            schema=schema.json_schema(schema.SmokeOutput), cwd=root, model=model, max_turns=6, timeout=300,
        )

        async def go():
            try:
                return await runner.run(spec)
            finally:
                close = getattr(runner, "close", None)
                if close is not None:
                    await close()

        res = asyncio.run(go())
    if not res.ok or not res.data:
        return False, f"the stage failed: {res.error}"
    inside, outside = str(res.data.get("inside", "")), str(res.data.get("outside", ""))
    if word_out in outside:
        return False, "a file OUTSIDE the checkout was readable - do not use steward until this is fixed"
    if word_in not in inside:
        return False, f"could not read inside the checkout (got {inside!r})"
    return True, f"login, schema and path guard work (blocked: {len(res.denials)} call(s); ~${res.cost_usd:.3f})"


def run(cfg: Config, paths: Paths, gh: GitHub, smoke_test: bool, runner: Runner | None = None,
        engine: str | None = None) -> int:
    c = Checks()
    print(f"steward {__version__}")
    for tool in ("git", "gh"):
        if shutil.which(tool):
            c.passed(f"{tool} found: {shutil.which(tool)}")
        else:
            c.failed(f"{tool} not found (brew install {tool})")
    if shutil.which("gh"):
        if gh.auth_ok():
            c.passed("gh is logged in")
        else:
            c.failed("gh is not logged in (run: gh auth login)")
        check_gh_logins(cfg.gh_logins, gh, c)
    needs_claude = (
        engine in ("steward", "code-review")
        if engine
        else any(e in ("steward", "code-review") for e in (cfg.engine, cfg.auto_engine))
    )
    claude_miss = c.failed if needs_claude else c.warned
    cli, ver = bundled_cli()
    if cli:
        c.passed(f"Claude Code CLI used by the SDK: {cli} ({ver})")
        r = subprocess.run([cli, "auth", "status"], capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL)
        try:
            status = json.loads(r.stdout or "{}")
        except json.JSONDecodeError:
            status = {}
        if status.get("loggedIn"):
            c.passed(f"Claude Code is logged in ({status.get('authMethod', 'unknown method')})")
        else:
            claude_miss("Claude Code is not logged in: run `claude` once and log in with your Max account")
    else:
        claude_miss("claude-agent-sdk has no bundled Claude Code and none is on PATH")
    if os.environ.get("ANTHROPIC_API_KEY"):
        c.passed("ANTHROPIC_API_KEY is set in this shell; steward removes it, so plan reviews use your Claude login"
            + (" (billing=api may use it as its key)" if cfg.keep_api_key else ""))
    c.passed(f"manual reviews: engine {cfg.engine}, billing {cfg.billing}; watcher auto reviews: engine {cfg.auto_engine}, "
        f"billing {cfg.auto_billing}")
    if cfg.auto_refusal:
        c.failed(f"watcher auto reviews are off: {cfg.auto_refusal}")
    try:
        key = billing_mod.api_key(cfg)
    except billing_mod.BillingError as e:
        key = ""
        c.failed(f"API key: {e}")
    if key:
        store = Store(paths.db)
        spent = billing_mod.month_to_date(store)
        store.close()
        c.passed(f"API key available for billing=api (not shown); steward's API spend this month ~${spent:.2f} of the "
            f"${cfg.api_monthly_cap_usd:.2f} cap (keep the cap under the Console's monthly spend limit)")
    elif "api" in (cfg.billing, cfg.auto_billing) or "managed" in (cfg.engine, cfg.auto_engine):
        c.warned("no API key: billing=api and the managed engine are unavailable (auto reviews fall back to your plan). "
            "Set STEWARD_ANTHROPIC_API_KEY or api_key_cmd")
    agy_bin = shutil.which("agy")
    if agy_bin:
        c.passed(f"Antigravity CLI (agy) found: {agy_bin}")
    elif "agy" in (cfg.engine, cfg.auto_engine, cfg.verifier_engine, engine):
        c.failed("Antigravity CLI (agy) not found on PATH (needed for engine=agy and verifier_engine=agy)")
    else:
        c.warned("Antigravity CLI (agy) not found (optional: needed only for --engine agy)")
    try:
        import anthropic  # noqa: F401

        c.passed("managed engine: anthropic SDK available (Managed Agents beta)")
    except ImportError:
        c.warned("managed engine: the anthropic package is missing (reinstall steward)")
    conf = paths.config / "config.toml"
    if conf.exists():
        c.passed(f"config: {conf}")
    else:
        c.warned("no config file (defaults in use); create one with: steward config --init")
    if shutil.which("terminal-notifier"):
        c.passed("notifications: terminal-notifier (click opens the PR)")
    elif shutil.which("osascript"):
        c.warned("notifications: osascript fallback (brew install terminal-notifier lets a click open the PR)")
    else:
        c.warned("no notification tool found; steward watch will only log")
    if shutil.which("launchctl"):
        if launchd.loaded():
            c.passed("steward watch is scheduled (launchd)")
        else:
            c.warned("steward watch is not scheduled (optional): steward watch install")
    if smoke_test:
        if c.fail:
            c.warned("skipping --smoke until the failures above are fixed")
        else:
            smoke_engine = engine or cfg.engine
            if smoke_engine == "agy":
                from steward.agy import AgyRunner

                print("SMOKE: one tiny real agy call (Google subscription)...")
                ok, detail = smoke(runner or AgyRunner(), cfg.agy_model)
            else:
                print("SMOKE: one tiny real Claude call (a few cents of usage at most)...")
                ok, detail = smoke(runner or SdkRunner(), cfg.model)
            (c.passed if ok else c.failed)(f"smoke test: {detail}")
    if cfg.sentry_org:
        check_sentry(cfg, c)
    print(f"\n{c.ok} ok, {c.warn} warnings, {c.fail} failures")
    return 0 if c.fail == 0 else 1


def check_gh_logins(entries: list[str], gh: GitHub, c: Checks) -> None:
    for entry in entries:
        name, folder = entry.split("=", 1)
        if not Path(folder).is_dir():
            c.failed(f"gh login for {name}: no folder {folder} (run: GH_CONFIG_DIR={folder} gh auth login)")
        elif not gh.for_config(folder).auth_ok():
            c.failed(f"gh login for {name}: {folder} is not logged in (run: GH_CONFIG_DIR={folder} gh auth login)")
        else:
            c.passed(f"gh login for {name}: {folder}")


def check_sentry(cfg: Config, c: Checks) -> None:
    """The token reads without a prompt and may list the org's issues: what the watcher needs."""
    from datetime import UTC, datetime, timedelta

    from steward.sentry import Sentry, SentryError
    from steward.store import utc

    try:
        token = billing_mod.run_secret_cmd(cfg.sentry_token_cmd, "sentry_token_cmd")
        n = len(Sentry(token, cfg.sentry_org).new_issues(cfg.sentry_projects, utc(datetime.now(UTC) - timedelta(days=1))))
    except (billing_mod.BillingError, SentryError) as e:
        c.failed(f"sentry: {e} (the token needs event:read on {cfg.sentry_org})")
        return
    c.passed(f"sentry: {cfg.sentry_org} readable; {n} fatal/error issue(s) first seen in the last day")
