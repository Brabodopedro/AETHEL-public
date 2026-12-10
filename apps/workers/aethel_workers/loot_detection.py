from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aethel_shared.settings import Settings

logger = logging.getLogger(__name__)


def detect_loot_events(
    video_path: Path,
    *,
    settings: "Settings",
    video_duration: float | None = None,
) -> list[dict]:
    """
    Scan *video_path* for frames with significant red-item presence in the
    right screen region (loot UI area) and return a list of merged loot event dicts.

    Returns an empty list if:
    - OpenCV is not installed
    - The video file does not exist
    - ``settings.loot_red_item_detection_enabled`` is False

    Each returned dict has the shape::

        {
            "type": "red_item_loot",
            "timestamp": float,          # seconds of peak confidence frame
            "confidence": float,         # 0–1
            "red_area_ratio": float,     # fraction of ROI covered by red pixels
            "stable_frames": int,        # raw detections merged into this event
            "region": "right",
            "bbox": [x, y, w, h],        # in full-frame coordinates
            "recommended_start": float,
            "recommended_end": float,
            "crop_mode": "right_focus",
        }
    """
    if not settings.loot_red_item_detection_enabled:
        return []

    if not video_path.exists():
        logger.warning("detect_loot_events: video not found at %s", video_path)
        return []

    try:
        import cv2
        import numpy as np  # noqa: F401
    except ImportError:
        logger.warning(
            "detect_loot_events: opencv-python-headless not installed; "
            "skipping loot detection for %s",
            video_path,
        )
        return []

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        logger.warning("detect_loot_events: could not open %s", video_path)
        return []

    debug_enabled: bool = getattr(settings, "loot_debug_frames_enabled", False)
    debug_dir: Path | None = None
    if debug_enabled:
        debug_dir = Path(
            str(getattr(settings, "loot_debug_frames_dir", "/tmp/loot_debug"))
        )
        try:
            debug_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            logger.warning(
                "detect_loot_events: could not create debug dir %s", debug_dir
            )
            debug_dir = None

    merge_gap = float(getattr(settings, "loot_event_merge_seconds", 20.0))
    min_stable = int(getattr(settings, "loot_min_stable_frames", 1))

    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        duration = video_duration or (total_frames / fps if total_frames > 0 else 0.0)

        sample_step = max(1, int(fps * settings.loot_sample_interval_seconds))
        raw_events: list[dict] = []
        debug_frame_count = 0

        frame_idx = 0
        while True:
            ret, frame = cap.read()
            if not ret:
                break

            if frame_idx % sample_step == 0:
                event = _analyze_frame(
                    frame,
                    frame_idx=frame_idx,
                    fps=fps,
                    duration=duration,
                    settings=settings,
                )
                if event is not None:
                    raw_events.append(event)
                    if debug_dir is not None and debug_frame_count < 30:
                        try:
                            debug_path = (
                                debug_dir / f"{video_path.stem}_f{frame_idx:06d}"
                                f"_t{event['timestamp']:.1f}"
                                f"_conf{event['confidence']:.2f}.jpg"
                            )
                            cv2.imwrite(str(debug_path), _annotate_frame(frame, event))
                            debug_frame_count += 1
                        except Exception:
                            pass

            frame_idx += 1

    finally:
        cap.release()

    merged = _merge_events(raw_events, merge_gap=merge_gap)
    if min_stable > 1:
        merged = [e for e in merged if e.get("stable_frames", 1) >= min_stable]

    logger.info(
        "detect_loot_events: video=%s raw_events=%d merged=%d duration=%.1fs "
        "debug_frames=%d",
        video_path.name,
        len(raw_events),
        len(merged),
        duration,
        debug_frame_count if debug_enabled else 0,
    )
    return merged


