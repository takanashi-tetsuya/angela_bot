"""Private helper for the system Python's GStreamer bindings. No model or network access."""
import json
import math
import os
import struct
import sys

import numpy as np


HEADER = struct.Struct("!8I")


def rectangle(rect):
    if not isinstance(rect, (tuple, list)) or len(rect) != 4 or any(
        type(v) not in (float, int) or not math.isfinite(v) for v in rect
    ):
        raise ValueError("Expected normalized x,y,width,height")
    x, y, w, h = rect
    if min(x, y) < 0 or min(w, h) <= 0 or x + w > 1.0000000001 or y + h > 1.0000000001:
        raise ValueError("Privacy rectangle outside source")
    return tuple(map(float, rect))


def project(image, region, exclusions):
    """Nearest-neighbor sampling avoids blending excluded pixels across mask boundaries."""
    h, w = image.shape[:2]
    x, y, rw, rh = region
    left, top = math.ceil(x * w), math.ceil(y * h)
    right, bottom = min(w, math.floor((x + rw) * w)), min(h, math.floor((y + rh) * h))
    cw, ch = right - left, bottom - top
    if min(cw, ch) < 1:
        raise ValueError("Selected region contains no whole pixels")
    scale = min(1.0, 320 / cw, 180 / ch)
    outw, outh = max(1, int(cw * scale)), max(1, int(ch * scale))
    cols = left + ((np.arange(outw) + 0.5) * cw / outw).astype(int)
    rows = top + ((np.arange(outh) + 0.5) * ch / outh).astype(int)
    sample = image[rows[:, None], cols]
    for x, y, rw, rh in exclusions:
        # Round outwards so both edges of each redaction are private.
        xs = (cols >= math.floor(x * w)) & (cols < math.ceil((x + rw) * w))
        ys = (rows >= math.floor(y * h)) & (rows < math.ceil((y + rh) * h))
        sample[np.ix_(ys, xs)] = 0
    return sample, (w, h, left, top, cw, ch)


def run(fd, node, region, exclusions):
    import gi
    gi.require_version("Gst", "1.0")
    gi.require_version("GstVideo", "1.0")
    from gi.repository import Gst, GstVideo

    if fd < 3 or not 0 < node < 2**32 - 1:
        raise ValueError("Expected a restricted portal remote and selected stream")
    os.fstat(fd)
    Gst.init(None)
    pipeline = Gst.parse_launch("pipewiresrc name=source ! videorate drop-only=true max-rate=1 "
                                "! videoconvert ! video/x-raw,format=RGB ! appsink name=frames "
                                "max-buffers=1 drop=true sync=false enable-last-sample=false")
    source = pipeline.get_by_name("source")
    source.set_property("fd", fd)
    source.set_property("path", str(node))
    # Some compositors emit buffers only on damage. Ask the granted stream
    # to repeat its current surface so a manual look also works on a still UI.
    if source.find_property("keepalive-time"):
        source.set_property("keepalive-time", 2000)
    sink = pipeline.get_by_name("frames")
    output = sys.stdout.buffer
    try:
        if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError("Cannot start selected PipeWire stream")
        output.write(b"ready\n")
        output.flush()
        while sys.stdin.buffer.read(1) == b"F":
            sample = sink.emit("try-pull-sample", 2 * Gst.SECOND)
            if sample is None:
                bus = pipeline.get_bus()
                if sink.get_property("eos") or bus.pop_filtered(Gst.MessageType.ERROR | Gst.MessageType.EOS):
                    return 1
                output.write(HEADER.pack(*([0] * 8)))
                output.flush()
                continue
            info = GstVideo.VideoInfo.new_from_caps(sample.get_caps())
            if not info or not 0 < info.width <= 16384 or not 0 < info.height <= 16384:
                raise ValueError("Invalid video frame dimensions")
            buf = sample.get_buffer()
            ok, mapping = buf.map(Gst.MapFlags.READ)
            if not ok:
                raise RuntimeError("Frame is not readable")
            try:
                layout = GstVideo.buffer_get_video_meta(buf) or info
                image = np.ndarray((info.height, info.width, 3), dtype=np.uint8, buffer=mapping.data,
                                   offset=layout.offset[0], strides=(layout.stride[0], 3, 1))
                view, crop = project(image, region, exclusions)
                del image
            finally:
                buf.unmap(mapping)
            output.write(HEADER.pack(view.shape[1], view.shape[0], *crop))
            output.write(view.tobytes())
            output.flush()
            del sample, buf, view
    finally:
        pipeline.set_state(Gst.State.NULL)
    return 0


if __name__ == "__main__":
    try:
        region = rectangle(json.loads(sys.argv[3]))
        exclusions = [rectangle(r) for r in json.loads(sys.argv[4])]
        raise SystemExit(run(int(sys.argv[1]), int(sys.argv[2]), region, exclusions))
    except (ValueError, OSError, RuntimeError):
        raise SystemExit(1)
