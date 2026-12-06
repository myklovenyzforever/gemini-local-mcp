import csv
import io
import math
import posixpath
import re
import unicodedata
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from fastmcp.exceptions import ToolError

from drive_files import ScopedFiles
from power_windows import image_dimensions


XML_LIMIT = 32 * 1024 * 1024
PDF_TEXT_LIMIT = 64 * 1024
WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
SHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PACKAGE_NS = "http://schemas.openxmlformats.org/package/2006"
DRAW_NS = "http://schemas.openxmlformats.org/drawingml/2006"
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


def _cell_value(cell: ET.Element, strings: list[str]):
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
            with source.open("rb") as stream:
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


def write_document(
    files: ScopedFiles, path: str, title: str = "", blocks: list[dict] | None = None,
    sheets: list[dict] | None = None, overwrite: bool = False,
) -> dict:
    suffix = Path(path).suffix.casefold()
    if suffix not in (".docx", ".xlsx"):
        raise ToolError("Choose a .docx or .xlsx destination.")
    if (suffix == ".xlsx" and blocks) or (suffix == ".docx" and sheets):
        raise ToolError("Use blocks for .docx and sheets for .xlsx.")
    with files.staged_file(path, overwrite=overwrite) as (destination, output):
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as package:
            if suffix == ".xlsx":
                details = {"sheets": _write_workbook(package, sheets if sheets is not None else [{"name": "Sheet1"}])}
            else:
                details = {"block_count": len(blocks or []), "images": _write_word(package, files, title, blocks or [])}
        result = {"path": files.display_path(destination), "format": suffix[1:], "bytes_written": output.tell(), **details}
    return result
