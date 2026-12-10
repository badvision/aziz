/* Wire layer for IOTBT curtains — C port of curtainlib/protocol.py.
 * Parity with the Python implementation is enforced by test_parity.c. */
#ifndef WIRE_H
#define WIRE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <time.h>

#define WF_MTU_DEFAULT 185
#define WF_MTU_MAX 512
#define WF_CMD_MARKER 0x0A
#define WF_QUERY_PAYLOAD "\xea\x81\x8a\x8b\x59"

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
  uint16_t mtu;
  uint8_t seq;
} wf_framer_t;

/* One BLE write emitted by wf_frame. */
typedef void (*wf_emit_fn)(const uint8_t *data, size_t len, void *ctx);

typedef struct {
  uint8_t ctrl, seq, marker;
  const uint8_t *payload;
  size_t len;
} wf_notification_t;

typedef struct {
  uint8_t step;
  uint16_t index;
} wf_upload_ack_t;

/* Decode complete V0/V1 envelopes, or a bare EA/E2 response, without copying. */
bool wf_parse_notification(const uint8_t *data, size_t len, wf_notification_t *out);
bool wf_parse_upload_ack(const wf_notification_t *n, wf_upload_ack_t *out);

typedef bool (*wf_slot_action_fn)(int slot, void *ctx);
/* Dispatch every start before waiting for any playback confirmation. */
bool wf_start_playback(uint8_t targets, wf_slot_action_fn start,
                       wf_slot_action_fn confirm, void *ctx);

void wf_framer_init(wf_framer_t *f, uint16_t mtu);

/* Turn one command payload into MTU-sized BLE writes (marker included). */
void wf_frame(wf_framer_t *f, const uint8_t *payload, size_t len,
              wf_emit_fn emit, void *ctx);

size_t wf_checksum(const uint8_t *data, size_t len);

/* Command payload builders (no envelope marker). Return bytes written. */
size_t wf_cmd_power(bool on, uint8_t out[4]);
size_t wf_cmd_solid(uint16_t pixel16, uint8_t out[4]);
size_t wf_cmd_effect(int id, int speed, int brightness, uint8_t out[6]);
size_t wf_cmd_play(int speed, int brightness, uint8_t out[7]);
size_t wf_cmd_paint(int hue, int brightness, const uint8_t *mask,
                    size_t masklen, uint8_t *out);
size_t wf_cmd_time(const struct tm *lt, uint8_t out[13]);
size_t wf_cmd_query(uint8_t out[5]);

#ifdef __cplusplus
}
#endif

#endif /* WIRE_H */