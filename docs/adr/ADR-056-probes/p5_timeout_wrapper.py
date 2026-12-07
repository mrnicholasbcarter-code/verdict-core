#!/usr/bin/env python3
"""P5-2: `timeout -k` as the only bound on a child, polled by returncode, no client signal.

Starts `timeout -k 1 1 sleep 30` with asyncio.create_subprocess_exec and polls
`returncode` without calling kill, terminate or send_signal. Prints the code and
the time it took. Also runs `timeout -k 1 1 sh -c 'trap "" TERM; sleep 30'`, whose child ignores
TERM, to show the `-k` stage: `timeout` re-raises SIGKILL on itself, which asyncio
reports as returncode -9 (the shell's 137 is not what a Python client sees).
Harmless: no root, no scope, no unit.
"""

import asyncio
import time


async def run(*argv: str) -> None:
    proc = await asyncio.create_subprocess_exec(*argv)
    start = time.monotonic()
    while proc.returncode is None and time.monotonic() - start < 6:
        await asyncio.sleep(0.05)
    print(
        f"{' '.join(argv[:5])}: returncode={proc.returncode} after {time.monotonic() - start:.1f}s"
    )


async def main() -> None:
    await run("timeout", "-k", "1", "1", "sleep", "30")
    await run("timeout", "-k", "1", "1", "sh", "-c", "trap '' TERM; sleep 30")


asyncio.run(main())
