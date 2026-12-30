"""Review findings 13 to 16: a hold holds, a clean stop is clean, a stop sticks.

13  One failed hub read emptied the local list of holds, so a held lane read as
    released and squad could start it again.
14  Squad called a stop "at its turn boundary" because a stamp file existed. It
    never looked whether the lane was working, so it could end a live turn, and
    it told an idle lane its turn was lost. A parked lane got the hard stop it
    is exempt from.
15  Any other action on a seat cancelled a hold still waiting for the edge.
16  A stop by hand was undone: by the release pass, by the edge when the hub
    could not be told, by the supervisor, and for every lane after `squad down`.
    A release that could not start its lane forgot the lane.

The squad tests run the shipped script on a tmux and a hub cli that are stubs in
the test's own folder, never on the live socket or the live hub.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from mcp_hub import edge
from tests.test_seat_control_plane import (  # noqa: F401  (client is a fixture)
    _act,
    _machine,
    _mh,
    _seat,
    client,
)

SQUAD = Path(__file__).resolve().parents[1] / "squad" / "squad"
needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")

FOOTER = "  ⏵⏵ bypass permissions on (shift+tab to cycle)\n"
IDLE = "● done, all green\n\n❯ \n" + FOOTER
WORKING = "● running the suite\n✻ Nucleating… (12s · ↓ 1k tokens)\n\n❯ \n" + FOOTER
DIALOG = "● Bash(rm build)\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"


# --- 13: a read that failed is not a release --------------------------------

class HoldApi:
    """The hub as the edge sees it. `broken` names what does not answer."""

    def __init__(self, lanes=(), actions=None, broken=()):
        self.lanes = list(lanes)
        self.actions = actions or {}
        self.broken = set(broken)

    def pull_seats(self, machine):
        if "seats" in self.broken:
            raise RuntimeError("hub 500")
        return [{"identity": n, "machine": machine,
                 "spec": {"substrate": "lane"}} for n in self.lanes]

    def pull_seat_actions(self, seat):
        if seat in self.broken:
            raise RuntimeError("hub 500")
        return self.actions.get(seat, [])

    def report_seat_action(self, seat, action_id, report):
        for a in self.actions.get(seat, []):
            if a["id"] == action_id:
                a["status"] = report["status"]

    def seat_watched(self, seat):
        return False


def hold_row(cond="window resets 18:00", until_in=3600.0, id_=1):
    return {"id": id_, "kind": "hold", "status": "done",
            "requested_at": time.time() - 60,
            "args": {"until": time.time() + until_in,
                     "release_condition": cond, "reason": "over share"}}


def release_row(id_=2):
    return {"id": id_, "kind": "release", "status": "done", "args": {}}


@pytest.fixture()
def mirror(tmp_path, monkeypatch):
    f = tmp_path / "held-lanes.json"
    monkeypatch.setenv("MCP_HUB_HELD_FILE", str(f))
    return f


def edge_pass(api, placements=()):
    return edge.seat_control_pass(
        api, [{"seat": s, "desired": d} for s, d in placements],
        lambda argv: (0, "pane"), machine="box-1")


def held_in(mirror):
    return json.loads(mirror.read_text(encoding="utf-8"))["held"]


def test_the_seat_list_failing_keeps_the_holds_already_known(mirror):
    acts = {"lane-a": [hold_row("mine")], "lane-b": [hold_row("b's")]}
    edge_pass(HoldApi(["lane-a", "lane-b"], acts))
    assert set(held_in(mirror)) == {"lane-a", "lane-b"}

    out = edge_pass(HoldApi(["lane-a", "lane-b"], acts, broken={"seats"}))
    assert any("lane discovery" in e for e in out["errors"])
    assert set(held_in(mirror)) == {"lane-a", "lane-b"}, (
        "a hub that did not answer read as every hold released")
    assert held_in(mirror)["lane-a"]["release_condition"] == "mine"
    assert out["held"] == ["lane-a", "lane-b"]


def test_one_seats_failed_read_keeps_that_seats_hold(mirror):
    acts = {"lane-a": [hold_row()], "lane-b": [hold_row()]}
    edge_pass(HoldApi(["lane-a", "lane-b"], acts))
    acts["lane-b"].append(release_row())
    edge_pass(HoldApi(["lane-a", "lane-b"], acts, broken={"lane-a"}))
    assert set(held_in(mirror)) == {"lane-a"}, (
        "lane-a could not be read and is still held; lane-b was released")


def test_a_placed_seats_failed_read_keeps_its_hold_too(mirror):
    acts = {"seat-p": [hold_row()]}
    edge_pass(HoldApi([], acts), [("seat-p", "running")])
    edge_pass(HoldApi([], acts, broken={"seat-p"}), [("seat-p", "running")])
    assert set(held_in(mirror)) == {"seat-p"}


def test_a_kept_hold_survives_more_than_one_failed_pass(mirror):
    acts = {"lane-a": [hold_row()]}
    edge_pass(HoldApi(["lane-a"], acts))
    for broken in ("seats", "lane-a", "seats"):
        edge_pass(HoldApi(["lane-a"], acts, broken={broken}))
    assert set(held_in(mirror)) == {"lane-a"}


def test_a_kept_hold_ends_at_its_own_expiry(mirror):
    now = time.time()
    edge.write_held_mirror({
        "lane-a": {"until": now - 1, "held_at": now - 900},
        "lane-b": {"until": now + 900, "held_at": now - 900}})
    edge_pass(HoldApi(["lane-a", "lane-b"], broken={"seats"}))
    assert set(held_in(mirror)) == {"lane-b"}


def test_a_hold_seen_released_is_gone_even_when_the_seat_list_fails(mirror):
    """The placed seat WAS read this pass, and it says released."""
    acts = {"seat-p": [hold_row()], "lane-a": [hold_row()]}
    placed = [("seat-p", "running")]
    edge_pass(HoldApi(["lane-a"], acts), placed)
    acts["seat-p"].append(release_row())
    edge_pass(HoldApi(["lane-a"], acts, broken={"seats"}), placed)
    assert set(held_in(mirror)) == {"lane-a"}


def test_a_lane_the_hub_no_longer_lists_is_not_kept(mirror):
    acts = {"lane-a": [hold_row()], "lane-b": [hold_row()]}
    edge_pass(HoldApi(["lane-a", "lane-b"], acts))
    edge_pass(HoldApi(["lane-b"], acts))
    assert set(held_in(mirror)) == {"lane-b"}


@pytest.mark.parametrize("text", ["{not json", "[]", '{"held": []}',
                                  '{"held": {"lane-a": "x", "lane-b": {"until": "x"}}}'])
def test_an_unreadable_earlier_list_keeps_nothing_and_stops_nothing(mirror, text):
    mirror.write_text(text, encoding="utf-8")
    acts = {"seat-p": [hold_row()]}
    edge_pass(HoldApi([], acts, broken={"seats"}), [("seat-p", "running")])
    assert set(held_in(mirror)) == {"seat-p"}


# --- the rig for squad ------------------------------------------------------

class Rig:
    """squad's own script on a stub tmux and a stub hub cli.

    A lane is up while `up/<lane>` exists. Its screen is `screen/<lane>`, and
    `screen/<lane>.next` replaces it after one look. `hub-rows` is what
    `placements list` prints; without that file the hub does not answer.
    """

    def __init__(self, home: Path, lanes=("lane-a",), args="--continue"):
        self.home = home
        self.lanes = list(lanes)
        for d in (".mcp-hub", "up", "screen", "boundary", "bin", "state"):
            (home / d).mkdir(exist_ok=True)
        for n in lanes:
            (home / f"w-{n}").mkdir(exist_ok=True)
        (home / "squad.conf").write_text("".join(
            f"{n}|{home}/w-{n}||{args}|squad\n" for n in lanes), encoding="utf-8")
        (home / "pace.json").write_text('{"mode": "TURBO"}', encoding="utf-8")
        (home / "hub-rows").write_text("", encoding="utf-8")
        self._stub("tmux", f'''#!/bin/bash
H={home}
echo "$*" >> $H/tmux.log
verb=""; t=""; s=""; prev=""
for x in "$@"; do
  case "$prev" in -t) t="${{x#=}}" ;; -s) s="$x" ;; -L) prev=""; continue ;; esac
  case "$x" in
    has-session|display-message|capture-pane|kill-session|kill-server|new-session|list-clients)
      [ -n "$verb" ] || verb="$x" ;;
  esac
  prev="$x"
done
case "$verb" in
  has-session)     [ -e "$H/up/$t" ] ;;
  display-message) [ -e "$H/up/$t" ] && echo node; exit 0 ;;
  capture-pane)
    [ -e "$H/up/$t" ] || exit 1
    cat "$H/screen/$t" 2>/dev/null
    [ -e "$H/screen/$t.next" ] && mv "$H/screen/$t.next" "$H/screen/$t"
    exit 0 ;;
  kill-session)    rm -f "$H/up/$t" ;;
  kill-server)     rm -f "$H"/up/* ;;
  new-session)     [ -e "$H/no-new-session" ] && exit 1; touch "$H/up/$s" ;;
  *) exit 0 ;;
esac
''')
        self._stub("mcp-hub", f'''#!/bin/bash
H={home}
echo "$*" >> $H/hub.log
case "$1 $2" in
  "squads members") printf '%s\\n' {" ".join(lanes)} ;;
  "placements list")
    [ -e $H/hub-rows ] || {{ echo "hub unreachable at http://stub" >&2; exit 1; }}
    cat $H/hub-rows ;;
  "placements set") [ -e $H/hub-rows ] || exit 1 ;;
esac
exit 0
''')
        for n in lanes:
            self.up(n)

    def _stub(self, name, text):
        p = self.home / "bin" / name
        p.write_text(text, encoding="utf-8")
        p.chmod(0o755)

    # what is true on the box
    def up(self, lane="lane-a", up=True):
        f = self.home / "up" / lane
        f.touch() if up else f.unlink(missing_ok=True)

    def is_up(self, lane="lane-a"):
        return (self.home / "up" / lane).exists()

    def screen(self, first, then=None, lane="lane-a"):
        (self.home / "screen" / lane).write_text(first, encoding="utf-8")
        if then is not None:
            (self.home / "screen" / f"{lane}.next").write_text(then, encoding="utf-8")

    def stamp(self, lane="lane-a"):
        self._stampfile(lane).write_text('{"reached_at": 1}', encoding="utf-8")

    def stamped(self, lane="lane-a"):
        return self._stampfile(lane).exists()

    def _stampfile(self, lane):
        return self.home / "boundary" / f"{lane}.json"

    def hold(self, lane="lane-a", held_ago=60.0, **extra):
        self.holds({lane: {"until": time.time() + 3600,
                           "held_at": time.time() - held_ago,
                           "release_condition": "window resets at 18:00", **extra}})

    def holds(self, held):
        (self.home / "held.json").write_text(json.dumps(
            {"generated": time.time(), "held": held}), encoding="utf-8")

    def flag(self, kind, lane="lane-a"):
        return self.home / ".mcp-hub" / f"{kind}-{lane}"

    def placed(self, *rows):
        (self.home / "hub-rows").write_text("".join(
            f"{pid:<14} {seat:<30} {'box-1':<16} "
            f"want {(want or ['running'])[0]:<9} saw running   converged\n"
            for pid, seat, *want in rows), encoding="utf-8")

    def hub_down(self):
        (self.home / "hub-rows").unlink()

    def hub_calls(self, *head):
        log = self.home / "hub.log"
        calls = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        return [c for c in calls if c.startswith(" ".join(head))]

    # running squad
    def _run(self, argv):
        return subprocess.run(
            argv, capture_output=True, text=True, timeout=120,
            env={"PATH": f"{self.home}/bin:/usr/bin:/bin", "HOME": str(self.home),
                 "SQUAD_CONF": str(self.home / "squad.conf"),
                 "MCP_HUB_HELD_FILE": str(self.home / "held.json"),
                 "MCP_HUB_HOLD_BOUNDARY_DIR": str(self.home / "boundary"),
                 "MCP_HUB_STATE_DIR": str(self.home / "state"),
                 "MCP_HUB_PACE_URL": f"file://{self.home}/pace.json",
                 "LANG": "C.UTF-8"})

    def call(self, snippet, *, stub_start=True):
        """Run a piece of squad with everything before its verbs in scope."""
        head = SQUAD.read_text(encoding="utf-8").split(
            '\ncase "${1:-help}" in', 1)[0]
        assert "hold_enforce_one()" in head, "extraction boundary moved"
        stubs = "launch_agent_cmd() { :; }\nwait_shell_ready() { :; }\n"
        script = self.home / "_head.sh"
        script.write_text(head + "\n" + (stubs if stub_start else "")
                          + snippet + "\n", encoding="utf-8")
        return self._run(["bash", str(script)])

    def verb(self, *argv):
        """A real verb of a copy with no .venv beside it, so no real hub cli."""
        dst = self.home / "checkout" / "squad" / "squad"
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SQUAD, dst)
        return self._run(["bash", str(dst), *argv])


@pytest.fixture()
def rig(tmp_path):
    return Rig(tmp_path)


# --- 14: a clean stop is clean, and only a lost turn is called lost ---------

@needs_jq
@pytest.mark.parametrize("busy", [WORKING, DIALOG], ids=["working", "a dialog open"])
def test_a_stamp_does_not_stop_a_lane_that_is_working_again(rig, busy):
    rig.hold()
    rig.stamp()
    rig.screen(busy)
    p = rig.call("hold_enforce_one lane-a")
    assert rig.is_up(), "a working turn was ended and reported as a clean stop"
    assert "mid-turn" in p.stdout
    assert not rig.stamped(), "the stamp belongs to a turn that is over"


@needs_jq
def test_a_working_lane_past_the_ten_minutes_is_told_its_turn_is_lost(rig):
    """The hard stop still falls, with the true words, stamp or no stamp."""
    rig.hold(held_ago=1200)
    rig.stamp()
    rig.screen(WORKING)
    p = rig.call("hold_enforce_one lane-a")
    assert not rig.is_up()
    assert "TURN IS LOST" in p.stderr


@needs_jq
@pytest.mark.parametrize("held_ago", [60, 1200])
def test_an_idle_lane_with_no_stamp_is_stopped_cleanly(rig, held_ago):
    rig.hold(held_ago=held_ago)
    rig.screen(IDLE)
    p = rig.call("hold_enforce_one lane-a")
    assert not rig.is_up(), "an idle lane never writes a stamp; it waits for nothing"
    assert "LOST" not in p.stdout + p.stderr, "no turn was running"
    assert rig.flag("hold-stopped").exists()


@needs_jq
def test_one_idle_look_is_not_enough(rig):
    """Between two tool calls a screen can look idle for a moment."""
    rig.hold()
    rig.screen(IDLE, then=WORKING)
    rig.call("hold_enforce_one lane-a")
    assert rig.is_up()


@needs_jq
def test_a_screen_nobody_can_read_leaves_the_stamp_in_charge(rig):
    rig.hold()
    rig.screen("something this script has never seen\n")
    p = rig.call("hold_enforce_one lane-a")
    assert rig.is_up() and "mid-turn" in p.stdout
    rig.stamp()
    p = rig.call("hold_enforce_one lane-a")
    assert not rig.is_up() and "turn boundary" in p.stdout


@needs_jq
@pytest.mark.parametrize("door", ["hold_enforce_pass", "hold_enforce_one lane-a"])
def test_a_parked_lane_is_never_hard_stopped(rig, door):
    """Both doors: the pass reads a cached copy of the holds, one lane doesn't."""
    rig.hold(held_ago=3600, kind="hibernation", owner="hibernate")
    rig.screen(WORKING)
    p = rig.call(door)
    assert rig.is_up(), "a parked lane somebody woke lost its turn"
    assert "LOST" not in p.stderr
    assert "parked" in p.stdout


