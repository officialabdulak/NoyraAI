from __future__ import annotations

import csv
import io
import json
import re
from pathlib import PurePosixPath

MAX_EXTRACTED_CHARACTERS = 1_000_000
MAX_PDF_PAGES = 200
MAX_SPREADSHEET_SHEETS = 20
MAX_SPREADSHEET_ROWS = 10_000
MAX_SPREADSHEET_CELLS = 50_000

SUPPORTED_EXTENSIONS = {
    ".txt", ".text", ".md", ".csv", ".tsv", ".log", ".json", ".xml", ".html", ".htm",
    ".pdf", ".docx", ".xlsx", ".xls", ".pptx", ".rtf",
}


class DocumentExtractionError(ValueError):
    """A safe, user-readable document extraction failure."""


def _decode_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise DocumentExtractionError("I couldn't decode this text file. Please save it as UTF-8 and upload it again.")


def _clean_text(text: str) -> str:
    text = text.replace("\x00", " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = text.strip()
    if len(text) > MAX_EXTRACTED_CHARACTERS:
        text = text[:MAX_EXTRACTED_CHARACTERS]
    if not text:
        raise DocumentExtractionError(
            "I couldn't find readable text in that file. Scanned PDFs and image-only documents need OCR, which isn't supported yet."
        )
    return text


def _extract_pdf(data: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        try:
            if not reader.decrypt(""):
                raise DocumentExtractionError("This PDF is password-protected. Please upload an unlocked copy.")
        except Exception as exc:
            if isinstance(exc, DocumentExtractionError):
                raise
            raise DocumentExtractionError("This PDF is password-protected. Please upload an unlocked copy.") from exc
    if len(reader.pages) > MAX_PDF_PAGES:
        raise DocumentExtractionError(f"This PDF has too many pages. Please upload a file with {MAX_PDF_PAGES} pages or fewer.")
    parts = []
    for page in reader.pages:
        parts.append(page.extract_text() or "")
        if sum(map(len, parts)) >= MAX_EXTRACTED_CHARACTERS:
            break
    return "\n".join(parts)


def _extract_docx(data: bytes) -> str:
    from docx import Document

    doc = Document(io.BytesIO(data))
    parts = [p.text for p in doc.paragraphs if p.text]
    for table in doc.tables:
        for row in table.rows:
            parts.append(" | ".join(cell.text for cell in row.cells))
    return "\n".join(parts)


def _extract_xlsx(data: bytes) -> str:
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    parts = []
    cell_count = 0
    try:
        for sheet in workbook.worksheets[:MAX_SPREADSHEET_SHEETS]:
            parts.append(f"[Sheet: {sheet.title}]")
            for row_number, row in enumerate(sheet.iter_rows(values_only=True), start=1):
                if row_number > MAX_SPREADSHEET_ROWS:
                    parts.append("[Further rows omitted]")
                    break
                values = [str(value).strip() if value is not None else "" for value in row]
                cell_count += len(values)
                if cell_count > MAX_SPREADSHEET_CELLS:
                    parts.append("[Further spreadsheet cells omitted]")
                    return "\n".join(parts)
                if any(values):
                    parts.append(" | ".join(values))
                if sum(map(len, parts)) >= MAX_EXTRACTED_CHARACTERS:
                    return "\n".join(parts)
    finally:
        workbook.close()
    return "\n".join(parts)


def _extract_xls(data: bytes) -> str:
    import xlrd

    workbook = xlrd.open_workbook(file_contents=data, on_demand=True)
    parts = []
    cell_count = 0
    try:
        for sheet in workbook.sheets()[:MAX_SPREADSHEET_SHEETS]:
            parts.append(f"[Sheet: {sheet.name}]")
            for row_number in range(min(sheet.nrows, MAX_SPREADSHEET_ROWS)):
                row = sheet.row_values(row_number)
                cell_count += len(row)
                if cell_count > MAX_SPREADSHEET_CELLS:
                    parts.append("[Further spreadsheet cells omitted]")
                    return "\n".join(parts)
                values = [str(value).strip() for value in row]
                if any(values):
                    parts.append(" | ".join(values))
                if sum(map(len, parts)) >= MAX_EXTRACTED_CHARACTERS:
                    return "\n".join(parts)
    finally:
        workbook.release_resources()
    return "\n".join(parts)


def _extract_pptx(data: bytes) -> str:
    from pptx import Presentation

    presentation = Presentation(io.BytesIO(data))
    parts = []
    for slide_number, slide in enumerate(presentation.slides, start=1):
        parts.append(f"[Slide {slide_number}]")
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False):
                value = shape.text.strip()
                if value:
                    parts.append(value)
            if getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    parts.append(" | ".join(cell.text for cell in row.cells))
            if sum(map(len, parts)) >= MAX_EXTRACTED_CHARACTERS:
                break
        if sum(map(len, parts)) >= MAX_EXTRACTED_CHARACTERS:
            break
    return "\n".join(parts)


def _extract_rtf(data: bytes) -> str:
    from striprtf.striprtf import rtf_to_text

    return rtf_to_text(_decode_text(data))


def extract_document_text(filename: str, data: bytes) -> str:
    """Extract searchable text from a supported Telegram document."""
    suffix = PurePosixPath(filename or "").suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        supported = ", ".join(sorted(SUPPORTED_EXTENSIONS))
        raise DocumentExtractionError(
            f"That file format isn't supported yet. Supported formats: {supported}."
        )
    if not data:
        raise DocumentExtractionError("That file is empty.")

    try:
        if suffix == ".pdf":
            text = _extract_pdf(data)
        elif suffix == ".docx":
            text = _extract_docx(data)
        elif suffix == ".xlsx":
            text = _extract_xlsx(data)
        elif suffix == ".xls":
            text = _extract_xls(data)
        elif suffix == ".pptx":
            text = _extract_pptx(data)
        elif suffix == ".rtf":
            text = _extract_rtf(data)
        elif suffix == ".json":
            text = json.dumps(json.loads(_decode_text(data)), ensure_ascii=False, indent=2)
        elif suffix in {".csv", ".tsv"}:
            delimiter = "\t" if suffix == ".tsv" else ","
            rows = csv.reader(io.StringIO(_decode_text(data)), delimiter=delimiter)
            text = "\n".join(" | ".join(row) for row in rows)
        else:
            text = _decode_text(data)
    except DocumentExtractionError:
        raise
    except Exception as exc:
        raise DocumentExtractionError(
            "I couldn't extract text from this file. It may be damaged, encrypted, or in an unsupported variant."
        ) from exc

    return _clean_text(text)
