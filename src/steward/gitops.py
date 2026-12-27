"""Git plumbing: cached blobless clones, PR refs, throwaway worktrees, sanitizing, diffs."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import unicodedata
from pathlib import Path

NOISE_PATHSPECS = [
    ":(exclude,glob)**/*.lock", ":(exclude,glob)**/pnpm-lock.yaml",
    ":(exclude,glob)**/package-lock.json", ":(exclude,glob)**/bun.lock*",
    ":(exclude,glob)**/go.sum", ":(exclude,glob)**/Cargo.lock",
    ":(exclude,glob)**/node_modules/**", ":(exclude,glob)**/dist/**",
    ":(exclude,glob)**/build/**", ":(exclude,glob)**/vendor/**",
    ":(exclude,glob)**/generated/**", ":(exclude,glob)**/*.generated.*",
    ":(exclude,glob)**/__snapshots__/**", ":(exclude,glob)**/*.snap",
    ":(exclude,glob)**/*.min.*", ":(exclude,glob)**/*.map",
    ":(exclude,glob)**/*.svg", ":(exclude,glob)**/*.log",
]

# Files Claude Code or Antigravity CLI would auto-load as configuration or instructions if they sat in the checkout.
AUTOLOAD_NAMES = {
    ".claude", ".mcp.json", "CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".pr-review",
    ".agents", ".agent", "_agents", "_agent", ".gemini", "GEMINI.md",
}
_AUTOLOAD_FOLDED = {n.casefold() for n in AUTOLOAD_NAMES}


def _autoload(name: str) -> bool:
    """macOS file systems ignore case and Unicode normalization, so .Claude/ is .claude/ to Claude Code."""
    return unicodedata.normalize("NFC", name).casefold() in _AUTOLOAD_FOLDED

REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REF_RE = re.compile(r"^[A-Za-z0-9._/+@-]+$")


class GitError(RuntimeError):
    pass


def valid_repo(s: str) -> bool:
    return bool(REPO_RE.match(s)) and ".." not in s


def valid_ref(s: str) -> bool:
    return bool(REF_RE.match(s)) and not s.startswith("-") and ".." not in s


def git_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    if not os.environ.get("STEWARD_REMOTE_BASE"):
        # use HTTPS and gh as the credential helper for github.com for our git calls only
        env.update({
            "GIT_CONFIG_COUNT": "4",
            "GIT_CONFIG_KEY_0": "credential.https://github.com.helper",
            "GIT_CONFIG_VALUE_0": "",
            "GIT_CONFIG_KEY_1": "credential.https://github.com.helper",
            "GIT_CONFIG_VALUE_1": "!gh auth git-credential",
            "GIT_CONFIG_KEY_2": "url.https://github.com/.insteadOf",
            "GIT_CONFIG_VALUE_2": "git@github.com:",
            "GIT_CONFIG_KEY_3": "url.https://github.com/.insteadOf",
            "GIT_CONFIG_VALUE_3": "ssh://git@github.com/",
        })
    return env


def git(*args: str, cwd: Path | None = None, check: bool = True) -> str:
    cmd = ["git", "-c", "core.quotePath=false"]
    if cwd is not None:
        cmd += ["-C", str(cwd)]
    cmd += list(args)
    p = subprocess.run(cmd, capture_output=True, env=git_env(), stdin=subprocess.DEVNULL)
    if check and p.returncode != 0:
        raise GitError(f"git {' '.join(args[:3])} failed: {p.stderr.decode(errors='replace').strip()[:300]}")
    return p.stdout.decode("utf-8", errors="replace")


def ok(*args: str, cwd: Path | None = None) -> bool:
    try:
        git(*args, cwd=cwd)
        return True
    except GitError:
        return False


def slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", s.replace("/", "__"))


def ensure_bare_clone(repo: str, repos_dir: Path, gh_clone) -> Path:
    """One blobless bare clone per repo, reused across reviews (always over HTTPS unless STEWARD_REMOTE_BASE is set)."""
    bare = repos_dir / f"{slug(repo)}.git"
    base = os.environ.get("STEWARD_REMOTE_BASE")
    https_url = f"https://github.com/{repo}.git"
    if not bare.exists():
        tmp = bare.with_suffix(".tmp")
        shutil.rmtree(tmp, ignore_errors=True)
        if base:
            git("clone", "--quiet", "--bare", f"{base}/{repo}.git", str(tmp))
        else:
            gh_clone(repo, tmp)
        tmp.rename(bare)
    if not base:
        current = git("remote", "get-url", "origin", cwd=bare, check=False).strip()
        if current != https_url:
            git("remote", "set-url", "origin", https_url, cwd=bare)
    return bare


def fetch_pr(bare: Path, num: int, base_oid: str, base_ref: str) -> tuple[str, str]:
    """Fetch the PR head and its base commit; return (head_sha, base_sha)."""
    try:
        git("fetch", "--quiet", "--force", "origin", f"+refs/pull/{num}/head:refs/steward/pr/{num}", cwd=bare)
    except GitError as e:
        raise GitError(f"could not fetch refs/pull/{num}/head: {e}") from e
    head = git("rev-parse", f"refs/steward/pr/{num}^{{commit}}", cwd=bare).strip()
    base = ""
    if SHA_RE.match(base_oid or ""):
        have = ok("cat-file", "-e", f"{base_oid}^{{commit}}", cwd=bare)
        if not have:
            ok("fetch", "--quiet", "origin", base_oid, cwd=bare)
            have = ok("cat-file", "-e", f"{base_oid}^{{commit}}", cwd=bare)
        if have:
            base = base_oid
    refspec = f"+refs/heads/{base_ref}:refs/steward/base/{num}"
    if not base and valid_ref(base_ref or "") and ok("fetch", "--quiet", "--force", "origin", refspec, cwd=bare):
        base = git("rev-parse", f"refs/steward/base/{num}^{{commit}}", cwd=bare).strip()
    if not base:
        raise GitError("could not fetch the base commit of the pull request")
    git("update-ref", f"refs/steward/base/{num}", base, cwd=bare)
    return head, base


def origin_repo(root: Path) -> str:
    """owner/repo of a clone's github.com origin, else ''. git_env already turns SSH URLs into HTTPS."""
    url = git("remote", "get-url", "origin", cwd=root, check=False).strip()
    m = re.match(r"https://(?:[^/@]*@)?github\.com/([^/]+/[^/]+?)(?:\.git)?/?$", url)
    return m.group(1) if m else ""


