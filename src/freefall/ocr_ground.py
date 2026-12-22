"""Optional on-device macOS Vision OCR fallback (Tier 3 of the hybrid resolver).

Uses `VNRecognizeTextRequest` with in-memory `Quartz.CGImageSourceCreateWithData`
(zero temporary screenshot files on disk) only when `pyobjc-framework-Vision`
is installed. When absent, cleanly acts as a no-op returning `None` so AX +
cloud vision continue uninterrupted.

Never logs OCR'd page content — only redacted metadata:
`ocr_ground status=<match|ambiguous|miss> ... elapsed_ms=<n>`.
"""

from __future__ import annotations

import sys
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


def find_text_via_ocr(
    target: str,
    frame_jpeg: bytes | None,
    width: int,
    height: int,
    *,
    scale: float = 1.0,
    timeout_s: float = DEFAULT_OCR_TIMEOUT_S,
    level: str = "fast",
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
        rows = _ocr_lines(frame_jpeg, timeout_s=timeout_s, level=level)
    except Exception:
        return None
    if not rows:
        ms = round((time.monotonic() - t0) * 1000)
        print(f"ocr_ground status=miss elapsed_ms={ms}", file=sys.stderr, flush=True)
        return None
    inv_scale = 1.0 / max(1.0, float(scale))
    logical_w = max(1.0, float(width) * inv_scale)
    logical_h = max(1.0, float(height) * inv_scale)
    cands: list[dict[str, Any]] = []
    for text, bbox in rows:
        _bx, _by, bw, bh = bbox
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
        from .mac_control import is_sensitive_ax

        cand = res["candidate"]
        sensitive = is_sensitive_ax(cand)
        if sensitive:
            res = dict(res, sensitive=True)
        print(
            f"ocr_ground status=match match_len={len(str(cand.get('label') or ''))} "
            f"score={res.get('score', 0.0):.2f} sensitive={sensitive} elapsed_ms={ms}",
            file=sys.stderr,
            flush=True,
        )
        return res
    if res.get("status") == "ambiguous":
        print(
            f"ocr_ground status=ambiguous count={len(res.get('choices') or ())} elapsed_ms={ms}",
            file=sys.stderr,
            flush=True,
        )
        return res
    print(f"ocr_ground status=miss elapsed_ms={ms}", file=sys.stderr, flush=True)
    return None
