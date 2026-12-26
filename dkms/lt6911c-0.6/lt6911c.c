// SPDX-License-Identifier: GPL-2.0
/*
 * LT6911C HDMI receiver on the Radxa ZERO 3, Rockchip vendor kernel 6.1.
 * Timing register layout from Allwinner lt6911c_mipi.c. The board's
 * firmware owns HDMI EDID, mode changes and the four-lane CSI transmitter.
 */
#include <linux/delay.h>
#include <linux/gcd.h>
#include <linux/gpio/consumer.h>
#include <linux/i2c.h>
#include <linux/kprobes.h>
#include <linux/module.h>
#include <linux/rk-camera-module.h>
#include <linux/rk_hdmirx_config.h>
#include <linux/v4l2-dv-timings.h>
#include <linux/workqueue.h>
#include <asm/unaligned.h>
#include <media/v4l2-ctrls.h>
#include <media/v4l2-device.h>
#include <media/v4l2-dv-timings.h>
#include <media/v4l2-event.h>
#include <media/v4l2-fwnode.h>

#define LT_ID               0x1605
#define LT_CODE             MEDIA_BUS_FMT_YUYV8_2X8
#define LT_LANES            4
#define LT_GATE             0x80ee
#define LT_RX_LOCK          0xb8b0
#define LT_TIMING_BASE      0xd286
#define LT_TX_BASE          0xc200
#define LT_CSI_YUV422_8     0x1e
#define LT_POLL_MS          600
#define LT_ACTIVE_POLL_MS   1000
#define LT_SEARCH_MS        200
#define LT_MAX_REUSE_MS     1500
#define LT_RELOCK_GUARD_MS  350
#define LT_MIN_GUARD_MS     16
#define LT_MAX_GUARD_MS     120
#define LT_MIN_SETTLE_MS    8
#define LT_MAX_SETTLE_MS    80

/* rkcif_stream.pixm in the Radxa vendor 6.1 tree. The driver is deliberately
 * restricted to that tree by dkms.conf. */
#define LT_RKCIF_STREAM_PIXM_OFFSET 2104

struct lt6911c {
	struct v4l2_subdev sd;
	struct media_pad pad;
	struct v4l2_ctrl_handler controls;
	struct v4l2_ctrl *vblank;
	struct v4l2_ctrl *hblank;
	struct v4l2_ctrl *link_ctrl;
	struct v4l2_ctrl *rate_ctrl;
	struct v4l2_dv_timings *modes;
	unsigned int num_modes;
	s64 link_rates[2];
	bool streaming;
	struct i2c_client *client;
	struct gpio_desc *reset;
	unsigned long stable_after;
	unsigned long retry_after;
	unsigned long unlock_since;
	struct v4l2_mbus_config_mipi_csi2 bus;
	s64 link_freq;
	struct mutex lock; /* Protect bank selection, host access and signal state. */
	struct delayed_work poll;
	struct v4l2_dv_timings timings;
	int signal_error;
	unsigned long last_read;
	unsigned long sample_until;
	unsigned long quiet_until;
};

/*
 * The vendor RKCIF 6.1 tree forgets to map packed YUV media-bus codes in
 * rkcif_mbus_pixelcode_to_v4l2(). Its notifier consequently asks rkcif_set_fmt
 * for SRGGB10, rejects that output against LT6911C's UYVY input, and leaves
 * cif_fmt_out NULL. A later VIDIOC_REQBUFS then dereferences that pointer in
 * rkcif_queue_setup. Scope this small compatibility hook to a board where an
 * LT6911C instance is bound. The RKCIF conversion path is also the reliable
 * path for this bridge on RK3566. Keep the queue on packed YUYV instead of
 * advertising NV12 to OneKVM, whose RKMPP DMA importer assumes a padded NV12
 * layout that this capture allocation does not provide. The LT6911C CSI
 * stream is UYVY on the wire, while the YUYV media-bus code makes RKCIF apply
 * its packed-byte reorder before DMA, so userspace receives the YUYV order
 * expected by RKMPP.
 */
static atomic_t lt_instances = ATOMIC_INIT(0);

#if IS_ENABLED(CONFIG_KPROBES)
static void lt_normalize_pixm(struct v4l2_pix_format_mplane *pixm)
{
	if (!pixm)
		return;
	if (pixm->pixelformat == V4L2_PIX_FMT_SRGGB10 ||
	    pixm->pixelformat == V4L2_PIX_FMT_NV12 ||
	    pixm->pixelformat == V4L2_PIX_FMT_NV21 ||
	    pixm->pixelformat == V4L2_PIX_FMT_NV16 ||
	    pixm->pixelformat == V4L2_PIX_FMT_NV61 ||
	    pixm->pixelformat == V4L2_PIX_FMT_UYVY)
		pixm->pixelformat = V4L2_PIX_FMT_YUYV;
}

/*
 * The vendor conversion helper copies the media-bus bpp into bytesperline for
 * packed YUV. Correct the public layout after the RKCIF operation has
 * returned. The correction keeps the queue single-planar and makes the byte
 * stride match the DMA payload.
 */
static void lt_fix_uyvy_layout(struct v4l2_pix_format_mplane *pixm)
{
	u64 line_bytes;

	if (!pixm || (pixm->pixelformat != V4L2_PIX_FMT_YUYV &&
		      pixm->pixelformat != V4L2_PIX_FMT_UYVY) ||
	    !pixm->width || !pixm->height)
		return;

	line_bytes = (u64)pixm->width * 2;
	if (line_bytes > U32_MAX ||
	    line_bytes * pixm->height > U32_MAX)
		return;
	pixm->pixelformat = V4L2_PIX_FMT_YUYV;
	pixm->num_planes = 1;
	pixm->plane_fmt[0].bytesperline = (u32)line_bytes;
	pixm->plane_fmt[0].sizeimage = (u32)(line_bytes * pixm->height);
	/* The LT6911C transmitter is fixed to full-range BT.601 YUV422. */
	pixm->colorspace = V4L2_COLORSPACE_JPEG;
	pixm->ycbcr_enc = V4L2_YCBCR_ENC_601;
	pixm->quantization = V4L2_QUANTIZATION_FULL_RANGE;
}

struct lt_set_fmt_data {
	void *stream;
	struct v4l2_pix_format_mplane *pixm;
};

static int lt_rkcif_set_fmt_entry(struct kretprobe_instance *ri,
					  struct pt_regs *regs)
{
	struct lt_set_fmt_data *data = (struct lt_set_fmt_data *)ri->data;

	data->stream = NULL;
	data->pixm = NULL;
	if (!atomic_read(&lt_instances))
		return 0;
	data->stream = (void *)regs->regs[0];
	data->pixm = (struct v4l2_pix_format_mplane *)regs->regs[1];
	lt_normalize_pixm(data->pixm);
	return 0;
}

