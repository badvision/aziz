/* Host parity test: replays Python-generated vectors (parity_expected.h)
 * against the C wire/lz4 port.  Build & run:
 *   cc -O2 -Wall -Wextra -o /tmp/parity test_parity.c wire.c lz4block.c && /tmp/parity
 */
#include <stdio.h>
#include <string.h>
#include <time.h>

#include "lz4block.h"
#include "parity_expected.h"
#include "protocol_c.h"

static int g_fail = 0;

static void bad(const char *what) {
  printf("FAIL %s\n", what);
  g_fail++;
}

/* ---- framer: collect emitted writes into one blob ---- */
typedef struct {
  uint8_t buf[65536];
  size_t off;
  size_t lens[64];
  size_t nl;
} col_t;

static void emit(const uint8_t *d, size_t l, void *ctx) {
  col_t *c = ctx;
  if (c->off + l > sizeof(c->buf) || c->nl >= 64) {
    bad("collector overflow");
    return;
  }
  memcpy(c->buf + c->off, d, l);
  c->off += l;
  c->lens[c->nl++] = l;
}

static void run_framer_case(int mtu, int pi,
                            const uint8_t *payload, size_t plen,
                            const uint8_t *blob, size_t bloblen,
                            const size_t *lens, size_t nl) {
  col_t c;
  wf_framer_t f;
  char name[64];
  snprintf(name, sizeof name, "framer mtu=%d payload=%d", mtu, pi);
  wf_framer_init(&f, mtu);
  c.off = 0;
  c.nl = 0;
  wf_frame(&f, payload, plen, emit, &c);
  if (c.nl != nl) { bad(name); return; }
  for (size_t i = 0; i < nl; i++)
    if (c.lens[i] != lens[i]) { bad(name); return; }
  if (c.off != bloblen || memcmp(c.buf, blob, bloblen) != 0) bad(name);
}

static void test_framer(void) {
  for (int i = 0; i < fr_n_cases; i++) {
    const int mtu = fr_cases[i].mtu, pi = fr_cases[i].pi;
    switch (mtu * 10 + pi) {
      case 1850 + 0: run_framer_case(mtu, pi, fr_p_185_0, fr_p_185_0_len,
                                     fr_blob_185_0, fr_blob_185_0_len,
                                     fr_lens_185_0, fr_lens_185_0_n); break;
      case 1850 + 1: run_framer_case(mtu, pi, fr_p_185_1, fr_p_185_1_len,
                                     fr_blob_185_1, fr_blob_185_1_len,
                                     fr_lens_185_1, fr_lens_185_1_n); break;
      case 1850 + 2: run_framer_case(mtu, pi, fr_p_185_2, fr_p_185_2_len,
                                     fr_blob_185_2, fr_blob_185_2_len,
                                     fr_lens_185_2, fr_lens_185_2_n); break;
      case 1850 + 3: run_framer_case(mtu, pi, fr_p_185_3, fr_p_185_3_len,
                                     fr_blob_185_3, fr_blob_185_3_len,
                                     fr_lens_185_3, fr_lens_185_3_n); break;
      case 5120 + 0: run_framer_case(mtu, pi, fr_p_512_0, fr_p_512_0_len,
                                     fr_blob_512_0, fr_blob_512_0_len,
                                     fr_lens_512_0, fr_lens_512_0_n); break;
      case 5120 + 1: run_framer_case(mtu, pi, fr_p_512_1, fr_p_512_1_len,
                                     fr_blob_512_1, fr_blob_512_1_len,
                                     fr_lens_512_1, fr_lens_512_1_n); break;
      case 5120 + 2: run_framer_case(mtu, pi, fr_p_512_2, fr_p_512_2_len,
                                     fr_blob_512_2, fr_blob_512_2_len,
                                     fr_lens_512_2, fr_lens_512_2_n); break;
      case 5120 + 3: run_framer_case(mtu, pi, fr_p_512_3, fr_p_512_3_len,
                                     fr_blob_512_3, fr_blob_512_3_len,
                                     fr_lens_512_3, fr_lens_512_3_n); break;
      default: bad("unknown framer case"); return;
    }
  }
}

