from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from pilot.core.server.daemon import PilotDaemon


def main() -> None:
    """Run the daemon for the whole host, or for one bench with --bench-root."""
    parser = argparse.ArgumentParser(prog="python -m pilot.core.server.daemon")
    parser.add_argument("--bench-root", type=Path, help="serve only this bench's Admin and task worker")
    arguments = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s", stream=sys.stdout
    )
    PilotDaemon(arguments.bench_root.resolve() if arguments.bench_root else None).run()


if __name__ == "__main__":
    main()
