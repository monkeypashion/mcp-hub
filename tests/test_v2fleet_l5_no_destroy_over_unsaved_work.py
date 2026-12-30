"""Review finding 11: a seat is not destroyed over work that was not saved.

The edge ran harvest, verify and destroy whatever harvest answered, and the hub
recorded all three "done" as soon as the container was gone. So a memory export
that failed was followed by `docker rm -f` and written down as saved.

Now a failed harvest, or work in the container that is on no remote, stops the
destroy. The seat shows as `reclaim-stuck` with the reason. A forced reclaim
goes ahead and says so, and the hub never writes "done" for a harvest nobody
reported.

`World` runs the edge's own check for real, with sh and git, on a directory
that stands in for the container's work folder.
"""
from __future__ import annotations

import argparse
import inspect
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from mcp_hub import cli
from mcp_hub.edge import edge_apply
from mcp_hub.operator_api import OperatorApi
from tests.test_api_v1 import H, client  # noqa: F401  (client is a fixture)
from tests.test_placements_move import MoveApi, _move, _placement

WORK = "/home/seat/work"
IMG = "sha256:seatimage"


def git(cwd, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c",
                    "init.defaultBranch=main", "-C", str(cwd), *args],
                   check=True, capture_output=True)


class World:
    """One container `s-1` on a docker that answers as docker does."""

    def __init__(self, tmp: Path, running=True, export=(0, "exported 1 file(s)"),
                 roster="s-1 up\n"):
        self.work = tmp / "container-work"
        self.work.mkdir()
        self.state = "running" if running else "exited"
        self.finished = "2026-12-23T01:00:00Z"
        self.export = export          # one answer, or {workdir: answer}
        self.roster = roster
        self.check_answers = None     # replaces the real check's answer
        self.host_dirs_seen = True    # False: the daemon can't see our folder
        self.calls: list[list[str]] = []

    def ran(self, *head):
        return [c for c in self.calls if c[:len(head)] == list(head)]

    def exports(self):
        return [c for c in self.calls if "memory-export" in c]

    def _script(self, argv, mounts):
        if self.check_answers is not None:
            return self.check_answers
        out = []
        for a in argv:
            for dest, host in mounts.items():
                a = a.replace(dest, str(host))
            out.append(a)
        p = subprocess.run(["sh", *out], capture_output=True, text=True)
        return p.returncode, p.stdout + p.stderr

    def __call__(self, cmd, cwd=None):
        self.calls.append(list(cmd))
        up = self.state == "running"
        if cmd[:2] == ["docker", "ps"]:
            return 0, f"s-1\t{self.state}\n" if self.state else ""
        if cmd[:3] == ["docker", "image", "inspect"]:
            return 0, IMG
        if cmd[:2] == ["docker", "inspect"]:
            fmt = cmd[cmd.index("--format") + 1]
            for k, v in {"{{.Name}}": "/s-1", "{{.Image}}": IMG, "{{.Id}}": "c0",
                         "{{.State.Status}}": self.state, "{{.State.ExitCode}}": "0",
                         "{{.State.FinishedAt}}": self.finished}.items():
                fmt = fmt.replace(k, v)
            return 0, fmt + "\n"
        if cmd[:2] == ["docker", "exec"]:
            if not up:
                return 1, "Error response from daemon: container c0 is not running"
            if "memory-export" in cmd:
                if isinstance(self.export, dict):
                    return self.export[cmd[cmd.index("-w") + 1]]
                return self.export
            return self._script(cmd[cmd.index("sh") + 1:], {WORK: self.work})
        if cmd[:2] == ["docker", "cp"]:
            if not self.work.exists():
                return 1, f"Could not find the file {WORK} in container s-1"
            shutil.copytree(self.work, cmd[-1], symlinks=True)
            return 0, ""
        if cmd[:2] == ["docker", "run"]:
            mounts = {}
            for i, a in enumerate(cmd):
                if a == "-v":
                    host, dest = cmd[i + 1].split(":")[:2]
                    mounts[dest] = host if self.host_dirs_seen else self.work / "nowhere"
            return self._script(cmd[cmd.index(IMG) + 1:], mounts)
        if cmd[:2] == ["docker", "rm"]:
            self.state = ""
            return 0, "s-1"
        if cmd[:2] == ["squad", "ls"]:
            return 0, self.roster
        if cmd[:2] == ["squad", "rm"]:
            self.roster = ""
            return 0, ""
        if "memory-export" in cmd:
            return self.export
        return 0, ""


