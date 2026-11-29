"""A supervisor that never enforces its deadline (for the server-side backstop test): the real jobsup with a far deadline."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import jobsup  # noqa: E402

args = list(sys.argv[1:])
args[1] = repr(time.time() + 80000)
sys.exit(jobsup.main(args))
