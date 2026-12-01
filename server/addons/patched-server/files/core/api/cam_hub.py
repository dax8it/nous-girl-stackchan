"""Camera-only WebSocket and direct-LAN bench endpoints for the CamS3."""

import asyncio
import hmac
import ipaddress
import json
import math
import re
import secrets
import shutil
from dataclasses import dataclass

from aiohttp import WSMsgType, web

_BASE = "/hg/cam/v1"
_WS_PATH = _BASE + "/ws"
_FFMPEG = shutil.which("ffmpeg")
_MAX_BYTES = 1_500_000
_MAX_TEXT = 2_048
_CAPTURE_DEFAULT = 3.0
_CAPTURE_LIMIT = 5.0
_DECODE_LIMIT = 0.8
_SEND_LIMIT = 0.5
_STREAM_LIMIT = 30.0
_SIZES = {
    "QVGA": (320, 240), "VGA": (640, 480), "SVGA": (800, 600),
    "XGA": (1024, 768), "HD": (1280, 720), "UXGA": (1600, 1200),
}
_MAC = re.compile(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", re.ASCII)
_FW = re.compile(r"cams3-nous-[0-9]+\.[0-9]+\.[0-9]+(?:[-+][a-zA-Z0-9.-]+)?")
_ENTROPY_MARKER = re.compile(rb"\xff+([^\xff])")
_NO_STORE = {"Cache-Control": "no-store"}
_LANS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def _credential(value):
    if isinstance(value, str) and re.fullmatch(r"[!-~]{1,512}", value):
        return value.encode("ascii")
    return b""


def _bearer_matches(request, expected):
    values = request.headers.getall("Authorization", [])
    if not expected or len(values) != 1 or not values[0].startswith("Bearer "):
        return False
    return hmac.compare_digest(values[0][7:].encode("utf-8", "surrogateescape"), expected)


def _direct_lan(request):
    # Use the TCP peer, never a forwarded address, even if the proxy is local.
    for name in map(str.lower, request.headers):
        if (name.startswith(("cf-", "x-forwarded-", "x-original-forwarded-"))
                or name in {"forwarded", "x-forwarded", "x-real-ip", "true-client-ip",
                            "x-client-ip", "via", "cdn-loop"}):
            return False
    transport = request.transport
    peer = transport.get_extra_info("peername") if transport else None
    if not peer:
        return False
    try:
        address = ipaddress.ip_address(peer[0])
    except (ValueError, TypeError, IndexError):
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_loopback or any(address in lan for lan in _LANS)


def _integer(value, low, high):
    return type(value) is int and low <= value <= high


def _unique_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON field")
    return value


def _object(message):
    if message.type == WSMsgType.TEXT and len(message.data) <= _MAX_TEXT:
        try:
            value = json.loads(message.data, object_pairs_hook=_unique_object)
        except (ValueError, RecursionError):
            return {}
        if isinstance(value, dict):
            return value
    return {}


async def _jpeg_structure(data, dimensions):
    """Check SOF dimensions before decoder allocation and require one complete JPEG."""
    if not (data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9")):
        return False
    pos, sof, scans, entropy = 2, False, 0, False
    markers = 0
    while pos < len(data):
        markers += 1
        if markers % 512 == 0:
            await asyncio.sleep(0)  # Let the capture/decoder deadline interrupt a hostile scan.
        marker = _ENTROPY_MARKER.search(data, pos) if entropy else _ENTROPY_MARKER.match(data, pos)
        if marker is None:
            return False
        byte, pos = data[marker.end() - 1], marker.end()
        if entropy and (byte == 0 or 0xd0 <= byte <= 0xd7):
            continue
        entropy = False
        if byte == 0xd9:
            return sof and scans > 0 and pos == len(data)
        if byte < 0xc0 or byte == 0xd8 or 0xd0 <= byte <= 0xd7 or pos + 2 > len(data):
            return False
        length = int.from_bytes(data[pos:pos + 2], "big")
        if length < 2 or pos + length > len(data):
            return False
        if byte in (0xc0, 0xc1, 0xc2):
            if sof or length < 8 or data[pos + 2] != 8:
                return False
            height = int.from_bytes(data[pos + 3:pos + 5], "big")
            width = int.from_bytes(data[pos + 5:pos + 7], "big")
            if (width, height) != dimensions:
                return False
            sof = True
        elif byte == 0xda:
            scans += 1
            if not sof or scans > 32:
                return False
            entropy = True
        elif byte not in (0xc4, 0xdb, 0xdd, 0xfe) and not 0xe0 <= byte <= 0xef:
            return False
        pos += length
    return False


async def _decode_jpeg(data, dimensions):
    """Decode one JPEG from stdin. Shield spawn/IO so cancellation can reap the child."""
    if not _FFMPEG or not await _jpeg_structure(data, dimensions):
        return False
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(
        _FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error", "-xerror",
        "-max_alloc", "33554432", "-protocol_whitelist", "pipe", "-threads", "1",
        "-max_pixels", "1920000", "-err_detect", "explode+bitstream+buffer",
        "-f", "image2pipe", "-c:v", "mjpeg", "-i", "pipe:0", "-map", "0:v:0",
        "-frames:v", "1", "-threads", "1", "-filter_threads", "1", "-f", "framecrc", "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, env={"LC_ALL": "C"},
    ))
    proc = io = None
    try:
        proc = await asyncio.shield(spawn)
        io = asyncio.create_task(proc.communicate(data))
        out, err = await asyncio.shield(io)
        frame_count = sum(line.startswith(b"0,") for line in out.splitlines())
        return proc.returncode == 0 and not err and frame_count == 1
    except OSError:
        return False
    except asyncio.CancelledError:
        try:
            proc = proc or await spawn
        except OSError:
            raise asyncio.CancelledError from None
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        if io is None:
            await proc.communicate()
        else:
            await io
        raise


@dataclass(eq=False)
class _Capture:
    id: str
    result: asyncio.Future


@dataclass(eq=False)
class _Stream:
    id: str
    timer: asyncio.TimerHandle
    stopping: bool = False


@dataclass(eq=False)
class _Camera:
    ws: web.WebSocketResponse
    transport: asyncio.Transport
    device: str
    fw: str = ""
    rssi: int | None = None
    capture: _Capture | None = None
    stream: _Stream | None = None
    last_photo_at: float | None = None
    last_photo_bytes: int | None = None


class CamHub:
    def __init__(self, config, logger):
        cfg = (config or {}).get("hg_cam") or {}
        bridge = (config or {}).get("hg_bridge") or {}
        server = (config or {}).get("server") or {}
        robot_auth = server.get("auth") or {}
        self._key = _credential(cfg.get("key"))
        self._bridge_token = _credential(bridge.get("token")) if bridge.get("enabled") else b""
        if self._bridge_token == b"CHANGE_ME_HG_BRIDGE_TOKEN":
            self._bridge_token = b""
        devices = cfg.get("devices", [])
        self._devices = {
            mac.lower() for mac in devices
            if isinstance(mac, str) and _MAC.fullmatch(mac.lower())
        } if isinstance(devices, (list, tuple)) else set()
        other_keys = (bridge.get("token"), bridge.get("music_token"),
                      server.get("hg_ota_key"), server.get("auth_key"))
        robot_devices = robot_auth.get("hg_bind_devices", []) or []
        robot_allowed = robot_auth.get("allowed_devices", []) or []
        robot_macs = {str(mac).lower() for mac in (*robot_devices, *robot_allowed)}
        self.enabled = bool(cfg.get("enabled") is True and self._key and self._devices
                            and not any(hmac.compare_digest(self._key, _credential(key))
                                        for key in other_keys)
                            and not self._devices.intersection(robot_macs))
        self._logger = logger
        timeout = cfg.get("capture_timeout_s", _CAPTURE_DEFAULT)
        self._timeout = (min(timeout, _CAPTURE_LIMIT)
                         if type(timeout) in (int, float) and 0 < timeout < math.inf
                         else _CAPTURE_DEFAULT)
        size = cfg.get("default_size", "VGA")
        quality = cfg.get("default_quality", 12)
        discard = cfg.get("discard_frames", 2)
        max_bytes = cfg.get("max_bytes", _MAX_BYTES)
        self._size = size if isinstance(size, str) and size in _SIZES else "VGA"
        self._quality = quality if _integer(quality, 0, 63) else 12
        self._discard = discard if _integer(discard, 0, 5) else 2
        self._max_bytes = min(max_bytes, _MAX_BYTES) if _integer(max_bytes, 1, _MAX_BYTES) else _MAX_BYTES
        self._camera = None
        self._decoder = None
        self._decoder_cancelled = False
        self._stopping = False
        self._authorize_local = None

    def register(self, app, authorize_local=None):
        """Add routes; optional synchronous bridge guard can further restrict local access."""
        self._authorize_local = authorize_local
        app.router.add_get(_WS_PATH, self.handle_ws, allow_head=False)
        app.router.add_get(_BASE + "/status", self.handle_status, allow_head=False)
        app.router.add_get(_BASE + "/snapshot", self.handle_snapshot, allow_head=False)
        app.on_shutdown.append(self._shutdown)

    def _ready_camera(self):
        camera = self._camera
        if camera and camera.fw and not camera.ws.closed and not camera.transport.is_closing():
            return camera
        return None

    @staticmethod
    def _finish_capture(camera, packet=None):
        if camera.capture and not camera.capture.result.done():
            camera.capture.result.set_result(packet)

    def _disconnect(self, camera):
        if self._camera is camera:
            self._camera = None
        self._finish_capture(camera)
        if camera.stream:
            camera.stream.timer.cancel()
            camera.stream = None

    def _drop(self, camera):
        self._disconnect(camera)
        camera.transport.close()

    async def _shutdown(self, app):
        self._stopping = True
        if self._camera:
            self._drop(self._camera)
        decoder = self._decoder
        if decoder and not decoder.done():
            self._cancel_decoder()
            await asyncio.gather(decoder, return_exceptions=True)

    def _cancel_decoder(self):
        # Cancel only once: the decoder has to finish killing/reaping its child.
        if self._decoder and not self._decoder.done() and not self._decoder_cancelled:
            self._decoder_cancelled = True
            self._decoder.cancel()

    async def handle_ws(self, request):
        if request.raw_path != _WS_PATH or not self.enabled or self._stopping:
            raise web.HTTPNotFound()
        ids = request.headers.getall("Device-Id", [])
        if not _bearer_matches(request, self._key) or len(ids) != 1 or ids[0] not in self._devices:
            raise web.HTTPUnauthorized()
        ws = web.WebSocketResponse(max_msg_size=max(_MAX_TEXT + 1, self._max_bytes + 1),
                                   heartbeat=25, compress=False, timeout=0.5)
        if not ws.can_prepare(request).ok:
            raise web.HTTPBadRequest()
        transport = request.transport
        if transport is None:
            raise web.HTTPBadRequest()
        if self._camera:
            self._drop(self._camera)
        camera = _Camera(ws, transport, ids[0])
        self._camera = camera
        try:
            await ws.prepare(request)
            hello = _object(await ws.receive(timeout=3))
            fw = hello.get("fw")
            if (self._camera is not camera or hello.get("type") != "hello"
                    or not isinstance(fw, str) or len(fw) > 64 or not _FW.fullmatch(fw)):
                await ws.close(code=1008)
                return ws
            camera.fw = fw
            if _integer(hello.get("rssi"), -127, 0):
                camera.rssi = hello["rssi"]
            await self._read_frames(camera)
        except asyncio.TimeoutError:
            await ws.close(code=1008)
        except (ConnectionError, OSError):
            pass
        finally:
            self._disconnect(camera)
        return ws

    async def _read_frames(self, camera):
        # A header belongs to one immediate binary message and to the operation
        # that was pending when it arrived, never to a later capture.
        header = None
        async for message in camera.ws:
            if self._camera is not camera:
                return
            if message.type == WSMsgType.ERROR:
                return
            if message.type == WSMsgType.BINARY:
                if header:
                    ident, expected = header
                    if camera.capture and ident == camera.capture.id:
                        self._finish_capture(camera, message.data if len(message.data) == expected else None)
                header = None
                # Drop unsolicited/stream payloads before the next receive awaits.
                del message
                continue
            header = None
            fields = _object(message)
            kind, ident = fields.get("type"), fields.get("id")
            capture = camera.capture
            if capture and not capture.result.done() and ident == capture.id:
                if kind == "error":
                    self._finish_capture(camera)
                elif kind == "photo":
                    if (self._frame_header(fields, _SIZES[self._size])
                            and _integer(fields.get("capture_ms"), 0, 2**31 - 1)):
                        header = capture.id, fields["bytes"]
                    else:
                        self._finish_capture(camera)
            del capture
            if kind == "error" and camera.stream and ident == camera.stream.id:
                # The firmware can fail before start or during capture. Stop in either case.
                self._expire_stream(camera, ident)

    def _frame_header(self, fields, dimensions):
        w, h = fields.get("w"), fields.get("h")
        return (type(w) is int and type(h) is int and (w, h) == dimensions
                and _integer(fields.get("bytes"), 1, self._max_bytes))

    async def request_photo(self):
        """Return a fresh validated JPEG or None. Busy callers are never queued."""
        camera = self._ready_camera()
        if (not camera or camera.capture or camera.stream
                or (self._decoder is not None and not self._decoder.done())):
            return None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout
        capture = camera.capture = _Capture(secrets.token_hex(8), loop.create_future())
        decoder = None
        sent = False
        try:
            await asyncio.wait_for(camera.ws.send_json({
                "type": "capture", "id": capture.id, "size": self._size,
                "quality": self._quality, "discard": self._discard,
            }), deadline - loop.time())
            sent = True
            data = await asyncio.wait_for(capture.result, deadline - loop.time())
            if loop.time() >= deadline:
                raise asyncio.TimeoutError
            if data is None or self._ready_camera() is not camera:
                return None
            self._decoder_cancelled = False
            decoder = self._decoder = asyncio.create_task(_decode_jpeg(data, _SIZES[self._size]))
            valid = await asyncio.wait_for(asyncio.shield(decoder),
                                           min(_DECODE_LIMIT, deadline - loop.time()))
            if loop.time() >= deadline:
                raise asyncio.TimeoutError
            if not valid or self._ready_camera() is not camera:
                return None
            camera.last_photo_at = loop.time()
            camera.last_photo_bytes = len(data)
            return data
        except asyncio.TimeoutError:
            self._logger.warning("[photo] CamS3 capture timed out")
            return None
        except (ConnectionError, OSError):
            return None
        finally:
            camera.capture = None
            if decoder is not None:
                self._cancel_decoder()
            if not sent:
                self._drop(camera)

    async def _send_stream(self, camera, payload):
        sent = False
        try:
            await asyncio.wait_for(camera.ws.send_json(payload), _SEND_LIMIT)
            sent = True
            return True
        except (asyncio.TimeoutError, ConnectionError, OSError):
            return False
        finally:
            if not sent:
                self._drop(camera)

    async def start_stream(self, size=None, fps=1, quality=None):
        """Dispatch an at-most-30s stream request; True confirms dispatch, not firmware ack."""
        camera = self._ready_camera()
        size = self._size if size is None else size
        quality = self._quality if quality is None else quality
        if (not camera or camera.capture or camera.stream or not isinstance(size, str)
                or size not in _SIZES or not _integer(fps, 1, 5) or not _integer(quality, 0, 63)):
            return False
        ident = secrets.token_hex(8)
        loop = asyncio.get_running_loop()
        timer = loop.call_later(_STREAM_LIMIT, self._expire_stream, camera, ident)
        stream = camera.stream = _Stream(ident, timer)
        sent = await self._send_stream(camera, {"type": "stream_start", "id": ident, "size": size,
                                               "fps": fps, "quality": quality})
        return sent and camera.stream is stream

    def _expire_stream(self, camera, ident):
        stream = camera.stream
        if stream and stream.id == ident and not stream.timer.cancelled():
            stream.timer.cancel()
            asyncio.create_task(self._stop_stream(camera, stream))

    async def _stop_stream(self, camera, stream):
        if camera.stream is not stream or stream.stopping:
            return False
        stream.stopping = True
        stream.timer.cancel()
        try:
            return await self._send_stream(camera, {"type": "stream_stop", "id": stream.id})
        finally:
            if camera.stream is stream:
                camera.stream = None

    async def stop_stream(self):
        camera = self._ready_camera()
        return await self._stop_stream(camera, camera.stream) if camera and camera.stream else False

    def _require_local(self, request):
        if not _direct_lan(request):
            raise web.HTTPNotFound(headers=_NO_STORE)
        if not _bearer_matches(request, self._bridge_token):
            raise web.HTTPForbidden(headers=_NO_STORE)
        if self._authorize_local is not None:
            allowed = self._authorize_local(request)
            if isinstance(allowed, tuple):
                allowed = allowed[0] if allowed else False
            if allowed is not True:
                raise web.HTTPForbidden(headers=_NO_STORE)

    async def handle_status(self, request):
        self._require_local(request)
        camera = self._ready_camera()
        age = (asyncio.get_running_loop().time() - camera.last_photo_at
               if camera and camera.last_photo_at is not None else None)
        return web.json_response({
            "enabled": self.enabled, "connected": camera is not None,
            "device": camera.device if camera else None, "fw": camera.fw if camera else None,
            "rssi": camera.rssi if camera else None, "last_photo_age_s": age,
            "last_photo_bytes": camera.last_photo_bytes if camera else None,
            "streaming": bool(camera and camera.stream and not camera.stream.stopping),
        }, headers=_NO_STORE)

    async def handle_snapshot(self, request):
        self._require_local(request)
        data = await self.request_photo()
        if data is None:
            raise web.HTTPServiceUnavailable(headers=_NO_STORE)
        return web.Response(body=data, content_type="image/jpeg", headers=_NO_STORE)