class Api:
    def __init__(self, placement):
        self.p = placement
        self.report: dict = {}

    def pull_placements(self, machine):
        return [self.p]

    def push_observed(self, pid, report):
        self.report = report
        return {}

    def push_status(self, machine, payload):
        pass

    def __getattr__(self, name):      # the seat-control doors: nothing queued
        return lambda *a, **k: []


def placed(spec=None, substrate="docker", folder="", **reclaim):
    spec = {"image": "seat:latest", "memory_volume": "mem"} if spec is None else spec
    return {"id": "pl-1", "seat": "s-1", "machine": "box", "substrate": substrate,
            "desired": "reclaimed",
            "reclaim": {"harvest": "pending", "verify": "pending",
                        "destroy": "pending", **reclaim},
            "seat_spec": {"identity": "s-1", "folder": folder, "spec": spec}}


def one_pass(world, p, tmp):
    api = Api(p)
    edge_apply(api, "box", world, [tmp], seeder=lambda f: True,
               session_sweep=lambda: {})
    return api.report


def a_clone(world, name="repo", where=None):
    """A repo whose one commit is on its remote."""
    origin = world.work.parent / f"{name}-origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    d = (where or world.work) / name
    d.mkdir(parents=True)
    git(d, "init", "-q")
    (d / "a.txt").write_text("one\n")
    git(d, "add", ".")
    git(d, "commit", "-qm", "one")
    git(d, "remote", "add", "origin", str(origin))
    git(d, "push", "-q", "origin", "HEAD:main")
    git(d, "fetch", "-q")
    return d


# -- the harvest's answer decides ------------------------------------------

def test_a_saved_seat_is_destroyed_and_the_real_result_is_reported(tmp_path):
    w = World(tmp_path)
    a_clone(w)
    r = one_pass(w, placed(), tmp_path)
    assert w.ran("docker", "rm")
    assert r["state"] == "reclaimed"
    assert r.get("reclaim", {}).get("harvest") == "done"


def test_a_failed_harvest_stops_the_destroy_and_the_seat_shows_why(tmp_path):
    w = World(tmp_path, export=(1, "!! NOT exported: 2 of 9 file(s)."))
    r = one_pass(w, placed(), tmp_path)
    assert w.exports() and not w.ran("docker", "rm")
    assert r["state"] == "reclaim-stuck"
    assert r["reclaim"]["harvest"] == "failed"
    assert "2 of 9" in r["reclaim"]["reason"]


def test_a_forced_reclaim_goes_ahead_and_says_the_harvest_failed(tmp_path):
    w = World(tmp_path, export=(1, "!! NOT exported: 2 of 9 file(s)."))
    r = one_pass(w, placed(forced=True), tmp_path)
    assert w.ran("docker", "rm")
    assert r["state"] == "reclaimed"
    assert r.get("reclaim", {}).get("harvest") == "failed, forced"
    assert "2 of 9" in r["reclaim"]["reason"]


def test_a_tmux_seat_keeps_its_place_when_its_harvest_failed(tmp_path):
    w = World(tmp_path, export=(1, "hub error"))
    r = one_pass(w, placed(substrate="worktree", folder=str(tmp_path)), tmp_path)
    assert w.exports() and not w.ran("squad", "rm")
    assert r["state"] == "reclaim-stuck"


@pytest.mark.parametrize("substrate", ["docker", "worktree"])
def test_a_seat_that_never_saved_a_memory_has_nothing_to_lose(tmp_path, substrate):
    w = World(tmp_path, export=(
        1, "!! no memory dir on this machine: /home/seat/.claude/projects/x/memory"
           + "x" * 500))
    r = one_pass(w, placed(substrate=substrate, folder=str(tmp_path)), tmp_path)
    assert w.ran("docker", "rm") or w.ran("squad", "rm")
    assert r.get("reclaim", {}).get("harvest") == "nothing to save"