@needs_jq
@pytest.mark.parametrize("door", ["hold_enforce_pass", "hold_enforce_one lane-a"])
def test_a_brake_is_still_hard_stopped(rig, door):
    rig.hold(held_ago=3600, kind="brake", owner="brake")
    rig.screen(WORKING)
    p = rig.call(door)
    assert not rig.is_up()
    assert "TURN IS LOST" in p.stderr and "window resets at 18:00" in p.stderr


@needs_jq
def test_a_parked_lane_that_goes_idle_is_stopped(rig):
    rig.hold(held_ago=3600, kind="hibernation", owner="hibernate")
    rig.screen(IDLE)
    rig.call("hold_enforce_pass")
    assert not rig.is_up()


# --- 15: only a hold or a release replaces a waiting hold or release --------

def _waiting(client, machine):  # noqa: F811
    r = client.get("/api/v1/seats/seat-a/actions", headers=_mh(machine))
    assert r.status_code == 200, r.text
    return {a["kind"] for a in r.json()["actions"] if a["status"] == "pending"}


def _ask(client, kind):  # noqa: F811
    args = {"hold": {"until": time.time() + 3600, "release_condition": "18:00"},
            "prompt": {"text": "status?"}}.get(kind, {})
    r = _act(client, kind=kind, **args)
    assert r.status_code == 201, r.text


