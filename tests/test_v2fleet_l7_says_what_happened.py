"""Review findings 21, 23 and 25: a command says what really happened.

21  `squad handoff` added every untracked file, so a key file nobody had ignored
    went to the remote; and a push that failed still said "pushed".
23  The edge typed a prompt and then reported it. When the report failed, the
    action was still waiting and the same words were typed again.
25  `mcp-hub send`, `focus` and `mute` exited 0 when the hub had refused, and
    `mute` wrote the refused mute into this machine's status file.

git runs on repositories in the test's own folder. Nothing here reaches a real
remote, the live hub or the live tmux socket.
"""
from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcp_hub import cli, edge

SQUAD = Path(__file__).resolve().parents[1] / "squad" / "squad"


# --- 21: handoff ------------------------------------------------------------

class Work:
    """One lane's checkout with a remote beside it."""

    def __init__(self, home: Path):
        self.home = home
        self.dir = home / "w-lane-a"
        self.remote = home / "remote.git"
        self.env = {
            "PATH": "/usr/bin:/bin", "HOME": str(home), "LANG": "C.UTF-8",
            "SQUAD_CONF": str(home / "squad.conf"),
            "SQUAD_STATE_DIR": str(home / "state"),
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@invalid",
        }
        (home / "squad.conf").write_text(
            f"lane-a|{self.dir}||--continue|squad\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", "--bare", str(self.remote)],
                       check=True, env=self.env)
        subprocess.run(["git", "init", "-q", "-b", "topic", str(self.dir)],
                       check=True, env=self.env)
        self.git("remote", "add", "origin", str(self.remote))
        (self.dir / "app.py").write_text("one\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "first")

    def git(self, *args, cwd=None, check=True):
        return subprocess.run(["git", *args], cwd=cwd or self.dir, env=self.env,
                              check=check, capture_output=True, text=True).stdout

    def handoff(self, *args):
        r = subprocess.run(["bash", str(SQUAD), "handoff", *args], env=self.env,
                           cwd=self.dir, capture_output=True, text=True,
                           timeout=60, stdin=subprocess.DEVNULL)
        return r.returncode, r.stdout + r.stderr

    def remote_branches(self):
        return self.git("for-each-ref", "--format=%(refname:short)",
                        "refs/heads", cwd=self.remote).split()

    def remote_files(self, branch):
        return self.git("ls-tree", "-r", "--name-only", branch,
                        cwd=self.remote).split()

    def break_remote(self):
        self.git("remote", "set-url", "origin", str(self.home / "gone.git"))


@pytest.fixture()
def work(tmp_path):
    return Work(tmp_path)


def test_handoff_does_not_push_an_untracked_file_nobody_agreed_to(work):
    (work.dir / "app.py").write_text("two\n", encoding="utf-8")
    (work.dir / "deploy.key").write_text("not for the remote\n", encoding="utf-8")
    code, out = work.handoff("lane-a")
    assert work.remote_branches() == [], "a file nobody was asked about was pushed"
    assert code == 1, out
    assert "deploy.key" in out, "the files it would have added are not named"
    assert "--yes" in out
    assert work.git("branch", "--show-current").strip() == "topic", (
        "it stopped, yet the checkout had already been moved")
    assert work.git("diff", "--cached", "--name-only") == ""


def test_handoff_with_a_yes_takes_the_untracked_files_along(work):
    (work.dir / "new.py").write_text("n\n", encoding="utf-8")
    code, out = work.handoff("lane-a", "--yes")
    assert code == 0, out
    assert "new.py" in out, "a yes is not a reason to stop naming them"
    [branch] = work.remote_branches()
    assert branch.startswith("wip/lane-a-")
    assert "new.py" in work.remote_files(branch)
    assert f"WIP pushed on {branch}" in out


def test_the_yes_works_without_naming_the_agent(work):
    (work.dir / "new.py").write_text("n\n", encoding="utf-8")
    code, out = work.handoff("--yes")
    assert code == 0, out
    assert len(work.remote_branches()) == 1


def test_a_handoff_flag_it_does_not_know_stops_it(work):
    (work.dir / "app.py").write_text("two\n", encoding="utf-8")
    code, out = work.handoff("lane-a", "--yse")
    assert code == 1, out
    assert "--yse" in out
    assert work.remote_branches() == []


def test_changes_to_tracked_files_need_no_yes(work):
    (work.dir / "app.py").write_text("two\n", encoding="utf-8")
    code, out = work.handoff("lane-a")
    assert code == 0, out
    [branch] = work.remote_branches()
    assert work.git("show", f"{branch}:app.py", cwd=work.remote) == "two\n"


def test_an_ignored_file_is_neither_asked_about_nor_pushed(work):
    (work.dir / ".gitignore").write_text("*.key\n", encoding="utf-8")
    work.git("add", ".gitignore")
    work.git("commit", "-q", "-m", "ignore keys")
    (work.dir / "deploy.key").write_text("x\n", encoding="utf-8")
    (work.dir / "app.py").write_text("two\n", encoding="utf-8")
    code, out = work.handoff("lane-a")
    assert code == 0, out
    assert "deploy.key" not in work.remote_files(work.remote_branches()[0])


def test_a_clean_checkout_whose_push_fails_does_not_say_pushed(work):
    work.break_remote()
    code, out = work.handoff("lane-a")
    assert code == 1, out
    assert "clean — pushed" not in out
    assert "NOT pushed" in out
    assert "gone.git" in out, "git's own reason was thrown away"


def test_a_clean_checkout_that_pushes_says_so(work):
    code, out = work.handoff("lane-a")
    assert code == 0, out
    assert "lane-a: clean — pushed topic" in out
    assert work.remote_branches() == ["topic"]


def test_a_checkout_on_no_branch_does_not_say_pushed(work):
    work.git("checkout", "-q", "--detach")
    code, out = work.handoff("lane-a")
    assert code == 1, out
    assert "clean — pushed" not in out
    assert "not on a branch" in out


def test_a_wip_push_that_fails_says_where_the_work_is(work):
    work.break_remote()
    (work.dir / "app.py").write_text("two\n", encoding="utf-8")
    code, out = work.handoff("lane-a")
    assert code == 1, out
    assert "WIP pushed" not in out
    branch = work.git("branch", "--show-current").strip()
    assert branch.startswith("wip/lane-a-")
    assert "NOT pushed" in out
    assert out.count(branch) >= 1, "it does not say which branch holds the work"
    assert work.git("show", "HEAD:app.py") == "two\n"


def test_work_that_could_not_be_committed_is_not_followed_by_a_push(work):
    hook = work.dir / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    (work.dir / "app.py").write_text("two\n", encoding="utf-8")
    code, out = work.handoff("lane-a")
    assert code == 1 and "could not be committed" in out, out
    assert work.remote_branches() == []
    assert "WIP pushed" not in out


# --- 23: typed once ---------------------------------------------------------

BOX = ("● done, all green\n\n❯ \n"
       "  ⏵⏵ bypass permissions on (shift+tab to cycle)\n")


class Pane:
    """A lane's terminal. `typed` is every key it was sent, in order."""

    def __init__(self, die_after=None):
        self.typed: list[str] = []
        self.die_after = die_after

    def __call__(self, argv):
        if "send-keys" in argv:
            self.typed.append(argv[-1])
            if self.die_after == argv[-1]:
                raise KeyboardInterrupt("the edge was stopped here")
            return 0, ""
        if "capture-pane" in argv:
            # A submitted message is a line above the box, as claude shows it.
            sent = [k for k, nxt in zip(self.typed, self.typed[1:], strict=False)
                    if nxt == "Enter"]
            return 0, "".join(f"> {k}\n" for k in sent) + BOX
        return 0, ""


class Hub:
    """One seat's actions. `fail_reports` reports are lost before they land."""

    def __init__(self, *actions, fail_reports=0):
        self.actions = [{"status": "pending", **a} for a in actions]
        self.fail_reports = fail_reports
        self.reports: list[tuple[int, dict]] = []

    def pull_seats(self, machine):
        return [{"identity": "lane-a", "machine": machine,
                 "spec": {"substrate": "lane"}}]

    def pull_seat_actions(self, seat):
        return [dict(a) for a in self.actions]

    def report_seat_action(self, seat, action_id, report):
        if self.fail_reports:
            self.fail_reports -= 1
            raise RuntimeError("hub 502")
        self.reports.append((action_id, report))
        for a in self.actions:
            if a["id"] == action_id:
                a["status"] = report["status"]

    def seat_watched(self, seat):
        return False


def prompt(id_=7, text="run the suite"):
    return {"id": id_, "kind": "prompt", "args": {"text": text}}


@pytest.fixture()
def no_waiting(monkeypatch):
    monkeypatch.setattr(edge, "SEAT_SETTLE_SECONDS", 0)


def one_pass(hub, pane):
    return edge.seat_control_pass(hub, [], pane, machine="box-1")


@pytest.mark.usefixtures("no_waiting")
def test_a_prompt_whose_report_was_lost_is_typed_once():
    hub, pane = Hub(prompt(), fail_reports=1), Pane()
    out = one_pass(hub, pane)
    assert out["errors"], "the lost report was not mentioned"
    one_pass(hub, pane)
    one_pass(hub, pane)
    assert pane.typed == ["run the suite", "Enter"], "the prompt was typed twice"
    assert [(i, r["status"]) for i, r in hub.reports] == [(7, "done")], (
        "the hub was never told what the first pass did")


@pytest.mark.usefixtures("no_waiting")
def test_a_report_lost_for_several_passes_still_arrives():
    hub, pane = Hub(prompt(), fail_reports=3), Pane()
    for _ in range(5):
        one_pass(hub, pane)
    assert pane.typed == ["run the suite", "Enter"]
    assert len(hub.reports) == 1


@pytest.mark.usefixtures("no_waiting")
def test_an_escape_is_not_sent_twice_either():
    hub = Hub({"id": 3, "kind": "interrupt", "args": {}}, fail_reports=1)
    pane = Pane()
    one_pass(hub, pane)
    one_pass(hub, pane)
    assert pane.typed == ["Escape"]
    assert len(hub.reports) == 1


@pytest.mark.usefixtures("no_waiting")
def test_an_edge_stopped_while_typing_does_not_type_again():
    hub, pane = Hub(prompt()), Pane(die_after="run the suite")
    with pytest.raises(KeyboardInterrupt):
        one_pass(hub, pane)
    pane.die_after = None
    one_pass(hub, pane)
    assert pane.typed == ["run the suite"]
    [(id_, report)] = hub.reports
    assert (id_, report["status"]) == (7, "failed"), (
        "nobody knows whether it went in; only `failed` says look")
    assert "may have been typed" in report["observed"]["why"]


@pytest.mark.usefixtures("no_waiting")
def test_two_prompts_with_the_same_words_are_both_typed():
    hub, pane = Hub(prompt(7), prompt(8)), Pane()
    one_pass(hub, pane)
    assert pane.typed == ["run the suite", "Enter"] * 2
    assert [i for i, _ in hub.reports] == [7, 8]


@pytest.mark.usefixtures("no_waiting")
def test_nothing_is_typed_when_it_cannot_be_written_down(monkeypatch, tmp_path):
    (tmp_path / "a-file").write_text("", encoding="utf-8")
    monkeypatch.setenv("MCP_HUB_HELD_FILE", str(tmp_path / "a-file" / "held.json"))
    hub, pane = Hub(prompt()), Pane()
    one_pass(hub, pane)
    assert pane.typed == []
    assert [r["status"] for _, r in hub.reports] == ["refused"]


@pytest.mark.usefixtures("no_waiting")
def test_the_local_note_does_not_keep_the_words_or_the_screen(tmp_path):
    hub, pane = Hub(prompt(text="a private sentence"), fail_reports=1), Pane()
    one_pass(hub, pane)
    kept = "".join(f.read_text(encoding="utf-8")
                   for f in edge.held_lanes_path().parent.iterdir())
    assert '"7"' in kept or "/7" in kept, "the action was not noted at all"
    assert "a private sentence" not in kept
    assert "all green" not in kept


@pytest.mark.usefixtures("no_waiting")
def test_the_local_note_of_a_refusal_does_not_keep_the_screen_either():
    def pane(argv):
        return (1, "private words") if "capture-pane" in argv else (0, "")

    one_pass(Hub(prompt(), fail_reports=1), pane)
    kept = "".join(f.read_text(encoding="utf-8")
                   for f in edge.held_lanes_path().parent.iterdir())
    assert "could not capture" in kept, "the refusal was not noted at all"
    assert "private words" not in kept


@pytest.mark.usefixtures("no_waiting")
def test_a_note_goes_once_the_hub_has_the_report():
    hub, pane = Hub(prompt(), fail_reports=1), Pane()
    one_pass(hub, pane)
    one_pass(hub, pane)
    assert len(hub.reports) == 1
    # A hub that starts numbering again must not have its new 7 swallowed.
    fresh = Hub(prompt(7, "something new"))
    one_pass(fresh, pane)
    assert pane.typed[-2:] == ["something new", "Enter"]


@pytest.mark.usefixtures("no_waiting")
def test_a_hold_whose_report_was_lost_is_simply_recorded_again():
    hub = Hub({"id": 4, "kind": "hold", "args": {"until": 1}}, fail_reports=1)
    one_pass(hub, Pane())
    one_pass(hub, Pane())
    assert [(i, r["status"]) for i, r in hub.reports] == [(4, "done")]


# --- 25: the hub said no ----------------------------------------------------

SENT = "Message queued for 'b' (priority=normal; wake-batched — rides their next turn)."


@pytest.fixture()
def hub_says(monkeypatch):
    """The hub's answer to the next tool call, at the wire."""
    import contextlib

    said = {"text": "", "failed": False, "calls": []}

    class Session:
        def __init__(self, *_a):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def initialize(self):
            return None

        async def call_tool(self, tool, args):
            said["calls"].append((tool, args))
            return SimpleNamespace(
                content=[SimpleNamespace(text=said["text"], type="text")],
                isError=said["failed"])

    @contextlib.asynccontextmanager
    async def wire(*_a, **_k):
        try:
            yield None, None, None
        except Exception as exc:
            # As the real client does: whatever is raised inside it comes out
            # wrapped, and the wrapper's words are not the hub's.
            raise ExceptionGroup("unhandled errors in a TaskGroup", [exc]) from exc

    monkeypatch.setattr("mcp.ClientSession", Session)
    monkeypatch.setattr("mcp.client.streamable_http.streamablehttp_client", wire)
    monkeypatch.setattr(cli, "_with_agent_key", lambda _n: {})
    return said


def send():
    return cli.send_command(argparse.Namespace(
        hub_url="http://hub.invalid/mcp", from_agent="a", to="b", message="hi",
        priority="normal", in_reply_to="", cwd=""))


def focus(off=False):
    return cli.focus_command(argparse.Namespace(
        hub_url="http://hub.invalid/mcp", agent="a", minutes=30, off=off,
        reason="", cwd=""))


def mute(state="muted"):
    return cli.mute_command(argparse.Namespace(
        hub_url="http://hub.invalid/mcp", agent="a", squad="sq", state=state))


NO = [
    ("REFUSED: 'a' is keyed and this call did not prove it.", False),
    ("Invalid priority 'x'. Use one of: ['low', 'normal', 'urgent'].", False),
    ("Error executing tool: database is locked", True),
    ("", False),
]


@pytest.mark.parametrize("call", [send, focus, mute], ids=["send", "focus", "mute"])
@pytest.mark.parametrize("text,failed", NO, ids=["refused", "invalid", "error", "empty"])
def test_a_no_from_the_hub_is_exit_1(hub_says, capsys, call, text, failed):
    hub_says.update(text=text, failed=failed)
    assert call() == 1
    out = capsys.readouterr()
    assert hub_says["calls"], "the hub was not asked"
    assert text in out.err, "the hub's reason did not reach the person"
    assert out.out == "", "a refusal was printed as a result"


@pytest.mark.parametrize("call,text", [
    (send, SENT),
    (send, "Message sent to 'b' (priority=urgent)."),
    (focus, "Focus on for 'a': 30m, until 12:00."),
    (lambda: focus(off=True), "Focus off for 'a' — wakes resume immediately."),
    (mute, "Squad 'sq' muted for 'a'."),
    (lambda: mute("hearing"), "Squad 'sq' unmuted for 'a'."),
], ids=["queued", "sent", "focus", "focus-off", "mute", "unmute"])
def test_a_yes_from_the_hub_is_exit_0(hub_says, capsys, call, text):
    hub_says["text"] = text
    assert call() == 0
    assert text in capsys.readouterr().out


def test_a_tool_that_failed_is_a_no_whatever_it_says(hub_says):
    hub_says.update(text=SENT, failed=True)
    assert send() == 1


def test_focusing_a_name_the_hub_does_not_know_is_a_no(hub_says):
    hub_says["text"] = "No such agent 'a' — register() first."
    assert focus() == 1


def test_a_refused_mute_leaves_the_status_file_alone(hub_says):
    f = cli._status_cache_path("a")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"squads": ["sq"], "muted": []}), encoding="utf-8")
    hub_says["text"] = "'a' is not in squad 'sq' — currently in no squads."
    assert mute() == 1
    assert json.loads(f.read_text(encoding="utf-8"))["muted"] == [], (
        "the panel would show a mute the hub never made")


@pytest.mark.parametrize("tool,args,call", [
    ("send", {"from_agent": "a", "to": "b", "message": "x"}, send),
    ("focus", {"agent_name": "a", "minutes": 30}, focus),
    ("mute_squad", {"name": "a", "squad": "sq", "muted": True}, mute),
])
async def test_the_real_hubs_yes_is_read_as_a_yes(tmp_path, hub_says, tool, args, call):
    """The words above are copies. If the hub's own ever change, this is what
    goes red, not a lane whose every send reports a failure."""
    import asyncio

    from mcp_hub.server import create_server

    srv = create_server(db_path=str(tmp_path / "h.db"))

    async def ask(name, a):
        return str(await srv._tool_manager.call_tool(name, a))

    for n in ("a", "b"):
        await ask("register", {"name": n, "project": "p", "squads": "sq"})
    hub_says["text"] = await ask(tool, args)
    assert await asyncio.to_thread(call) == 0, hub_says["text"]


# --- the tests themselves ---------------------------------------------------

def test_no_test_writes_this_machines_own_list_of_held_lanes():
    real = Path.home() / ".mcp-hub"
    assert real not in edge.held_lanes_path().parents
