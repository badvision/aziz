#include "protocol_c.h"
#include <string.h>

size_t wf_checksum(const uint8_t *data, size_t len) {
  size_t s = 0;
  for (size_t i = 0; i < len; i++) s += data[i];
  return s & 0xFF;
}

void wf_framer_init(wf_framer_t *f, uint16_t mtu) {
  if (mtu < 64) mtu = 64;
  if (mtu > WF_MTU_MAX) mtu = WF_MTU_MAX;
  f->mtu = mtu;
  f->seq = 1;
}

static uint8_t wf_next_seq(wf_framer_t *f) {
  f->seq = (uint8_t)((f->seq % 255) + 1);
  return f->seq;
}

static void wf_put_be16(uint8_t *p, uint16_t v) {
  p[0] = (uint8_t)(v >> 8);
  p[1] = (uint8_t)(v & 0xFF);
}

static double wf_round(double x) { return x < 0 ? -((long)(-x + 0.5)) : (long)(x + 0.5); }

void wf_frame(wf_framer_t *f, const uint8_t *payload, size_t total,
              wf_emit_fn emit, void *ctx) {
  const uint8_t seq = wf_next_seq(f);
  /* V1 transport framing (verified against Surplife Android logcat):
   *   unfrag:  01 SEQ 80 00  TOT_HI TOT_LO  (TOT+1)_HI (TOT+1)_LO  0A <payload>
   *   frag 0:  41 SEQ 00 00  TOT_HI TOT_LO  (CHK+1)_HI (CHK+1)_LO  0A <chunk>
   *   frag k:  41 SEQ CTL_HI CTL_LO         CHK_HI CHK_LO             <chunk>
   */
  size_t first_max = f->mtu > 9 ? (size_t)(f->mtu - 9) : 55;
  size_t cont_max  = f->mtu > 6 ? (size_t)(f->mtu - 6) : 58;
  if (first_max > 499) first_max = 499;
  if (cont_max  > 500) cont_max  = 500;
  uint8_t buf[WF_MTU_MAX]; /* one assembled BLE write per emit() */

  if (total <= first_max) {
    uint8_t *p = buf;
    p[0] = 0x01;
    p[1] = seq;
    p[2] = 0x80;
    p[3] = 0x00;
    wf_put_be16(p + 4, (uint16_t)total);
    wf_put_be16(p + 6, (uint16_t)(total + 1));
    p[8] = WF_CMD_MARKER;
    memcpy(p + 9, payload, total);
    emit(buf, 9 + total, ctx);
    return;
  }

  size_t chunk = first_max;
  uint8_t *p = buf;
  p[0] = 0x41;
  p[1] = seq;
  p[2] = 0x00;
  p[3] = 0x00;
  wf_put_be16(p + 4, (uint16_t)total);
  wf_put_be16(p + 6, (uint16_t)(chunk + 1));
  p[8] = WF_CMD_MARKER;
  memcpy(p + 9, payload, chunk);
  emit(buf, 9 + chunk, ctx);

  size_t pos = chunk;
  uint16_t k = 1;
  while (pos < total) {
    size_t take = total - pos;
    if (take > cont_max) take = cont_max;
    const bool last = (pos + take) >= total;
    const uint16_t ctl = (uint16_t)(k | (last ? 0x8000 : 0));
    uint8_t *q = buf;
    q[0] = 0x41;
    q[1] = seq;
    wf_put_be16(q + 2, ctl);
    wf_put_be16(q + 4, (uint16_t)take);
    memcpy(q + 6, payload + pos, take);
    emit(buf, 6 + take, ctx);
    pos += take;
    k++;
  }
}

size_t wf_cmd_power(bool on, uint8_t out[4]) {
  out[0] = 0x71;
  out[1] = on ? 0x23 : 0x24;
  out[2] = 0x0F;
  out[3] = (uint8_t)wf_checksum(out, 3);
  return 4;
}

size_t wf_cmd_solid(uint16_t pixel16, uint8_t out[4]) {
  /* e2 0b: hue byte = degrees * 255/360; brightness 0x00..0xFF (gist scale) */
  int hue = (pixel16 >> 9) & 0x7F;
  int val = pixel16 & 0x1F;
  out[0] = 0xE2;
  out[1] = 0x0B;
  out[2] = (uint8_t)wf_round(hue * 3 * 255.0 / 360.0);
  out[3] = (uint8_t)wf_round(val * 255.0 / 31.0);
  return 4;
}

