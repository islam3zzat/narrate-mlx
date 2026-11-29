"""A supervisor that is slow to start (delay before it forks and writes sup.json): the real jobsup afterwards."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import jobsup  # noqa: E402

time.sleep(1.5)
sys.exit(jobsup.main(sys.argv[1:]))
