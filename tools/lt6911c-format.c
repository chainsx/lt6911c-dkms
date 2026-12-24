// SPDX-License-Identifier: GPL-2.0
/* RKCIF can report the requested fourcc even when the memory byte order
 * did not change. Capture UYVY and convert explicitly for this receiver. */
#include <linux/videodev2.h>
#include <libyuv/convert.h>
#include <libyuv/convert_argb.h>
#include <libyuv/planar_functions.h>
#ifdef _OPENMP
#include <omp.h>
#endif
#include <stdlib.h>
#include <string.h>
#include "lt6911c-format.h"

#define RGB_ROWS 4
#define RGB_WORKERS 3

static const struct {
	const char *name;
	uint32_t code;
	unsigned int bits;
} formats[] = {
	{"UYVY", V4L2_PIX_FMT_UYVY, 16},
	{"YUYV", V4L2_PIX_FMT_YUYV, 16},
	{"VYUY", V4L2_PIX_FMT_VYUY, 16},
	{"YVYU", V4L2_PIX_FMT_YVYU, 16},
	{"NV16", V4L2_PIX_FMT_NV16, 16},
	{"NV61", V4L2_PIX_FMT_NV61, 16},
	{"NV12", V4L2_PIX_FMT_NV12, 12},
	{"NV21", V4L2_PIX_FMT_NV21, 12},
	{"I422", V4L2_PIX_FMT_YUV422P, 16},
	{"I420", V4L2_PIX_FMT_YUV420, 12},
	{"YV12", V4L2_PIX_FMT_YVU420, 12},
	{"GRAY", V4L2_PIX_FMT_GREY, 8},
	{"RGB24", V4L2_PIX_FMT_RGB24, 24},
	{"BGR24", V4L2_PIX_FMT_BGR24, 24},
};

void lt_output_free(struct lt_output *out)
{
	free(out->scratch);
	free(out->data);
	*out = (struct lt_output){0};
}

int lt_output_init(struct lt_output *out, const char *name, unsigned int w,
		   unsigned int h, const char *matrix)
{
	size_t n = (size_t)w * h;
	size_t scratch = 0;

	if (!w || !h || (w & 1) || w > 4096 || h > 2160)
		return -1;
	*out = (struct lt_output){.w = w, .h = h};
	/* libyuv's RGB24 conversion stores BGR. Swapping the chroma planes
	 * with the matching mirrored YVU matrix stores RGB without a copy. */
	int rgb = !strcmp(name, "RGB24");
	if (!strcmp(matrix, "601-full"))
		out->matrix = rgb ? &kYvuJPEGConstants : &kYuvJPEGConstants;
	else if (!strcmp(matrix, "601-limited"))
		out->matrix = rgb ? &kYvuI601Constants : &kYuvI601Constants;
	else if (!strcmp(matrix, "709-full"))
		out->matrix = rgb ? &kYvuF709Constants : &kYuvF709Constants;
	else if (!strcmp(matrix, "709-limited"))
		out->matrix = rgb ? &kYvuH709Constants : &kYuvH709Constants;
	else
		return -1;
	for (size_t i = 0; i < sizeof(formats)/sizeof(formats[0]); i++) {
		if (strcmp(name, formats[i].name))
			continue;
		if (formats[i].bits == 12 && (h & 1))
			return -1;
		out->fourcc = formats[i].code;
		out->length = n * formats[i].bits / 8;
		break;
	}
	switch (out->fourcc) {
	case 0:
		return -1;
	case V4L2_PIX_FMT_UYVY:
		return 0;
	case V4L2_PIX_FMT_NV16:
	case V4L2_PIX_FMT_NV61:
		scratch = n;
		break;
	case V4L2_PIX_FMT_RGB24:
	case V4L2_PIX_FMT_BGR24:
		scratch = 2*w*RGB_ROWS*RGB_WORKERS;
		break;
	}
	out->data = malloc(out->length);
	if (scratch)
		out->scratch = malloc(scratch);
	if (!out->data || (scratch && !out->scratch)) {
		lt_output_free(out);
		return -1;
	}
	return 0;
}