static uint8_t wf_clamp(int v) {
  if (v < 0) v = 0;
  if (v > 100) v = 100;
  return (uint8_t)v;
}

size_t wf_cmd_effect(int id, int speed, int brightness, uint8_t out[6]) {
  out[0] = 0xE0;
  out[1] = 0x02;
  out[2] = 0x00;
  out[3] = (uint8_t)(id & 0xFF);
  out[4] = wf_clamp(speed);
  out[5] = wf_clamp(brightness);
  return 6;
}

size_t wf_cmd_play(int speed, int brightness, uint8_t out[7]) {
  out[0] = 0xE2;
  out[1] = 0x09;
  out[2] = 0x01;
  out[3] = wf_clamp(speed);
  out[4] = wf_clamp(brightness);
  out[5] = 0x00;
  return 6;
}

size_t wf_cmd_paint(int hue, int brightness, const uint8_t *mask,
                    size_t masklen, uint8_t *out) {
  /* e2 0c: hue/brightness 0x00 erase; mask 1 bit per LED, MSB-first */
  out[0] = 0xE2;
  out[1] = 0x0C;
  out[2] = 0x90;
  out[3] = (uint8_t)(hue & 0xFF);
  out[4] = (uint8_t)(brightness & 0xFF);
  memcpy(out + 5, mask, masklen);
  return 5 + (size_t)masklen;
}

size_t wf_cmd_time(const struct tm *lt, uint8_t out[13]) {
  /* C tm_wday: Sun=0 == device Sun=0; tm_mon is 0-based, device wants 1-based */
  out[0] = 0x10;
  out[1] = 0x14;
  out[2] = (uint8_t)(lt->tm_year % 100);
  out[3] = (uint8_t)(lt->tm_mon + 1);
  out[4] = (uint8_t)lt->tm_mday;
  out[5] = (uint8_t)lt->tm_hour;
  out[6] = (uint8_t)lt->tm_min;
  out[7] = (uint8_t)lt->tm_sec;
  out[8] = (uint8_t)(lt->tm_wday % 7);
  out[9] = 0x00;
  out[10] = 0x0F;
  out[11] = (uint8_t)wf_checksum(out, 11);
  return 12;
}

size_t wf_cmd_query(uint8_t out[5]) {
  memcpy(out, WF_QUERY_PAYLOAD, 5);
  return 5;
}

bool wf_parse_notification(const uint8_t *data, size_t len, wf_notification_t *out) {
  memset(out, 0, sizeof(*out));
  if (len >= 3 && (data[0] == 0xEA || data[0] == 0xE2)) {
    out->payload = data;
    out->len = len;
    return true;
  }
  if (len < 8 || (data[0] != 0 && data[0] != 1 && data[0] != 4 && data[0] != 5) ||
      data[2] != 0x80 || data[3] != 0) return false;
  bool v1 = (data[0] & 1) != 0;
  size_t off = v1 ? 9 : 8;
  if (len < off) return false;
  size_t total = ((size_t)data[4] << 8) | data[5];
  size_t chunk = v1 ? ((size_t)data[6] << 8) | data[7] : data[6];
  if (total != len - off || chunk != total + 1) return false;
  out->ctrl = data[0];
  out->seq = data[1];
  out->marker = data[off - 1];
  out->payload = data + off;
  out->len = total;
  return true;
}

bool wf_parse_upload_ack(const wf_notification_t *n, wf_upload_ack_t *out) {
  if (n->marker != 0 && n->marker != 0x15 && n->marker != 0x16) return false;
  if (n->len != 3 || n->payload[0] != 0xE2) return false;
  uint8_t step = n->payload[1];
  if (step != 7) return false;
  out->step = step;
  out->index = n->payload[2];
  return true;
}

bool wf_start_playback(uint8_t targets, wf_slot_action_fn start,
                       wf_slot_action_fn confirm, void *ctx) {
  if (!targets || (targets & ~3u)) return false;
  for (int slot = 0; slot < 2; slot++)
    if ((targets & (1u << slot)) && !start(slot, ctx)) return false;
  bool ok = true;
  for (int slot = 0; slot < 2; slot++)
    if ((targets & (1u << slot)) && !confirm(slot, ctx)) ok = false;
  return ok;
}