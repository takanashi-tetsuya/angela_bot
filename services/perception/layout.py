"""Conservative geometry-only observations when the local multimodal model is unavailable."""
import numpy as np
from .world import Detection, FULL


def layout_regions(pixels, *, changed):
    h, w = pixels.shape[:2]
    if min(h,w) >= 24:
        # A bar chart candidate needs four isolated vertical runs of different
        # heights ending on a shared baseline. Text and icons rarely satisfy this.
        chroma = pixels.max(axis=2).astype(np.int16)-pixels.min(axis=2)
        mask = chroma >= 65
        run = np.zeros(w,np.int32)
        best = None
        for y in range(h):
            run = (run+1)*mask[y]
            bottom_edge = ~mask[y+1] if y+1 < h else np.ones(w,bool)
            columns = (run >= max(5,h//20)) & bottom_edge
            edges = np.diff(np.pad(columns.astype(np.int8),1))
            starts, ends = np.where(edges==1)[0], np.where(edges==-1)[0]
            bars = [(a,b,int(np.median(run[a:b]))) for a,b in zip(starts,ends) if 3 <= b-a <= w//4]
            if not (4 <= len(bars) <= 20):
                continue
            widths = [b-a for a,b,_ in bars]
            heights = [length for _,_,length in bars]
            steps = np.diff([a for a,_,_ in bars])
            if max(widths)>1.5*min(widths) or max(steps)>1.5*min(steps) or max(heights)-min(heights)<h*.08:
                continue
            bounds = (int(bars[0][0])/w,(y+1-max(heights))/h,int(bars[-1][1])/w,(y+1)/h)
            if best is None or len(bars)>best[0]:
                best = len(bars), bounds
        if best:
            # Below the threshold for a spoken chart identification.
            return [Detection("chart", best[1], .62, "bars")]
    return [Detection("panel", FULL, .51)] if changed else []
