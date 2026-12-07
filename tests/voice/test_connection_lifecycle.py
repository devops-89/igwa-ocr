"""Opening and cleanup regressions, including real loopback Uvicorn upgrades."""

import asyncio
import json
import socket
from time import sleep

import pytest
import uvicorn
from pymongo.errors import ConfigurationError
from starlette.testclient import WebSocketDenialResponse
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from backend import db
from backend.voice import routes
from backend.voice.settings import get_settings
from tests.test_chat_history import auth, hc, mongo, users
from tests.voice.test_voice_routes import LIVE, voice


def test_dns_configuration_failure_is_not_an_invalid_token(voice, monkeypatch, caplog):
    client, _ = voice

    def unavailable():
        raise ConfigurationError("The DNS operation timed out. sensitive fixture")

    monkeypatch.setattr(db, "get_db", unavailable)
    with pytest.raises(WebSocketDenialResponse) as rejected:
        with client.websocket_connect(LIVE, headers=client.alice):
            pytest.fail("Storage failure must not authenticate the socket")
    assert rejected.value.status_code == 503
    assert rejected.value.json()["code"] == "auth_unavailable"

    with caplog.at_level("INFO"):
        db.startup()
    assert "mongodb_dns_timeout" in caplog.text
    assert "sensitive fixture" not in caplog.text


def test_authentication_has_a_bounded_opening_deadline(voice, monkeypatch):
    client, _ = voice
    monkeypatch.setenv("VOICE_AUTH_TIMEOUT", "0.05")
    get_settings.cache_clear()

    verified = routes.auth.verify_access_token

    def delayed(token):
        sleep(.25)
        return verified(token)

    monkeypatch.setattr(routes.auth, "verify_access_token", delayed)
    with pytest.raises(WebSocketDenialResponse) as rejected:
        with client.websocket_connect(LIVE, headers=client.alice):
            pytest.fail("Socket unexpectedly accepted")
    assert rejected.value.status_code == 503
    assert rejected.value.json()["code"] == "auth_timeout"


@pytest.mark.parametrize("protocol", ["websockets", "websockets-sansio"])
def test_loopback_open_close_reconnect_and_history(voice, monkeypatch, caplog, protocol):
    client, _ = voice
    verified = routes.auth.verify_access_token

    def slow_for_one_connection(token):
        if token == "slow":
            sleep(.3)
        return verified(token)

    monkeypatch.setattr(routes.auth, "verify_access_token", slow_for_one_connection)

    async def event(ws, kind):
        async with asyncio.timeout(4):
            async for message in ws:
                if isinstance(message, str):
                    value = json.loads(message)
                    if value["type"] == kind:
                        return value
                    assert value["type"] != "error", value
        pytest.fail(f"Socket closed before {kind}")

    async def run():
        config = uvicorn.Config(client.app, ws=protocol, lifespan="off", log_config=None, access_log=False)
        server = uvicorn.Server(config)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            url = f"ws://127.0.0.1:{listener.getsockname()[1]}{LIVE}"
            server_task = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(4):
                    while not server.started:
                        await asyncio.sleep(.005)

                # Abort before the underlying legacy protocol creates transfer_data_task.
                with pytest.raises(TimeoutError):
                    async with connect(url, proxy=None, open_timeout=.05,
                                       additional_headers={"Authorization": "Bearer slow"}):
                        pytest.fail("Expected the client opening deadline to expire")

                with pytest.raises(InvalidStatus) as rejected:
                    async with connect(url, proxy=None, additional_headers={"Authorization": "Bearer invalid"}):
                        pytest.fail("Invalid JWT was accepted")
                assert rejected.value.response.status_code == 401

                # Disconnect after HTTP upgrade and before sending session.start.
                async with connect(url, proxy=None, additional_headers=client.alice):
                    pass

                async with connect(url, proxy=None, additional_headers=client.alice) as ws:
                    await ws.send(json.dumps({"type": "session.start"}))
                    cid = (await event(ws, "session.started"))["conversation_id"]
                    await ws.send(bytes(640))
                    assert (await event(ws, "transcript.assistant"))["text"]
                    await event(ws, "history.saved")
                    await event(ws, "history.saved")
                    await ws.send('{"type":"session.end"}')
                    await ws.wait_closed()
                    assert ws.close_code == 1000

                async with connect(url, proxy=None, additional_headers=client.alice) as ws:
                    await ws.send(json.dumps({"type": "session.start", "conversation_id": cid}))
                    assert (await event(ws, "session.started"))["conversation_id"] == cid
                    await ws.send('{"type":"session.end"}')
                    await ws.wait_closed()
                return cid
            finally:
                server.should_exit = True
                await asyncio.wait_for(server_task, 5)

    cid = asyncio.run(run())
    history = client.get(f"/python/chat/conversations/{cid}/messages?format=raw", headers=client.alice)
    assert history.status_code == 200
    assert {item["role"] for item in history.json()["data"]["messages"] if item["source"] == "voice"} == {
        "user", "assistant",
    }
    assert "transfer_data_task" not in caplog.text
    assert "Exception in ASGI application" not in caplog.text
