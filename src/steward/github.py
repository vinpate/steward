"""Everything GitHub goes through the gh CLI and your existing gh login."""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from steward.config import gh_login
from steward.gitops import valid_repo

PR_FIELDS = "number,title,body,url,author,baseRefName,baseRefOid,headRefOid,isDraft,state,changedFiles,additions,deletions,labels"
SEARCH_FIELDS = "repository,number,title,url,author,isDraft,updatedAt,labels"
_URL = re.compile(r"^https://github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/pull/([0-9]+)(?:/.*)?$")


class GhError(RuntimeError):
    pass


def parse_target(target: str, default_repo: str | None) -> tuple[str, int]:
    """'123', 'owner/repo#123' or a PR URL -> (repo, number). Raises ValueError."""
    t = target.strip()
    if t.startswith("https://"):
        m = _URL.match(re.split(r"[?#]", t, maxsplit=1)[0])
        if not m:
            raise ValueError(f"not a pull request URL: {target}")
        repo, num = f"{m.group(1)}/{m.group(2)}", m.group(3)
    elif "#" in t:
        repo, num = t.split("#", 1)
    else:
        repo, num = default_repo or "", t
    if not num.isdigit():
        raise ValueError(f"bad pull request number: {num!r}")
    if not repo:
        raise ValueError(f"cannot tell which repo PR {num} belongs to: use owner/repo#{num} or -R owner/repo")
    if not valid_repo(repo):
        raise ValueError(f"bad repository name: {repo!r}")
    return repo, int(num)


@contextlib.contextmanager
def gh_config_env(config_dir: str) -> Iterator[None]:
    """Set GH_CONFIG_DIR for one review's gh and git calls, then put it back; "" changes nothing."""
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


@dataclass
class GitHub:
    gh: str = "gh"
    config_dir: str = ""  # GH_CONFIG_DIR of this login; "" = whatever the environment selects

    def for_config(self, config_dir: str) -> GitHub:
        """The same client signed in through another gh config folder (another token or account)."""
        return replace(self, config_dir=config_dir)

    def for_repo(self, repo: str, logins: list[str]) -> GitHub:
        """The client of the gh_logins entry that names `repo`; this one when none does."""
        folder = gh_login(repo, logins)
        return self.for_config(folder) if folder else self

    def _run(self, *args: str, input_text: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
        env = {**os.environ, "GH_CONFIG_DIR": self.config_dir} if self.config_dir else None
        # a mise shim sets GH_CONFIG_DIR again from the folder it starts in, so a chosen login runs outside the caller's
        cwd = "/" if self.config_dir else None
        p = subprocess.run([self.gh, *args], capture_output=True, text=True, input=input_text, env=env, cwd=cwd,
                           stdin=None if input_text is not None else subprocess.DEVNULL)
        if check and p.returncode != 0:
            raise GhError(f"gh {' '.join(args[:2])} failed: {(p.stderr or p.stdout).strip()[:300]}")
        return p

    def auth_ok(self) -> bool:
        return self._run("auth", "status", check=False).returncode == 0

    def whoami(self) -> str:
        return self._run("api", "user", "-q", ".login").stdout.strip()

    def repo_of_cwd(self) -> str | None:
        p = self._run("repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner", check=False)
        if p.returncode != 0:
            return None
        return p.stdout.strip() or None

    def repo_visibility(self, repo: str) -> str:
        if not valid_repo(repo):
            raise ValueError(f"bad repository name: {repo!r}")
        p = self._run("api", f"repos/{repo}", "-q", ".private")
        return "private" if p.stdout.strip().lower() == "true" else "public"

    def pr_view(self, repo: str, number: int) -> dict:
        p = self._run("pr", "view", str(number), "-R", repo, "--json", PR_FIELDS)
        data = json.loads(p.stdout)
        if not str(data.get("url", "")).startswith("https://github.com/"):
            raise GhError(f"unexpected PR url from gh: {data.get('url')!r}")
        return data

    def clone_bare(self, repo: str, dest: Path) -> None:
        self._run("repo", "clone", f"https://github.com/{repo}.git", str(dest.absolute()), "--", "--bare", "--filter=blob:none", "--quiet")

    def search(self, *flags: str) -> list[dict]:
        p = self._run("search", "prs", *flags, "--state=open", "-L", "50", "--json", SEARCH_FIELDS)
        return json.loads(p.stdout or "[]")

    def open_review_commit(self, repo: str, number: int, login: str) -> str:
        """Commit of `login`'s latest unresolved review (CHANGES_REQUESTED or COMMENTED after their last APPROVED/DISMISSED), else ''."""
        if not valid_repo(repo):
            raise ValueError(f"bad repository name: {repo!r}")
        p = self._run("api", f"repos/{repo}/pulls/{number}/reviews?per_page=100")
        last = ""
        for r in json.loads(p.stdout or "[]"):
            if str((r.get("user") or {}).get("login") or "").casefold() != login.casefold():
                continue
            state = r.get("state")
            if state in ("APPROVED", "DISMISSED"):
                last = ""
            elif state in ("CHANGES_REQUESTED", "COMMENTED"):
                last = str(r.get("commit_id") or "")
        return last

    def has_pending_review(self, repo: str, number: int) -> bool:
        """Whether you already have an unsubmitted review here: GitHub allows one per person per PR, and lists only yours."""
        p = self._run("api", "--paginate", f"repos/{repo}/pulls/{number}/reviews", "-q", '.[] | select(.state=="PENDING") | .id')
        return bool(p.stdout.strip())

    def create_review(self, repo: str, number: int, payload: dict) -> tuple[bool, str]:
        p = self._run("api", "-X", "POST", f"repos/{repo}/pulls/{number}/reviews", "--input", "-",
                      input_text=json.dumps(payload), check=False)
        return p.returncode == 0, (p.stderr or p.stdout).strip()[:400]

    def comment(self, repo: str, number: int, body_file: Path) -> None:
        self._run("pr", "comment", str(number), "-R", repo, "--body-file", str(body_file))

    def api_get(self, path: str) -> Any:
        p = self._run("api", path)
        return json.loads(p.stdout or "null")

    def api_write(self, method: str, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        p = self._run("api", "-X", method, path, "--input", "-", input_text=json.dumps(payload))
        return json.loads(p.stdout or "{}")

    def search_issues(self, query: str, per_page: int = 50) -> list[dict[str, Any]]:
        p = self._run(
            "api", "-X", "GET", "search/issues",
            "-f", f"q={query}", "-f", "sort=updated", "-f", "order=desc", "-f", f"per_page={per_page}",
        )
        data = json.loads(p.stdout or "{}")
        return list(data.get("items") or [])

    def current_branch_pr(self) -> tuple[str, int] | None:
        p = self._run("pr", "view", "--json", "url,number", check=False)
        if p.returncode != 0 or not p.stdout.strip():
            return None
        data = json.loads(p.stdout)
        url = str(data.get("url") or "")
        m = _URL.match(url)
        if not m:
            return None
        repo = f"{m.group(1)}/{m.group(2)}"
        return (repo, int(m.group(3))) if valid_repo(repo) else None