@pytest.mark.parametrize(("asked", "left"), [
    (["hold", "prompt"], {"hold", "prompt"}),
    (["hold", "interrupt"], {"hold", "interrupt"}),
    (["release", "prompt"], {"release", "prompt"}),
    (["prompt", "hold"], {"hold", "prompt"}),
    (["hold", "prompt", "interrupt"], {"hold", "interrupt"}),
    (["hold", "release"], {"release"}),
    (["release", "hold"], {"hold"}),
    (["hold", "prompt", "release"], {"prompt", "release"}),
    (["prompt", "interrupt"], {"interrupt"}),
], ids=" then ".join)
def test_what_still_waits_after_each_ask(client, asked, left):  # noqa: F811
    m = _machine(client)
    _seat(client)
    for kind in asked:
        _ask(client, kind)
    assert _waiting(client, m) == left


# --- 16: a stop sticks, and a release does not lose its lane ----------------

@needs_jq
def test_a_stop_by_hand_outlives_the_hold_that_stopped_the_lane(rig):
    """The whole sequence: held, stopped, stopped by hand, hold over."""
    rig.up(up=False)
    rig.flag("hold-stopped").touch()
    rig.verb("stop", "lane-a")
    assert not rig.flag("hold-stopped").exists(), "stop left the hold's flag behind"
    rig.holds({})
    rig.call("hold_release_pass")
    assert not rig.is_up()
    assert rig.flag("want-down").exists()


