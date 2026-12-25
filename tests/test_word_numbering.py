from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from app.security.budgets import ResourceBudgetExceeded
from app.skills.word.numbering import numbered_paragraphs, resolve_numbering

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
PR = "http://schemas.openxmlformats.org/package/2006/relationships"


def _document(paragraphs: str) -> str:
    return f'''<w:document xmlns:w="{W}"><w:body>{paragraphs}<w:sectPr/></w:body></w:document>'''


def _p(text: str, num: str | None = None, level: int | None = None, style: str | None = None) -> str:
    ppr = ""
    if num is not None or level is not None or style is not None:
        ppr = "<w:pPr>"
        if style is not None:
            ppr += f'<w:pStyle w:val="{style}"/>'
        if num is not None or level is not None:
            ppr += "<w:numPr>"
            if level is not None:
                ppr += f'<w:ilvl w:val="{level}"/>'
            if num is not None:
                ppr += f'<w:numId w:val="{num}"/>'
            ppr += "</w:numPr>"
        ppr += "</w:pPr>"
    return f"<w:p>{ppr}<w:r><w:t>{text}</w:t></w:r></w:p>"


def _level(ilvl: int, number_format="decimal", text=None, start=1, suffix="tab", extra=""):
    level_text = f"%{ilvl+1}." if text is None else text
    return f'''<w:lvl w:ilvl="{ilvl}"><w:start w:val="{start}"/><w:numFmt w:val="{number_format}"/><w:lvlText w:val="{level_text}"/><w:suff w:val="{suffix}"/>{extra}</w:lvl>'''


def _numbering(levels: list[str], nums: str = '<w:num w:numId="7"><w:abstractNumId w:val="5"/></w:num>'):
    return f'''<w:numbering xmlns:w="{W}"><w:abstractNum w:abstractNumId="5">{''.join(levels)}</w:abstractNum>{nums}</w:numbering>'''


def _write_docx(path: Path, document: str, numbering: str | None = None, styles: str | None = None,
                *, rels: str | None = None, numbering_part="word/numbering.xml"):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", document)
        if numbering is not None:
            archive.writestr(numbering_part, numbering)
        if styles is not None:
            archive.writestr("word/styles.xml", styles)
        if rels is not None:
            archive.writestr("word/_rels/document.xml.rels", rels)


def test_decimal_numbering_and_all_paragraph_alignment_including_tables(tmp_path):
    path = tmp_path / "basic.docx"
    table = f'<w:tbl><w:tr><w:tc>{_p("table item", "7")}</w:tc></w:tr></w:tbl>'
    _write_docx(path, _document(_p("plain") + _p("first", "7") + table + _p("last", "7")),
                _numbering([_level(0, "decimal", "%1)")]))
    result = resolve_numbering(path)
    assert [(p["paragraph_index"], p["text"], p["marker"]) for p in result.paragraphs] == [
        (0, "plain", None), (1, "first", "1)"), (2, "table item", "2)"), (3, "last", "3)")]
    assert result.paragraphs[1]["suffix"] == "tab"


def test_number_format_roman_letters_decimalzero_bullet_none_and_suffix(tmp_path):
    path = tmp_path / "formats.docx"
    nums = "".join(f'<w:num w:numId="{num}"><w:abstractNumId w:val="{num}"/></w:num>' for num in range(10, 16))
    definitions = "".join(f'<w:abstractNum w:abstractNumId="{num}">{_level(0,fmt,text, start, suffix)}</w:abstractNum>'
        for num, fmt, text, start, suffix in [
            (10, "lowerRoman", "%1.", 4, "space"), (11, "upperRoman", "%1.", 9, "nothing"),
            (12, "lowerLetter", "%1.", 27, "tab"), (13, "upperLetter", "%1.", 28, "tab"),
            (14, "decimalZero", "%1.", 3, "tab"), (15, "bullet", "▪", 1, "nothing")])
    numbering = f'<w:numbering xmlns:w="{W}">{definitions}{nums}</w:numbering>'
    document = _document("".join(_p(f"n{num}", str(num)) for num in range(10, 16)) + _p("disabled", "0") + _p("unmarked"))
    _write_docx(path, document, numbering)
    entries = numbered_paragraphs(path)
    assert [entry["marker"] for entry in entries] == ["iv.", "IX.", "aa.", "AB.", "03.", "▪", None, None]
    assert [entries[i]["suffix"] for i in range(6)] == ["space", "nothing", "tab", "tab", "tab", "nothing"]
    assert entries[6]["num_id"] is None