static void test_lz4(void) {
  for (int i = 0; i < lz_n; i++) {
    uint8_t out[2 * 1024 + 64];
    char name[64];
    size_t r = lz4_block_compress(lz_vecs[i].src, lz_vecs[i].slen, out, sizeof(out));
    snprintf(name, sizeof name, "lz4 vec %d (src %zu -> %zu, expected %zu)",
             i, lz_vecs[i].slen, r, lz_vecs[i].clen);
    if (r != lz_vecs[i].clen) { bad(name); continue; }
    if (memcmp(out, lz_vecs[i].comp, r) != 0) bad(name);
    uint8_t raw[1024];
    size_t decoded = lz4_block_decompress(out, r, raw, sizeof raw);
    if (decoded != lz_vecs[i].slen || memcmp(raw, lz_vecs[i].src, decoded))
      bad("staged LZ4 frame does not restore byte-exact raw pixels");
    if (lz_vecs[i].slen && lz4_block_decompress(out, r, raw, lz_vecs[i].slen - 1) != 0)
      bad("decompressor exceeded destination bound");
  }
  for (size_t n = 0; n <= 12; n++) {
    uint8_t src[12], out[16];
    for (size_t i = 0; i < n; i++) src[i] = (uint8_t)i;
    size_t length = lz4_block_compress(src, n, out, sizeof out);
    if (length != n + 1 || out[0] != (uint8_t)(n << 4) || memcmp(out + 1, src, n))
      bad("small literal block including 8..11 byte boundary");
  }
  const uint8_t bad_blocks[][5] = {
    {0x10,'A',0,0,0}, {0x10,'A',2,0,0}, {0xF0,255,255,255,255}
  };
  uint8_t raw[800];
  for (size_t i = 0; i < sizeof(bad_blocks) / sizeof(bad_blocks[0]); i++)
    if (lz4_block_decompress(bad_blocks[i], 5, raw, sizeof raw)) bad("invalid LZ4 block accepted");
}

static void test_cmds(void) {
  if (cmd_n != 9) { bad("cmd vector count"); return; }
  static uint8_t bufs[9][32];
  size_t got[9];
  struct tm t;
  memset(&t, 0, sizeof t);
  t.tm_year = cmd_time_year;
  t.tm_mon = cmd_time_mon;
  t.tm_mday = cmd_time_mday;
  t.tm_hour = cmd_time_hour;
  t.tm_min = cmd_time_min;
  t.tm_sec = cmd_time_sec;
  t.tm_wday = cmd_time_wday;

  got[0] = wf_cmd_power(true, bufs[0]);
  got[1] = wf_cmd_power(false, bufs[1]);
  got[2] = wf_cmd_solid(cmd_solid_in, bufs[2]);
  got[3] = wf_cmd_effect(cmd_effect_id, cmd_effect_speed, cmd_effect_bright, bufs[3]);
  got[4] = wf_cmd_effect(cmd_effect_clamp_id, cmd_effect_clamp_speed,
                         cmd_effect_clamp_bright, bufs[4]);
  got[5] = wf_cmd_play(cmd_play_speed, cmd_play_bright, bufs[5]);
  got[6] = wf_cmd_paint(cmd_paint_hue, cmd_paint_bright, cmd_paint_mask,
                        cmd_paint_masklen, bufs[6]);
  got[7] = wf_cmd_time(&t, bufs[7]);
  got[8] = wf_cmd_query(bufs[8]);

  for (int i = 0; i < cmd_n; i++) {
    char name[64];
    snprintf(name, sizeof name, "cmd vec %d (got %zu, expected %zu)",
             i, got[i], cmd_vecs[i].len);
    if (got[i] != cmd_vecs[i].len) { bad(name); continue; }
    if (memcmp(bufs[i], cmd_vecs[i].data, got[i]) != 0) bad(name);
  }
}

