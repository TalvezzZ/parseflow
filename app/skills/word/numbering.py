"""Resolve WordprocessingML automatic numbering markers without rewriting DOCX.

The resolver walks only the main document part in XML order. Returned indexes include
unnumbered paragraphs so callers can align the results with a structural DOCX reader
such as Mammoth while walking document paragraphs (including table cells).
"""
from __future__ import annotations

import posixpath
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import Element

from defusedxml.ElementTree import iterparse

from app.security.archive import validate_zip_archive
from app.security.budgets import ResourceBudgetExceeded


W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
W = f"{{{W_NS}}}"

MAX_PARAGRAPHS = 500_000
MAX_NUMBERING_BYTES = 16 * 1024 * 1024
MAX_DOCUMENT_XML_BYTES = 256 * 1024 * 1024
MAX_NUM_ID = 2**31 - 1
MAX_LEVEL = 8


def _attr(element: Element | None, name: str, default: str | None = None) -> str | None:
    if element is None:
        return default
    return element.get(W + name, default)


def _integer(value: str | None, default: int | None = None) -> int | None:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_target(source: str, target: str) -> str:
    normalized = posixpath.normpath(posixpath.join(posixpath.dirname(source), target))
    if normalized.startswith("../") or normalized == ".." or normalized.startswith("/"):
        raise ValueError("DOCX relationship contains unsafe target")
    return normalized


def _paragraph_text(paragraph: Element) -> str:
    # Include text nodes and tabs/breaks in document order. Do not recurse into a
    # nested text box paragraph as if it were a normal paragraph in the main flow.
    parts: list[str] = []
    stack = [paragraph]
    while stack:
        node = stack.pop()
        for child in reversed(list(node)):
            if child is not paragraph and child.tag == W + "p":
                continue
            stack.append(child)
        if node.tag == W + "t" and node.text:
            parts.append(node.text)
        elif node.tag == W + "tab":
            parts.append("\t")
        elif node.tag in {W + "br", W + "cr"}:
            parts.append("\n")
    return "".join(parts)


