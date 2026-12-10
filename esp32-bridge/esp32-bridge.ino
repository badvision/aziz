/* ESP32 BLE bridge for the IOTBT LED curtains ("Curtain Studio" headless host).
 *
 * Self-contained: serves the editor itself (HTTP :80, static bundle from
 * web_assets.h — regenerate with tools/gen_web.py after editor changes) and
 * speaks the editor's WebSocket protocol on :81, so a browser pointed at
 *     http://<esp32>/
 * needs no laptop server; this box owns the two GATT sessions. (editor/
 * server.py --bridge ws://<esp32>:81/ also works for serving the UI
 * elsewhere.)
 *
 * Wire logic (framing, commands, LZ4) is the parity-tested C port in
 * protocol_c.c / lz4block.c.  LoRa is unused in v1; the TFT shows the live
 * scan/link/anim status readout.
 *
 * Deps: NimBLE-Arduino, ArduinoJson, WebSockets (Links2004).
 */
#include <Arduino.h>
#include <stdarg.h>
#include <mbedtls/base64.h>
#include <WiFi.h>
#include <WebServer.h>
#include <WebSocketsServer.h>
#include "web_assets.h" /* editor bundle (tools/gen_web.py) */
#include "scenes_data.h" /* vendor scene bundle (tools/scene_pack.py) */
#include <ArduinoJson.h>
#include <NimBLEDevice.h>
#include <vector>

#include "protocol_c.h"
#include "lz4block.h"

// Heltec Wireless Tracker / HTIT-Tracker: ESP32-S3 + ST7735S 80x160 (0.96").
// Pinout per Meshtastic variant.h (heltec_wireless_tracker): CS 38, DC 40,
// MOSI 42, SCK 41, RST 39, backlight 21. Panel is the "mini 160x80 plugin"
// variant (colstart 26 / rowstart 1), handled by INITR_MINI160x80_PLUGIN.
#include <SPI.h>
#include <Wire.h> /* Adafruit_BusIO expects TwoWire to be declared */
#include <Adafruit_ST7735.h>

/* credentials live in wifi.local.h (gitignored); see README for setup */
#include "wifi.local.h"
#define HTTP_PORT 80      /* self-hosted editor UI (static, from PROGMEM) */
#define WS_PORT 81        /* protocol WebSocket (editor/server.py-compatible) */
#define WRITE_PACE_MS 7        /* vendor app cadence; protects the BLE link */
#define PAINT_GAP_MS 15        /* quiet time the controller needs after e2 0c */
#define SCAN_SECONDS 5
#define MAX_FRAMES 128  /* application staging limit, not a measured AC flash capacity */
#define MAX_COMPRESSED_TOTAL (100 * 1024)
#define FRAME_RAW 800          /* 20x20 TSV16 bytes per half-frame */
#define COMPRESSED_FRAME_BOUND (FRAME_RAW + FRAME_RAW / 255 + 16)
#define UPLOAD_SETTLE_MS 2550  /* observed last-frame-to-play gap in the app capture */

static const char *FW_VERSION = "upload-transaction-38";

// ------------------------------------------------------------------- scan state
struct ScanDev {
  String addr, name;
  int rssi;
  uint8_t type;
};
static std::vector<ScanDev> g_devs;
static bool g_scan_pending = false;
static uint32_t g_scan_deadline = 0;

// ------------------------------------------------------------------ BLE link
struct CurtainLink {
  String address;
  String wanted_addr;          /* preserved across involuntary drops; cleared on explicit disconnect */
  NimBLEClient *client = nullptr;
  NimBLERemoteCharacteristic *wr = nullptr;
  NimBLERemoteCharacteristic *nchar = nullptr;
  wf_framer_t framer;
  bool connected = false;
  uint32_t notify_count = 0;
  uint32_t last_tx_ms = 0;
  uint32_t reconnect_count = 0;
  volatile uint32_t state_count = 0;
  volatile uint8_t state_mode = 0, state_play = 0, state_speed = 0;
  volatile uint32_t upload_ack_count = 0;
};

static CurtainLink links[2];  /* 0 = left, 1 = right */
static WebSocketsServer ws(WS_PORT);
static WebServer http(HTTP_PORT);

struct LinkStats {
  uint32_t writes_ok = 0, writes_fail = 0;
};
static LinkStats g_stats[2];


static volatile int g_conn_state[2] = {0, 0};
static volatile bool g_conn_ok[2] = {false, false};
static String g_conn_addr[2];
static TaskHandle_t g_conn_tid[2] = {nullptr, nullptr};
static QueueHandle_t g_upload_acks[2];
struct WsEvent { uint8_t client; bool broadcast; char text[400]; };
static QueueHandle_t g_ws_events;
static void diag_log(const char *fmt, ...);

/* WebSocketsServer is owned by loop(), never by a BLE callback/worker. */
static void queue_ws(const char *text, bool broadcast = true, uint8_t client = 0) {
  WsEvent event;
  event.client = client;
  event.broadcast = broadcast;
  snprintf(event.text, sizeof(event.text), "%s", text);
  xQueueSend(g_ws_events, &event, 0);
}
static bool link_is_up(const CurtainLink &L) {
  return L.connected && L.client && L.client->isConnected() && L.wr != nullptr;
}

static bool send_payload(CurtainLink &L, const uint8_t *p, size_t len, bool response = false) {
  if (!link_is_up(L)) {
    L.connected = false;
    return false;
  }
  struct WriteContext { CurtainLink *link; bool ok, response; } context = {&L, true, response};
  wf_frame(&L.framer, p, len, [](const uint8_t *d, size_t l, void *ctx) {
    auto *write = static_cast<WriteContext *>(ctx);
    if (!write->ok) return;
    CurtainLink *L2 = write->link;
    int s = (L2 == &links[1]) ? 1 : 0;
    /* writeValue returns false when the NimBLE host queue is full, NOT when
     * the radio failed. Firing at a faster rate than the connection events
     * drain just drops paints (85% loss measured). Instead, wait it out:
     * bounded retry paces every caller to the radio's true rate, in order. */
    bool ok = false;
    for (int t = 0; t < 10 && !ok; t++) {
      if (!link_is_up(*L2)) break;
      ok = L2->wr->writeValue(d, l, write->response);
      if (!ok) vTaskDelay(pdMS_TO_TICKS(10));
    }
    if (!ok) {
      write->ok = false;
      g_stats[s].writes_fail++;
      Serial.printf("[ble] slot=%d write busy x10 (link up=%d)\n", s,
                    (int)L2->client && L2->client->isConnected());
      if (!L2->client || !L2->client->isConnected()) L2->connected = false;
      return;
    }
    g_stats[s].writes_ok++;
    L2->last_tx_ms = millis();
    vTaskDelay(pdMS_TO_TICKS(WRITE_PACE_MS));
  }, &context);
  return context.ok;
}



static void on_notify(NimBLERemoteCharacteristic *c, uint8_t *data, size_t len,
                      bool isNotify) {
  (void)isNotify;
  for (int slot = 0; slot < 2; slot++) {
    CurtainLink &L = links[slot];
    if (L.nchar != c) continue;
    L.notify_count++;
    wf_notification_t notification;
    wf_upload_ack_t ack;
    bool valid = wf_parse_notification(data, len, &notification);
    if (valid && wf_parse_upload_ack(&notification, &ack)) {
      L.upload_ack_count++;
      xQueueSend(g_upload_acks[slot], &ack, 0);
      diag_log("%c ACK E2%02x value=%u", slot ? 'B' : 'A', ack.step, ack.index);
    } else if (valid && notification.len >= 10 &&
               notification.payload[0] == 0xEA && notification.payload[1] == 0x81) {
      L.state_mode = notification.payload[7];
      L.state_play = notification.payload[8];
      L.state_speed = notification.payload[9];
      L.state_count++;
    }
    char hex[169];
    size_t n = len < 84 ? len : 84;
    for (size_t i = 0; i < n; i++) snprintf(hex + i * 2, 3, "%02x", data[i]);
    hex[n * 2] = 0;
    char j[400];
    snprintf(j, sizeof j,
             "{\"t\":\"notify\",\"slot\":\"%s\",\"len\":%u,\"valid\":%s,\"hex\":\"%s%s\"}",
             slot ? "right" : "left", (unsigned)len, valid ? "true" : "false", hex, n < len ? "..." : "");
    queue_ws(j);
    return;
  }
}