static int lt_rkcif_set_fmt_ret(struct kretprobe_instance *ri,
					struct pt_regs *regs)
{
	struct lt_set_fmt_data *data = (struct lt_set_fmt_data *)ri->data;
	struct v4l2_pix_format_mplane *stream_pixm;

	if (!data->pixm || !data->stream)
		return 0;
	lt_fix_uyvy_layout(data->pixm);
	/* rkcif_set_fmt has assigned stream->pixm by this point. */
	stream_pixm = (struct v4l2_pix_format_mplane *)
		((char *)data->stream + LT_RKCIF_STREAM_PIXM_OFFSET);
	*stream_pixm = *data->pixm;
	return 0;
}

static struct kretprobe lt_rkcif_set_fmt_rp = {
	.kp.symbol_name = "rkcif_set_fmt",
	.handler = lt_rkcif_set_fmt_ret,
	.entry_handler = lt_rkcif_set_fmt_entry,
	.data_size = sizeof(struct lt_set_fmt_data),
	.maxactive = 32,
};
static bool lt_rkcif_set_fmt_hooked;

struct lt_ioctl_fmt_data {
	struct v4l2_format *format;
};

static int lt_rkcif_ioctl_fmt_entry(struct kretprobe_instance *ri,
					    struct pt_regs *regs)
{
	struct lt_ioctl_fmt_data *data = (struct lt_ioctl_fmt_data *)ri->data;

	data->format = NULL;
	if (!atomic_read(&lt_instances))
		return 0;
	data->format = (struct v4l2_format *)regs->regs[2];
	if (data->format &&
	    data->format->type == V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE)
		lt_normalize_pixm(&data->format->fmt.pix_mp);
	return 0;
}

static int lt_rkcif_ioctl_fmt_ret(struct kretprobe_instance *ri,
					  struct pt_regs *regs)
{
	struct lt_ioctl_fmt_data *data = (struct lt_ioctl_fmt_data *)ri->data;

	if (data->format &&
	    data->format->type == V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE)
		lt_fix_uyvy_layout(&data->format->fmt.pix_mp);
	return 0;
}

static struct kretprobe lt_rkcif_s_fmt_rp = {
	.kp.symbol_name = "rkcif_s_fmt_vid_cap_mplane",
	.handler = lt_rkcif_ioctl_fmt_ret,
	.entry_handler = lt_rkcif_ioctl_fmt_entry,
	.data_size = sizeof(struct lt_ioctl_fmt_data),
	.maxactive = 32,
};
static bool lt_rkcif_s_fmt_hooked;

static struct kretprobe lt_rkcif_try_fmt_rp = {
	.kp.symbol_name = "rkcif_try_fmt_vid_cap_mplane",
	.handler = lt_rkcif_ioctl_fmt_ret,
	.entry_handler = lt_rkcif_ioctl_fmt_entry,
	.data_size = sizeof(struct lt_ioctl_fmt_data),
	.maxactive = 32,
};
static bool lt_rkcif_try_fmt_hooked;

static struct kretprobe lt_rkcif_g_fmt_rp = {
	.kp.symbol_name = "rkcif_g_fmt_vid_cap_mplane",
	.handler = lt_rkcif_ioctl_fmt_ret,
	.entry_handler = lt_rkcif_ioctl_fmt_entry,
	.data_size = sizeof(struct lt_ioctl_fmt_data),
	.maxactive = 32,
};
static bool lt_rkcif_g_fmt_hooked;
#endif

static const struct v4l2_dv_timings_cap lt_cap = {
	.type = V4L2_DV_BT_656_1120,
	V4L2_INIT_BT_TIMINGS(640, 4096, 480, 2160, 25000000, 267960000,
			     V4L2_DV_BT_STD_CEA861 | V4L2_DV_BT_STD_DMT,
			     V4L2_DV_BT_CAP_PROGRESSIVE |
			     V4L2_DV_BT_CAP_CUSTOM | V4L2_DV_BT_CAP_REDUCED_BLANKING)
};

/* The second detailed timing in the J2 module's EDID is not a DMT mode. */
static const struct v4l2_dv_timings lt_wqxga = {
	.type = V4L2_DV_BT_656_1120,
	V4L2_INIT_BT_TIMINGS(2560, 1600, 0,
			     V4L2_DV_HSYNC_POS_POL | V4L2_DV_VSYNC_POS_POL,
			     191170000, 200, 32, 160, 10, 3, 6, 0, 0, 0, 0, 0)
};

/* Reduced blanking for the 24 MHz J2 module. The standard 297 MHz
 * CTA modes exceed the reproducible lock range on this board.
 * At 30 Hz leave 220 blank pixels. At 4000x2200 the measured frame rate
 * halved and the two halves of the DMA buffer contained the same image.
 */
#define LT_RB(w, hblank, fps, flags) { \
	.type = V4L2_DV_BT_656_1120, \
	V4L2_INIT_BT_TIMINGS(w, 2160, 0, V4L2_DV_HSYNC_POS_POL, \
			     ((w) + (hblank)) * 2200 * (fps), 48, 32, (hblank) - 80, \
			     3, 5, 32, 0, 0, 0, 0, \
			     V4L2_DV_FL_REDUCED_BLANKING | (flags)) \
}
#define LT_FRAC (V4L2_DV_FL_CAN_REDUCE_FPS | V4L2_DV_FL_CAN_DETECT_REDUCED_FPS)
static const struct v4l2_dv_timings lt_extra[] = {
	LT_RB(3840, 160, 15, 0),
	LT_RB(3840, 160, 20, 0),
	LT_RB(3840, 160, 24, LT_FRAC),
	LT_RB(3840, 160, 24, LT_FRAC | V4L2_DV_FL_REDUCED_FPS),
	LT_RB(3840, 160, 25, 0),
	LT_RB(3840, 220, 30, LT_FRAC),
	LT_RB(3840, 220, 30, LT_FRAC | V4L2_DV_FL_REDUCED_FPS),
	LT_RB(4096, 160, 15, 0),
	LT_RB(4096, 160, 20, 0),
	LT_RB(4096, 160, 24, LT_FRAC),
	LT_RB(4096, 160, 24, LT_FRAC | V4L2_DV_FL_REDUCED_FPS),
	LT_RB(4096, 160, 25, 0),
};

static struct v4l2_fract lt_interval_for(const struct v4l2_dv_timings *t)
{
	const struct v4l2_bt_timings *bt = &t->bt;
	u32 pixels = V4L2_DV_BT_FRAME_WIDTH(bt) * V4L2_DV_BT_FRAME_HEIGHT(bt);
	u32 common = gcd(pixels, bt->pixelclock);
	struct v4l2_fract interval = { pixels / common, bt->pixelclock / common };

