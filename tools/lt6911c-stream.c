// SPDX-License-Identifier: GPL-2.0
/* V4L2 multiplanar MMAP reader used by lt6911c-capture.py. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <linux/videodev2.h>
#include <libyuv/convert.h>
#include <libyuv/convert_from.h>
#include "lt6911c-format.h"
#include <sysexits.h>
#include <libyuv/planar_functions.h>
#include <libyuv/scale.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#define BUFFERS 8
#define HIGH_RATE_BUFFERS 24
#define HIGH_RATE_PIPE_SIZE (1 << 20)
#define WRITE_IDLE_MS 5000
#define LOOKAHEAD 5
#define MAX_BUFS 32
#define TYPE V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE
static volatile sig_atomic_t stopped;

static int64_t monotonic_us(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (int64_t)ts.tv_sec * 1000000 + ts.tv_nsec / 1000;
}

struct frame {
	unsigned int w, h;
	uint8_t *y, *u, *v;
};

static void stop(int signum)
{
	stopped = signum;
}

static void fail(const char *message)
{
	perror(message);
	exit(EXIT_FAILURE);
}

static int transient_input_error(int error)
{
	return error == EINVAL || error == ENOLINK || error == ENOLCK ||
	       error == EPIPE || error == EAGAIN || error == ERANGE;
}

static uint32_t number(const char *v, uint32_t max)
{
	char *end;
	unsigned long value = strtoul(v, &end, 10);

	if (v == end || *end || value > max) {
		fprintf(stderr, "invalid argument: %s\n", v);
		exit(EXIT_FAILURE);
	}
	return value;
}

static size_t bytes(struct frame f)
{
	return f.w * f.h * 2;
}

static void allocate(struct frame *f)
{
	f->y = malloc(bytes(*f));
	if (!f->y)
		fail("frame allocation");
	f->u = f->y + f->w * f->h;
	f->v = f->u + f->w * f->h / 2;
}

/* Deinterleave before scaling so chroma pairs stay aligned. */
static int scale_band(const uint8_t *src, struct frame in, struct frame out,
		      uint8_t *dst, unsigned int stride)
{
	return UYVYToI422(src, 2 * in.w, in.y, in.w, in.u, in.w/2, in.v, in.w/2,
		       in.w, in.h) ||
	    I422Scale(in.y, in.w, in.u, in.w/2, in.v, in.w/2, in.w, in.h,
		      out.y, out.w, out.u, out.w/2, out.v, out.w/2, out.w, out.h,
		      kFilterBilinear) ||
	    I422ToUYVY(out.y, out.w, out.u, out.w/2, out.v, out.w/2,
		       dst, stride, out.w, out.h);
}

static struct frame band(struct frame f, unsigned int n, unsigned int bands)
{
	size_t offset;

	f.h /= bands;
	offset = n * f.h * f.w;
	f.y += offset;
	f.u += offset / 2;
	f.v += offset / 2;
	return f;
}

static void scale(const uint8_t *src, struct frame in, struct frame out,
		  uint8_t *dst, unsigned int stride)
{
	int bands = 3, failed = 0;

	/* Split only on integral row boundaries in both coordinate systems.
	 * Each band then has the same bilinear sampling phase. */
	while (in.h % bands || out.h % bands)
		bands--;
	#pragma omp parallel for num_threads(bands) if(bands > 1) reduction(|:failed)
	for (int i = 0; i < bands; i++)
		failed |= scale_band(src + i * bytes(in) / bands, band(in, i, bands),
				     band(out, i, bands), dst + i * (out.h / bands) * stride,
				     stride);
	if (failed) {
		fprintf(stderr, "libyuv conversion failed\n");
		exit(EXIT_FAILURE);
	}
}

/* Reconnection only covers input failures. A blocked consumer can leave a
 * partial frame in the pipe, so a write timeout must end the entire stream.
 * Restore the inherited file status flags before returning to the caller. */
static int write_frame(const uint8_t *p, size_t remaining, int flags)
{
	int change = flags >= 0 && !(flags & O_NONBLOCK);
	int error = 0;

	if (change && fcntl(STDOUT_FILENO, F_SETFL, flags | O_NONBLOCK) < 0)
		return -1;
	while (remaining && !stopped) {
		ssize_t n = write(STDOUT_FILENO, p, remaining);

		if (n < 0 && errno == EINTR)
			continue;
		if (n < 0 && errno == EAGAIN && flags >= 0) {
			struct pollfd out = { .fd = STDOUT_FILENO, .events = POLLOUT };
			int ready = poll(&out, 1, WRITE_IDLE_MS);

			if (ready > 0 || (ready < 0 && errno == EINTR))
				continue;
			error = ready ? errno : ETIMEDOUT;
			break;
		}
		if (n <= 0) {
			error = n ? errno : EIO;
			break;
		}
		p += n;
		remaining -= n;
	}
	if (change && fcntl(STDOUT_FILENO, F_SETFL, flags) < 0)
		return -1;
	if (error) {
		errno = error;
		return -1;
	}
	return !remaining;
}

