import asyncio
import mimetypes
import re
import tempfile
from uuid import uuid4
from pathlib import Path
from typing import Any

from app.documents.models import DocumentBlock, DocumentResult, ParseContext, ProviderError
from app.security.budgets import ResourceBudgetExceeded
from app.skills.providers import Provider, ProviderManifest, ProviderResult
from app.skills.word.numbering import NumberingResult, resolve_numbering


class MammothProvider(Provider):
    """使用 Mammoth 将 DOCX 转为语义 HTML/Markdown，并提取图片与自动编号。"""

    manifest = ProviderManifest(
        name="word.normal.mammoth",
        version="0.3.0",
        kind="word_parser",
        modes=["normal"],
        capabilities=["text", "html", "markdown", "headings", "tables", "images", "numbering"],
    )

    async def parse(self, context: ParseContext) -> ProviderResult:
        return await asyncio.to_thread(self._parse_sync, context)

    def _parse_sync(self, context: ParseContext) -> ProviderResult:
        try:
            import mammoth
            from bs4 import BeautifulSoup
            from markdownify import markdownify
        except ImportError:
            return ProviderResult(status="failed", provider_name=self.manifest.name,
                error=ProviderError(code="provider_unavailable", message="未安装 DOCX 解析依赖，请执行 uv sync", retryable=False))

        artifact_dir = self._artifact_dir(context)
        images_dir = artifact_dir / "images"
        images_dir.mkdir(parents=True, exist_ok=True)
        assets: list[dict[str, Any]] = []
        image_count = 0

        def convert_image(image):
            nonlocal image_count
            image_count += 1
            content_type = str(getattr(image, "content_type", "application/octet-stream"))
            extension = mimetypes.guess_extension(content_type) or ".bin"
            if extension == ".jpe":
                extension = ".jpg"
            filename = f"image-{image_count:04d}{extension}"
            image_path = images_dir / filename
            with image.open() as image_file:
                image_path.write_bytes(image_file.read())
            relative_path = f"images/{filename}"
            assets.append({"filename": filename, "path": str(image_path), "relative_path": relative_path, "mime_type": content_type})
            return {"src": relative_path, "alt": str(getattr(image, "description", "") or filename)}

        numbering_warnings: list[str] = []
        markers: dict[str, dict[str, Any]] = {}
        alignment_warnings: list[str] = []
        try:
            try:
                numbering = resolve_numbering(context.file.path)
            except ResourceBudgetExceeded:
                raise
            except Exception as exc:
                # Mammoth remains authoritative for its supported document structures.
                # A numbering-only inspection failure must not break legacy/fake readers.
                numbering_warnings.append(f"word_numbering_unavailable: {str(exc)[:512]}")
                numbering = NumberingResult()
            numbered = any(item.get("marker") is not None for item in numbering.paragraphs)
            with open(context.file.path, "rb") as docx_file:
                options = {"convert_image": mammoth.images.img_element(convert_image)}
                if numbered:
                    options["transform_document"] = self._numbering_transform(mammoth, numbering.paragraphs, markers, alignment_warnings)
                conversion = mammoth.convert_to_html(docx_file, **options)
            html = str(getattr(conversion, "value", "") or "")
            soup = BeautifulSoup(html, "html.parser")
            self._materialize_html_markers(soup, markers, alignment_warnings)
            html = str(soup)
            markdown_soup = BeautifulSoup(html, "html.parser")
            for item in markdown_soup.select("li[data-word-marker]"):
                item.name = "p"
            markdown = markdownify(str(markdown_soup), heading_style="ATX", escape_underscores=False)
            blocks, tables = self._extract_blocks(soup)
        except Exception as exc:
            return ProviderResult(status="failed", provider_name=self.manifest.name,
                error=ProviderError(code="provider_failed", message=str(exc), retryable=True))

        warnings = numbering_warnings + [self._message_text(message) for message in getattr(conversion, "messages", []) or []]
        warnings.extend(numbering.warnings)
        warnings.extend(alignment_warnings)
        text_chars = len(soup.get_text(" ", strip=True))
        if not html.strip() and not markdown.strip():
            return ProviderResult(status="failed", provider_name=self.manifest.name, warnings=warnings,
                error=ProviderError(code="quality_insufficient", message="DOCX 未提取到内容", retryable=False))

        metrics: dict[str, float | int | str] = {"blocks": len(blocks), "text_chars": text_chars,
            "tables": len(tables), "images": len(assets), "numbered_paragraphs": len(markers)}
        document = DocumentResult(document_id=context.file.file_id, source_file=context.file, document_type="docx",
            blocks=blocks, tables=tables, images=assets,
            representations={"html": html, "markdown": markdown, "plain_text": soup.get_text("\n", strip=True)},
            metadata={"artifact_dir": str(artifact_dir)},
            parser={"name": self.manifest.name, "version": self.manifest.version}, quality=metrics,
            warnings=warnings, provenance={"word_numbering": {"materialized_markers": int(metrics["numbered_paragraphs"]),
                                                               "resolver_warnings": numbering.warnings}})
        return ProviderResult(status="partial" if numbering_warnings or numbering.warnings or alignment_warnings else "success", provider_name=self.manifest.name, document=document,
                              warnings=warnings, metrics=metrics)

    @staticmethod
    def _numbering_transform(mammoth, paragraph_entries, markers, warnings):
        """Resolve in source paragraph order before all HTML-derived representations."""
        from mammoth.raw_text import extract_raw_text_from_element
        cursor = 0
        matched = set()
        token_prefix = "WORDNUMBER" + uuid4().hex

        def normalize(value):
            return " ".join(str(value).split())

        def prefix_first(children, prefix):
            children = list(children)
            if children and isinstance(children[0], mammoth.documents.Text):
                children[0] = children[0].copy(value=prefix + children[0].value)
            elif children and isinstance(children[0], mammoth.documents.HasChildren) and children[0].children:
                children[0] = children[0].copy(children=prefix_first(children[0].children, prefix))
            else:
                children.insert(0, mammoth.documents.text(prefix))
            return children

        def transform(paragraph):
            nonlocal cursor
            text = normalize(extract_raw_text_from_element(paragraph).rstrip())
            if cursor >= len(paragraph_entries):
                return paragraph
            if normalize(paragraph_entries[cursor].get("text", "")) != text:
                # Only resynchronize to an unambiguous source paragraph. Duplicate
                # text after unsupported fields must never receive guessed numbering.
                candidates = [index for index in range(cursor, len(paragraph_entries))
                              if normalize(paragraph_entries[index].get("text", "")) == text]
                if len(candidates) != 1:
                    cursor += 1
                    return paragraph
                cursor = candidates[0]
            entry = paragraph_entries[cursor]
            matched.add(cursor)
            cursor += 1
            marker = entry.get("marker")
            if marker is None:
                return paragraph
            token = token_prefix + str(entry["paragraph_index"]) + "END"
            markers[token] = entry
            suffix = {"tab": "\t", "space": " ", "nothing": ""}.get(entry.get("suffix"), "\t")
            return paragraph.copy(children=prefix_first(paragraph.children, token + str(marker) + suffix))

        paragraphs_transform = mammoth.transforms.paragraph(transform)
        def transform_document(document):
            result = paragraphs_transform(document)
            missing = [entry["paragraph_index"] for index, entry in enumerate(paragraph_entries)
                       if entry.get("marker") is not None and index not in matched]
            if missing:
                warnings.append(f"word_numbering_alignment: {len(missing)}个编号段落无法与转换内容可靠匹配，未猜测编号")
            return result
        return transform_document

    @staticmethod
    def _materialize_html_markers(soup, markers, warnings):
        seen = set()
        for node in list(soup.find_all(string=True)):
            value = str(node)
            if not markers or "WORDNUMBER" not in value:
                continue
            for match in re.finditer(r"WORDNUMBER[a-f0-9]{32}\d+END", str(node)):
                token = match.group(0)
                entry = markers.get(token)
                if entry is None:
                    continue
                value = value.replace(token, "", 1)
                seen.add(token)
                container = node.find_parent(["li", "p", "h1", "h2", "h3", "h4", "h5", "h6"])
                if container is not None:
                    container["data-word-marker"] = str(entry["marker"])
                    container["data-word-num-id"] = str(entry["num_id"])
                    container["data-word-level"] = str(entry["level"])
                    if container.name == "li":
                        container["style"] = "list-style-type: none"
            node.replace_with(value)
        if len(seen) != len(markers):
            warnings.append("word_numbering_alignment: 部分已恢复编号未在HTML中保留")

    @staticmethod
    def _artifact_dir(context: ParseContext) -> Path:
        configured = context.metadata.get("artifact_dir")
        if configured:
            directory = Path(str(configured))
            directory.mkdir(parents=True, exist_ok=True)
            return directory
        return Path(tempfile.mkdtemp(prefix=f"parse-agent-{context.file.file_id}-"))

    @classmethod
    def _extract_blocks(cls, soup) -> tuple[list[DocumentBlock], list[dict[str, Any]]]:
        blocks: list[DocumentBlock] = []
        tables: list[dict[str, Any]] = []
        root = soup.body or soup

        def extract_list(element) -> None:
            for item in element.find_all("li", recursive=False):
                # Exclude nested lists from the parent's text and emit
                # each child item once, in the original structural order.
                from bs4 import BeautifulSoup
                own = BeautifulSoup(str(item), "html.parser").find("li")
                for nested in own.find_all(["ul", "ol"]):
                    nested.decompose()
                text = own.get_text(" ", strip=True)
                metadata = {}
                if item.has_attr("data-word-marker"):
                    metadata["numbering"] = {
                        "marker": item["data-word-marker"],
                        "num_id": item.get("data-word-num-id"),
                        "level": item.get("data-word-level"),
                    }
                if text:
                    blocks.append(DocumentBlock(kind="list", text=text, metadata=metadata))
                for image in own.find_all("img"):
                    blocks.append(DocumentBlock(kind="image", metadata={"src": image.get("src", "")}))
                for nested in item.find_all(["ul", "ol"]):
                    if nested.find_parent("li") is item:
                        extract_list(nested)

        def walk(parent) -> None:
            for element in parent.find_all(recursive=False):
                name = element.name.lower()
                if name in {"h1", "h2", "h3", "h4", "h5", "h6"}:
                    text = element.get_text(" ", strip=True)
                    if text:
                        blocks.append(DocumentBlock(kind="heading", text=text, metadata={"level": int(name[1:])}))
                elif name in {"p", "blockquote", "pre"}:
                    text = element.get_text(" ", strip=True)
                    if text:
                        blocks.append(DocumentBlock(kind="text", text=text))
                    for image in element.find_all("img"):
                        blocks.append(DocumentBlock(kind="image", metadata={"src": image.get("src", "")}))
                elif name in {"ul", "ol"}:
                    extract_list(element)
                elif name == "table":
                    rows = [[cell.get_text(" ", strip=True) for cell in row.find_all(["th", "td"], recursive=False)]
                            for row in element.find_all("tr")]
                    table = {"rows": rows, "html": str(element)}
                    tables.append(table)
                    blocks.append(DocumentBlock(kind="table", text="\n".join(" | ".join(row) for row in rows), metadata=table))
                elif name == "img":
                    blocks.append(DocumentBlock(kind="image", metadata={"src": element.get("src", "")}))
                else:
                    walk(element)

        walk(root)
        return blocks, tables

    @staticmethod
    def _message_text(message: Any) -> str:
        return str(getattr(message, "message", message))
