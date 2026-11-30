#include <Arduino.h>
#include <ArduinoJson.h>
#include <WebSocketsClient.h>
#include <driver/gpio.h>
#include <esp_camera.h>
#include <esp_mac.h>
#include <esp_random.h>
#include <esp_timer.h>
#include <time.h>
#include "provision.h"
#include "tls_roots.h"

#ifndef CAM_BENCH_DISABLE_MODEM_SLEEP
#define CAM_BENCH_DISABLE_MODEM_SLEEP 0
#endif

namespace {
constexpr char kVersion[] = "cams3-nous-0.1.0";
constexpr char kPath[] = "/hg/cam/v1/ws";
constexpr int kLed = 14; // Active low on U174-B.
constexpr size_t kMaxJpeg = 1500000;
constexpr int64_t kStreamUs = 30000000;
constexpr time_t kClockFloor = 1767225600; // 2026-01-01 UTC; never disable TLS time checks.

class CameraSocket : public WebSocketsClient {
public:
  // One binary message. Mask in chunks to avoid a second full-frame allocation,
  // and do not start another TLS write after the local stream deadline.
  bool sendJpeg(const uint8_t *data, size_t size, int64_t until) {
    if (!isConnected()) return false;
    uint8_t mask[4], header[WEBSOCKETS_MAX_HEADER_SIZE];
    esp_fill_random(mask, sizeof(mask));
    const auto headerSize = createHeader(header, WSop_binary, size, true, mask, true);
    if ((until && esp_timer_get_time() >= until) || write(&_client, header, headerSize) != headerSize) return false;
    for (size_t offset = 0; offset < size;) {
      if (until && esp_timer_get_time() >= until) return false;
      const size_t count = min(sizeof(chunk_), size - offset);
      for (size_t i = 0; i < count; ++i) chunk_[i] = data[offset + i] ^ mask[(offset + i) & 3];
      if (write(&_client, chunk_, count) != count) return false;
      offset += count;
    }
    return true;
  }

