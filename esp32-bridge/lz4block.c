#include "lz4block.h"
#include <string.h>

#define LZ4_MIN_MATCH 4
#define LZ4_HSIZE 2048 /* frames are <= 800 bytes; table never fills */

typedef struct {
  uint32_t keys[LZ4_HSIZE];
  int32_t pos[LZ4_HSIZE]; /* -1 = empty */
} lz4_table_t;

static inline uint32_t lz4_key4(const uint8_t *src, size_t i) {
  return (uint32_t)src[i] | ((uint32_t)src[i + 1] << 8) |
         ((uint32_t)src[i + 2] << 16) | ((uint32_t)src[i + 3] << 24);
}

static inline uint32_t lz4_hash(uint32_t key) {
  return (key * 2654435761u) >> (32 - 11);
}

/* Append the LZ4 length extension: (n/255) 0xFF bytes then n%255. */
static int lz4_put_len(uint8_t *out, size_t *o, size_t cap, size_t n) {
  size_t ff = n / 255;
  if (*o + ff + 1 > cap) return 0;
  memset(out + *o, 0xFF, ff);
  *o += ff;
  out[(*o)++] = (uint8_t)(n % 255);
  return 1;
}

static int lz4_put_literals(uint8_t *out, size_t *o, size_t cap,
                            const uint8_t *src, size_t start, size_t end) {
  size_t lit = end - start;
  /* the final sequence carries literals only and MUST be present even when
   * empty: the official decoder reads a token at block end, so a block
   * ending on a match is corrupt */
  size_t need = 1 + lit;
  if (lit >= 15) need += (lit - 15) / 255 + 1;
  if (*o + need > cap) return 0;
  out[(*o)++] = (uint8_t)((lit > 15 ? 15 : lit) << 4);
  if (lit >= 15 && !lz4_put_len(out, o, cap, lit - 15)) return 0;
  memcpy(out + *o, src + start, lit);
  *o += lit;
  return 1;
}

size_t lz4_block_compress(const uint8_t *src, size_t n,
                          uint8_t *out, size_t out_cap) {
  size_t o = 0;
  if (n < 12) {
    return lz4_put_literals(out, &o, out_cap, src, 0, n) ? o : 0;
  }

  /* Compression runs serially on the loop task. Keep its workspace off the
   * small ESP32 task stack. */
  static lz4_table_t tbl;
  memset(tbl.pos, -1, sizeof(tbl.pos));

  size_t anchor = 0;
  size_t i = 0;
  const size_t limit = n - 12; /* matches must leave >= MIN_MATCH+1 behind */

  while (i < limit) {
    const uint32_t key = lz4_key4(src, i);
    uint32_t j = lz4_hash(key);
    int32_t cand = -1;
    while (tbl.pos[j] >= 0 && tbl.keys[j] != key) j = (j + 1) & (LZ4_HSIZE - 1);
    if (tbl.pos[j] < 0) {              /* empty slot: key not present */
      tbl.keys[j] = key;
      tbl.pos[j] = (int32_t)i;
    } else {
      cand = tbl.pos[j];
      tbl.pos[j] = (int32_t)i;         /* dict semantics: latest wins */
    }

    if (cand >= 0 && (size_t)(i - (size_t)cand) <= 0xFFFF) {
      size_t ml = LZ4_MIN_MATCH;
      while (i + ml < n - 5 && src[(size_t)cand + ml] == src[i + ml]) ml++;

      const size_t lit = i - anchor;
      const size_t mlen = ml - LZ4_MIN_MATCH; /* encoded matchlen */
      size_t need = 1 + lit + 2;
      if (lit >= 15) need += (lit - 15) / 255 + 1;
      if (mlen >= 15) need += (mlen - 15) / 255 + 1;
      if (o + need > out_cap) return 0;
      out[o++] = (uint8_t)(((lit > 15 ? 15 : lit) << 4) |
                           (mlen >= 15 ? 15 : mlen));
      if (lit >= 15) {
        if (!lz4_put_len(out, &o, out_cap, lit - 15)) return 0;
      }
      memcpy(out + o, src + anchor, lit);
      o += lit;
      out[o++] = (uint8_t)((i - (size_t)cand) & 0xFF);       /* offset LE */
      out[o++] = (uint8_t)(((i - (size_t)cand) >> 8) & 0xFF);
      if (mlen >= 15) {
        if (!lz4_put_len(out, &o, out_cap, mlen - 15)) return 0;
      }
      i += ml;
      anchor = i;
    } else {
      i++;
    }
  }

  if (!lz4_put_literals(out, &o, out_cap, src, anchor, n)) return 0;
  return o;
}

size_t lz4_block_decompress(const uint8_t *src, size_t n, uint8_t *out, size_t out_cap) {
  size_t i = 0, o = 0;
  while (i < n) {
    uint8_t token = src[i++];
    size_t literals = token >> 4;
    if (literals == 15) {
      uint8_t extra;
      do {
        if (i == n || literals > out_cap) return 0;
        extra = src[i++];
        if (extra > out_cap - literals) return 0;
        literals += extra;
      } while (extra == 255);
    }
    if (literals > n - i || literals > out_cap - o) return 0;
    memcpy(out + o, src + i, literals);
    i += literals;
    o += literals;
    if (i == n) return o;
    if (n - i < 2) return 0;
    size_t offset = src[i] | ((size_t)src[i + 1] << 8);
    i += 2;
    if (!offset || offset > o) return 0;
    size_t match = (token & 15) + 4;
    if ((token & 15) == 15) {
      uint8_t extra;
      do {
        if (i == n || match > out_cap) return 0;
        extra = src[i++];
        if (extra > out_cap - match) return 0;
        match += extra;
      } while (extra == 255);
    }
    if (match > out_cap - o) return 0;
    for (size_t k = 0; k < match; k++) out[o + k] = out[o + k - offset];
    o += match;
  }
  return 0;
}