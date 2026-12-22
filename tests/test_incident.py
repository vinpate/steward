"""Incident commander: the agent definition, its Managed Agents calls (mock API) and the watcher's incident loop."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from steward import app, cli, incident
from steward.config import Config, Paths
from steward.incident import Status
from steward.sentry import Issue, SentryError, SentryNotFound, issues_query, next_page, parse_issue
from steward.store import Store
from tests import mock_managed

T0 = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
REPORT = {"ticket_url": "https://linear.app/acme/issue/INC-7", "severity": "sev2", "summary": "Checkout 500s since v42"}


def issue(n: int, status: str = "unresolved", first_seen: str = "2026-12-18T12:05:00Z") -> Issue:
    return Issue(str(n), f"WEB-{n}", f"TypeError {n}", "error", "web", f"https://acme.sentry.io/issues/{n}/", status,
                 first_seen)


class FakeSentry:
    def __init__(self):
        self.current: list[Issue] = []
        self.status: dict[str, str] = {}
        self.queries: list[str] = []
        self.fail = False

    def new_issues(self, projects, since):
        if self.fail:
            raise SentryError("Sentry answered 500")
        self.queries.append(since)
        return [i for i in self.current if i.first_seen >= since]

    def issue(self, issue_id):
        if self.status.get(issue_id) == "gone":
            raise SentryNotFound("Sentry answered 404")
        return issue(int(issue_id), self.status.get(issue_id, "unresolved"))


class FakeAgent:
    def __init__(self, turn: incident.Turn | None = None):
        self.calls: list[tuple] = []
        self.turn = turn or incident.Turn(report=REPORT, cost_usd=1.5)
        self.fail_create = False

    def create(self, iss, budget_usd):
        if self.fail_create:
            raise RuntimeError("vault not found")
        self.calls.append(("create", iss.id, budget_usd))
        return f"sesn_{iss.id}"

    def say(self, session_id, text):
        self.calls.append(("say", session_id, text))
        return self.turn

    def archive(self, session_id):
        self.calls.append(("archive", session_id))


def deps(tmp_path, agent=None, sentry=None):
    pings: list[tuple] = []
    d = incident.Deps(sentry=sentry or FakeSentry(), agent=agent or FakeAgent(), store=Store(tmp_path / "s.db"),
                      ping=lambda t, m, u: pings.append((t, m, u)), log=lambda s: None)
    return d, pings


def started(tmp_path, **kw):
    """Deps after the first run, which only sets the watermark."""
    d, pings = deps(tmp_path, **kw)
    incident.run_watch(d, incident.Policy(), T0)
    return d, pings


def test_agent_definition_leaves_slack_out_until_enabled():
    off = incident.agent_params("claude-opus-5-5", incident.servers(False))
    assert [s["name"] for s in off["mcp_servers"]] == ["sentry", "linear", "github"] and "Slack" not in off["system"]
    assert all(t["default_config"] == {"permission_policy": {"type": "auto"}} for t in off["tools"])
    assert next(s["url"] for s in off["mcp_servers"] if s["name"] == "github").endswith("/readonly")
    on = incident.agent_params("claude-opus-5-5", incident.servers(True))
    assert "slack" in [s["name"] for s in on["mcp_servers"]] and "Slack" in on["system"]


def test_kickoff_keeps_the_untrusted_title_out():
    assert "TypeError" not in incident.kickoff_text(issue(1)) and "WEB-1" in incident.kickoff_text(issue(1))


def test_report_line_is_parsed_and_only_linear_tickets_are_kept():
    text = 'Triaged.\nINCIDENT {"ticket_url": "https://linear.app/acme/issue/INC-7", "severity": "sev2", "summary": "s"}'
    assert incident.parse_report(text)["ticket_url"] == "https://linear.app/acme/issue/INC-7"
    assert incident.parse_report('INCIDENT {"ticket_url": "file:///etc/passwd"}')["ticket_url"] == ""
    assert incident.parse_report("no report") == {} and incident.parse_report("INCIDENT {nope}") == {}


def test_sentry_parsing_query_and_paging():
    raw = {"id": "42", "shortId": "WEB-1A", "level": "fatal", "project": {"slug": "web"}, "status": "resolved",
           "firstSeen": "2026-12-18T11:00:00Z"}
    assert (parse_issue(raw).short_id, parse_issue(raw).closed) == ("WEB-1A", True)
    assert issues_query(["web"], "2026-12-18T11:00:00Z").endswith("firstSeen:>=2026-12-18T11:00:00Z project:[web]")
    link = '<https://s/x?cursor=0:0:1>; rel="previous"; results="false", <https://s/x?cursor=0:100:0>; rel="next"; results="true"'
    assert next_page(link) == "https://s/x?cursor=0:100:0"
    assert next_page(link.replace('results="true"', 'results="false"')) == ""


def test_first_run_starts_the_clock_then_new_issues_open_up_to_the_cap(tmp_path):
    d, pings = started(tmp_path)
    assert d.agent.calls == [] and d.store.get("sentry_watermark") == "2026-12-18T12:00:00Z"
    d.sentry.current = [issue(2), issue(3, first_seen="2026-12-18T12:06:00Z")]
    incident.run_watch(d, incident.Policy(), T0)
    assert d.agent.calls[0] == ("create", "2", 10.0)  # incident_max_per_run = 1
    assert ("Incident: WEB-2", "SEV2: Checkout 500s since v42", REPORT["ticket_url"]) in pings
    assert d.store.get("sentry_watermark") <= "2026-12-18T12:06:00Z"  # the one that waits stays in the next query
    incident.run_watch(d, incident.Policy(), T0)
    assert ("create", "3", 10.0) in d.agent.calls and [c for c in d.agent.calls if c[:2] == ("create", "2")] == [d.agent.calls[0]]
    assert d.store.api_spend_since("2026-12-01T00:00:00Z") == 3.0  # both sessions count against the monthly cap


def test_row_is_written_before_the_first_turn(tmp_path):
    class Crash(FakeAgent):
        def say(self, session_id, text):
            raise KeyboardInterrupt  # the watcher killed mid-triage

    d, _ = started(tmp_path, agent=Crash())
    d.sentry.current = [issue(4)]
    with pytest.raises(KeyboardInterrupt):
        incident.run_watch(d, incident.Policy(), T0)
    d.agent = FakeAgent()
    incident.run_watch(d, incident.Policy(), T0)
    assert not any(c[0] == "create" for c in d.agent.calls)  # never a second session for the same issue


def test_monthly_cap_and_failed_starts_leave_issues_due(tmp_path):
    d, _ = started(tmp_path)
    d.sentry.current = [issue(5)]
    incident.run_watch(d, incident.Policy(monthly_left_usd=0.2), T0)
    d.agent.fail_create = True
    incident.run_watch(d, incident.Policy(), T0)
    assert d.agent.calls == [] and d.store.incidents() == []
    d.agent.fail_create = False
    incident.run_watch(d, incident.Policy(monthly_left_usd=4.0), T0)
    assert d.agent.calls[0] == ("create", "5", 4.0)  # the session budget never exceeds what is left


def test_check_ins_follow_the_clock_and_close_resolved_or_deleted_issues(tmp_path):
    d, pings = started(tmp_path)
    d.sentry.current = [issue(8), issue(9, first_seen="2026-12-18T12:06:00Z")]
    p = incident.Policy(max_per_run=2)
    incident.run_watch(d, p, T0)
    incident.run_watch(d, p, T0 + timedelta(minutes=10))
    assert [c[0] for c in d.agent.calls] == ["create", "say", "create", "say"]  # not due yet
    incident.run_watch(d, p, T0 + timedelta(minutes=16))
    assert ("say", "sesn_8", incident.CHECKIN_TEXT) in d.agent.calls
    d.sentry.status.update({"8": "resolved", "9": "gone"})
    incident.run_watch(d, p, T0 + timedelta(minutes=40))
    assert ("archive", "sesn_8") in d.agent.calls and ("archive", "sesn_9") in d.agent.calls
    assert {r["status"] for r in d.store.incidents()} == {Status.CLOSED}
    assert {t for t, *_ in pings if t.startswith("Incident closed")} == {"Incident closed: WEB-8", "Incident closed: WEB-9"}
    n = len(d.agent.calls)
    incident.run_watch(d, p, T0 + timedelta(hours=2))
    assert len(d.agent.calls) == n  # closed incidents get nothing more


def test_paused_incident_retries_until_the_session_takes_messages_again(tmp_path):
    d, pings = started(tmp_path, agent=FakeAgent(incident.Turn(report=REPORT, paused="budget")))
    d.sentry.current = [issue(9)]
    incident.run_watch(d, incident.Policy(), T0)
    assert d.store.incident("9")["status"] == Status.PAUSED and pings[0][0] == "Incident paused: WEB-9"
    d.agent.turn = incident.Turn(refused=True)
    incident.run_watch(d, incident.Policy(), T0 + timedelta(minutes=20))
    assert d.store.incident("9")["status"] == Status.PAUSED and len(pings) == 2  # no second pause notice
    d.agent.turn = incident.Turn(report=REPORT, cost_usd=6.0)  # the budget was raised in the Console
    incident.run_watch(d, incident.Policy(), T0 + timedelta(minutes=40))
    assert d.store.incident("9")["status"] == Status.OPEN and d.store.incident("9")["cost_usd"] == 6.0


def test_failed_session_is_reported_once_and_left_alone(tmp_path):
    d, pings = started(tmp_path, agent=FakeAgent(incident.Turn(error="the session was terminated")))
    d.sentry.current = [issue(6)]
    incident.run_watch(d, incident.Policy(), T0)
    assert d.store.incident("WEB-6")["status"] == Status.FAILED and pings[-1][0] == "Incident failed: WEB-6"
    n = len(d.agent.calls)
    incident.run_watch(d, incident.Policy(), T0 + timedelta(hours=1))
    assert len(d.agent.calls) == n


def test_sentry_outage_changes_nothing(tmp_path):
    d, _ = started(tmp_path)
    d.sentry.fail = True
    assert incident.run_watch(d, incident.Policy(), T0) == 1 and d.store.get("sentry_watermark") == "2026-12-18T12:00:00Z"


def test_agent_is_built_only_when_an_incident_needs_it(tmp_path):
    real, asked, locked = FakeAgent(), [], [True]

    def build():
        asked.append(1)
        if locked[0]:
            raise RuntimeError("api_key_cmd failed: timed out")
        return real

    def one_pass(at):
        d.agent = incident.OnDemandAgent(build)
        incident.run_watch(d, incident.Policy(max_per_run=2), at)

    d, _ = deps(tmp_path)
    one_pass(T0)
    one_pass(T0)
    assert asked == []  # nothing to open or check: the key is never read
    d.sentry.current = [issue(2), issue(3)]
    one_pass(T0)
    assert asked == [1] and d.store.incidents() == []  # without the key nothing opens and the issues wait
    locked[0] = False
    one_pass(T0)
    assert [r["status"] for r in d.store.incidents()] == [Status.OPEN, Status.OPEN]
    locked[0] = True
    asked.clear()
    one_pass(T0 + timedelta(minutes=16))
    assert asked == [1]  # two check-ins are due, the key is asked for once
    assert {r["status"] for r in d.store.incidents()} == {Status.OPEN}  # a locked key is not a failed session
    locked[0] = False
    one_pass(T0 + timedelta(minutes=17))
    assert sum(c[0] == "say" and c[2] == incident.CHECKIN_TEXT for c in real.calls) == 2


def test_watcher_setup_leaves_the_api_key_unread_until_an_agent_call(env, monkeypatch):
    asked = env["tmp"] / "asked"
    key_cmd = env["tmp"] / "key.sh"
    key_cmd.write_text(f'#!/bin/sh\necho x >> "{asked}"\nexit 1\n')
    key_cmd.chmod(0o755)
    for k, v in {"SENTRY_ORG": "acme", "SENTRY_TOKEN_CMD": "/bin/echo tok", "INCIDENT_VAULT_ID": "vlt_1",
                 "API_KEY_CMD": str(key_cmd)}.items():
        monkeypatch.setenv(f"STEWARD_{k}", v)
    paths = Paths.from_env()
    paths.ensure()
    d, _ = cli._incident_deps(Config.load(paths), Store(paths.db), print, lambda *a: None)
    assert not asked.exists()
    with pytest.raises(app.UserError, match="api_key_cmd"):
        d.agent.say("sesn_1", "hi")
    assert asked.read_text().split() == ["x"]


def test_managed_session_against_the_mock_api(tmp_path, monkeypatch):
    server = mock_managed.start(lambda agent, session, text: None)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", mock_managed.url(server))
    store = Store(tmp_path / "s.db")
    settings = incident.AgentSettings(model="claude-opus-5-5", servers=incident.servers(False), vault_id="vlt_1")
    agent = incident.ManagedIncidents("sk-ant-test", store, settings)
    session_id = agent.create(issue(11), 10.0)
    turn = agent.say(session_id, incident.kickoff_text(issue(11)))
    assert not turn.error and not turn.paused and turn.cost_usd == 0.37
    posts = {p: b for m, p, b, _ in server.log if m == "POST"}
    assert posts["/v1/sessions"]["vault_ids"] == ["vlt_1"]
    assert posts["/v1/sessions"]["budget"]["max_list_cost"] == {"amount": "1000", "currency": "USD"}
    assert posts["/v1/environments"]["config"]["networking"]["allow_mcp_servers"] is True
    agent.archive(session_id)
    assert server.sessions[session_id]["archived"]
    incident.ManagedIncidents("sk-ant-test", store, settings).create(issue(12), 10.0)
    assert sum(1 for m, p, *_ in server.log if m == "POST" and p == "/v1/agents") == 1  # the agent is reused
