"""Private PDF extraction service for the public Compose deployment."""
import asyncio
import json
import sys

from fastapi import FastAPI, HTTPException, Request

MAX_BYTES = 10 * 1024 * 1024
MAX_CHARS = 500_000
app = FastAPI(docs_url=None, openapi_url=None, redoc_url=None)
slot = asyncio.Semaphore(1)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/extract")
async def extract(request: Request):
    if slot.locked():
        raise HTTPException(429, "PDF parser is busy. Try again shortly.")
    async with slot:
        content = bytearray()
        async for part in request.stream():
            if len(content) + len(part) > MAX_BYTES:
                raise HTTPException(413, "PDF exceeds the size limit")
            content.extend(part)
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "grounded.pdf_worker", stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            output, _ = await asyncio.wait_for(proc.communicate(content), timeout=20)
        except TimeoutError:
            raise HTTPException(422, "PDF extraction timed out") from None
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        if proc.returncode:
            raise HTTPException(422, "Could not process this PDF within the resource limits")
        result = json.loads(output)
        if "error" in result:
            raise HTTPException(422, result["error"])
        return result
