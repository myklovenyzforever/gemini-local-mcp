import base64
import codecs
import csv
import io
import math
import posixpath
import re
import unicodedata
import zipfile
import zlib
from pathlib import Path
from xml.etree import ElementTree as ET

from fastmcp.exceptions import ToolError

from drive_files import ScopedFiles
from power_windows import image_dimensions


XML_LIMIT = 32 * 1024 * 1024
PDF_TEXT_LIMIT = 64 * 1024
SHEET_XML_BUDGET = 32 * 1024 * 1024
SHARED_XML_BUDGET = 8 * 1024 * 1024
CSV_BYTE_BUDGET = 32 * 1024 * 1024
TABLE_CELL_BUDGET = 128 * 1024
TABLE_CHAR_BUDGET = 1024 * 1024
WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_NS = "http://schemas.openxmlformats.org/package/2006"
DRAW_NS = "http://schemas.openxmlformats.org/drawingml/2006"
PRESENTATION_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
OFFICE_TYPE = "application/vnd.openxmlformats-officedocument"
EMU_PER_INCH = 914_400
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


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
            if style_id == "ListBullet" and node.find("{*}pPr/{*}numPr") is not None:
                value = "- " + value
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


def _cell_value(cell: ET.Element):
    kind = cell.get("t", "n")
    if kind == "inlineStr":
        return _text(cell)
    raw = cell.findtext("{*}v")
    if raw is None or raw == "":
        formula = cell.findtext("{*}f")
        if formula:
            return "=" + formula
        if raw is None:
            return None
    if kind == "s":
        index = int(raw)
        if index < 0:
            raise ToolError("A worksheet cell refers to a missing shared string.")
        return (index,)  # Resolved after reading the requested rows.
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


class _BudgetReached(Exception):
    pass


class _BudgetReader(io.RawIOBase):
    def __init__(self, stream, limit: int, *, xml: bool = False):
        self.stream = stream
        self.remaining = limit
        self.xml = xml
        self.tail = b""

    def readable(self):
        return True

    def readinto(self, buffer):
        if not self.remaining:
            if self.stream.read(1):
                raise _BudgetReached
            return 0
        block = self.stream.read(min(len(buffer), self.remaining))
        self.remaining -= len(block)
        if self.xml:
            probe = self.tail + block.replace(b"\0", b"")
            if b"<!DOCTYPE" in probe:
                raise ToolError("Document XML uses an unsupported document type declaration.")
            self.tail = probe[-8:]
        buffer[:len(block)] = block
        return len(block)


def _xml_records(package, member, tag, limit):
    # Detach completed records from their parent so iterparse retains only one row/string.
    with package.open(member) as raw:
        stack = []
        record = None
        for event, node in ET.iterparse(_BudgetReader(raw, limit, xml=True), events=("start", "end")):
            if event == "start":
                if _name(node.tag) == tag and record is None:
                    record = node
                    yield event, node
                stack.append(node)
            else:
                stack.pop()
                if node is record:
                    yield event, node
                    record = None
                if record is None and stack:
                    stack[-1].remove(node)
                    node.clear()


def _sheet_row(row: ET.Element):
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
        values[col - 1] = _cell_value(cell)
    return values


def _row_page(kind, sheets, selected, start, rows, total, reason, *, byte_offset=None, next_byte_offset=None):
    resumable = bool(reason and rows)
    return {"format": kind, "sheets": sheets, "sheet": selected, "start_row": start,
            "rows": rows, "markdown": _table(rows), "total_rows": total,
            "next_row": start + len(rows) if resumable else None,
            "next_byte_offset": next_byte_offset if resumable else None,
            "byte_offset": byte_offset, "resumable": resumable,
            "truncated": bool(reason), "budget_reason": reason}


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

    rows, needed = [], set()
    number = width = 0
    reason = None
    records = _xml_records(package, target[1], "row", SHEET_XML_BUDGET)
    try:
        for event, row in records:
            if event == "start":
                number = int(row.get("r", number + 1))
                while start_row + len(rows) < number and len(rows) < max_rows:
                    rows.append([])
                if len(rows) >= max_rows:
                    reason = "max_rows"
                    break
            elif number >= start_row:
                values = _sheet_row(row)
                width = max(width, len(values))
                if width * (len(rows) + 1) > TABLE_CELL_BUDGET:
                    reason = "table_cells"
                    break
                needed.update(v[0] for v in values if isinstance(v, tuple))
                rows.append(values)
    except _BudgetReached:
        reason = "sheet_bytes"
    finally:
        records.close()
    total = None if reason else number
    strings = {}
    if needed:
        member = "xl/sharedStrings.xml"
        if member not in package.namelist():
            raise ToolError("The workbook is missing its shared strings.")
        records = _xml_records(package, member, "si", SHARED_XML_BUDGET)
        try:
            index = 0
            for event, entry in records:
                if event == "end":
                    if index in needed:
                        strings[index] = _text(entry)
                        needed.remove(index)
                        if not needed:
                            break
                    index += 1
        except _BudgetReached:
            reason = "shared_string_bytes"
        finally:
            records.close()
        if needed and reason != "shared_string_bytes":
            raise ToolError("A worksheet cell refers to a missing shared string.")
    chars = 0
    for index, row in enumerate(rows):
        if any(isinstance(v, tuple) and v[0] in needed for v in row):
            del rows[index:]
            break
        row[:] = [strings[v[0]] if isinstance(v, tuple) else v for v in row]
        chars += sum(len(v) for v in row if isinstance(v, str))
        if chars > TABLE_CHAR_BUDGET:
            reason = "table_chars"
            del rows[index:]
            break
    return _row_page("xlsx", list(sheets), selected, start_row, rows, total, reason)


def _delimited(path: Path, start_row: int, max_rows: int, stream, byte_offset: int | None = None) -> dict:
    kind = path.suffix.casefold()[1:]
    if byte_offset is not None and (type(byte_offset) is not int or byte_offset < 0):
        raise ToolError("byte_offset must be a nonnegative integer or null.")
    for encoding in ("utf-8-sig", "gb18030"):
        stream.seek(byte_offset or 0)
        rows = []
        number = start_row - 1 if byte_offset else 0
        width = chars = consumed = 0
        reason = None
        last_row_end = byte_offset or 0
        decoder = codecs.getincrementaldecoder(encoding)()

        def lines():
            nonlocal consumed
            while True:
                remaining = CSV_BYTE_BUDGET - consumed
                if remaining <= 0:
                    if stream.read(1):
                        raise _BudgetReached
                    return
                raw = stream.readline(remaining + 1)
                if not raw:
                    return
                consumed += len(raw)
                if len(raw) > remaining:
                    raise _BudgetReached
                yield decoder.decode(raw)

        try:
            for row in csv.reader(lines(), delimiter="\t" if kind == "tsv" else ","):
                number += 1
                last_row_end = stream.tell()
                if number < start_row:
                    continue
                width = max(width, len(row))
                chars += sum(map(len, row))
                if width * (len(rows) + 1) > TABLE_CELL_BUDGET or chars > TABLE_CHAR_BUDGET:
                    reason = "table_size"
                    break
                rows.append(row)
                if len(rows) == max_rows:
                    position = stream.tell()
                    reason = "max_rows" if stream.read(1) else None
                    stream.seek(position)
                    break
        except UnicodeDecodeError:
            if encoding == "utf-8-sig":
                continue
            raise
        except _BudgetReached:
            reason = "csv_bytes"
        next_byte_offset = last_row_end if reason and rows else None
        total = number if not reason and byte_offset is None else None
        return _row_page(
            kind, [path.stem], path.stem, start_row, rows, total, reason,
            byte_offset=byte_offset, next_byte_offset=next_byte_offset,
        )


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
        title = subtitle = ""
        body_parts = []
        for shape in slide.findall(".//{*}sp"):
            shape_text = "\n".join(
                value for paragraph in shape.findall(".//{*}p") if (value := _text(paragraph).strip())
            )
            if not shape_text:
                continue
            properties = shape.find(".//{*}cNvPr")
            placeholder = shape.find(".//{*}ph")
            shape_name = _attr(properties, "name") if properties is not None else ""
            placeholder_type = _attr(placeholder, "type", "obj") if placeholder is not None else ""
            if placeholder_type in ("title", "ctrTitle") or shape_name == "Title":
                title = shape_text
            elif placeholder_type == "subTitle" or shape_name == "Subtitle":
                subtitle = shape_text
            else:
                body_parts.append(shape_text)
        table_rows = [
            [
                ["\n".join(_text(p) for p in cell.findall(".//{*}p")) for cell in row.findall("{*}tc")]
                for row in table.findall("{*}tr")
            ]
            for table in slide_tables
        ]
        slides.append({
            "number": number, "title": title, "subtitle": subtitle, "body": "\n".join(body_parts),
            "text": text, "tables": tables, "table_rows": table_rows,
            "notes": _slide_notes(package, member, number),
        })
    return {
        "format": "pptx", "total_slides": len(members), "slides": slides,
        "embedded_images": _media(package, "ppt/media/"),
    }


