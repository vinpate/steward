"""Watcher, inbox, launchd job and notifications."""

from __future__ import annotations

import os
import plistlib
from pathlib import Path

import pytest

from steward import cli, launchd, notify, watch
from steward.config import Paths
from tests.conftest import FakeGitHub


def item(repo, n, title="t", author="bob", draft=False, drop_repo=False):
    d = {"repository": {"nameWithOwner": repo}, "number": n, "title": title,
         "url": f"https://github.com/{repo}/pull/{n}", "author": {"login": author}, "isDraft": draft}
    if drop_repo:
        del d["repository"]
    return d


def notes(env) -> list[str]:
    return [x for x in env["notify_log"].read_text().splitlines() if x]


def run(capsys, argv, gh, runner=None):
    rc = cli.main(argv, gh=gh, runner=runner)
    out = capsys.readouterr()
    return rc, out.out, out.err


@pytest.fixture
def wgh(env):
    g = FakeGitHub()
    g.searches["review"] = [item("acme/mono", 7, "Add retry"), item("acme/mono", 8, "WIP", draft=True),
                            item("acme/mono", 9, "mine", author="me"), item("other/repo", 3, "Other", author="zed")]
    g.searches["assigned"] = [item("acme/mono", 7, "Add retry"), item("acme/mono", 11, "Assigned one"),
                              item("acme/mono", 15, "no repo key", drop_repo=True)]
    return g


@pytest.fixture
def calls(monkeypatch) -> list[str]:
    """The PRs the watcher sent to review, each answered with a clean review."""
    reviewed: list[str] = []

    def fake_review_pr(key, cfg, paths, gh, runner, store, **kw):
        reviewed.append(key)

        class Out:
            class review:  # noqa: N801
                status = "ok"
            md = Path("/tmp/fake-report.md")
            data = {"status": "ok", "findings": [], "cost_usd": 0.8449, "billing": "plan", "engine": "steward"}
        return Out()

    monkeypatch.setattr("steward.app.review_pr", fake_review_pr)
    return reviewed


def test_baseline_dedupe_new_and_inbox(env, wgh, capsys, monkeypatch):
    monkeypatch.setenv("STEWARD_WATCH_INCLUDE_ASSIGNED", "true")
    rc, out, _ = run(capsys, ["watch", "--dry-run"], wgh)
    assert rc == 0 and "first run: 1" in out and "waiting: 4" in out
    assert not (Paths.from_env().db).exists() or notes(env) == []
    rc, _, _ = run(capsys, ["watch"], wgh)
    assert rc == 0 and len(notes(env)) == 1 and "4 PR(s) are waiting" in notes(env)[0]
    rc, out, _ = run(capsys, ["inbox"], wgh)
    lines = out.splitlines()
    assert any(x.startswith("acme/mono#7") and "[review requested]" in x for x in lines)  # beats "assigned"
    assert any(x.startswith("acme/mono#11") and "[assigned]" in x for x in lines)
    assert "acme/mono#15" in out  # repo taken from the URL when the field is missing
    assert "acme/mono#8" not in out and "acme/mono#9" not in out  # draft and my own PR skipped
    run(capsys, ["watch"], wgh)
    assert len(notes(env)) == 1  # nothing new, no notification
    wgh.searches["review"] = [item("acme/mono", 7), item("other/repo", 3),
                              item("acme/mono", 12, 'evil "; touch PWNED; "\ttab \x07bell')]
    run(capsys, ["watch"], wgh)
    n = notes(env)
    assert len(n) == 2 and n[1].startswith("PR review requested: acme/mono#12|")
    assert n[1].endswith("|https://github.com/acme/mono/pull/12") and "\x07" not in n[1]
    assert not Path("PWNED").exists() and not (env["tmp"] / "PWNED").exists()
    wgh.searches["review"], wgh.searches["assigned"] = [item("other/repo", 3)], []
    run(capsys, ["watch"], wgh)
    rc, out, _ = run(capsys, ["inbox"], wgh)
    assert out.count("\n    https://") == 1  # finished PRs left the inbox
    rc, out, _ = run(capsys, ["inbox", "clear"], wgh)
    rc, out, _ = run(capsys, ["inbox"], wgh)
    assert "inbox is empty" in out