def merge_base(repo: Path, a: str, b: str) -> str:
    return git("merge-base", a, b, cwd=repo).strip()


def add_worktree(repo: Path, sha: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    git("worktree", "add", "--quiet", "--detach", str(dest), sha, cwd=repo)


def remove_worktree(repo: Path, dest: Path) -> None:
    if not ok("worktree", "remove", "--force", str(dest), cwd=repo):
        shutil.rmtree(dest, ignore_errors=True)
    ok("worktree", "prune", cwd=repo)


def sanitize(wt: Path) -> list[str]:
    """Delete auto-loaded config/instruction files and every symlink from the checkout.

    A pull request is untrusted. Symlinks are removed because a link such as
    notes.md -> ~/.ssh/id_ed25519 would otherwise let a file read leave the checkout.
    Returns the removed paths (relative).
    """
    removed: list[str] = []
    for root, dirs, files in os.walk(wt, topdown=True, followlinks=False):
        rel_root = Path(root).relative_to(wt)
        if ".git" in dirs:
            dirs.remove(".git")
        for name in list(dirs):
            p = Path(root) / name
            if p.is_symlink():
                p.unlink()
                removed.append(str(rel_root / name))
                dirs.remove(name)
            elif _autoload(name):
                shutil.rmtree(p, ignore_errors=True)
                removed.append(str(rel_root / name))
                dirs.remove(name)
        for name in files:
            p = Path(root) / name
            if p.is_symlink() or _autoload(name):
                p.unlink()
                removed.append(str(rel_root / name))
    return sorted(removed)


def _diff_names(wt: Path, mb: str, head: str, *pathspecs: str) -> list[str]:
    out = git("diff", "--name-only", "-z", "--no-renames", mb, head, *pathspecs, cwd=wt)
    return [n for n in out.split("\0") if n]


def changed_names(wt: Path, mb: str, head: str) -> list[str]:
    return _diff_names(wt, mb, head)


def reviewable_names(wt: Path, mb: str, head: str) -> list[str]:
    """changed_names without lockfiles, generated, vendored and built files."""
    return _diff_names(wt, mb, head, "--", ".", *NOISE_PATHSPECS)


def numstat(wt: Path, mb: str, head: str) -> tuple[int, int]:
    out = git(f"--attr-source={mb}", "diff", "--numstat", "--no-renames", "--no-textconv", "--no-ext-diff",
              mb, head, "--", ".", *NOISE_PATHSPECS, cwd=wt)
    adds = dels = 0
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            adds += int(parts[0])
            dels += int(parts[1])
    return adds, dels


def file_diff(wt: Path, mb: str, head: str, path: str) -> str:
    # attributes come from the base, so a PR cannot mark its own file -diff or binary to hide it
    return git(f"--attr-source={mb}", "diff", "--no-renames", "--no-textconv", "--no-ext-diff", "--unified=3",
               mb, head, "--", f":(literal){path}", cwd=wt)


def warm(wt: Path, mb: str, head: str) -> None:
    """One cheap pass so a partial clone batch-fetches every blob the per-file diffs need."""
    ok("diff", "--no-renames", "--stat", mb, head, cwd=wt)


def ls_tree(wt: Path, sha: str) -> list[str]:
    return [n for n in git("ls-tree", "-r", "-z", "--name-only", sha, cwd=wt).split("\0") if n]


def show(wt: Path, sha: str, path: str, limit: int) -> str | None:
    try:
        return git("show", f"{sha}:{path}", cwd=wt)[:limit]
    except GitError:
        return None
