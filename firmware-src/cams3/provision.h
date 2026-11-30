#pragma once

#include <Arduino.h>
#include <Preferences.h>
#include <WebServer.h>
#include <WiFi.h>
#include <WiFiMulti.h>

#if __has_include("secrets.h")
#include "secrets.h"
#else
#define CAM_SETUP_PASSWORD ""
#define CAM_WSS_HOST ""
#define CAM_CAMERA_KEY ""
#endif

namespace Provision {
constexpr int kProfiles = 5;
struct Profile { char ssid[33]; char pass[65]; };
struct Settings {
  uint8_t version = 1;
  char host[254]{};
  char key[193]{};
  Profile wifi[kProfiles]{};
};
Settings settings;
WiFiMulti networks;
unsigned profileCount = 0;

bool validHost(const String &host) {
  if (host.length() > 253 || host.indexOf('.') < 0) return false;
  unsigned label = 0;
  char last = 0;
  bool hasLetter = false;
  for (char c : host) {
    const bool letter = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z');
    hasLetter |= letter;
    if (c == '.') {
      if (!label || last == '-') return false;
      label = 0;
    } else {
      if (!letter && !(c >= '0' && c <= '9') && c != '-') return false;
      if ((!label && c == '-') || ++label > 63) return false;
    }
    last = c;
  }
  return hasLetter && label && last != '-';
}

bool validKey(const String &key) {
  if (!key.length() || key.length() > 192) return false;
  for (char c : key) {
    if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
          (c >= '0' && c <= '9') || strchr("-._~+/=", c))) return false;
    if (!c) return false;
  }
  return true;
}

bool validWifi(const String &ssid, const String &pass) {
  if (!ssid.length() || ssid.length() > 32 || strlen(ssid.c_str()) != ssid.length()) return false;
  if (pass.isEmpty()) return true;
  if (pass.length() < 8 || pass.length() > 63) return false;
  for (unsigned char c : pass) {
    if (c < 32 || c > 126) return false;
  }
  return true;
}

void load() {
  Preferences nvs;
  Settings stored;
  if (nvs.begin("nouscam", true) && nvs.getBytesLength("settings") == sizeof(stored) &&
      nvs.getBytes("settings", &stored, sizeof(stored)) == sizeof(stored) && stored.version == 1 &&
      memchr(stored.host, 0, sizeof(stored.host)) && memchr(stored.key, 0, sizeof(stored.key)) &&
      ((!stored.host[0] && !stored.key[0]) || (validHost(stored.host) && validKey(stored.key)))) {
    settings = stored;
  } else if (validHost(CAM_WSS_HOST) && validKey(CAM_CAMERA_KEY)) {
    strlcpy(settings.host, CAM_WSS_HOST, sizeof(settings.host));
    strlcpy(settings.key, CAM_CAMERA_KEY, sizeof(settings.key));
  }
  nvs.end();
  for (const auto &profile : settings.wifi) {
    if (memchr(profile.ssid, 0, sizeof(profile.ssid)) && memchr(profile.pass, 0, sizeof(profile.pass)) &&
        validWifi(profile.ssid, profile.pass) && networks.addAP(profile.ssid, profile.pass)) ++profileCount;
  }
}

bool hasWifi() { return profileCount > 0; }
bool hasServer() { return settings.host[0] && settings.key[0]; }

// No saved values or submitted data are rendered in any response.
constexpr char kForm[] = R"html(<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width"><title>NousCam setup</title>
<h1>NousCam setup</h1><p>Choose one of five Wi-Fi slots. Enter both Wi-Fi fields to replace a slot; an empty password selects open Wi-Fi. Leave both blank to keep that slot. The DNS host and camera key must be entered together, or both left blank to retain saved server settings.</p>
<form method=post action=/save autocomplete=off>
<label>Wi-Fi slot <select name=slot><option>1<option>2<option>3<option>4<option>5</select></label><br>
<label>Wi-Fi name <input name=ssid maxlength=32></label><br>
<label>Wi-Fi password <input name=wifi type=password maxlength=63></label><br>
<label>WSS DNS host <input name=host maxlength=253></label><br>
<label>Camera key <input name=key type=password maxlength=192></label><br>
<button>Save and reboot</button></form>)html";