def test_filters_and_reset(env, wgh, capsys, monkeypatch):
    monkeypatch.setenv("STEWARD_WATCH_INCLUDE_ASSIGNED", "true")
    monkeypatch.setenv("STEWARD_WATCH_REPOS", "acme")
    _, out, _ = run(capsys, ["watch", "--dry-run"], wgh)
    assert "waiting: 3" in out
    monkeypatch.setenv("STEWARD_WATCH_REPOS", "other/repo,acme/nothing")
    _, out, _ = run(capsys, ["watch", "--dry-run"], wgh)
    assert "waiting: 1" in out
    monkeypatch.delenv("STEWARD_WATCH_REPOS")
    monkeypatch.setenv("STEWARD_WATCH_INCLUDE_ASSIGNED", "0")
    _, out, _ = run(capsys, ["watch", "--dry-run"], wgh)
    assert "waiting: 2" in out
    monkeypatch.delenv("STEWARD_WATCH_INCLUDE_ASSIGNED")
    run(capsys, ["watch"], wgh)
    run(capsys, ["watch", "--reset"], wgh)
    run(capsys, ["watch"], wgh)
    assert sum("are waiting" in x for x in notes(env)) == 2  # baseline again after reset


def test_failures_leave_state_alone(env, wgh, capsys):
    run(capsys, ["watch"], wgh)
    db = Paths.from_env().db
    before = db.read_bytes()
    wgh.search_fails = True
    rc, _, _ = run(capsys, ["watch"], wgh)
    assert rc == 1 and db.read_bytes() == before
    wgh.search_fails, wgh.logged_in = False, False
    env["notify_log"].write_text("")
    rc, _, _ = run(capsys, ["watch"], wgh)
    rc2, _, _ = run(capsys, ["watch"], wgh)
    assert rc == rc2 == 1 and len(notes(env)) == 1 and "login needed" in notes(env)[0]  # once a day


def test_single_instance_lock(env, wgh, capsys):
    import fcntl
    lock = Paths.from_env().state / "watch.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        rc, _, _ = run(capsys, ["watch"], wgh)
        assert rc == 0 and notes(env) == []
    run(capsys, ["watch"], wgh)
    assert len(notes(env)) == 1  # lock released: runs normally


def test_auto_mode_caps(env, wgh, capsys, monkeypatch, calls):
    run(capsys, ["watch"], wgh)
    monkeypatch.setenv("STEWARD_WATCH_MODE", "auto")
    monkeypatch.setenv("STEWARD_WATCH_REPOS", "acme,other")
    monkeypatch.setenv("STEWARD_AUTO_MAX_PER_RUN", "2")
    for n in (40, 41, 42):
        wgh.searches["review"].append(item("acme/mono", n, f"n{n}"))
        wgh.prs[("acme/mono", n)] = {"changedFiles": 3}
    env["notify_log"].write_text("")
    run(capsys, ["watch"], wgh)
    assert calls == ["acme/mono#40", "acme/mono#41"]
    ready = [x for x in notes(env) if x.startswith("Review ready: acme/mono#40|")]
    assert ready == ["Review ready: acme/mono#40|n40. No issues found. Cost: ~$0.84 of plan usage, not billed. "
                     "Saved locally: steward show acme/mono#40.|https://github.com/acme/mono/pull/40"]
    # only API credits are money; the Antigravity CLI reports no cost at all
    assert watch.cost_note(1.5, "api", "managed") == "Cost: $1.50 in API credits."
    assert watch.cost_note(0.0, "plan", "agy") == "Cost: none reported (Google subscription)."
    assert not any(x.startswith("PR review requested:") for x in notes(env))  # auto mode: outcomes only
    log = (Paths.from_env().state / "watch.log").read_text()
    assert "per-run cap reached" in log
    wgh.searches["review"].append(item("acme/mono", 50, "big"))
    wgh.prs[("acme/mono", 50)] = {"changedFiles": 500}
    calls.clear()
    run(capsys, ["watch"], wgh)
    assert calls == ["acme/mono#42"] and "skipped acme/mono#50" in (Paths.from_env().state / "watch.log").read_text()
    assert any(x.startswith("PR review requested: acme/mono#50|big. Too large") for x in notes(env))
    calls.clear()
    run(capsys, ["watch"], wgh)
    assert calls == []  # drained 42 and dequeued oversized 50; nothing left to re-run