static void handshake(CurtainLink &L) {
  uint8_t p[16];
  size_t n;
  struct tm t;
  memset(&t, 0, sizeof t);
  time_t now = time(nullptr);
  localtime_r(&now, &t);
  n = wf_cmd_time(&t, p);
  send_payload(L, p, n);
  delay(250);
  n = wf_cmd_query(p);
  send_payload(L, p, n);
}

class LinkCb : public NimBLEClientCallbacks {
  int slot_;
 public:
  explicit LinkCb(int slot) : slot_(slot) {}
  void onDisconnect(NimBLEClient *c, int reason) override {
    (void)c;
    links[slot_].connected = false;
    Serial.printf("[ble] slot=%d disconnected reason=%d\n", slot_, reason);
  }
};
static LinkCb g_link_cb[2] = {LinkCb(0), LinkCb(1)};

static void link_cleanup(int slot) {
  CurtainLink &L = links[slot];
  if (L.client) {
    if (L.client->isConnected()) L.client->disconnect();
    NimBLEDevice::deleteClient(L.client);
  }
  L.client = nullptr;
  L.wr = nullptr;
  L.nchar = nullptr;
  L.connected = false;
  L.address = "";
}

static bool link_connect(int slot, const String &addr) {
  CurtainLink &L = links[slot];
  L.wanted_addr = addr;
  link_cleanup(slot);
  uint8_t type = BLE_ADDR_PUBLIC;
  bool known = false;
  for (auto &d : g_devs)
    if (d.addr == addr) { type = d.type; known = true; }
  Serial.printf("[conn] slot=%d addr=%s type=%u known=%d\n", slot,
                addr.c_str(), type, known);
  NimBLEClient *c = NimBLEDevice::createClient();
  if (!c) return false;
  c->setClientCallbacks(&g_link_cb[slot], false);
  if (!c->connect(NimBLEAddress(std::string(addr.c_str()), type))) {
    Serial.println("[conn] connect() failed");
    NimBLEDevice::deleteClient(c);
    return false;
  }
  Serial.println("[conn] link up");
  /* negotiate ATT MTU: without it writes >23B are truncated and the
   * controller silently drops whole frame-buffer streams */
  bool mtux = c->exchangeMTU();
  Serial.printf("[conn] exchangeMTU=%d mtu=%u\n", (int)mtux,
                (unsigned)c->getMTU());
  /* ask for tighter connection events (7.5-15ms); the peripheral decides.
   * Faster events = faster write drain = higher anim fps. Rejection is a
   * no-op, the link stays on the curtain's own interval. */
  c->setConnectionParams(6, 12, 0, 400); /* fire-and-forget request */
  Serial.println("[conn] connParams requested 7.5-15ms");
  NimBLERemoteService *svc = c->getService(NimBLEUUID((uint16_t)0xFFFF));
  if (!svc) {
    Serial.println("[conn] service 0xFFFF not found");
    c->disconnect();
    NimBLEDevice::deleteClient(c);
    return false;
  }
  Serial.println("[conn] service found");
  L.client = c;
  L.wr = svc->getCharacteristic(NimBLEUUID((uint16_t)0xFF01));
  L.nchar = svc->getCharacteristic(NimBLEUUID((uint16_t)0xFF02));
  L.connected = L.wr && L.nchar && L.nchar->subscribe(true, &on_notify);
  L.address = addr;
  L.notify_count = 0;
  L.last_tx_ms = millis();
  wf_framer_init(&L.framer,
                 c->getMTU() > 23 ? (uint16_t)(c->getMTU() - 3)
                                  : WF_MTU_DEFAULT);
  if (L.connected) handshake(L);
  return L.connected;
}

static bool link_ensure(int slot) {
  CurtainLink &L = links[slot];
  if (link_is_up(L)) return true;
  if (!L.wanted_addr.length()) return false;
  String target = L.wanted_addr;
  if (link_connect(slot, target)) {
    L.reconnect_count++;
    char msg[96];
    snprintf(msg, sizeof msg, "recovered %s (%s)", slot ? "right" : "left",
             target.c_str());
    Serial.printf("[ble] %s\n", msg);
    return true;
  }
  return false;
}

static void link_disconnect(int slot) {
  links[slot].wanted_addr = "";
  link_cleanup(slot);
}

// ---------------------------------------------------------------------- scan
class ScanCb : public NimBLEScanCallbacks {
  void onResult(const NimBLEAdvertisedDevice *dev) override {
    Serial.printf("[adv] %s\n", dev->toString().c_str());
    String nm = dev->haveName() ? String(dev->getName().c_str()) : String("-");
    if (!dev->haveName()) return;
    if (!nm.startsWith("IOTBT")) return;
    String ad = dev->getAddress().toString().c_str();
    for (auto &d : g_devs)
      if (d.addr == ad) {
        d.rssi = dev->getRSSI();
        return;
      }
    ScanDev d;
    d.addr = ad;
    d.name = nm;
    d.rssi = dev->getRSSI();
    d.type = dev->getAddress().getType();
    g_devs.push_back(d);
  }
  void onScanEnd(const NimBLEScanResults &, int) override {}
};
static ScanCb g_scan_cb;

static void scan_start() {
  g_devs.clear();
  g_scan_pending = true;
  g_scan_deadline = millis() + SCAN_SECONDS * 1000UL + 300;
  NimBLEScan *s = NimBLEDevice::getScan();
  s->setScanCallbacks(&g_scan_cb, false);
  s->setActiveScan(true);
  s->setMaxResults(0);
  bool ok = s->start(SCAN_SECONDS * 1000UL, false, true);
  Serial.printf("[scan] start ok=%d scanning=%d\n", ok, s->isScanning());
}

static void scan_finish() {
  Serial.printf("[scan] done devs=%d\n", (int)g_devs.size());
  String j = "{\"t\":\"scan_result\",\"devices\":[";
  for (size_t i = 0; i < g_devs.size(); i++) {
    if (i) j += ",";
    j += "{\"address\":\"" + g_devs[i].addr + "\",\"name\":\"" + g_devs[i].name +
         "\",\"rssi\":" + String(g_devs[i].rssi) + "}";
  }
  j += "]}";
  ws.broadcastTXT(j);
}

// -------------------------------------------------------------------- upload
struct UploadState {
  bool active = false;
  bool sending = false;
  uint8_t owner = 0, targets = 0;
  uint32_t last_frame_hash = 0;
  uint32_t last_frame_ms = 0;
  uint32_t started_ms = 0, min_heap = 0;
  int n = 0, speed = 75, bright = 100;
  std::vector<std::vector<uint8_t>> compL, compR; /* LZ4 blocks per side */
  size_t max_comp = 0;
  uint32_t raw_total = 0;
};
static UploadState up;
struct UploadResult {
  uint8_t targets = 0, uploaded = 0, started = 0;
  bool ok = false;
  int frames = 0;
  uint32_t min_heap = 0, duration_ms = 0, start_skew_us = 0;
};
static UploadResult g_last_upload;
static QueueHandle_t g_upload_results;
static volatile uint32_t g_up_sent = 0, g_up_total = 0;

// ------------------------------------------------------------- TFT status readout
static SPIClass tft_spi(HSPI);
static Adafruit_ST7735 tft(&tft_spi, 38 /*CS*/, 40 /*DC*/, 39 /*RST*/);
#define TFT_BLACK 0x0000
#define TFT_WHITE 0xFFFF

void tft_init() {
  pinMode(3, OUTPUT); /* Vext rail (GPS/LNA/panel per board docs) */
  digitalWrite(3, HIGH);
  pinMode(21, OUTPUT); /* TFT_BL */
  digitalWrite(21, HIGH);
  tft_spi.begin(41 /*SCK*/, -1, 42 /*MOSI*/);
  tft.initR(INITR_MINI160x80_PLUGIN);
  tft.setRotation(1); /* 80x160 portrait, 90 deg clockwise */
  tft.fillScreen(TFT_BLACK);
  tft.setTextColor(TFT_WHITE);
  tft.setTextSize(1);
}

void tft_line(int row, const char *s) {
  tft.fillRect(0, row * 13, 80, 13, TFT_BLACK);
  tft.setCursor(0, row * 13);
  tft.print(s);
}

