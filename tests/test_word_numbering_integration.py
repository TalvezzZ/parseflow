from __future__ import annotations

import base64
import zipfile
from pathlib import Path

from bs4 import BeautifulSoup

from app.documents.models import FileInput, ParseContext
from app.skills.word.adapters.mammoth import MammothProvider

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def paragraph(text, num=None, level=0, image=False):
    properties = f'<w:pPr><w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="{num}"/></w:numPr></w:pPr>' if num else ''
    drawing = '''<w:r><w:drawing><wp:inline xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"><wp:extent cx="100000" cy="100000"/><a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:nvPicPr><pic:cNvPr id="1" name="Image"/><pic:cNvPicPr/></pic:nvPicPr><pic:blipFill><a:blip r:embed="rImage"/></pic:blipFill><pic:spPr/></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r>''' if image else ''
    return f'<w:p>{properties}<w:r><w:t>{text}</w:t></w:r>{drawing}</w:p>'


def make_docx(path: Path, body=None):
    numbering = f'''<w:numbering xmlns:w="{W}"><w:abstractNum w:abstractNumId="1"><w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="lowerRoman"/><w:lvlText w:val="%1."/><w:suff w:val="space"/></w:lvl></w:abstractNum><w:abstractNum w:abstractNumId="2"><w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1"/><w:suff w:val="space"/></w:lvl><w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1.%2"/><w:suff w:val="space"/></w:lvl></w:abstractNum><w:num w:numId="1"><w:abstractNumId w:val="1"/></w:num><w:num w:numId="2"><w:abstractNumId w:val="2"/></w:num></w:numbering>'''
    if body is None:
        body = paragraph('前言') + paragraph('第一条',1) + paragraph('第二条',1) + paragraph('项目预算表单',2,image=True) + paragraph('预算明细',2,1) + paragraph('结尾')
    with zipfile.ZipFile(path,'w',zipfile.ZIP_DEFLATED) as z:
        z.writestr('[Content_Types].xml','''<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/><Override PartName="/word/numbering.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/></Types>''')
        z.writestr('_rels/.rels',f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rDoc" Type="{R}/officeDocument" Target="word/document.xml"/></Relationships>')
        z.writestr('word/document.xml',f'<w:document xmlns:w="{W}" xmlns:r="{R}"><w:body>{body}<w:sectPr/></w:body></w:document>')
        z.writestr('word/numbering.xml',numbering)
        z.writestr('word/_rels/document.xml.rels',f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rNum" Type="{R}/numbering" Target="numbering.xml"/><Relationship Id="rImage" Type="{R}/image" Target="media/image1.png"/></Relationships>')
        z.writestr('word/media/image1.png',base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII='))


def test_real_docx_list_markers_survive_and_images_remain_in_place(tmp_path):
    source=tmp_path/'numbered.docx'
    make_docx(source)
    result=MammothProvider()._parse_sync(ParseContext(file=FileInput(file_id='word-number',path=str(source)),metadata={'artifact_dir':str(tmp_path/'out')}))
    assert result.status=='success', result.error
    doc=result.document
    text=doc.representations['plain_text']
    assert 'i. 第一条' in text
    assert 'ii. 第二条' in text
    assert '1 项目预算表单' in text
    assert '1.1 预算明细' in text
    html=doc.representations['html']
    soup=BeautifulSoup(html,'html.parser')
    assert soup.find('ol') is not None
    assert len(doc.images)==1
    assert (tmp_path/'out'/doc.images[0]['relative_path']).is_file()
    assert html.index('1 项目预算表单')<html.index('<img')<html.index('1.1 预算明细')
    assert [b.text for b in doc.blocks if b.kind=='list'] == ['i. 第一条', 'ii. 第二条', '1 项目预算表单', '1.1 预算明细']
    for item in soup.select('li[data-word-marker]'):
        assert item.get('style') == 'list-style-type: none'
    assert 'WORDNUMBER' not in html
    assert '1. i.' not in doc.representations['markdown']
    assert doc.representations['markdown'].count('预算明细') == 1
    assert soup.get_text('\n', strip=True) == text
    assert len([block for block in doc.blocks if block.kind == 'image']) == 1


def test_numbered_bold_runs_and_table_cells_stay_in_same_text_flow(tmp_path):
    source = tmp_path / "formatted.docx"
    bold = paragraph("加粗编号项", 1).replace("<w:r><w:t>", "<w:r><w:rPr><w:b/></w:rPr><w:t>")
    cell = paragraph("表格内编号", 2)
    table = f'<w:tbl><w:tr><w:tc>{cell}</w:tc></w:tr></w:tbl>'
    make_docx(source, bold + table + paragraph("1. 手工编号正文"))
    result = MammothProvider()._parse_sync(ParseContext(file=FileInput(file_id="formatted", path=str(source)),
        metadata={"artifact_dir": str(tmp_path / "out")}))
    assert result.status == "success", result.warnings
    doc = result.document
    assert "i. 加粗编号项" in doc.representations["plain_text"]
    assert "i.\n加粗编号项" not in doc.representations["plain_text"]
    assert "<strong>i. 加粗编号项</strong>" in doc.representations["html"]
    assert doc.tables[0]["rows"] == [["1 表格内编号"]]
    assert "1. 手工编号正文" in doc.representations["plain_text"]
    assert "WORDNUMBER" not in doc.representations["markdown"]


def test_numbering_only_change_affects_plain_text(tmp_path):
    results = []
    for prefix, numbering_id in (("roman", 1), ("decimal", 2)):
        source = tmp_path / f"{prefix}.docx"
        make_docx(source, paragraph("相同正文", numbering_id))
        result = MammothProvider()._parse_sync(ParseContext(file=FileInput(file_id=prefix, path=str(source)),
            metadata={"artifact_dir": str(tmp_path / prefix)}))
        assert result.status == "success", result.warnings
        results.append(result.document.representations["plain_text"])
    assert results == ["i. 相同正文", "1 相同正文"]


def test_list_block_extraction_does_not_duplicate_children_or_images():
    soup = BeautifulSoup('<ol><li data-word-marker="1."><p>1. Parent<img src="images/a.png"/></p><ol><li data-word-marker="1.1">1.1 Child</li></ol></li></ol>', 'html.parser')
    blocks, tables = MammothProvider._extract_blocks(soup)
    assert [block.text for block in blocks if block.kind == "list"] == ["1. Parent", "1.1 Child"]
    assert len([block for block in blocks if block.kind == "image"]) == 1
    assert tables == []