def test_a_seat_with_no_known_folder_saves_nobody_elses_memory(tmp_path, monkeypatch):
    """The export takes the seat's name from the folder it runs in."""
    monkeypatch.setenv("SQUAD_CONF", str(tmp_path / "no-roster"))
    w = World(tmp_path)
    r = one_pass(w, placed(substrate="worktree"), tmp_path)
    assert w.exports() == [] and not w.ran("squad", "rm")
    assert r["state"] == "reclaim-stuck" and r["reclaim"]["harvest"] == "failed"
    assert "folder" in r["reclaim"]["reason"]


def test_a_destroy_that_failed_shows_why(tmp_path):
    w = World(tmp_path)

    def docker(cmd, cwd=None):
        return (1, "device is busy") if cmd[:2] == ["docker", "rm"] else w(cmd, cwd)

    r = one_pass(docker, placed(), tmp_path)
    assert r["state"] == "reclaim-stuck"
    assert "device is busy" in r["reclaim"]["reason"]


def test_a_plain_service_is_destroyed_without_any_check(tmp_path):
    w = World(tmp_path)
    r = one_pass(w, placed({"image": "nginx"}), tmp_path)
    assert w.ran("docker", "rm") and not w.ran("docker", "exec")
    assert r.get("reclaim", {}).get("harvest") == "nothing to save"


def test_a_pod_is_kept_when_one_agent_failed_and_nobody_is_told_twice(tmp_path):
    """An export tells every clone. A stuck pod is tried every two minutes, so
    the one that failed goes first and the others wait for it."""
    spec = {"image": "seat:latest", "memory_volume": "mem",
            "agents": [{"identity": "a"}, {"identity": "b"}]}
    w = World(tmp_path, export={f"{WORK}/a": (0, "exported"), f"{WORK}/b": (1, "boom")})
    r = one_pass(w, placed(spec), tmp_path)
    assert not w.ran("docker", "rm")
    assert r["state"] == "reclaim-stuck" and "b" in r["reclaim"]["reason"]
    w.calls.clear()
    again = one_pass(w, placed(spec, **r["reclaim"]), tmp_path)
    assert [c[c.index("-w") + 1] for c in w.exports()] == [f"{WORK}/b"]
    w.export = {f"{WORK}/a": (0, "exported"), f"{WORK}/b": (0, "exported")}
    w.calls.clear()
    r = one_pass(w, placed(spec, **again["reclaim"]), tmp_path)
    assert len(w.exports()) == 2 and w.ran("docker", "rm")
    assert r["reclaim"]["harvest"] == "done"


def test_a_forced_pod_still_saves_the_agents_it_can(tmp_path):
    spec = {"image": "seat:latest", "memory_volume": "mem",
            "agents": [{"identity": "a"}, {"identity": "b"}]}
    w = World(tmp_path, export={f"{WORK}/a": (1, "boom"), f"{WORK}/b": (0, "exported")})
    r = one_pass(w, placed(spec, forced=True), tmp_path)
    assert [c[c.index("-w") + 1] for c in w.exports()] == [f"{WORK}/a", f"{WORK}/b"]
    assert w.ran("docker", "rm")
    assert r.get("reclaim", {}).get("harvest") == "failed, forced"


# -- work that is on no remote ---------------------------------------------

def _dirty(d):
    (d / "a.txt").write_text("two\n")


def _commit(d):
    _dirty(d)
    git(d, "commit", "-qam", "two")


def _stash(d):
    _dirty(d)
    git(d, "stash")


def _new_file(d):
    (d / "new.txt").write_text("never added\n")


def _other_branch(d):
    git(d, "checkout", "-q", "-b", "idea")
    _commit(d)
    git(d, "checkout", "-q", "-")


def _broken(d):
    shutil.rmtree(d / ".git")
    (d / ".git").write_text("gitdir: /nowhere\n")


def _detached(d):
    git(d, "checkout", "-q", "--detach")
    _commit(d)


@pytest.mark.parametrize("running", [True, False], ids=["running", "exited"])
@pytest.mark.parametrize("leave", [_dirty, _commit, _stash, _detached,
                                   _new_file, _other_branch, _broken])
def test_work_on_no_remote_stops_the_destroy(tmp_path, leave, running):
    w = World(tmp_path, running=running)
    leave(a_clone(w, "widget"))
    r = one_pass(w, placed(), tmp_path)
    assert not w.ran("docker", "rm")
    assert r["state"] == "reclaim-stuck"
    assert "widget" in r["reclaim"]["reason"]
    # No export either: it would tell every clone again on every pass.
    assert not w.exports()