int main(int argc, char **argv)
{
	struct v4l2_format fmt = { .type = TYPE };
	struct v4l2_pix_format_mplane *pix = &fmt.fmt.pix_mp;
	struct v4l2_requestbuffers req = {
		.type = TYPE, .memory = V4L2_MEMORY_MMAP, .count = BUFFERS
	};
	enum v4l2_buf_type type = TYPE;
	struct frame in = {0}, out = {0}, active = {0};
	struct sigaction action = { .sa_handler = stop };
	uint8_t *maps[MAX_BUFS], *dst = NULL, *tight = NULL;
	struct pending_frame {
		struct v4l2_buffer buf;
		struct v4l2_plane plane;
	} pending[LOOKAHEAD] = {0};
	unsigned int stride;
	size_t offset = 0;
	size_t lengths[MAX_BUFS];
	uint32_t keep, period, skip, last_seq = 0, limit;
	uint64_t phase, total = 0, emitted = 0, gaps = 0, irregular = 0;
	int64_t last_ts = 0;
	int fd, ret = EXIT_SUCCESS, output_flags = -1;
	double interval;

	struct lt_output output;
	int watch = 0, low_latency = 0, hold;
	int64_t start_us, stream_us;
	unsigned int drift = 0;

	for (int i = 15; i < argc; i++) {
		if (!strcmp(argv[i], "--watch"))
			watch = 1;
		else if (!strcmp(argv[i], "--low-latency"))
			low_latency = 1;
		else
			return EXIT_FAILURE;
	}
	hold = watch && !low_latency;
	if (argc < 15) {
		fprintf(stderr, "usage: %s DEVICE W H OUT_W OUT_H ACTIVE_W ACTIVE_H KEEP PERIOD COUNT SKIP INPUT_FPS FORMAT MATRIX [--low-latency] [--watch]\n",
			argv[0]);
		return EXIT_FAILURE;
	}
	in.w = number(argv[2], 4096);
	in.h = number(argv[3], 2160);
	out.w = number(argv[4], in.w);
	out.h = number(argv[5], in.h);
	active.w = number(argv[6], out.w);
	active.h = number(argv[7], out.h);
	period = number(argv[9], UINT32_MAX);
	keep = number(argv[8], period);
	limit = number(argv[10], UINT32_MAX);
	skip = number(argv[11], 120);
	interval = strtod(argv[12], NULL);
	if (!keep || !active.w || !active.h ||
	    ((in.w | out.w | active.w) & 1) ||
	    !(interval >= 1 && interval <= 240))
		return EXIT_FAILURE;
	/* Allow about 240 ms beyond the reader and two DMA buffers for
	 * high-rate output, including time to catch up after a short stall.
	 * The 120 Hz modes already use all 32 VB2 slots, so watch mode
	 * shares that queue with the five unconfirmed frames. */
	if (interval >= 80) {
		int capacity = fcntl(STDOUT_FILENO, F_GETPIPE_SZ);

		req.count = interval >= 100 ? MAX_BUFS : HIGH_RATE_BUFFERS;
		/* Reduce wakeups for pipes where the system limit permits it. */
		if (capacity > 0 && capacity < HIGH_RATE_PIPE_SIZE)
			(void)fcntl(STDOUT_FILENO, F_SETPIPE_SZ, HIGH_RATE_PIPE_SIZE);
	}
	/* A 4096x2160 buffer is almost 17 MiB. Leave room for the RKCIF
	 * dummy buffer and other CMA clients on the 256 MiB test setup. */
	if (in.h == 2160)
		req.count = 5;
	if (low_latency)
		req.count = 4;
	if (hold && req.count + LOOKAHEAD <= MAX_BUFS)
		req.count += LOOKAHEAD;
	if (watch) {
		struct stat st;

		if (fstat(STDOUT_FILENO, &st))
			fail("stat output");
		if (S_ISFIFO(st.st_mode) || S_ISSOCK(st.st_mode)) {
			output_flags = fcntl(STDOUT_FILENO, F_GETFL);
			if (output_flags < 0 || signal(SIGPIPE, SIG_IGN) == SIG_ERR)
				fail("prepare output");
		}
	}
	interval = 1000000.0 / interval;
	phase = period - keep;
	if (in.w != active.w || in.h != active.h) {
		unsigned int x = ((out.w - active.w) / 2) & ~1U;
		unsigned int y = (out.h - active.h) / 2;

		allocate(&in);
		allocate(&active);
		dst = malloc(bytes(out));
		if (!dst)
			fail("UYVY output");
		/* Fill the borders only once. Every subsequent frame writes
		 * straight into the active rectangle on a chroma pair boundary. */
		if (out.w != active.w || out.h != active.h) {
			uint8_t black = strstr(argv[14], "-limited") ? 16 : 0;

			for (size_t i = 0; i < bytes(out); i += 2) {
				dst[i] = 128;
				dst[i + 1] = black;
			}
			offset = (y * out.w + x) * 2;
		}
	}
	if (lt_output_init(&output, argv[13], out.w, out.h, argv[14])) {
		fprintf(stderr, "unsupported output or allocation failed\n");
		return EXIT_FAILURE;
	}
	fd = open(argv[1], O_RDWR | O_NONBLOCK | O_CLOEXEC);
	if (fd < 0)
		fail("open capture");
	pix->width = in.w;
	pix->height = in.h;
	pix->pixelformat = V4L2_PIX_FMT_UYVY;
	pix->field = V4L2_FIELD_NONE;
	if (ioctl(fd, VIDIOC_S_FMT, &fmt) < 0) {
		if (watch && transient_input_error(errno))
			return EX_TEMPFAIL;
		fail("VIDIOC_S_FMT");
	}
	if (pix->width != in.w || pix->height != in.h || pix->num_planes != 1 ||
	    pix->pixelformat != V4L2_PIX_FMT_UYVY || pix->plane_fmt[0].sizeimage < bytes(in)) {
		fprintf(stderr, "unexpected negotiated format, check HDMI input\n");
		return EX_TEMPFAIL;
	}
	/* RK3566 rounds each packed line to 8 bytes and reports half the
	 * actual stride in bytesperline. Check sizeimage before removing padding. */
	stride = (in.w * 2 + 7) & ~7U;
	if (stride * in.h != pix->plane_fmt[0].sizeimage) {
		fprintf(stderr, "unexpected RKCIF stride\n");
		return EXIT_FAILURE;
	}
	if (stride != 2 * in.w) {
		tight = malloc(bytes(in));
		if (!tight)
			fail("line buffer");
	}
	if (ioctl(fd, VIDIOC_REQBUFS, &req) < 0)
		fail("VIDIOC_REQBUFS");
	if (req.count < (hold ? LOOKAHEAD + 3 : 3) || req.count > MAX_BUFS)
		return EXIT_FAILURE;
	for (unsigned int i = 0; i < req.count; i++) {
		struct v4l2_plane plane = {0};
		struct v4l2_buffer buf = {
			.type = TYPE, .memory = V4L2_MEMORY_MMAP, .index = i,
			.length = 1, .m.planes = &plane
		};
		if (ioctl(fd, VIDIOC_QUERYBUF, &buf) < 0)
			fail("VIDIOC_QUERYBUF");
		lengths[i] = plane.length;
		maps[i] = mmap(NULL, plane.length, PROT_READ | PROT_WRITE,
			       MAP_SHARED, fd, plane.m.mem_offset);
		if (maps[i] == MAP_FAILED)
			fail("mmap");
		if (ioctl(fd, VIDIOC_QBUF, &buf) < 0)
			fail("VIDIOC_QBUF");
	}
	sigemptyset(&action.sa_mask);
	if (sigaction(SIGINT, &action, NULL) || sigaction(SIGTERM, &action, NULL))
		fail("sigaction");
	start_us = monotonic_us();
	if (ioctl(fd, VIDIOC_STREAMON, &type) < 0) {
		if (transient_input_error(errno)) {
			perror("VIDIOC_STREAMON");
			return EX_TEMPFAIL;
		}
		fail("VIDIOC_STREAMON");
	}
	stream_us = monotonic_us() - start_us;

	while (!stopped && (!limit || emitted < limit)) {
		struct pollfd pfd = { .fd = fd, .events = POLLIN };
		struct v4l2_plane plane = {0};
		struct v4l2_buffer buf = {
			.type = TYPE, .memory = V4L2_MEMORY_MMAP, .length = 1, .m.planes = &plane
		};
		int ready = poll(&pfd, 1, watch ? 600 : 1800);
		int64_t ts;

		if (ready < 0 && errno == EINTR)
			continue;
		if (ready <= 0 || !(pfd.revents & POLLIN)) {
			fprintf(stderr, "no video buffers, check HDMI\n");
			ret = EX_TEMPFAIL;
			break;
		}
		if (ioctl(fd, VIDIOC_DQBUF, &buf) < 0) {
			if (errno == EAGAIN || errno == EINTR)
				continue;
			if (errno == EIO || errno == ENOLINK || errno == EPIPE) {
				ret = EX_TEMPFAIL;
				break;
			}
			fail("VIDIOC_DQBUF");
		}
		if (buf.index >= req.count || plane.data_offset > plane.bytesused ||
		    plane.bytesused > lengths[buf.index] ||
		    plane.bytesused - plane.data_offset != stride * in.h ||
		    (buf.flags & V4L2_BUF_FLAG_ERROR)) {
			fprintf(stderr, "bad video buffer\n");
			ret = EX_TEMPFAIL;
			break;
		}

		ts = (int64_t)buf.timestamp.tv_sec * 1000000 + buf.timestamp.tv_usec;
		if (low_latency && !last_ts) {
			int64_t now = monotonic_us();
			int64_t age = now - ts;

			fprintf(stderr, "STREAMON=%.3f ms first_DQBUF=%.3f ms from STREAMON request\n",
				stream_us / 1000., (now - start_us) / 1000.);
			/* On this RKCIF the timestamp precedes buffer completion by
			 * about one frame. Reject a partial or stale first UHD frame
			 * before writing any bytes. Do not penalize a slow reader. */
			if (in.h == 2160 && ts &&
			    (buf.flags & V4L2_BUF_FLAG_TIMESTAMP_MASK) == V4L2_BUF_FLAG_TIMESTAMP_MONOTONIC &&
			    (age < .6 * interval || age > 1.4 * interval)) {
				fprintf(stderr, "unstable first UHD buffer (age %.3f ms)\n", age / 1000.);
				ret = EX_TEMPFAIL;
				break;
			}
		}
		if (!total && last_ts && (ts - last_ts <= interval / 2 ||
					 ts - last_ts >= 1.5 * interval)) {
			fprintf(stderr, "unstable timestamps during stream startup\n");
			ret = EX_TEMPFAIL;
			break;
		}
		if (skip) {
			last_ts = ts;
			skip--;
		} else {
			if (total) {
				int64_t dt = ts - last_ts;
				gaps += buf.sequence != last_seq + 1;
				irregular += dt < interval/2 || dt > 1.5*interval;
				/* No I2C reads during DMA. Detect a source switch by
				 * stalled delivery, a discontinuity or persistent drift. */
				drift = dt < .94*interval || dt > 1.06*interval ? drift+1 : 0;
				if (irregular || gaps || drift >= 3) {
					fprintf(stderr, "frame cadence changed\n");
					ret = EX_TEMPFAIL;
					break;
				}
			}
			last_ts = ts;
			last_seq = buf.sequence;
			total++;
			/* The bridge can send blank or torn frames just before
			 * carrier loss, with a normal timestamp and buffer size.
			 * Hold a short tail of MMAP buffers until subsequent frames
			 * confirm continuity. STREAMOFF discards an unconfirmed tail. */
			if (hold) {
				unsigned int slot = (total - 1) % LOOKAHEAD;
				struct pending_frame old = pending[slot];

				pending[slot] = (struct pending_frame){buf, plane};
				if (total <= LOOKAHEAD)
					continue;
				buf = old.buf;
				plane = old.plane;
				buf.m.planes = &plane;
			}
			/* Integer phase eliminates drift for 1000/1001 rates. */
			phase += keep;
			if (phase >= period) {
				const uint8_t *src = maps[buf.index] + plane.data_offset;
				int written;

				phase -= period;
				if (tight) {
					CopyPlane(src, stride, tight, 2*in.w, 2*in.w, in.h);
					src = tight;
				}
				if (dst) {
					scale(src, in, active, dst + offset, out.w * 2);
					src = dst;
				}
				src = lt_convert(&output, src);
				if (!src) {
					fprintf(stderr, "pixel conversion failed\n");
					ret = EXIT_FAILURE;
					break;
				}
				written = write_frame(src, output.length, output_flags);
				if (written < 0) {
					perror("write frame");
					ret = EXIT_FAILURE;
					break;
				}
				emitted += written;
				if (watch && written && emitted == 1)
					fprintf(stderr, "first frame delivered\n");
			}
		}
		if (ioctl(fd, VIDIOC_QBUF, &buf) < 0)
			fail("VIDIOC_QBUF");
	}
	if (ioctl(fd, VIDIOC_STREAMOFF, &type) < 0)
		fail("VIDIOC_STREAMOFF");
	for (unsigned int i = 0; i < req.count; i++)
		munmap(maps[i], lengths[i]);
	close(fd);
	free(dst);
	free(tight);
	free(active.y);
	lt_output_free(&output);
	free(in.y);
	fprintf(stderr, "input=%" PRIu64 " output=%" PRIu64 " seq_gaps=%" PRIu64
		" irregular=%" PRIu64 "\n", total, emitted, gaps, irregular);
	if (stopped)
		return 128 + stopped;
	return ret ? ret : (gaps || irregular ? EXIT_FAILURE : EXIT_SUCCESS);
}