	/* The DTD's clock is quantized to 10 kHz (39.99968 Hz). */
	if (bt->width == 2560 && bt->height == 1600)
		return (struct v4l2_fract){ 1, 40 };
	if (bt->flags & V4L2_DV_FL_REDUCED_FPS) {
		interval.numerator *= 1001;
		interval.denominator *= 1000;
	}
	return interval;
}

/* Use the same set for enumeration, matching and frame intervals. */
static int lt_init_modes(struct lt6911c *lt)
{
	const struct v4l2_dv_timings *p;
	struct v4l2_dv_timings *t;
	unsigned int n = 0;

	for (p = v4l2_dv_timings_presets; p->bt.width; p++)
		n++;
	lt->modes = devm_kcalloc(&lt->client->dev, 2 * n + 1 + ARRAY_SIZE(lt_extra),
				 sizeof(*lt->modes), GFP_KERNEL);
	if (!lt->modes)
		return -ENOMEM;

	for (p = v4l2_dv_timings_presets; p->bt.width; p++) {
		/* D2 measures horizontal timing in pairs of pixels. */
		if (!v4l2_valid_dv_timings(p, &lt_cap, NULL, NULL) ||
		    p->bt.width > 1920 || p->bt.height > 1200 ||
		    p->bt.pixelclock > 162000000 ||
		    ((p->bt.width | p->bt.hsync | p->bt.hfrontporch |
		      p->bt.hbackporch) & 1))
			continue;
		t = &lt->modes[lt->num_modes++];
		*t = *p;
		if (p->bt.flags & V4L2_DV_FL_CAN_REDUCE_FPS) {
			t->bt.flags |= V4L2_DV_FL_CAN_DETECT_REDUCED_FPS;
			t[1] = *t;
			t[1].bt.flags |= V4L2_DV_FL_REDUCED_FPS;
			lt->num_modes++;
		} else if (p->bt.width == 720 && p->bt.height == 480) {
			/* The base CTA timing is already 60000/1001 Hz. */
			t[1] = *t;
			t[1].bt.pixelclock = 27027000;
			lt->num_modes++;
		}
	}
	lt->modes[lt->num_modes++] = lt_wqxga;
	memcpy(&lt->modes[lt->num_modes], lt_extra, sizeof(lt_extra));
	lt->num_modes += ARRAY_SIZE(lt_extra);
	return 0;
}

/* Match blanking and polarity first, then choose the closest wire clock.
 * A +/-0.2% tolerance alone would fold 59.94, 29.97 and 23.976 into integers.
 */
static int lt_resolve(struct lt6911c *lt, struct v4l2_dv_timings *t)
{
	const struct v4l2_dv_timings *best = NULL;
	u64 delta = t->bt.pixelclock / 500;
	unsigned int i;

	for (i = 0; i < lt->num_modes; i++) {
		const struct v4l2_dv_timings *m = &lt->modes[i];
		u64 hz = m->bt.pixelclock;
		u64 diff;

		if (!v4l2_match_dv_timings(t, m, t->bt.pixelclock / 300, false))
			continue;
		if (m->bt.flags & V4L2_DV_FL_REDUCED_FPS)
			hz = DIV_ROUND_CLOSEST_ULL(hz * 1000, 1001);
		diff = hz > t->bt.pixelclock ? hz - t->bt.pixelclock :
					      t->bt.pixelclock - hz;
		if (diff <= delta) {
			best = m;
			delta = diff;
		}
	}
	if (!best)
		return -ERANGE;
	*t = *best;
	return 0;
}

static inline struct lt6911c *to_lt(struct v4l2_subdev *sd)
{
	return container_of(sd, struct lt6911c, sd);
}

static int lt_write(struct lt6911c *lt, u16 reg, u8 val)
{
	int ret = i2c_smbus_write_byte_data(lt->client, 0xff, reg >> 8);

	if (ret < 0)
		return ret;
	return i2c_smbus_write_byte_data(lt->client, reg & 0xff, val);
}

static int lt_read(struct lt6911c *lt, u16 reg, u8 *data, u8 len)
{
	int ret = i2c_smbus_write_byte_data(lt->client, 0xff, reg >> 8);

	if (ret < 0)
		return ret;
	ret = i2c_smbus_read_i2c_block_data(lt->client, reg & 0xff, len, data);
	if (ret < 0)
		return ret;
	return ret == len ? 0 : -EIO;
}

static int lt_identify(struct lt6911c *lt)
{
	u8 id[2];
	int ret, end;

	ret = lt_write(lt, LT_GATE, 1);
	if (!ret) {
		usleep_range(10000, 12000);
		ret = lt_read(lt, 0xa000, id, sizeof(id));
	}
	end = lt_write(lt, LT_GATE, 0);
	if (ret || end)
		return ret ?: end;
	if (get_unaligned_be16(id) != LT_ID)
		return -ENODEV;
	return 0;
}

/* Read one snapshot while the firmware's host register window is open. */
static int lt_measure(struct lt6911c *lt, struct v4l2_dv_timings *t)
{
	struct v4l2_bt_timings *bt = &t->bt;
	u8 meter[4], rx[0x1b], tx[0x13];
	u32 khz;
	int ret;

	ret = lt_read(lt, LT_RX_LOCK, meter, sizeof(meter));
	if (ret)
		return ret;
	if (!(meter[0] & BIT(0)))
		return -ENOLINK;
	if (!(meter[0] & BIT(6)))
		return -ENOLCK;

	/* The HDMI firmware selects the D2 timing monitor (0xd283 = 0x11). */
	ret = lt_read(lt, LT_TIMING_BASE, rx, sizeof(rx));
	if (ret)
		return ret;
	ret = lt_read(lt, LT_TX_BASE, tx, sizeof(tx));
	if (ret)
		return ret;

	t->type = V4L2_DV_BT_656_1120;
	bt->width = 2 * get_unaligned_be16(rx + 0x05);
	bt->height = get_unaligned_be16(rx + 0x10);
	bt->hsync = 2 * get_unaligned_be16(rx + 0x0e);
	bt->hbackporch = 2 * get_unaligned_be16(rx + 0x12);
	bt->hfrontporch = 2 * get_unaligned_be16(rx + 0x16);
	bt->vsync = rx[0];
	bt->vbackporch = rx[1];
	bt->vfrontporch = rx[2];
	if (rx[0x1a] & BIT(1))
		bt->polarities |= V4L2_DV_HSYNC_POS_POL;
	if (rx[0x1a] & BIT(0))
		bt->polarities |= V4L2_DV_VSYNC_POS_POL;

	if (!bt->width || !bt->height ||
	    V4L2_DV_BT_FRAME_WIDTH(bt) != 2 * get_unaligned_be16(rx + 3) ||
	    V4L2_DV_BT_FRAME_HEIGHT(bt) != get_unaligned_be16(rx + 0x18) ||
	    bt->width != get_unaligned_be16(tx + 0x0c) ||
	    bt->height != get_unaligned_be16(tx + 6))
		return -ENOLCK;
	/* Do not change the transmitter's lane/PLL configuration. */
	if ((tx[1] & 0x30) || (tx[0x12] & 0x3f) != LT_CSI_YUV422_8)
		return -ERANGE;

	/*
	 * Read the running HDMI clock counter (firmware selects 0x01).
	 * Switching 0xa034 to the half-pixel clock during capture disturbs
	 * this firmware's input monitor. Its scale assumes a 27 MHz crystal,
	 * but the J2 module uses 24 MHz. This path is for 8-bit HDMI.
	 */
	khz = (meter[1] & 0xf) << 16 | meter[2] << 8 | meter[3];
	bt->pixelclock = DIV_ROUND_CLOSEST_ULL((u64)khz * 1000 * 24, 27);
	return lt_resolve(lt, t);
}

