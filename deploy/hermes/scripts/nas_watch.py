"""Hermes --monitor-script. Reads only the collector's local, non-secret snapshot."""

import json
import sys
import time
from pathlib import Path


def read_snapshot(path):
    with path.open() as stream:
        record = json.load(stream)
    if not 0 <= time.time() - record["at"] <= 420:
        raise ValueError("Stale or future reading")
    return record["snapshot"]


if __name__ == "__main__":
    try:
        value = read_snapshot(Path(__file__).resolve().parents[1] / "nas-status.json")
        print(json.dumps(value, sort_keys=True))
    except (OSError, ValueError, KeyError, TypeError):
        sys.exit("NAS snapshot missing, stale or invalid. Check the collector and MCP service.")
