"""Real on-device macOS Vision OCR tests (skipped cleanly when Vision is absent)."""

import io
import time

import pytest
from PIL import Image, ImageDraw, ImageFont

from freefall import ocr_ground
from freefall.mac_control import is_sensitive_ax

pytestmark = pytest.mark.skipif(not ocr_ground.VISION_AVAILABLE, reason="pyobjc-framework-Vision not installed")


def _font(size: int):
    for p in ("/System/Library/Fonts/Helvetica.ttc", "/System/Library/Fonts/Supplemental/Arial.ttf"):
        try:
            return ImageFont.truetype(p, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _render_buttons(
    width: int,
    height: int,
    buttons: list[tuple[str, tuple[int, int, int, int], tuple[int, int, int], tuple[int, int, int]]],
    *,
    font_size: int = 28,
) -> bytes:
    img = Image.new("RGB", (width, height), (245, 247, 250))
    draw = ImageDraw.Draw(img)
    font = _font(font_size)
    for label, box, bg, fg in buttons:
        draw.rounded_rectangle(box, radius=10, fill=bg, outline=(170, 175, 185), width=2)
        draw.text((box[0] + 36, box[1] + max(8, (box[3] - box[1] - font_size) // 2)), label, fill=fg, font=font)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def test_single_login_button_1x_and_2x_retina_landing_and_no_text_log(capsys):
    # 1x 1280x800
    box_1x = (440, 360, 840, 424)
    png_1x = _render_buttons(1280, 800, [("Log in", box_1x, (16, 163, 127), (255, 255, 255))], font_size=28)
    # Warm once before timing.
    _ = ocr_ground.find_text_via_ocr("continue with login", png_1x, 1280, 800, scale=1.0, timeout_s=2.0)
    capsys.readouterr()
    t0 = time.perf_counter()
    res = ocr_ground.find_text_via_ocr("continue with login", png_1x, 1280, 800, scale=1.0, timeout_s=0.60)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert res is not None and res["status"] == "match"
    cand = res["candidate"]
    cx = cand["x"] + cand["w"] // 2
    cy = cand["y"] + cand["h"] // 2
    assert box_1x[0] <= cx <= box_1x[2]
    assert box_1x[1] <= cy <= box_1x[3]
    assert elapsed_ms < 600.0
    err = capsys.readouterr().err
    assert "ocr_ground status=match" in err
    assert "Log in" not in err

    # 2x Retina 2560x1600 -> logical 1280x800
    box_2x = (880, 720, 1680, 848)
    png_2x = _render_buttons(2560, 1600, [("Log in", box_2x, (16, 163, 127), (255, 255, 255))], font_size=56)
    res_2x = ocr_ground.find_text_via_ocr("continue with login", png_2x, 2560, 1600, scale=2.0, timeout_s=0.60)
    assert res_2x is not None and res_2x["status"] == "match"
    c2 = res_2x["candidate"]
    cx2 = c2["x"] + c2["w"] // 2
    cy2 = c2["y"] + c2["h"] // 2
    assert box_1x[0] <= cx2 <= box_1x[2]
    assert box_1x[1] <= cy2 <= box_1x[3]


def test_multi_button_login_returns_ambiguous_and_sensitive_flagged(capsys):
    png = _render_buttons(
        1280,
        800,
        [
            ("Continue with Google", (440, 260, 840, 324), (255, 255, 255), (20, 20, 20)),
            ("Continue with Apple", (440, 344, 840, 408), (20, 20, 20), (255, 255, 255)),
            ("Log in", (440, 428, 840, 492), (16, 163, 127), (255, 255, 255)),
        ],
        font_size=28,
    )
    res = ocr_ground.find_text_via_ocr("continue with login", png, 1280, 800, timeout_s=0.60)
    assert res is not None and res["status"] == "ambiguous"
    assert len(res["choices"]) >= 2
    err = capsys.readouterr().err
    assert "ocr_ground status=ambiguous" in err
    assert "Google" not in err and "Apple" not in err and "Log in" not in err

    # Sensitive labels stay flagged and never silently auto-clicked.
    png_sens = _render_buttons(
        1280,
        800,
        [
            ("Delete account", (440, 280, 840, 344), (200, 40, 40), (255, 255, 255)),
            ("Password", (440, 400, 840, 464), (255, 255, 255), (20, 20, 20)),
        ],
        font_size=28,
    )
    del_res = ocr_ground.find_text_via_ocr("delete account", png_sens, 1280, 800, timeout_s=0.60)
    assert del_res is not None and del_res["status"] == "match"
    assert del_res.get("sensitive") is True
    assert is_sensitive_ax(del_res["candidate"]) is True

    pw_res = ocr_ground.find_text_via_ocr("password", png_sens, 1280, 800, timeout_s=0.60)
    assert pw_res is not None and pw_res["status"] == "match"
    assert pw_res.get("sensitive") is True
    assert is_sensitive_ax(pw_res["candidate"]) is True

    sens_err = capsys.readouterr().err
    assert "Delete account" not in sens_err and "Password" not in sens_err
