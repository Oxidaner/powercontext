# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Plugin API limits, reload and reservation lifetime across ASGI and host calls."""

import asyncio
import json
import os
import stat
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from starlette.requests import Request

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.plugins.host_protocol import SpoolBodyRef
from powercontext.plugins import Route
from powercontext.server.app import PluginCallError, call_plugin_api, create_app
from powercontext.server.factory import create_server_app
from powercontext.server.plugin_hosts import PluginHostTimeout
from powercontext.server.settings import McpConfig, ServerSettings
from powercontext.server.upload_spool import UploadSpoolManager
from tests.e2e.plugin_server import running_server
from tests.test_server_http_limits import _invoke

URL = "/v1/plugins/files/api/upload"


def route(body="binary", limit=None):
    return Route(
        method="POST", path="/upload", access="authenticated", handler="upload", body=body, max_body_bytes=limit
    )


def mount(app, root, handler, **limits):
    spool = UploadSpoolManager(root, **limits)
    app.state.upload_spool = spool
    versions = [SimpleNamespace(spec=SimpleNamespace(api=SimpleNamespace(routes=[route()])))]
    app.state.plugin_manager = SimpleNamespace(
        loaded_manifest=lambda name: versions[-1], host=lambda name: SimpleNamespace(call=handler)
    )
    return spool, versions


def test_plugin_free_startup_needs_no_writable_spool(tmp_path):
    # A file at the spool root also denies creation to privileged test processes.
    home = tmp_path / "home"
    home.mkdir()
    (home / "plugin-upload-spool").touch()

    async def scenario():
        async with running_server(tmp_path, plugins=None) as client:
            assert (await client.get("/health/ready")).status_code == 200

    asyncio.run(scenario())


