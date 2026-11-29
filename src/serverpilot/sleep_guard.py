"""Keep this Mac from idle sleep while queued jobs wait or run.

The job queue's dispatcher runs in the daemon on this Mac. Asleep, it starts
nothing and notices no job ending, so cards that finished work stay held until
it wakes. While any job is in play, ``caffeinate -i`` holds off idle sleep; it
is tied to the daemon's own PID, so it ends with the daemon. Closing the lid or
shutting down still stops the queue, which the App says.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from typing import Any

CAFFEINATE = "/usr/bin/caffeinate"


class SleepGuard:
    def __init__(self, spawn: Callable[..., Any] = subprocess.Popen, platform: str = sys.platform) -> None:
        self._spawn = spawn
        self._platform = platform
        self._process: Any = None

    @property
    def holding(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def hold(self, wanted: bool) -> None:
        if self._platform != "darwin":
            return
        if wanted and not self.holding:
            self._process = self._spawn(
                [CAFFEINATE, "-i", "-w", str(os.getpid())],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        elif not wanted and self.holding:
            self._process.terminate()
            self._process = None
