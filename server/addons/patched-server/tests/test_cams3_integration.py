"""Exercise the add-on's real aiohttp routes; replace only external services."""
import asyncio
import base64
from contextlib import suppress
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import time
import types
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from aiohttp import WSServerHandshakeError, web
from aiohttp.test_utils import TestClient, TestServer

FILES = Path(__file__).resolve().parents[1] / "files"
CAM_HEADERS = {"Device-Id": "02:00:00:00:00:01", "Authorization": "Bearer " + "a" * 32}
BRIDGE_HEADERS = {"Authorization": "Bearer test-bridge-only"}
CAM_PATH = "/hg/cam/v1/ws"
PHOTO_TOOL = "self.camera.take_photo"
PHOTO_PATH = "/hg/api/device_call"


def add_module(modules, name, **attrs):
    parent, _, leaf = name.rpartition(".")
    if parent and parent not in modules:
        add_module(modules, parent)
    module = types.ModuleType(name)
    module.__path__ = []
    module.__dict__.update(attrs)
    modules[name] = module
    if parent:
        setattr(modules[parent], leaf, module)
    return module


def load(modules, name):
    package, _, leaf = name.rpartition(".")
    if package not in modules:
        add_module(modules, package)
    filename = FILES / (name.replace(".", "/") + ".py")
    spec = importlib.util.spec_from_file_location(name, filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    modules[name] = sys.modules[name] = module
    setattr(modules[package], leaf, module)
    spec.loader.exec_module(module)
    return module


class BaseHandler:
    def __init__(self, config):
        self.config = config
        self.logger = MagicMock()

    def _add_cors_headers(self, response):
        pass

    async def handle_options(self, request):
        return web.Response()


class AuthToken:
    def __init__(self, key):
        pass

    def verify_token(self, value):
        return (True, "test-robot") if value == "test-robot-token" else (False, None)


class StubSetup(BaseHandler):
    def __init__(self, config, *_):
        super().__init__(config)

    def register(self, app):
        pass

    handle_get = handle_post = handle_download = BaseHandler.handle_options


class Cams3HttpFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.robot = AsyncMock(return_value='{"success":true,"action":"RESPONSE","response":"robot"}')
        self.robot_connection = types.SimpleNamespace(mcp_client=object())
        self.registry = Mock(return_value=self.robot_connection)
        self.provider = Mock()
        self.provider.response.return_value = "CamS3 view"
        self.factory = Mock(return_value=self.provider)
        self.cfg = {
            "server": {"auth_key": "test-server-only", "ip": "127.0.0.1", "http_port": 8003},
            "hg_bridge": {"enabled": True, "token": "test-bridge-only"},
            "hg_cam": {"enabled": True, "key": "a" * 32, "devices": [CAM_HEADERS["Device-Id"]],
                       "capture_timeout_s": 0.25},
            "selected_module": {"VLLM": "TestVision"},
            "VLLM": {"TestVision": {"type": "openai_en", "model_name": "fixture"}},
        }
        logger = MagicMock()
        modules = {}
        add_module(modules, "config.logger", setup_logging=lambda: logger)
        add_module(modules, "config.config_loader", get_private_config_from_api=AsyncMock())
        add_module(modules, "core.api.base_handler", BaseHandler=BaseHandler)
        add_module(modules, "core.api.ota_handler", OTAHandler=StubSetup)
        add_module(modules, "core.api.admin_handler", AdminHandler=StubSetup)
        add_module(modules, "core.api.device_registry", get=self.registry)
        add_module(modules, "core.utils.auth", AuthToken=AuthToken)
        add_module(modules, "core.utils.util", get_vision_url=Mock(), is_valid_image_file=Mock())
        add_module(modules, "core.utils.vllm", create_instance=self.factory)
        add_module(modules, "core.providers.tools.device_mcp.mcp_handler", call_mcp_tool=self.robot)
        add_module(modules, "plugins_func.register", Action=types.SimpleNamespace(RESPONSE=types.SimpleNamespace(name="RESPONSE")))
        runtime_modules = patch.dict(sys.modules, modules)
        runtime_modules.start()
        self.addCleanup(runtime_modules.stop)
        for name in ("core.api.hg_bridge", "core.api.vision_handler"):
            load(modules, name)
        self.modules = modules

    async def start_http(self):
        http = load(self.modules, "core.http_server")
        server = http.SimpleHttpServer(self.cfg)
        self.server = server
        ready = asyncio.get_running_loop().create_future()

        def app_runner(app):
            ready.set_result(app)
            return types.SimpleNamespace(setup=AsyncMock())

        with patch.object(web, "AppRunner", side_effect=app_runner), patch.object(web, "TCPSite") as site:
            site.return_value.start = AsyncMock()
            start = asyncio.create_task(server.start())
            try:
                app = await asyncio.wait_for(ready, 2)
            finally:
                start.cancel()
                with suppress(asyncio.CancelledError):
                    await start

        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def post_photo(self, question="What do you see?", headers=BRIDGE_HEADERS):
        async with self.client.post(PHOTO_PATH, headers=headers,
                                    json={"tool": PHOTO_TOOL, "args": {"question": question}}) as response:
            return response.status, await response.json()

    def assert_robot(self, response, question):
        status, payload = response
        self.assertEqual(status, 200)
        self.assertEqual(set(payload), {"ok", "tool", "result"}, payload)
        self.assertEqual((payload["ok"], payload["tool"]), (True, PHOTO_TOOL))
        self.assertEqual(json.loads(payload["result"])["response"], "robot")
        self.provider.response.assert_not_called()
        self.robot.assert_awaited_once_with(self.robot_connection, self.robot_connection.mcp_client,
                                           "self_camera_take_photo", json.dumps({"question": question}), timeout=45)


class CamHubImportFailure(Cams3HttpFixture):
    async def test_missing_hub_import_leaves_ota_vision_and_bridge_available(self):
        # Exercise the real module import and app startup, not just initialization.
        with patch.dict(sys.modules, {"core.api.cam_hub": None}):
            await self.start_http()
        self.assertIsNone(self.server.cam_hub)
        async with self.client.post("/xiaozhi/ota/") as response:
            self.assertEqual(response.status, 200)
        async with self.client.post("/mcp/vision/explain") as response:
            self.assertEqual(response.status, 401)
        with self.assertRaises(WSServerHandshakeError) as rejected:
            await self.client.ws_connect(CAM_PATH, headers=CAM_HEADERS)
        self.assertEqual(rejected.exception.status, 404)
        self.assert_robot(await self.post_photo(), "What do you see?")


class Cams3Integration(Cams3HttpFixture):
    @classmethod
    def setUpClass(cls):
        cls.jpeg = subprocess.check_output([
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=blue:size=640x480:rate=1",
            "-frames:v", "1", "-c:v", "mjpeg", "-f", "image2pipe", "pipe:1",
        ])

    async def asyncSetUp(self):
        await super().asyncSetUp()
        load(self.modules, "core.api.cam_hub")
        await self.start_http()

    async def camera(self):
        ws = await self.client.ws_connect(CAM_PATH, headers=CAM_HEADERS)
        self.addAsyncCleanup(ws.close)
        await ws.send_json({"type": "hello", "fw": "cams3-nous-0.1.0"})
        return ws

    async def reply(self, ws, command_id, image):
        await ws.send_json({"type": "photo", "id": command_id, "bytes": len(image),
                            "w": 640, "h": 480, "capture_ms": 50})
        await ws.send_bytes(image)

    async def test_fresh_camera_photo_works_without_robot(self):
        self.registry.return_value = None
        ws = await self.camera()
        request = asyncio.create_task(self.post_photo())
        command = await ws.receive_json(timeout=1)
        self.assertEqual(command["type"], "capture")
        self.assertEqual(command["size"], "VGA")
        await self.reply(ws, command["id"], self.jpeg)
        status, body = await request
        self.assertEqual(set(body), {"ok", "tool", "result"}, body)
        self.assertEqual((status, body["ok"], body["tool"]), (200, True, PHOTO_TOOL))
        self.assertEqual(json.loads(body["result"]),
                         {"success": True, "action": "RESPONSE", "response": "CamS3 view"})
        self.registry.assert_not_called()
        self.robot.assert_not_awaited()
        self.factory.assert_called_once_with("openai_en", self.cfg["VLLM"]["TestVision"])
        self.provider.response.assert_called_once_with("What do you see?", base64.b64encode(self.jpeg).decode())

    async def test_offline_falls_back(self):
        self.assert_robot(await self.post_photo(), "What do you see?")

    async def test_slow_camera_falls_back(self):
        ws = await self.camera()
        start = time.monotonic()
        request = asyncio.create_task(self.post_photo())
        self.assertEqual((await ws.receive_json(timeout=1))["type"], "capture")
        self.assert_robot(await asyncio.wait_for(request, 1.5), "What do you see?")
        self.assertLess(time.monotonic() - start, 1.5)

    async def test_bad_jpeg_falls_back(self):
        ws = await self.camera()
        request = asyncio.create_task(self.post_photo())
        command = await ws.receive_json(timeout=1)
        await self.reply(ws, command["id"], b"\xff\xd8not-a-jpeg\xff\xd9")
        self.assert_robot(await asyncio.wait_for(request, 1.5), "What do you see?")

    async def test_reserved_prefix_is_forwarded_unchanged(self):
        ws = await self.camera()
        question = "__hg_face_probe café  "
        self.assert_robot(await self.post_photo(question), question)
        with self.assertRaises(asyncio.TimeoutError):
            await ws.receive(timeout=0.05)

    async def test_leading_whitespace_before_faceid_uses_robot_unchanged(self):
        question = " \t__hg_faceid__ identify café  "
        with patch.object(self.server.cam_hub, "request_photo", new_callable=AsyncMock,
                          return_value=self.jpeg) as capture:
            self.assert_robot(await self.post_photo(question), question)
            capture.assert_not_awaited()

    async def test_camera_key_does_not_authorize_bridge(self):
        status, _ = await self.post_photo(headers=CAM_HEADERS)
        self.assertEqual(status, 403)
        self.robot.assert_not_awaited()

    async def test_camera_handshake_refuses_wrong_key_or_unknown_mac(self):
        for headers in ({**CAM_HEADERS, "Authorization": "Bearer wrong"},
                        {**CAM_HEADERS, "Device-Id": "02:00:00:00:00:02"},
                        {"Device-Id": CAM_HEADERS["Device-Id"]}):
            with self.subTest(headers=list(headers)):
                with self.assertRaises(WSServerHandshakeError) as rejected:
                    await self.client.ws_connect(CAM_PATH, headers=headers)
                self.assertEqual(rejected.exception.status, 401)

    async def test_web_test_client_does_not_skip_robot_token(self):
        for auth in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": CAM_HEADERS["Authorization"]}):
            headers = {"Client-Id": "web_test_client", "Device-Id": "test-robot", **auth}
            async with self.client.post("/mcp/vision/explain", headers=headers) as response:
                self.assertEqual(response.status, 401)
                self.assertFalse((await response.json())["success"])
        self.factory.assert_not_called()