@needs_jq
def test_a_release_respects_a_stop_by_hand(rig):
    rig.up(up=False)
    rig.holds({})
    rig.flag("hold-stopped").touch()
    rig.flag("want-down").touch()
    p = rig.call("hold_release_pass")
    assert not rig.is_up(), "the hold ended, the stop by hand did not"
    assert "stopped by hand" in p.stdout
    assert rig.flag("want-down").exists()
    assert not rig.flag("hold-stopped").exists()


@needs_jq
def test_a_release_that_cannot_start_the_lane_tries_again(rig):
    rig.up(up=False)
    rig.holds({})
    rig.flag("hold-stopped").touch()
    (rig.home / "no-new-session").touch()
    p = rig.call("hold_release_pass; echo 'THE PASS WENT ON'")
    assert not rig.is_up()
    assert rig.flag("hold-stopped").exists(), "the lane was forgotten"
    assert "THE PASS WENT ON" in p.stdout
    assert "lane-a" in p.stderr and "next pass" in p.stderr

    (rig.home / "no-new-session").unlink()
    rig.call("hold_release_pass")
    assert rig.is_up()
    assert not rig.flag("hold-stopped").exists()


@needs_jq
def test_one_lane_that_cannot_start_does_not_cost_the_next_one(tmp_path):
    rig = Rig(tmp_path, ("lane-a", "lane-b"))
    rig.holds({})
    for n in rig.lanes:
        rig.up(n, up=False)
        rig.flag("hold-stopped", n).touch()
    shutil.rmtree(rig.home / "w-lane-a")
    rig.call("hold_release_pass")
    assert rig.flag("hold-stopped", "lane-a").exists()
    assert rig.is_up("lane-b"), "the rest of the pass was lost"


