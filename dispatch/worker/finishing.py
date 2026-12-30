"""What is left once the executor has ended: pushing the code, uploading the files. The server is told how far it is.

One small report on the task's existing events route, kind `finishing`: only when something changed, at most one every
REPORT_S. The server keeps the last one and never stores it as an event. Sent only to a server that asks for it
(`finishing` on the lease). A report that does not get through is made again with the numbers of that moment; it never
holds up the push or the upload."""
import asyncio
import time

EVENT = "finishing"      # the server's server/finishing.py EVENT
REPORT_S = 5
LOOK_S = 0.25


class Finishing:
    def __init__(self, post, log=lambda text: None):
        self.post, self.log = post, log        # post(payload) -> HTTP status
        self.ended = asyncio.Event()
        self.done_at = None
        self.stage_at = None
        self.text = None
        self.facts = {"stage": None}
        self.top = (None, 0)                   # the file, and the most bytes said while it was the current one

    def begin(self, final_text=None):
        """The executor has ended. final_text: what it answered, shown before the files are up."""
        if self.done_at is None:
            self.done_at = time.monotonic()
            self.text = final_text if isinstance(final_text, str) else None
            self.ended.set()

    def _enter(self, stage):
        if self.facts["stage"] != stage:
            self.stage_at = time.monotonic()

    def push(self):
        self._enter("push")
        self.facts = {"stage": "push"}

    def upload(self, file, n, of, done, size):
        """From any thread. A part that is sent again does not move the number back, so a number that stands still
        means that nothing new has arrived."""
        self._enter("upload")
        which, most = self.top
        done = max(done, most) if which == (n, file) else done
        self.top = ((n, file), done)
        self.facts = {"stage": "upload", "file": file, "n": n, "of": of, "done": min(done, size), "size": size}

    def payload(self, facts, text):
        now = time.monotonic()
        out = {"v": 1, **facts, "done_ago_s": int(now - self.done_at)}
        if self.stage_at is not None:
            out["stage_ago_s"] = int(now - self.stage_at)
        if text is not None:
            out["final_text"] = text
        return out

    async def run(self):
        said = None
        await self.ended.wait()
        if not self.facts["stage"]:
            # Allow a fast directory scan to include file 1 in the first report, without waiting for packing.
            await asyncio.sleep(LOOK_S)
        while True:
            facts, text = self.facts, self.text
            if facts == said and text is None:
                await asyncio.sleep(LOOK_S)
                continue
            try:
                status = await self.post(self.payload(facts, text))
            except Exception as exc:
                self.log(f"progress report failed: {type(exc).__name__}")
                status = 0
            if status == 200:
                said, self.text = facts, None
            elif status == 409:                # not this worker's order any more; the renewal deals with that
                return
            await asyncio.sleep(REPORT_S)