def _analyze_frame(
    frame,
    *,
    frame_idx: int,
    fps: float,
    duration: float,
    settings: "Settings",
) -> dict | None:
    """Analyse a single frame; return a loot event dict or None."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None

    h, w = frame.shape[:2]
    timestamp = frame_idx / fps

    # Configurable ROI — right side of screen where loot UI appears
    x_start = int(settings.loot_right_region_x_start * w)
    x_end = int(settings.loot_right_region_x_end * w)
    y_start = int(getattr(settings, "loot_right_region_y_start", 0.10) * h)
    y_end = int(getattr(settings, "loot_right_region_y_end", 0.90) * h)
    roi = frame[y_start:y_end, x_start:x_end]

    if roi.size == 0:
        return None

    roi_h, roi_w = roi.shape[:2]
    roi_area = float(roi_h * roi_w)

    # Two HSV red masks — hue wraps at 180°; S≥120 and V≥70 exclude dark/grey
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    mask_low = cv2.inRange(hsv, np.array([0, 120, 70]), np.array([10, 255, 255]))
    mask_high = cv2.inRange(hsv, np.array([170, 120, 70]), np.array([180, 255, 255]))
    red_mask = cv2.bitwise_or(mask_low, mask_high)

    contours, _ = cv2.findContours(red_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    min_red_area_ratio = float(getattr(settings, "loot_min_red_area_ratio", 0.001))
    min_contour_area = roi_area * min_red_area_ratio * 0.5
    max_contour_area = roi_area * 0.25  # >25% = background/inventory, not an item

    significant_contours = [
        c for c in contours if _is_valid_contour(c, min_contour_area, max_contour_area)
    ]
    if not significant_contours:
        return None

    total_red_area = sum(cv2.contourArea(c) for c in significant_contours)
    red_area_ratio = total_red_area / roi_area

    if red_area_ratio < min_red_area_ratio:
        return None

    # Confidence: 12% ROI coverage = full confidence (1.0)
    confidence = min(1.0, red_area_ratio / 0.12)

    if confidence < settings.loot_min_confidence:
        return None

    largest = max(significant_contours, key=cv2.contourArea)
    bx, by, bw, bh = cv2.boundingRect(largest)
    bbox = [x_start + bx, y_start + by, bw, bh]

    pre_roll = float(settings.loot_pre_roll_seconds)
    post_roll = float(settings.loot_post_roll_seconds)

    return {
        "type": "red_item_loot",
        "timestamp": round(timestamp, 3),
        "confidence": round(float(confidence), 4),
        "red_area_ratio": round(float(red_area_ratio), 6),
        "stable_frames": 1,
        "region": "right",
        "bbox": bbox,
        "recommended_start": round(max(0.0, timestamp - pre_roll), 3),
        "recommended_end": round(
            min(duration, timestamp + post_roll) if duration else timestamp + post_roll,
            3,
        ),
        "crop_mode": settings.loot_vertical_crop_mode,
    }


def _is_valid_contour(contour, min_area: float, max_area: float) -> bool:
    """
    Return True if *contour* represents a plausible red-item region.

    Filters out:
    - Tiny noise (< min_area)
    - Full-background blobs (> max_area)
    - Highly elongated strips: health bars, armor bars, horizontal UI strips
    """
    try:
        import cv2
    except ImportError:
        return False

    area = cv2.contourArea(contour)
    if area < min_area or area > max_area:
        return False

    x, y, bw, bh = cv2.boundingRect(contour)
    if bw > 0 and bh > 0:
        aspect_ratio = bw / bh
        # Wider than 7:1 → health/armor/progress bar
        # Taller than 1:7 → ammo or vertical strip
        if aspect_ratio > 7.0 or aspect_ratio < 0.143:
            return False

    return True


def _annotate_frame(frame, event: dict):
    """Draw bbox + label on a copy of *frame* for debug output."""
    try:
        import cv2

        out = frame.copy()
        bx, by, bw, bh = event["bbox"]
        cv2.rectangle(out, (bx, by), (bx + bw, by + bh), (0, 0, 255), 2)
        label = (
            f"conf={event['confidence']:.2f} "
            f"area={event.get('red_area_ratio', 0):.4f}"
        )
        cv2.putText(
            out,
            label,
            (bx, max(by - 6, 12)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.55,
            (0, 255, 0),
            1,
        )
        return out
    except Exception:
        return frame


def _merge_events(events: list[dict], *, merge_gap: float) -> list[dict]:
    """
    Merge loot events within *merge_gap* seconds of each other.

    Tracks ``stable_frames`` (sum of raw detections merged into the cluster).
    Keeps the peak-confidence frame's timestamp, bbox, and red_area_ratio.
    """
    if not events:
        return []

    sorted_events = sorted(events, key=lambda e: e["timestamp"])
    merged: list[dict] = []
    current = dict(sorted_events[0])

    for event in sorted_events[1:]:
        gap = event["timestamp"] - current["timestamp"]
        if gap <= merge_gap:
            current["stable_frames"] = current.get("stable_frames", 1) + 1
            current["recommended_end"] = max(
                current["recommended_end"], event["recommended_end"]
            )
            current["recommended_start"] = min(
                current["recommended_start"], event["recommended_start"]
            )
            if event["confidence"] > current["confidence"]:
                current["confidence"] = event["confidence"]
                current["timestamp"] = event["timestamp"]
                current["bbox"] = event["bbox"]
                current["red_area_ratio"] = event["red_area_ratio"]
        else:
            merged.append(current)
            current = dict(event)

    merged.append(current)
    return merged