static void lt_blanking(struct lt6911c *lt)
{
	const struct v4l2_bt_timings *bt = &lt->timings.bt;
	u32 h = V4L2_DV_BT_BLANKING_WIDTH(bt);
	u32 v = V4L2_DV_BT_BLANKING_HEIGHT(bt);

	v4l2_ctrl_modify_range(lt->hblank, h, h, 1, h);
	v4l2_ctrl_modify_range(lt->vblank, v, v, 1, v);
}

/*
 * D-PHY settle time is selected in discrete rate bands on the RK3566.
 * Leave 0xa034 under MCU control. Changing its clock source, even with
 * the original value restored, can stall the TX after a mode change.
 * For unlisted DMT clocks use a conservative lane-rate estimate rounded
 * to the PLL's 6 MHz link steps. Both EDID rates are board-specific.
 */
static int lt_link_clock(struct lt6911c *lt, const struct v4l2_bt_timings *bt)
{
	s64 rate;

	if (bt->pixelclock == 191170000)
		rate = lt->link_rates[1];
	else if (bt->pixelclock == 148500000)
		rate = lt->link_rates[0];
	else if (bt->pixelclock == 74250000)
		rate = 180000000;
	else
		rate = max_t(s64, 174000000, 24000000 +
			     DIV_ROUND_UP_ULL(2 * bt->pixelclock, 6000000) * 6000000);

	/* The read-only menu describes the current transmitter frequency. */
	v4l2_ctrl_lock(lt->link_ctrl);
	lt->link_freq = rate;
	v4l2_ctrl_unlock(lt->link_ctrl);
	rate = rate * 2 * LT_LANES / 16;
	return v4l2_ctrl_modify_range(lt->rate_ctrl, rate, rate, 1, rate);
}

/*
 * The LT6911C firmware keeps transmitting while the input is locked.  A
 * client opening the V4L2 node therefore only needs to wait for the receiver
 * to finish the current frame and, after a relock, for the short firmware
 * training window.  Keep these guards private to the driver so a KVM or a
 * normal V4L2 application has no timing policy to configure.
 */
static unsigned int lt_frame_ms(const struct v4l2_dv_timings *t)
{
	const struct v4l2_bt_timings *bt = &t->bt;
	u64 frame = (u64)V4L2_DV_BT_FRAME_WIDTH(bt) *
		    V4L2_DV_BT_FRAME_HEIGHT(bt);

	if (!frame || !bt->pixelclock)
		return 17;
	return clamp_t(unsigned int,
		       DIV_ROUND_UP_ULL(frame * 1000, bt->pixelclock),
		       1U, 1000U);
}

static unsigned int lt_training_guard_ms(const struct v4l2_dv_timings *t,
						 bool relock)
{
	unsigned int frame = lt_frame_ms(t);

	/* A newly acquired HDMI clock needs the full firmware guard.  A timing
	 * change on an already locked clock only needs two complete frames. */
	if (relock)
		return LT_RELOCK_GUARD_MS;
	return clamp_t(unsigned int, frame * 2, LT_MIN_GUARD_MS,
		       LT_MAX_GUARD_MS);
}

static unsigned int lt_host_settle_ms(const struct v4l2_dv_timings *t)
{
	return clamp_t(unsigned int, lt_frame_ms(t), LT_MIN_SETTLE_MS,
		       LT_MAX_SETTLE_MS);
}

static int lt_snapshot(struct lt6911c *lt, struct v4l2_dv_timings *t)
{
	int ret, end;

	lockdep_assert_held(&lt->lock);
	memset(t, 0, sizeof(*t));
	ret = lt_write(lt, LT_GATE, 1);
	if (!ret)
		ret = lt_measure(lt, t);
	if (!ret && (lt->signal_error ||
		     !v4l2_match_dv_timings(&lt->timings, t, 0, true)))
		ret = lt_link_clock(lt, &t->bt);
	end = lt_write(lt, LT_GATE, 0);
	lt->last_read = jiffies;
	return end ?: ret;
}

/* Only reset with DMA stopped. Rate-limit retries for an unstable source. */
static void lt_recover(struct lt6911c *lt)
{
	lockdep_assert_held(&lt->lock);
	dev_warn(&lt->client->dev, "restarting HDMI receiver while idle\n");
	gpiod_set_value_cansleep(lt->reset, 1);
	msleep(30);
	gpiod_set_value_cansleep(lt->reset, 0);
	msleep(500);
	lt->signal_error = -ENOLINK;
	lt->unlock_since = 0;
	lt->quiet_until = jiffies + msecs_to_jiffies(600);
	lt->sample_until = lt->quiet_until;
	lt->retry_after = jiffies + msecs_to_jiffies(15000);
}

