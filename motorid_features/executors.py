"""Shut down worker pools without hiding a failure behind the remaining work."""

from __future__ import annotations

import sys
from concurrent.futures import Executor


def shutdown_executor(executor: Executor, *, failed: bool) -> None:
    """Leave immediately when a worker has already failed.

    Executor.__exit__ waits for every worker. A traceback then stays invisible
    until the other workers finish or the user hits Ctrl-C.
    """
    try:
        executor.shutdown(wait=not failed, cancel_futures=failed)
    except TypeError:
        executor.shutdown(wait=not failed)
    if failed:
        sys.stderr.flush()
