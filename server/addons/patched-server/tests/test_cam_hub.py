"""Offline CamS3 tests: loopback aiohttp, synthetic frames, actual ffmpeg decode."""

import asyncio
import importlib.util
import io
import json
import logging
from pathlib import Path
import shutil
import sys
import unittest
from unittest.mock import patch

from aiohttp import WSServerHandshakeError, WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

_SOURCE = Path(__file__).resolve().parents[1] / "files/core/api/cam_hub.py"
_SPEC = importlib.util.spec_from_file_location("offline_cam_hub", _SOURCE)
assert _SPEC is not None and _SPEC.loader is not None
cam_hub = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = cam_hub
_SPEC.loader.exec_module(cam_hub)

_BASE = "/hg/cam/v1"
_WS = _BASE + "/ws"
_DEVICE = "02:ab:00:00:00:42"
_CAM_KEY = "synthetic-camera-key"
_BRIDGE_KEY = "synthetic-bridge-token"
_CAMERA = {"Authorization": f"Bearer {_CAM_KEY}", "Device-Id": _DEVICE}
_BRIDGE = {"Authorization": f"Bearer {_BRIDGE_KEY}"}
_HELLO = {"type": "hello", "fw": "cams3-nous-0.1.0", "rssi": -55}
_FFMPEG = shutil.which("ffmpeg")


def _jpeg(color, size=(640, 480)):
    buffer = io.BytesIO()
    with Image.new("RGB", size, color) as image:
        image.save(buffer, "JPEG")
    return buffer.getvalue()


def _photo(command, data, **extras):
    return {"type": "photo", "id": command["id"], "bytes": len(data),
            "w": 640, "h": 480, "capture_ms": 12, **extras}