static int lt_update(struct lt6911c *lt)
{
	struct v4l2_dv_timings t;
	struct v4l2_event ev = {
		.type = V4L2_EVENT_SOURCE_CHANGE,
		.u.src_change.changes = V4L2_EVENT_SRC_CH_RESOLUTION,
	};
	int ret;
	bool changed, relock;

	/* Let the MCU complete link training between snapshots. */
	relock = !!lt->signal_error;
	ret = lt_snapshot(lt, &t);
	/* The lock bit can flicker while the MCU updates its timing registers.
	 * Confirm a transient loss once before retraining a stable input.
	 */
	if (!lt->signal_error && ret == -ENOLCK) {
		usleep_range(12000, 14000);
		ret = lt_snapshot(lt, &t);
	}
	if (ret != -ENOLCK) {
		lt->unlock_since = 0;
	} else if (!lt->unlock_since) {
		lt->unlock_since = jiffies;
	} else if (!lt->streaming &&
		   time_after(jiffies, lt->unlock_since + msecs_to_jiffies(4000)) &&
		   time_after_eq(jiffies, lt->retry_after)) {
		lt_recover(lt);
		return lt->signal_error;
	}

	changed = !!ret != !!lt->signal_error;
	if (!ret) {
		changed |= !v4l2_match_dv_timings(&lt->timings, &t, 0, true);
		lt->timings = t;
		if (changed) {
			unsigned int guard = lt_training_guard_ms(&t, relock);

			lt->stable_after = jiffies + msecs_to_jiffies(guard);
			lt_blanking(lt);
		}
	} else if (ret != -ENOLINK && ret != -ENOLCK && ret != -ERANGE) {
		dev_err_ratelimited(&lt->client->dev, "HDMI timing read: %d\n", ret);
	}
	if (ret == -ERANGE && lt->signal_error != ret)
		dev_warn(&lt->client->dev, "unsupported HDMI/CSI mode %ux%u at %llu Hz\n",
			 t.bt.width, t.bt.height, t.bt.pixelclock);
	lt->signal_error = ret;
	lt->sample_until = lt->last_read + msecs_to_jiffies(ret ? 100 : LT_POLL_MS);
	if (changed) {
		if (!ret)
			dev_info(&lt->client->dev, "HDMI %ux%u, %llu Hz pixel clock, CSI-2 YUV422 link %lld Hz\n",
				 t.bt.width, t.bt.height, t.bt.pixelclock, lt->link_freq);
		else
			dev_info(&lt->client->dev, "HDMI signal lost (%d)\n", ret);
		if (lt->sd.devnode)
			v4l2_subdev_notify_event(&lt->sd, &ev);
	}
	return ret;
}

/* Host access pauses the MCU. A second access can disturb the first
 * frames even if the HDMI lock bit stays high. Share one timing sample
 * across media graph queries, format negotiation and PHY startup.
 * The sensor async registration path lets RKCIF obtain this initial format
 * before a capture node is opened.
 */
static bool lt_refresh_due(struct lt6911c *lt)
{
	lockdep_assert_held(&lt->lock);
	return !lt->streaming && time_after_eq(jiffies, lt->quiet_until) &&
	       time_after_eq(jiffies, lt->sample_until);
}

static void lt_poll(struct work_struct *work)
{
	struct lt6911c *lt = container_of(to_delayed_work(work), struct lt6911c, poll);
	unsigned int interval;

	mutex_lock(&lt->lock);
	/* Keep source-change events alive during a capture as well.  The host
	 * register window is sampled at a lower rate while DMA is active, which
	 * avoids a userspace recovery knob while still reporting unplug/replug
	 * and resolution changes through V4L2. */
	if ((!lt->streaming && lt_refresh_due(lt)) ||
	    (lt->streaming && time_after_eq(jiffies, lt->quiet_until) &&
	     time_after_eq(jiffies, lt->sample_until)))
		lt_update(lt);
	interval = lt->signal_error ? LT_SEARCH_MS :
			   (lt->streaming ? LT_ACTIVE_POLL_MS : LT_POLL_MS);
	/* A recent query may have refreshed the sample between polls. */
	if (!lt->streaming && !lt->signal_error) {
		long left = lt->sample_until - jiffies;

		if (left > 0)
			interval = max(1U, jiffies_to_msecs(left));
	}
	mutex_unlock(&lt->lock);
	schedule_delayed_work(&lt->poll, msecs_to_jiffies(interval));
}

static int lt_query_dv(struct v4l2_subdev *sd, struct v4l2_dv_timings *t)
{
	struct lt6911c *lt = to_lt(sd);
	int ret;

	mutex_lock(&lt->lock);
	ret = lt_refresh_due(lt) ? lt_update(lt) : lt->signal_error;
	if (!ret)
		*t = lt->timings;
	mutex_unlock(&lt->lock);
	return ret;
}

static int lt_get_dv(struct v4l2_subdev *sd, struct v4l2_dv_timings *t)
{
	struct lt6911c *lt = to_lt(sd);

	mutex_lock(&lt->lock);
	*t = lt->timings;
	mutex_unlock(&lt->lock);
	return 0;
}

static int lt_set_dv(struct v4l2_subdev *sd, struct v4l2_dv_timings *t)
{
	struct v4l2_dv_timings active;
	int ret = lt_query_dv(sd, &active);

	if (ret)
		return ret;
	if (!v4l2_match_dv_timings(&active, t, 0, true))
		return -EINVAL;
	*t = active;
	return 0;
}

static int lt_enum_dv(struct v4l2_subdev *sd, struct v4l2_enum_dv_timings *e)
{
	struct lt6911c *lt = to_lt(sd);

	if (e->pad || e->index >= lt->num_modes)
		return -EINVAL;
	e->timings = lt->modes[e->index];
	return 0;
}

static int lt_dv_cap(struct v4l2_subdev *sd, struct v4l2_dv_timings_cap *cap)
{
	if (cap->pad)
		return -EINVAL;
	*cap = lt_cap;
	return 0;
}

static int lt_input_status(struct v4l2_subdev *sd, u32 *status)
{
	struct lt6911c *lt = to_lt(sd);

	mutex_lock(&lt->lock);
	*status = lt->signal_error ? V4L2_IN_ST_NO_SIGNAL : 0;
	mutex_unlock(&lt->lock);
	return 0;
}

/* The module forwards the HDMI timing; it cannot crop or rescale. */
static void lt_fill_fmt(struct lt6911c *lt, struct v4l2_mbus_framefmt *format)
{
	memset(format, 0, sizeof(*format));
	format->code = LT_CODE;
	format->width = lt->timings.bt.width;
	format->height = lt->timings.bt.height;
	format->field = V4L2_FIELD_NONE;
	format->colorspace = lt->timings.bt.height >= 720 ?
			     V4L2_COLORSPACE_REC709 : V4L2_COLORSPACE_SMPTE170M;
	/* The tested source uses limited range with the UHD EDID. */
	format->ycbcr_enc = V4L2_YCBCR_ENC_601;
	format->quantization = lt->timings.bt.height == 2160 ?
			       V4L2_QUANTIZATION_LIM_RANGE : V4L2_QUANTIZATION_FULL_RANGE;
}

static int lt_fmt(struct v4l2_subdev *sd, struct v4l2_subdev_state *state,
		  struct v4l2_subdev_format *fmt)
{
	struct lt6911c *lt = to_lt(sd);

	if (fmt->pad)
		return -EINVAL;
	mutex_lock(&lt->lock);
	if (fmt->which == V4L2_SUBDEV_FORMAT_TRY && state) {
		struct v4l2_mbus_framefmt *try_fmt;

		try_fmt = v4l2_subdev_get_try_format(sd, state, fmt->pad);
		if (!try_fmt->width || !try_fmt->height)
			lt_fill_fmt(lt, try_fmt);
		fmt->format = *try_fmt;
	} else {
		lt_fill_fmt(lt, &fmt->format);
	}
	mutex_unlock(&lt->lock);
	return 0;
}