def test_a_stop_the_hub_was_not_told_about_says_so(rig):
    rig.hub_down()
    p = rig.verb("stop", "lane-a")
    assert not rig.is_up(), "the local stop is what the person is watching"
    assert "stopped lane-a" in p.stdout
    assert "lane-a" in p.stderr and "hub" in p.stderr, "a stop that may not stick was silent"


def test_a_lane_with_no_placement_stays_quiet(rig):
    p = rig.verb("stop", "lane-a")
    assert not rig.is_up()
    assert p.stderr == ""


def test_the_supervisor_starts_nothing_while_the_hub_cannot_be_read(rig):
    rig.up(up=False)
    rig.flag("supervise").touch()
    rig.hub_down()
    p = rig.call("supervise_pass")
    assert not rig.is_up(), "it may be the edge's lane; nobody could say"
    assert "hub" in p.stdout + p.stderr

    (rig.home / "hub-rows").touch()
    rig.call("supervise_pass")
    assert rig.is_up(), "read, and nothing is placed"


def test_down_is_a_stop_for_every_lane(tmp_path):
    rig = Rig(tmp_path, ("lane-a", "lane-b", "lane-c"))
    rig.up("lane-c", up=False)
    rig.placed(("pl-a", "lane-a"), ("pl-b", "lane-b", "stopped"),
               ("pl-c", "lane-c"), ("pl-x", "elsewhere"))
    rig.flag("hold-stopped", "lane-c").touch()
    rig.flag("supervise", "lane-b").touch()
    p = rig.verb("down")
    assert p.returncode == 0, p.stderr
    assert not any(rig.is_up(n) for n in rig.lanes)
    assert all(rig.flag("want-down", n).exists() for n in rig.lanes)
    assert not rig.flag("hold-stopped", "lane-c").exists()
    assert sorted(rig.hub_calls("placements set")) == [
        "placements set pl-a stopped", "placements set pl-c stopped"]
    assert len(rig.hub_calls("placements list")) == 1, "one question, not one per lane"

    rig.placed()
    rig.call("supervise_pass")
    assert not rig.is_up("lane-b"), "the supervisor brought it back"


