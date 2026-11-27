"""Corroborate coarse model boxes using visually separate rectangular desktop surfaces."""
from collections import deque
from dataclasses import replace

import numpy as np

from .world import overlap


def _surfaces(pixels):
    # Bound work even if a caller supplies a larger crop than the portal thumbnail.
    row_step = max(1, (pixels.shape[0] + 179) // 180)
    col_step = max(1, (pixels.shape[1] + 319) // 320)
    image = pixels[::row_step, ::col_step]
    h, w = image.shape[:2]
    if min(h, w) < 12:
        return []
    border = np.concatenate((image[0], image[-1], image[:, 0], image[:, -1]))
    background = np.median(border, axis=0)
    if np.mean(np.abs(border - background).max(axis=1) <= 16) < .70:
        return []
    foreground = np.abs(image - background).max(axis=2) > 16
    # Connect horizontal pixel runs on adjacent rows, visiting each run once.
    rows = []
    for line in foreground:
        edges = np.diff(np.pad(line.astype(np.int8), 1))
        rows.append(dict(zip(np.flatnonzero(edges == 1).tolist(), np.flatnonzero(edges == -1).tolist())))
    boxes = []
    for y, row in enumerate(rows):
        while row:
            a, b = row.popitem()
            todo = deque([(y, a, b)])
            x0, x1, y0, y1, area = a, b, y, y + 1, 0
            while todo:
                r, left, right = todo.popleft()
                area += right - left
                x0, x1 = min(x0, left), max(x1, right)
                y0, y1 = min(y0, r), max(y1, r + 1)
                for other in (r - 1, r + 1):
                    if not 0 <= other < h:
                        continue
                    neighbors = [start for start, end in rows[other].items() if start < right and left < end]
                    for start in neighbors:
                        todo.append((other, start, rows[other].pop(start)))
            # A geometric correction needs a substantial, filled, nonuniform
            # panel, distinct from icons, text runs and solid privacy masks.
            rect_area = (x1 - x0) * (y1 - y0)
            if (not .045 * h * w <= rect_area <= .90 * h * w or area < .85 * rect_area
                    or image[y0:y1, x0:x1].std(axis=(0, 1)).max() < 8):
                continue
            boxes.append((x0 / w, y0 / h, x1 / w, y1 / h))
    return boxes


def corroborate(pixels, detections):
    """Snap mutually unique, overlapping model hypotheses to observed edges."""
    if not detections:
        return []
    boxes = _surfaces(pixels)
    if len(detections) == 1 and not boxes:
        d = detections[0]
        left, top, right, bottom = d.bounds
        return [replace(d, localized=(right - left) * (bottom - top) >= .72)]
    scores = [[overlap(d.bounds, r) for r in boxes] for d in detections]
    answer = []
    for index, d in enumerate(detections):
        ranked = sorted(enumerate(scores[index]), key=lambda item: item[1], reverse=True)
        if ranked:
            panel, score = ranked[0]
            second = ranked[1][1] if len(ranked) > 1 else 0.
            other_scores = [row for j, row in enumerate(scores) if j != index]
            runner_up = max([second] + [row[panel] for row in other_scores])
            sufficient_overlap = score >= (.18 if len(boxes) >= 2 else .55)
            shared = any(row[panel] >= .18 and row[panel] == max(row) for row in other_scores)
            if sufficient_overlap and not shared and score - runner_up >= .10:
                answer.append(replace(d, bounds=boxes[panel]))
                continue
        answer.append(replace(d, localized=False))
    return answer