def test_binary_budget_fits_one_configured_maximum(tmp_path, monkeypatch):
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path / "home"))
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    ceiling = 160 * 1024 * 1024
    app = create_server_app(
        settings=ServerSettings(
            plugins_dir=plugins,
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
            plugin_api_max_body_bytes=ceiling,
            mcp=McpConfig(enabled=False),
        )
    )

    async def host(method, *, body, **kwargs):
        assert body.size == ceiling and (await asyncio.to_thread(Path(body.path).stat)).st_size == ceiling
        blocked, _ = await _invoke(app, [b"x"], path=URL)
        assert blocked[0]["status"] == 503
        return SimpleNamespace(outcome="ok", result=("none",))

    async def scenario():
        async with app.router.lifespan_context(app):
            manifest = SimpleNamespace(spec=SimpleNamespace(api=SimpleNamespace(routes=[route()])))
            app.state.plugin_manager = SimpleNamespace(
                loaded_manifest=lambda name: manifest, host=lambda name: SimpleNamespace(call=host)
            )
            chunk = b"x" * (1024 * 1024)
            out, _ = await _invoke(app, [chunk] * (ceiling // len(chunk)), path=URL)
            assert out[0]["status"] == 204

    asyncio.run(scenario())


def test_bodyless_route_checks_chunked_body_before_calling_host(tmp_path):
    calls = []

    async def host(method, *, body, **kwargs):
        calls.append(body)
        return SimpleNamespace(outcome="ok", result=("none",))

    async def scenario():
        app = create_server_app(settings=ServerSettings(plugin_api_max_body_bytes=1024, mcp=McpConfig(enabled=False)))
        spool, versions = mount(app, tmp_path, host)
        versions[-1].spec.api.routes = [route("none")]
        try:
            out, reads = await _invoke(app, [b"x" * 1024, b"y", b"unused"], path=URL)
            assert out[0]["status"] == 413 and reads == 2 and not calls
            for chunks in ([], [b"x" * 1024]):
                out, _ = await _invoke(app, chunks, path=URL)
                assert out[0]["status"] == 204
            assert calls == [None, None]
        finally:
            spool.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", [False, True])
def test_busy_spool_cleanup_preserves_host_outcome(tmp_path, monkeypatch, cancel):
    async def host(method, **kwargs):
        if cancel:
            raise asyncio.CancelledError
        raise PluginHostTimeout("files")

    async def scenario():
        app = create_app()
        spool, _ = mount(app, tmp_path, host, max_concurrent_spools=1, max_in_flight_bytes=1)
        try:
            spool.open()
            with monkeypatch.context() as patch:
                patch.setattr(Path, "unlink", Mock(side_effect=PermissionError("file is open")))
                for _ in range(2):
                    if cancel:
                        with pytest.raises(asyncio.CancelledError):
                            await _invoke(app, [b"x"], path=URL)
                    else:
                        out, _ = await _invoke(app, [b"x"], path=URL)
                        assert out[0]["status"] == 504
        finally:
            spool.close()
        assert not list(tmp_path.rglob("*.spool"))

    asyncio.run(scenario())


def test_cancellation_waits_for_in_flight_disk_write(tmp_path, monkeypatch):
    async def scenario():
        manager = UploadSpoolManager(tmp_path)
        manager.open()
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        fdopen = os.fdopen
        closed_during_write = []

        def delayed_writer(*args, **kwargs):
            stream = fdopen(*args, **kwargs)
            write = stream.write

            def delayed_write(data):
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5)
                closed_during_write.append(stream.closed)
                return write(data)

            stream.write = delayed_write
            return stream

        async def upload():
            async def chunks():
                yield b"upload"

            with manager.reserve() as spool:
                await spool.write(chunks())

        try:
            monkeypatch.setattr(os, "fdopen", delayed_writer)
            task = asyncio.create_task(upload())
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert closed_during_write == [False]
            assert not list(tmp_path.rglob("*.spool"))
        finally:
            release.set()
            manager.close()

    asyncio.run(scenario())


def test_streaming_limits_and_release(tmp_path):
    async def host(method, *, body, **kwargs):
        assert isinstance(body, SpoolBodyRef)
        file = Path(body.path)
        assert stat.S_IMODE((await asyncio.to_thread(file.stat)).st_mode) == 0o600
        assert body.size == 1024 and await asyncio.to_thread(file.read_bytes) == b"x" * 1024
        return SimpleNamespace(outcome="ok", result=("none",))

    async def scenario():
        app = create_server_app(settings=ServerSettings(plugin_api_max_body_bytes=1024, mcp=McpConfig(enabled=False)))
        spool, _ = mount(app, tmp_path, host, max_in_flight_bytes=1024)
        try:
            for header in ([], [(b"content-length", b"bad")], [(b"content-length", b"1")]):
                out, reads = await _invoke(app, [b"x" * 1024, b"x", b"unused"], headers=header, path=URL)
                assert reads == 2 and out[0]["status"] == 413
                assert json.loads(out[1]["body"])["error"]["code"] == "request_too_large"
                assert not list(tmp_path.rglob("*.spool"))
                out, _ = await _invoke(app, [b"x" * 1024], headers=header, path=URL)
                assert out[0]["status"] == 204
            out, reads = await _invoke(
                app, headers=[(b"content-length", b"bad"), (b"content-length", b"1025")], path=URL
            )
            assert reads == 0 and out[0]["status"] == 413
        finally:
            spool.close()

    asyncio.run(scenario())


def test_backpressure_and_cancellation(tmp_path):
    async def scenario():
        blocked = asyncio.Event()

        async def host(method, **kwargs):
            blocked.set()
            await asyncio.Event().wait()

        app = create_app()
        spool, _ = mount(app, tmp_path, host, max_concurrent_spools=2, max_in_flight_bytes=5)

        async def upload(data):
            async def receive():
                return {"type": "http.request", "body": data}

            return await call_plugin_api(
                "files",
                "upload",
                Request({"type": "http", "method": "POST", "app": app, "headers": [], "query_string": b""}, receive),
            )

        task = asyncio.create_task(upload(b"1234"))
        await asyncio.wait_for(blocked.wait(), 5)
        try:
            for _ in range(2):
                result = await upload(b"12")
                assert result.status_code == 503 and result.headers["Retry-After"] == "1"
            with spool.reserve():
                assert (await upload(b"")).status_code == 503
            assert len(list(tmp_path.rglob("*.spool"))) == 1
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not list(tmp_path.rglob("*.spool"))
        spool.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(("new_body", "limit"), [("binary", 1), ("json", 3)])
def test_reload_stream_once(tmp_path, new_body, limit):
    async def host(method, *, body, **kwargs):
        assert body == {}
        return SimpleNamespace(outcome="ok", result=("none",))

    app = create_app()
    spool, versions = mount(app, tmp_path, host)
    messages = iter([b"{", b"}"])

    async def receive():
        chunk = next(messages)
        versions.append(SimpleNamespace(spec=SimpleNamespace(api=SimpleNamespace(routes=[route(new_body, limit)]))))
        return {"type": "http.request", "body": chunk, "more_body": chunk == b"{"}

    request = Request({"type": "http", "app": app, "method": "POST", "headers": [], "query_string": b""}, receive)
    if limit == 1:
        with pytest.raises(PluginCallError) as exc:
            asyncio.run(call_plugin_api("files", "upload", request))
        assert exc.value.status == 413
    else:
        assert asyncio.run(call_plugin_api("files", "upload", request)).status_code == 204
    assert not list(tmp_path.rglob("*.spool"))
    spool.close()


def test_restart_reclaims_only_abandoned_spools(tmp_path):
    abandoned = tmp_path / "123-aaaaaaaaaaaa"
    abandoned.mkdir()
    (abandoned / "upload.spool").touch()
    abandoned.with_suffix(".lock").touch()
    live = UploadSpoolManager(tmp_path)
    other = UploadSpoolManager(tmp_path)
    active = live.open() / "live.spool"
    active.touch()
    other.open()
    assert active.exists() and not abandoned.exists()
    live.close()
    other.close()
    assert not list(tmp_path.iterdir())