static int lt_init_cfg(struct v4l2_subdev *sd,
		       struct v4l2_subdev_state *state)
{
	struct lt6911c *lt = to_lt(sd);
	struct v4l2_mbus_framefmt *try_fmt;

	if (!state)
		return -EINVAL;
	try_fmt = v4l2_subdev_get_try_format(sd, state, 0);
	mutex_lock(&lt->lock);
	lt_fill_fmt(lt, try_fmt);
	mutex_unlock(&lt->lock);
	return 0;
}

static int lt_get_selection(struct v4l2_subdev *sd,
			    struct v4l2_subdev_state *state,
			    struct v4l2_subdev_selection *sel)
{
	struct lt6911c *lt = to_lt(sd);

	if (sel->pad || (sel->target != V4L2_SEL_TGT_CROP &&
			 sel->target != V4L2_SEL_TGT_CROP_BOUNDS &&
			 sel->target != V4L2_SEL_TGT_NATIVE_SIZE))
		return -EINVAL;
	mutex_lock(&lt->lock);
	sel->r.left = 0;
	sel->r.top = 0;
	sel->r.width = lt->timings.bt.width;
	sel->r.height = lt->timings.bt.height;
	mutex_unlock(&lt->lock);
	return 0;
}

static int lt_enum_code(struct v4l2_subdev *sd, struct v4l2_subdev_state *state,
			struct v4l2_subdev_mbus_code_enum *e)
{
	if (e->pad || e->index)
		return -EINVAL;
	e->code = LT_CODE;
	return 0;
}

static int lt_enum_size(struct v4l2_subdev *sd, struct v4l2_subdev_state *state,
			struct v4l2_subdev_frame_size_enum *e)
{
	struct lt6911c *lt = to_lt(sd);

	unsigned int i, j, n = 0;

	if (e->pad || e->code != LT_CODE)
		return -EINVAL;
	for (i = 0; i < lt->num_modes; i++) {
		const struct v4l2_bt_timings *bt = &lt->modes[i].bt;

		for (j = 0; j < i; j++)
			if (lt->modes[j].bt.width == bt->width &&
			    lt->modes[j].bt.height == bt->height)
				break;
		if (j != i || n++ != e->index)
			continue;
		e->min_width = e->max_width = bt->width;
		e->min_height = e->max_height = bt->height;
		return 0;
	}
	return -EINVAL;
}

static int lt_enum_interval(struct v4l2_subdev *sd, struct v4l2_subdev_state *state,
			    struct v4l2_subdev_frame_interval_enum *e)
{
	struct lt6911c *lt = to_lt(sd);
	unsigned int i, n = 0;

	if (e->pad || e->code != LT_CODE)
		return -EINVAL;
	for (i = 0; i < lt->num_modes; i++) {
		const struct v4l2_dv_timings *t = &lt->modes[i];

		if (e->width == t->bt.width && e->height == t->bt.height &&
		    n++ == e->index) {
			e->interval = lt_interval_for(t);
			return 0;
		}
	}
	return -EINVAL;
}

static int lt_interval(struct v4l2_subdev *sd, struct v4l2_subdev_frame_interval *fi)
{
	struct lt6911c *lt = to_lt(sd);

	if (fi->pad)
		return -EINVAL;
	mutex_lock(&lt->lock);
	fi->interval = lt_interval_for(&lt->timings);
	mutex_unlock(&lt->lock);
	return 0;
}

static int lt_get_bus(struct v4l2_subdev *sd, unsigned int pad,
		      struct v4l2_mbus_config *cfg)
{
	if (pad)
		return -EINVAL;
	cfg->type = V4L2_MBUS_CSI2_DPHY;
	cfg->bus.mipi_csi2 = to_lt(sd)->bus;
	return 0;
}

static int lt_stream(struct v4l2_subdev *sd, int enable)
{
	struct lt6911c *lt = to_lt(sd);
	int ret;

	/*
	 * RKCIF enables the D-PHY before calling s_stream. The firmware
	 * transmits continuously while HDMI is locked. Leave it running:
	 * host access here can interrupt a frame already going to DMA.
	 */
	mutex_lock(&lt->lock);
	ret = enable ? lt->signal_error : 0;
	/* Give a client reopening a short capture one idle polling interval
	 * to reuse the lock. Bound this by the actual sample age so repeated
	 * opens cannot indefinitely hide a source change. After a long stream
	 * the sample is already expired and the next query probes immediately.
	 */
	if (!enable && lt->streaming && !lt->signal_error) {
		unsigned long limit = lt->last_read + msecs_to_jiffies(LT_MAX_REUSE_MS);
		unsigned long next = jiffies + msecs_to_jiffies(LT_POLL_MS);

		lt->sample_until = time_before(next, limit) ? next : limit;
	}
	lt->streaming = enable && !ret;
	lt->quiet_until = jiffies;
	mutex_unlock(&lt->lock);
	return ret;
}

static int lt_subscribe(struct v4l2_subdev *sd, struct v4l2_fh *fh,
			struct v4l2_event_subscription *sub)
{
	switch (sub->type) {
	case V4L2_EVENT_SOURCE_CHANGE:
		return v4l2_src_change_event_subdev_subscribe(sd, fh, sub);
	case V4L2_EVENT_CTRL:
		return v4l2_ctrl_subdev_subscribe_event(sd, fh, sub);
	default:
		return -EINVAL;
	}
}

/* RKCIF asks for the startup order before enabling its D-PHY. Only a
 * newly acquired input has a training deadline. A stable input can start
 * immediately, including when userspace closes and reopens the stream.
 */
static void lt_prepare_stream(struct lt6911c *lt)
{
	unsigned int guard = lt_host_settle_ms(&lt->timings);
	unsigned long until;
	long left;

	lockdep_assert_held(&lt->lock);
	if (lt_refresh_due(lt))
		lt_update(lt);

	until = lt->stable_after;
	left = until - jiffies;
	if (!lt->signal_error && left > 0) {
		msleep(jiffies_to_msecs(left) + 1);
		if (!lt_update(lt) && until != lt->stable_after)
			lt->signal_error = -ENOLCK;
	}
	/* Count time already spent in userspace or idle since the last read. */
	left = lt->last_read + msecs_to_jiffies(guard) - jiffies;
	if (guard && !lt->signal_error && left > 0)
		msleep(jiffies_to_msecs(left) + 1);

	/* Protect PHY startup even if a client queries the subdevice. Expire
	 * the guard if format validation fails before s_stream is called.
	 */
	lt->quiet_until = jiffies + msecs_to_jiffies(250);
}