void tft_stats() {
  char b[32];
  tft_line(0, "curtain");
  if (WiFi.status() == WL_CONNECTED)
    snprintf(b, sizeof(b), "%s", WiFi.localIP().toString().c_str());
  else
    strcpy(b, "wifi: --");
  tft_line(1, b);
  snprintf(b, sizeof(b), "L0:%s r%u", link_is_up(links[0]) ? "on" : "off",
           (unsigned)links[0].reconnect_count);
  tft_line(2, b);
  snprintf(b, sizeof(b), "L1:%s r%u", link_is_up(links[1]) ? "on" : "off",
           (unsigned)links[1].reconnect_count);
  tft_line(3, b);
  if (up.active)
    snprintf(b, sizeof(b), "up: %u/%u f", g_up_sent, g_up_total);
  else
    strcpy(b, "up: idle");
  tft_line(4, b);
  snprintf(b, sizeof(b), "heap: %uK", ESP.getFreeHeap() / 1024);
  tft_line(5, b);
  snprintf(b, sizeof(b), "last:%d %s", g_last_upload.frames, g_last_upload.ok ? "ok" : "--");
  tft_line(6, b);
  if (g_last_upload.started == 3)
    snprintf(b, sizeof(b), "start:%ums", (unsigned)(g_last_upload.start_skew_us / 1000));
  else strcpy(b, "start: --");
  tft_line(7, b);
}


static size_t b64decode(const char *in, size_t inlen, uint8_t *out, size_t cap) {
  size_t decoded = 0;
  int status = mbedtls_base64_decode(out, cap, &decoded,
                                   reinterpret_cast<const unsigned char *>(in), inlen);
  return status == 0 ? decoded : 0;
}

static size_t g_last_wl = 0;
static size_t g_last_b64len = 0;

static size_t up_comp_bytes() {
  size_t t = 0;
  for (const auto &c : up.compL) t += c.size();
  for (const auto &c : up.compR) t += c.size();
  return t;
}

static bool upload_frame(const char *b64, size_t b64len) {
  static uint8_t wire[FRAME_RAW * 2];
  g_last_b64len = b64len;
  g_last_wl = b64decode(b64, b64len, wire, sizeof(wire));
  if (g_last_wl != sizeof(wire)) return false;
  static uint8_t out[2][COMPRESSED_FRAME_BOUND];
  size_t lengths[2];
  for (int s = 0; s < 2; s++) {
    lengths[s] = lz4_block_compress(wire + s * FRAME_RAW, FRAME_RAW, out[s], sizeof(out[s]));
    if (!lengths[s]) return false;
  }
  if (up_comp_bytes() + lengths[0] + lengths[1] > MAX_COMPRESSED_TOTAL) return false;
  if (ESP.getFreeHeap() < lengths[0] + lengths[1] + 16384) return false;
  up.compL.emplace_back(out[0], out[0] + lengths[0]);
  up.compR.emplace_back(out[1], out[1] + lengths[1]);
  for (size_t length : lengths) if (length > up.max_comp) up.max_comp = length;
  uint32_t heap = ESP.getFreeHeap();
  if (heap < up.min_heap) up.min_heap = heap;
  return true;
}

static uint32_t frame_hash(const char *b64) {
  uint32_t hash = 2166136261u;
  for (; *b64; b64++) hash = (hash ^ (uint8_t)*b64) * 16777619u;
  return hash;
}

static void send_progress(int slot, int i, int n) {
  (void)slot; (void)n;
  g_up_sent++;
  char j[96];
  snprintf(j, sizeof j,
           "{\"t\":\"progress\",\"slot\":\"%s\",\"i\":%d,\"n\":%d}",
           slot ? "right" : "left", i, n);
  queue_ws(j);
}

static void send_log(const char *msg, const char *level = "info") {
  diag_log("%s: %s", level, msg);
  char j[400];
  snprintf(j, sizeof j, "{\"t\":\"log\",\"level\":\"%s\",\"msg\":\"%s\"}", level, msg);
  queue_ws(j);
}

/* One outstanding command, per-link mailbox, exact command/value echo.
 * Abort on timeout rather than proceeding to old-content playback. */
static bool up_send_acked(CurtainLink &L, const uint8_t *p, size_t len,
                          uint8_t step, uint16_t idx) {
  int slot = (&L == &links[1]) ? 1 : 0;
  wf_upload_ack_t ack;
  xQueueReset(g_upload_acks[slot]);
  diag_log("%c TX step=%u idx=%u bytes=%u", slot ? 'B' : 'A', step, idx, (unsigned)len);
  if (!send_payload(L, p, len)) return false;
  uint32_t t0 = millis();
  while (millis() - t0 < 4000) {
    if (!link_is_up(L)) return false;
    if (xQueueReceive(g_upload_acks[slot], &ack, pdMS_TO_TICKS(20)) != pdTRUE) continue;
    if (ack.step != step || ack.index != idx) continue;
    return true;
  }
  diag_log("%c ACK timeout step=%u idx=%u", slot ? 'B' : 'A', step, idx);
  return false;
}

/* Connect runs on its own task: NimBLE's c->connect() blocks for the whole
 * GAP timeout against a non-responding device, and doing that inside the WS
 * handler stalls every other message — assigning a scanned curtain then
 * looked like nothing happened. The worker parks its verdict in g_conn_*
 * and loop() forwards it as connect_result. */
static void connect_task(void *arg) {
  const int slot = (int)(intptr_t)arg;
  bool ok = link_connect(slot, g_conn_addr[slot]);
  g_conn_ok[slot] = ok;
  g_conn_state[slot] = 2;
  vTaskDelete(NULL);
}

static bool upload_begin_side(int slot) {
  const uint8_t begin[3] = {0xE2, 0x07, (uint8_t)up.n};
  return up_send_acked(links[slot], begin, sizeof begin, 7, (uint16_t)up.n);
}

static bool upload_frame_side(int slot, int i) {
  auto &comps = slot ? up.compR : up.compL;
  static uint8_t fr[3 + FRAME_RAW];
  fr[0] = 0xE2;
  fr[1] = 0x08;
  fr[2] = (uint8_t)(i + 1);
  if (lz4_block_decompress(comps[i].data(), comps[i].size(), fr + 3, FRAME_RAW) != FRAME_RAW)
    return false;
  if (!send_payload(links[slot], fr, sizeof fr, true)) return false;
  diag_log("%c frame=%d raw=%u write-response OK", slot ? 'B' : 'A', i + 1, FRAME_RAW);
  send_progress(slot, i + 1, up.n);
  return true;
}

struct PlaybackContext {
  uint8_t play[7], query[5], started = 0;
  size_t pn, qn;
  uint32_t state_before[2] = {0, 0}, sent_us[2] = {0, 0};
};

static bool playback_start(int slot, void *ctx) {
  auto &playback = *static_cast<PlaybackContext *>(ctx);
  playback.state_before[slot] = links[slot].state_count;
  playback.sent_us[slot] = micros();
  if (!send_payload(links[slot], playback.play, playback.pn)) return false;
  playback.started |= 1 << slot;
  return true;
}

static bool playback_confirm(int slot, void *ctx) {
  auto &playback = *static_cast<PlaybackContext *>(ctx);
  CurtainLink &L = links[slot];
  uint32_t t0 = millis();
  bool queried = false;
  while (millis() - t0 < 3000 && link_is_up(L)) {
    if (L.state_count != playback.state_before[slot] && L.state_mode == 0x74 &&
        L.state_play == 1 && L.state_speed == up.speed) return true;
    if (!queried && millis() - t0 > 500) {
      queried = true;
      if (!send_payload(L, playback.query, playback.qn)) return false;
    }
    vTaskDelay(pdMS_TO_TICKS(20));
  }
  return false;
}