def test_auto_reviews_the_settings_cannot_run_wait_in_the_queue(env, wgh, capsys, monkeypatch, calls):
    run(capsys, ["watch"], wgh)
    for k, v in {"WATCH_MODE": "auto", "WATCH_REPOS": "acme", "AUTO_ENGINE": "managed", "AUTO_BILLING": "plan"}.items():
        monkeypatch.setenv(f"STEWARD_{k}", v)
    wgh.searches["review"].append(item("acme/mono", 40, "n40"))
    wgh.prs[("acme/mono", 40)] = {"changedFiles": 3}
    env["notify_log"].write_text("")
    run(capsys, ["watch"], wgh)
    run(capsys, ["watch"], wgh)
    assert calls == []
    assert [x.split("|")[0] for x in notes(env)] == ["steward watch: auto reviews are off"]  # once a day, with the reason
    assert "auto_engine = 'steward'" in notes(env)[0]

    monkeypatch.setenv("STEWARD_AUTO_ENGINE", "steward")  # fixed: the PR that waited is reviewed
    run(capsys, ["watch"], wgh)
    assert calls == ["acme/mono#40"]


def test_queue_inbox_requeues_without_duplicate_new_notifications(env, wgh, capsys, monkeypatch, calls):
    run(capsys, ["watch"], wgh)  # baseline: acme/mono#7 and other/repo#3 land in inbox
    monkeypatch.setenv("STEWARD_WATCH_MODE", "auto")
    monkeypatch.setenv("STEWARD_WATCH_REPOS", "acme,other")
    monkeypatch.setenv("STEWARD_AUTO_MAX_PER_RUN", "1")
    wgh.prs[("acme/mono", 7)] = {"changedFiles": 2}
    wgh.prs[("other/repo", 3)] = {"changedFiles": 2}

    rc, out, _ = run(capsys, ["watch", "--queue-inbox"], wgh)
    assert rc == 0 and "queued 2 inbox PR(s)" in out

    env["notify_log"].write_text("")
    run(capsys, ["watch"], wgh)
    assert len(calls) == 1
    assert not any(x.startswith("PR review requested:") for x in notes(env))
    run(capsys, ["watch"], wgh)
    assert set(calls) == {"acme/mono#7", "other/repo#3"}
    assert not any(x.startswith("PR review requested:") for x in notes(env))
    calls.clear()
    run(capsys, ["watch"], wgh)
    assert calls == []


def test_auto_repos_are_reviewed_and_the_rest_only_notifies(env, wgh, capsys, monkeypatch, calls):
    run(capsys, ["watch"], wgh)  # baseline: acme/mono#7 and other/repo#3 land in inbox
    _, out, _ = run(capsys, ["watch", "--queue-inbox"], wgh)
    assert "queued 2 inbox PR(s)" in out  # queueing ahead of the switch to auto mode works

    monkeypatch.setenv("STEWARD_WATCH_MODE", "auto")  # watch every repo, review one
    monkeypatch.setenv("STEWARD_AUTO_REPOS", "acme/mono")
    wgh.searches["review"] += [item("acme/mono", 40, "in"), item("acme/side", 5, "sibling")]
    for repo, n in (("acme/mono", 7), ("acme/mono", 40), ("acme/side", 5), ("other/repo", 3)):
        wgh.prs[(repo, n)] = {"changedFiles": 2}
    env["notify_log"].write_text("")
    run(capsys, ["watch"], wgh)
    run(capsys, ["watch"], wgh)
    assert calls == ["acme/mono#7", "acme/mono#40"]
    # other/repo#3 was queued before auto_repos stopped naming its repo: it leaves the queue with its notification
    assert sorted(x.split("|")[0] for x in notes(env)) == [
        "PR review requested: acme/side#5", "PR review requested: other/repo#3",
        "Review ready: acme/mono#40", "Review ready: acme/mono#7"]
    _, out, _ = run(capsys, ["watch", "--queue-inbox"], wgh)
    assert "queued 0 inbox PR(s)" in out  # what is left in the inbox is outside auto_repos


