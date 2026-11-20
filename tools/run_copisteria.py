# SPDX-License-Identifier: AGPL-3.0-or-later
"""Reads the test images with copisteria, for comparison with homr.

copisteria (github.com/kobimusic/copisteria, Apache-2.0) isn't part of the service. Set
it up once in its own folder, outside this repository:

    git clone --depth 1 https://github.com/kobimusic/copisteria.git && cd copisteria
    uv venv --python 3.12 .venv && VIRTUAL_ENV=.venv uv pip install -e . huggingface_hub
    .venv/bin/hf download kobimusic/copista-28m --include "*.pt" --local-dir models

Then:

    python3 tools/run_copisteria.py --copisteria PATH/TO/copisteria --out results/copisteria \
        --manifest testdata/manifest.json --manifest testdata/real/manifest.json
    python3 tools/check_e2e.py --score-only results/copisteria \
        --manifest testdata/manifest.json --manifest testdata/real/manifest.json

Only one-page cases are read: copisteria writes one file per page and has no merge.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--copisteria", type=Path, required=True, help="the cloned repository")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, action="append", required=True)
    parser.add_argument("--detector", default="28m", choices=["28m", "2m"])
    args = parser.parse_args()
    root = args.copisteria.resolve()
    python = root / ".venv" / "bin" / "python"
    args.out.mkdir(parents=True, exist_ok=True)
    timings = {}
    for mf in args.manifest:
        for case in json.loads(mf.read_text()):
            if len(case["images"]) != 1:
                continue
            image = (mf.parent / case["images"][0]).resolve()
            with tempfile.TemporaryDirectory() as tmp:
                page = Path(tmp) / ("page" + image.suffix)
                shutil.copy(image, page)
                started = time.monotonic()
                run = subprocess.run(
                    [str(python), "-m", "copisteria.pipeline", str(page), "--out", tmp, "--detector", args.detector],
                    cwd=root,
                    capture_output=True,
                    text=True,
                )
                seconds = time.monotonic() - started
                written = sorted(Path(tmp).glob("*.musicxml"))
                if run.returncode != 0 or not written:
                    print(f"{case['name']}: copisteria failed: {run.stderr.strip().splitlines()[-1:]}")
                    continue
                shutil.copy(written[0], args.out / f"{case['name']}.musicxml")
                timings[case["name"]] = seconds
                print(f"{case['name']}: {seconds:.1f} s")
    (args.out / "timings.json").write_text(json.dumps(timings, indent=2))


if __name__ == "__main__":
    main()