static void upload_task(void *arg) {
  (void)arg;
  UploadResult result;
  result.targets = up.targets;
  result.frames = up.n;
  result.min_heap = ESP.getFreeHeap();
  if (up.min_heap < result.min_heap) result.min_heap = up.min_heap;
  g_up_sent = 0;
  g_up_total = (uint32_t)up.n * ((up.targets & 1 ? 1 : 0) + (up.targets & 2 ? 1 : 0));
  bool transferred = true;
  for (int slot = 0; slot < 2; slot++) {
    if (!(up.targets & (1 << slot))) continue;
    if (!upload_begin_side(slot)) { transferred = false; break; }
  }
  vTaskDelay(pdMS_TO_TICKS(100));
  for (int i = 0; i < up.n && transferred; i++) {
    for (int slot = 0; slot < 2; slot++) {
      if (!(up.targets & (1 << slot))) continue;
      if (!upload_frame_side(slot, i)) { transferred = false; break; }
      uint32_t heap = ESP.getFreeHeap();
      if (heap < result.min_heap) result.min_heap = heap;
      vTaskDelay(pdMS_TO_TICKS(100));
    }
  }
  if (transferred) {
    result.uploaded = result.targets;
    diag_log("all frames delivered; settling %u ms", UPLOAD_SETTLE_MS);
    vTaskDelay(pdMS_TO_TICKS(UPLOAD_SETTLE_MS));
    PlaybackContext playback;
    playback.pn = wf_cmd_play(up.speed, up.bright, playback.play);
    playback.qn = wf_cmd_query(playback.query);
    result.ok = wf_start_playback(up.targets, playback_start, playback_confirm, &playback);
    result.started = playback.started;
    if (playback.started == 3) result.start_skew_us = playback.sent_us[1] - playback.sent_us[0];
  } else {
    send_log("upload: curtain begin or frame write failed", "error");
  }
  result.duration_ms = millis() - up.started_ms;
  xQueueSend(g_upload_results, &result, portMAX_DELAY);
  vTaskDelete(NULL);
}

// ------------------------------------------------------------ stream anim
/* Device-driven streaming: the ESP32 loops frames over BLE as paint
 * commands (e2 0c), so the controller displays without per-frame PC
 * involvement. Mask: 1 bit/LED, MSB-first, column-major (col = i/20,
 * row = i%20) - verified on device 2026-12-06. */
struct AnimState {
  bool active = false;
  bool stop = false;
  int fps = 10;
  int n = 0;
  int pack = 1; /* paints concatenated per write (1..9); device parser must
                  accept multi-command writes - validated on the bench */
  /* Frames stored LZ4-compressed per half (upload-path pattern): raw is
   * 50 frames x 1600B = 80KB - too much for the ~100KB post-BLE heap - but
   * sparse frames compress to ~100-300B per half. Decompressed per frame in
   * anim_task. */
  std::vector<std::vector<uint8_t>> compL, compR;
  size_t used = 0;
  uint32_t min_heap = 0;
};
static AnimState anim;
static uint32_t g_anim_frames = 0;

static uint16_t anim_word(const uint8_t *h, int i) {
  return (uint16_t)((h[2 * i] << 8) | h[2 * i + 1]);
}

/* one curtain half -> concatenated paint payloads (off first).
 *
 * e2 0c paints carry free (hue 0-255, brightness 0-255) - no saturation,
 * which is fine: content words are TSV16 hue7|sat4|val5 and real content is
 * full-saturation. A half can hold 84-109 distinct words (measured on the
 * 50-frame 3D Present); the radio budget is ~21 paints per half per frame
 * (15ms quiet each). So: bucket hue (15 x 8 steps) x brightness (8 x 4
 * steps), keep the 20 fullest buckets, and fold every other pixel into its
 * NEAREST kept entry (toroidal hue distance) - never into off, or the fold
 * erases detail (measured: exact-match palettes collapsed that animation to
 * dim pastel blobs). Off (word 0) is always its own first paint, so a paint
 * dropped mid-frame leaves a pixel dark instead of ghosted. */
#define PAINT_HB 15 /* hue buckets (120 / 8) */
#define PAINT_BB 8  /* brightness buckets (32 / 4) */
#define PAINT_MAX 20
static void encode_paints(const uint8_t *half, std::vector<std::vector<uint8_t>> &out) {
  static int bcnt[PAINT_HB][PAINT_BB];
  static int bword[PAINT_HB][PAINT_BB]; /* representative word (in-bucket) */
  static bool keep[PAINT_HB][PAINT_BB];
  static int8_t idx[PAINT_HB][PAINT_BB]; /* bucket -> pal index, -1 = off */
  static int8_t fhb[PAINT_HB][PAINT_BB]; /* fold target coords */
  static int8_t fbb[PAINT_HB][PAINT_BB];
  for (int a = 0; a < PAINT_HB; a++)
    for (int b = 0; b < PAINT_BB; b++) { bcnt[a][b] = 0; bword[a][b] = 0; keep[a][b] = false; idx[a][b] = -1; fhb[a][b] = a; fbb[a][b] = b; }
  for (int i = 0; i < 400; i++) {
    uint16_t w = anim_word(half, i);
    if (!w) continue;
    int hb = ((w >> 9) & 0x7F) / 8; if (hb >= PAINT_HB) hb = PAINT_HB - 1;
    int bb = (w & 0x1F) / 4;        if (bb >= PAINT_BB) bb = PAINT_BB - 1;
    bcnt[hb][bb]++;
    if (w != bword[hb][bb]) { bword[hb][bb] = w; }
  }
  /* keep the 20 fullest buckets */
  int nkeep = 0;
  for (;;) {
    int bi = -1, bj = -1, best = 0;
    for (int a = 0; a < PAINT_HB && nkeep < PAINT_MAX; a++)
      for (int b = 0; b < PAINT_BB; b++)
        if (!keep[a][b] && bcnt[a][b] > best) { best = bcnt[a][b]; bi = a; bj = b; }
    if (bi < 0) break;
    keep[bi][bj] = true;
    nkeep++;
  }
  /* fold every non-kept non-empty bucket into its nearest kept bucket
   * (toroidal hue distance + brightness distance, hue weighted 2x) */
  for (int a = 0; a < PAINT_HB; a++)
    for (int b = 0; b < PAINT_BB; b++) {
      if (keep[a][b] || !bcnt[a][b]) continue;
      int di = -1, dj = -1, bd = 1 << 30;
      for (int c = 0; c < PAINT_HB; c++)
        for (int d = 0; d < PAINT_BB; d++) {
          if (!keep[c][d]) continue;
          int dh = abs(a - c); if (dh > PAINT_HB / 2) dh = PAINT_HB - dh;
          int db = abs(b - d);
          int dist = dh * dh * 4 + db * db;
          if (dist < bd) { bd = dist; di = c; dj = d; }
        }
      fhb[a][b] = di; fbb[a][b] = dj;
      bcnt[a][b] = 0;
      bword[a][b] = bword[di][dj]; /* bucket now paints as its fold target */
    }
  /* pal: off first (a dropped paint then leaves pixels dark, not ghosted),
   * then the kept buckets; idx maps every bucket to its pal index */
  uint16_t pal[PAINT_MAX + 1];
  int np = 0;
  bool have_off = false;
  for (int i = 0; i < 400; i++) if (!anim_word(half, i)) { have_off = true; break; }
  if (have_off) pal[np++] = 0;
  for (int a = 0; a < PAINT_HB; a++)
    for (int b = 0; b < PAINT_BB; b++)
      if (keep[a][b]) { idx[a][b] = np; pal[np++] = bword[a][b]; }
  for (int a = 0; a < PAINT_HB; a++)
    for (int b = 0; b < PAINT_BB; b++)
      if (!keep[a][b] && bword[a][b]) idx[a][b] = idx[fhb[a][b]][fbb[a][b]];
  for (int c = 0; c < np; c++) {
    uint8_t mask[50] = {0};
    for (int i = 0; i < 400; i++) {
      uint16_t pw = anim_word(half, i);
      if (!pw) { if (c == 0 && have_off) mask[i >> 3] |= 0x80 >> (i & 7); continue; }
      int hb = ((pw >> 9) & 0x7F) / 8; if (hb >= PAINT_HB) hb = PAINT_HB - 1;
      int bb = (pw & 0x1F) / 4;        if (bb >= PAINT_BB) bb = PAINT_BB - 1;
      if (idx[hb][bb] == c) mask[i >> 3] |= 0x80 >> (i & 7);
    }
    uint16_t w = pal[c];
    int hue = round(((w >> 9) & 0x7F) * 3 * 255.0 / 360.0);
    int bri = round((w & 0x1F) * 255.0 / 31.0);
    uint8_t p[55];
    size_t n = wf_cmd_paint(hue, bri, mask, 50, p);
    out.emplace_back(p, p + n);
  }
}

