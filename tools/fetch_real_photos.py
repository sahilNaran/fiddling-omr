# SPDX-License-Identifier: AGPL-3.0-or-later
"""Downloads real phone photos of printed music, with checked transcriptions.

    python3 tools/fetch_real_photos.py
    python3 tools/check_e2e.py --manifest testdata/real/manifest.json

They come from homr's photo benchmark, github.com/liebharc/sheet-music-photos (photos
and transcriptions CC0). Only the pages with a person-checked transcription are taken.
They are voice and piano songs: the check compares the voice line (part 0), a single
staff like a violin part. Lyrics and chord boxes around it make them harder than a
violin part would be.
"""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path

BASE = "https://raw.githubusercontent.com/liebharc/sheet-music-photos/HEAD/scans/"
PAGES = [
    "own-mister-gallagher-and-mister-shean-p1",
    "own-mister-gallagher-and-mister-shean-p2",
    "own-mister-gallagher-and-mister-shean-p3",
    "own-taint-so-honey-taint-so-p1",
    "own-taint-so-honey-taint-so-p2",
    "own-taint-so-honey-taint-so-p3",
    "own-taint-so-honey-taint-so-p4",
]


def main() -> None:
    out = Path(__file__).resolve().parent.parent / "testdata" / "real"
    out.mkdir(parents=True, exist_ok=True)
    cases = []
    for page in PAGES:
        for remote, local in (("photos/01.jpg", f"{page}.jpg"), ("page.musicxml", f"{page}.musicxml")):
            target = out / local
            if not target.exists():
                with urllib.request.urlopen(BASE + page + "/" + remote, timeout=60) as r:
                    target.write_bytes(r.read())
        cases.append(
            {"name": ("gallagher-" if "gallagher" in page else "taint-so-") + page.rsplit("-", 1)[1], "kind": "real-photo", "images": [f"{page}.jpg"],
             "source": str(out / f"{page}.musicxml")}
        )
    (out / "manifest.json").write_text(json.dumps(cases, indent=2))
    print(f"{len(cases)} real photos in {out}")


if __name__ == "__main__":
    main()
