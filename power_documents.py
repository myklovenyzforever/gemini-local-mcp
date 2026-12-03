import csv
import io
import math
import posixpath
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from fastmcp.exceptions import ToolError


XML_LIMIT = 32 * 1024 * 1024
PDF_TEXT_LIMIT = 64 * 1024


def _name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _attr(element: ET.Element, name: str, default: str = "") -> str:
    return next((value for key, value in element.attrib.items() if _name(key) == name), default)


def _read_xml(package: zipfile.ZipFile, member: str, *, optional: bool = False) -> ET.Element | None:
    try:
        info = package.getinfo(member)
    except KeyError:
        if optional:
            return None
        raise ToolError(f"The document is missing {member}.") from None
    if info.file_size > XML_LIMIT:
        raise ToolError("Document XML parts must be at most 32 MiB uncompressed.")
    with package.open(info) as stream:
        data = stream.read(XML_LIMIT + 1)
    if len(data) > XML_LIMIT or b"<!DOCTYPE" in data.replace(b"\x00", b""):
        raise ToolError("Document XML is too large or uses an unsupported document type declaration.")
    return ET.fromstring(data)


def _text(element: ET.Element) -> str:
    chunks = []
    for node in element.iter():
        name = _name(node.tag)
        if name == "t":
            chunks.append(node.text or "")
        elif name == "tab":
            chunks.append("\t")
        elif name in ("br", "cr"):
            chunks.append("\n")
    return "".join(chunks)


def _table(rows: list[list]) -> str:
    width = max((len(row) for row in rows), default=0)
    if not width:
        return ""

    def line(row: list) -> str:
        cells = [
            str(value if value is not None else "").replace("\\", "\\\\").replace("|", "\\|")
            .replace("\r\n", "<br>").replace("\n", "<br>").replace("\r", "<br>")
            for value in row
        ]
        return "| " + " | ".join(cells + [""] * (width - len(cells))) + " |"

    return "\n".join([line(rows[0]), line(["---"] * width), *(line(row) for row in rows[1:])])


def _media(package: zipfile.ZipFile, prefix: str) -> list[dict]:
    return [
        {"member": info.filename, "bytes": info.file_size}
        for info in package.infolist()
        if info.filename.startswith(prefix) and not info.is_dir()
    ]


def _word_document(package: zipfile.ZipFile) -> dict:
    document = _read_xml(package, "word/document.xml")
    body = document.find("{*}body")
    if body is None:
        raise ToolError("The Word document has no body.")
    styles = _read_xml(package, "word/styles.xml", optional=True)
    style_names = {}
    if styles is not None:
        for style in styles.findall("{*}style"):
            name = style.find("{*}name")
            if name is not None:
                style_names[_attr(style, "styleId")] = _attr(name, "val")

    paragraphs, tables, sections = [], [], []
    for node in body:
        if _name(node.tag) == "p":
            value = _text(node)
            if not value.strip():
                continue
            style = node.find("{*}pPr/{*}pStyle")
            style_id = _attr(style, "val") if style is not None else ""
            for style_name in (style_names.get(style_id, ""), style_id):
                heading = re.fullmatch(r"heading\s*(\d+)", style_name, re.IGNORECASE)
                if heading:
                    value = "#" * min(3, max(1, int(heading[1]))) + " " + value
                    break
            paragraphs.append(value)
            sections.append(value)
        elif _name(node.tag) == "tbl":
            table = _table([
                ["\n".join(_text(p) for p in cell.findall("{*}p")) for cell in row.findall("{*}tc")]
                for row in node.findall("{*}tr")
            ])
            if table:
                tables.append(table)
                sections.append(table)

    comments_xml = _read_xml(package, "word/comments.xml", optional=True)
    comments = [
        {
            "id": _attr(comment, "id"),
            "author": _attr(comment, "author"),
            "date": _attr(comment, "date"),
            "text": "\n".join(_text(p) for p in comment.findall("{*}p")),
        }
        for comment in comments_xml.findall("{*}comment")
    ] if comments_xml is not None else []
    return {
        "format": "docx", "text": "\n\n".join(sections), "paragraphs": paragraphs, "tables": tables,
        "comments": comments, "embedded_images": _media(package, "word/media/"),
    }


