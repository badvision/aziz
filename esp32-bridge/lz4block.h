/* LZ4 block compressor — C port of curtainlib/lz4block.py (the vendor's
 * greedy 4-gram-hash encoder). Parity enforced by test_parity.c. */
#ifndef LZ4BLOCK_H
#define LZ4BLOCK_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Compress src (n bytes) into out. Returns compressed length, or 0 if
 * out_cap is too small. Caller should give at least 2*n + 64 bytes. */
size_t lz4_block_compress(const uint8_t *src, size_t n,
                          uint8_t *out, size_t out_cap);

/* Decode a raw LZ4 block into the bounded destination; returns 0 if invalid. */
size_t lz4_block_decompress(const uint8_t *src, size_t n, uint8_t *out, size_t out_cap);

#ifdef __cplusplus
}
#endif

#endif /* LZ4BLOCK_H */