def test_launchd_path_survives_tool_upgrades():
    mise = "/Users/me/.local/share/mise/installs/gh/2/gh_2.107.0_macOS_arm64/bin/gh"
    assert launchd.stable_dir(mise) == "/Users/me/.local/share/mise/shims"
    assert launchd.stable_dir("/opt/homebrew/bin/gh") == "/opt/homebrew/bin"


def test_launchd_plist_and_install(env, tmp_path, monkeypatch):
    d = launchd.build("/Users/me/.local/bin/steward", Path("/Users/me"), Path("/Users/me/.local/state/steward"), 600)
    raw = plistlib.dumps(d)
    back = plistlib.loads(raw)
    assert back["Label"] == "com.local.steward-watch" and back["ProgramArguments"] == ["/Users/me/.local/bin/steward", "watch"]
    assert back["StartInterval"] == 600 and back["RunAtLoad"] is True
    assert "/opt/homebrew/bin" in back["EnvironmentVariables"]["PATH"]
    carried = launchd.build("steward", Path("/Users/me"), Path("/s"), 600, carry={"CLAUDE_CONFIG_DIR": "/Users/me/.config/claude"})
    assert carried["EnvironmentVariables"]["CLAUDE_CONFIG_DIR"] == "/Users/me/.config/claude"  # else "Not logged in"
    calls = tmp_path / "launchctl.calls"
    stub = tmp_path / "launchctl"
    stub.write_text(f'#!/bin/sh\necho "$@" >> "{calls}"\n')
    stub.chmod(0o755)
    p = launchd.install(env["home"], tmp_path / "state", 300, launchctl=str(stub))
    assert plistlib.loads(p.read_bytes())["StartInterval"] == 300
    assert f"bootstrap gui/{os.getuid()} {p}" in calls.read_text()
    assert launchd.uninstall(env["home"], launchctl=str(stub)) and not p.exists()


def test_notification_backends(tmp_path, monkeypatch):
    rec = tmp_path / "args"
    for name in ("terminal-notifier", "osascript"):
        s = tmp_path / "bin" / name
        s.parent.mkdir(exist_ok=True)
        s.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{rec}.{name}"\n')
        s.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")
    assert notify.notify("t", "m", "https://github.com/x/y/pull/1") == notify.Delivery("terminal-notifier")
    sent = Path(f"{rec}.terminal-notifier").read_text()
    assert "-group\nhttps://github.com/x/y/pull/1\n-open\nhttps://github.com/x/y/pull/1" in sent  # one banner per PR
    assert notify.notify("t", "m", "javascript:alert(1)").backend == "terminal-notifier"
    assert "javascript" not in Path(f"{rec}.terminal-notifier").read_text()
    (tmp_path / "bin" / "terminal-notifier").unlink()
    monkeypatch.chdir(tmp_path)  # a relative path keeps the payload whole: notify cuts titles at 120 characters
    evil = 'x" & do shell script "touch PWNED" & "'
    assert notify.notify(evil, 'msg "quoted" \\ back').backend == "osascript"
    args = Path(f"{rec}.osascript").read_text()
    assert "display notification (item 1 of argv) with title (item 2 of argv)" in args
    assert 'msg "quoted" \\ back' in args and evil in args and not (tmp_path / "PWNED").exists()
    (tmp_path / "bin" / "osascript").write_text("#!/bin/sh\necho 'not allowed' >&2\nexit 1\n")
    d = notify.notify("t", "m")  # a failing backend is reported, never "sent"
    assert d.backend == "stderr" and "osascript exited 1: not allowed" in d.error

def test_notify_cmd_and_test_notification(env, capsys):
    rc, out, _ = run(capsys, ["watch", "--test-notification"], FakeGitHub())
    assert rc == 0 and "notify_cmd" in out and "steward test|" in notes(env)[0]


