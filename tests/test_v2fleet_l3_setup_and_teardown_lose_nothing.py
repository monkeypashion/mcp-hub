"""An unreadable hub config is never replaced, and a teardown throws nothing away.

`~/.mcp-hub/config.json` holds which projects are on the hub and the name
endings that keep two clones apart. On the base every writer read it as `{}`
when it could not be read and wrote that straight back: every lane on the
machine left the hub, and two clones could take one name and share one inbox.

`squad teardown --delete-worktrees` checked the current branch, changed files
and untracked files, then ran `rm -rf` on the clone and on Claude's folder for
it. A stash, or a commit on another branch, was gone for good.

Now a writer that cannot read the file stops with an error and leaves it as it
was, and the new file is swapped in whole. A clone with a stash or an unpushed
branch stays where it is; any other is MOVED, with its Claude folder, to a
dated holding folder that nothing empties by itself.

FALSIFIERS (red on the base by behaviour): each unreadable shape at each
writer; the swap; the stash; the second branch; the holding folder and the
listed ignored files.
GUARDS: a missing file starts empty; the ordinary add, remove and wiring.
"""

from __future__ import annotations

import json
import pathlib
import subprocess

import pytest

from mcp_hub import cli
from tests.test_squad_teardown import (
    _enrol,
    _git,
    _pushed_repo,
    _register_suffix,
    _run,
    _workspace,
    env,
)

__all__ = ["env"]

ROOT = pathlib.Path(__file__).resolve().parents[1]
RECV = ROOT / "squad" / "transport-recv"

UNREADABLE = {
    "cut short": '{\n  "projects": ["acme/one", "acme/t',
    "empty": "",
    "not an object": '["acme/one"]\n',
}


def config(e) -> pathlib.Path:
    return pathlib.Path(e["HOME"]) / ".mcp-hub" / "config.json"


@pytest.fixture
def repo(tmp_path):
    return _pushed_repo(tmp_path, "acme", "demo")


@pytest.fixture(params=["squad add-folder", "transport-recv", "mcp-hub onboard"])
def writer(request, env, repo, tmp_path, monkeypatch, capsys):
    """Each door that adds a project to the config: () -> (exit code, stderr)."""
    e, _ = env
    if request.param == "squad add-folder":
        def go():
            r = _run(env, "add-folder", str(repo))
            return r.returncode, r.stderr
    elif request.param == "transport-recv":
        ws = _workspace(tmp_path)

        def go():
            r = subprocess.run(
                ["bash", str(RECV), str(repo), str(ws), "side", "acme/demo",
                 "--continue", "faculty", "http://hub.invalid/mcp"],
                capture_output=True, text=True, timeout=90, env=e)
            return r.returncode, r.stderr
    else:
        monkeypatch.setattr(cli, "_HUB_CONFIG_PATH", config(e))

        def go():
            import argparse
            code = cli.onboard_command(argparse.Namespace(path=str(repo)))
            return code, capsys.readouterr().err
    return go


@pytest.mark.parametrize("shape", UNREADABLE)
def test_a_config_that_cannot_be_read_is_left_as_it_was(env, writer, shape):
    e, conf = env
    config(e).write_text(UNREADABLE[shape])
    code, err = writer()
    assert config(e).read_text() == UNREADABLE[shape]
    assert code != 0, "a lane that did not join the hub must not look set up"
    assert "config.json" in err
    assert conf.read_text() == "", "and nothing after it was done"


def test_a_missing_config_starts_empty(env, writer):
    e, _ = env
    code, err = writer()
    assert code == 0, err
    assert json.loads(config(e).read_text())["projects"] == ["acme/demo"]


def test_the_rest_of_the_config_is_kept_and_swapped_in_whole(env, writer, tmp_path):
    """Swapped, not written over: whoever has the old file open still reads all
    of it. The config may be a link into a dotfiles folder, and stays one."""
    e, _ = env
    real = tmp_path / "dotfiles.json"
    before = {"projects": ["acme/one"], "workspaces": {"/x": "side"}, "other": 1}
    real.write_text(json.dumps(before))
    real.chmod(0o640)
    config(e).symlink_to(real)
    with real.open() as held:
        code, err = writer()
        assert code == 0, err
        assert json.loads(held.read()) == before
    after = json.loads(config(e).read_text())
    assert after["projects"] == ["acme/one", "acme/demo"]
    assert after["workspaces"]["/x"] == "side" and after["other"] == 1
    assert config(e).is_symlink() and real.stat().st_mode & 0o777 == 0o640
    assert [p.name for p in tmp_path.iterdir() if ".json." in p.name] == []