class CamHubTests(unittest.IsolatedAsyncioTestCase):
    async def _start(self, *, bridge_guard=None, robot_auth=None, **overrides):
        config = {
            "hg_cam": {"enabled": True, "key": _CAM_KEY, "devices": [_DEVICE], **overrides},
            "hg_bridge": {"enabled": True, "token": _BRIDGE_KEY, "music_token": "synthetic-music-token"},
            "server": {"auth_key": "synthetic-robot-secret", "hg_ota_key": "synthetic-robot-ota",
                       "auth": robot_auth or {}},
        }
        hub = cam_hub.CamHub(config, logging.getLogger("offline.camera"))
        app = web.Application()
        hub.register(app, authorize_local=bridge_guard)
        client = TestClient(TestServer(app, host="127.0.0.1"))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return hub, client

    async def _status(self, client):
        async with client.get(_BASE + "/status", headers=_BRIDGE) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            return await response.json()

    async def _connect(self, client):
        ws = await client.ws_connect(_WS, headers=_CAMERA)
        await ws.send_json(_HELLO)
        async def wait_for_hello():
            while not (await self._status(client))["connected"]:
                await asyncio.sleep(0.001)
        await asyncio.wait_for(wait_for_hello(), 1)
        return ws

    async def _denied_upgrade(self, client, expected, headers, path=_WS):
        with self.assertRaises(WSServerHandshakeError) as caught:
            await client.ws_connect(path, headers=headers)
        self.assertEqual(caught.exception.status, expected)

    async def _reply(self, ws, command, image):
        await ws.send_json(_photo(command, image))
        await ws.send_bytes(image)

    async def test_upgrade_checks_path_method_key_and_allowlist_before_switching(self):
        hub, client = await self._start()
        self.assertTrue(hub.enabled)
        for key in ("bad-camera-key", "café", _BRIDGE_KEY, "synthetic-music-token",
                    "synthetic-robot-secret", "synthetic-robot-ota"):
            with self.subTest(key=key):
                await self._denied_upgrade(client, 401, {**_CAMERA, "Authorization": f"Bearer {key}"})
        await self._denied_upgrade(client, 401, {"Device-Id": _DEVICE})
        await self._denied_upgrade(client, 401, [*_CAMERA.items(), ("Authorization", "Bearer wrong")])
        await self._denied_upgrade(client, 401, [*_CAMERA.items(), ("Device-Id", "spoofed")])
        for mac in ("02:ab:00:00:00:43", _DEVICE.upper(), "not-a-mac"):
            with self.subTest(mac=mac):
                await self._denied_upgrade(client, 401, {**_CAMERA, "Device-Id": mac})
        await self._denied_upgrade(client, 404, _CAMERA, _WS + "/")
        await self._denied_upgrade(client, 404, _CAMERA, _WS + "?k=not-a-header")
        async with client.head(_WS, headers=_CAMERA) as response:
            self.assertEqual(response.status, 405)
        ws = await self._connect(client)
        self.assertFalse(ws.closed)
        self.assertEqual((await self._status(client))["fw"], "cams3-nous-0.1.0")

    async def test_disabled_and_reused_role_credentials_fail_closed(self):
        for overrides in ({"enabled": False}, {"key": ""}, {"devices": []},
                          {"key": _BRIDGE_KEY}, {"key": "synthetic-music-token"},
                          {"key": "synthetic-robot-secret"}, {"key": "synthetic-robot-ota"},
                          {"robot_auth": {"hg_bind_devices": [_DEVICE]}}):
            with self.subTest(overrides=overrides):
                hub, client = await self._start(**overrides)
                await self._denied_upgrade(client, 404, _CAMERA)
                self.assertFalse(hub.enabled)
                self.assertIsNone(await hub.request_photo())

    async def test_requires_hello_and_replacement_clears_pending_capture(self):
        hub, client = await self._start()
        unready = await client.ws_connect(_WS, headers=_CAMERA)
        self.assertFalse((await self._status(client))["connected"])
        self.assertIsNone(await hub.request_photo())
        await unready.send_json({"type": "photo", "id": "not-a-hello"})
        self.assertEqual((await unready.receive(timeout=1)).type, WSMsgType.CLOSE)
        self.assertEqual(unready.close_code, 1008)

        original = await self._connect(client)
        pending = asyncio.create_task(hub.request_photo())
        self.assertEqual((await original.receive_json(timeout=1))["type"], "capture")
        await self._denied_upgrade(client, 401, {**_CAMERA, "Authorization": "Bearer wrong"})
        self.assertTrue((await self._status(client))["connected"])
        replacement = await self._connect(client)
        self.assertIsNone(await asyncio.wait_for(pending, 1))
        self.assertIn((await original.receive(timeout=1)).type, (WSMsgType.CLOSE, WSMsgType.CLOSED))
        pending = asyncio.create_task(hub.request_photo())
        self.assertEqual((await replacement.receive_json(timeout=1))["type"], "capture")
        await replacement.close()
        self.assertIsNone(await asyncio.wait_for(pending, 1))
        self.assertFalse((await self._status(client))["connected"])

    async def test_fresh_photo_and_snapshot_not_cached_or_queued(self):
        self.assertIsNotNone(_FFMPEG, "install ffmpeg locally to exercise the real decoder")
        with patch.object(cam_hub, "_FFMPEG", _FFMPEG):
            hub, client = await self._start()
            ws = await self._connect(client)
            old, new = _jpeg("red"), _jpeg("blue")
            await ws.send_json(_photo({"id": "unsolicited"}, old))
            await ws.send_bytes(old)
            self.assertIsNone((await self._status(client))["last_photo_bytes"])
            pending = asyncio.create_task(hub.request_photo())
            first = await ws.receive_json(timeout=1)
            self.assertEqual({k: v for k, v in first.items() if k != "id"},
                             {"type": "capture", "size": "VGA", "quality": 12, "discard": 2})
            self.assertIsNone(await hub.request_photo())
            await self._reply(ws, first, old)
            self.assertEqual(await asyncio.wait_for(pending, 2), old)
            self.assertEqual((await self._status(client))["last_photo_bytes"], len(old))

            async def snapshot():
                async with client.get(_BASE + "/snapshot", headers=_BRIDGE) as response:
                    return response.status, response.content_type, response.headers["Cache-Control"], await response.read()

            pending_snapshot = asyncio.create_task(snapshot())
            second = await ws.receive_json(timeout=1)
            self.assertNotEqual(first["id"], second["id"])
            await self._reply(ws, second, new)
            self.assertEqual(await asyncio.wait_for(pending_snapshot, 2), (200, "image/jpeg", "no-store", new))
            await ws.close()
            async with client.get(_BASE + "/snapshot", headers=_BRIDGE) as response:
                self.assertEqual(response.status, 503)
                self.assertNotEqual(await response.read(), new)

    async def test_expired_header_wrong_id_and_interleaved_text_never_complete_next_capture(self):
        self.assertIsNotNone(_FFMPEG)
        with patch.object(cam_hub, "_FFMPEG", _FFMPEG):
            hub, client = await self._start(capture_timeout_s=0.5)
            ws = await self._connect(client)
            old, fresh = _jpeg("red"), _jpeg("green")
            pending = asyncio.create_task(hub.request_photo())
            expired = await ws.receive_json(timeout=1)
            await ws.send_json(_photo(expired, old))
            self.assertIsNone(await asyncio.wait_for(pending, 1))

            pending = asyncio.create_task(hub.request_photo())
            current = await ws.receive_json(timeout=1)
            await ws.send_bytes(old)  # Binary half of the timed-out header.
            await self._reply(ws, expired, old)  # A complete late reply.
            await ws.send_json(_photo(current, old))
            await ws.send_json({"type": "ack", "id": current["id"]})  # Break adjacency.
            await ws.send_bytes(old)
            duplicate = '{"id":"duplicate",' + json.dumps(_photo(current, old))[1:]
            await ws.send_str(duplicate)
            await ws.send_bytes(old)
            await self._reply(ws, current, fresh)
            self.assertEqual(await asyncio.wait_for(pending, 1), fresh)

    async def test_all_six_configured_sizes_decode(self):
        self.assertIsNotNone(_FFMPEG)
        with patch.object(cam_hub, "_FFMPEG", _FFMPEG):
            for size, w, h in (("QVGA", 320, 240), ("VGA", 640, 480), ("SVGA", 800, 600),
                               ("XGA", 1024, 768), ("HD", 1280, 720), ("UXGA", 1600, 1200)):
                with self.subTest(size=size):
                    hub, client = await self._start(default_size=size)
                    ws = await self._connect(client)
                    image = _jpeg("orange", (w, h))
                    pending = asyncio.create_task(hub.request_photo())
                    command = await ws.receive_json(timeout=1)
                    self.assertEqual(command["size"], size)
                    await ws.send_json(_photo(command, image, w=w, h=h))
                    await ws.send_bytes(image)
                    self.assertEqual(await asyncio.wait_for(pending, 1.5), image)

    async def test_invalid_photos_fail_closed_even_with_jpeg_markers_and_correct_header(self):
        self.assertIsNotNone(_FFMPEG)
        with patch.object(cam_hub, "_FFMPEG", _FFMPEG):
            hub, client = await self._start(max_bytes=10_000)
            ws = await self._connect(client)
            good = _jpeg("red")
            sos = good.index(b"\xff\xda") + 2
            entropy_at = sos + int.from_bytes(good[sos:sos + 2], "big")
            corrupt_scan = good[:entropy_at] + b"\x12" + b"\xff\xd9"
            for label, image, header in (
                ("framing", b"\xff\xd8fake\xff\xd9", {}),
                ("decoder", corrupt_scan, {}),
                ("dimensions", _jpeg("red", (320, 240)), {}),
                ("header dimensions", good, {"w": 1601}),
                ("byte mismatch", good, {"bytes": len(good) - 1}),
                ("concatenated", good + _jpeg("red", (8, 8)), {}),
            ):
                with self.subTest(label=label):
                    pending = asyncio.create_task(hub.request_photo())
                    command = await ws.receive_json(timeout=1)
                    await ws.send_json(_photo(command, image, **header))
                    await ws.send_bytes(image)
                    self.assertIsNone(await asyncio.wait_for(pending, 1.5))
                    self.assertIsNone((await self._status(client))["last_photo_bytes"])
            pending = asyncio.create_task(hub.request_photo())
            command = await ws.receive_json(timeout=1)
            await self._reply(ws, command, good)
            self.assertEqual(await asyncio.wait_for(pending, 1.5), good)

    async def test_error_and_oversized_binary_unblock_without_a_photo(self):
        hub, client = await self._start(max_bytes=2048)
        ws = await self._connect(client)
        pending = asyncio.create_task(hub.request_photo())
        command = await ws.receive_json(timeout=1)
        await ws.send_json({"type": "error", "id": command["id"], "reason": "capture_failed"})
        self.assertIsNone(await asyncio.wait_for(pending, 1))
        pending = asyncio.create_task(hub.request_photo())
        command = await ws.receive_json(timeout=1)
        await ws.send_json(_photo(command, bytes(2048)))
        await ws.send_bytes(bytes(2049))
        self.assertEqual((await ws.receive(timeout=1)).type, WSMsgType.CLOSE)
        self.assertEqual(ws.close_code, 1009)
        self.assertIsNone(await asyncio.wait_for(pending, 1))
        self.assertFalse((await self._status(client))["connected"])

    async def test_hd_photo_after_three_seconds_still_arrives(self):
        hub, client = await self._start(capture_timeout_s=5, default_size="HD")
        ws = await self._connect(client)
        image = _jpeg("blue", (1280, 720))
        with self.assertNoLogs("offline.camera", level="WARNING"):
            pending = asyncio.create_task(hub.request_photo())
            command = await ws.receive_json(timeout=1)
            await asyncio.sleep(3.2)
            await ws.send_json(_photo(command, image, w=1280, h=720))
            await ws.send_bytes(image)
            self.assertEqual(await asyncio.wait_for(pending, 2), image)

    async def test_capture_cap_and_single_private_warning(self):
        hub, client = await self._start(capture_timeout_s=60)
        ws = await self._connect(client)
        clock = asyncio.get_running_loop().time
        start = clock()
        pending = asyncio.create_task(hub.request_photo())
        self.assertEqual((await ws.receive_json(timeout=1))["type"], "capture")
        with self.assertLogs("offline.camera", level="WARNING") as logged:
            self.assertIsNone(await asyncio.wait_for(pending, 5.6))
        self.assertGreaterEqual(clock() - start, 4.9)
        self.assertEqual(logged.output, ["WARNING:offline.camera:[photo] CamS3 capture timed out"])

    async def test_decoder_timeout_kills_and_reaps_real_child_during_spawn(self):
        self.assertIsNotNone(_FFMPEG)
        original_spawn = asyncio.create_subprocess_exec
        started = asyncio.get_running_loop().create_future()
        release = asyncio.Event()

        async def pause_after_spawn(*args, **kwargs):
            child = await original_spawn(*args, **kwargs)
            started.set_result(child)
            await release.wait()
            return child

        with (patch.object(cam_hub, "_FFMPEG", _FFMPEG),
              patch.object(cam_hub, "_DECODE_LIMIT", 0.2),
              patch.object(asyncio, "create_subprocess_exec", pause_after_spawn)):
            hub, client = await self._start()
            ws = await self._connect(client)
            pending = asyncio.create_task(hub.request_photo())
            await self._reply(ws, await ws.receive_json(timeout=1), _jpeg("blue"))
            try:
                child = await asyncio.wait_for(asyncio.shield(started), 1)
                self.assertIsNone(await asyncio.wait_for(pending, 1))
                self.assertIsNone(child.returncode)
                self.assertIsNone(await hub.request_photo())
            finally:
                release.set()
            self.assertLess(await asyncio.wait_for(child.wait(), 1), 0)
            self.assertIsNone((await self._status(client))["last_photo_bytes"])

    async def test_local_routes_need_bridge_token_and_refuse_forwarding(self):
        _, client = await self._start()
        for route in ("status", "snapshot"):
            for headers, status in (({}, 403), (_CAMERA, 403),
                                    ({**_BRIDGE, "Forwarded": "for=127.0.0.1"}, 404),
                                    ({**_BRIDGE, "X-Forwarded-For": "127.0.0.1"}, 404),
                                    ({**_BRIDGE, "CF-Connecting-IP": ""}, 404),
                                    ({**_BRIDGE, "CF-Ray": "synthetic"}, 404),
                                    ({"Authorization": "Bearer café"}, 403)):
                with self.subTest(route=route, headers=headers):
                    async with client.get(f"{_BASE}/{route}", headers=headers) as response:
                        self.assertEqual(response.status, status)
        self.assertEqual((await self._status(client))["connected"], False)
        _, guarded = await self._start(bridge_guard=lambda request: (False, "test denial"))
        async with guarded.get(_BASE + "/status", headers=_BRIDGE) as response:
            self.assertEqual(response.status, 403)

    async def test_stream_internal_trigger_expiry_and_no_frame_output(self):
        hub, client = await self._start()
        ws = await self._connect(client)
        async with client.post(_BASE + "/stream_start", headers=_BRIDGE) as response:
            self.assertEqual(response.status, 404)
        self.assertFalse(await hub.start_stream(fps=6))
        self.assertFalse(await hub.start_stream(fps=True))
        self.assertFalse(await hub.start_stream(size="FHD"))
        with patch.object(cam_hub, "_STREAM_LIMIT", 0.25):
            self.assertTrue(await hub.start_stream(size="HD", fps=5, quality=9))
            start = await ws.receive_json(timeout=1)
            self.assertEqual({k: v for k, v in start.items() if k != "id"},
                             {"type": "stream_start", "size": "HD", "fps": 5, "quality": 9})
            self.assertFalse(await hub.start_stream())
            self.assertIsNone(await hub.request_photo())
            frame = _jpeg("blue", (1280, 720))
            await ws.send_json({"type": "stream_frame", "id": start["id"],
                                "w": 1280, "h": 720, "bytes": len(frame)})
            await ws.send_bytes(frame)
            self.assertIsNone((await self._status(client))["last_photo_bytes"])
            self.assertEqual(await ws.receive_json(timeout=1), {"type": "stream_stop", "id": start["id"]})
        self.assertFalse((await self._status(client))["streaming"])
        self.assertFalse(await hub.stop_stream())
        self.assertTrue(await hub.start_stream(size="QVGA"))
        start = await ws.receive_json(timeout=1)
        self.assertTrue(await hub.stop_stream())
        self.assertEqual(await ws.receive_json(timeout=1), {"type": "stream_stop", "id": start["id"]})
        self.assertTrue(await hub.start_stream())
        start = await ws.receive_json(timeout=1)
        await ws.send_json({"type": "error", "id": start["id"], "reason": "unsupported_size"})
        self.assertEqual(await ws.receive_json(timeout=1), {"type": "stream_stop", "id": start["id"]})
        self.assertTrue(await hub.start_stream(size="QVGA"))
        self.assertEqual((await ws.receive_json(timeout=1))["type"], "stream_start")
        await ws.close()
        self.assertFalse((await self._status(client))["streaming"])
        ws = await self._connect(client)
        self.assertTrue(await hub.start_stream())
        self.assertEqual((await ws.receive_json(timeout=1))["type"], "stream_start")


if __name__ == "__main__":
    unittest.main()