def test_watch_install_cli(env, tmp_path, monkeypatch, capsys):
    stub = tmp_path / "bin" / "launchctl"
    stub.parent.mkdir()
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub.parent}:{os.environ['PATH']}")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/elsewhere/claude")
    rc, out, _ = run(capsys, ["watch", "install", "--interval", "120"], FakeGitHub())
    p = launchd.plist_path(env["home"])
    job = plistlib.loads(p.read_bytes())
    assert rc == 0 and job["StartInterval"] == 120
    assert job["EnvironmentVariables"]["CLAUDE_CONFIG_DIR"] == "/elsewhere/claude"
    rc, out, _ = run(capsys, ["watch", "uninstall"], FakeGitHub())
    assert rc == 0 and not p.exists() and "unscheduled" in out


def test_watch_without_launchd(env, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", str(tmp_path))
    rc, _, err = run(capsys, ["watch", "install"], FakeGitHub())
    assert rc == 1 and "needs macOS" in err and not launchd.plist_path(env["home"]).exists()
    rc, out, _ = run(capsys, ["watch", "uninstall"], FakeGitHub())
    assert rc == 0 and "was not scheduled" in out


def test_re_request_notifies_again(env, wgh, capsys):
    wgh.searches["review"] = []
    run(capsys, ["watch"], wgh)  # baseline: nothing waiting
    wgh.searches["review"] = [item("acme/mono", 7, "Add retry")]
    run(capsys, ["watch"], wgh)
    wgh.searches["review"] = []  # I reviewed it: the request is gone
    run(capsys, ["watch"], wgh)
    wgh.searches["review"] = [item("acme/mono", 7, "Add retry")]  # the author asks again
    run(capsys, ["watch"], wgh)
    assert [n.split("|")[0] for n in notes(env)[1:]] == ["PR review requested: acme/mono#7"] * 2


def test_watch_searches_every_gh_login(env, capsys):
    from steward import watch
    from steward.config import Config
    from steward.store import Store

    personal, work = FakeGitHub(config_dir="/gh/personal"), FakeGitHub(config_dir="/gh/work")
    personal.searches["review"] = [item("me/side", 1, "Side")]
    work.searches["review"] = [item("corp/vm", 20, "Dirty log"), item("me/side", 1, "Side")]
    work.prs[("corp/vm", 20)] = {"changedFiles": 3}
    personal.prs[("me/side", 1)] = {"changedFiles": 1}
    # a bare Config has no notify_cmd: without the fixture's, each run sent real banners for these made-up PRs
    store, cfg = Store(Paths.from_env().db), Config(watch_mode="auto", watch_repos=["me", "corp"],
                                                     notify_cmd=os.environ["STEWARD_NOTIFY_CMD"])
    store.put("baselined", "1")
    reviewed: list[tuple[str, str]] = []
    rc = watch.check(cfg, store, [personal, work], lambda m: None,
                     review=lambda w: (reviewed.append((w.key, w.gh_config)), (True, "/r.md"))[1])
    assert rc == 0 and sorted(store.seen_keys()) == ["corp/vm#20", "me/side#1"]
    assert ("corp/vm#20", "/gh/work") in reviewed and ("me/side#1", "/gh/personal") in reviewed  # each by its own login
    assert sorted(x.split("|")[0] for x in notes(env)) == ["Review ready: corp/vm#20", "Review ready: me/side#1"]
    work.search_fails = True  # one login failing must not look like "nothing waiting" and forget the other's PRs
    assert watch.check(cfg, store, [personal, work], lambda m: None) == 1
    assert sorted(store.seen_keys()) == ["corp/vm#20", "me/side#1"]


def test_github_login_folder_reaches_gh(monkeypatch):
    from steward.github import GitHub
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(kw)
        return type("P", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr("steward.github.subprocess.run", fake_run)
    GitHub().for_config("/gh/work").auth_ok()
    assert seen["env"]["GH_CONFIG_DIR"] == "/gh/work"
    assert seen["cwd"] == "/"  # a mise shim started in the caller's folder would pick that folder's login instead
    GitHub().auth_ok()
    assert seen["env"] is None and seen["cwd"] is None  # no login chosen: the caller's folder still decides


def test_watch_skips_dependabot_by_default_but_manual_review_works(env, remote, gh, capsys, monkeypatch):
    from tests.conftest import FakeRunner

    wgh = FakeGitHub()
    wgh.searches["review"] = [
        item("acme/mono", 1, "human PR", author="alice"),
        item("acme/mono", 2, "bump a", author="dependabot[bot]"),
        item("acme/mono", 3, "bump b", author="app/dependabot"),
        item("acme/mono", 4, "bump c", author="Dependabot"),
    ]
    rc, out, _ = run(capsys, ["watch", "--dry-run"], wgh)
    assert rc == 0 and "waiting: 1" in out and "acme/mono#1" in out and "acme/mono#2" not in out

    monkeypatch.setenv("STEWARD_WATCH_IGNORE_AUTHORS", "")
    rc, out, _ = run(capsys, ["watch", "--dry-run"], wgh)
    assert rc == 0 and "waiting: 4" in out
    monkeypatch.delenv("STEWARD_WATCH_IGNORE_AUTHORS")

    # manual steward review still reviews Dependabot PRs
    gh.prs[("acme/mono", 7)]["author"] = {"login": "dependabot[bot]"}
    rc, out, err = run(capsys, ["acme/mono#7", "-q", "--light"], gh, runner=FakeRunner())
    assert rc == 0, err
    assert "REPORT: " in out


def test_auto_post_creates_pending_review_and_tolerates_post_errors(env, remote, gh, capsys, monkeypatch):
    from steward.config import Config
    from tests.conftest import FakeRunner

    monkeypatch.setenv("STEWARD_AUTO_POST", "bogus")
    with pytest.raises(ValueError, match="auto_post"):
        Config.load(Paths.from_env())

    monkeypatch.setenv("STEWARD_WATCH_MODE", "auto")
    monkeypatch.setenv("STEWARD_WATCH_REPOS", "acme")
    monkeypatch.setenv("STEWARD_AUTO_POST", "pending")
    gh.searches["review"] = []
    run(capsys, ["watch"], gh, runner=FakeRunner())  # baseline empty

    gh.searches["review"] = [item("acme/mono", 7, "Add retry")]
    env["notify_log"].write_text("")
    rc, _, _ = run(capsys, ["watch"], gh, runner=FakeRunner())
    assert rc == 0
    assert len(gh.reviews) == 1
    repo, num, payload = gh.reviews[0]
    assert (repo, num) == ("acme/mono", 7) and "event" not in payload
    assert [c["path"] for c in payload["comments"]] == ["packages/api/src/a.ts"]
    assert any("Review ready: acme/mono#7" in x for x in notes(env))

    # if GitHub rejects posting (e.g. an existing pending review), the completed review still succeeds
    monkeypatch.setattr(gh, "create_review", lambda r, n, p: (False, "422 pending review already exists"))
    gh.searches["review"] = []
    run(capsys, ["watch"], gh, runner=FakeRunner())  # drop from seen
    gh.searches["review"] = [item("acme/mono", 7, "Add retry")]
    env["notify_log"].write_text("")
    rc, _, _ = run(capsys, ["watch"], gh, runner=FakeRunner())
    assert rc == 0
    assert any("Review ready: acme/mono#7" in x for x in notes(env))
    assert not any("Review failed: acme/mono#7" in x for x in notes(env))
    assert "auto: could not post acme/mono#7" in (Paths.from_env().state / "watch.log").read_text()


def test_auto_post_submit_private_scope_and_public_fallback(env, remote, gh, capsys, monkeypatch):
    import shutil

    from steward.github import GhError
    from tests.conftest import FakeRunner, pr_data

    for repo in ("Quiet-Robot/cloud-platform", "Quiet-Robot/kip", "other/secret"):
        dest = env["tmp"] / "remote" / f"{repo}.git"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(remote["bare"], dest)
        gh.prs[(repo, 7)] = pr_data(
            remote["head"], remote["base"], url=f"https://github.com/{repo}/pull/7"
        )

    gh.private_repos = {"Quiet-Robot/cloud-platform", "other/secret"}
    monkeypatch.setenv("STEWARD_WATCH_MODE", "auto")
    monkeypatch.setenv("STEWARD_WATCH_REPOS", "Quiet-Robot,other")
    monkeypatch.setenv("STEWARD_AUTO_POST", "submit")
    monkeypatch.setenv("STEWARD_AUTO_SUBMIT_REPOS", "Quiet-Robot")
    monkeypatch.setenv("STEWARD_AUTO_MAX_PER_RUN", "5")

    gh.searches["review"] = []
    run(capsys, ["watch"], gh, runner=FakeRunner())  # baseline empty

    # 1. Private Quiet-Robot repo with blocking finding -> submits REQUEST_CHANGES
    # 2. Public Quiet-Robot repo with blocking finding -> falls back to private PENDING
    # 3. Private repo outside auto_submit_repos -> falls back to private PENDING
    gh.searches["review"] = [
        item("Quiet-Robot/cloud-platform", 7, "priv fix"),
        item("Quiet-Robot/kip", 7, "pub fix"),
        item("other/secret", 7, "other priv"),
    ]
    rc, _, _ = run(capsys, ["watch"], gh, runner=FakeRunner())
    assert rc == 0
    by_repo = {repo: payload for repo, _, payload in gh.reviews}
    assert by_repo["Quiet-Robot/cloud-platform"]["event"] == "REQUEST_CHANGES"
    assert by_repo["Quiet-Robot/cloud-platform"]["body"] == "1 blocking issue."
    assert "event" not in by_repo["Quiet-Robot/kip"]
    assert "event" not in by_repo["other/secret"]

    # Clean run (0 findings): private Quiet-Robot -> APPROVE; public Quiet-Robot -> posts nothing (no public trace)
    gh.reviews.clear()
    gh.searches["review"] = []
    run(capsys, ["watch"], gh, runner=FakeRunner(outputs={}))  # drop from seen
    gh.searches["review"] = [
        item("Quiet-Robot/cloud-platform", 7, "priv clean"),
        item("Quiet-Robot/kip", 7, "pub clean"),
    ]
    rc, _, _ = run(capsys, ["watch"], gh, runner=FakeRunner(outputs={}))
    assert rc == 0
    assert len(gh.reviews) == 1
    repo, num, payload = gh.reviews[0]
    assert (repo, num) == ("Quiet-Robot/cloud-platform", 7)
    assert payload["event"] == "APPROVE" and payload["body"] == "No issues found."
    assert "comments" not in payload

    # Visibility API failure -> fail closed, fall back to PENDING
    gh.reviews.clear()
    gh.searches["review"] = []
    run(capsys, ["watch"], gh, runner=FakeRunner())  # drop from seen
    monkeypatch.setattr(gh, "repo_visibility", lambda r: (_ for _ in ()).throw(GhError("HTTP 502")))
    gh.searches["review"] = [item("Quiet-Robot/cloud-platform", 7, "vis err")]
    rc, _, _ = run(capsys, ["watch"], gh, runner=FakeRunner())
    assert rc == 0
    assert len(gh.reviews) == 1 and "event" not in gh.reviews[0][2]
    assert "falling back to pending" in (Paths.from_env().state / "watch.log").read_text()


def test_auto_post_submit_keeps_partial_reviews_private(env, remote, gh, capsys, monkeypatch):
    import shutil

    from tests.conftest import FINDING_A, FakeRunner, pr_data

    repo = "Quiet-Robot/cloud-platform"
    dest = env["tmp"] / "remote" / f"{repo}.git"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(remote["bare"], dest)
    gh.prs[(repo, 7)] = pr_data(remote["head"], remote["base"], url=f"https://github.com/{repo}/pull/7")
    gh.private_repos = {repo}

    monkeypatch.setenv("STEWARD_WATCH_MODE", "auto")
    monkeypatch.setenv("STEWARD_WATCH_REPOS", "Quiet-Robot")
    monkeypatch.setenv("STEWARD_AUTO_POST", "submit")
    monkeypatch.setenv("STEWARD_AUTO_SUBMIT_REPOS", "Quiet-Robot")

    gh.searches["review"] = []
    run(capsys, ["watch"], gh, runner=FakeRunner())  # baseline empty

    # Case 1: verifier failed -> findings left unverified -> never submitted publicly
    gh.searches["review"] = [item(repo, 7, "verifier failed")]
    rc, _, _ = run(capsys, ["watch"], gh, runner=FakeRunner(outputs={"correctness": [FINDING_A]}, fail={"verifier"}))
    assert rc == 0
    assert all("event" not in payload for _, _, payload in gh.reviews)
    assert gh.reviews == []
    assert "review is partial" in (Paths.from_env().state / "watch.log").read_text()

    # Case 2: specialist failed with 0 findings -> no public "Partial review" comment
    gh.searches["review"] = []
    run(capsys, ["watch"], gh, runner=FakeRunner())  # drop from seen
    gh.searches["review"] = [item(repo, 7, "specialist failed")]
    rc, _, _ = run(capsys, ["watch"], gh, runner=FakeRunner(outputs={"correctness": []}, fail={"security"}))
    assert rc == 0
    assert gh.reviews == []


def test_new_commits_after_my_review_are_re_reviewed(env, wgh, capsys, monkeypatch, calls):
    wgh.searches = {"review": [], "assigned": [], "changes": []}
    run(capsys, ["watch"], wgh)  # baseline empty
    monkeypatch.setenv("STEWARD_WATCH_MODE", "auto")
    monkeypatch.setenv("STEWARD_WATCH_REPOS", "acme")

    wgh.searches["changes"] = [item("acme/mono", 7, "fix"), item("acme/mono", 8, "wip", draft=True)]
    wgh.prs[("acme/mono", 7)] = {"changedFiles": 2, "headRefOid": "b" * 40}
    wgh.review_commits[("acme/mono", 7)] = "a" * 40
    env["notify_log"].write_text("")
    run(capsys, ["watch"], wgh)
    assert calls == ["acme/mono#7"]
    assert [n.split("|")[0] for n in notes(env)] == ["Review ready: acme/mono#7"]  # the outcome, not the arrival

    calls.clear()
    run(capsys, ["watch"], wgh)
    assert calls == []  # same head already seen

    wgh.prs[("acme/mono", 7)]["headRefOid"] = "c" * 40
    run(capsys, ["watch"], wgh)
    assert calls == ["acme/mono#7"]  # newer commit triggers another review

    wgh.review_commits[("acme/mono", 7)] = "c" * 40
    rc, out, _ = run(capsys, ["watch", "--dry-run"], wgh)
    assert rc == 0 and "waiting: 0" in out

    wgh.review_commits[("acme/mono", 7)] = ""  # approved since
    rc, out, _ = run(capsys, ["watch", "--dry-run"], wgh)
    assert rc == 0 and "waiting: 0" in out


def test_re_requested_done_pr_stays_queued_past_the_cap(env, wgh, capsys, monkeypatch, calls):
    wgh.searches = {"review": [], "assigned": [], "changes": []}
    run(capsys, ["watch"], wgh)  # baseline empty
    monkeypatch.setenv("STEWARD_WATCH_MODE", "auto")
    monkeypatch.setenv("STEWARD_WATCH_REPOS", "acme")
    monkeypatch.setenv("STEWARD_AUTO_MAX_PER_RUN", "1")

    for n in (40, 41):
        wgh.prs[("acme/mono", n)] = {"changedFiles": 2}
    wgh.searches["review"] = [item("acme/mono", 40, "a"), item("acme/mono", 41, "b")]
    run(capsys, ["watch"], wgh)
    run(capsys, ["watch"], wgh)
    assert set(calls) == {"acme/mono#40", "acme/mono#41"}

    # both leave the review-requested list, then both are re-requested in the same check
    wgh.searches["review"] = []
    run(capsys, ["watch"], wgh)
    calls.clear()
    wgh.searches["review"] = [item("acme/mono", 40, "a"), item("acme/mono", 41, "b")]
    run(capsys, ["watch"], wgh)
    assert len(calls) == 1
    run(capsys, ["watch"], wgh)
    assert set(calls) == {"acme/mono#40", "acme/mono#41"}