/* One SIMD shuffle element corresponds to one two-pixel UYVY group. */
#define ORDER(a,b,c,d) {a,b,c,d, a+4,b+4,c+4,d+4, a+8,b+8,c+8,d+8, a+12,b+12,c+12,d+12}
static const uint8_t yuyv[16] = ORDER(1,0,3,2);
static const uint8_t vyuy[16] = ORDER(2,1,0,3);
static const uint8_t yvyu[16] = ORDER(1,2,3,0);

static int convert_rgb(const struct lt_output *out, const uint8_t *src)
{
	int w = out->w, h = out->h, failed = 0;
	int pixels = RGB_ROWS*w;
	int mirror = out->fourcc == V4L2_PIX_FMT_RGB24;

	/* Keep intermediate planes in a small per-thread tile. Avoid a
	 * full-frame ARGB allocation and a second packing pass. */
#ifdef _OPENMP
	#pragma omp parallel for num_threads(RGB_WORKERS) if(h >= 240) schedule(static) reduction(|:failed)
#endif
	for (int row = 0; row < h; row += RGB_ROWS) {
		int rows = h-row < RGB_ROWS ? h-row : RGB_ROWS;
		uint8_t *y = out->scratch;
#ifdef _OPENMP
		y += omp_get_thread_num()*2*pixels;
#endif
		uint8_t *u = y + pixels, *v = u + pixels/2;

		failed |= UYVYToI422(src+2*row*w, 2*w, y, w, u, w/2, v, w/2, w, rows) ||
			  I422ToRGB24Matrix(y, w, mirror ? v : u, w/2, mirror ? u : v, w/2,
					    out->data+3*row*w, 3*w, out->matrix, w, rows);
	}
	return failed;
}

const uint8_t *lt_convert(struct lt_output *out, const uint8_t *src)
{
	int w = out->w, h = out->h, n = w*h;
	uint8_t *dst = out->data, *s = out->scratch;
	uint32_t fmt = out->fourcc;
	int rc;

	switch (fmt) {
	case V4L2_PIX_FMT_UYVY:
		return src;
	case V4L2_PIX_FMT_YUYV:
	case V4L2_PIX_FMT_VYUY:
	case V4L2_PIX_FMT_YVYU:
		rc = ARGBShuffle(src, 2*w, dst, 2*w, fmt == V4L2_PIX_FMT_YUYV ?
				 yuyv : fmt == V4L2_PIX_FMT_VYUY ? vyuy : yvyu, w/2, h);
		break;
	case V4L2_PIX_FMT_GREY:
		rc = UYVYToY(src, 2*w, dst, w, w, h);
		break;
	case V4L2_PIX_FMT_NV12:
	case V4L2_PIX_FMT_NV21:
		rc = UYVYToNV12(src, 2*w, dst, w, dst+n, w, w, h);
		if (!rc && fmt == V4L2_PIX_FMT_NV21)
			SwapUVPlane(dst+n, w, dst+n, w, w/2, h/2);
		break;
	case V4L2_PIX_FMT_NV16:
	case V4L2_PIX_FMT_NV61:
		rc = UYVYToI422(src, 2*w, dst, w, s, w/2, s+n/2, w/2, w, h);
		if (!rc) {
			int u = fmt == V4L2_PIX_FMT_NV61 ? n/2 : 0;
			MergeUVPlane(s+u, w/2, s+(n/2-u), w/2, dst+n, w, w/2, h);
		}
		break;
	case V4L2_PIX_FMT_YUV422P:
		rc = UYVYToI422(src, 2*w, dst, w, dst+n, w/2, dst+n+n/2, w/2, w, h);
		break;
	case V4L2_PIX_FMT_YUV420:
	case V4L2_PIX_FMT_YVU420: {
		int u = fmt == V4L2_PIX_FMT_YVU420 ? n/4 : 0;
		rc = UYVYToI420(src, 2*w, dst, w, dst+n+u, w/2, dst+n+(n/4-u), w/2, w, h);
		break;
	}
	case V4L2_PIX_FMT_RGB24:
	case V4L2_PIX_FMT_BGR24:
		rc = convert_rgb(out, src);
		break;
	default:
		return NULL;
	}
	return rc ? NULL : dst;
}
