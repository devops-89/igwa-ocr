"""Loopback-only browser adapter. Run with Python 3.11+ from the project venv."""
import argparse
import asyncio
import logging
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request, WebSocket
from fastapi.responses import FileResponse
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

ROOT = Path(__file__).parent
PATH = "/python/chat/voice/transcribe"
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
quiet = logging.Logger("local.dictation")
quiet.disabled = True


@app.get("/")
@app.get("/app.js")
@app.get("/pcm.js")
@app.get("/style.css")
async def asset(request: Request):
    name = request.url.path[1:] or "index.html"
    return FileResponse(ROOT / name, headers={
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'self'; connect-src 'self' ws://127.0.0.1:8765; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    })


async def pump(browser, backend):
    async def send():
        while True:
            frame = await browser.receive()
            if frame["type"] == "websocket.disconnect":
                return
            await backend.send(frame["bytes"] if frame.get("bytes") is not None else frame["text"])

    async def receive():
        async for message in backend:
            await browser.send_text(message.decode() if isinstance(message, bytes) else message)

    tasks = [asyncio.create_task(op()) for op in (send, receive)]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@app.websocket(PATH)
async def relay(ws: WebSocket):
    if (ws.headers.get("origin") != "http://127.0.0.1:8765"
            or ws.headers.get("host") != "127.0.0.1:8765" or ws.url.query):
        await ws.close()
        return
    await ws.accept()
    try:
        token = await asyncio.wait_for(ws.receive_text(), 5)
        if not token or not token.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in token):
            await ws.close(1008, "Invalid token format")
            return
        async with connect(f"ws://127.0.0.1:{app.state.port}{PATH}",
                           additional_headers={"Authorization": "Bearer " + token},
                           logger=quiet, open_timeout=8, close_timeout=1,
                           max_queue=8, compression=None) as backend:
            del token
            await ws.send_text('{"type":"relay.connected"}')
            await pump(ws, backend)
        await ws.close()
    except InvalidStatus:
        await ws.close(1008, "Upgrade denied. Check JWT, feature flag and session limits.")
    except Exception:
        try:
            await ws.close(1011, "Backend unavailable. Check chatbot port and server.")
        except Exception:
            pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend-port", type=int, default=8000)
    app.state.port = parser.parse_args().backend_port
    if not 1 <= app.state.port <= 65535 or app.state.port == 8765:
        parser.error("Choose a valid chatbot port other than 8765")
    uvicorn.run(app, host="127.0.0.1", port=8765, access_log=False,
                ws_max_size=16384, ws_max_queue=8, ws_per_message_deflate=False)