def test_a_forced_reclaim_records_the_work_it_threw_away(tmp_path):
    w = World(tmp_path)
    _commit(a_clone(w, "widget"))
    r = one_pass(w, placed(forced=True), tmp_path)
    assert w.exports() and w.ran("docker", "rm")
    assert r.get("reclaim", {}).get("harvest") == "done"
    assert "widget" in r["reclaim"]["reason"]


def test_what_the_seat_was_given_at_its_start_is_not_its_work(tmp_path):
    w = World(tmp_path)
    d = a_clone(w)
    for name in (".mcp.json", "BRIEF.md", "inputs/a.csv", ".claude/hub-agent.json"):
        (d / name).parent.mkdir(exist_ok=True)
        (d / name).write_text("given\n")
    one_pass(w, placed(), tmp_path)
    assert w.ran("docker", "rm")


def test_a_repos_own_inputs_folder_is_work(tmp_path):
    w = World(tmp_path)
    d = a_clone(w, "widget")
    (d / "inputs").mkdir()
    (d / "inputs/a.csv").write_text("one\n")
    git(d, "add", "inputs")
    git(d, "commit", "-qm", "inputs")
    git(d, "push", "-q", "origin", "HEAD")
    (d / "inputs/a.csv").write_text("two\n")
    r = one_pass(w, placed(), tmp_path)
    assert not w.ran("docker", "rm")
    assert "1 file(s)" in r["reclaim"]["reason"]


def test_a_folder_of_the_machine_mounted_in_survives_and_is_not_checked(tmp_path):
    w = World(tmp_path)
    _dirty(a_clone(w, "shared"))
    spec = {"image": "seat:latest", "memory_volume": "mem",
            "volumes": [f"/srv/shared:{WORK}/shared"]}
    one_pass(w, placed(spec), tmp_path)
    assert w.ran("docker", "rm")


def test_a_mount_somewhere_else_does_not_stop_the_look(tmp_path):
    w = World(tmp_path)
    _dirty(a_clone(w, "widget"))
    spec = {"image": "seat:latest", "memory_volume": "mem", "volumes": ["cache:/data"]}
    r = one_pass(w, placed(spec), tmp_path)
    assert not w.ran("docker", "rm") and "widget" in r["reclaim"]["reason"]


@pytest.mark.parametrize("answer", [(127, "sh: not found"), (0, ""), (1, "timed out")])
def test_a_check_that_did_not_run_is_not_a_clean_answer(tmp_path, answer):
    w = World(tmp_path)
    w.check_answers = answer
    r = one_pass(w, placed(), tmp_path)
    assert not w.ran("docker", "rm")
    assert r["state"] == "reclaim-stuck"
    assert "could not" in r["reclaim"]["reason"]


# -- a container that has already stopped ----------------------------------

def test_a_finished_seat_goes_and_its_memory_is_said_to_be_in_its_volume(tmp_path):
    w = World(tmp_path, running=False)
    a_clone(w)
    r = one_pass(w, placed(), tmp_path)
    assert w.ran("docker", "rm") and not w.exports()
    assert r.get("reclaim", {}).get("harvest") == "kept in its volume"


def test_the_copy_is_read_in_a_container_with_nothing_and_then_removed(tmp_path):
    """A repo's own config can name programs git will run, so git never runs
    on it on the machine itself."""
    w = World(tmp_path, running=False)
    a_clone(w)
    one_pass(w, placed(), tmp_path)
    runs = w.ran("docker", "run")
    assert runs, "nothing looked inside the stopped container"
    run = runs[0]
    assert run[run.index("--network") + 1] == "none"
    assert run[run.index("--cap-drop") + 1] == "ALL"
    assert all(run[i + 1].endswith(":ro") for i, a in enumerate(run) if a == "-v")
    assert not Path(w.ran("docker", "cp")[0][-1]).exists()


def test_a_copy_the_check_could_not_see_is_not_a_clean_answer(tmp_path):
    """Docker answers a missing host folder with an empty one."""
    w = World(tmp_path, running=False)
    w.host_dirs_seen = False
    _dirty(a_clone(w))
    r = one_pass(w, placed(), tmp_path)
    assert not w.ran("docker", "rm")
    assert r["state"] == "reclaim-stuck"