def _relationships(package: zipfile.ZipFile, part: str, *, optional: bool = False) -> dict[str, tuple[str, str]]:
    folder, name = posixpath.split(part)
    relationships = _read_xml(package, f"{folder}/_rels/{name}.rels", optional=optional)
    if relationships is None:
        return {}
    targets = {}
    for entry in relationships:
        if entry.get("TargetMode", "").casefold() == "external":
            continue
        target = entry.get("Target", "")
        if not target or ":" in target or "\\" in target:
            continue
        member = posixpath.normpath(target.lstrip("/") if target.startswith("/") else posixpath.join(folder, target))
        if member.startswith(folder.split("/")[0] + "/"):
            targets[entry.get("Id", "")] = (entry.get("Type", ""), member)
    return targets


def _cell_value(cell: ET.Element, strings: list[str]):
    kind = cell.get("t", "n")
    if kind == "inlineStr":
        return _text(cell)
    raw = cell.findtext("{*}v")
    if raw is None:
        return None
    if kind == "s":
        index = int(raw)
        if not 0 <= index < len(strings):
            raise ToolError("A worksheet cell refers to a missing shared string.")
        return strings[index]
    if kind == "b":
        return raw == "1"
    if kind == "n":
        try:
            return int(raw)
        except ValueError:
            try:
                value = float(raw)
                return value if math.isfinite(value) else raw
            except ValueError:
                pass
    return raw


def _spreadsheet(package: zipfile.ZipFile, sheet: str | None, start_row: int, max_rows: int) -> dict:
    workbook = _read_xml(package, "xl/workbook.xml")
    relationships = _relationships(package, "xl/workbook.xml")
    sheets = {
        entry.get("name", ""): _attr(entry, "id")
        for entry in workbook.findall("{*}sheets/{*}sheet")
    }
    if not sheets:
        raise ToolError("The workbook has no sheets.")
    selected = next(iter(sheets)) if sheet is None else sheet
    if selected not in sheets:
        raise ToolError("The requested sheet does not exist.")
    target = relationships.get(sheets[selected])
    if not target or not target[1].endswith(".xml"):
        raise ToolError("The selected worksheet has no internal XML part.")

    shared = _read_xml(package, "xl/sharedStrings.xml", optional=True)
    strings = [_text(entry) for entry in shared.findall("{*}si")] if shared is not None else []
    worksheet = _read_xml(package, target[1])
    data: dict[int, list] = {}
    row_number = total_rows = 0
    for row in worksheet.findall("{*}sheetData/{*}row"):
        row_number = int(row.get("r", str(row_number + 1)))
        total_rows = max(total_rows, row_number)
        if not start_row <= row_number < start_row + max_rows:
            continue
        col = 0
        values = []
        for cell in row.findall("{*}c"):
            reference = cell.get("r", "")
            if reference:
                match = re.fullmatch(r"([A-Za-z]{1,3})[1-9][0-9]*", reference)
                if not match:
                    raise ToolError("The worksheet contains an invalid cell reference.")
                col = 0
                for letter in match[1].upper():
                    col = 26 * col + ord(letter) - ord("A") + 1
            else:
                col += 1
            if not 1 <= col <= 16_384:
                raise ToolError("The worksheet exceeds the Excel column limit.")
            if len(values) < col:
                values.extend([None] * (col - len(values)))
            values[col - 1] = _cell_value(cell, strings)
        data[row_number] = values

    rows = [data.get(number, []) for number in range(start_row, min(total_rows + 1, start_row + max_rows))]
    return {
        "format": "xlsx", "sheets": list(sheets), "sheet": selected, "total_rows": total_rows,
        "start_row": start_row, "rows": rows, "markdown": _table(rows),
    }


