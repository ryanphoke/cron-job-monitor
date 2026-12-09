"""Example: a scheduled Python job reporting to the monitor.

    HEALTHPING_URL=http://localhost:8000/ping/<id> python examples/nightly_report.py
    HEALTHPING_URL=... python examples/nightly_report.py --fail   # simulate a crash
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "client"))

from healthping import monitor  # noqa: E402

PING_URL = os.environ["HEALTHPING_URL"]


@monitor(PING_URL)
def main() -> None:
    print("building report...")
    if "--fail" in sys.argv:
        raise RuntimeError("could not connect to the reporting database")
    print("report sent")


if __name__ == "__main__":
    main()
