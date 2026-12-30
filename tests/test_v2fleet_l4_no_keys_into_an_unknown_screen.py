"""Review finding 20: nothing automatic types into a screen it does not know.

`classify_text` answers "idle" for every screen it has no pattern for. heal
typed, pressed Enter and relaunched on that answer, and the edge's prompt asked
nothing at all. TRUST is what Claude Code 2.1.356 really shows for a new folder
(captured 23 Dec 2026): its default is "No, exit", so one Enter ends the lane.

The rule is the one `compaction_safe_to_type` already had: claude's own footer
is on the screen and no question is, asked before the text goes in and again
before Enter. The edge also types into a lane that is mid-turn, on purpose:
claude queues it.
"""
from __future__ import annotations

import json
import subprocess

import pytest

from mcp_hub import injections
from mcp_hub.edge import realize_seat_action
from tests.test_compaction_detect_and_ask import SAFE_PANE
from tests.test_v2fleet_r5_falsifiers import DIALOG_SCREEN, IDLE_SCREEN, NUDGE_MARK, SQUAD, Fleet

TRUST = ("─" * 60 + "\n Trust this folder?\n /home/me/new\n"
         " Files here can run code without asking. Learn more\n"
         " ❯ No, exit\n   Yes, I trust this folder\n enter to confirm · esc to cancel\n")
UNKNOWN = "● ready\n\n Which colour?\n ❯ Blue\n   Red\n ↑/↓ to choose\n"
WORKING = ("● Bash(ls)\n\n✻ Nucleating… (5s · ↓ 6 tokens)\n"
           "❯ \n  ⏵⏵ bypass permissions on (shift+tab to cycle)\n")
# claude's footer is still on these, but it is not what a key would reach.
LEFT = ("● done\n❯ \n  ⏵⏵ accept edits on (shift+tab to cycle)\n"
        "Resume this session with:\nclaude --resume 1234\nme@box:~$ \n")
UNDER = ("● Bash(ls)\n  ⏵⏵ accept edits on (shift+tab to cycle)\n"
         "Do you want to proceed?\n❯ 1. Yes\n")
SCREENS = pytest.mark.parametrize("screen", [TRUST, UNKNOWN], ids=["trust", "unknown"])


@pytest.fixture
def fleet(tmp_path):
    made = []

    def make(screen):
        f = Fleet(tmp_path / "fleet", {"lane-a": screen})
        made.append(f)
        # claude draws typed text in its box and keeps its footer last. The
        # terminal's own echo would put the text under the footer instead.
        tty = subprocess.check_output([f.real_tmux, "-L", f.sock, "display", "-p", "-t", "lane-a",
                                       "#{pane_tty}"], text=True, env=f.tenv).strip()
        subprocess.run(["stty", "-F", tty, "-echo"], check=True)
        return f
    yield make
    for f in made:
        f.close()


def _heal(f, *, online):
    (f.state / "status-lane-a.json").write_text(
        json.dumps({"online": online, "wakeable": False, "focus_until": 0}))
    p = f.squad("heal")
    assert p.returncode == 0, p.stderr[-400:]
    return p.stdout + p.stderr


def _open_trust_at(f, words):
    """The trust question opens right after the first tmux call that has `words`."""
    (f.tmp / "trust.txt").write_text("\033[2J\033[H" + TRUST)
    stub = f.bin / "tmux"
    stub.write_text(stub.read_text().replace(
        f'exec {f.real_tmux} "$@"\n',
        f'{f.real_tmux} "$@"; rc=$?\n'
        f'case " $* " in {words})\n'
        f'  cat {f.tmp / "trust.txt"} > '
        f'"$({f.real_tmux} -L {f.sock} display -p -t lane-a "#{{pane_tty}}")"; sleep 0.3 ;;\n'
        'esac\nexit $rc\n'))


def _count(f, what):
    p = f.state / f"heal-{what}-lane-a"
    return (p.read_text().strip() if p.exists() else "") or "0"


# --- heal ------------------------------------------------------------------

@SCREENS
@pytest.mark.parametrize("online", [False, True], ids=["nudge", "reconnect"])
def test_heal_types_nothing_into_a_screen_it_does_not_know(fleet, screen, online):
    f = fleet(screen)
    said = _heal(f, online=online) + _heal(f, online=online)
    assert f.lines(0, "SEND", "lane-a") == []
    assert f.ledger() == [], "a keystroke that never happened got a row"
    assert (_count(f, "nudges"), _count(f, "reconnects")) == ("0", "0"), "charged for nothing"
    assert not (f.state / "heal-flag-lane-a").exists(), "a strike for a nudge nobody sent"
    assert "lane-a: " in said and "deferring" in said


def test_heal_does_not_relaunch_over_a_screen_it_does_not_know(fleet):
    f = fleet(UNKNOWN)
    (f.state / "heal-flag-lane-a").touch()
    _heal(f, online=False)
    assert f.lines(0, "KILL") == [], "the question on that screen died with the session"
    assert f.lines(0, "SEND", "lane-a") == []