static void test_notifications(void) {
  wf_notification_t n;
  wf_upload_ack_t ack;
  const uint8_t v1[] = {0x05,0xEA,0x80,0,0,3,0,4,0x15,0xE2,7,3};
  const uint8_t v0[] = {0x04,0x10,0x80,0,0,3,4,0x15,0xE2,7,128};
  const uint8_t invalid_reply[] = {0xE2,8,128,1};
  if (!wf_parse_notification(v1, sizeof v1, &n) || n.seq != 0xEA || n.marker != 0x15 ||
      n.len != 3 || !wf_parse_upload_ack(&n, &ack) || ack.step != 7 || ack.index != 3)
    bad("V1 begin acknowledgement preserves count");
  if (!wf_parse_notification(v0, sizeof v0, &n) || n.seq != 0x10 ||
      !wf_parse_upload_ack(&n, &ack) || ack.step != 7 || ack.index != 128)
    bad("V0 begin count acknowledgement");
  if (!wf_parse_notification(invalid_reply, sizeof invalid_reply, &n) || wf_parse_upload_ack(&n, &ack))
    bad("extended or malformed frame acknowledgement accepted");
  for (size_t length = 0; length < sizeof v1; length++)
    if (wf_parse_notification(v1, length, &n)) bad("truncated envelope exposed payload");
  uint8_t invalid[sizeof v1];
  memcpy(invalid, v1, sizeof invalid);
  invalid[7]++;
  if (wf_parse_notification(invalid, sizeof invalid, &n)) bad("wrong chunk length accepted");
  memcpy(invalid, v1, sizeof invalid);
  invalid[0] = 0x45;
  if (wf_parse_notification(invalid, sizeof invalid, &n)) bad("unassembled fragment accepted");
  memcpy(invalid, v1, sizeof invalid);
  invalid[8] = 0x0A;
  if (!wf_parse_notification(invalid, sizeof invalid, &n) || wf_parse_upload_ack(&n, &ack))
    bad("command echo mistaken for device ACK");
  const uint8_t state[] = {0xEA,0x81,0xE2,8,1};
  if (!wf_parse_notification(state, sizeof state, &n) || wf_parse_upload_ack(&n, &ack))
    bad("state contents mistaken for upload ACK");
  const uint8_t short_index[] = {0xE2,8};
  if (wf_parse_notification(short_index, sizeof short_index, &n))
    bad("truncated indexed ACK accepted");
}

typedef struct { char order[8]; int n, fail_start, fail_confirm; } start_test_t;
static bool record_start(int slot, void *ctx) {
  start_test_t *t = ctx;
  t->order[t->n++] = (char)('a' + slot);
  return slot != t->fail_start;
}
static bool record_confirm(int slot, void *ctx) {
  start_test_t *t = ctx;
  t->order[t->n++] = (char)('A' + slot);
  return slot != t->fail_confirm;
}
static void test_start_barrier(void) {
  start_test_t t = {{0}, 0, -1, -1};
  if (!wf_start_playback(3, record_start, record_confirm, &t) || strcmp(t.order, "abAB"))
    bad("both starts must precede either confirmation");
  t = (start_test_t){{0}, 0, -1, -1};
  if (!wf_start_playback(2, record_start, record_confirm, &t) || strcmp(t.order, "bB"))
    bad("single right curtain starts and confirms once");
  t = (start_test_t){{0}, 0, 1, -1};
  if (wf_start_playback(3, record_start, record_confirm, &t) || strcmp(t.order, "ab"))
    bad("failed second start cannot enter confirmation or report success");
  t = (start_test_t){{0}, 0, -1, 0};
  if (wf_start_playback(3, record_start, record_confirm, &t) || strcmp(t.order, "abAB"))
    bad("confirmation failure remains failure after both starts");
}

int main(void) {
  test_framer();
  test_lz4();
  test_cmds();
  test_notifications();
  test_start_barrier();
  if (g_fail) {
    printf("%d PARITY FAILURES\n", g_fail);
    return 1;
  }
  printf("parity: all vectors match\n");
  return 0;
}