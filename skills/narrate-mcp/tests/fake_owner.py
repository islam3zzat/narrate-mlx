"""Stand-in for an MCP server process that starts speak jobs and then goes away.

Usage: fake_owner.py <fake mode> <hold seconds> <kill|shutdown> <jobs> [timeout seconds]
Prints one job id per line once the first job has its supervisor recorded, then either SIGKILLs itself (`kill`) or runs the
server's own shutdown (`shutdown`: what stdin EOF and SIGTERM do) and prints `done`. The environment is the server's: set
NARRATE_MCP_DETACH there.
"""
import asyncio
import os
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import support  # noqa: E402
import server  # noqa: E402


async def main() -> None:
    mode, hold, action, njobs = sys.argv[1], float(sys.argv[2]), sys.argv[3], int(sys.argv[4])
    timeout = float(sys.argv[5]) if len(sys.argv) > 5 else None
    home = Path(os.environ["HOME"])
    base = home / ".cache/narrate-mlx"
    modes = support.Modes(mode, hold)
    svc = server.Service(root=base / "jobs", lock_dir=base, home=home, environ=dict(os.environ), speak_dir=None, uv=None,
                         voices=support.VOICES, argv_builder=modes.argv, poll_s=0.1, grace_s=0.5, timeout_s=timeout)
    await svc.start()
    ids = []
    for i in range(njobs):
        r = await svc.job_start("speak", {"text": f"hello {i}"})
        ids.append(r.structured_content["job"]["id"])
    while not (svc.store.load(ids[0]) or {}).get("child"):
        await asyncio.sleep(0.05)
    for jid in ids:
        print(jid, flush=True)
    if action == "kill":
        os.kill(os.getpid(), signal.SIGKILL)
    await svc.shutdown()
    print("done", flush=True)


asyncio.run(main())