@pytest.mark.parametrize("online", [False, True], ids=["nudge", "reconnect"])
def test_heal_presses_no_enter_when_a_question_opens_after_the_text(fleet, online):
    f = fleet(IDLE_SCREEN)
    _open_trust_at(f, '*" send-keys "*"-l "*')
    said = _heal(f, online=online)
    sent = f.lines(0, "SEND", "lane-a")
    assert len(sent) == 1 and " -l " in sent[0], f"Enter answered the question: {sent}"
    assert "Enter NOT sent" in said
    assert "Trust this folder?" in f.capture("lane-a"), "the question never opened: proves nothing"


@pytest.mark.parametrize("online", [False, True], ids=["nudge", "reconnect"])
def test_a_question_that_opens_after_heals_first_look_costs_the_lane_nothing(fleet, online):
    """heal looks, asks who is in the pane, then looks again before typing."""
    f = fleet(IDLE_SCREEN)
    _open_trust_at(f, '*" list-clients "*')
    said = _heal(f, online=online)
    assert "NOT typing" in said, "heal's first look stopped it: proves nothing"
    assert f.lines(0, "SEND", "lane-a") == [] and f.ledger() == []
    assert "not delivered" not in said
    assert (_count(f, "nudges"), _count(f, "reconnects")) == ("0", "0"), "charged for nothing"
    assert not (f.state / "heal-flag-lane-a").exists(), "a strike for a nudge nobody sent"


@pytest.mark.parametrize("online,mark", [(False, NUDGE_MARK), (True, "/mcp reconnect hub")])
def test_heal_still_types_and_enters_at_an_idle_prompt(fleet, online, mark):
    f = fleet(IDLE_SCREEN)
    _heal(f, online=online)
    text, enter = f.lines(0, "SEND", "lane-a")
    assert mark in text and enter.endswith(" Enter")


ASKS = "● ready\n Which colour?\n ❯ Blue\n   Red\n "


@pytest.mark.parametrize("screen,state", [
    (TRUST, "waiting"), (DIALOG_SCREEN, "waiting"), (WORKING, "working"), (SAFE_PANE, "idle"),
    (TRUST.replace(" enter to confirm · esc to cancel\n", ""), "waiting"),
    (ASKS + "enter to confirm", "waiting"), (ASKS + "Enter to confirm", "waiting"),
    (ASKS + "esc to cancel", "waiting"), (ASKS + "Esc to cancel", "waiting")],
    ids=["trust", "permission", "working", "idle", "trust without its footer",
         "enter", "Enter", "esc", "Esc"])
def test_the_new_trust_question_shows_as_waiting(screen, state):
    fn = subprocess.run(["sed", "-n", "/^classify_text() {/,/^}/p", str(SQUAD)],
                        capture_output=True, text=True, check=True).stdout
    got = subprocess.run(["bash", "-c", fn + '\nclassify_text "$1"', "x", screen.rstrip("\n")],
                         capture_output=True, text=True, check=True).stdout
    assert got == state


# --- the edge --------------------------------------------------------------

class Seat:
    """A pane that shows `first` until text is typed, then `after`."""

    def __init__(self, first, after=None):
        self.screen, self.after, self.sent = first, after, []

    def __call__(self, cmd, cwd=None):  # noqa: ARG002
        if "send-keys" in cmd:
            self.sent.append(cmd[cmd.index("send-keys") + 1:])
            if "-l" in cmd and self.after is not None:
                self.screen = self.after
        return 0, self.screen if "capture-pane" in cmd else ""


def _prompt(seat):
    return realize_seat_action(
        {"kind": "prompt", "args": {"text": "hello lane"}},
        {"identity": "lane-a", "substrate": "tmux", "session": "lane-a"},
        seat, pause=lambda _s: None)


@pytest.mark.parametrize("screen", [TRUST, UNKNOWN, DIALOG_SCREEN, "", "me@box:~$ ", LEFT, UNDER],
                         ids=["trust", "unknown", "permission", "empty", "shell",
                              "claude has left", "question under the footer"])
def test_the_edge_types_nothing_into_a_screen_it_does_not_know(screen):
    seat = Seat(screen)
    out = _prompt(seat)
    assert seat.sent == [], "keys reached a screen nobody recognised"
    assert out["status"] == "refused" and "screen" in out["observed"]["why"]
    with pytest.raises(OSError):
        injections.read_rows()


def test_the_edge_presses_no_enter_when_a_question_opens_after_the_text():
    seat = Seat(IDLE_SCREEN, TRUST)
    out = _prompt(seat)
    assert len(seat.sent) == 1 and "Enter" not in seat.sent[0], seat.sent
    assert out["status"] == "failed" and "Enter was not sent" in out["observed"]["why"]
    assert "Trust this folder?" in out["pane_after"]


@pytest.mark.parametrize("screen", [IDLE_SCREEN, WORKING], ids=["idle", "working"])
def test_the_edge_still_prompts_a_lane_at_its_input_box(screen):
    seat = Seat(screen, "❯ hello lane\n" + screen)
    out = _prompt(seat)
    assert out["status"] == "done", out
    assert ["Enter"] in [s[-1:] for s in seat.sent]