static void anim_task(void *arg) {
  (void)arg;
  const TickType_t period = pdMS_TO_TICKS(1000 / (anim.fps ? anim.fps : 10));
  const int pack = (anim.pack >= 1 && anim.pack <= 9) ? anim.pack : 1;
  uint8_t chunkL[9 * 55], chunkR[9 * 55];
  static uint8_t rawL[FRAME_RAW], rawR[FRAME_RAW];
  while (!anim.stop) {
    for (int i = 0; i < anim.n && !anim.stop; i++) {
      /* decompress this frame's halves, then encode paints */
      if (lz4_block_decompress(anim.compL[i].data(), anim.compL[i].size(),
                               rawL, FRAME_RAW) != FRAME_RAW) { anim.stop = true; break; }
      if (lz4_block_decompress(anim.compR[i].data(), anim.compR[i].size(),
                               rawR, FRAME_RAW) != FRAME_RAW) { anim.stop = true; break; }
      /* Encode both halves, then interleave their paints: the two curtains
       * are independent BLE links and each only needs PAINT_GAP_MS of quiet
       * after its OWN paints, so the quiet windows overlap. Frame time drops
       * from nL+nR gaps to max(nL,nR) (~2x), both halves finish in the same
       * window (A/B sync), and each curtain still receives its paints in
       * order, PAINT_GAP_MS apart - the constraint that held on the bench. */
      std::vector<std::vector<uint8_t>> cmdsL, cmdsR;
      if (links[0].connected) encode_paints(rawL, cmdsL);
      if (links[1].connected) encode_paints(rawR, cmdsR);
      int nmax = (int)cmdsL.size() > (int)cmdsR.size() ? (int)cmdsL.size() : (int)cmdsR.size();
      for (int k = 0; k < nmax && !anim.stop; k++) {
        if (pack == 1) {
          if (k < (int)cmdsL.size()) send_payload(links[0], cmdsL[k].data(), cmdsL[k].size());
          if (k < (int)cmdsR.size()) send_payload(links[1], cmdsR[k].data(), cmdsR[k].size());
        } else {
          /* up to `pack` consecutive paints per half in ONE write (495B max,
           * unframed at MTU 512) - ~7x fewer radio events if the device
           * parser takes multi-command writes (bench-validated) */
          size_t ol = 0, orl = 0;
          for (int j = 0; j < pack; j++) {
            int il = k * pack + j, ir = k * pack + j;
            if (il < (int)cmdsL.size()) { memcpy(chunkL + ol, cmdsL[il].data(), 55); ol += 55; }
            if (ir < (int)cmdsR.size()) { memcpy(chunkR + orl, cmdsR[ir].data(), 55); orl += 55; }
          }
          if (ol) send_payload(links[0], chunkL, ol);
          if (orl) send_payload(links[1], chunkR, orl);
        }
        vTaskDelay(pdMS_TO_TICKS(PAINT_GAP_MS));
      }
      g_anim_frames++;
      vTaskDelay(period);
    }
  }
  anim.active = false;
  queue_ws("{\"t\":\"anim_stopped\"}");
  vTaskDelete(NULL);
}

// ------------------------------------------------------------ websocket JSON
static void cmd_simple(const char *t, uint8_t ws_num, int slot_mask,
                       const DynamicJsonDocument &doc) {
  (void)doc;
  uint8_t p[8];
  size_t n;
  bool any = false;
  if (!strcmp(t, "power")) {
    n = wf_cmd_power(doc["on"] | false, p);
    any = true;
  } else if (!strcmp(t, "play")) {
    n = wf_cmd_play(doc["speed"] | 75, doc["brightness"] | 100, p);
    any = true;
  } else if (!strcmp(t, "solid")) {
    n = wf_cmd_solid(doc["pixel"] | 0, p);
    any = true;
  } else if (!strcmp(t, "effect")) {
    if (anim.active) anim.stop = true; /* factory pattern takes over from streaming */
    n = wf_cmd_effect(doc["id"] | 1, doc["speed"] | 80, doc["brightness"] | 80, p);
    any = true;
  }
  if (!any) return;
  for (int s = 0; s < 2; s++)
    if (((slot_mask >> s) & 1) && link_ensure(s)) send_payload(links[s], p, n);
  char j[64];
  snprintf(j, sizeof j, "{\"t\":\"done\",\"op\":\"%s\"}", t);
  ws.sendTXT(ws_num, j);
}

/* Bounded RTC log survives panic resets; HTTP /diag is independent of USB. */
typedef struct { uint32_t magic, len; char buf[1280]; } Rtcdiag_t;
RTC_NOINIT_ATTR static Rtcdiag_t g_rtc;
static portMUX_TYPE g_diag_mux = portMUX_INITIALIZER_UNLOCKED;
static void diag_log(const char *fmt, ...) {
  if (g_rtc.magic != 0xDEAD0002u) return;
  char line[192];
  va_list ap;
  va_start(ap, fmt);
  int n = vsnprintf(line, sizeof(line) - 1, fmt, ap);
  va_end(ap);
  if (n <= 0) return;
  size_t count = (size_t)n < sizeof(line) - 2 ? (size_t)n : sizeof(line) - 2;
  if (!count || line[count - 1] != '\n') line[count++] = '\n';
  portENTER_CRITICAL(&g_diag_mux);
  for (size_t i = 0; i < count; i++) g_rtc.buf[(g_rtc.len + i) % sizeof(g_rtc.buf)] = line[i];
  g_rtc.len += count;
  portEXIT_CRITICAL(&g_diag_mux);
}

