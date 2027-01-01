"""CPU priority for maintenance. Never renice the event loop or a shared request worker."""
import asyncio
import contextvars
import os
import sys
import threading
from concurrent.futures import ThreadPoolExecutor


def lower_priority():
    # Linux applies nice to a thread. Other systems can affect the entire process.
    if sys.platform == "linux":
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 19)
        except (AttributeError, OSError):
            pass


# Keep bulk startup work serial. Request threads stay available even if a
# missing release asset has to be built or a history scan takes minutes.
_pool = ThreadPoolExecutor(max_workers=1, initializer=lower_priority, thread_name_prefix="maintenance")


async def run(fn, *args):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_pool, contextvars.copy_context().run, fn, *args)