def _pdf_document(path: Path, start_page: int, end_page: int, files: ScopedFiles | None = None,
                  page_char_offset: int = 0) -> dict:
    try:
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError
    except ImportError:
        raise ToolError("PDF text extraction requires pypdf. Install it with pip install 'pypdf>=5.0.0'.") from None

    try:
        with (files.open_checked(path) if files else path.open("rb")) as stream:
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
            if type(page_char_offset) is not int or page_char_offset < 0:
                raise ToolError("page_char_offset must be a nonnegative integer.")
            pages = []
            remaining = PDF_TEXT_LIMIT
            end = min(total, end_page, start_page + 39)
            clipped_page = False
            next_page = None
            next_page_char_offset = 0
            for number in range(start_page, end + 1):
                text = reader.pages[number - 1].extract_text() or ""
                offset = page_char_offset if number == start_page else 0
                if offset > len(text):
                    raise ToolError("page_char_offset is beyond the end of the requested PDF page.")
                if offset == len(text) and number == start_page and page_char_offset:
                    continue
                segment = text[offset:]
                clipped = len(segment) > remaining
                portion = segment[:remaining]
                pages.append({"page": number, "text": portion, "text_truncated": clipped})
                remaining -= len(portion)
                if clipped:
                    clipped_page = True
                    next_page = number
                    next_page_char_offset = offset + len(portion)
                    break
                if remaining == 0:
                    next_page = number + 1 if number < total else None
                    break
            if next_page is None and pages and pages[-1]["page"] < total:
                next_page = pages[-1]["page"] + 1
    except (PdfReadError, OSError, ValueError) as exc:
        raise ToolError(f"Could not read the PDF: {exc}") from None
    return {"format": "pdf", "total_pages": total, "metadata": metadata, "outline_titles": outline,
            "pages": pages, "next_page": next_page, "next_page_char_offset": next_page_char_offset,
            "page_char_offset": page_char_offset, "truncated": clipped_page or next_page is not None}


def read_document(path: Path, sheet: str | None, start_page: int, end_page: int, start_row: int, max_rows: int,
                  *, files: ScopedFiles | None = None, byte_offset: int | None = None,
                  page_char_offset: int = 0) -> dict:
    suffix = path.suffix.casefold()
    if byte_offset is not None and suffix not in (".csv", ".tsv"):
        raise ToolError("byte_offset is only supported for CSV and TSV documents.")
    if page_char_offset and suffix != ".pdf":
        raise ToolError("page_char_offset is only supported for PDF documents.")
    if suffix in (".pdf", ".pptx") and not 1 <= start_page <= end_page:
        raise ToolError("Use positive page numbers with start_page <= end_page.")
    if suffix in (".xlsx", ".csv", ".tsv") and (start_row < 1 or max_rows < 1):
        raise ToolError("start_row and max_rows must be positive.")
    max_rows = min(max_rows, 300)
    try:
        if suffix == ".pdf":
            return _pdf_document(path, start_page, end_page, files, page_char_offset)
        if suffix in (".csv", ".tsv"):
            if sheet is not None and sheet != path.stem:
                raise ToolError("Delimited files have one sheet named after the file.")
            with (files.open_checked(path) if files else path.open("rb")) as stream:
                return _delimited(path, start_row, max_rows, stream, byte_offset)
        if suffix in (".docx", ".xlsx", ".pptx"):
            with (files.open_checked(path) if files else path.open("rb")) as stream, zipfile.ZipFile(stream) as package:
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


def _xml_text(value: str) -> str:
    if not isinstance(value, str) or _INVALID_XML.search(value):
        raise ToolError("Document text must be a string containing valid XML characters.")
    return value


def _write_xml(package: zipfile.ZipFile, member: str, root: ET.Element) -> None:
    data = ET.tostring(root, encoding="utf-8", xml_declaration=True).replace(b"\r", b"&#13;")
    if len(data) > XML_LIMIT:
        raise ToolError("Generated XML parts must be at most 32 MiB uncompressed.")
    package.writestr(member, data)


def _write_relationships(package: zipfile.ZipFile, member: str, links: list[tuple[str, str]]) -> None:
    root = ET.Element("Relationships", xmlns=PACKAGE_NS + "/relationships")
    for index, (kind, target) in enumerate(links, 1):
        ET.SubElement(root, "Relationship", Id=f"rId{index}", Type=f"{REL_NS}/{kind}", Target=target)
    _write_xml(package, member, root)


def _write_content_types(
    package: zipfile.ZipFile, overrides: dict[str, str], images: dict[str, str] | None = None,
) -> None:
    root = ET.Element("Types", xmlns=PACKAGE_NS + "/content-types")
    defaults = {"rels": "application/vnd.openxmlformats-package.relationships+xml", "xml": "application/xml"}
    for ext, mime in {**defaults, **(images or {})}.items():
        ET.SubElement(root, "Default", Extension=ext, ContentType=mime)
    for member, kind in overrides.items():
        ET.SubElement(root, "Override", PartName="/" + member, ContentType=f"{OFFICE_TYPE}.{kind}+xml")
    _write_xml(package, "[Content_Types].xml", root)


def _column_name(column: int) -> str:
    name = ""
    while column:
        column, letter = divmod(column - 1, 26)
        name = chr(ord("A") + letter) + name
    return name


def _sheet_styles() -> ET.Element:
    root = ET.Element("styleSheet", xmlns=SHEET_NS)
    fonts = ET.SubElement(root, "fonts", count="2")
    for bold in (False, True):
        font = ET.SubElement(fonts, "font")
        if bold:
            ET.SubElement(font, "b")
        ET.SubElement(font, "sz", val="11")
        ET.SubElement(font, "name", val="Calibri")
    fills = ET.SubElement(root, "fills", count="2")
    for pattern in ("none", "gray125"):
        ET.SubElement(ET.SubElement(fills, "fill"), "patternFill", patternType=pattern)
    border = ET.SubElement(ET.SubElement(root, "borders", count="1"), "border")
    for side in ("left", "right", "top", "bottom", "diagonal"):
        ET.SubElement(border, side)
    default = {"numFmtId": "0", "fontId": "0", "fillId": "0", "borderId": "0"}
    ET.SubElement(ET.SubElement(root, "cellStyleXfs", count="1"), "xf", default)
    cells = ET.SubElement(root, "cellXfs", count="2")
    ET.SubElement(cells, "xf", {**default, "xfId": "0"})
    ET.SubElement(cells, "xf", {**default, "xfId": "0", "fontId": "1", "applyFont": "1"})
    ET.SubElement(ET.SubElement(root, "cellStyles", count="1"), "cellStyle", name="Normal", xfId="0", builtinId="0")
    return root


