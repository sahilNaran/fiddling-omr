# SPDX-License-Identifier: AGPL-3.0-or-later
"""Renders known scores to page images and degrades them the way a phone would.

    uv run --with verovio --with cairosvg --with numpy --with opencv-python-headless \
        python tools/make_test_images.py --out testdata

For each score it writes a clean render and three degraded versions:

  scan        what the iPhone document camera hands over after straightening the page:
              slight leftover tilt and perspective, uneven light, mild blur, JPEG
  photo       an ordinary 12 MP photo of the page on a desk: the page tilted and seen at
              an angle, warm paper, light falling off to one side, blur, noise, JPEG
  photo-hard  the same with more tilt and angle, a soft shadow across the page, more
              blur and noise, and stronger JPEG compression

It also writes a two-page Twinkle (one job of two pages) and a 48 MP photo of Twinkle
for measuring image preparation. testdata/manifest.json lists every case.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

import cairosvg
import cv2
import numpy as np
import verovio

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
SCORES = {
    "twinkle": HERE / "twinkle_a.musicxml",
    "waltz": REPO / "core/samples/waltz.musicxml",
    "features": REPO / "core/samples/features.musicxml",
}


def render_pages(source: Path, width_px: int, page_height: int = 2970) -> list[np.ndarray]:
    """A4 pages at real printed size: a 7.2 mm staff on a 210 mm wide page."""
    tk = verovio.toolkit()
    tk.setOptions(
        {
            "pageWidth": 2100,
            "pageHeight": page_height,
            "scale": 100,
            "pageMarginTop": 150,
            "pageMarginBottom": 150,
            "pageMarginLeft": 150,
            "pageMarginRight": 150,
            "adjustPageHeight": False,
            "footer": "none",
            "breaks": "auto",
        }
    )
    # cairosvg can't draw the SMuFL note in a metronome mark (it shows a box), and the
    # check doesn't compare tempo, so leave metronome marks out of the picture.
    xml = re.sub(r"<metronome.*?</metronome>", "", source.read_text(encoding="utf-8"), flags=re.S)
    if not tk.loadData(xml):
        raise SystemExit(f"verovio couldn't load {source}")
    pages = []
    for number in range(1, tk.getPageCount() + 1):
        svg = tk.renderToSVG(number)
        png = cairosvg.svg2png(bytestring=svg.encode(), output_width=width_px, background_color="white")
        pages.append(cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_COLOR))
    return pages


def _lighting(shape: tuple[int, int], rng: np.random.Generator, falloff: float, shadow: float) -> np.ndarray:
    """A multiplier: light falling off across the page, an optional soft shadow edge."""
    h, w = shape
    y, x = np.mgrid[0:h, 0:w].astype(np.float32)
    angle = rng.uniform(0, 2 * np.pi)
    d = (x / w - 0.5) * np.cos(angle) + (y / h - 0.5) * np.sin(angle)
    light = 1 - falloff * (d - d.min()) / (d.max() - d.min())
    # Vignette, as a phone lens gives.
    r = np.sqrt((x / w - 0.5) ** 2 + (y / h - 0.5) ** 2)
    light *= 1 - 0.12 * r**2
    if shadow:
        a2 = rng.uniform(0, 2 * np.pi)
        e = (x / w - 0.5) * np.cos(a2) + (y / h - 0.5) * np.sin(a2) - rng.uniform(-0.2, 0.2)
        light *= 1 - shadow / (1 + np.exp(-e / 0.03))
    return light


def _finish(img: np.ndarray, rng: np.random.Generator, blur: float, noise: float) -> np.ndarray:
    img = cv2.GaussianBlur(img, (0, 0), blur)
    img = img + rng.normal(0, noise, img.shape).astype(np.float32)
    return np.clip(img, 0, 255).astype(np.uint8)


def _jpeg(img: np.ndarray, path: Path, quality: int) -> None:
    cv2.imwrite(str(path), img, [cv2.IMWRITE_JPEG_QUALITY, quality])


def doc_scan(page: np.ndarray, rng: np.random.Generator) -> np.ndarray:
    h, w = page.shape[:2]
    out_w = 1800
    out_h = round(out_w * h / w)
    src = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    dst = np.float32([[0, 0], [out_w, 0], [out_w, out_h], [0, out_h]])
    dst += rng.uniform(-0.008, 0.008, dst.shape).astype(np.float32) * np.float32([out_w, out_h])
    m = cv2.getPerspectiveTransform(src, dst)
    paper = (236, 242, 245)
    img = cv2.warpPerspective(page, m, (out_w, out_h), borderValue=paper).astype(np.float32)
    img *= np.float32([0.96, 0.98, 1.0])  # slightly warm paper, BGR
    img *= _lighting((out_h, out_w), rng, falloff=0.15, shadow=0)[..., None]
    return _finish(img, rng, blur=0.7, noise=2)


def phone_photo(page: np.ndarray, rng: np.random.Generator, hard: bool, size=(3024, 4032)) -> np.ndarray:
    cw, ch = size
    h, w = page.shape[:2]
    # Desk: a brownish gradient with grain.
    desk = np.zeros((ch, cw, 3), np.float32)
    desk[:] = (60, 85, 110)
    desk *= np.linspace(0.8, 1.1, cw, dtype=np.float32)[None, :, None]
    desk += rng.normal(0, 6, desk.shape).astype(np.float32)

    fill = 0.80 if hard else 0.88
    ph = ch * fill
    pw = ph * w / h
    cx, cy = cw / 2 + rng.uniform(-0.02, 0.02) * cw, ch / 2 + rng.uniform(-0.02, 0.02) * ch
    corners = np.float32([[-pw / 2, -ph / 2], [pw / 2, -ph / 2], [pw / 2, ph / 2], [-pw / 2, ph / 2]])
    tilt = np.deg2rad(rng.uniform(-5, 5) if hard else rng.uniform(-2.5, 2.5))
    rot = np.float32([[np.cos(tilt), -np.sin(tilt)], [np.sin(tilt), np.cos(tilt)]])
    corners = corners @ rot.T
    jitter = 0.05 if hard else 0.025
    corners += rng.uniform(-jitter, jitter, corners.shape).astype(np.float32) * np.float32([pw, ph])
    corners += np.float32([cx, cy])
    m = cv2.getPerspectiveTransform(np.float32([[0, 0], [w, 0], [w, h], [0, h]]), corners)
    warped = cv2.warpPerspective(page, m, (cw, ch)).astype(np.float32)
    mask = cv2.warpPerspective(np.ones((h, w), np.float32), m, (cw, ch))[..., None]
    img = warped * np.float32([0.90, 0.95, 1.0]) * mask + desk * (1 - mask)
    img *= _lighting((ch, cw), rng, falloff=0.45 if hard else 0.3, shadow=0.35 if hard else 0)[..., None]
    return _finish(img, rng, blur=1.8 if hard else 1.2, noise=5 if hard else 3)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=HERE.parent / "testdata")
    args = parser.parse_args()
    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(2026)
    cases = []

    for name, source in SCORES.items():
        pages = render_pages(source, width_px=2480)
        assert len(pages) == 1, f"{name} should fit on one page"
        page = pages[0]
        cv2.imwrite(str(out / f"{name}-clean.png"), page)
        _jpeg(doc_scan(page, rng), out / f"{name}-scan.jpg", 85)
        _jpeg(phone_photo(page, rng, hard=False), out / f"{name}-photo.jpg", 80)
        _jpeg(phone_photo(page, rng, hard=True), out / f"{name}-photo-hard.jpg", 60)
        for kind, file in (
            ("clean", f"{name}-clean.png"),
            ("scan", f"{name}-scan.jpg"),
            ("photo", f"{name}-photo.jpg"),
            ("photo-hard", f"{name}-photo-hard.jpg"),
        ):
            cases.append({"name": f"{name}-{kind}", "kind": kind, "images": [file], "source": str(source)})

    # Twinkle over two short pages, sent as one job.
    two = render_pages(SCORES["twinkle"], width_px=2480, page_height=750)
    assert len(two) == 2, f"expected two pages, got {len(two)}"
    files = []
    for i, page in enumerate(two, start=1):
        _jpeg(doc_scan(page, rng), out / f"twinkle-2pages-p{i}.jpg", 85)
        files.append(f"twinkle-2pages-p{i}.jpg")
    cases.append({"name": "twinkle-2pages-scan", "kind": "scan", "images": files, "source": str(SCORES["twinkle"])})

    # A 48 MP photo, for timing image preparation. Not part of the accuracy tables.
    big = render_pages(SCORES["twinkle"], width_px=5600)[0]
    _jpeg(phone_photo(big, rng, hard=False, size=(6048, 8064)), out / "twinkle-photo-48mp.jpg", 85)
    cases.append(
        {"name": "twinkle-photo-48mp", "kind": "photo-48mp", "images": ["twinkle-photo-48mp.jpg"], "source": str(SCORES["twinkle"])}
    )

    (out / "manifest.json").write_text(json.dumps(cases, indent=2))
    print(f"wrote {len(cases)} cases to {out}")


if __name__ == "__main__":
    main()
