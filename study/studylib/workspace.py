"""A fresh, isolated copy of one task's repo per run, inside the task's own SWE-bench image.

The repo is copied out of the image (so compiled extensions and installed packages
come with it) to a host folder, which is bind-mounted back at the image's workdir in
a new container. larper's file tools edit the host folder; shell and run_tests run
in the container through `docker exec`. Run this on Linux (or inside WSL): a Windows
bind mount loses file modes, which would show up as changes in the patch.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

from .tasks import Task


class WorkspaceError(RuntimeError):
    pass


def _docker(*args: str, check: bool = True, timeout: int = 1800) -> subprocess.CompletedProcess:
    r = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise WorkspaceError(f"docker {' '.join(args[:2])} failed: {r.stderr.strip() or r.stdout.strip()}")
    return r


def container_name(run_key: str) -> str:
    return "larper-study-" + re.sub(r"[^a-zA-Z0-9_.-]+", "-", run_key)[-100:]


class DockerWorkspace:
    """Context manager: sets up the container and host copy, and removes both afterwards."""

    def __init__(self, task: Task, run_key: str, work_root: Path, network: str = "none", keep: bool = False):
        self.task = task
        self.name = container_name(run_key)
        self.host = (work_root / re.sub(r"[^a-zA-Z0-9_.-]+", "-", run_key)).resolve()
        self.network = network
        self.keep = keep
        self.baseline: str | None = None

    def __enter__(self) -> "DockerWorkspace":
        t = self.task
        if _docker("image", "inspect", t.image, check=False).returncode != 0:
            _docker("pull", t.image, timeout=3600)
        _docker("rm", "-f", self.name, check=False)
        if self.host.exists():
            _remove_tree(self.host, t.image)
        self.host.mkdir(parents=True)

        tmp = _docker("create", t.image).stdout.strip()
        try:
            _docker("cp", f"{tmp}:{t.workdir}/.", str(self.host / "repo"))
        finally:
            _docker("rm", "-f", tmp, check=False)

        _docker("run", "-d", "--name", self.name, "--network", self.network,
                "-v", f"{self.host / 'repo'}:{t.workdir}", "-w", t.workdir,
                "--entrypoint", "sleep", t.image, "infinity")
        self.baseline = self._baseline()
        return self

    def exec(self, script: str, timeout: int = 600) -> subprocess.CompletedProcess:
        return _docker("exec", "-w", self.task.workdir, self.name, "bash", "-lc", script, check=False, timeout=timeout)

    def _baseline(self) -> str:
        """Commit the image's starting tree, untracked build artifacts included, without moving HEAD or the index.

        Diffing against this commit gives exactly the agent's changes, and the patch applies
        to a fresh copy of the same image, which is what the grader starts from.
        """
        head = self.exec("git -c safe.directory='*' rev-parse HEAD")
        if head.returncode != 0:
            raise WorkspaceError(f"no git repo at {self.task.workdir}: {head.stderr.strip()}")
        self.image_head = head.stdout.strip()
        self.image_changed_files = 0
        if self.image_head != self.task.base_commit:
            # SWE-bench images may add their own commit on top of the base commit. The grader starts
            # from the same image, so that is fine as long as the base commit is underneath it.
            # Any files that commit changes are recorded, so they can be reported.
            base = self.task.base_commit
            anc = self.exec(f"git -c safe.directory='*' merge-base --is-ancestor {base} HEAD")
            if anc.returncode != 0:
                raise WorkspaceError(f"image HEAD {self.image_head[:12]} does not contain the task's base commit {base[:12]}")
            diff = self.exec(f"git -c safe.directory='*' diff --name-only {base} HEAD")
            self.image_changed_files = len([l for l in diff.stdout.splitlines() if l.strip()])
        r = self.exec(
            "set -e; g() { git -c safe.directory='*' -c user.name=study -c user.email=study@localhost \"$@\"; }; "
            "export GIT_INDEX_FILE=$(mktemp); g read-tree HEAD; g add -A; "
            "tree=$(g write-tree); rm -f $GIT_INDEX_FILE; g commit-tree $tree -p HEAD -m baseline"
        )
        if r.returncode != 0:
            raise WorkspaceError(f"baseline commit failed: {r.stderr.strip()}")
        return r.stdout.strip()

    def describe(self) -> dict:
        return {"container": self.name, "image": self.task.image, "workdir": self.task.workdir,
                "host_repo": str(self.host / "repo"), "base_commit": self.task.base_commit,
                "baseline_commit": self.baseline, "image_head": self.image_head,
                "image_changed_files": self.image_changed_files, "network": self.network}

    def __exit__(self, *exc) -> None:
        _docker("rm", "-f", self.name, check=False)
        if not self.keep and self.host.exists():
            try:
                _remove_tree(self.host, self.task.image)
            except WorkspaceError as e:
                print(f"warning: {e}")


def _remove_tree(path: Path, image: str) -> None:
    """Delete a work folder. Commands in the container run as root, so some files in the mounted repo
    (new git objects, caches) belong to root and the host user can't delete them; fall back to deleting
    the folder as root from a throwaway container of the same image."""
    try:
        shutil.rmtree(path)
        return
    except PermissionError:
        pass
    parent = path.resolve().parent
    _docker("run", "--rm", "--network", "none", "-v", f"{parent}:/w", "--entrypoint", "rm", image,
            "-rf", "--", f"/w/{path.name}", check=False, timeout=600)
    if path.exists():
        raise WorkspaceError(f"could not delete {path}")


def write_json(path: Path, doc: dict) -> None:
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8", newline="\n")