def _sheet_cell(cell: ET.Element, value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        cell.set("t", "b")
        ET.SubElement(cell, "v").text = "1" if value else "0"
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        try:
            if not math.isfinite(value):
                raise ValueError
        except (OverflowError, ValueError):
            raise ToolError("Spreadsheet numbers must be finite and within Excel's numeric range.") from None
        ET.SubElement(cell, "v").text = str(value)
        return str(value)
    value = _xml_text(value)
    if value.startswith("=") and len(value) > 1:
        if len(value) > 8193:
            raise ToolError("Spreadsheet formulas must be at most 8192 characters.")
        ET.SubElement(cell, "f").text = value[1:]
    else:
        if len(value.encode("utf-16le")) > 2 * 32_767:
            raise ToolError("Spreadsheet cell text must be at most 32767 UTF-16 code units.")
        cell.set("t", "inlineStr")
        ET.SubElement(ET.SubElement(cell, "is"), "t", {"xml:space": "preserve"}).text = value
    return value


def _worksheet(sheet: dict) -> ET.Element:
    headers = sheet.get("headers", [])
    rows = sheet.get("rows", [])
    if not isinstance(headers, list) or not isinstance(rows, list) or any(not isinstance(row, list) for row in rows):
        raise ToolError("Each sheet needs a list of headers and a list of rows, each row represented as a list.")
    rows = [headers, *rows] if headers else rows
    width = max((len(row) for row in rows), default=0)
    if width > 16_384 or len(rows) > 1_048_576:
        raise ToolError("A worksheet may contain at most 16384 columns and 1048576 rows.")

    root = ET.Element("worksheet", xmlns=SHEET_NS)
    if sheet.get("freeze_header"):
        view = ET.SubElement(ET.SubElement(root, "sheetViews"), "sheetView", workbookViewId="0")
        ET.SubElement(view, "pane", ySplit="1", topLeftCell="A2", activePane="bottomLeft", state="frozen")
        ET.SubElement(view, "selection", pane="bottomLeft", activeCell="A2", sqref="A2")
    columns = ET.SubElement(root, "cols") if width else None
    data = ET.SubElement(root, "sheetData")
    names = [_column_name(column) for column in range(1, width + 1)]
    widths = [8] * width
    for number, values in enumerate(rows, 1):
        row = ET.SubElement(data, "row", r=str(number))
        for index, value in enumerate(values):
            cell = ET.SubElement(row, "c", r=f"{names[index]}{number}")
            if number == 1 and headers:
                cell.set("s", "1")
            shown = _sheet_cell(cell, value)
            if widths[index] < 60:
                chars = max((sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in line[:60])
                             for line in shown.splitlines()), default=0)
                widths[index] = min(60, max(widths[index], chars + 2))
    if columns is not None:
        for index, chars in enumerate(widths, 1):
            ET.SubElement(columns, "col", min=str(index), max=str(index), width=str(chars), customWidth="1")
    if sheet.get("auto_filter") and width:
        ET.SubElement(root, "autoFilter", ref=f"A1:{names[-1]}{len(rows)}")
    return root


def _write_workbook(package: zipfile.ZipFile, sheets: list[dict]) -> list[str]:
    if not sheets:
        raise ToolError("Provide at least one sheet for an Excel workbook.")
    root = ET.Element("workbook", {"xmlns": SHEET_NS, "xmlns:r": REL_NS})
    ET.SubElement(ET.SubElement(root, "bookViews"), "workbookView")
    sheet_list = ET.SubElement(root, "sheets")
    ET.SubElement(root, "calcPr", calcId="191029", calcMode="auto", fullCalcOnLoad="1")
    overrides = {"xl/workbook.xml": "spreadsheetml.sheet.main", "xl/styles.xml": "spreadsheetml.styles"}
    links = []
    names = []
    seen = set()
    for index, sheet in enumerate(sheets, 1):
        if not isinstance(sheet, dict):
            raise ToolError("Each sheet must be an object.")
        name = _xml_text(sheet.get("name", f"Sheet{index}"))
        if (not name.strip() or len(name.encode("utf-16le")) > 62 or re.search(r"[\[\]:*?/\\\r\n\t]", name)
                or name.startswith("'") or name.endswith("'") or name.casefold() in seen):
            raise ToolError("Excel sheet names must be unique and use at most 31 valid characters.")
        seen.add(name.casefold())
        names.append(name)
        ET.SubElement(sheet_list, "sheet", {"name": name, "sheetId": str(index), "r:id": f"rId{index}"})
        target = f"worksheets/sheet{index}.xml"
        member = "xl/" + target
        _write_xml(package, member, _worksheet(sheet))
        overrides[member] = "spreadsheetml.worksheet"
        links.append(("worksheet", target))
    links.append(("styles", "styles.xml"))
    _write_xml(package, "xl/workbook.xml", root)
    _write_xml(package, "xl/styles.xml", _sheet_styles())
    _write_relationships(package, "xl/_rels/workbook.xml.rels", links)
    _write_relationships(package, "_rels/.rels", [("officeDocument", "xl/workbook.xml")])
    _write_content_types(package, overrides)
    return names


def _word_element(parent: ET.Element, tag: str, **attrs: str) -> ET.Element:
    return ET.SubElement(parent, "w:" + tag, {"w:" + key: value for key, value in attrs.items()})


def _word_styles() -> ET.Element:
    root = ET.Element("w:styles", {"xmlns:w": WORD_NS})
    styles = [
        ("Normal", "Normal", 22, "263244"), ("Title", "Title", 52, "14243E"),
        ("Heading1", "heading 1", 36, "183857"), ("Heading2", "heading 2", 30, "234C70"),
        ("Heading3", "heading 3", 26, "365A7A"), ("ListBullet", "List Bullet", 22, "263244"),
        ("Caption", "Caption", 18, "495C71"),
    ]
    for style_id, name, size, color in styles:
        style = _word_element(root, "style", type="paragraph", styleId=style_id)
        if style_id == "Normal":
            style.set("w:default", "1")
        _word_element(style, "name", val=name)
        if style_id != "Normal":
            _word_element(style, "basedOn", val="Normal")
            _word_element(style, "next", val="Normal")
        _word_element(style, "qFormat")
        heading = style_id.startswith("Heading")
        paragraph = _word_element(style, "pPr")
        if heading or style_id == "Title":
            _word_element(paragraph, "keepNext")
        _word_element(paragraph, "spacing", before="220" if heading else "0", after="100")
        if heading:
            _word_element(paragraph, "outlineLvl", val=str(int(style_id[-1]) - 1))
        run = _word_element(style, "rPr")
        if heading or style_id == "Title":
            _word_element(run, "b")
        _word_element(run, "color", val=color)
        _word_element(run, "sz", val=str(size))
        _word_element(run, "szCs", val=str(size))
    return root


def _word_numbering() -> ET.Element:
    root = ET.Element("w:numbering", {"xmlns:w": WORD_NS})
    scheme = _word_element(root, "abstractNum", abstractNumId="0")
    _word_element(scheme, "multiLevelType", val="singleLevel")
    level = _word_element(scheme, "lvl", ilvl="0")
    _word_element(level, "start", val="1")
    _word_element(level, "numFmt", val="bullet")
    _word_element(level, "lvlText", val="•")
    _word_element(level, "lvlJc", val="left")
    _word_element(_word_element(level, "pPr"), "ind", left="540", hanging="270")
    _word_element(_word_element(root, "num", numId="1"), "abstractNumId", val="0")
    return root


def _word_paragraph(parent: ET.Element, value: str, style: str = "", *, bold: bool = False) -> None:
    text = _xml_text(value)
    paragraph = _word_element(parent, "p")
    if style:
        properties = _word_element(paragraph, "pPr")
        _word_element(properties, "pStyle", val=style)
        if style == "ListBullet":
            numbering = _word_element(properties, "numPr")
            _word_element(numbering, "ilvl", val="0")
            _word_element(numbering, "numId", val="1")
    run = _word_element(paragraph, "r")
    if bold:
        _word_element(_word_element(run, "rPr"), "b")
    for part in re.split(r"(\r\n|[\r\n\t])", text):
        if part == "\t":
            _word_element(run, "tab")
        elif part in ("\r\n", "\r", "\n"):
            _word_element(run, "br")
        elif part:
            ET.SubElement(run, "w:t", {"xml:space": "preserve"}).text = part