def test_start_override_level_override_multilevel_restart_and_distinct_ids(tmp_path):
    path = tmp_path / "multilevel.docx"
    levels = [_level(0, "lowerRoman", "%1.", start=1),
              _level(1, "lowerLetter", "%1.%2)", start=1),
              _level(2, "decimal", "%1.%2.%3", start=1)]
    nums = '''<w:num w:numId="7"><w:abstractNumId w:val="5"/><w:lvlOverride w:ilvl="0"><w:startOverride w:val="3"/></w:lvlOverride>
    <w:lvlOverride w:ilvl="1"><w:startOverride w:val="5"/><w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="upperLetter"/><w:lvlText w:val="%1.%2)"/><w:suff w:val="space"/></w:lvl></w:lvlOverride></w:num>
    <w:num w:numId="8"><w:abstractNumId w:val="5"/></w:num>'''
    sequence = [_p("A", "7", 0), _p("B", "7", 1), _p("C", "7", 1), _p("D", "8", 0),
                _p("E", "7", 2), _p("F", "7", 0), _p("G", "7", 1), _p("H", "7", 2)]
    _write_docx(path, _document("".join(sequence)), _numbering(levels, nums))
    result = resolve_numbering(path)
    assert [entry["marker"] for entry in result.paragraphs] == ["iii.", "iii.E)", "iii.F)", "i.",
        "iii.F.1", "iv.", "iv.E)", "iv.E.1"]
    assert [entry["num_id"] for entry in result.paragraphs] == [7, 7, 7, 8, 7, 7, 7, 7]
    assert result.paragraphs[1]["suffix"] == "space"


def test_legal_numbering_uses_decimal_on_all_levels(tmp_path):
    path = tmp_path / "legal.docx"
    levels = [_level(0, "lowerRoman", "%1."), _level(1, "lowerLetter", "%1.%2)", extra="<w:isLgl/>")]
    _write_docx(path, _document(_p("one", "7", 0) + _p("nested", "7", 1)), _numbering(levels))
    entries = numbered_paragraphs(path)
    assert [item["marker"] for item in entries] == ["i.", "1.1)"]


def test_style_basedon_numbering_and_direct_level_inheritance(tmp_path):
    path = tmp_path / "style.docx"
    styles = f'''<w:styles xmlns:w="{W}">
      <w:style w:type="paragraph" w:styleId="ListBase"><w:pPr><w:numPr><w:numId w:val="7"/><w:ilvl w:val="0"/></w:numPr></w:pPr></w:style>
      <w:style w:type="paragraph" w:styleId="ListChild"><w:basedOn w:val="ListBase"/><w:pPr><w:numPr><w:ilvl w:val="1"/></w:numPr></w:pPr></w:style>
    </w:styles>'''
    document = _document(_p("first", style="ListBase") + _p("child", style="ListChild") + _p("next", "7"))
    _write_docx(path, document, _numbering([_level(0), _level(1, "lowerLetter", "%1.%2)")]), styles)
    entries = numbered_paragraphs(path)
    assert [(item["num_id"], item["level"], item["marker"]) for item in entries] == [
        (7, 0, "1."), (7, 1, "1.a)"), (7, 0, "2.")]


def test_numbering_relationship_target_and_unsupported_format_warning(tmp_path):
    path = tmp_path / "custom-numbering.docx"
    relationships = f'''<Relationships xmlns="{REL_NS}"><Relationship Id="rDoc" Type="{R}/officeDocument" Target="word/document.xml"/>
      <Relationship Id="rNum" Type="{R}/numbering" Target="numbers/custom.xml"/></Relationships>'''
    numbering = _numbering([_level(0, "chicago", "%1.")])
    _write_docx(path, _document(_p("one", "7")), numbering,
        rels=relationships, numbering_part="word/numbers/custom.xml")
    result = resolve_numbering(path)
    assert result.paragraphs[0]["marker"] == "1."
    assert any("word_number_format_unsupported" in warning for warning in result.warnings)


def test_missing_and_canceled_numbering_warn_or_leave_unmarked(tmp_path):
    path = tmp_path / "missing.docx"
    _write_docx(path, _document(_p("missing", "99") + _p("canceled", "0")), _numbering([_level(0)]))
    result = resolve_numbering(path)
    assert result.paragraphs[0]["marker"] is None
    assert result.paragraphs[1]["num_id"] is None
    assert any("word_numbering_unresolved" in warning for warning in result.warnings)


