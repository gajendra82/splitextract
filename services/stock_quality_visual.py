"""October/November visual metrics (copied from quality assess_quality)."""
from __future__ import annotations

def visual_metrics(bgr) -> dict:
    """Resolution-normalised photo metrics. Coordinates are normalised 0-1."""
    import cv2
    import numpy as np

    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    height, width = gray.shape[:2]
    brightness = float(gray.mean())
    dark_pct = float((gray < 45).mean() * 100.0)
    std = float(gray.std())

    # Glare: near-clipped blobs that are not the paper background.
    median = float(np.median(gray))
    glare_rects = []
    if median >= 242:
        glare_pct = 0.0
    else:
        threshold = min(254, max(248, int(round(median + 22))))
        mask = (gray >= threshold).astype(np.uint8) * 255
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        count, labels, stats, _ = cv2.connectedComponentsWithStats((mask > 0).astype(np.uint8), 8)
        keep = np.zeros((height, width), np.uint8)
        page_area = float(height * width)
        for index in range(1, count):
            area = float(stats[index, cv2.CC_STAT_AREA])
            if area < 0.003 * page_area or area > 0.45 * page_area:
                continue
            x, y, w, h = (int(stats[index, i]) for i in range(4))
            keep[labels == index] = 255
            glare_rects.append(
                [round(x / width, 4), round(y / height, 4), round(w / width, 4), round(h / height, 4)]
            )
        glare_pct = float((keep > 0).mean() * 100.0)
        glare_rects = glare_rects[:8]

    # Illumination grid.
    cells = []
    dark_rects = []
    for row in range(6):
        for col in range(6):
            y0, y1 = int(row * height / 6), int((row + 1) * height / 6)
            x0, x1 = int(col * width / 6), int((col + 1) * width / 6)
            cell_mean = float(gray[y0:y1, x0:x1].mean())
            cells.append(cell_mean)
            if cell_mean < 70:
                dark_rects.append(
                    [
                        round(x0 / width, 4),
                        round(y0 / height, 4),
                        round((x1 - x0) / width, 4),
                        round((y1 - y0) / height, 4),
                    ]
                )
    cell_arr = np.array(cells, dtype=np.float64)
    uneven_std = float(cell_arr.std())
    uneven_range = float(cell_arr.max() - cell_arr.min())
    min_cell = float(cell_arr.min())

    # Blur on a short-side of 700 so scores compare across resolutions.
    short = min(height, width)
    if short > 700:
        blur_scale = 700.0 / short
        small = cv2.resize(
            gray,
            (max(1, int(round(width * blur_scale))), max(1, int(round(height * blur_scale)))),
            interpolation=cv2.INTER_AREA,
        )
    else:
        small = gray
    background = cv2.GaussianBlur(small, (0, 0), 9)
    text_mask = (background.astype(np.int16) - small.astype(np.int16)) > 16
    lap = cv2.Laplacian(small, cv2.CV_64F)
    if int(text_mask.sum()) > 150:
        blur = float(lap[text_mask].var())
    else:
        blur = float(lap.var())

    # Ink for blur/blank, and a darker mask for real glyphs (ignores carpet texture).
    background_full = cv2.GaussianBlur(gray, (0, 0), 13)
    diff = background_full.astype(np.int16) - gray.astype(np.int16)
    ink = (diff > 30).astype(np.uint8)
    ink = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
    ink_frac = float(ink.mean())
    dark = ((diff > 35) & (gray < 110)).astype(np.uint8)
    dark = cv2.morphologyEx(dark, cv2.MORPH_OPEN, np.ones((2, 2), np.uint8))
    count, _, stats, _ = cv2.connectedComponentsWithStats(dark, 8)
    cuts = {"L": 0, "R": 0, "T": 0, "B": 0}
    heights = []
    centers_x = []
    centers_y = []
    for index in range(1, count):
        x, y, w, h, area = (int(v) for v in stats[index])
        if h < 8 or h > min(80, int(height * 0.06)):
            continue
        if w > int(width * 0.20) or w < 3 or area < 16:
            continue
        aspect = w / max(h, 1)
        if aspect > 5 or aspect < 0.15:
            continue
        heights.append(h)
        centers_x.append(x + w / 2.0)
        centers_y.append(y + h / 2.0)
        if x <= 2:
            cuts["L"] += 1
        if y <= 2:
            cuts["T"] += 1
        if x + w >= width - 2:
            cuts["R"] += 1
        if y + h >= height - 2:
            cuts["B"] += 1
    edge_gap = {"L": None, "R": None, "T": None, "B": None}
    if len(centers_x) >= 12:
        xs = np.array(centers_x, dtype=np.float64)
        ys = np.array(centers_y, dtype=np.float64)
        edge_gap = {
            "L": round(float(np.percentile(xs, 5)) / width, 4),
            "R": round(float(width - np.percentile(xs, 95)) / width, 4),
            "T": round(float(np.percentile(ys, 5)) / height, 4),
            "B": round(float(height - np.percentile(ys, 95)) / height, 4),
        }

    # Table grid.
    binary = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 31, 15)
    horiz_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (max(24, width // 16), 1))
    vert_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(24, height // 16)))
    horizontal = cv2.morphologyEx(binary, cv2.MORPH_OPEN, horiz_kernel)
    vertical = cv2.morphologyEx(binary, cv2.MORPH_OPEN, vert_kernel)
    h_count = max(0, cv2.connectedComponents(horizontal)[0] - 1)
    v_count = max(0, cv2.connectedComponents(vertical)[0] - 1)
    table = bool(h_count >= 4 and v_count >= 2)

    # Skew and perspective from long edges.
    edges = cv2.Canny(gray, 60, 180)
    lines = cv2.HoughLinesP(
        edges,
        1,
        np.pi / 180.0,
        threshold=max(50, min(height, width) // 8),
        minLineLength=max(30, min(height, width) // 6),
        maxLineGap=12,
    )
    skew = None
    perspective = None
    kept_lines = []
    if lines is not None:
        skews = []
        horizontal = []
        for raw in lines:
            coords = raw[0] if getattr(raw, "shape", ()) != () and len(raw) == 1 else raw
            try:
                x1, y1, x2, y2 = (int(v) for v in list(coords)[:4])
            except (TypeError, ValueError):
                continue
            angle = float(np.degrees(np.arctan2(float(y2 - y1), float(x2 - x1))))
            candidates = (angle, angle - 90.0, angle + 90.0)
            skews.append(min(candidates, key=lambda item: abs(item)))
            length = float(np.hypot(x2 - x1, y2 - y1))
            kept_lines.append((length, x1, y1, x2, y2))
            folded = angle
            if folded > 90:
                folded -= 180
            if folded < -90:
                folded += 180
            if abs(folded) <= 35:
                horizontal.append((folded, (y1 + y2) / 2.0))
        if skews:
            skew = float(np.median(np.array(skews, dtype=np.float64)))
        if len(horizontal) >= 6:
            horizontal.sort(key=lambda item: item[1])
            third = max(1, len(horizontal) // 3)
            top = float(np.median([item[0] for item in horizontal[:third]]))
            bottom = float(np.median([item[0] for item in horizontal[-third:]]))
            perspective = abs(top - bottom)
        kept_lines.sort(reverse=True)
    line_marks = []
    for _, x1, y1, x2, y2 in kept_lines[:6]:
        line_marks.append(
            [round(x1 / width, 4), round(y1 / height, 4), round(x2 / width, 4), round(y2 / height, 4)]
        )

    cc_height = None
    if len(heights) >= 8:
        cc_height = float(np.median(np.array(heights, dtype=np.float64)))

    blank = False
    if std < 10 and (brightness > 235 or brightness < 18):
        blank = True
    elif ink_frac < 0.0015 and std < 18:
        blank = True

    return {
        "brightness": brightness,
        "glare_pct": glare_pct,
        "dark_pct": dark_pct,
        "uneven_std": uneven_std,
        "uneven_range": uneven_range,
        "min_cell": min_cell,
        "blur": blur,
        "cut": cuts,
        "edge_gap": edge_gap,
        "table": table,
        "skew": skew,
        "perspective": perspective,
        "cc_height": cc_height,
        "blank": blank,
        "ink_frac": ink_frac,
        "marks": {"glare_rects": glare_rects, "dark_rects": dark_rects[:10], "lines": line_marks},
    }
