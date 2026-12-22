"""Optional on-device macOS Vision OCR fallback (Tier 3 of the hybrid resolver).

Uses `VNRecognizeTextRequest` only when `pyobjc-framework-Vision` is already
importable in the active Python environment. When absent, cleanly acts as a
no-op returning `None` so AX + cloud vision continue uninterrupted.

Never logs OCR'd page content — only `<match_len=N> score=<0.xx> elapsed_ms=<n>`.
"""

from __future__ import annotations

import sys
import time
from typing import Any, Callable

try:
    import Foundation  # type: ignore
    import Vision  # type: ignore

    VISION_AVAILABLE = True
except Exception:
    Foundation = None  # type: ignore
    Vision = None  # type: ignore
    VISION_AVAILABLE = False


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


def _ocr_lines(frame_jpeg: bytes, timeout_s: float) -> list[tuple[str, tuple[float, float, float, float]]]:
    if not VISION_AVAILABLE or not frame_jpeg:
        return []
    t0 = time.monotonic()
    ns_data = Foundation.NSData.dataWithBytes_length_(frame_jpeg, len(frame_jpeg))
    handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(ns_data, None)
    req = Vision.VNRecognizeTextRequest.alloc().init()
    req.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelFast)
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


def find_text_via_ocr(
    target: str,
    frame_jpeg: bytes | None,
    width: int,
    height: int,
    *,
    scale: float = 1.0,
    timeout_s: float = 0.60,
    scorer: Callable[[str, list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Locate a spoken target on screen via on-device macOS Vision OCR.

    Returns a structured match/ambiguous dict, or `None` when Vision is
    unavailable, timed out, or no confident match is found.
    """
    if not VISION_AVAILABLE or not target or not frame_jpeg or width <= 0 or height <= 0:
        return None
    t0 = time.monotonic()
    try:
        rows = _ocr_lines(frame_jpeg, timeout_s=timeout_s)
    except Exception:
        return None
    if not rows:
        return None
    inv_scale = 1.0 / max(1.0, float(scale))
    logical_w = max(1.0, float(width) * inv_scale)
    logical_h = max(1.0, float(height) * inv_scale)
    cands: list[dict[str, Any]] = []
    for text, bbox in rows:
        bx, by, bw, bh = bbox
        cx, cy = vision_box_to_display_point(bbox, width, height, scale=scale)
        cw = max(4, int(round(float(bw) * logical_w)))
        ch = max(4, int(round(float(bh) * logical_h)))
        cands.append(
            {
                "role": "AXStaticText",
                "label": text,
                "x": max(0, cx - cw // 2),
                "y": max(0, cy - ch // 2),
                "w": cw,
                "h": ch,
                "ocr": True,
            }
        )
    if scorer is None:
        from .live.resolve import resolve_ax_candidates

        res = resolve_ax_candidates(target, cands)
    else:
        res = scorer(target, cands)
    ms = round((time.monotonic() - t0) * 1000)
    if res.get("status") == "match":
        cand = res["candidate"]
        print(
            f"ocr_ground match_len={len(str(cand.get('label') or ''))} "
            f"score={res.get('score', 0.0):.2f} elapsed_ms={ms}",
            file=sys.stderr,
            flush=True,
        )
        return res
    if res.get("status") == "ambiguous":
        print(
            f"ocr_ground ambiguous count={len(res.get('choices') or ())} elapsed_ms={ms}",
            file=sys.stderr,
            flush=True,
        )
        return res
    return None