def test_down_with_no_hub_still_goes_down_and_says_so_once(tmp_path):
    rig = Rig(tmp_path, ("lane-a", "lane-b"))
    rig.hub_down()
    p = rig.verb("down")
    assert not any(rig.is_up(n) for n in rig.lanes)
    assert p.stderr.count("hub") >= 1
    assert len([ln for ln in p.stderr.splitlines() if ln.startswith("!!")]) == 1


def test_down_leaves_a_container_seat_to_its_own_verbs(tmp_path):
    """`down` closes tmux. A container keeps running, so it isn't stopped."""
    rig = Rig(tmp_path, ("lane-a",))
    with open(rig.home / "squad.conf", "a", encoding="utf-8") as f:
        f.write(f"boxed|{rig.home}||@docker:c1|squad\n")
    rig.placed(("pl-a", "lane-a"), ("pl-b", "boxed"))
    rig.verb("down")
    assert rig.hub_calls("placements set") == ["placements set pl-a stopped"]
    assert not rig.flag("want-down", "boxed").exists()


def test_up_takes_back_what_down_did_and_no_more(tmp_path):
    """`up` starts no faculty lane, so `down` must not leave its mark on one."""
    rig = Rig(tmp_path, ("lane-a", "watched", "parked"))
    conf = rig.home / "squad.conf"
    rows = conf.read_text(encoding="utf-8").splitlines()
    conf.write_text("".join(
        (r if r.startswith("lane-a") else r.replace("|squad", "|faculty")) + "\n"
        for r in rows), encoding="utf-8")
    rig.placed(("pl-w", "watched"))
    rig.up("parked", up=False)
    rig.flag("want-down", "parked").touch()          # stopped by hand, earlier
    rig.verb("down")
    assert rig.flag("want-down", "watched").exists()
    rig._stub("sleep", "#!/bin/bash\nexit 0\n")
    rig.verb("up")
    assert rig.is_up("lane-a")
    assert not rig.is_up("watched"), "up still starts no faculty lane"
    assert not rig.flag("want-down", "watched").exists()
    assert rig.hub_calls("placements set")[-1] == "placements set pl-w running"
    assert rig.flag("want-down", "parked").exists(), "that stop was not down's"


def test_a_restart_by_hand_ends_the_stop_by_hand(rig):
    """Or the next hold would leave the lane down when it ends."""
    rig.flag("want-down").touch()
    rig._stub("sleep", "#!/bin/bash\nexit 0\n")
    rig.verb("restart", "lane-a")
    assert rig.is_up()
    assert not rig.flag("want-down").exists()
