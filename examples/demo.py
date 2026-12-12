"""Run the example stories: ``python -m examples.demo [name ...]`` (default: all)."""

import asyncio
import sys

from .scenarios import ALL


def main(names: list[str]) -> None:
    for name in names or list(ALL):
        if name not in ALL:
            sys.exit(f"unknown example {name!r}; choose from {', '.join(ALL)}")
        print(f"\n=== {name} ===")
        asyncio.run(ALL[name]())


if __name__ == "__main__":
    main(sys.argv[1:])
