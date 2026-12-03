# SPDX-License-Identifier: AGPL-3.0-or-later
"""The recognition engine behind one small interface, so homr can be swapped out.

An engine reads one page image to MusicXML, and joins pages read that way into one
document for the piece. Keeping the two apart lets separate workers read a job's pages
and one of them join the results. Engines run inside the worker's child process (see
worker.py), never in the web process.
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
    """The engine couldn't read a page. The message is safe to show to the user."""


@dataclass
class PageReading:
    musicxml: str
    seconds: float


class Engine(Protocol):
    name: str
    version: str

    def warm_up(self) -> None:
        """Load whatever can be loaded ahead of the first page."""

    def read_page(self, page: Path, number: int) -> PageReading:
        """Reads one prepared page image. number is its place in the job, for messages."""

    def join(self, pages: list[str], workdir: Path) -> str:
        """Joins pages read by read_page, in page order, into one repaired document."""


def engine_version() -> str:
    """homr's version, read from its package metadata without importing it."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("homr")
    except PackageNotFoundError:
        return "unknown"


class HomrEngine:
    name = "homr"

    def __init__(self, title_detection: bool = True) -> None:
        self.version = engine_version()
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

    def read_page(self, page: Path, number: int) -> PageReading:
        from homr import main as homr_main
        from homr.music_xml_generator import XmlGeneratorArguments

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
        started = time.monotonic()
        try:
            xml_path = Path(homr_main.process_image(str(page), config, XmlGeneratorArguments(False, None, None)))
        except Exception as e:
            raise RecognitionError(_explain(e, number)) from e
        seconds = time.monotonic() - started
        try:
            return PageReading(xml_path.read_text(encoding="utf-8"), seconds)
        finally:
            xml_path.unlink(missing_ok=True)

    def join(self, pages: list[str], workdir: Path) -> str:
        # homr's own merge (from relieur) joins the pages into one part, in page order.
        if len(pages) == 1:
            musicxml = pages[0]
        else:
            from homr.relieur import process_concat

            paths = []
            for number, text in enumerate(pages, start=1):
                path = workdir / f"join-{number:02d}.musicxml"
                path.write_text(text, encoding="utf-8")
                paths.append(str(path))
            try:
                merged, _, _ = process_concat(paths)
            finally:
                for path in paths:
                    Path(path).unlink(missing_ok=True)
            musicxml = ET.tostring(merged, encoding="unicode", xml_declaration=True)
        try:
            return homr_fixes.repair(musicxml)
        except ET.ParseError:
            return musicxml  # hand over what homr wrote; the app's importer copes or says why not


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
