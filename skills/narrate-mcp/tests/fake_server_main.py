"""Test launcher: the real server module over stdio, wired to the fake CLI. Usage: fake_server_main.py <fake mode> [hold seconds]."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import support  # noqa: E402  (sets sys.path for the package)
import server  # noqa: E402

Path(os.environ["HOME"], "server.pid").write_text(str(os.getpid()))
modes = support.Modes(sys.argv[1], float(sys.argv[2])) if len(sys.argv) > 2 else support.Modes(sys.argv[1])


def factory():
    home = Path(os.environ["HOME"])
    base = home / ".cache/narrate-mlx"
    return server.Service(root=base / "jobs", lock_dir=base, home=home, environ=dict(os.environ), speak_dir=None, uv=None,
                          voices=support.VOICES, argv_builder=modes.argv, poll_s=0.2, grace_s=0.5)


server.main(factory)