static void handle(uint8_t ws_num, const String &json) {
  diag_log("[handle] len=%u head=%.28s\n", (unsigned)json.length(), json.c_str());
  DynamicJsonDocument doc(8192);
  DeserializationError err = deserializeJson(doc, json);
  if (err) {
    char e[160];
    String head = json.substring(0, 10), tail = json.substring(json.length() - 6);
    snprintf(e, sizeof e,
             "{\"t\":\"error\",\"msg\":\"bad json len=%zu err=%s head=%s tail=%s\"}",
             json.length(), err.c_str(), head.c_str(), tail.c_str());
    ws.sendTXT(ws_num, e);
    return;
  }
  const char *t = doc["t"] | "";
  bool readonly = !strcmp(t, "status") || !strcmp(t, "up_diag") || !strcmp(t, "anim_diag");
  bool connecting = g_conn_state[0] == 1 || g_conn_state[1] == 1;
  if (connecting && !readonly) {
    ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"device assignment in progress\"}");
    return;
  }
  if (up.active && !readonly && strcmp(t, "upload_frame") && strcmp(t, "upload_end") && strcmp(t, "up_reset")) {
    ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"upload in progress\"}");
    return;
  }
  if (!strcmp(t, "beacon")) {
    NimBLEAdvertising *adv = NimBLEDevice::getAdvertising();
    adv->setName("IOTBT-TEST");
    bool ok = adv->start();
    Serial.printf("[beacon] start ok=%d\n", ok);
    ws.sendTXT(ws_num, ok ? "{\"t\":\"done\",\"op\":\"beacon\"}"
                          : "{\"t\":\"error\",\"msg\":\"beacon start failed\"}");
  } else if (!strcmp(t, "scan")) {
    scan_start();
  } else if (!strcmp(t, "connect")) {
    const char *slot = doc["slot"] | "left";
    const char *addr = doc["address"];
    int s = (slot && !strcmp(slot, "right")) ? 1 : 0;
    if (doc["sim"] | false) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"sim only in server.py\"}");
      return;
    }
    if (!addr) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"address required\"}");
      return;
    }
    if (links[1 - s].wanted_addr.equalsIgnoreCase(addr)) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"device already assigned to the other side\"}");
      return;
    }
    if (g_conn_state[s] == 1) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"connect already running for slot\"}");
      return;
    }
    link_disconnect(s);
    g_conn_addr[s] = addr;
    g_conn_state[s] = 1;
    if (xTaskCreate(connect_task, "conn", 8192, (void *)(intptr_t)s, 1,
                    &g_conn_tid[s]) != pdPASS) {
      g_conn_state[s] = 0;
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"connect task spawn failed\"}");
      return;
    }
    char j[160];
    snprintf(j, sizeof j, "{\"t\":\"connecting\",\"slot\":\"%s\",\"address\":\"%s\"}",
             s ? "right" : "left", addr);
    ws.sendTXT(ws_num, j);
  } else if (!strcmp(t, "raw")) {
    const char *slot = doc["slot"] | "left";
    int s = (!strcmp(slot, "right")) ? 1 : 0;
    const char *hex = doc["hex"];
    static uint8_t buf[256];
    if (!hex) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"raw needs hex\"}");
      return;
    }
    size_t hl = strlen(hex);
    if (hl == 0 || (hl & 1) || hl > 2 * sizeof(buf)) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"raw hex length\"}");
      return;
    }
    for (size_t i = 0; i < hl / 2; i++) {
      char b[3] = {hex[2 * i], hex[2 * i + 1], 0};
      buf[i] = (uint8_t)strtol(b, NULL, 16);
    }
    if (!link_ensure(s)) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"slot not connected\"}");
      return;
    }
    send_payload(links[s], buf, hl / 2);
    ws.sendTXT(ws_num, "{\"t\":\"done\",\"op\":\"raw\"}");
  } else if (!strcmp(t, "disconnect")) {
    const char *slot = doc["slot"] | "left";
    link_disconnect((slot && !strcmp(slot, "right")) ? 1 : 0);
    ws.sendTXT(ws_num, "{\"t\":\"done\",\"op\":\"disconnect\"}");
  } else if (!strcmp(t, "upload_begin")) {
    if (up.active) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"upload already in progress\"}");
      return;
    }
    int n = doc["n"] | 0, speed = doc["speed"] | 75, bright = doc["brightness"] | 100;
    if (n < 1 || n > MAX_FRAMES || speed < 0 || speed > 100 || bright < 0 || bright > 100) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"invalid upload frame count, speed or brightness\"}");
      return;
    }
    if (anim.active) {
      anim.stop = true;
      for (int i = 0; i < 100 && anim.active; i++) vTaskDelay(pdMS_TO_TICKS(20));
      if (anim.active) {
        ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"stream still stopping\"}");
        return;
      }
    }
    uint8_t targets = 0;
    for (int s = 0; s < 2; s++) {
      if (links[s].wanted_addr.length() && !link_is_up(links[s])) {
        ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"an assigned curtain is disconnected\"}");
        return;
      }
      if (link_is_up(links[s])) targets |= 1 << s;
    }
    if (!targets) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"no devices connected\"}");
      return;
    }
    up = UploadState();
    up.active = true;
    up.owner = ws_num;
    up.targets = targets;
    up.last_frame_ms = millis();
    up.started_ms = up.last_frame_ms;
    up.min_heap = ESP.getFreeHeap();
    up.n = n;
    up.speed = speed;
    up.bright = bright;
    up.raw_total = (uint32_t)n * FRAME_RAW;
    up.compL.reserve(n);
    up.compR.reserve(n);
    ws.sendTXT(ws_num, "{\"t\":\"upload_ready\"}");
  } else if (!strcmp(t, "upload_frame")) {
    if (!up.active || up.sending || up.owner != ws_num) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"no receiving upload owned by this client\"}");
      return;
    }
    int i = doc["i"] | -1;
    const char *b64 = doc["b64"] | "";
    uint32_t hash = frame_hash(b64);
    int received = (int)up.compL.size();
    if (i == received - 1 && i >= 0 && hash == up.last_frame_hash) {
      char ack[48];
      snprintf(ack, sizeof ack, "{\"t\":\"frame_ok\",\"i\":%d}", i);
      ws.sendTXT(ws_num, ack);
      up.last_frame_ms = millis();
      return;
    }
    if (i != received || i >= up.n || !upload_frame(b64, strlen(b64))) {
      up = UploadState();
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"upload rejected: frame order, size or memory limit\"}");
      return;
    }
    up.last_frame_hash = hash;
    up.last_frame_ms = millis();
    char ack[48];
    snprintf(ack, sizeof ack, "{\"t\":\"frame_ok\",\"i\":%d}", i);
    ws.sendTXT(ws_num, ack);
  } else if (!strcmp(t, "upload_end")) {
    if (!up.active || up.sending || up.owner != ws_num) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"no receiving upload owned by this client\"}");
      return;
    }
    if ((int)up.compL.size() != up.n || (int)up.compR.size() != up.n) {
      up = UploadState();
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"incomplete upload timeline\"}");
      return;
    }
    up.sending = true;
    if (xTaskCreate(upload_task, "upload", 8192, nullptr, 4, nullptr) != pdPASS) {
      up = UploadState();
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"could not start upload worker\"}");
    }
  } else if (!strcmp(t, "up_diag")) {
    char j[448];
    snprintf(j, sizeof j,
             "{\"t\":\"up_diag\",\"active\":%s,\"n\":%d,\"compL\":%u,"
             "\"compR\":%u,\"comp_bytes\":%u,\"wl\":%u,\"b64len\":%u,"
             "\"last_frames\":%d,\"last_ok\":%s,\"last_min_heap\":%u,"
             "\"last_duration_ms\":%u,\"last_start_skew_us\":%u}",
             up.active ? "true" : "false", up.n, (unsigned)up.compL.size(),
             (unsigned)up.compR.size(), (unsigned)up_comp_bytes(),
             (unsigned)g_last_wl, (unsigned)g_last_b64len,
             g_last_upload.frames, g_last_upload.ok ? "true" : "false",
             (unsigned)g_last_upload.min_heap, (unsigned)g_last_upload.duration_ms,
             (unsigned)g_last_upload.start_skew_us);
    ws.sendTXT(ws_num, j);
  } else if (!strcmp(t, "up_reset")) {
    if (up.sending || (up.active && up.owner != ws_num)) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"cannot reset another active upload\"}");
      return;
    }
    up = UploadState();
    ws.sendTXT(ws_num, "{\"t\":\"done\",\"op\":\"up_reset\"}");
  } else if (!strcmp(t, "status")) {
    String j = String("{\"t\":\"status_result\",\"firmware\":\"") + FW_VERSION + "\",\"devices\":{";
    for (int s = 0; s < 2; s++) {
      bool alive = link_is_up(links[s]);
      if (s) j += ",";
      j += String(s ? "\"right\"" : "\"left\"") + ":{";
      j += "\"connected\":" + String(alive ? "true" : "false") + ",";
      j += "\"address\":" + (links[s].wanted_addr.length() ? "\"" + links[s].wanted_addr + "\"" : "null") + ",";
      j += "\"wanted\":" + (links[s].wanted_addr.length()
                                ? "\"" + links[s].wanted_addr + "\""
                                : "null") + ",";
      j += "\"connecting\":" + String(g_conn_state[s] == 1 ? "true" : "false") + ",";
      j += "\"upload_acks\":" + String((unsigned)links[s].upload_ack_count) + ",";
      j += "\"mode\":" + String((unsigned)links[s].state_mode) + ",";
      j += "\"sim\":false,\"mtu\":" + String(alive
                                                 ? (unsigned)links[s].client->getMTU()
                                                 : 0) + ",";
      j += "\"reconnects\":" + String((unsigned)links[s].reconnect_count) + "}";
    }
    j += "}";
    j += ",\"writes\":{";
    for (int s = 0; s < 2; s++) {
      if (s) j += ",";
      j += String(s ? "\"right\"" : "\"left\"") + ":{";
      j += "\"ok\":" + String((unsigned)g_stats[s].writes_ok) + ",";
      j += "\"fail\":" + String((unsigned)g_stats[s].writes_fail) + "}";
    }
    j += "},\"anim_frames\":" + String((unsigned)g_anim_frames) +
         ",\"anim_used\":" + String((unsigned)anim.used) +
         ",\"anim_min_heap\":" + String((unsigned)anim.min_heap) +
         ",\"streaming\":" + String(anim.active ? "true" : "false") + "}";
    ws.sendTXT(ws_num, j);
  } else if (!strcmp(t, "anim_begin")) {
    if (anim.active) {
      /* zombie anims outlive their client (WS died mid-stream); ask the
       * running task to stop and wait for it to exit before resetting,
       * otherwise a second task stacks on it and floods the BLE link */
      anim.stop = true;
      for (int i = 0; i < 50 && anim.active; i++)
        vTaskDelay(pdMS_TO_TICKS(20));
    }
    if (anim.active) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"previous stream still stopping\"}");
      return;
    }
    anim = AnimState();
    anim.n = doc["n"] | 0;
    if (anim.n <= 0 || anim.n > MAX_FRAMES) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"anim: bad frame count\"}");
      anim.n = 0;
    } else {
      /* Frames persist for the whole loop, LZ4-compressed per half. The
       * incompressible worst case is n x 2 x COMPRESSED_FRAME_BOUND; real
       * content is far smaller. Fail fast only if even the worst case cannot
       * fit with 16KB headroom - the per-frame check is the real gate. */
      size_t worst = (size_t)anim.n * 2 * COMPRESSED_FRAME_BOUND;
      if (ESP.getFreeHeap() < worst + 16384) {
        char e[110];
        snprintf(e, sizeof e,
                 "{\"t\":\"error\",\"msg\":\"anim: heap too low (%u free, %u worst)\"}",
                 (unsigned)ESP.getFreeHeap(), (unsigned)worst);
        ws.sendTXT(ws_num, e);
        anim.n = 0;
      } else {
        Serial.printf("[anim] begin n=%d free=%u worst=%u\n", anim.n,
                      (unsigned)ESP.getFreeHeap(), (unsigned)worst);
      }
    }
  } else if (!strcmp(t, "anim_frame")) {
    if (!anim.n) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"anim_frame before begin\"}");
    } else if ((int)anim.compL.size() != (doc["i"] | -1)) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"anim out-of-order frame\"}");
    } else {
      static uint8_t wire[FRAME_RAW * 2];
      size_t wl = b64decode(doc["b64"] | "", strlen(doc["b64"] | ""), wire,
                            sizeof(wire));
      if (wl != sizeof(wire)) {
        char e[96];
        snprintf(e, sizeof e,
                 "{\"t\":\"error\",\"msg\":\"anim: bad frame size wl=%d,"
                 "b64len=%zu\"}", (int)wl, strlen(doc["b64"] | ""));
        ws.sendTXT(ws_num, e);
      } else {
        static uint8_t out[2][COMPRESSED_FRAME_BOUND];
        size_t l0 = lz4_block_compress(wire, FRAME_RAW, out[0], sizeof(out[0]));
        size_t l1 = lz4_block_compress(wire + FRAME_RAW, FRAME_RAW, out[1],
                                       sizeof(out[1]));
        if (!l0 || !l1) {
          ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"anim: compress failed\"}");
        } else if (anim.used + l0 + l1 > MAX_COMPRESSED_TOTAL ||
                   ESP.getFreeHeap() < l0 + l1 + 16384) {
          char e[110];
          snprintf(e, sizeof e,
                   "{\"t\":\"error\",\"msg\":\"anim: storage full (used %u, +"
                   " %u, free %u)\"}", (unsigned)anim.used, (unsigned)(l0 + l1),
                   (unsigned)ESP.getFreeHeap());
          ws.sendTXT(ws_num, e);
        } else {
          anim.compL.emplace_back(out[0], out[0] + l0);
          anim.compR.emplace_back(out[1], out[1] + l1);
          anim.used += l0 + l1;
          uint32_t h = ESP.getFreeHeap();
          if (!anim.min_heap || h < anim.min_heap) anim.min_heap = h;
          char e[48];
          snprintf(e, sizeof e, "{\"t\":\"frame_ok\",\"i\":%d}", doc["i"] | -1);
          ws.sendTXT(ws_num, e);
        }
      }
    }
  } else if (!strcmp(t, "anim_start")) {
    if (anim.active) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"anim already running\"}");
    } else if (!anim.n || (int)anim.compL.size() != anim.n) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"anim: incomplete timeline\"}");
    } else if (ESP.getFreeHeap() < 16384) {
      /* task stack (~8KB) + per-frame cmds vectors need headroom; the frames
       * are already resident (compressed), so a low heap here means the
       * stream ate too much - refuse instead of aborting mid-spawn */
      char e[80];
      snprintf(e, sizeof e, "{\"t\":\"error\",\"msg\":\"anim: heap low at start (%u)\"}",
               (unsigned)ESP.getFreeHeap());
      ws.sendTXT(ws_num, e);
    } else {
      anim.fps = doc["fps"] | 10;
      anim.pack = doc["pack"] | 1; /* 1 = one paint per write (safe); >1 =
        concatenate up to 9 per write - only if the device parser is known to
        accept multi-command writes (validate visually first) */
      if (anim.pack < 1) anim.pack = 1;
      if (anim.pack > 9) anim.pack = 9;
      anim.stop = false;
      anim.active = true;
      xTaskCreate(anim_task, "anim", 8192, nullptr, 4, nullptr);
      char j[80];
      snprintf(j, sizeof j, "{\"t\":\"anim_started\",\"fps\":%d,\"pack\":%d}",
               anim.fps, anim.pack);
      ws.sendTXT(ws_num, j);
    }
  } else if (!strcmp(t, "anim_diag")) {
    if (!anim.n || !anim.compR.size()) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"anim_diag: no frames\"}");
    } else {
      static uint8_t raw[FRAME_RAW];
      if (lz4_block_decompress(anim.compR[0].data(), anim.compR[0].size(),
                               raw, FRAME_RAW) != FRAME_RAW) {
        ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"anim_diag: decompress failed\"}");
        return;
      }
      std::vector<std::vector<uint8_t>> cmds;
      encode_paints(raw, cmds);
      String j = "{\"t\":\"anim_diag\",\"npay\":";
      j += String((unsigned)cmds.size()) + ",\"hex\":\"";
      for (auto &c : cmds)
        for (uint8_t b : c) {
          if (b < 0x10) j += '0';
          j += String((unsigned)b, 16);
        }
      j += "\"}";
      ws.sendTXT(ws_num, j.c_str());
    }
  } else if (!strcmp(t, "anim_stop")) {
    anim.stop = true;
  } else if (!strcmp(t, "paint")) {
    const char *mh = doc["mask"] | "";
    uint8_t mask[256];
    size_t ml = b64decode(mh, strlen(mh), mask, sizeof(mask));
    if (!ml) {
      ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"paint: bad mask\"}");
    } else {
      uint8_t p[5 + 256];
      size_t n = wf_cmd_paint(doc["hue"] | 0, doc["brightness"] | 0, mask,
                              ml, p);
      int m = 3;
      const char *slot = doc["slot"];
      if (slot && !strcmp(slot, "left")) m = 1;
      else if (slot && !strcmp(slot, "right")) m = 2;
      bool any = false;
      for (int s = 0; s < 2; s++)
        if ((m >> s) & 1 && link_ensure(s)) {
          send_payload(links[s], p, n);
          any = true;
        }
      if (!any)
        ws.sendTXT(ws_num, "{\"t\":\"error\",\"msg\":\"paint: no devices\"}");
      else
        ws.sendTXT(ws_num, "{\"t\":\"done\",\"op\":\"paint\"}");
    }
  } else if (!strcmp(t, "power") || !strcmp(t, "play") || !strcmp(t, "solid") ||
             !strcmp(t, "effect")) {
    int mask = 3;
    const char *slot = doc["slot"];
    if (slot && !strcmp(slot, "left")) mask = 1;
    else if (slot && !strcmp(slot, "right")) mask = 2;
    cmd_simple(t, ws_num, mask, doc);
  } else {
    char j[96];
    snprintf(j, sizeof j, "{\"t\":\"error\",\"msg\":\"unknown t: %s\"}", t);
    ws.sendTXT(ws_num, j);
  }
}