def test_a_copy_that_failed_is_not_a_clean_answer(tmp_path):
    w = World(tmp_path, running=False)

    def docker(cmd, cwd=None):
        return (1, "no space left on device") if cmd[:2] == ["docker", "cp"] else w(cmd, cwd)

    r = one_pass(docker, placed(), tmp_path)
    assert not w.ran("docker", "rm")
    assert r["state"] == "reclaim-stuck" and "no space left" in r["reclaim"]["reason"]


def test_a_stopped_seat_is_copied_once_not_every_two_minutes(tmp_path):
    w = World(tmp_path, running=False)
    _dirty(a_clone(w, "widget"))
    r = one_pass(w, placed(), tmp_path)
    assert len(w.ran("docker", "cp")) == 1
    again = one_pass(w, placed(**r["reclaim"]), tmp_path)
    assert len(w.ran("docker", "cp")) == 1
    assert "widget" in again["reclaim"]["reason"] and not w.ran("docker", "rm")
    # It ran again since: what was found then says nothing about now.
    w.finished = "2026-12-23T09:00:00Z"
    one_pass(w, placed(**again["reclaim"]), tmp_path)
    assert len(w.ran("docker", "cp")) == 2


# -- what the hub writes down ----------------------------------------------

@pytest.fixture()
def pid(client):  # noqa: F811
    client.post("/api/v1/machines", json={"name": "box"}, headers=H)
    client.post("/api/v1/seats", json={"identity": "s-1", "repo": "r",
                                       "machine": "box", "folder": "/f"}, headers=H)
    return client.post("/api/v1/placements",
                       json={"seat": "s-1", "machine": "box", "substrate": "docker"},
                       headers=H).json()["id"]


def _get(client, pid):  # noqa: F811
    return client.get(f"/api/v1/placements/{pid}", headers=H).json()


def _observe(client, pid, state, **more):  # noqa: F811
    client.post(f"/api/v1/placements/{pid}/observed", headers=H,
                json={"state": state, "enumeration": {"exists": state != "reclaimed"},
                      **more})


def test_no_word_about_the_harvest_is_never_written_down_as_done(client, pid):  # noqa: F811
    client.delete(f"/api/v1/placements/{pid}", headers=H)
    _observe(client, pid, "reclaimed")
    assert _get(client, pid)["reclaim"] == {
        "harvest": "not reported", "verify": "done", "destroy": "done"}


def test_the_hub_keeps_the_result_the_edge_reported(client, pid):  # noqa: F811
    client.delete(f"/api/v1/placements/{pid}", headers=H)
    _observe(client, pid, "reclaim-stuck",
             reclaim={"harvest": "failed", "reason": "hub error"})
    got = _get(client, pid)
    assert got["status"] == "diverged"
    assert got["reclaim"] == {"harvest": "failed", "verify": "pending",
                              "destroy": "pending", "reason": "hub error"}
    _observe(client, pid, "reclaimed", reclaim={"harvest": "done"})
    _observe(client, pid, "reclaimed")            # every later pass
    assert _get(client, pid)["reclaim"] == {
        "harvest": "done", "verify": "done", "destroy": "done"}


def test_force_is_recorded_only_when_asked_for(client, pid):  # noqa: F811
    r = client.delete(f"/api/v1/placements/{pid}?force=true", headers=H)
    assert r.status_code == 202 and r.json()["reclaim"].get("forced") is True
    for asked in ("", "?force=false", "?force=0", "?force="):
        r = client.delete(f"/api/v1/placements/{pid}{asked}", headers=H)
        assert "forced" not in r.json()["reclaim"], asked


def test_an_edge_cannot_force_a_reclaim_by_reporting_one(client, pid):  # noqa: F811
    client.delete(f"/api/v1/placements/{pid}", headers=H)
    _observe(client, pid, "reclaim-stuck",
             reclaim={"harvest": "failed", "forced": True, "destroy": "done"})
    got = _get(client, pid)["reclaim"]
    assert got["harvest"] == "failed"
    assert "forced" not in got and got["destroy"] == "pending"


