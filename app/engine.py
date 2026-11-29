# SPDX-License-Identifier: AGPL-3.0-or-later
"""The recognition engine behind one small interface, so homr can be swapped out.

An engine turns page images, in page order, into one MusicXML document. Engines run
inside the worker process (see worker.py), never in the web process.
"""

from __future__ import annotations

import os
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from app import homr_fixes


class RecognitionError(Exception):
    """The engine couldn't read the pages. The message is safe to show to the user."""


@dataclass
class Recognition:
    musicxml: str
    page_seconds: list[float]


class Engine(Protocol):
    name: str
    version: str

    def warm_up(self) -> None:
        """Load whatever can be loaded ahead of the first job."""

    def recognise(self, pages: list[Path], workdir: Path) -> Recognition:
        """Reads the pages in order and returns one MusicXML document for the piece."""


class HomrEngine:
    name = "homr"

    def __init__(self, title_detection: bool = True) -> None:
        from importlib.metadata import version

        self.version = version("homr")
        self.title_detection = title_detection
        self._ready = False

    def warm_up(self) -> None:
        if self._ready:
            return
        import onnxruntime as ort
        from homr import main as homr_main
        from homr import title_detection

        ort.set_default_logger_severity(3)
        # The models are baked into the image, so this only checks they're there.
        homr_main.download_weights(
            segnet_use_gpu=False, transformer_use_gpu=False, coreml_encoder=False
        )
        if self.title_detection and title_detection._reader is None:
            title_detection.download_ocr_weights()
        self._ready = True

    def recognise(self, pages: list[Path], workdir: Path) -> Recognition:
        from homr import main as homr_main
        from homr.music_xml_generator import XmlGeneratorArguments
        from homr.relieur import process_concat

        self.warm_up()
        config = homr_main.ProcessingConfig(
            enable_debug=False,
            enable_cache=False,
            write_staff_positions=False,
            read_staff_positions=False,
            selected_staff=-1,
            transformer_use_gpu=False,
            segnet_use_gpu=False,
            coreml_encoder=False,
            title_detection=self.title_detection,
        )
        xml_args = XmlGeneratorArguments(False, None, None)

        # Pages are recognised sequentially: homr's ONNX Runtime sessions already saturate
        # all CPU cores per page, title_detection holds module-level singleton state, and
        # running pages concurrently would multiply the ~2.4 GB peak RSS.
        xml_paths: list[str] = []
        page_seconds: list[float] = []
        for number, page in enumerate(pages, start=1):
            started = time.monotonic()
            try:
                xml_path = homr_main.process_image(str(page), config, xml_args)
            except Exception as e:
                raise RecognitionError(_explain(e, number)) from e
            page_seconds.append(time.monotonic() - started)
            xml_paths.append(xml_path)

        # homr's own merge (from relieur) joins the pages into one part, in page order.
        if len(xml_paths) == 1:
            musicxml = Path(xml_paths[0]).read_text(encoding="utf-8")
        else:
            merged, _, _ = process_concat(xml_paths)
            musicxml = ET.tostring(merged, encoding="unicode", xml_declaration=True)
        try:
            musicxml = homr_fixes.repair(musicxml)
        except ET.ParseError:
            pass  # hand over what homr wrote; the app's importer copes or says why not
        return Recognition(musicxml, page_seconds)


def _explain(e: Exception, page: int) -> str:
    text = str(e)
    if "No staffs found" in text or "No noteheads or clefs found" in text:
        return f"Page {page} doesn't show any staves that could be read."
    return f"Page {page} couldn't be read."


def make_engine() -> Engine:
    """Picks the engine named by OMR_ENGINE. homr is the only one for now."""
    name = os.environ.get("OMR_ENGINE", "homr")
    if name == "homr":
        title = os.environ.get("OMR_TITLE_DETECTION", "1") not in ("0", "false", "no")
        return HomrEngine(title_detection=title)
    raise ValueError(f"Unknown OMR_ENGINE {name!r}")