static void on_ws_event(uint8_t num, WStype_t type, uint8_t *payload, size_t len) {
  if (type == WStype_DISCONNECTED && up.active && !up.sending && up.owner == num)
    up = UploadState();
  if (type == WStype_TEXT) handle(num, String((char *)payload, len));
}

// ------------------------------------------------------------------- lifecycle
static void wifi_connect() {
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  uint32_t t0 = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t0 < 20000) delay(250);
  if (WiFi.status() == WL_CONNECTED) {
    configTime(0, 0, "pool.ntp.org", "time.nist.gov");
    Serial.printf("wifi ok: %s\n", WiFi.localIP().toString().c_str());
  } else {
    Serial.println("wifi FAILED (continuing; BLE still usable)");
  }
}

void setup() {
  Serial.begin(115200);
  delay(300);
  if (g_rtc.magic != 0xDEAD0002u) {
    g_rtc.magic = 0xDEAD0002u;
    g_rtc.len = 0;
    memset(g_rtc.buf, 0, sizeof(g_rtc.buf));
  }
  diag_log("boot %s reason=%d", FW_VERSION, (int)esp_reset_reason());
  g_ws_events = xQueueCreate(24, sizeof(WsEvent));
  g_upload_results = xQueueCreate(1, sizeof(UploadResult));
  for (int s = 0; s < 2; s++) g_upload_acks[s] = xQueueCreate(8, sizeof(wf_upload_ack_t));
  if (!g_ws_events || !g_upload_results || !g_upload_acks[0] || !g_upload_acks[1]) abort();
  tft_init();
  tft_stats();
  NimBLEDevice::init("");
  NimBLEDevice::setMTU(WF_MTU_MAX); /* match Android 512B MTU for 2-chunk EA 03 frames */
  Serial.println("[boot] pre-wifi scan 6s");
  scan_start();
  delay(6500);
  Serial.printf("[boot] pre-wifi devs=%d\n", (int)g_devs.size());
  wifi_connect();
  http.on("/", HTTP_GET, []() { http.send_P(200, PSTR("text/html"), INDEX_HTML); });
  http.on("/index.html", HTTP_GET, []() { http.send_P(200, PSTR("text/html"), INDEX_HTML); });
  http.on("/style.css", HTTP_GET, []() { http.send_P(200, PSTR("text/css"), STYLE_CSS); });
  http.on("/static/style.css", HTTP_GET,
          []() { http.send_P(200, PSTR("text/css"), STYLE_CSS); });
  http.on("/app.js", HTTP_GET,
          []() { http.send_P(200, PSTR("application/javascript"), APP_JS); });
  http.on("/static/app.js", HTTP_GET,
          []() { http.send_P(200, PSTR("application/javascript"), APP_JS); });

  http.on("/scenes.idx", HTTP_GET, []() {
    http.send_P(200, PSTR("application/json"), SCENES_IDX, sizeof(SCENES_IDX) - 1);
  });
  http.on("/scenes.bin", HTTP_GET, []() {
    http.send_P(200, PSTR("application/octet-stream"), SCENES_BIN,
                sizeof(SCENES_BIN) - 1);
  });
  http.on("/scenes_sheet.png", HTTP_GET, []() {
    http.send_P(200, PSTR("image/png"), SCENES_SHEET, sizeof(SCENES_SHEET) - 1);
  });
  http.on("/diag", HTTP_GET, []() {
    String s = String("firmware=") + FW_VERSION + " uptime_ms=" + String(millis()) +
               " reset_reason=" + String((int)esp_reset_reason()) + "\n";
    for (int slot = 0; slot < 2; slot++) {
      s += String(slot ? "B " : "A ") + links[slot].wanted_addr +
           " connected=" + String(link_is_up(links[slot])) +
           " acks=" + String((unsigned)links[slot].upload_ack_count) + "\n";
    }
    s += "last_frames=" + String(g_last_upload.frames) +
         " ok=" + String(g_last_upload.ok) +
         " min_heap=" + String((unsigned)g_last_upload.min_heap) +
         " duration_ms=" + String((unsigned)g_last_upload.duration_ms) +
         " start_skew_us=" + String((unsigned)g_last_upload.start_skew_us) + "\n";
    char log[sizeof(g_rtc.buf)];
    portENTER_CRITICAL(&g_diag_mux);
    size_t count = g_rtc.len < sizeof(log) ? g_rtc.len : sizeof(log);
    size_t start = g_rtc.len <= sizeof(log) ? 0 : g_rtc.len % sizeof(log);
    for (size_t i = 0; i < count; i++) log[i] = g_rtc.buf[(start + i) % sizeof(log)];
    portEXIT_CRITICAL(&g_diag_mux);
    s.concat(log, count);
    http.send(200, PSTR("text/plain"), s);
  });
  http.begin();
  ws.begin();
  ws.onEvent(on_ws_event);
  Serial.println("esp32-bridge ready");
  Serial.println("[net] ready; serving http :80 ws :81 ip=" +
                WiFi.localIP().toString());
}

