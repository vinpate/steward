"""Run one review stage through the local Antigravity CLI (`agy`) on your Google subscription.

Safety model for each stage:
- gitops.sanitize() deletes any .agents/, .agent/, _agents/, _agent/, .gemini/ and GEMINI.md from the checkout.
- AgyRunner installs a steward-owned .agents/hooks.json in the throwaway checkout:
  - PreToolUse ("*") allows only `finish` (structured output) and read-only file tools strictly inside
    STEWARD_AGY_ROOT (rejecting ~, outside paths, symlink escapes and .agents/), denying everything else.
  - SessionStart injects spec.system_prompt as a systemMessage from a per-stage temp file.
- --disable-slash-commands prevents PR text from expanding slash commands or skills.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import shlex
import shutil
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from steward.runner import StageResult, StageSpec

ALLOWED_READ_TOOLS = frozenset({"read_file"})
PATH_ARG_KEYS = ("Path", "AbsolutePath", "File", "file_path", "path")
ALLOWED_READ_EXTRA_KEYS = frozenset({"StartLine", "EndLine", "ByteOffset", "offset", "limit"})
_AGY_SYSTEM_NOTE = (
    "\nIMPORTANT: In this environment, `run_command`, `write_file`, `edit_file` and all shell/git commands"
    " are disabled and will be denied. Use ONLY `read_file` on paths inside the current directory"
    " (starting with `.pr-review/context.md`, `.pr-review/diff-*.patch` and `.pr-review/pr-meta.md`),"
    " then return your structured output.\n"
)
_AGY_SESSION_SETTINGS = json.dumps({
    "toolPermission": "always-proceed",
    "permissions": {
        "deny": ["command(*)", "write_file(*)", "edit_file(*)"],
    },
})


def _inside(root: str, path: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def evaluate_pre_tool_use(payload: dict[str, Any], real_root: str) -> tuple[bool, str]:
    """Return (allowed, denial_reason) for one Antigravity PreToolUse hook payload."""
    if not real_root:
        return False, "checkout root is not configured"
    tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool = str(tc.get("name") or "")
    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
    cwd = str(payload.get("cwd") or real_root)

    if tool == "finish":
        return True, ""
    if tool not in ALLOWED_READ_TOOLS:
        return False, f"{tool} is not available in a read-only review; use read_file inside the checkout"

    root_norm = os.path.realpath(real_root)
    if not _inside(root_norm, os.path.realpath(cwd)):
        return False, "working directory is outside the checkout"

    agents_dir = os.path.join(root_norm, ".agents")
    allowed_keys = frozenset(PATH_ARG_KEYS) | ALLOWED_READ_EXTRA_KEYS
    unknown = [k for k in args if k not in allowed_keys]
    if unknown:
        return False, f"unsupported {tool} argument(s): {', '.join(sorted(unknown))}"
    found_path = False
    for key in PATH_ARG_KEYS:
        val = args.get(key)
        if val is None:
            continue
        raw = str(val)
        if not raw:
            continue
        found_path = True
        if raw.startswith("~"):
            return False, "home-relative paths are blocked"
        real = os.path.realpath(os.path.join(cwd, raw))
        if not _inside(root_norm, real):
            return False, "path is outside the checkout"
        if _inside(agents_dir, real):
            return False, ".agents directory is blocked"
    if not found_path:
        return False, f"{tool} requires a path inside the checkout"
    return True, ""


def session_start_output(prompt_file: str) -> dict[str, Any]:
    """Build SessionStart hook response injecting the stage system prompt."""
    if not prompt_file:
        return {}
    p = Path(prompt_file)
    if not p.is_file():
        return {}
    text = p.read_text()
    if not text:
        return {}
    return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}


def _parse_output(stdout: str, stderr: str, returncode: int, has_schema: bool) -> tuple[bool, dict[str, Any] | None, str, dict[str, Any]]:
    """Parse `agy -p --output-format json` stdout into (ok, data, error, meta)."""
    payload: dict[str, Any] = {}
    if stdout.strip():
        try:
            parsed = json.loads(stdout)
            if isinstance(parsed, dict):
                payload = parsed
        except ValueError:
            pass
    meta = {
        "session_id": str(payload.get("conversation_id") or ""),
        "num_turns": int(payload.get("num_turns") or 0),
        "duration_ms": int(float(payload.get("duration_seconds") or 0.0) * 1000),
    }
    if returncode == 0 and payload.get("status") == "SUCCESS":
        so = payload.get("structured_output")
        if isinstance(so, dict):
            return True, so, "", meta
        if has_schema and isinstance(payload.get("response"), str):
            try:
                fallback = json.loads(payload["response"])
            except ValueError:
                fallback = None
            if isinstance(fallback, dict):
                return True, fallback, "", meta
        snippet = str(payload.get("response") or "")[:200]
        err = "the run ended without structured output" + (f" (final text: {snippet!r})" if snippet else "")
        return False, None, err, meta

    parts = [
        str(payload.get("error") or "").strip(),
        str(payload.get("status") or "").strip() if payload.get("status") not in (None, "", "SUCCESS") else "",
        stderr.strip()[:300],
    ]
    detail = "; ".join(p for p in parts if p)
    if not detail:
        detail = f"agy exited {returncode}"
    return False, None, detail[:500], meta


def _build_argv(binary: str, spec: StageSpec, schema_path: Path | None) -> list[str]:
    # --settings enforces engine-level deny on commands/writes and sets always-proceed so a denied tool call
    # returns an error to the model instead of soft-denying an "ask" prompt and cancelling the turn in -p mode.
    argv = [
        binary,
        "-p",
        spec.prompt,
        "--output-format",
        "json",
        "--disable-slash-commands",
        "--settings",
        _AGY_SESSION_SETTINGS,
        "--model",
        spec.model,
        "--print-timeout",
        f"{max(1, int(spec.timeout))}s",
    ]
    if schema_path is not None:
        argv += ["--json-schema", str(schema_path)]
    if spec.effort:
        argv += ["--effort", spec.effort]
    return argv


class AgyRunner:
    """Runner backed by the local Antigravity CLI (`agy`) using the user's Google subscription login."""

    def __init__(self, binary: str | None = None, on_event: Callable[[str], None] | None = None):
        self.binary = binary or shutil.which("agy") or "agy"
        self.on_event = on_event or (lambda s: None)
        self._hooked_roots: set[Path] = set()
        self._lock = asyncio.Lock()

    def _ensure_hooks(self, root: Path) -> None:
        if root in self._hooked_roots:
            return
        agents_dir = root / ".agents"
        agents_dir.mkdir(exist_ok=True)
        py = shlex.quote(sys.executable)
        hooks = {
            "steward-guard": {
                "PreToolUse": [
                    {
                        "matcher": "*",
                        "hooks": [{"type": "command", "command": f"{py} -P -m steward.agy --hook pre-tool-use"}],
                    }
                ],
                "SessionStart": [
                    {"type": "command", "command": f"{py} -P -m steward.agy --hook session-start"}
                ],
            }
        }
        (agents_dir / "hooks.json").write_text(json.dumps(hooks, indent=2) + "\n")
        self._hooked_roots.add(root)

    async def close(self) -> None:
        for root in list(self._hooked_roots):
            agents_dir = root / ".agents"
            (agents_dir / "hooks.json").unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                agents_dir.rmdir()
            self._hooked_roots.discard(root)

    async def run(self, spec: StageSpec) -> StageResult:
        async with self._lock:
            self._ensure_hooks(spec.cwd)

        res = StageResult(name=spec.name, ok=False, model=spec.model)
        t0 = time.monotonic()

        with tempfile.TemporaryDirectory(prefix="steward-agy-") as tmp:
            tmp_dir = Path(tmp)
            sys_prompt_path = tmp_dir / "system_prompt.txt"
            sys_prompt_path.write_text(spec.system_prompt + _AGY_SYSTEM_NOTE)
            denial_path = tmp_dir / "denials.log"
            schema_path: Path | None = None
            if spec.schema is not None:
                schema_path = tmp_dir / "schema.json"
                schema_path.write_text(json.dumps(spec.schema))

            argv = _build_argv(self.binary, spec, schema_path)
            env = dict(os.environ)
            env.pop("STEWARD_ANTHROPIC_API_KEY", None)  # the Claude key is for Claude processes only
            env["PYTHONSAFEPATH"] = "1"
            env["STEWARD_AGY_ROOT"] = os.path.realpath(spec.cwd)
            env["STEWARD_AGY_DENIAL_LOG"] = str(denial_path)
            env["STEWARD_AGY_SYSTEM_PROMPT_FILE"] = str(sys_prompt_path)

            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    cwd=str(spec.cwd),
                    env=env,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except FileNotFoundError:
                res.error = f"agy CLI not found: {self.binary}"
                res.duration_ms = int((time.monotonic() - t0) * 1000)
                self.on_event(f"{spec.name}: failed ({res.duration_ms / 1000:.0f}s, Google subscription)")
                return res

            try:
                out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=spec.timeout)
            except TimeoutError:
                proc.kill()
                await proc.wait()
                res.error = f"timed out after {int(spec.timeout)}s"
            else:
                stdout = out_b.decode("utf-8", errors="replace")
                stderr = err_b.decode("utf-8", errors="replace")
                ok, data, error, meta = _parse_output(stdout, stderr, proc.returncode or 0, spec.schema is not None)
                res.ok = ok
                res.data = data
                res.error = error
                res.session_id = meta["session_id"]
                res.num_turns = meta["num_turns"]
                res.duration_ms = meta["duration_ms"]

            if denial_path.exists():
                res.denials = [line for line in denial_path.read_text().splitlines() if line]

        res.cost_usd = 0.0
        if not res.duration_ms:
            res.duration_ms = int((time.monotonic() - t0) * 1000)
        self.on_event(f"{spec.name}: {'ok' if res.ok else 'failed'} ({res.duration_ms / 1000:.0f}s, Google subscription)")
        return res


def hook_main(kind: str) -> int:
    """Entry point invoked by Antigravity hooks (.agents/hooks.json)."""
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    if kind == "pre-tool-use":
        ok, reason = evaluate_pre_tool_use(payload, os.environ.get("STEWARD_AGY_ROOT", ""))
        if ok:
            print(json.dumps({"decision": "allow"}))
            return 0
        denial_log = os.environ.get("STEWARD_AGY_DENIAL_LOG", "")
        if denial_log:
            tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
            tool = str(tc.get("name") or "")
            args = tc.get("args") or {}
            with Path(denial_log).open("a") as fh:
                fh.write(f"{tool}: {reason}: {str(args)[:160]}\n")
        print(json.dumps({"decision": "deny", "reason": f"steward: {reason}"}))
        return 0

    if kind == "session-start":
        print(json.dumps(session_start_output(os.environ.get("STEWARD_AGY_SYSTEM_PROMPT_FILE", ""))))
        return 0

    return 2


def _cli() -> int:
    ap = argparse.ArgumentParser(prog="python -m steward.agy")
    ap.add_argument("--hook", required=True, choices=["pre-tool-use", "session-start"])
    return hook_main(ap.parse_args().hook)


if __name__ == "__main__":
    raise SystemExit(_cli())
