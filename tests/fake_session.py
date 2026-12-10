"""A GdbSession that runs tests/fake_gdb.py instead of a real gdb.

Shared by the negative-test modules. (Several older modules carry their own
copy of this class; they predate this file and are left as they are.)
"""

from __future__ import annotations

import asyncio
import os
import sys

from buddy_debugger.session import GdbSession

FAKE_GDB = os.path.join(os.path.dirname(__file__), "fake_gdb.py")


class FakeGdbSession(GdbSession):
    """GdbSession speaking to the fake MI process; records what it writes."""

    def __init__(self, gdb_path: str = "gdb", **kwargs) -> None:
        kwargs.pop("cwd", None)
        super().__init__(sys.executable, **kwargs)
        #: Every MI line written to the fake, token stripped, in order.
        self.written: list[str] = []

    async def _spawn(self, mi_version):  # type: ignore[override]
        self._eof = False
        self._ready.clear()
        self._exited.clear()
        argv = [sys.executable, FAKE_GDB, f"--interpreter={mi_version}", "-q", "-nx"]
        self.proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._reader_task = asyncio.create_task(self._read_loop())
        await asyncio.wait_for(self._ready.wait(), timeout=20)
        for command in ("-gdb-set confirm off", "-gdb-set pagination off"):
            await self.send(command, timeout=10)

    async def _raw_write(self, line: str) -> None:  # type: ignore[override]
        self.written.append(line.lstrip("0123456789"))
        await super()._raw_write(line)