CUT_SHORT = UNREADABLE["cut short"]


def test_a_plain_folder_refused_by_the_config_is_not_enrolled(env, tmp_path):
    e, conf = env
    notes = tmp_path / "notes"
    notes.mkdir()
    config(e).write_text(CUT_SHORT)
    r = _run(env, "add-folder", str(notes), "--hub", "--project", "acme/notes")
    assert r.returncode != 0 and "config.json" in r.stderr
    assert conf.read_text() == "" and list(notes.iterdir()) == []


def test_an_enrolled_folder_refused_by_the_config_gets_no_hub_name(env, tmp_path):
    e, conf = env
    notes = tmp_path / "notes"
    notes.mkdir()
    assert _run(env, "add-folder", str(notes)).returncode == 0
    before = conf.read_text()
    config(e).write_text(CUT_SHORT)
    r = _run(env, "add-folder", str(notes), "--hub", "--project", "acme/notes")
    assert r.returncode != 0 and "config.json" in r.stderr
    assert conf.read_text() == before and list(notes.iterdir()) == []


def test_a_pulled_repo_refused_by_the_config_is_not_enrolled(env, tmp_path):
    e, conf = env
    _pushed_repo(tmp_path, "monkeypashion", "demo")
    dest = pathlib.Path(e["HOME"]) / "Projects" / "code" / "monkeypashion" / "demo"
    dest.parent.mkdir(parents=True)
    subprocess.run(["git", "clone", "-q", str(tmp_path / "remotes" / "demo.git"),
                    str(dest)], check=True, capture_output=True)
    config(e).write_text(CUT_SHORT)
    r = _run(env, "add", "monkeypashion/demo")
    assert r.returncode != 0 and "config.json" in r.stderr
    assert conf.read_text() == ""


def test_a_refused_clone_takes_back_its_own_name_ending_only(env, repo, tmp_path):
    e, _ = env
    ws = _workspace(tmp_path)

    def recv(dest):
        return subprocess.run(
            ["bash", str(RECV), str(dest), str(ws), "side", "acme/demo",
             "--continue", "faculty", "http://hub.invalid/mcp"],
            capture_output=True, text=True, timeout=90, env=e)

    first = recv(repo)
    assert first.returncode == 0, first.stdout + first.stderr
    second = recv(_pushed_repo(tmp_path / "again", "acme", "demo"))
    assert second.returncode == 5, second.stdout + second.stderr
    assert json.loads(config(e).read_text())["workspaces"] == {str(repo): "side"}


# ---- teardown ---------------------------------------------------------------


@pytest.fixture
def clone(env, repo, tmp_path):
    """A transported clone in a workspace, with Claude's folder for it."""
    e, conf = env
    _enrol(conf, "demo-box", repo)
    _register_suffix(e["HOME"], repo, "side")
    state = pathlib.Path(e["HOME"]) / ".claude" / "projects" / "".join(
        c if c.isalnum() else "-" for c in str(repo))
    (state / "memory").mkdir(parents=True)
    (state / "memory" / "MEMORY.md").write_text("what the lane learned\n")
    (state / "talk.jsonl").write_text("{}\n")
    ws = _workspace(tmp_path, repo)

    def teardown(*flags):
        return _run(env, "teardown", "workspace", str(ws), "--delete-worktrees", *flags)

    teardown.repo, teardown.state, teardown.home = repo, state, pathlib.Path(e["HOME"])
    return teardown


def held(clone) -> list[pathlib.Path]:
    return sorted((clone.home / ".mcp-hub" / "removed").glob("*"))


def stash(repo):
    (repo / "README.md").write_text("half done\n")
    _git(repo, "stash")


