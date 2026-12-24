// SPDX-License-Identifier: GPL-2.0
#ifndef LT6911C_FORMAT_H
#define LT6911C_FORMAT_H
#include <stdint.h>
#include <stddef.h>

/* All output planes are contiguous, with no padding at the end of a row. */
struct lt_output {
	unsigned int w, h;
	uint32_t fourcc;
	size_t length;
	uint8_t *data, *scratch;
	const struct YuvConstants *matrix;
};

int lt_output_init(struct lt_output *out, const char *name, unsigned int w,
		   unsigned int h, const char *matrix);
const uint8_t *lt_convert(struct lt_output *out, const uint8_t *src);
void lt_output_free(struct lt_output *out);
#endif
