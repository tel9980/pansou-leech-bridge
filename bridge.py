"""Backward-compatible entry point: ``python3 bridge.py <command>``."""
from __future__ import annotations

import sys

import pansou_bridge


def main() -> int:
    return pansou_bridge.main()


if __name__ == "__main__":
    sys.exit(pansou_bridge.main())

sys.modules[__name__] = pansou_bridge
