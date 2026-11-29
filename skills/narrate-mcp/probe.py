"""Read-only live MCP stdio probe and detached-job inspector used by `make doctor` (`scripts/doctor.sh`).

Default mode spawns `server.py` inside a fresh temporary HOME/projects/lock dir so user data is never touched,
verifies `list_tools()` and `list_prompts()`, and exits 0 cleanly.
`--jobs` mode inspects `~/.cache/narrate-mlx/jobs` and `ps` read-only (stdlib only, no `mcp` import) to list
adoptable detached jobs, finished jobs awaiting finalization, and leftover `jobsup.py` supervisors.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import jobs  # noqa: E402
import jobsup  # noqa: E402
import procid  # noqa: E402
import runner  # noqa: E402

REQUIRED_TOOLS = {
    "job_start",
    "job_status",
    "job_cancel",
    "jobs_list",
    "project_init",
    "script_write",
    "script_check",
}
REQUIRED_PROMPTS = {"make-explainer-video", "fix-pronunciation"}


def _supervisor_job_dir_hint(cmd: str) -> str:
    head = cmd.split(" -- ", 1)[0].split()
    for i, tok in enumerate(head):
        if tok == "jobsup.py" or tok.endswith("/jobsup.py"):
            if i + 1 < len(head):
                return jobs.sanitize(head[i + 1], limit=120, tail=False)
            break
    return ""


def inspect_jobs(jobs_root: Path | None, *, now: float | None = None) -> dict[str, Any]:
    """Read-only scan of `jobs_root` and the process table for adoptable/finalizable jobs and leftover supervisors."""
    now = time.time() if now is None else now
    recs: list[dict[str, Any]] = []
    jobs_root_error: str | None = None
    store: jobs.JobStore | None = None
    if jobs_root is not None:
        try:
            st = os.lstat(jobs_root)
        except FileNotFoundError:
            st = None
        except OSError as e:
            st = None
            jobs_root_error = jobs.sanitize(str(e), limit=200, tail=False)
        if st is not None:
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                jobs_root_error = f"{jobs.sanitize(str(jobs_root), limit=160, tail=False)} is not a private directory owned by you"
            else:
                store = jobs.JobStore(jobs_root)
                recs = store.list()

    live_sups: list[tuple[int, str | None]] = []
    adoptable: list[dict[str, Any]] = []
    finalizable: list[dict[str, Any]] = []
    for rec in recs:
        if jobs.is_terminal(rec):
            continue
        assert store is not None
        jd = store.job_dir(rec["id"])
        status = jobs.adoption_status(
            rec,
            procid.alive,
            procid.identity_matches,
            lambda jd=jd: jobsup.read_exit(jd) is not None,
            now,
        )
        sup = jobs.supervisor_of(rec)
        if sup is not None and status in (jobs.STATUS_ALIVE_OWNER, jobs.STATUS_ADOPT) and jobs.supervisor_alive(rec, procid.identity_matches):
            live_sups.append((sup[0], sup[1]))
        if status == jobs.STATUS_ADOPT:
            adoptable.append({
                "id": rec["id"],
                "kind": rec["kind"],
                "state": rec["state"],
                "stage": rec.get("stage"),
                "sup_pid": sup[0] if sup else None,
                "elapsed_s": jobs.elapsed_s(rec, now),
            })
        elif status == jobs.STATUS_FINALIZE:
            finalizable.append({
                "id": rec["id"],
                "kind": rec["kind"],
                "state": rec["state"],
                "elapsed_s": jobs.elapsed_s(rec, now),
            })

    my_uid = os.getuid()
    leftover: list[dict[str, Any]] = []
    for pid, pgid, uid, st_flag, lstart, cmd in procid.ps_table():
        if uid != my_uid or st_flag.startswith("Z") or pid != pgid or pid <= 1 or not runner._is_supervisor_cmd(cmd):
            continue
        if any(pid == spid and (sstart is None or procid.same_start(sstart, lstart)) for spid, sstart in live_sups):
            continue
        leftover.append({
            "pid": pid,
            "pgid": pgid,
            "started": jobs.sanitize(lstart, limit=40, tail=False),
            "job_dir": _supervisor_job_dir_hint(cmd),
        })

    return {
        "adoptable": adoptable,
        "finalizable": finalizable,
        "leftover_supervisors": leftover,
        "jobs_root_error": jobs_root_error,
    }


async def _run_probe(server_py: Path, env: dict[str, str]) -> tuple[int, int]:
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters

    params = StdioServerParameters(command=sys.executable, args=[str(server_py)], env=env)
    async with Client(params) as c:
        tools_res = await c.list_tools()
        prompts_res = await c.list_prompts()
    tool_names = {t.name for t in tools_res.tools}
    prompt_names = {p.name for p in prompts_res.prompts}
    missing_tools = sorted(REQUIRED_TOOLS - tool_names)
    missing_prompts = sorted(REQUIRED_PROMPTS - prompt_names)
    if missing_tools or missing_prompts:
        raise RuntimeError(f"missing tools={missing_tools} prompts={missing_prompts}")
    return len(tool_names), len(prompt_names)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only narrate-mcp probe and job inspector.")
    ap.add_argument("--jobs", action="store_true", help="List adoptable jobs and leftover supervisors (read-only).")
    ap.add_argument("--jobs-root", default=None, help="Jobs root directory (default: ~/.cache/narrate-mlx/jobs).")
    ap.add_argument("--json", action="store_true", help="Emit JSON output in --jobs mode.")
    args = ap.parse_args(argv)

    if args.jobs:
        jobs_root = Path(args.jobs_root) if args.jobs_root else Path.home() / ".cache/narrate-mlx/jobs"
        report = inspect_jobs(jobs_root)
        if args.json:
            print(json.dumps(report))
        else:
            for a in report["adoptable"]:
                stage = jobs.sanitize(str(a["stage"]), limit=40, tail=False) if a.get("stage") else "-"
                print(f"adoptable\t{a['id']}\t{a['kind']}\t{a['state']}\t{stage}\tsup={a['sup_pid']}\t{a['elapsed_s']}s")
            for f in report["finalizable"]:
                print(f"finalizable\t{f['id']}\t{f['kind']}\t{f['state']}\t{f['elapsed_s']}s")
            for lv in report["leftover_supervisors"]:
                print(f"leftover\tpid={lv['pid']}\tstarted={lv['started']}\tdir={lv['job_dir'] or '-'}")
        return 0

    server_py = HERE / "server.py"
    with tempfile.TemporaryDirectory(prefix="nm-doctor-") as tmp:
        root = Path(os.path.realpath(tmp))
        home = root / "home"
        home.mkdir(mode=0o700)
        env = {
            "HOME": str(home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "NARRATE_LOCK_DIR": str(root / "locks"),
            "NARRATE_MCP_PROJECTS": str(root / "projects"),
        }
        for key in ("UV_CACHE_DIR", "HF_HOME", "HF_HUB_CACHE", "NARRATE_FEATURES", "EXPLAINER_BROWSER"):
            if key in os.environ:
                env[key] = os.environ[key]
        try:
            ntools, nprompts = asyncio.run(asyncio.wait_for(_run_probe(server_py, env), timeout=15.0))
        except Exception as e:
            print(f"probe failed: {e}", file=sys.stderr)
            return 1
    print(f"{ntools} tools, {nprompts} prompts")
    return 0


if __name__ == "__main__":
    sys.exit(main())
