# SPDX-License-Identifier: AGPL-3.0-or-later
"""Repairs two habits of homr's MusicXML writer (0.7.1) that break repeats downstream.

1. A start-repeat sign goes on a right-hand barline at the start of the bar it opens.
   MusicXML puts a right-hand forward repeat at the end of a bar, so a reader starts
   the repeat one bar late. It's moved to a left-hand barline of the same bar.
2. The end of a first or second ending (and, at times, a page's opening clef, key, and
   time) lands in a bar of its own with no notes. Readers see an extra empty bar, and
   the ending it closes no longer covers the bar it should. The bar is removed: its
   ending marks join the bar before it, and its attributes and left barline join the
   bar after it.

Each part is repaired on its own, and bars are renumbered from 1 afterwards, keeping a
first bar numbered 0 (a pickup) as it is.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET


def repair(musicxml: str) -> str:
    root = ET.fromstring(musicxml)  # noqa: S314 - homr wrote it, in this process
    for part in root.iter("part"):
        _move_forward_repeats(part)
        _drop_empty_measures(part)
    return ET.tostring(root, encoding="unicode", xml_declaration=True)


def _move_forward_repeats(part: ET.Element) -> None:
    for measure in part.findall("measure"):
        for barline in measure.findall("barline"):
            if barline.get("location", "right") != "right":
                continue
            repeat = barline.find("repeat")
            if repeat is None or repeat.get("direction") != "forward":
                continue
            barline.remove(repeat)
            left = _barline(measure, "left")
            left.append(repeat)
            if len(barline) == 0:
                measure.remove(barline)


def _drop_empty_measures(part: ET.Element) -> None:
    measures = part.findall("measure")
    before: ET.Element | None = None  # the last bar kept
    for i, measure in enumerate(measures):
        if measure.find("note") is not None or measure.find("forward") is not None:
            before = measure
            continue
        after = measures[i + 1] if i + 1 < len(measures) else None
        if before is None and after is None:
            before = measure
            continue
        for barline in measure.findall("barline"):
            location = barline.get("location", "right")
            if (location == "right" and before is not None) or after is None:
                target, side = before, "right"
            else:
                target, side = after, "left"
            dest = _barline(target, side)
            for child in list(barline):
                if child.tag == "repeat" and dest.find("repeat") is not None:
                    continue
                repeat = dest.find("repeat")
                if child.tag == "ending" and repeat is not None:
                    dest.insert(list(dest).index(repeat), child)  # MusicXML puts ending first
                else:
                    dest.append(child)
        if after is not None:
            carried = [c for c in measure if c.tag in ("attributes", "print", "direction")]
            for offset, child in enumerate(carried):
                after.insert(offset, child)
        part.remove(measure)
    first = part.find("measure")
    start = 0 if first is not None and first.get("number") == "0" else 1
    for n, measure in enumerate(part.findall("measure"), start=start):
        measure.set("number", str(n))


def _barline(measure: ET.Element, location: str) -> ET.Element:
    for child in measure.findall("barline"):
        if child.get("location", "right") == location:
            return child
    barline = ET.Element("barline", location=location)
    if location == "left":
        # A left barline goes after any attributes or print and before the music.
        index = 0
        for index, child in enumerate(list(measure)):  # noqa: B007
            if child.tag not in ("attributes", "print"):
                break
        else:
            index = len(measure)
        measure.insert(index, barline)
    else:
        measure.append(barline)
    return barline
