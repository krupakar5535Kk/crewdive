"""Optional on-device macOS Vision OCR fallback (Tier 3 of the hybrid resolver).

Uses `VNRecognizeTextRequest` with in-memory `Quartz.CGImageSourceCreateWithData`
(zero temporary screenshot files on disk) only when `pyobjc-framework-Vision`
is installed. Supports:
- Frontmost-window cropping (keeps background windows from hijacking clicks)
- One bounded `fast -> accurate` retry on explicit UI clicks only
- Idempotent non-blocking background warm-up (`warmup_ocr_async`)
- Metadata-only logging (never logs OCR'd page text)
"""

from __future__ import annotations

import io
import sys
import threading
import time
from typing import Any, Callable

try:
    import Foundation  # type: ignore
    import Quartz  # type: ignore
    import Vision  # type: ignore

    VISION_AVAILABLE = True
except Exception:
    Foundation = None  # type: ignore
    Quartz = None  # type: ignore
    Vision = None  # type: ignore
    VISION_AVAILABLE = False

DEFAULT_OCR_TIMEOUT_S = 0.60
_warmup_started = False
_warmup_lock = threading.Lock()


def vision_box_to_display_point(
    bbox: tuple[float, float, float, float],
    width: int,
    height: int,
    *,
    scale: float = 1.0,
) -> tuple[int, int]:
    """Convert Vision's normalized bottom-left `(x, y, w, h)` to top-left display coords."""
    bx, by, bw, bh = bbox
    cx_norm = max(0.0, min(1.0, float(bx) + float(bw) / 2.0))
    cy_norm = max(0.0, min(1.0, float(by) + float(bh) / 2.0))
    inv_scale = 1.0 / max(1.0, float(scale))
    logical_w = max(1.0, float(width) * inv_scale)
    logical_h = max(1.0, float(height) * inv_scale)
    px = int(round(cx_norm * logical_w))
    py = int(round((1.0 - cy_norm) * logical_h))
    px = max(0, min(int(round(logical_w)) - 1, px))
    py = max(0, min(int(round(logical_h)) - 1, py))
    return px, py


def crop_frame_to_window(
    frame_bytes: bytes,
    width: int,
    height: int,
    window_rect: tuple[int, int, int, int] | list[int] | None,
    *,
    scale: float = 1.0,
    margin: int = 12,
) -> tuple[bytes, int, int, int, int, bool]:
    """Crop image bytes in-memory to `window_rect` (logical top-left `(x, y, w, h)`).

    Returns `(bytes, offset_x_logical, offset_y_logical, crop_w_px, crop_h_px, cropped)`.
    """
    if not window_rect or len(window_rect) != 4:
        return frame_bytes, 0, 0, width, height, False
    try:
        from PIL import Image

        wx, wy, ww, wh = (int(window_rect[0]), int(window_rect[1]), int(window_rect[2]), int(window_rect[3]))
        if ww <= 16 or wh <= 16:
            return frame_bytes, 0, 0, width, height, False
        sc = max(1.0, float(scale))
        x0 = max(0, int(round((wx - margin) * sc)))
        y0 = max(0, int(round((wy - margin) * sc)))
        x1 = min(width, int(round((wx + ww + margin) * sc)))
        y1 = min(height, int(round((wy + wh + margin) * sc)))
        if x1 - x0 < 32 or y1 - y0 < 32:
            return frame_bytes, 0, 0, width, height, False
        with Image.open(io.BytesIO(frame_bytes)) as im:
            crop = im.crop((x0, y0, x1, y1)).convert("RGB")
            buf = io.BytesIO()
            crop.save(buf, "JPEG", quality=88)
        return buf.getvalue(), int(round(x0 / sc)), int(round(y0 / sc)), x1 - x0, y1 - y0, True
    except Exception:
        return frame_bytes, 0, 0, width, height, False


def _ocr_lines(
    frame_bytes: bytes,
    timeout_s: float,
    *,
    level: str = "fast",
) -> list[tuple[str, tuple[float, float, float, float]]]:
    if not VISION_AVAILABLE or not frame_bytes:
        return []
    t0 = time.monotonic()
    ns_data = Foundation.NSData.dataWithBytes_length_(frame_bytes, len(frame_bytes))
    src = Quartz.CGImageSourceCreateWithData(ns_data, None)
    if src is None:
        return []
    cg_img = Quartz.CGImageSourceCreateImageAtIndex(src, 0, None)
    if cg_img is None:
        return []
    handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(cg_img, None)
    req = Vision.VNRecognizeTextRequest.alloc().init()
    req_level = (
        Vision.VNRequestTextRecognitionLevelAccurate
        if level == "accurate"
        else Vision.VNRequestTextRecognitionLevelFast
    )
    req.setRecognitionLevel_(req_level)
    req.setUsesLanguageCorrection_(False)
    ok, _ = handler.performRequests_error_([req], None)
    if not ok or (time.monotonic() - t0) > timeout_s:
        return []
    out: list[tuple[str, tuple[float, float, float, float]]] = []
    for obs in req.results() or ():
        if (time.monotonic() - t0) > timeout_s:
            break
        top = obs.topCandidates_(1)
        if not top:
            continue
        text = str(top[0].string() or "").strip()
        if not text:
            continue
        bb = obs.boundingBox()
        out.append((text, (bb.origin.x, bb.origin.y, bb.size.width, bb.size.height)))
    return out