static long lt_ioctl(struct v4l2_subdev *sd, unsigned int cmd, void *arg)
{
	struct lt6911c *lt = to_lt(sd);
	struct rkmodule_inf *info;

	switch (cmd) {
	case RKMODULE_GET_MODULE_INFO:
		info = arg;
		memset(info, 0, sizeof(*info));
		strscpy(info->base.sensor, "lt6911c", sizeof(info->base.sensor));
		strscpy(info->base.module, "lt6911c", sizeof(info->base.module));
		strscpy(info->base.lens, "hdmi", sizeof(info->base.lens));
		return 0;
	case RKMODULE_GET_HDMI_MODE:
		*(int *)arg = RKMODULE_HDMIIN_MODE;
		return 0;
	case RKMODULE_GET_START_STREAM_SEQ:
		mutex_lock(&lt->lock);
		if (!lt->streaming)
			lt_prepare_stream(lt);
		mutex_unlock(&lt->lock);
		*(int *)arg = RKMODULE_START_STREAM_DEFAULT;
		return 0;
	case RKMODULE_GET_SKIP_FRAME:
		/* The bridge has no userspace warm-up contract.  Its stream starts
		 * on the current locked frame and source changes are reported by the
		 * standard V4L2 event path. */
		*(u32 *)arg = 0;
		return 0;
	case RK_HDMIRX_CMD_GET_SIGNAL_STABLE_STATUS:
		mutex_lock(&lt->lock);
		*(int *)arg = !lt->signal_error;
		mutex_unlock(&lt->lock);
		return 0;
	default:
		return -ENOIOCTLCMD;
	}
}

static const struct v4l2_subdev_core_ops lt_core = {
	.ioctl = lt_ioctl,
	.subscribe_event = lt_subscribe,
	.unsubscribe_event = v4l2_event_subdev_unsubscribe,
};

static const struct v4l2_subdev_video_ops lt_video = {
	.g_input_status = lt_input_status,
	.query_dv_timings = lt_query_dv,
	.g_dv_timings = lt_get_dv,
	.s_dv_timings = lt_set_dv,
	.g_frame_interval = lt_interval,
	.s_stream = lt_stream,
};

static const struct v4l2_subdev_pad_ops lt_pad = {
	.init_cfg = lt_init_cfg,
	.enum_mbus_code = lt_enum_code,
	.enum_frame_size = lt_enum_size,
	.enum_frame_interval = lt_enum_interval,
	.get_fmt = lt_fmt,
	.set_fmt = lt_fmt,
	.get_selection = lt_get_selection,
	.get_mbus_config = lt_get_bus,
	.enum_dv_timings = lt_enum_dv,
	.dv_timings_cap = lt_dv_cap,
};

static const struct v4l2_subdev_ops lt_ops = {
	.core = &lt_core,
	.video = &lt_video,
	.pad = &lt_pad,
};

static void lt_put_endpoint(void *fwnode)
{
	fwnode_handle_put(fwnode);
}

static int lt_parse_endpoint(struct lt6911c *lt)
{
	struct device *dev = &lt->client->dev;
	struct v4l2_fwnode_endpoint ep = { .bus_type = V4L2_MBUS_CSI2_DPHY };
	struct fwnode_handle *node;
	static const u8 lanes[] = { 1, 2, 3, 4 };
	int ret;

	node = fwnode_graph_get_next_endpoint(dev_fwnode(dev), NULL);
	if (!node)
		return dev_err_probe(dev, -EINVAL, "CSI endpoint missing\n");
	ret = devm_add_action_or_reset(dev, lt_put_endpoint, node);
	if (ret)
		return ret;
	lt->sd.fwnode = node;
	ret = v4l2_fwnode_endpoint_alloc_parse(node, &ep);
	if (ret)
		return dev_err_probe(dev, ret, "invalid CSI endpoint\n");

	lt->bus = ep.bus.mipi_csi2;
	if (ep.bus_type != V4L2_MBUS_CSI2_DPHY || lt->bus.clock_lane ||
	    lt->bus.num_data_lanes != LT_LANES ||
	    memcmp(lt->bus.data_lanes, lanes, sizeof(lanes)) ||
	    ep.nr_of_link_frequencies != 2 || !ep.link_frequencies[0] ||
	    ep.link_frequencies[0] >= ep.link_frequencies[1] ||
	    ep.link_frequencies[1] > 750000000)
		ret = dev_err_probe(dev, -EINVAL, "need D-PHY lanes 1 2 3 4 and both EDID link frequencies\n");
	else {
		lt->link_rates[0] = ep.link_frequencies[0];
		lt->link_rates[1] = ep.link_frequencies[1];
		lt->link_freq = lt->link_rates[0];
	}
	v4l2_fwnode_endpoint_free(&ep);
	return ret;
}