  void abortLink() {
    // A partial WebSocket frame cannot be followed by a close frame.
    if (_client.tcp) _client.tcp->stop();
    disconnect();
  }

private:
  uint8_t chunk_[4096];
};

struct Shot { framesize_t size = FRAMESIZE_VGA; int quality = 12; int discard = 2; };
struct Stream {
  String id;
  Shot shot;
  int64_t end = 0, next = 0, interval = 0;
  bool first = true;
} stream;
CameraSocket ws;
String deviceId, extraHeaders;
bool wsStarted = false, wifiWasOnline = false;
bool initialized = false, online = false, setupRequested = false;
uint32_t lostAt, wifiWindow;
int64_t errorUntil = 0;

enum class Led { Boot, Wifi, Portal, Linking, Idle, Active, Error };
Led ledMode = Led::Boot;
int64_t ledSince = 0;
portMUX_TYPE ledLock = portMUX_INITIALIZER_UNLOCKED;
esp_timer_handle_t ledTimer = nullptr;

bool ledOn(Led mode, int64_t ms) {
  switch (mode) {
    case Led::Boot: return ms < 1000;
    case Led::Wifi: return ms % 200 < 100;
    case Led::Portal: return ms % 2000 < 80 || (ms % 2000 >= 180 && ms % 2000 < 260);
    case Led::Linking: return ms % 1000 < 500;
    case Led::Idle: return ms % 10000 >= 9970;
    case Led::Active: return true;
    case Led::Error: return ms % 3000 < 600 && ms % 200 < 80;
  }
  return false;
}

void tickLed(void *) {
  portENTER_CRITICAL(&ledLock);
  const auto elapsed = (esp_timer_get_time() - ledSince) / 1000;
  gpio_set_level(static_cast<gpio_num_t>(kLed), ledOn(ledMode, elapsed) ? 0 : 1);
  portEXIT_CRITICAL(&ledLock);
}

void showLed(Led mode) {
  portENTER_CRITICAL(&ledLock);
  if (mode != ledMode || !ledSince) {
    ledMode = mode;
    ledSince = esp_timer_get_time();
    // In particular, show Active before the first camera operation.
    gpio_set_level(static_cast<gpio_num_t>(kLed), ledOn(mode, 0) ? 0 : 1);
  }
  portEXIT_CRITICAL(&ledLock);
}

void indicateError() {
  errorUntil = esp_timer_get_time() + 3000000;
}

void cameraOff() {
  if (initialized) esp_camera_deinit();
  initialized = false;
  showLed(esp_timer_get_time() < errorUntil ? Led::Error : (online ? Led::Idle : Led::Linking));
}

void stopStream() {
  if (!stream.end) return;
  stream.end = 0;
  cameraOff();
  Serial.println("stream stopped");
}

bool sendJson(const JsonDocument &doc) {
  String wire;
  serializeJson(doc, wire);
  return ws.sendTXT(wire);
}

void fail(const String &id, const char *reason) {
  indicateError();
  if (!online) return;
  JsonDocument out;
  out["type"] = "error";
  out["id"] = id;
  out["reason"] = reason;
  if (!sendJson(out)) ws.abortLink();
}

bool readShot(JsonDocument &in, Shot &shot, bool still) {
  if (!in["size"].isUnbound()) {
    const char *size = in["size"].as<const char *>();
    if (!size) return false;
    constexpr struct { const char *name; framesize_t size; } sizes[] = {
      {"QVGA", FRAMESIZE_QVGA}, {"VGA", FRAMESIZE_VGA}, {"SVGA", FRAMESIZE_SVGA},
      {"XGA", FRAMESIZE_XGA}, {"HD", FRAMESIZE_HD}, {"UXGA", FRAMESIZE_UXGA}
    };
    bool found = false;
    for (const auto &entry : sizes) {
      if (strcmp(size, entry.name) == 0) { shot.size = entry.size; found = true; break; }
    }
    if (!found) return false;
  }
  if (!in["quality"].isUnbound()) {
    if (!in["quality"].is<int>()) return false;
    shot.quality = in["quality"].as<int>();
    if (shot.quality < 0 || shot.quality > 63) return false;
  }
  if (still && !in["discard"].isUnbound()) {
    if (!in["discard"].is<int>()) return false;
    shot.discard = in["discard"].as<int>();
    if (shot.discard < 0 || shot.discard > 5) return false;
  }
  return true;
}

const char *cameraOn(const Shot &shot) {
  // The ESP32 core's MEGA_CCM sensor driver has no SVGA or XGA register setting.
  if (shot.size == FRAMESIZE_SVGA || shot.size == FRAMESIZE_XGA) return "unsupported_size";
  if (!psramFound()) return "no_psram";
  camera_config_t c{};
  c.pin_pwdn = -1;
  c.pin_reset = 21;
  c.pin_xclk = 11;
  c.pin_sccb_sda = 17;
  c.pin_sccb_scl = 41;
  c.pin_d0 = 6;  c.pin_d1 = 15; c.pin_d2 = 16; c.pin_d3 = 7;
  c.pin_d4 = 5;  c.pin_d5 = 10; c.pin_d6 = 4;  c.pin_d7 = 13;
  c.pin_vsync = 42;
  c.pin_href = 18;
  c.pin_pclk = 12;
  c.xclk_freq_hz = 20000000;
  c.ledc_timer = LEDC_TIMER_0;
  c.ledc_channel = LEDC_CHANNEL_0;
  c.pixel_format = PIXFORMAT_JPEG;
  c.frame_size = shot.size;
  c.jpeg_quality = shot.quality;
  c.fb_location = CAMERA_FB_IN_PSRAM;
  c.fb_count = 1;
  c.grab_mode = CAMERA_GRAB_LATEST;
  const esp_err_t err = esp_camera_init(&c);
  if (err != ESP_OK) {
    Serial.printf("camera init error 0x%x\n", static_cast<unsigned>(err));
    return "capture_failed";
  }
  initialized = true;
  sensor_t *sensor = esp_camera_sensor_get();
  if (!sensor || sensor->id.PID != MEGA_CCM_PID || sensor->status.framesize != shot.size ||
      sensor->set_quality(sensor, shot.quality) != 0) return "capture_failed";
  return nullptr;
}

void frame(const String &id, int discard, int64_t end, int64_t began) {
  for (int i = 0; i < discard; ++i) {
    if (end && esp_timer_get_time() >= end) return;
    camera_fb_t *stale = esp_camera_fb_get();
    if (!stale) { fail(id, "capture_failed"); return; }
    esp_camera_fb_return(stale);
  }
  if (end && esp_timer_get_time() >= end) return;
  camera_fb_t *fb = esp_camera_fb_get();
  if (!fb) { if (!end || esp_timer_get_time() < end) fail(id, "capture_failed"); return; }
  const auto captured = esp_timer_get_time();
  bool broken = false;
  const char *error = nullptr;
  if (!end || captured < end) {
    if (fb->len > kMaxJpeg) {
      error = "too_big";
    } else if (fb->format != PIXFORMAT_JPEG || fb->len < 4 || fb->buf[0] != 0xff || fb->buf[1] != 0xd8 ||
               fb->buf[fb->len - 2] != 0xff || fb->buf[fb->len - 1] != 0xd9) {
      error = "capture_failed";
    } else {
      JsonDocument out;
      out["type"] = end ? "stream_frame" : "photo";
      out["id"] = id;
      out["bytes"] = fb->len;
      out["w"] = fb->width;
      out["h"] = fb->height;
      if (!end) out["capture_ms"] = (captured - began) / 1000;
      if (!end || esp_timer_get_time() < end) {
        broken = !sendJson(out) || !ws.sendJpeg(fb->buf, fb->len, end);
        if (!broken) Serial.printf("%s %ux%u %u bytes (%lld ms capture)\n", end ? "stream" : "photo",
                                   unsigned(fb->width), unsigned(fb->height), unsigned(fb->len), (captured - began) / 1000);
      }
    }
  }
  esp_camera_fb_return(fb);
  if (error && (!end || esp_timer_get_time() < end)) fail(id, error);
  if (broken) ws.abortLink();
}

void onSocket(WStype_t event, uint8_t *data, size_t size) {
  if (event == WStype_DISCONNECTED) {
    if (online) Serial.println("WSS disconnected");
    else if (wsStarted) indicateError(); // Rejected/failed WebSocket handshake.
    online = false;
    stopStream();
    return;
  }
  if (event == WStype_CONNECTED) {
    JsonDocument hello;
    hello["type"] = "hello";
    hello["fw"] = kVersion;
    online = sendJson(hello);
    if (online) {
      errorUntil = 0;
      Serial.println("WSS connected");
    } else {
      ws.abortLink();
    }
    return;
  }
  if (event != WStype_TEXT || size > 512) return;
  JsonDocument in;
  if (deserializeJson(in, data, size, DeserializationOption::NestingLimit(3))) return;
  const JsonString rawId = in["id"].as<JsonString>();
  const char *type = in["type"].as<const char *>();
  if (!type || rawId.isNull() || !rawId.size() || rawId.size() > 96 || strlen(rawId.c_str()) != rawId.size()) return;
  const String id(rawId.c_str());
  if (stream.end && esp_timer_get_time() >= stream.end) stopStream();
  if (!strcmp(type, "stream_stop")) { stopStream(); return; }
  const bool still = !strcmp(type, "capture");
  const bool start = !strcmp(type, "stream_start");
  if (!still && !start) { fail(id, "unknown_command"); return; }
  if (stream.end) { fail(id, "busy"); return; }
  Shot shot;
  if (!readShot(in, shot, still)) { fail(id, "invalid_parameters"); return; }
  int fps = 0;
  if (start) {
    if (!in["fps"].is<int>()) { fail(id, "invalid_parameters"); return; }
    fps = in["fps"].as<int>();
    if (fps < 1 || fps > 5) { fail(id, "invalid_parameters"); return; }
  }
  const int64_t began = esp_timer_get_time();
  showLed(Led::Active);
  if (const char *error = cameraOn(shot)) {
    cameraOff();
    fail(id, error);
    return;
  }
  if (still) {
    frame(id, shot.discard, 0, began);
    cameraOff();
  } else {
    stream.id = id;
    stream.shot = shot;
    stream.end = began + kStreamUs;
    stream.next = esp_timer_get_time();
    stream.interval = 1000000 / fps;
    stream.first = true;
    Serial.println("stream started");
  }
}

void enterStation() {
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(CAM_BENCH_DISABLE_MODEM_SLEEP ? WIFI_PS_NONE : WIFI_PS_MIN_MODEM);
  WiFi.setAutoReconnect(false); // WiFiMulti can choose another saved AP.
  lostAt = millis();
}

void setupMode() {
  stopStream();
  if (wsStarted) ws.abortLink();
  wsStarted = false;
  online = false;
  WiFi.mode(WIFI_OFF);
  showLed(Led::Portal);
  Provision::runPortal();
  enterStation();
}
} // namespace