def _to_roman(number: int) -> str:
    if not 1 <= number <= 3999:
        return str(number)
    tokens = ((1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"),
              (90, "XC"), (50, "L"), (40, "XL"), (10, "X"), (9, "IX"),
              (5, "V"), (4, "IV"), (1, "I"))
    output = []
    for value, token in tokens:
        count, number = divmod(number, value)
        output.append(token * count)
    return "".join(output)


def _to_letters(number: int, uppercase: bool) -> str:
    if number <= 0:
        return str(number)
    tokens = []
    while number:
        number, remainder = divmod(number - 1, 26)
        tokens.append(chr((ord("A") if uppercase else ord("a")) + remainder))
    return "".join(reversed(tokens))


def _format_number(number: int, number_format: str) -> str:
    if number_format in {"decimal", "decimalZero"}:
        return f"{number:02d}" if number_format == "decimalZero" and 0 <= number < 10 else str(number)
    if number_format == "lowerRoman":
        return _to_roman(number).lower()
    if number_format == "upperRoman":
        return _to_roman(number)
    if number_format == "lowerLetter":
        return _to_letters(number, False)
    if number_format == "upperLetter":
        return _to_letters(number, True)
    if number_format == "bullet":
        return "•"
    if number_format == "none":
        return ""
    # Unsupported Word numbering formats are passed through as decimal and marked
    # with a warning, so numbering never disappears silently.
    return str(number)


@dataclass
class NumberingResult:
    paragraphs: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def resolve_numbering(path: str | Path, *, max_entries: int = 10_000,
                      max_uncompressed_bytes: int = 500 * 1024 * 1024) -> NumberingResult:
    """Return resolved auto-numbering metadata in main document paragraph order.

    Each paragraph dictionary always includes zero-based ``paragraph_index`` and
    plain ``text``. Numbered paragraphs additionally carry ``marker`` (without the
    configured suffix), ``suffix``, ``num_id``, ``level``, and ``format``.
    Styles-based ``numPr`` inheritance is resolved from paragraph and paragraph
    style ``basedOn`` chains. Unknown numbering definitions produce warnings.
    """
    source = Path(path)
    validate_zip_archive(source, max_entries=max_entries, max_uncompressed_bytes=max_uncompressed_bytes)
    warnings: list[str] = []
    with zipfile.ZipFile(source) as archive:
        names = set(archive.namelist())
        if "word/document.xml" not in names:
            raise ValueError("DOCX missing word/document.xml")
        for filename in ("word/document.xml", "word/numbering.xml", "word/styles.xml", "word/_rels/document.xml.rels"):
            if filename in names and archive.getinfo(filename).file_size > MAX_NUMBERING_BYTES:
                raise ResourceBudgetExceeded("word_numbering_xml_limit", f"DOCX {filename} exceeds numbering XML budget")
        document_path = _main_document_path(archive, names)
        if archive.getinfo(document_path).file_size > MAX_DOCUMENT_XML_BYTES:
            raise ResourceBudgetExceeded("word_document_xml_limit", "DOCX document.xml exceeds numbering scan budget")
        numbering_path = _related_part(archive, document_path, "/numbering", names, "word/numbering.xml")
        styles_path = _related_part(archive, document_path, "/styles", names, "word/styles.xml")
        numbering = _read_numbering(archive, numbering_path) if numbering_path else {}
        styles = _read_styles(archive, styles_path) if styles_path else {}
        paragraphs = sorted(_iter_paragraphs(archive, document_path, numbering, styles, warnings), key=lambda item: item["paragraph_index"])
        if len(paragraphs) > MAX_PARAGRAPHS:
            raise ResourceBudgetExceeded("word_paragraph_limit", "DOCX paragraph count exceeds numbering resolver budget")
        return NumberingResult(paragraphs=paragraphs, warnings=warnings)


def numbered_paragraphs(path: str | Path, **kwargs: Any) -> list[dict[str, Any]]:
    """Compatibility convenience returning all paragraph alignment entries."""
    return resolve_numbering(path, **kwargs).paragraphs


def _related_part(archive: zipfile.ZipFile, source: str, suffix: str,
                  names: set[str], fallback: str) -> str | None:
    parent = posixpath.dirname(source)
    rel_path = f"{parent}/_rels/{posixpath.basename(source)}.rels"
    if rel_path in names:
        root = _parse_part(archive, rel_path)
        for relationship in root.findall(f"{{{REL_NS}}}Relationship"):
            if relationship.get("Type", "").endswith(suffix) and relationship.get("TargetMode") != "External":
                target = relationship.get("Target", "")
                resolved = posixpath.normpath(target.lstrip("/") if target.startswith("/") else posixpath.join(parent, target))
                if resolved.startswith("../") or resolved not in names:
                    raise ValueError("DOCX relationship target is invalid")
                return resolved
    return fallback if fallback in names else None


def _main_document_path(archive: zipfile.ZipFile, names: set[str]) -> str:
    rel_path = "_rels/.rels"
    if rel_path not in names:
        return "word/document.xml"
    root = _parse_part(archive, rel_path)
    for relationship in root.findall(f"{{{REL_NS}}}Relationship"):
        if relationship.get("Type", "").endswith("/officeDocument"):
            target = relationship.get("Target", "word/document.xml")
            path = posixpath.normpath(target.lstrip("/") if target.startswith("/") else target)
            if path not in names or not path.endswith(".xml"):
                raise ValueError("DOCX main document relationship target is invalid")
            return path
    return "word/document.xml"


def _parse_part(archive: zipfile.ZipFile, part: str) -> Element:
    if archive.getinfo(part).file_size > MAX_NUMBERING_BYTES:
        raise ResourceBudgetExceeded("word_numbering_xml_limit", f"DOCX XML part {part} exceeds numbering budget")
    from defusedxml.ElementTree import fromstring
    with archive.open(part) as stream:
        # Bounded read; validate_zip_archive already limits total inflated bytes.
        payload = stream.read(MAX_NUMBERING_BYTES + 1)
    if len(payload) > MAX_NUMBERING_BYTES:
        raise ResourceBudgetExceeded("word_numbering_xml_limit", f"DOCX XML part {part} exceeds numbering budget")
    return fromstring(payload, forbid_dtd=True)


def _read_numbering(archive: zipfile.ZipFile, part: str) -> dict[int, dict[int, dict[str, Any]]]:
    root = _parse_part(archive, part)
    abstract: dict[int, dict[int, dict[str, Any]]] = {}
    for abstract_node in root.findall(W + "abstractNum"):
        abstract_id = _integer(_attr(abstract_node, "abstractNumId"))
        if abstract_id is None:
            continue
        levels = {}
        for level in abstract_node.findall(W + "lvl"):
            level_id = _integer(_attr(level, "ilvl"))
            if level_id is None or not 0 <= level_id <= MAX_LEVEL:
                continue
            levels[level_id] = _level(level)
        abstract[abstract_id] = levels

    result: dict[int, dict[int, dict[str, Any]]] = {}
    for num in root.findall(W + "num"):
        num_id = _integer(_attr(num, "numId"))
        abstract_id = _integer(_attr(num.find(W + "abstractNumId"), "val"))
        if num_id is None or num_id <= 0 or num_id > MAX_NUM_ID or abstract_id not in abstract:
            continue
        levels = {key: dict(value) for key, value in abstract[abstract_id].items()}
        overrides: dict[int, int] = {}
        for override in num.findall(W + "lvlOverride"):
            level_id = _integer(_attr(override, "ilvl"))
            if level_id is None or not 0 <= level_id <= MAX_LEVEL:
                continue
            start_override = _integer(_attr(override.find(W + "startOverride"), "val"))
            if start_override is not None:
                overrides[level_id] = start_override
            replacement = override.find(W + "lvl")
            if replacement is not None:
                levels[level_id] = {**levels.get(level_id, _level_defaults()), **_level(replacement, partial=True)}
        levels[-1] = {"start_overrides": overrides}
        result[num_id] = levels
    return result


def _level_defaults() -> dict[str, Any]:
    return {"start": 1, "num_fmt": "decimal", "level_text": None, "suffix": "tab",
            "is_lgl": False, "lvl_restart": None, "paragraph_style": None}


def _level(node: Element, *, partial: bool = False) -> dict[str, Any]:
    result = {} if partial else _level_defaults()
    for name, key in (("start", "start"), ("numFmt", "num_fmt"), ("lvlText", "level_text"),
                      ("suff", "suffix"), ("lvlRestart", "lvl_restart"), ("pStyle", "paragraph_style")):
        child = node.find(W + name)
        if child is None:
            continue
        value = _attr(child, "val")
        if key in {"start", "lvl_restart"}:
            value = _integer(value)
        if key == "suffix" and value not in {"tab", "space", "nothing"}:
            value = "tab"
        if value is not None:
            result[key] = value
    legal = node.find(W + "isLgl")
    if legal is not None:
        result["is_lgl"] = _attr(legal, "val", "true") not in {"false", "0", "off"}
    return result


def _read_styles(archive: zipfile.ZipFile, part: str) -> dict[str, dict[str, str | None]]:
    root = _parse_part(archive, part)
    styles = {}
    for style in root.findall(W + "style"):
        if _attr(style, "type") != "paragraph":
            continue
        style_id = _attr(style, "styleId")
        if not style_id:
            continue
        ppr = style.find(W + "pPr")
        numpr = ppr.find(W + "numPr") if ppr is not None else None
        num_id = _attr(numpr.find(W + "numId"), "val") if numpr is not None else None
        ilvl = _attr(numpr.find(W + "ilvl"), "val") if numpr is not None else None
        styles[style_id] = {"based_on": _attr(style.find(W + "basedOn"), "val"),
                            "num_id": num_id, "ilvl": ilvl}
    return styles


def _style_numbering(style_id: str | None, styles: dict[str, dict[str, str | None]]) -> tuple[int | None, int | None]:
    seen = set()
    inherited_num = inherited_level = None
    while style_id and style_id not in seen and len(seen) < 64:
        seen.add(style_id)
        style = styles.get(style_id)
        if style is None:
            break
        if inherited_num is None:
            inherited_num = _integer(style.get("num_id"))
        if inherited_level is None:
            inherited_level = _integer(style.get("ilvl"))
        if inherited_num is not None and inherited_level is not None:
            break
        style_id = style.get("based_on")
    return inherited_num, inherited_level


def _paragraph_numbering(paragraph: Element, styles: dict[str, dict[str, str | None]],
                         numbering: dict[int, dict[int, dict[str, Any]]]) -> tuple[int | None, int | None]:
    ppr = paragraph.find(W + "pPr")
    numpr = ppr.find(W + "numPr") if ppr is not None else None
    direct_num = _integer(_attr(numpr.find(W + "numId"), "val")) if numpr is not None else None
    direct_level = _integer(_attr(numpr.find(W + "ilvl"), "val")) if numpr is not None else None
    style_id = _attr(ppr.find(W + "pStyle"), "val") if ppr is not None else None
    style_num, style_level = _style_numbering(style_id, styles)
    if direct_num == 0:
        return 0, direct_level if direct_level is not None else style_level
    num_id = direct_num if direct_num is not None else style_num
    if num_id is None:
        return None, None
    if direct_level is not None:
        return num_id, direct_level
    # A paragraph style associated with a level in the active abstract numbering
    # takes precedence over ilvl inherited from a style definition.
    levels = numbering.get(num_id, {})
    current, seen = style_id, set()
    while current and current not in seen and len(seen) < 64:
        seen.add(current)
        matched = next((index for index, info in levels.items() if index >= 0 and info.get("paragraph_style") == current), None)
        if matched is not None:
            return num_id, matched
        current = (styles.get(current) or {}).get("based_on")
    if style_num == num_id and style_level is not None:
        return num_id, style_level
    return num_id, 0


def _iter_paragraphs(archive: zipfile.ZipFile, document_path: str,
                     numbering: dict[int, dict[int, dict[str, Any]]],
                     styles: dict[str, dict[str, str | None]], warnings: list[str]):
    stack: list[Element] = []
    indexes: dict[int, int] = {}
    paragraph_count = 0
    extracted = []
    with archive.open(document_path) as stream:
        for event, element in iterparse(stream, events=("start", "end"), forbid_dtd=True):
            if event == "start":
                stack.append(element)
                if element.tag == W + "p":
                    if paragraph_count >= MAX_PARAGRAPHS:
                        raise ResourceBudgetExceeded("word_paragraph_limit", "DOCX paragraph count exceeds numbering resolver budget")
                    indexes[id(element)] = paragraph_count
                    paragraph_count += 1
                continue
            if element.tag == W + "p":
                entry = {"paragraph_index": indexes.pop(id(element)), "text": _paragraph_text(element),
                         "marker": None, "suffix": "", "num_id": None, "level": None, "format": None}
                extracted.append((entry, *_paragraph_numbering(element, styles, numbering)))
                parent = stack[-2] if len(stack) > 1 else None
                element.clear()
                if parent is not None:
                    parent.remove(element)
            elif element.tag == W + "tr":
                parent = stack[-2] if len(stack) > 1 else None
                element.clear()
                if parent is not None:
                    parent.remove(element)
            stack.pop()
    counters: dict[int, dict[int, int]] = {}
    for entry, num_id, level_id in sorted(extracted, key=lambda value: value[0]["paragraph_index"]):
        paragraph_index = entry["paragraph_index"]
        if num_id not in {None, 0}:
            levels = numbering.get(num_id)
            level = levels.get(level_id if level_id is not None else 0) if levels else None
            if level is None:
                warnings.append(f"word_numbering_unresolved: 段落{paragraph_index}引用了缺失的numId/ilvl")
            else:
                count = counters.setdefault(num_id, {})
                ilvl = level_id if level_id is not None else 0
                # Word defaults a nested level to restart after the
                # immediately preceding level. lvlRestart is 1-based,
                # and zero means that the level never restarts.
                for deeper in tuple(count):
                    if deeper <= ilvl:
                        continue
                    deeper_def = levels.get(deeper, {})
                    restart_after = deeper_def.get("lvl_restart")
                    restart_after = deeper if restart_after is None else restart_after
                    if restart_after and ilvl + 1 == restart_after:
                        del count[deeper]
                if ilvl not in count:
                    overrides = levels.get(-1, {}).get("start_overrides", {})
                    count[ilvl] = overrides.get(ilvl, level["start"]) - 1
                count[ilvl] += 1
                fmt = "decimal" if level["is_lgl"] and ilvl > 0 else level["num_fmt"]
                if fmt not in {"decimal", "decimalZero", "lowerRoman", "upperRoman", "lowerLetter", "upperLetter", "bullet", "none"}:
                    warnings.append(f"word_number_format_unsupported: 不支持的编号格式{fmt}，使用十进制回退")
                    fmt = "decimal"
                template = level["level_text"]
                if template is None:
                    template = f"%{ilvl + 1}."
                def substitute(match: re.Match[str]) -> str:
                    referenced = int(match.group(1)) - 1
                    referenced_level = levels.get(referenced)
                    if referenced_level is None:
                        return ""
                    if referenced not in count:
                        overrides = levels.get(-1, {}).get("start_overrides", {})
                        ref_value = overrides.get(referenced, referenced_level["start"])
                    else:
                        ref_value = count[referenced]
                    ref_fmt = "decimal" if level["is_lgl"] else referenced_level["num_fmt"]
                    if ref_fmt not in {"decimal", "decimalZero", "lowerRoman", "upperRoman", "lowerLetter", "upperLetter", "bullet", "none"}:
                        ref_fmt = "decimal"
                    return _format_number(ref_value, ref_fmt)
                marker = re.sub(r"%([1-9])", substitute, template)
                entry.update(marker=marker, suffix=level["suffix"], num_id=num_id, level=ilvl,
                             format=fmt, value=count[ilvl])
        yield entry