def test_asking_again_does_not_wipe_a_finished_record(client, pid):  # noqa: F811
    client.delete(f"/api/v1/placements/{pid}?force=true", headers=H)
    _observe(client, pid, "reclaimed",
             reclaim={"harvest": "failed, forced", "reason": "hub error"})
    client.delete(f"/api/v1/placements/{pid}", headers=H)
    got = _get(client, pid)["reclaim"]
    assert got["harvest"] == "failed, forced" and got["destroy"] == "done"
    assert got["reason"] == "hub error", "what was lost is still said"


# -- the command line ------------------------------------------------------

def _cli(api, *argv):
    seen = {}
    parser_main = cli.main

    def catch(args):
        seen["rc"] = cli_placements(args, api=api)
        return seen["rc"]

    cli_placements = cli.placements_command
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cli, "placements_command", catch)
        mp.setattr("sys.argv", ["mcp-hub", "placements", *argv])
        try:
            parser_main()
        except SystemExit as e:
            seen.setdefault("rc", e.code)
    return seen["rc"]


class Rows:
    def __init__(self, *rows):
        self.rows = list(rows)
        self.asked: list[tuple] = []

    def list_placements(self):
        return self.rows

    def list_seats(self):
        return []

    def get_registry(self):
        return {"definitions": []}

    def reclaim_placement(self, pid, force=False):
        self.asked.append((pid, force))
        return {}


def stuck_row(reason="widget: 1 commit(s) on no remote"):
    return {**_placement(desired="reclaimed", reclaim={
        "harvest": "not run", "verify": "pending", "destroy": "pending",
        "reason": reason}), "observed": {"state": "reclaim-stuck"},
        "status": "diverged"}


def test_force_reaches_the_hub_only_when_typed():
    api = Rows(_placement())
    assert _cli(api, "reclaim", "pl-a", "--yes", "--force") == 0
    assert _cli(api, "reclaim", "pl-a", "--yes") == 0
    assert api.asked == [("pl-a", True), ("pl-a", False)]
    assert _cli(api, "reclaim", "pl-a", "--force") == 1      # --yes still needed
    assert len(api.asked) == 2


def test_force_is_refused_where_it_means_nothing(capsys):
    assert _cli(Rows(_placement()), "list", "--force") == 1
    assert "--force" in capsys.readouterr().err


def test_the_operator_client_sends_force_as_its_own_question():
    assert "force" in inspect.signature(OperatorApi.reclaim_placement).parameters
    sent = []

    class Client(OperatorApi):
        def __init__(self):
            pass

        def _request(self, method, path, **k):
            sent.append((method, path))
            return argparse.Namespace(json=dict)

    Client().reclaim_placement("pl-a")
    Client().reclaim_placement("pl-a", force=True)
    assert sent == [("DELETE", "/api/v1/placements/pl-a"),
                    ("DELETE", "/api/v1/placements/pl-a?force=true")]


def test_the_list_shows_why_a_seat_is_stuck_and_the_way_out(capsys):
    assert _cli(Rows(stuck_row()), "list") == 0
    out = capsys.readouterr().out
    assert "1 commit(s) on no remote" in out and "--force" in out


def test_a_reason_cannot_draw_on_the_operators_terminal(tmp_path):
    w = World(tmp_path, export=(1, "bad\x1b[2J\x07 thing"))
    r = one_pass(w, placed(), tmp_path)
    assert "thing" in r.get("reclaim", {}).get("reason", "")
    assert r["reclaim"]["reason"].isprintable()


def test_a_move_stops_at_once_when_the_reclaim_is_stuck(capsys):
    row = stuck_row()
    api = MoveApi(placements=[{**row, "desired": "running"}], destroy_after=99)
    start = time.time()
    assert _move(api, timeout=2) == 2
    err = capsys.readouterr().err
    assert "1 commit(s) on no remote" in err and "--force" in err
    assert "timed out" not in err and time.time() - start < 2
    assert not [c for c in api.calls if c[0] == "create_placement"]


def test_a_move_says_when_the_memory_stayed_on_the_old_machine(capsys):
    api = MoveApi(placements=[_placement(substrate="docker", reclaim={
        "harvest": "kept in its volume", "verify": "pending", "destroy": "pending"})],
        seats=[{"identity": "x-a", "spec": {"memory_volume": "mem-x"}}])
    assert _move(api) == 0
    out = capsys.readouterr().out
    assert "still in the volume on box-a" in out
