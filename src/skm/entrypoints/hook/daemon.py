"""Foreground entry point for the protected local hook daemon."""

from __future__ import annotations

import argparse
import signal
import sys
from collections.abc import Sequence
from importlib.resources import files

from skm.bootstrap.hookd import run_daemon

__all__ = ["main"]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="skm-hookd", allow_abbrev=False)
    parser.add_argument("--bootstrap", help="bootstrap configuration for live policy evaluation")
    parser.add_argument(
        "--systemd-socket-unit", action="store_true", help="print the packaged user socket unit"
    )
    args = parser.parse_args(argv)
    if args.systemd_socket_unit:
        sys.stdout.write(
            files("skm.entrypoints.hook").joinpath("skm-hookd.socket").read_text(encoding="utf-8")
        )
        return 0
    stopped = False

    def stop(_signum: int, _frame: object) -> None:
        nonlocal stopped
        stopped = True

    previous_int = signal.signal(signal.SIGINT, stop)
    previous_term = signal.signal(signal.SIGTERM, stop)
    try:
        run_daemon(args.bootstrap, lambda: stopped)
    except (OSError, ValueError) as error:
        sys.stderr.write(f"skm-hookd: {error}\n")
        return 1
    finally:
        signal.signal(signal.SIGINT, previous_int)
        signal.signal(signal.SIGTERM, previous_term)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