void setup() {
  pinMode(kLed, OUTPUT);
  showLed(Led::Boot);
  Serial.begin(115200);
  esp_timer_create_args_t ledArgs{};
  ledArgs.callback = tickLed;
  ledArgs.name = "cams3-led";
  ledArgs.skip_unhandled_events = true;
  if (esp_timer_create(&ledArgs, &ledTimer) != ESP_OK ||
      esp_timer_start_periodic(ledTimer, 10000) != ESP_OK) {
    Serial.println("status LED timer unavailable");
  }
  delay(1000);
  WiFi.persistent(false);
  Provision::load();
  enterStation();
  uint8_t mac[6]{};
  if (esp_read_mac(mac, ESP_MAC_WIFI_STA) == ESP_OK) {
    char id[18];
    snprintf(id, sizeof(id), "%02x:%02x:%02x:%02x:%02x:%02x",
             mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
    deviceId = id;
  }
  Serial.printf("%s, Device-Id %s, PSRAM %u bytes. Send p over USB serial for setup.\n",
                kVersion, deviceId.c_str(), unsigned(ESP.getPsramSize()));
  ws.onEvent(onSocket);
  ws.setReconnectInterval(5000);
  ws.enableHeartbeat(25000, 5000, 2);
  setupRequested = !Provision::hasWifi();
  wifiWindow = 20000;
}

void loop() {
  while (Serial.available()) if (Serial.read() == 'p') setupRequested = true;
  if (setupRequested) {
    setupRequested = false;
    setupMode();
  }
  if (WiFi.status() != WL_CONNECTED) {
    stopStream();
    if (wsStarted) ws.abortLink();
    online = wsStarted = false;
    if (wifiWasOnline) {
      wifiWasOnline = false;
      lostAt = millis();
      wifiWindow = 180000;
      Serial.println("Wi-Fi disconnected");
    }
    showLed(Led::Wifi);
    if (Provision::hasWifi()) Provision::networks.run(4000);
    if (WiFi.status() != WL_CONNECTED && millis() - lostAt >= wifiWindow) setupMode();
    delay(250);
    return;
  }
  if (!wifiWasOnline) {
    wifiWasOnline = true;
    Serial.printf("Wi-Fi connected, RSSI %d dBm\n", WiFi.RSSI());
    if (Provision::hasServer()) configTime(0, 0, "time.cloudflare.com", "pool.ntp.org");
  }
  if (!Provision::hasServer() || deviceId.isEmpty()) { showLed(Led::Idle); delay(250); return; }
  if (!stream.end) {
    showLed(esp_timer_get_time() < errorUntil ? Led::Error : (online ? Led::Idle : Led::Linking));
  }
  if (!wsStarted) {
    if (time(nullptr) < kClockFloor) { delay(250); return; }
    extraHeaders = "Authorization: Bearer ";
    extraHeaders += Provision::settings.key;
    extraHeaders += "\r\nDevice-Id: ";
    extraHeaders += deviceId;
    ws.beginSslWithCA(Provision::settings.host, 443, kPath, kCameraCaPem, "");
    ws.setExtraHeaders(extraHeaders.c_str());
    wsStarted = true;
  }
  ws.loop();
  if (stream.end) {
    const int64_t now = esp_timer_get_time();
    if (!online || WiFi.status() != WL_CONNECTED || now >= stream.end) {
      stopStream();
    } else if (now >= stream.next) {
      stream.next = now + stream.interval;
      const int discard = stream.first ? stream.shot.discard : 1;
      stream.first = false;
      frame(stream.id, discard, stream.end, now);
    }
  }
  delay(2);
}