def _delimited(path: Path, start_row: int, max_rows: int) -> dict:
    with path.open("rb") as stream:
        raw = stream.read(XML_LIMIT + 1)
    if len(raw) > XML_LIMIT:
        raise ToolError("Delimited files must be at most 32 MiB.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("gb18030")
    kind = path.suffix.casefold()[1:]
    rows, total_rows = [], 0
    for total_rows, row in enumerate(csv.reader(io.StringIO(text, newline=""), delimiter="\t" if kind == "tsv" else ","), 1):
        if start_row <= total_rows < start_row + max_rows:
            rows.append(row)
    return {
        "format": kind, "sheets": [path.stem], "sheet": path.stem, "total_rows": total_rows,
        "start_row": start_row, "rows": rows, "markdown": _table(rows),
    }


def _slide_notes(package: zipfile.ZipFile, member: str, number: int) -> str:
    links = _relationships(package, member, optional=True)
    notes_member = next((path for kind, path in links.values() if kind.endswith("/notesSlide")), None)
    notes = _read_xml(package, notes_member or f"ppt/notesSlides/notesSlide{number}.xml", optional=True)
    if notes is None:
        return ""
    speaker_shapes = [
        shape for shape in notes.findall(".//{*}sp")
        if any(ph.get("type") == "body" for ph in shape.findall(".//{*}ph"))
    ]
    return "\n".join(
        value for shape in (speaker_shapes or [notes])
        for paragraph in shape.findall(".//{*}p") if (value := _text(paragraph).strip())
    )


def _presentation(package: zipfile.ZipFile, start_page: int, end_page: int) -> dict:
    members = sorted(
        (int(match[1]), name) for name in package.namelist()
        if (match := re.fullmatch(r"ppt/slides/slide(\d+)\.xml", name))
    )
    slides = []
    for number, member in members[start_page - 1 : end_page]:
        slide = _read_xml(package, member)
        slide_tables = slide.findall(".//{*}tbl")
        table_paragraphs = {node for table in slide_tables for node in table.findall(".//{*}p")}
        text = "\n".join(
            value for node in slide.findall(".//{*}p")
            if node not in table_paragraphs and (value := _text(node).strip())
        )
        tables = [
            _table([
                ["\n".join(_text(p) for p in cell.findall(".//{*}p")) for cell in row.findall("{*}tc")]
                for row in table.findall("{*}tr")
            ])
            for table in slide_tables
        ]
        slides.append({"number": number, "text": text, "tables": tables, "notes": _slide_notes(package, member, number)})
    return {
        "format": "pptx", "total_slides": len(members), "slides": slides,
        "embedded_images": _media(package, "ppt/media/"),
    }


def _pdf_document(path: Path, start_page: int, end_page: int) -> dict:
    try:
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError
    except ImportError:
        raise ToolError("PDF text extraction requires pypdf. Install it with pip install 'pypdf>=5.0.0'.") from None

    try:
        with path.open("rb") as stream:
            reader = PdfReader(stream)
            if reader.is_encrypted and not reader.decrypt(""):
                raise ToolError("Password-protected PDFs are not supported.")
            total = len(reader.pages)
            metadata = {str(key): str(value)[:2048] for key, value in (reader.metadata or {}).items()}
            outline = []
            stack = [iter(reader.outline)]
            while stack and len(outline) < 200:
                entry = next(stack[-1], None)
                if entry is None:
                    stack.pop()
                elif isinstance(entry, list):
                    stack.append(iter(entry))
                elif (title := getattr(entry, "title", None)):
                    outline.append(str(title)[:512])
            pages = []
            remaining = PDF_TEXT_LIMIT
            end = min(total, end_page, start_page + 39)
            truncated = end < min(total, end_page)
            for number in range(start_page, end + 1):
                text = (reader.pages[number - 1].extract_text() or "").encode("utf-8", errors="replace")
                if len(text) > remaining:
                    truncated = True
                pages.append({"page": number, "text": text[:remaining].decode("utf-8", errors="ignore")})
                remaining -= min(len(text), remaining)
                if not remaining:
                    truncated = truncated or number < end
                    break
    except (PdfReadError, OSError, ValueError) as exc:
        raise ToolError(f"Could not read the PDF: {exc}") from None
    return {"format": "pdf", "total_pages": total, "metadata": metadata, "outline_titles": outline,
            "pages": pages, "truncated": truncated}


def read_document(path: Path, sheet: str | None, start_page: int, end_page: int, start_row: int, max_rows: int) -> dict:
    suffix = path.suffix.casefold()
    if suffix in (".pdf", ".pptx") and not 1 <= start_page <= end_page:
        raise ToolError("Use positive page numbers with start_page <= end_page.")
    if suffix in (".xlsx", ".csv", ".tsv") and (start_row < 1 or max_rows < 1):
        raise ToolError("start_row and max_rows must be positive.")
    max_rows = min(max_rows, 300)
    try:
        if suffix == ".pdf":
            return _pdf_document(path, start_page, end_page)
        if suffix in (".csv", ".tsv"):
            if sheet is not None and sheet != path.stem:
                raise ToolError("Delimited files have one sheet named after the file.")
            return _delimited(path, start_row, max_rows)
        if suffix in (".docx", ".xlsx", ".pptx"):
            with zipfile.ZipFile(path) as package:
                if suffix == ".docx":
                    return _word_document(package)
                if suffix == ".xlsx":
                    return _spreadsheet(package, sheet, start_row, max_rows)
                return _presentation(package, start_page, end_page)
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, ET.ParseError, csv.Error) as exc:
        if isinstance(exc, ToolError):
            raise
        raise ToolError(f"Could not read the document: {exc}") from None
    raise ToolError("Choose a .docx, .xlsx, .csv, .tsv, .pptx, or .pdf document.")
