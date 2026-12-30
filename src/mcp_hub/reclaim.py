"""What a seat would lose if it were destroyed now, and what a reclaim says of it.

`docker rm -f` takes the container's own files and leaves its volumes. A seat's
memory is on a volume. Its clones usually are not, so a commit that is on no
remote goes with the container. `unsaved_work` looks before the edge destroys.

Work means git: changed files, stashes, commits on no remote. A loose file
outside any repo is not reported (docs/seat-image.md: what is pushed is what
is real).
"""
from __future__ import annotations

import os
import secrets
import shutil
import tempfile
from pathlib import Path
from typing import Any

# What `placements list` and the board show as the harvest's result.
SAVED = "done"
FAILED = "failed"
NOTHING = "nothing to save"
IN_VOLUME = "kept in its volume"
NOT_RUN = "not run"
NOT_REPORTED = "not reported"
FORCED = "failed, forced"
# The ones that mean no memory was lost and no one has anything to do.
QUIET = (SAVED, NOTHING, "pending", "")

STUCK = "reclaim-stuck"
FORCE_HINT = "mcp-hub placements reclaim <id> --yes --force"

# `memory-export` exits 1 with this line when the seat never saved a memory.
NO_MEMORY_DIR = "no memory dir on this machine"

# The files a seat is started with are not its work: its hub settings, and the
# brief and inputs it was given. A repo's own, committed `inputs/` still counts.
#
# Runs inside a container, never on the machine: a repo's own config can name
# programs for git to run. The last line it prints is the proof it got to the
# end: the token itself, or the content of the file that holds it.
WORK_CHECK = r"""
export GIT_OPTIONAL_LOCKS=0
work=$1; proof=$2; shift 2
command -v git >/dev/null || { echo "this image has no git"; exit 3; }
if [ -d "$work" ]; then
  repos=$(find "$work" "$@" -name .git -prune -print 2>/dev/null) ||
    echo "part of the work folder could not be read"
  printf '%s\n' "$repos" | while IFS= read -r g; do
    [ -n "$g" ] || continue
    d=${g%/.git}; n=${d#"$work"}; n=${n#/}; n=${n:-the work folder}
    q() { git -c safe.directory='*' -C "$d" "$@" 2>/dev/null; }
    head=; q rev-parse -q --verify HEAD >/dev/null && head=HEAD
    files=$(q status --porcelain --untracked-files=all -- . \
      ':(exclude,top).mcp.json' ':(exclude,top).claude/hub-agent.json') &&
    stashes=$(q stash list) &&
    commits=$(q rev-list --count $head --branches --not --remotes) ||
      { echo "$n: git could not read it"; continue; }
    files=$(printf '%s\n' "$files" | grep -c -v -e '^$' -e '^?? inputs/' -e '^?? BRIEF\.md$')
    stashes=$(printf '%s' "$stashes" | grep -c .)
    [ "$files$stashes$commits" = 000 ] ||
      echo "$n: $files file(s) not committed, $stashes stash(es), $commits commit(s) on no remote"
  done
fi
if [ -f "$proof" ]; then cat "$proof"; else echo "$proof"; fi
"""


def plain_line(text: Any, cap: int = 400) -> str:
    """One printable line, its END kept. This text comes out of a container
    and is printed on the operator's terminal."""
    flat = "".join(c if c.isprintable() else " " for c in str(text))
    return " ".join(flat.split())[-cap:]


def harvest_word(rc: int, output: str) -> str:
    if rc == 0:
        return SAVED
    return NOTHING if NO_MEMORY_DIR in output else FAILED


def _mounted(spec: dict[str, Any], workdir: str) -> list[str]:
    """Folders in the container that are mounts, so `docker rm` leaves them."""
    out = []
    if spec.get("repo_mount"):
        out.append(str(spec["repo_mount"].get("dest") or workdir))
    for extra in spec.get("extra_repo_mounts") or []:
        out.append(str((extra or {}).get("dest") or ""))
    for v in spec.get("volumes") or []:
        parts = str(v).split(":")
        if len(parts) > 1:
            out.append(parts[1])
    return [d.rstrip("/") for d in out if d.strip("/")]


def _drop(tree: Path) -> None:
    """Remove a copied tree, read-only folders included. Links are not followed."""
    for root, dirs, _ in os.walk(tree):
        for d in dirs:
            p = os.path.join(root, d)
            if not os.path.islink(p):
                os.chmod(p, 0o700)
    shutil.rmtree(tree, ignore_errors=True)