bool runPortal() {
  const String apPassword(CAM_SETUP_PASSWORD);
  if (apPassword.length() < 16 || apPassword.length() > 63 || !validWifi("NousCam-Setup", apPassword)) {
    Serial.println("setup disabled: set a unique local AP passphrase before building");
    return false;
  }
  WiFi.disconnect();
  WiFi.mode(WIFI_AP); // The station interface and the WSS client are both down in setup.
  if (!WiFi.softAP("NousCam-Setup", apPassword.c_str(), 1, false, 1)) {
    WiFi.mode(WIFI_OFF);
    Serial.println("setup AP failed");
    return false;
  }

  const IPAddress ap = WiFi.softAPIP();
  WebServer portal(ap, 80);
  const String apHost = ap.toString();
  const String origin = "http://" + apHost;
  const char *headers[] = {"Origin"};
  portal.collectHeaders(headers, 1);
  bool saved = false;
  portal.on("/", HTTP_GET, [&] {
    if (portal.hostHeader() != apHost) { portal.send(400); return; }
    portal.sendHeader("Cache-Control", "no-store");
    portal.sendHeader("Content-Security-Policy", "default-src 'none'; form-action 'self'; frame-ancestors 'none'");
    portal.send(200, "text/html", kForm);
  });
  portal.on("/save", HTTP_POST, [&] {
    if (portal.hostHeader() != apHost || portal.header("Origin") != origin) { portal.send(403); return; }
    const String slot = portal.arg("slot"), ssid = portal.arg("ssid"), pass = portal.arg("wifi");
    String host = portal.arg("host");
    const String key = portal.arg("key");
    for (const char *field : {"slot", "ssid", "wifi", "host", "key"}) {
      if (!portal.hasArg(field)) { portal.send(400); return; }
    }
    if (slot.length() != 1 || slot[0] < '1' || slot[0] > '5' ||
        ((!ssid.isEmpty() || !pass.isEmpty()) && !validWifi(ssid, pass)) ||
        ((!host.isEmpty() || !key.isEmpty()) && (!validHost(host) || !validKey(key)))) {
      portal.send(400, "text/plain", "Invalid fields. Return to the setup page and try again.");
      return;
    }
    Settings next = settings;
    if (!ssid.isEmpty()) {
      const int target = slot[0] - '1';
      // Moving an existing SSID also clears its old slot, so stale passwords are not retried.
      for (int i = 0; i < kProfiles; ++i) {
        if (i != target && ssid == next.wifi[i].ssid) next.wifi[i] = {};
      }
      next.wifi[target] = {};
      strlcpy(next.wifi[target].ssid, ssid.c_str(), sizeof(next.wifi[target].ssid));
      strlcpy(next.wifi[target].pass, pass.c_str(), sizeof(next.wifi[target].pass));
    }
    if (!host.isEmpty()) {
      host.toLowerCase();
      memset(next.host, 0, sizeof(next.host));
      memset(next.key, 0, sizeof(next.key));
      strlcpy(next.host, host.c_str(), sizeof(next.host));
      strlcpy(next.key, key.c_str(), sizeof(next.key));
    }
    if (ssid.isEmpty() && host.isEmpty()) {
      portal.send(400, "text/plain", "Enter a Wi-Fi name or server settings before saving.");
      return;
    }
    Preferences nvs;
    saved = nvs.begin("nouscam", false) && nvs.putBytes("settings", &next, sizeof(next)) == sizeof(next);
    nvs.end();
    portal.sendHeader("Cache-Control", "no-store");
    portal.send(saved ? 200 : 500, "text/plain", saved ? "Saved. Camera is rebooting." : "Save failed.");
  });
  portal.begin();
  Serial.println("setup AP active: browse http://192.168.4.1/");
  const uint32_t opened = millis();
  while (!saved && millis() - opened < 300000) {
    portal.handleClient();
    delay(10);
  }
  if (saved) delay(350);
  portal.stop();
  WiFi.softAPdisconnect(true);
  if (saved) ESP.restart();
  Serial.println("setup AP closed");
  return true;
}
} // namespace Provision