def warmup_ocr_async() -> None:
    """Idempotently warm up Vision OCR once on a daemon thread (never blocks startup)."""
    global _warmup_started
    if not VISION_AVAILABLE:
        return
    with _warmup_lock:
        if _warmup_started:
            return
        _warmup_started = True

    def _run() -> None:
        try:
            from PIL import Image

            buf = io.BytesIO()
            Image.new("RGB", (64, 64), (255, 255, 255)).save(buf, "JPEG")
            t0 = time.perf_counter()
            _ = _ocr_lines(buf.getvalue(), timeout_s=3.0, level="fast")
            ms = round((time.perf_counter() - t0) * 1000)
            print(f"ocr_ground status=warmup elapsed_ms={ms}", file=sys.stderr, flush=True)
        except Exception:
            pass

    threading.Thread(target=_run, name="crewdive-ocr-warmup", daemon=True).start()


def _rows_to_candidates(
    rows: list[tuple[str, tuple[float, float, float, float]]],
    crop_w: int,
    crop_h: int,
    offset_x: int,
    offset_y: int,
    scale: float,
) -> list[dict[str, Any]]:
    inv_scale = 1.0 / max(1.0, float(scale))
    logical_w = max(1.0, float(crop_w) * inv_scale)
    logical_h = max(1.0, float(crop_h) * inv_scale)
    cands: list[dict[str, Any]] = []
    for text, bbox in rows:
        _bx, _by, bw, bh = bbox
        cx, cy = vision_box_to_display_point(bbox, crop_w, crop_h, scale=scale)
        cw = max(4, int(round(float(bw) * logical_w)))
        ch = max(4, int(round(float(bh) * logical_h)))
        cands.append(
            {
                "role": "AXStaticText",
                "label": text,
                "x": max(0, offset_x + cx - cw // 2),
                "y": max(0, offset_y + cy - ch // 2),
                "w": cw,
                "h": ch,
                "ocr": True,
            }
        )
    return cands


def find_text_via_ocr(
    target: str,
    frame_jpeg: bytes | None,
    width: int,
    height: int,
    *,
    scale: float = 1.0,
    timeout_s: float = DEFAULT_OCR_TIMEOUT_S,
    level: str = "fast",
    window_rect: tuple[int, int, int, int] | list[int] | None = None,
    allow_accurate_retry: bool = False,
    scorer: Callable[[str, list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Locate a spoken target on screen via on-device macOS Vision OCR.

    Optionally crops to `window_rect` and retries once with `accurate` on
    explicit UI click misses when `allow_accurate_retry=True` and budget remains.
    Never logs recognized page text.
    """
    if not VISION_AVAILABLE or not target or not frame_jpeg or width <= 0 or height <= 0:
        return None
    t0 = time.monotonic()
    img_bytes, ox, oy, cw, ch, cropped = crop_frame_to_window(
        frame_jpeg, width, height, window_rect, scale=scale
    )

    def _run_pass(pass_level: str, budget: float) -> dict[str, Any]:
        try:
            rows = _ocr_lines(img_bytes, timeout_s=max(0.10, budget), level=pass_level)
        except Exception:
            return {"status": "miss"}
        if not rows:
            return {"status": "miss"}
        cands = _rows_to_candidates(rows, cw, ch, ox, oy, scale)
        if scorer is None:
            from .live.resolve import resolve_ax_candidates

            return resolve_ax_candidates(target, cands)
        return scorer(target, cands)

    mode_used = f"crop+{level}" if cropped else level
    res = _run_pass(level, timeout_s)
    elapsed = time.monotonic() - t0
    if (
        res.get("status") == "miss"
        and allow_accurate_retry
        and level == "fast"
        and (timeout_s - elapsed) >= 0.15
    ):
        mode_used = "crop+accurate" if cropped else "accurate"
        res = _run_pass("accurate", max(0.35, timeout_s - elapsed))

    ms = round((time.monotonic() - t0) * 1000)
    if res.get("status") == "match":
        from .mac_control import is_sensitive_ax

        cand = res["candidate"]
        sensitive = is_sensitive_ax(cand)
        if sensitive:
            res = dict(res, sensitive=True)
        print(
            f"ocr_ground status=match ocr_mode={mode_used} match_len={len(str(cand.get('label') or ''))} "
            f"score={res.get('score', 0.0):.2f} sensitive={sensitive} elapsed_ms={ms}",
            file=sys.stderr,
            flush=True,
        )
        return res
    if res.get("status") == "ambiguous":
        print(
            f"ocr_ground status=ambiguous ocr_mode={mode_used} count={len(res.get('choices') or ())} elapsed_ms={ms}",
            file=sys.stderr,
            flush=True,
        )
        return res
    print(f"ocr_ground status=miss ocr_mode={mode_used} elapsed_ms={ms}", file=sys.stderr, flush=True)
    return None