void loop() {
  http.handleClient();
  ws.loop();
  WsEvent event;
  while (xQueueReceive(g_ws_events, &event, 0) == pdTRUE) {
    if (event.broadcast) ws.broadcastTXT(event.text);
    else ws.sendTXT(event.client, event.text);
  }
  UploadResult result;
  if (xQueueReceive(g_upload_results, &result, 0) == pdTRUE) {
    g_last_upload = result;
    char j[512];
    snprintf(j, sizeof j,
             "{\"t\":\"upload_done\",\"ok\":%s,\"targets\":%u,\"uploaded\":%u,"
             "\"error\":\"%s\",\"stats\":{\"frames\":%d,\"raw_bytes\":%u,\"compressed_bytes\":%u,"
             "\"duration_ms\":%u,\"min_heap_bytes\":%u,\"start_dispatch_skew_us\":%u}}",
             result.ok ? "true" : "false", result.targets, result.uploaded,
             result.ok ? "" : "curtain upload or playback confirmation failed",
             up.n, up.raw_total, (unsigned)up_comp_bytes(),
             (unsigned)result.duration_ms, (unsigned)result.min_heap, (unsigned)result.start_skew_us);
    ws.sendTXT(up.owner, j);
    diag_log("upload frames=%d ok=%u min_heap=%u start_skew_us=%u", result.frames, result.ok,
             (unsigned)result.min_heap, (unsigned)result.start_skew_us);
    up = UploadState();
  }
  if (g_scan_pending && millis() > g_scan_deadline) {
    g_scan_pending = false;
    scan_finish();
  }
  for (int s = 0; s < 2; s++) {
    if (g_conn_state[s] == 2) {
      g_conn_state[s] = 0;
      char j[192];
      snprintf(j, sizeof j,
               "{\"t\":\"connect_result\",\"slot\":\"%s\",\"ok\":%s,\"sim\":false,\"address\":\"%s\"}",
               s ? "right" : "left", g_conn_ok[s] ? "true" : "false", links[s].wanted_addr.c_str());
      ws.broadcastTXT(j);
    }
  }
  static uint32_t last_wifi_check = 0;
  if (millis() - last_wifi_check > 10000) {
    last_wifi_check = millis();
    if (WiFi.status() != WL_CONNECTED) WiFi.reconnect();
  }
  /* BLE health: 30s idle keepalive (ea81 query) + 10s background reconnect
   * for any slot that dropped involuntarily while wanted_addr is set. */
  static uint32_t last_ble_maint = 0;
  if (!up.active && !anim.active && !g_scan_pending &&
      g_conn_state[0] != 1 && g_conn_state[1] != 1 &&
      millis() - last_ble_maint > 10000) {
    last_ble_maint = millis();
    uint8_t q[8];
    size_t qn = wf_cmd_query(q);
    for (int s = 0; s < 2; s++) {
      if (link_is_up(links[s])) {
        if (millis() - links[s].last_tx_ms >= 30000)
          send_payload(links[s], q, qn);
      } else if (links[s].wanted_addr.length()) {
        g_conn_addr[s] = links[s].wanted_addr;
        g_conn_state[s] = 1;
        if (xTaskCreate(connect_task, "reconnect", 8192, (void *)(intptr_t)s, 1, &g_conn_tid[s]) != pdPASS)
          g_conn_state[s] = 0;
        break;
      }
    }
  }
  static uint32_t last_diag_hb = 0;
  if (millis() - last_diag_hb > 10000) {
    last_diag_hb = millis();
    diag_log("[hb] up=%u heap=%u up_active=%d compL=%u\n", (unsigned)millis(),
             (unsigned)ESP.getFreeHeap(), (int)up.active, (unsigned)up.compL.size());
  }
  static uint32_t last_status = 0;
  /* a stalled upload (WS died mid-stream) must not wedge the bridge in
   * "upload already in progress" forever */
  if (up.active && !up.sending && millis() - up.last_frame_ms > 15000) {
    up = UploadState();
    send_log("upload aborted: idle timeout", "error");
  }
  if (millis() - last_status > 5000) {
    last_status = millis();
    Serial.printf("[status] wifi=%d ip=%s links=%d%d notify=%u,%u uploading=%d heap=%u\n",
                  (int)(WiFi.status() == WL_CONNECTED),
                  WiFi.status() == WL_CONNECTED ? WiFi.localIP().toString().c_str() : "-",
                  link_is_up(links[0]), link_is_up(links[1]),
                  links[0].notify_count, links[1].notify_count,
                  up.active, ESP.getFreeHeap());
    tft_stats();
  }
  delay(1);
}