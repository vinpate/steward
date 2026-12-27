"""gh_logins: one named GitHub login per repository owner, for every gh and git call of a command."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field

import pytest

from steward import doctor
from steward.config import Config, Paths, gh_login
from steward.github import GhError
from tests.conftest import FakeGitHub, FakeRunner, pr_data, run_cli, sh
from tests.test_scrub import ScrubGitHub
from tests.test_watch import item

REFUSED = "remote: Write access to repository not granted.\nfatal: unable to access 'x': The requested URL returned error: 403"


@dataclass
class LoginGitHub(FakeGitHub):
    """Records which login made each call; copies made by for_config share the record."""

    used: list[tuple[str, str]] = field(default_factory=list)

    def pr_view(self, repo, number):
        self.used.append(("pr_view", self.config_dir))
        return super().pr_view(repo, number)

    def create_review(self, repo, number, payload):
        self.used.append(("create_review", self.config_dir))
        return super().create_review(repo, number, payload)


@pytest.fixture
def lgh(remote):
    g = LoginGitHub()
    g.prs[("acme/mono", 7)] = pr_data(remote["head"], remote["base"])
    return g


@pytest.fixture
def git_logins(monkeypatch):
    """GH_CONFIG_DIR of every git command steward starts, by subcommand; set `refuse` to make fetches fail with 403."""
    real = subprocess.run
    seen: dict = {"refuse": False}

    def spy(cmd, *a, **kw):
        if cmd[0] == "git" and kw.get("env"):
            sub = next(x for x in cmd[1:] if x in ("fetch", "worktree", "diff") or x == cmd[-1])
            seen.setdefault(sub, set()).add(kw["env"].get("GH_CONFIG_DIR"))
            if sub == "fetch" and seen["refuse"]:
                return subprocess.CompletedProcess(cmd, 128, b"", REFUSED.encode())
        return real(cmd, *a, **kw)

    monkeypatch.setattr("steward.gitops.subprocess.run", spy)
    return seen


def set_caller_login(monkeypatch, folder: str | None) -> None:
    if folder is None:
        monkeypatch.delenv("GH_CONFIG_DIR", raising=False)
    else:
        monkeypatch.setenv("GH_CONFIG_DIR", folder)


@pytest.mark.parametrize(("repo", "folder"), [
    ("acme/mono", "/gh/acme"), ("ACME/Site", "/gh/bot"), ("other/mono", ""), ("acme-labs/x", ""), ("acme", "/gh/acme"), ("", "")])
def test_most_specific_entry_wins(repo, folder):
    assert gh_login(repo, ["Acme/site=/gh/bot", "Acme=/gh/acme"]) == folder


def test_gh_logins_setting(env):
    paths = Paths.from_env()
    cfg = Config.load(paths, env={"STEWARD_GH_LOGINS": "acme=~/gh/acme, me/x=/gh/me"})
    assert cfg.gh_logins == [f"acme={env['home']}/gh/acme", "me/x=/gh/me"]
    for bad in ("acme", "=/gh/x", "acme=", "a/b/c=/gh/x", "acme=gh/relative"):
        with pytest.raises(ValueError, match="gh_logins entry .* use OWNER=FOLDER"):
            Config.load(paths, env={"STEWARD_GH_LOGINS": bad})


@pytest.mark.parametrize("caller", [None, "/gh/caller"])
@pytest.mark.parametrize("entry", ["", "acme=/gh/acme"])
def test_review_and_post_use_one_login_for_gh_and_git(env, lgh, git_logins, capsys, monkeypatch, caller, entry):
    set_caller_login(monkeypatch, caller)
    monkeypatch.setenv("STEWARD_GH_LOGINS", entry)
    rc, _, err = run_cli(capsys, ["pr", "acme/mono#7", "-q", "--light", "--post", "pending"], FakeRunner(), lgh)
    assert rc == 0, err
    rc, _, err = run_cli(capsys, ["post", "acme/mono#7"], gh=lgh)
    assert rc == 0, err
    chosen = "/gh/acme" if entry else caller
    assert git_logins["fetch"] == git_logins["diff"] == {chosen}
    assert {d for _, d in lgh.used} == {"/gh/acme" if entry else ""}
    assert [c for c, _ in lgh.used].count("create_review") == 2
    assert os.environ.get("GH_CONFIG_DIR") == caller


@pytest.mark.parametrize("caller", [None, "/gh/caller"])
def test_refused_fetch_restores_the_login_and_names_the_setting(env, lgh, git_logins, capsys, monkeypatch, caller):
    set_caller_login(monkeypatch, caller)
    git_logins["refuse"] = True
    rc, _, err = run_cli(capsys, ["pr", "acme/mono#7", "-q"], FakeRunner(), lgh)
    message = [x for x in err.splitlines() if "error:" in x]
    assert rc == 1 and len(message) == 1 and 'add gh_logins = ["acme=<gh config folder>"]' in message[0] and "403" in message[0]

    monkeypatch.setenv("STEWARD_GH_LOGINS", "acme=/gh/acme")
    rc, _, err = run_cli(capsys, ["pr", "acme/mono#7", "-q"], FakeRunner(), lgh)
    assert rc == 1 and "could not fetch refs/pull/7/head" in err and "add gh_logins" not in err
    assert git_logins["fetch"] == {caller, "/gh/acme"} and os.environ.get("GH_CONFIG_DIR") == caller


def test_other_failures_get_no_login_hint(env, lgh, capsys, monkeypatch):
    def offline(repo, number):
        raise GhError("gh pr view failed: error connecting to api.github.com")

    monkeypatch.setattr(lgh, "pr_view", offline)
    rc, _, err = run_cli(capsys, ["pr", "acme/mono#403", "-q"], FakeRunner(), lgh)
    assert rc == 1 and "error connecting" in err and "gh_logins" not in err


def test_branch_login_comes_from_origin(env, remote, gh, git_logins, capsys, monkeypatch):
    dev = env["tmp"] / "dev"
    sh("git", "clone", "-q", str(remote["src"]), str(dev))
    sh("git", "remote", "set-url", "origin", "https://github.com/acme/mono.git", cwd=dev)
    sh("git", "checkout", "-q", "-b", "feature", cwd=dev)
    (dev / "packages/api/src/a.ts").write_text("changed\n")
    sh("git", "commit", "-qam", "feature work", cwd=dev)
    monkeypatch.chdir(dev)
    set_caller_login(monkeypatch, "/gh/caller")
    monkeypatch.setenv("STEWARD_GH_LOGINS", "acme=/gh/acme")
    rc, _, err = run_cli(capsys, ["branch", "-q", "--light"], FakeRunner(), gh)
    assert rc == 0, err
    assert git_logins["worktree"] == git_logins["diff"] == {"/gh/acme"}


@pytest.mark.parametrize(("entry", "folder"), [("acme/mono=/gh/bot", "/gh/bot"), ("other=/gh/other", "/gh/found")])
def test_watcher_entry_beats_the_login_that_found_the_pr(env, lgh, git_logins, capsys, monkeypatch, entry, folder):
    set_caller_login(monkeypatch, None)
    for key, value in {"WATCH_GH_CONFIGS": "/gh/found", "WATCH_MODE": "auto", "WATCH_REPOS": "acme",
                       "AUTO_POST": "pending", "GH_LOGINS": entry}.items():
        monkeypatch.setenv(f"STEWARD_{key}", value)
    run_cli(capsys, ["watch"], FakeRunner(), lgh)  # baseline: nothing waiting
    lgh.searches["review"].append(item("acme/mono", 7, "Add retry"))
    rc, _, err = run_cli(capsys, ["watch"], FakeRunner(), lgh)
    assert rc == 0, err
    assert set(lgh.used) == {("pr_view", folder), ("create_review", folder)}  # size check, review and post
    assert git_logins["fetch"] == {folder}


@pytest.mark.parametrize("argv", [["scrub", "acme/mono#7"], ["scrub", "--since", "24h", "-R", "acme/mono"]])
def test_scrub_of_a_named_repo_uses_only_its_login(env, capsys, monkeypatch, argv):
    bot, sweep = ScrubGitHub(config_dir="/gh/bot"), ScrubGitHub(config_dir="/gh/sweep", search_fails=True)
    default = ScrubGitHub(siblings={"/gh/bot": bot, "/gh/sweep": sweep}, search_fails=True)
    path = "repos/acme/mono/pulls/7"
    bot.api_gets[path] = {"id": 7, "number": 7, "title": "Clean", "body": "Clean.", "user": {"login": "me"}}
    default.get_errors[path] = sweep.get_errors[path] = "HTTP 500"  # any call by another login fails the command
    monkeypatch.setenv("STEWARD_SCRUB_GH_CONFIGS", "/gh/sweep")
    monkeypatch.setenv("STEWARD_GH_LOGINS", "acme=/gh/bot")
    rc, out, err = run_cli(capsys, argv, gh=default)
    assert rc == 0 and "clean" in out, err


def test_doctor_checks_each_login(tmp_path, capsys):
    c = doctor.Checks()
    doctor.check_gh_logins([f"acme={tmp_path}", f"me/x={tmp_path}/none"], FakeGitHub(), c)
    doctor.check_gh_logins([f"acme={tmp_path}"], FakeGitHub(logged_in=False), c)
    lines = capsys.readouterr().out.splitlines()
    assert [x.split(":")[0] for x in lines] == ["PASS  gh login for acme", "FAIL  gh login for me/x", "FAIL  gh login for acme"]