def second_branch(repo):
    _git(repo, "checkout", "-q", "-b", "idea")
    (repo / "idea.txt").write_text("x\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "an idea")
    _git(repo, "checkout", "-q", "-")


@pytest.mark.parametrize("work, named", [(stash, "stash"), (second_branch, "idea")])
def test_work_that_was_never_pushed_keeps_the_clone(clone, work, named):
    work(clone.repo)
    res = clone("--yes")
    assert res.returncode == 0, res.stderr
    assert clone.repo.is_dir() and clone.state.is_dir()
    assert named in res.stdout and "left in place" in res.stdout
    assert held(clone) == []


def test_work_done_after_the_plan_keeps_the_clone(clone, env, tmp_path):
    """The lane writes one more file just as its session is stopped."""
    e, _ = env
    late = clone.repo / "late.txt"
    stub = tmp_path / "bin" / "tmux"
    stub.parent.mkdir()
    stub.write_text('#!/bin/sh\ncase " $* " in *" kill-session "*) '
                    f'echo x > "{late}" ;; esac\nexit 1\n')
    stub.chmod(0o755)
    e["PATH"] = f"{stub.parent}:{e['PATH']}"
    res = clone("--yes")
    assert "REMOVE " in res.stdout, "the plan already kept it: proves nothing"
    assert late.exists() and clone.state.is_dir() and held(clone) == []
    assert "unenrolled demo-box" in res.stdout and "left in place" in res.stdout


def test_a_name_ending_goes_however_its_folder_was_written(clone, env):
    e, _ = env
    config(e).write_text(json.dumps(
        {"workspaces": {f"{clone.repo}/": "side", "/x": "other"}}))
    assert clone("--yes").returncode == 0
    assert len(held(clone)) == 1
    assert json.loads(config(e).read_text())["workspaces"] == {"/x": "other"}


def test_a_clone_another_worktree_hangs_off_stays(clone, tmp_path):
    """Moving it would cut the other checkout off from its own history."""
    side = tmp_path / "side-checkout"
    _git(clone.repo, "worktree", "add", "-q", "--detach", str(side))
    res = clone("--yes")
    assert res.returncode == 0, res.stderr
    assert clone.repo.is_dir() and clone.state.is_dir() and held(clone) == []
    assert str(side) in res.stdout and "left in place" in res.stdout
    _git(side, "status")


def test_a_worktree_that_is_gone_does_not_keep_the_clone(clone, tmp_path):
    side = tmp_path / "side-checkout"
    _git(clone.repo, "worktree", "add", "-q", "--detach", str(side))
    side.rename(tmp_path / "elsewhere")
    assert clone("--yes").returncode == 0
    assert not clone.repo.exists() and len(held(clone)) == 1


def test_a_clone_and_its_claude_folder_are_moved_not_deleted(clone):
    res = clone("--yes")
    assert res.returncode == 0, res.stderr
    assert not clone.repo.exists() and not clone.state.exists()
    boxes = held(clone)
    assert len(boxes) == 1, "deleted, not moved"
    box = boxes[0]
    assert "demo-box" in box.name
    assert (box / "code" / "README.md").read_text() == "x\n"
    assert (box / "claude" / "memory" / "MEMORY.md").read_text() == "what the lane learned\n"
    assert (box / "claude" / "talk.jsonl").exists()
    where = (box / "WHERE-IT-WAS.txt").read_text()
    assert str(clone.repo) in where and str(clone.state) in where
    assert str(box) in res.stdout
    assert box.stat().st_mode & 0o077 == 0, "it may hold an ignored .env"


def test_the_same_clone_twice_makes_two_boxes(clone, env, tmp_path):
    e, conf = env
    assert clone("--yes").returncode == 0
    clone.repo.parent.mkdir(exist_ok=True)
    subprocess.run(["git", "clone", "-q", str(tmp_path / "remotes" / "demo.git"),
                    str(clone.repo)], check=True, capture_output=True)
    _enrol(conf, "demo-box", clone.repo)
    _register_suffix(e["HOME"], clone.repo, "side")
    _workspace(tmp_path, clone.repo)
    assert clone("--yes").returncode == 0
    assert len(held(clone)) == 2


def test_the_plan_names_the_ignored_files_that_go_with_it(clone):
    (clone.repo / ".git" / "info" / "exclude").write_text(".env\nbuild/\n")
    (clone.repo / ".env").write_text("A=1\n")
    (clone.repo / "build").mkdir()
    (clone.repo / "build" / "out").write_text("x")
    res = clone("--dry-run")
    assert ".env" in res.stdout and "build/" in res.stdout
    assert clone.repo.is_dir()
    assert clone("--yes").returncode == 0
    assert (held(clone)[0] / "code" / ".env").read_text() == "A=1\n"


def test_a_clone_that_cannot_be_moved_stays_whole(clone):
    """The holding folder cannot be made: nothing is deleted instead."""
    (clone.home / ".mcp-hub" / "removed").write_text("a file is in the way")
    res = clone("--yes")
    assert (clone.repo / "README.md").exists() and clone.state.is_dir()
    assert "left in place" in res.stdout + res.stderr
    assert res.returncode != 0
    names = json.loads((clone.home / ".mcp-hub" / "config.json").read_text())
    assert names["workspaces"] == {str(clone.repo): "side"}, "its name ending is kept too"