static int lt_probe(struct i2c_client *client)
{
	struct device *dev = &client->dev;
	struct lt6911c *lt;
	struct v4l2_ctrl *ctrl;
	struct gpio_desc *reset;
	u32 index = 0;
	int ret, i;
	s64 rate;

	if (!i2c_check_functionality(client->adapter, I2C_FUNC_SMBUS_WRITE_BYTE_DATA |
						     I2C_FUNC_SMBUS_READ_I2C_BLOCK))
		return -EOPNOTSUPP;
	lt = devm_kzalloc(dev, sizeof(*lt), GFP_KERNEL);
	if (!lt)
		return -ENOMEM;
	lt->client = client;
	v4l2_i2c_subdev_init(&lt->sd, client, &lt_ops);
	ret = lt_init_modes(lt);
	if (ret)
		return ret;
	ret = lt_parse_endpoint(lt);
	if (ret)
		return ret;

	reset = devm_gpiod_get(dev, "reset", GPIOD_OUT_HIGH);
	if (IS_ERR(reset))
		return dev_err_probe(dev, PTR_ERR(reset), "cannot acquire reset\n");
	lt->reset = reset;
	msleep(30);
	gpiod_set_value_cansleep(reset, 0);
	msleep(500);
	for (i = 0; i < 15; i++) {
		ret = lt_identify(lt);
		if (!ret)
			break;
		msleep(200);
	}
	if (ret)
		return dev_err_probe(dev, ret, "LT6911C ID mismatch or I2C failure\n");

	mutex_init(&lt->lock);
	INIT_DELAYED_WORK(&lt->poll, lt_poll);
	device_property_read_u32(dev, RKMODULE_CAMERA_MODULE_INDEX, &index);
	/* OneKVM's existing CSI bridge discovery recognizes the tc358743
	 * subdevice token.  Keep the real LT6911C identity in the same name while
	 * exposing that compatibility token. */
	snprintf(lt->sd.name, sizeof(lt->sd.name),
		 "m%02u_b_tc358743_lt6911c %s", index, dev_name(dev));
	lt->sd.flags |= V4L2_SUBDEV_FL_HAS_DEVNODE | V4L2_SUBDEV_FL_HAS_EVENTS;
	/* RKCIF locates the terminal subdev by its camera sensor entity type. */
	lt->sd.entity.function = MEDIA_ENT_F_CAM_SENSOR;
	lt->pad.flags = MEDIA_PAD_FL_SOURCE;
	ret = media_entity_pads_init(&lt->sd.entity, 1, &lt->pad);
	if (ret)
		return ret;

	v4l2_ctrl_handler_init(&lt->controls, 4);
	ctrl = v4l2_ctrl_new_int_menu(&lt->controls, NULL, V4L2_CID_LINK_FREQ,
				      0, 0, &lt->link_freq);
	if (ctrl)
		ctrl->flags |= V4L2_CTRL_FLAG_READ_ONLY;
	lt->link_ctrl = ctrl;
	rate = lt->link_freq * 2 * LT_LANES / 16;
	ctrl = v4l2_ctrl_new_std(&lt->controls, NULL, V4L2_CID_PIXEL_RATE,
				 rate, rate, 1, rate);
	if (ctrl)
		ctrl->flags |= V4L2_CTRL_FLAG_READ_ONLY;
	lt->rate_ctrl = ctrl;
	lt->hblank = v4l2_ctrl_new_std(&lt->controls, NULL, V4L2_CID_HBLANK,
					280, 280, 1, 280);
	lt->vblank = v4l2_ctrl_new_std(&lt->controls, NULL, V4L2_CID_VBLANK,
					45, 45, 1, 45);
	if (lt->hblank)
		lt->hblank->flags |= V4L2_CTRL_FLAG_READ_ONLY;
	if (lt->vblank)
		lt->vblank->flags |= V4L2_CTRL_FLAG_READ_ONLY;
	ret = lt->controls.error;
	if (ret)
		goto cleanup;
	lt->sd.ctrl_handler = &lt->controls;

	/* Keep a format available to RKCIF even when HDMI is disconnected. */
	lt->timings = (struct v4l2_dv_timings)V4L2_DV_BT_CEA_1920X1080P60;
	lt->signal_error = -ENOLINK;
	lt->retry_after = jiffies;
	lt->quiet_until = jiffies;
	mutex_lock(&lt->lock);
	lt_update(lt);
	mutex_unlock(&lt->lock);
	atomic_inc(&lt_instances);
	ret = v4l2_async_register_subdev_sensor(&lt->sd);
	if (ret) {
		atomic_dec(&lt_instances);
		goto cleanup;
	}
	dev_info(dev, "LT6911C ID 0x%04x, CSI-2 4 lanes, link %lld Hz\n",
		 LT_ID, lt->link_freq);
	schedule_delayed_work(&lt->poll, msecs_to_jiffies(LT_POLL_MS));
	return 0;

cleanup:
	v4l2_ctrl_handler_free(&lt->controls);
	media_entity_cleanup(&lt->sd.entity);
	return ret;
}

static void lt_remove(struct i2c_client *client)
{
	struct v4l2_subdev *sd = i2c_get_clientdata(client);
	struct lt6911c *lt = to_lt(sd);

	cancel_delayed_work_sync(&lt->poll);
	v4l2_async_unregister_subdev(sd);
	atomic_dec(&lt_instances);
	v4l2_ctrl_handler_free(&lt->controls);
	media_entity_cleanup(&sd->entity);
}

static const struct of_device_id lt_of_match[] = {
	{ .compatible = "lontium,lt6911c" },
	{}
};
MODULE_DEVICE_TABLE(of, lt_of_match);

static const struct i2c_device_id lt_ids[] = {
	{ "lt6911c", 0 },
	{}
};
MODULE_DEVICE_TABLE(i2c, lt_ids);

static struct i2c_driver lt_driver = {
	.driver = {
		.name = "lt6911c",
		.of_match_table = lt_of_match,
	},
	.probe_new = lt_probe,
	.remove = lt_remove,
	.id_table = lt_ids,
};

static int __init lt_driver_init(void)
{
	int ret;

#if IS_ENABLED(CONFIG_KPROBES)
	ret = register_kretprobe(&lt_rkcif_set_fmt_rp);
	if (ret) {
		pr_warn("rkcif default-format compatibility hook unavailable: %d\n", ret);
	} else {
		lt_rkcif_set_fmt_hooked = true;
		pr_info("rkcif default-format compatibility hook enabled\n");
	}
	ret = register_kretprobe(&lt_rkcif_s_fmt_rp);
	if (ret) {
		pr_warn("rkcif S_FMT compatibility hook unavailable: %d\n", ret);
	} else {
		lt_rkcif_s_fmt_hooked = true;
		pr_info("rkcif S_FMT compatibility hook enabled\n");
	}
	ret = register_kretprobe(&lt_rkcif_try_fmt_rp);
	if (ret) {
		pr_warn("rkcif TRY_FMT compatibility hook unavailable: %d\n", ret);
	} else {
		lt_rkcif_try_fmt_hooked = true;
		pr_info("rkcif TRY_FMT compatibility hook enabled\n");
	}
	ret = register_kretprobe(&lt_rkcif_g_fmt_rp);
	if (ret) {
		pr_warn("rkcif G_FMT compatibility hook unavailable: %d\n", ret);
	} else {
		lt_rkcif_g_fmt_hooked = true;
		pr_info("rkcif G_FMT compatibility hook enabled\n");
	}
#endif
	ret = i2c_add_driver(&lt_driver);
	if (ret) {
#if IS_ENABLED(CONFIG_KPROBES)
		if (lt_rkcif_set_fmt_hooked)
			unregister_kretprobe(&lt_rkcif_set_fmt_rp);
		if (lt_rkcif_s_fmt_hooked)
			unregister_kretprobe(&lt_rkcif_s_fmt_rp);
		if (lt_rkcif_try_fmt_hooked)
			unregister_kretprobe(&lt_rkcif_try_fmt_rp);
		if (lt_rkcif_g_fmt_hooked)
			unregister_kretprobe(&lt_rkcif_g_fmt_rp);
#endif
		return ret;
	}
	return 0;
}

static void __exit lt_driver_exit(void)
{
	i2c_del_driver(&lt_driver);
#if IS_ENABLED(CONFIG_KPROBES)
	if (lt_rkcif_set_fmt_hooked)
		unregister_kretprobe(&lt_rkcif_set_fmt_rp);
	if (lt_rkcif_s_fmt_hooked)
		unregister_kretprobe(&lt_rkcif_s_fmt_rp);
	if (lt_rkcif_try_fmt_hooked)
		unregister_kretprobe(&lt_rkcif_try_fmt_rp);
	if (lt_rkcif_g_fmt_hooked)
		unregister_kretprobe(&lt_rkcif_g_fmt_rp);
#endif
}

module_init(lt_driver_init);
module_exit(lt_driver_exit);

MODULE_DESCRIPTION("LT6911C HDMI to four-lane CSI-2 bridge for Radxa ZERO 3");
MODULE_LICENSE("GPL");
MODULE_VERSION("0.6");