def unsaved_work(run: Any, seat: str, spec: dict[str, Any], running: bool,
                 before: dict[str, Any], workdir: str) -> dict[str, str]:
    """{} when nothing would be lost, else {"reason": …}.

    A check that did not reach its end is a reason too. `looked` names the
    stopped container that was read: while it has not run again the answer
    stands, and its folder is not copied a second time.
    """
    env = spec.get("env") or {}
    if not (spec.get("memory_volume") or spec.get("agents") or env.get("SEAT_REPO")):
        return {}
    mounts = _mounted(spec, workdir)
    if any(workdir == m or workdir.startswith(m + "/") for m in mounts):
        return {}
    skips = [a for m in mounts for a in ("-path", m, "-prune", "-o")]
    token = secrets.token_hex(8)

    def failed(out: str) -> dict[str, str]:
        return {"reason": "could not check for unsaved work: "
                          + (plain_line(out, 300) or "no answer")}

    if running:
        rc, out = run(["docker", "exec", seat, "sh", "-c", WORK_CHECK, "sh",
                       workdir, token, *skips])
        found = _findings(rc, out, token)
        return failed(out) if found is None else found

    rc, out = run(["docker", "inspect", "--format",
                   "{{.Id}} {{.State.FinishedAt}} {{.Image}}", seat])
    if rc != 0 or len(out.split()) < 3:
        return failed(out)
    cid, finished, image = out.split()[:3]
    looked = f"{cid} {finished}"
    if before.get("looked") == looked and before.get("reason"):
        return {"looked": looked, "reason": before["reason"]}
    tmp = Path(tempfile.mkdtemp(prefix="mcp-hub-reclaim-"))
    try:
        copy, proof = tmp / "work", tmp / "proof"
        rc, out = run(["docker", "cp", f"{seat}:{workdir}", str(copy)])
        if rc != 0:
            return {} if "could not find the file" in out.lower() else failed(out)
        proof.write_text(token + "\n")
        # A missing host path is mounted as an empty folder, which would read
        # as "no repos here". The token is in a file for that reason.
        rc, out = run([
            "docker", "run", "--rm", "--network", "none", "--read-only",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--user", f"{os.getuid()}:{os.getgid()}",
            "-v", f"{copy}:{workdir}:ro", "-v", f"{proof}:/mcp-hub-proof:ro",
            "--entrypoint", "sh", image, "-c", WORK_CHECK, "sh",
            workdir, "/mcp-hub-proof", *skips])
        found = _findings(rc, out, token)
        if found is None:
            return failed(out)
        # An unread part may be readable next time, so only a full answer is kept.
        return {**found, "looked": looked} if found and "could not" not in \
            found["reason"] else found
    finally:
        _drop(tmp)


def _findings(rc: int, out: str, token: str) -> dict[str, str] | None:
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if rc != 0 or token not in lines:
        return None
    found = lines[:lines.index(token)]
    return {"reason": plain_line("unsaved work: " + "; ".join(found))} if found else {}


def reclaim_step(ex: Any, action: dict[str, Any], seat_spec: dict[str, Any],
                 record: dict[str, Any], said: dict[str, Any],
                 running: bool) -> dict[str, Any]:
    """One harvest or destroy of a reclaim. `said` collects what is reported.

    Destroy runs only when nothing would be lost, or when the operator forced
    it; either way `said["reason"]` keeps what was found.
    """
    forced = record.get("forced") is True
    skipped = {"op": action["op"], "seat": action["seat"], "skipped": True}
    if action["op"] == "harvest":
        said.update(ex.unsaved_work(action["seat"], seat_spec, running, record))
        if said.get("reason") and not forced:
            # Not exported either. An export tells every clone, and this seat
            # is looked at again on every pass.
            said["harvest"] = NOT_RUN
            return {**skipped, "reason": said["reason"]}
        res = ex.execute({**action, "running": running, "forced": forced,
                          "first": record.get("failed") or []}, seat_spec)
        said["harvest"] = res.get("harvest", FAILED)
        if said["harvest"] == FAILED:
            said["harvest"] = FORCED if forced else FAILED
            why = "the memory was not saved: " + plain_line(res.get("output", ""), 300)
            said["reason"] = "; ".join(filter(None, [said.get("reason"), why]))
            bad = [a["identity"] for a in res.get("agents", []) if a["rc"]]
            if bad:
                said["failed"] = bad
        return res
    if action["op"] == "destroy":
        if said.get("reason") and not forced:
            return {**skipped, "reason": said["reason"]}
        res = ex.execute(action, seat_spec)
        if res.get("rc"):
            said["undestroyed"] = plain_line(res.get("output", ""), 300)
        return res
    return ex.execute(action, seat_spec)


def merged(stored: dict[str, Any], reported: Any, finished: bool) -> dict[str, Any]:
    """The hub's record after one report. The hub adds no result of its own:
    a harvest nobody reported is "not reported", never "done"."""
    new = reported if isinstance(reported, dict) else None
    old = stored if new is None else {}
    out: dict[str, Any] = {
        "harvest": plain_line((new or {}).get("harvest") or stored.get("harvest")
                              or "pending", 40),
        "verify": "done" if finished else "pending",
        "destroy": "done" if finished else "pending",
    }
    if finished and out["harvest"] == "pending":
        out["harvest"] = NOT_REPORTED
    if stored.get("forced") is True:      # the operator's word, never the edge's
        out["forced"] = True
    src = new if new is not None else old
    if src.get("reason"):
        out["reason"] = plain_line(src["reason"])
    if not finished:
        if src.get("looked"):
            out["looked"] = plain_line(src["looked"], 200)
        if isinstance(src.get("failed"), list):
            out["failed"] = [plain_line(i, 100) for i in src["failed"][:50]]
    return out