def test_bad_zip_is_rejected(tmp_path):
    path = tmp_path / "bad.docx"
    path.write_bytes(b"not a docx")
    with pytest.raises(ResourceBudgetExceeded):
        resolve_numbering(path)


def test_lvl_restart_zero_continues_nested_sequence(tmp_path):
    path = tmp_path / "never-restart.docx"
    levels = [_level(0), _level(1, "decimal", "%1.%2", extra='<w:lvlRestart w:val="0"/>')]
    body = _p("parent1", "7", 0) + _p("child1", "7", 1) + _p("parent2", "7", 0) + _p("child2", "7", 1)
    _write_docx(path, _document(body), _numbering(levels))
    assert [item["marker"] for item in numbered_paragraphs(path)] == ["1.", "1.1", "2.", "2.2"]


def test_none_format_empty_marker_and_canceled_inherited_numbering(tmp_path):
    path = tmp_path / "none.docx"
    styles = f'<w:styles xmlns:w="{W}"><w:style w:type="paragraph" w:styleId="N"><w:pPr><w:numPr><w:numId w:val="7"/></w:numPr></w:pPr></w:style></w:styles>'
    _write_docx(path, _document(_p("hidden marker", "7") + _p("canceled", "0", style="N")),
                _numbering([_level(0, "none", "%1")]), styles)
    entries = numbered_paragraphs(path)
    assert entries[0]["marker"] == ""
    assert entries[1]["marker"] is None



def test_partial_level_override_keeps_abstract_format_text_suffix(tmp_path):
    path = tmp_path / "partial-level-override.docx"
    nums = '<w:num w:numId="7"><w:abstractNumId w:val="5"/><w:lvlOverride w:ilvl="0"><w:lvl w:ilvl="0"><w:start w:val="3"/></w:lvl></w:lvlOverride></w:num>'
    _write_docx(path, _document(_p("first", "7") + _p("second", "7")),
                _numbering([_level(0, "lowerRoman", "[%1]", suffix="space")], nums))
    result = numbered_paragraphs(path)
    assert [entry["marker"] for entry in result] == ["[iii]", "[iv]"]
    assert result[0]["suffix"] == "space"


def test_abstract_level_style_mapping_with_inheritance_and_direct_overrides(tmp_path):
    path = tmp_path / "style-level.docx"
    styles = f'''<w:styles xmlns:w="{W}">
      <w:style w:type="paragraph" w:styleId="Heading1"><w:pPr><w:numPr><w:numId w:val="7"/><w:ilvl w:val="0"/></w:numPr></w:pPr></w:style>
      <w:style w:type="paragraph" w:styleId="Heading2"><w:basedOn w:val="Heading1"/><w:pPr><w:numPr><w:ilvl w:val="0"/></w:numPr></w:pPr></w:style>
      <w:style w:type="paragraph" w:styleId="Derived"><w:basedOn w:val="Heading2"/></w:style>
    </w:styles>'''
    levels = [_level(0, "decimal", "%1", extra='<w:pStyle w:val="Heading1"/>'),
              _level(1, "decimal", "%1.%2", extra='<w:pStyle w:val="Heading2"/>')]
    body = (_p("first", style="Heading1") + _p("second", style="Heading2") +
            _p("derived", style="Derived") + _p("explicit", "7", 0, "Heading2") +
            _p("canceled", "0", 1, "Heading2"))
    _write_docx(path, _document(body), _numbering(levels), styles)
    entries = numbered_paragraphs(path)
    assert [entry["marker"] for entry in entries] == ["1", "1.1", "1.2", "2", None]
    assert [entry["level"] for entry in entries] == [0, 1, 1, 0, None]


def test_first_nested_item_uses_ancestor_start_without_advancing_it(tmp_path):
    path = tmp_path / "first-nested.docx"
    levels = [_level(0, "decimal", "%1", start=3), _level(1, "decimal", "%1.%2", start=2)]
    body = _p("nested first", "7", 1) + _p("parent first", "7", 0) + _p("nested after parent", "7", 1)
    _write_docx(path, _document(body), _numbering(levels))
    assert [entry["marker"] for entry in numbered_paragraphs(path)] == ["3.2", "3", "3.2"]