def _word_table(body: ET.Element, rows: list) -> None:
    if not isinstance(rows, list) or not rows or any(not isinstance(row, list) for row in rows):
        raise ToolError("A Word table needs a non-empty list of rows, each row represented as a list.")
    width = max(map(len, rows))
    if not 1 <= width <= 63:
        raise ToolError("Word tables support between 1 and 63 columns.")
    table = _word_element(body, "tbl")
    properties = _word_element(table, "tblPr")
    _word_element(properties, "tblW", w="9360", type="dxa")
    borders = _word_element(properties, "tblBorders")
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        _word_element(borders, side, val="single", sz="6", color="A9B8C8")
    grid = _word_element(table, "tblGrid")
    cell_width = str(9360 // width)
    for _ in range(width):
        _word_element(grid, "gridCol", w=cell_width)
    for index, values in enumerate(rows):
        row = _word_element(table, "tr")
        for value in [*values, *([None] * (width - len(values)))]:
            if value is not None and not isinstance(value, (str, int, float, bool)):
                raise ToolError("Word table cells must contain text, numbers, booleans, or null.")
            cell = _word_element(row, "tc")
            _word_element(_word_element(cell, "tcPr"), "tcW", w=cell_width, type="dxa")
            _word_paragraph(cell, str(value) if value is not None else "", bold=index == 0)


def _word_drawing(body: ET.Element, number: int, relation: str, size: dict[str, str], caption: str) -> None:
    drawing = _word_element(_word_element(_word_element(body, "p"), "r"), "drawing")
    inline = ET.SubElement(drawing, "wp:inline", distT="0", distB="0", distL="0", distR="0")
    ET.SubElement(inline, "wp:extent", size)
    ET.SubElement(inline, "wp:docPr", id=str(number), name=f"Image {number}", descr=caption)
    locks = ET.SubElement(inline, "wp:cNvGraphicFramePr")
    ET.SubElement(locks, "a:graphicFrameLocks", noChangeAspect="1")
    graphic = ET.SubElement(inline, "a:graphic")
    data = ET.SubElement(graphic, "a:graphicData", uri=DRAW_NS + "/picture")
    picture = ET.SubElement(data, "pic:pic")
    properties = ET.SubElement(picture, "pic:nvPicPr")
    ET.SubElement(properties, "pic:cNvPr", id=str(number), name=f"Image {number}")
    ET.SubElement(properties, "pic:cNvPicPr")
    fill = ET.SubElement(picture, "pic:blipFill")
    ET.SubElement(fill, "a:blip", {"r:embed": relation})
    ET.SubElement(ET.SubElement(fill, "a:stretch"), "a:fillRect")
    shape = ET.SubElement(picture, "pic:spPr")
    transform = ET.SubElement(shape, "a:xfrm")
    ET.SubElement(transform, "a:off", x="0", y="0")
    ET.SubElement(transform, "a:ext", size)
    ET.SubElement(ET.SubElement(shape, "a:prstGeom", prst="rect"), "a:avLst")


def _write_word(package: zipfile.ZipFile, files: ScopedFiles, title: str, blocks: list[dict]) -> int:
    root = ET.Element("w:document", {
        "xmlns:w": WORD_NS, "xmlns:r": REL_NS, "xmlns:wp": DRAW_NS + "/wordprocessingDrawing",
        "xmlns:a": DRAW_NS + "/main", "xmlns:pic": DRAW_NS + "/picture",
    })
    body = _word_element(root, "body")
    if title:
        _word_paragraph(body, title, "Title")
    links = [("styles", "styles.xml"), ("numbering", "numbering.xml")]
    images: dict[str, str] = {}
    image_count = 0
    image_bytes = 0
    for block in blocks:
        if not isinstance(block, dict):
            raise ToolError("Each Word block must be an object.")
        kind = block.get("type")
        if kind == "heading":
            level = block.get("level", 1)
            if type(level) is not int or not 1 <= level <= 3:
                raise ToolError("Word headings require an integer level from 1 to 3.")
            _word_paragraph(body, block.get("text", ""), f"Heading{level}")
        elif kind in ("paragraph", "bullet"):
            _word_paragraph(body, block.get("text", ""), "ListBullet" if kind == "bullet" else "")
        elif kind == "table":
            _word_table(body, block.get("rows", []))
        elif kind == "image":
            path = block.get("path")
            inches = block.get("width_inches", 5.5)
            caption = _xml_text(block.get("caption", ""))
            if not isinstance(path, str) or not path:
                raise ToolError("An image block requires an authorized image path.")
            if type(inches) not in (int, float) or not 0 < inches <= 22:
                raise ToolError("Image width_inches must be a positive number, at most 22 inches.")
            source = files.file_path(path)
            with files.open_checked(source) as stream:
                data = stream.read(16 * 1024 * 1024 + 1)
            image_bytes += len(data)
            if len(data) > 16 * 1024 * 1024 or image_bytes > 64 * 1024 * 1024:
                raise ToolError("Embedded images may use up to 16 MiB each and 64 MiB per document.")
            fmt, width, height = image_dimensions(data)
            if fmt not in ("png", "jpeg") or width < 1 or height < 1 or width * height > 100_000_000:
                raise ToolError("Embed a valid PNG or JPEG image of at most 100 megapixels.")
            image_count += 1
            ext = "png" if fmt == "png" else "jpg"
            images[ext] = f"image/{fmt}"
            target = f"media/image{image_count}.{ext}"
            package.writestr("word/" + target, data)
            links.append(("image", target))
            cx = max(1, round(inches * EMU_PER_INCH))
            cy = max(1, round(cx * height / width))
            if cy > 27_273_042_316_900:
                raise ToolError("The image aspect ratio and width exceed Word's drawing dimensions.")
            _word_drawing(body, image_count, f"rId{len(links)}", {"cx": str(cx), "cy": str(cy)}, caption)
            if caption:
                _word_paragraph(body, caption, "Caption")
        else:
            raise ToolError("Use heading, paragraph, bullet, table, or image blocks for Word documents.")
    section = _word_element(body, "sectPr")
    _word_element(section, "pgSz", w="12240", h="15840")
    _word_element(section, "pgMar", top="1440", right="1440", bottom="1440", left="1440",
                  header="720", footer="720", gutter="0")
    _write_xml(package, "word/document.xml", root)
    _write_xml(package, "word/styles.xml", _word_styles())
    _write_xml(package, "word/numbering.xml", _word_numbering())
    _write_relationships(package, "word/_rels/document.xml.rels", links)
    _write_relationships(package, "_rels/.rels", [("officeDocument", "word/document.xml")])
    _write_content_types(package, {
        "word/document.xml": "wordprocessingml.document.main", "word/styles.xml": "wordprocessingml.styles",
        "word/numbering.xml": "wordprocessingml.numbering",
    }, images)
    return image_count


_PPT_A = DRAW_NS + "/main"
_PPT_SLIDE_WIDTH = 12_192_000
_PPT_SLIDE_HEIGHT = 6_858_000


def _ppt_element(parent: ET.Element, tag: str, **attrs) -> ET.Element:
    return ET.SubElement(parent, tag, {key.replace("__", ":"): str(value) for key, value in attrs.items()})


def _ppt_root(tag: str) -> ET.Element:
    return ET.Element(tag, {
        "xmlns:a": _PPT_A, "xmlns:r": REL_NS, "xmlns:p": PRESENTATION_NS,
    })


def _ppt_paragraph(
    parent: ET.Element, text: str, *, size: int = 1800, bold: bool = False,
    color: str = "263244", align: str = "l", space_after: int = 600,
) -> ET.Element:
    paragraph = _ppt_element(parent, "a:p")
    properties = _ppt_element(paragraph, "a:pPr", algn=align)
    _ppt_element(_ppt_element(properties, "a:lnSpc"), "a:spcPct", val="110000")
    _ppt_element(properties, "a:spcAft").append(ET.Element("a:spcPts", val=str(space_after)))
    run = _ppt_element(paragraph, "a:r")
    run_properties = _ppt_element(run, "a:rPr", lang="en-US", sz=str(size), b="1" if bold else "0")
    _ppt_element(_ppt_element(run_properties, "a:solidFill"), "a:srgbClr", val=color)
    _ppt_element(run_properties, "a:latin", typeface="Calibri")
    _ppt_element(run, "a:t", xml__space="preserve").text = _xml_text(text)
    return paragraph


def _ppt_sp_tree(parent: ET.Element) -> ET.Element:
    tree = _ppt_element(parent, "p:spTree")
    group_properties = _ppt_element(tree, "p:nvGrpSpPr")
    _ppt_element(group_properties, "p:cNvPr", id="1", name="")
    _ppt_element(group_properties, "p:cNvGrpSpPr")
    _ppt_element(group_properties, "p:nvPr")
    transform = _ppt_element(_ppt_element(tree, "p:grpSpPr"), "a:xfrm")
    _ppt_element(transform, "a:off", x="0", y="0")
    _ppt_element(transform, "a:ext", cx="0", cy="0")
    _ppt_element(transform, "a:chOff", x="0", y="0")
    _ppt_element(transform, "a:chExt", cx="0", cy="0")
    return tree


def _ppt_text_box(
    tree: ET.Element, shape_id: int, name: str, box: tuple[int, int, int, int],
    paragraphs: list[dict], *, anchor: str = "t",
) -> None:
    if not paragraphs:
        return
    shape = _ppt_element(tree, "p:sp")
    properties = _ppt_element(shape, "p:nvSpPr")
    _ppt_element(properties, "p:cNvPr", id=str(shape_id), name=name)
    _ppt_element(properties, "p:cNvSpPr", txBox="1")
    _ppt_element(properties, "p:nvPr")
    shape_properties = _ppt_element(shape, "p:spPr")
    transform = _ppt_element(shape_properties, "a:xfrm")
    x, y, cx, cy = box
    _ppt_element(transform, "a:off", x=str(x), y=str(y))
    _ppt_element(transform, "a:ext", cx=str(cx), cy=str(cy))
    _ppt_element(_ppt_element(shape_properties, "a:prstGeom", prst="rect"), "a:avLst")
    _ppt_element(shape_properties, "a:noFill")
    _ppt_element(_ppt_element(shape_properties, "a:ln"), "a:noFill")
    body = _ppt_element(shape, "p:txBody")
    body_properties = _ppt_element(
        body, "a:bodyPr", wrap="square", lIns="91440", rIns="91440",
        tIns="45720", bIns="45720", anchor=anchor,
    )
    _ppt_element(body_properties, "a:normAutofit")
    _ppt_element(body, "a:lstStyle")
    for paragraph in paragraphs:
        _ppt_paragraph(body, **paragraph)


def _ppt_table(
    tree: ET.Element, shape_id: int, box: tuple[int, int, int, int], rows: list[list],
) -> None:
    if not rows:
        return
    columns = max(len(row) for row in rows)
    if not 1 <= columns <= 16 or len(rows) > 50:
        raise ToolError("PPTX tables support at most 16 columns and 50 rows.")
    frame = _ppt_template(_PPT_TABLE_FRAME_Z64)
    frame.set("xmlns:a", _PPT_A)
    frame.set("xmlns:p", PRESENTATION_NS)
    properties = frame.find(".//{http://schemas.openxmlformats.org/presentationml/2006/main}cNvPr")
    if properties is not None:
        properties.set("id", str(shape_id))
        properties.set("name", "Data Table")
    transform = frame.find("{http://schemas.openxmlformats.org/presentationml/2006/main}xfrm")
    if transform is None:
        raise ToolError("The table template has no transform.")
    x, y, cx, cy = box
    transform.find("{http://schemas.openxmlformats.org/drawingml/2006/main}off").attrib.update(x=str(x), y=str(y))
    transform.find("{http://schemas.openxmlformats.org/drawingml/2006/main}ext").attrib.update(cx=str(cx), cy=str(cy))
    table = frame.find(".//{http://schemas.openxmlformats.org/drawingml/2006/main}tbl")
    if table is None:
        raise ToolError("The table template has no table.")
    table_properties = table.find("{http://schemas.openxmlformats.org/drawingml/2006/main}tblPr")
    for child in list(table_properties):
        if child.tag == "{http://schemas.openxmlformats.org/drawingml/2006/main}tableStyleId":
            table_properties.remove(child)
    grid = table.find("{http://schemas.openxmlformats.org/drawingml/2006/main}tblGrid")
    grid_template = next(iter(grid))
    for child in list(grid):
        grid.remove(child)
    column_width = max(1, cx // columns)
    for _ in range(columns):
        column = ET.fromstring(ET.tostring(grid_template))
        column.set("w", str(column_width))
        for extension in column.findall("{http://schemas.openxmlformats.org/drawingml/2006/main}extLst"):
            column.remove(extension)
        grid.append(column)
    row_template = table.find("{http://schemas.openxmlformats.org/drawingml/2006/main}tr")
    cell_template = row_template.find("{http://schemas.openxmlformats.org/drawingml/2006/main}tc")
    for child in list(table):
        if child.tag == "{http://schemas.openxmlformats.org/drawingml/2006/main}tr":
            table.remove(child)
    font_size = 1200 if len(rows) <= 14 and columns <= 8 else 1000
    row_height = max(1, cy // len(rows))
    for row_index, values in enumerate(rows):
        row = ET.fromstring(ET.tostring(row_template))
        row.set("h", str(row_height))
        for extension in row.findall("{http://schemas.openxmlformats.org/drawingml/2006/main}extLst"):
            row.remove(extension)
        for child in list(row):
            if child.tag == "{http://schemas.openxmlformats.org/drawingml/2006/main}tc":
                row.remove(child)
        for value in [*values, *([None] * (columns - len(values)))]:
            if value is not None and not isinstance(value, (str, int, float, bool)):
                raise ToolError("PPTX table cells must contain text, numbers, booleans, or null.")
            cell = ET.fromstring(ET.tostring(cell_template))
            body = cell.find("{http://schemas.openxmlformats.org/drawingml/2006/main}txBody")
            paragraph = body.find("{http://schemas.openxmlformats.org/drawingml/2006/main}p")
            text_node = paragraph.find(".//{http://schemas.openxmlformats.org/drawingml/2006/main}t")
            text_node.text = _xml_text(str(value) if value is not None else "")
            text_node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
            run_properties = paragraph.find(".//{http://schemas.openxmlformats.org/drawingml/2006/main}rPr")
            run_properties.set("sz", str(font_size))
            run_properties.set("b", "1" if row_index == 0 else "0")
            for fill in run_properties.findall("{http://schemas.openxmlformats.org/drawingml/2006/main}solidFill"):
                run_properties.remove(fill)
            fill = ET.Element("{http://schemas.openxmlformats.org/drawingml/2006/main}solidFill")
            ET.SubElement(fill, "{http://schemas.openxmlformats.org/drawingml/2006/main}srgbClr", {
                "val": "FFFFFF" if row_index == 0 else "263244",
            })
            run_properties.insert(0, fill)
            cell_properties = cell.find("{http://schemas.openxmlformats.org/drawingml/2006/main}tcPr")
            for child in list(cell_properties):
                cell_properties.remove(child)
            cell_fill = ET.SubElement(cell_properties, "{http://schemas.openxmlformats.org/drawingml/2006/main}solidFill")
            ET.SubElement(cell_fill, "{http://schemas.openxmlformats.org/drawingml/2006/main}srgbClr", {
                "val": "24567B" if row_index == 0 else ("EEF3F8" if row_index % 2 == 0 else "FFFFFF"),
            })
            row.append(cell)
        table.append(row)
    tree.append(frame)


def _ppt_picture(
    tree: ET.Element, shape_id: int, relation: str, box: tuple[int, int, int, int],
) -> None:
    picture = _ppt_element(tree, "p:pic")
    properties = _ppt_element(picture, "p:nvPicPr")
    _ppt_element(properties, "p:cNvPr", id=str(shape_id), name="Slide Image", descr="Embedded slide image")
    _ppt_element(properties, "p:cNvPicPr")
    _ppt_element(properties, "p:nvPr")
    fill = _ppt_element(picture, "p:blipFill")
    _ppt_element(fill, "a:blip", r__embed=relation)
    _ppt_element(_ppt_element(fill, "a:stretch"), "a:fillRect")
    shape_properties = _ppt_element(picture, "p:spPr")
    transform = _ppt_element(shape_properties, "a:xfrm")
    x, y, cx, cy = box
    _ppt_element(transform, "a:off", x=str(x), y=str(y))
    _ppt_element(transform, "a:ext", cx=str(cx), cy=str(cy))
    _ppt_element(_ppt_element(shape_properties, "a:prstGeom", prst="rect"), "a:avLst")


_PPT_THEME_Z64 = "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"
_PPT_MASTER_Z64 = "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"
_PPT_LAYOUT_Z64 = "eNrFV8tu20YU/RWCe4bz4kuIDIgUWRRQnSBOP4AmKYkoOSSGY0VKkEWBAq4XQdBFiy6DItvAy6BI0L+R3f5Fh29KUY3UVduNNHM595z7OLocPaQFGBVJOPM32QWX1mlCi5GwjeUl5/lIVYtgGaV+8SDLIyqezjOW+lxs2ULNWVRElPs8zmiaqAgAXU39mModDPwcmJD5z2K6OIyAPkFI44BlRTbnD4IsVbP5PA6iFkMgQLKHgD8PIc+eRSzPYspLENCA8E0ejWUe8ySSpSpfthIGKJ88LAsXnCWhRP1UmG7eXP7xy8/bXz/cfnt9e3XZHCjypyyK6jVdfcHys/wxa3xPV4+ZFIclWoMhS2r3rDnbWuiqXqsHkBb9Bo7Wc5bWK5GYtB7LQJY21adam6M1l4LaHuw8CJaPDnsES/eQj9rTqXthlIm3cR/KGMk7VZPqelaxzQrex3nB4rH8wvOQrbkeUTyxUgiwiWK7xFI8hE0XGZ6DsP6yQkCjgEWVHr8MK6IXpm1jODFdRZtOHMV1J5piERcqBENiIkPzNNt42acjSPtVFYraRd4l0Re7yGdZ8E0h0Uw0pGqk2nv0idPOO182kgo4e1qrqm9qeUjdL1rx152FGiIA1N2CEIkq4E+6bEFSnyn7Jupl6OBw94qOka/tLNzUMOdiJXrm02CZsbF83uEnBT/jmyRqdqsElmL1kwWtcmv6GUbzJ8JcPB/LOhgSNw7tbgcsr7+arJnwT3y6GMvPl4pzKgsOPqv2EVW+PusC4ifbVz9uLz/cvHu7ffvd7ceffv/th5vrV7dX39cau3nzfvvxdc3X9rjlz5satJmrQwXfrWTcKnl7dd2IGf1rYrbB1J06tqNAS4PKlGBHwURoW9gBwLptTE3wf4i5uDhvxByH6x3PfyZqrAMEsHm3qKGuaYaO/r6o71Ry6rNZNehiGop3XLXcV/f5xWlGoxZnoPUygwNabzaoxyeagcB9SfZ/UGhIgnuSulr3I4HmHgkekpCeBGID6vdm0fdYyJBFG7CYyDSPxqINWfSeBSGznlZHYdGHLMaAxSAYHY3FGLKYPUtJQY7GYg5ZrAGLrhnH6771X70Zupl9r5eDun/B6wc+GAx827Z05Ji2YkPiKWRqGcrE0zXF0zAhjm1OHOzWAx8PB/7KT8R8QJjo0DIt1I/UdqqDvakurqLNUE/YV37+aNWUSdx4ecScypiLO3I/1ftz6s6/gJM/AUXR6fI="

_PPT_TABLE_FRAME_Z64 = "eNrdVllu2zAQvYqg7zLiJpEyYgNagwBBESToAWRJtoVKokCxsdMgd2n/eoiep+gxSluL7SxN+hO09Y+HI87jezNPpk/rFk6WMmlWRRrLpMqNTVXW7USnp+ZKqWZiWW26yqukPRFNXuunCyGrROmlXFqNzNu8VokqRF2VFobQsaqkqM0RBr0GJpPJuqiXTyPgRwhVkUrRioU6SUVlicWiSPMBQyMg+gCBvA6hEetcNqKo1RYEdiCz022H6puzgx5dyi6bvr+5lEaRTU1qGrV+MDV/fv3248t3g+zq0CTfqItWjbHxSRZT8y6OsW9HMQWxjgCFPgV+RF0QY8IjzOIAE+d+h4Anqcx33T3PdgfdhR4hAfMIiCMHARr6PvBcGAPmeSyGfsxszO9Nw5qdWv2h+2hHxRqZjyIea0NHnrgQ6cfWqMWZbKYmGsCfKd02a4j28uGB/JBiD7PQB35ItASfB4ATD4HYiaIgxpQSjDr5ZFKJTCu/SUp9sI1cblPosj2DQR48ltcxsJ6f3GYhq06nnr2x0eCYQf0xjduD2NoPLtV7bMi7fKo3Yc1k2GQdQ/atO1qEiUo6+X/8NqhkXua9n9S8HANtvUUhW3Ul1rupzJM66+N+z7bwWt2W+Xk2u7MDrDlTD7AocgAlFAMfUg647YeBG4coIN59Z5Wjwj61PW88+kwW2SCvyAJRGut9R37nfDfkPiQwBE7EPUARZcBDjAHihRgSn6LYs0fni3IYPWY2wsTmiL7g7JHQW7KjNrEp59h+PTnrUSOVNFZ76/W53kNq44vstovnOtKT761Ztmo3p2HddF/9pKTeWCb1cmrmNfhwbRpJqS52688rELwfDa5m8B3sOfXceoS8zi4TmVyNQH3hCNQDD7qbQdoBY5V2fK0jSW8oDb2ttKe9BUMEuR+6gKMo3P5u69cvtF3gOQGhnPGQY2/wlhTrwVvEgQ6kkFH+ormU/BuchP5fJ6F/3EmMu8x2ifMqJ1njdWM9uMaOM/3td/h3YfYLA4s9pA=="
_PPT_NOTES_THEME_Z64 = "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"
_PPT_NOTES_MASTER_Z64 = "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"
_PPT_NOTES_SLIDE_Z64 = "eNqtVb1u2zAQ3gv0HQTuCiVLThwjduDfIkDqBHHyAKxEW0IlkiVpx06RoegQdAiydenSoSg6FOjQoSj68zR1/RolKclKmgTJkEUkj7y77/uOPG1tz9LEmmIuYkoawF1zgIVJQMOYjBvg6LBv14AlJCIhSijBDTDHAmw3Hz/aYnVCJRaW8ieijhogkpLVIRRBhFMk1ijDRO2NKE+RVEs+hiFHxypumsCK46zDFMUE5P78Pv50NIoD3KXBJMVEZkE4TpBU2EUUM1FEY/eJxjgWKozxvgKpqbgFwyTUo2CHHGM9I9MnnA3ZPjfbg+k+t+JQKQYsglIlDID5Rn4MZk5mAv9zHxdTVJ+NeKpHxc2aNYCSf66/UNvwTFpBZgxKaxDt3XA2iHo3nIZFAngpqWaVgbtOp1LQWXz/sXz1ZfnmbPHu9+L1xeL8/Z9f58vPHy13RbSgINguDZ4Li1BFMVOEHlCZzzoRImPcEgwHxpTJsXLPNNIjiyw5Zyq1SMKddAwK3fQuvIxWsELUjMftbLwVmw9nf79+KklU7iZxN85nNJwDlWdWHr8dLavLWVs56Fza0RhRPRFyKOcJNgumPwYNVwQSpJ8gJvbREFgokbtmfRLZnUFWctkcqBdo6Wi60NKU27hjEu4jjg5WUTKvMkoWNbsgzAAu0N1DVb9QNbsgy59vFxffSm29h9BW3YHBJFWt56QBXkwQl5jnUlcfTupREhpCLx130/W6bs/utvwN26/0qnar67Rsx6u1nFbFqfjdjVOwghaHmChwVwt1s8SWSGUnwYisHqpsumW1RrrLPES94OVWpfrGrpD5zJrwWFFstzfXK51a2267ft/2u5sbdqu/XrX7Vc/3O+1aq+P1TnXrc/16wLHpijth0U9d/1pHTeOAU0FHci2gad6aIaPHmDMam+7sOnmLn6JEVd3xfWXyvKL8ClsxGrSw7LpBwp8itjc1t0clU9XvGBNTv4/88pRHYP4rav4Dgf5LWw=="


def _ppt_template(data: str) -> ET.Element:
    return ET.fromstring(zlib.decompress(base64.b64decode(data)))


def _ppt_theme() -> ET.Element:
    return _ppt_template(_PPT_THEME_Z64)


def _ppt_master() -> ET.Element:
    return _ppt_template(_PPT_MASTER_Z64)


def _ppt_layout() -> ET.Element:
    return _ppt_template(_PPT_LAYOUT_Z64)


def _ppt_placeholder(
    tree: ET.Element, shape_id: int, name: str, placeholder_type: str, index: int,
    box: tuple[int, int, int, int], paragraphs: list[dict] | None = None,
) -> None:
    shape = _ppt_element(tree, "p:sp")
    properties = _ppt_element(shape, "p:nvSpPr")
    _ppt_element(properties, "p:cNvPr", id=str(shape_id), name=name)
    _ppt_element(properties, "p:cNvSpPr")
    _ppt_element(_ppt_element(properties, "p:nvPr"), "p:ph", type=placeholder_type, idx=str(index))
    shape_properties = _ppt_element(shape, "p:spPr")
    transform = _ppt_element(shape_properties, "a:xfrm")
    x, y, cx, cy = box
    _ppt_element(transform, "a:off", x=str(x), y=str(y))
    _ppt_element(transform, "a:ext", cx=str(cx), cy=str(cy))
    body = _ppt_element(shape, "p:txBody")
    _ppt_element(body, "a:bodyPr")
    _ppt_element(body, "a:lstStyle")
    for paragraph in paragraphs or []:
        _ppt_paragraph(body, **paragraph)


def _ppt_notes_master() -> ET.Element:
    return _ppt_template(_PPT_NOTES_MASTER_Z64)


def _ppt_notes(text: str) -> ET.Element:
    root = _ppt_template(_PPT_NOTES_SLIDE_Z64)
    root.set("xmlns:a", _PPT_A)
    body = next((
        shape.find("{*}txBody")
        for shape in root.findall(".//{http://schemas.openxmlformats.org/presentationml/2006/main}sp")
        if (placeholder := shape.find(".//{http://schemas.openxmlformats.org/presentationml/2006/main}ph")) is not None
        and placeholder.get("type") == "body"
    ), None)
    if body is None:
        raise ToolError("The notes template has no body placeholder.")
    for paragraph in list(body.findall("{http://schemas.openxmlformats.org/drawingml/2006/main}p")):
        body.remove(paragraph)
    paragraphs = [
        {"text": line, "size": 1200, "color": "263244", "space_after": 300}
        for line in text.splitlines() if line
    ] or [{"text": text, "size": 1200, "color": "263244", "space_after": 300}]
    for paragraph in paragraphs:
        _ppt_paragraph(body, **paragraph)
    return root


def _write_presentation(
    package: zipfile.ZipFile, files: ScopedFiles, title: str, slides: list[dict],
) -> tuple[int, int]:
    if not isinstance(slides, list) or len(slides) > 300:
        raise ToolError("PPTX presentations accept a list of at most 300 slides.")
    has_notes = any(
        isinstance(spec, dict) and isinstance(spec.get("notes", ""), str) and bool(spec.get("notes"))
        for spec in slides
    )
    presentation = _ppt_root("p:presentation")
    _ppt_element(_ppt_element(presentation, "p:sldMasterIdLst"), "p:sldMasterId", id="2147483648", r__id="rId1")
    if has_notes:
        _ppt_element(_ppt_element(presentation, "p:notesMasterIdLst"), "p:notesMasterId", r__id="rId2")
    slide_ids = _ppt_element(presentation, "p:sldIdLst")
    _ppt_element(presentation, "p:sldSz", cx=str(_PPT_SLIDE_WIDTH), cy=str(_PPT_SLIDE_HEIGHT))
    _ppt_element(presentation, "p:notesSz", cx="6858000", cy="9144000")
    _write_xml(package, "ppt/slideMasters/slideMaster1.xml", _ppt_master())
    _write_xml(package, "ppt/slideLayouts/slideLayout1.xml", _ppt_layout())
    _write_xml(package, "ppt/theme/theme1.xml", _ppt_theme())
    _write_relationships(package, "ppt/slideMasters/_rels/slideMaster1.xml.rels", [
        ("slideLayout", "../slideLayouts/slideLayout1.xml"), ("theme", "../theme/theme1.xml"),
    ])
    _write_relationships(package, "ppt/slideLayouts/_rels/slideLayout1.xml.rels", [
        ("slideMaster", "../slideMasters/slideMaster1.xml"),
    ])
    overrides = {
        "ppt/presentation.xml": "presentationml.presentation.main",
        "ppt/slideMasters/slideMaster1.xml": "presentationml.slideMaster",
        "ppt/slideLayouts/slideLayout1.xml": "presentationml.slideLayout",
        "ppt/theme/theme1.xml": "theme",
    }
    presentation_links = [("slideMaster", "slideMasters/slideMaster1.xml")]
    if has_notes:
        _write_xml(package, "ppt/notesMasters/notesMaster1.xml", _ppt_notes_master())
        _write_relationships(package, "ppt/notesMasters/_rels/notesMaster1.xml.rels", [
            ("theme", "../theme/theme2.xml"),
        ])
        _write_xml(package, "ppt/theme/theme2.xml", _ppt_template(_PPT_NOTES_THEME_Z64))
        overrides["ppt/theme/theme2.xml"] = "theme"
        overrides["ppt/notesMasters/notesMaster1.xml"] = "presentationml.notesMaster"
        presentation_links.append(("notesMaster", "notesMasters/notesMaster1.xml"))
    images: dict[str, str] = {}
    image_count = 0
    image_bytes = 0
    margin = round(0.65 * EMU_PER_INCH)
    content_bottom = round(6.93 * EMU_PER_INCH)
    for number, spec in enumerate(slides, 1):
        if not isinstance(spec, dict):
            raise ToolError("Each PPTX slide must be an object.")
        for field in ("title", "subtitle", "text", "notes", "image_path"):
            if not isinstance(spec.get(field, ""), str):
                raise ToolError(f"PPTX slide {field} must be a string.")
        bullets = spec.get("bullets", [])
        if not isinstance(bullets, list) or any(not isinstance(value, str) for value in bullets):
            raise ToolError("PPTX bullets must be a list of strings.")
        table_rows = spec.get("table", [])
        if not isinstance(table_rows, list) or any(not isinstance(row, list) for row in table_rows):
            raise ToolError("A PPTX table must be a list of rows, each row represented as a list.")
        slide_title = spec.get("title", "") or (title if number == 1 else "")
        subtitle = spec.get("subtitle", "")
        body_text = spec.get("text", "")
        notes = spec.get("notes", "")
        root = _ppt_root("p:sld")
        common = _ppt_element(root, "p:cSld")
        background = _ppt_element(_ppt_element(common, "p:bg"), "p:bgPr")
        _ppt_element(_ppt_element(background, "a:solidFill"), "a:srgbClr", val="F7F9FC")
        _ppt_element(background, "a:effectLst")
        tree = _ppt_sp_tree(common)
        _ppt_element(_ppt_element(root, "p:clrMapOvr"), "a:masterClrMapping")
        shape_id = 2

        def next_shape_id() -> int:
            nonlocal shape_id
            value = shape_id
            shape_id += 1
            return value

        content_top = round(0.55 * EMU_PER_INCH)
        if slide_title:
            _ppt_text_box(tree, next_shape_id(), "Title", (
                margin, round(0.42 * EMU_PER_INCH), _PPT_SLIDE_WIDTH - 2 * margin, round(0.75 * EMU_PER_INCH),
            ), [{"text": slide_title, "size": 3000, "bold": True, "color": "183857", "space_after": 0}])
            content_top = round(1.72 * EMU_PER_INCH)
        if subtitle:
            _ppt_text_box(tree, next_shape_id(), "Subtitle", (
                margin, round(1.18 * EMU_PER_INCH), _PPT_SLIDE_WIDTH - 2 * margin, round(0.38 * EMU_PER_INCH),
            ), [{"text": subtitle, "size": 1500, "color": "49657D", "space_after": 0}])
            content_top = max(content_top, round(1.72 * EMU_PER_INCH))
        content_height = max(1, content_bottom - content_top)
        body_paragraphs = [
            {"text": line, "size": 1800, "color": "263244", "space_after": 600}
            for line in body_text.splitlines() if line
        ]
        body_paragraphs.extend(
            {"text": "• " + value, "size": 1700, "color": "263244", "space_after": 500}
            for value in bullets
        )
        slide_links = [("slideLayout", "../slideLayouts/slideLayout1.xml")]
        image_box = None
        image_relation = None
        image_path = spec.get("image_path", "")
        if image_path:
            source = files.file_path(image_path)
            with files.open_checked(source) as stream:
                data = stream.read(16 * 1024 * 1024 + 1)
            image_bytes += len(data)
            if len(data) > 16 * 1024 * 1024 or image_bytes > 64 * 1024 * 1024:
                raise ToolError("Embedded images may use up to 16 MiB each and 64 MiB per presentation.")
            fmt, width, height = image_dimensions(data)
            if fmt not in ("png", "jpeg") or width < 1 or height < 1 or width * height > 100_000_000:
                raise ToolError("Embed a valid PNG or JPEG image of at most 100 megapixels.")
            image_count += 1
            extension = "png" if fmt == "png" else "jpg"
            images[extension] = "image/" + fmt
            package.writestr(f"ppt/media/image{image_count}.{extension}", data)
            image_relation = f"rId{len(slide_links) + 1}"
            slide_links.append(("image", f"../media/image{image_count}.{extension}"))
            image_box = (round(7.68 * EMU_PER_INCH), content_top, round(5.0 * EMU_PER_INCH), content_height)

        left_width = _PPT_SLIDE_WIDTH - 2 * margin
        if image_box is not None:
            left_width = round(6.55 * EMU_PER_INCH)
        body_box = table_box = None
        if table_rows and body_paragraphs:
            gap = round(0.18 * EMU_PER_INCH)
            table_height = min(round(3.1 * EMU_PER_INCH), content_height * 3 // 5)
            body_height = max(1, content_height - table_height - gap)
            body_box = (margin, content_top, left_width, body_height)
            table_box = (margin, content_top + body_height + gap, left_width, table_height)
        elif body_paragraphs:
            body_box = (margin, content_top, left_width, content_height)
        elif table_rows:
            table_box = (margin, content_top, left_width, content_height)
        if body_box is not None:
            _ppt_text_box(tree, next_shape_id(), "Body", body_box, body_paragraphs)
        if table_box is not None:
            _ppt_table(tree, next_shape_id(), table_box, table_rows)
        if image_box is not None and image_relation is not None:
            x, y, cx, cy = image_box
            scale = min(cx / width, cy / height)
            fitted = (x + round((cx - width * scale) / 2), y + round((cy - height * scale) / 2),
                      max(1, round(width * scale)), max(1, round(height * scale)))
            _ppt_picture(tree, next_shape_id(), image_relation, fitted)
        member = f"ppt/slides/slide{number}.xml"
        _write_xml(package, member, root)
        overrides[member] = "presentationml.slide"
        if notes:
            notes_member = f"ppt/notesSlides/notesSlide{number}.xml"
            _write_xml(package, notes_member, _ppt_notes(notes))
            overrides[notes_member] = "presentationml.notesSlide"
            slide_links.append(("notesSlide", f"../notesSlides/notesSlide{number}.xml"))
            _write_relationships(package, f"ppt/notesSlides/_rels/notesSlide{number}.xml.rels", [
                ("notesMaster", "../notesMasters/notesMaster1.xml"), ("slide", f"../slides/slide{number}.xml"),
            ])
        _write_relationships(package, f"ppt/slides/_rels/slide{number}.xml.rels", slide_links)
        presentation_links.append(("slide", f"slides/slide{number}.xml"))
        _ppt_element(slide_ids, "p:sldId", id=str(255 + number), r__id=f"rId{len(presentation_links)}")
    _write_xml(package, "ppt/presentation.xml", presentation)
    _write_relationships(package, "ppt/_rels/presentation.xml.rels", presentation_links)
    _write_relationships(package, "_rels/.rels", [("officeDocument", "ppt/presentation.xml")])
    _write_content_types(package, overrides, images)
    return image_count, len(slides)


def write_document(
    files: ScopedFiles, path: str, title: str = "", blocks: list[dict] | None = None,
    sheets: list[dict] | None = None, slides: list[dict] | None = None, overwrite: bool = False,
) -> dict:
    # Older in-repo callers pass overwrite as the sixth positional argument.
    if isinstance(slides, bool) and overwrite is False:
        overwrite, slides = slides, None
    suffix = Path(path).suffix.casefold()
    if suffix not in (".docx", ".xlsx", ".pptx"):
        raise ToolError("Choose a .docx, .xlsx, or .pptx destination.")
    checkpoint = {}
    if suffix == ".pptx":
        if blocks is not None or sheets is not None:
            raise ToolError("Use slides for .pptx; blocks and sheets are not supported.")
        slide_specs = slides if slides is not None else ([{"title": title}] if title else [])
        with files.staged_file(path, overwrite=overwrite, checkpoint=checkpoint) as (destination, output):
            with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as package:
                image_count, slide_count = _write_presentation(package, files, title, slide_specs)
            result = {
                "path": files.display_path(destination), "format": "pptx", "bytes_written": output.tell(),
                "slide_count": slide_count, "images": image_count,
            }
        return {**result, "checkpoint": checkpoint}
    if slides is not None:
        raise ToolError("Use slides only for .pptx destinations.")
    if (suffix == ".xlsx" and blocks) or (suffix == ".docx" and sheets):
        raise ToolError("Use blocks for .docx and sheets for .xlsx.")
    with files.staged_file(path, overwrite=overwrite, checkpoint=checkpoint) as (destination, output):
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as package:
            if suffix == ".xlsx":
                details = {"sheets": _write_workbook(package, sheets if sheets is not None else [{"name": "Sheet1"}])}
            else:
                details = {"block_count": len(blocks or []), "images": _write_word(package, files, title, blocks or [])}
        result = {"path": files.display_path(destination), "format": suffix[1:], "bytes_written": output.tell(), **details}
    return {**result, "checkpoint": checkpoint}
