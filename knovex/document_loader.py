from pathlib import Path
from typing import List, Optional
from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter

from knovex.config import get_settings

settings = get_settings()


def _is_section_heading(text: str) -> bool:
    """
    Heuristic: a paragraph is a section heading when it is short (3-100 chars)
    and either starts with a digit/section number or is written in ALL CAPS.
    Filters out boilerplate legalese, disclaimers, and warnings that are capitalized.
    """
    stripped = text.strip()
    if not stripped or len(stripped) > 100 or len(stripped) < 3:
        return False

    lower_s = stripped.lower()
    # Reject common non-heading boilerplate that appears in uppercase
    if any(p in lower_s for p in ("confidential", "all rights reserved", "do not distribute", "disclaimer", "warning:", "note:")):
        return False

    # True for numbered sections like "1. Introduction" or "2.3 Leave Policy"
    if stripped[0].isdigit() and (" " in stripped or "." in stripped):
        return True

    # True for short ALL CAPS phrases with at least 4 letters like "LEAVE POLICY"
    letters = [c for c in stripped if c.isalpha()]
    if len(letters) >= 4 and stripped.isupper():
        return True

    return False


def _build_breadcrumb(filename: str, heading: str = "") -> str:
    """Return a one-line breadcrumb prefix to prepend to a prose chunk."""
    if heading:
        return f"[{filename} > {heading}]"
    return f"[{filename}]"


def _chunk_text_with_breadcrumb(
    text: str,
    text_splitter: RecursiveCharacterTextSplitter,
    breadcrumb: str,
    page_num: int,
    is_table: bool = False,
) -> List[Document]:
    """
    Splits text into chunks and guarantees EVERY chunk carries its contextual breadcrumb prefix.
    Prevents later chunks on a page from losing document and section context in BM25/Dense search.
    """
    clean_text = text.strip()
    if not clean_text:
        return []

    raw_chunks = text_splitter.split_text(clean_text)
    docs: List[Document] = []
    for c in raw_chunks:
        c_stripped = c.strip()
        if not c_stripped:
            continue
        content = f"{breadcrumb}\n\n{c_stripped}" if breadcrumb else c_stripped
        meta = {"page": page_num}
        if is_table:
            meta["is_table"] = True
        docs.append(Document(page_content=content, metadata=meta))
    return docs


def _extract_markdown_blocks(text: str) -> List[dict]:
    """
    Parses Markdown text into atomic blocks: tables (preserved intact) and prose paragraphs.
    Prevents Markdown tables from being sliced mid-table across chunk boundaries without headers.
    """
    lines = text.split("\n")
    blocks = []
    current_table_lines = []
    current_prose_lines = []

    for line in lines:
        stripped = line.strip()
        is_table_row = stripped.startswith("|") and stripped.endswith("|") and "|" in stripped[1:-1]
        if is_table_row:
            if current_prose_lines:
                blocks.append({"kind": "prose", "text": "\n".join(current_prose_lines)})
                current_prose_lines = []
            current_table_lines.append(stripped)
        else:
            if current_table_lines:
                blocks.append({"kind": "table", "text": "\n".join(current_table_lines)})
                current_table_lines = []
            current_prose_lines.append(line)

    if current_table_lines:
        blocks.append({"kind": "table", "text": "\n".join(current_table_lines)})
    if current_prose_lines:
        blocks.append({"kind": "prose", "text": "\n".join(current_prose_lines)})

    return blocks


def parse_and_chunk_document(
    file_path: Path,
    document_id: str,
    tenant_id: str,
    chunk_size: Optional[int] = None,
    chunk_overlap: Optional[int] = None,
) -> List[Document]:
    """
    Parses and chunks uploaded documents into structured passages.
    Preserves document, tenant, and page metadata across chunk boundaries.

    PDF parsing:
      - Uses PyMuPDF's built-in table engine to identify tabular data.
      - Tables are preserved as atomic Markdown chunks (never broken mid-row).
      - Surrounding prose text is split with RecursiveCharacterTextSplitter as normal.
      - Requires zero external dependencies.

    TXT / MD:
      - Cleanly parsed with standard TextLoader and chunked.
    """
    chunk_size = chunk_size or settings.CHUNK_SIZE
    chunk_overlap = chunk_overlap or settings.CHUNK_OVERLAP

    # Recursive chunking with overlap across paragraph and sentence boundaries
    text_splitter = RecursiveCharacterTextSplitter(
        chunk_size=chunk_size,
        chunk_overlap=chunk_overlap,
        separators=["\n\n", "\n", ". ", " ", ""],
    )

    file_ext = file_path.suffix.lower()
    filename = file_path.name
    all_split_docs: List[Document] = []

    if file_ext == ".pdf":
        import pymupdf

        doc = pymupdf.open(str(file_path))
        total_pages = len(doc)

        for page_idx, page in enumerate(doc):
            page_num = page_idx + 1

            # Detect any tables on the current page
            tabs = page.find_tables()
            tab_rects = [pymupdf.Rect(t.bbox) for t in tabs] if tabs and tabs.tables else []

            if tab_rects:
                # 1. Preserve tables as atomic markdown chunks
                for t in tabs:
                    table_md = t.to_markdown().strip()
                    if table_md:
                        all_split_docs.append(
                            Document(
                                page_content=table_md,
                                metadata={"page": page_num, "is_table": True},
                            )
                        )

                # 2. Extract surrounding prose text outside of table bounding boxes
                blocks = page.get_text("blocks")
                prose_parts = []
                for b in blocks:
                    r = pymupdf.Rect(b[:4])
                    if not any(r.intersects(tr) for tr in tab_rects):
                        prose_parts.append(b[4])

                prose_text = "".join(prose_parts).strip()
                if prose_text:
                    breadcrumb = _build_breadcrumb(filename, f"Page {page_num}")
                    prose_chunks = _chunk_text_with_breadcrumb(prose_text, text_splitter, breadcrumb, page_num)
                    all_split_docs.extend(prose_chunks)

            else:
                # Standard text page: identical to original behavior
                page_text = page.get_text().strip()
                if page_text:
                    breadcrumb = _build_breadcrumb(filename, f"Page {page_num}")
                    page_chunks = _chunk_text_with_breadcrumb(page_text, text_splitter, breadcrumb, page_num)
                    all_split_docs.extend(page_chunks)

        doc.close()

    elif file_ext in {".txt", ".md"}:
        from langchain_community.document_loaders import TextLoader

        loader = TextLoader(str(file_path), encoding="utf-8")
        raw_docs = loader.load()
        total_pages = 1
        breadcrumb = _build_breadcrumb(filename)
        for d in raw_docs:
            raw_content = d.page_content.strip()
            if not raw_content:
                continue
            blocks = _extract_markdown_blocks(raw_content)
            for b in blocks:
                if b["kind"] == "table":
                    # Keep markdown table atomic with breadcrumb and column headers intact
                    table_content = f"{breadcrumb}\n\n{b['text']}" if breadcrumb else b['text']
                    all_split_docs.append(Document(
                        page_content=table_content,
                        metadata={"page": 1, "is_table": True}
                    ))
                else:
                    chunks = _chunk_text_with_breadcrumb(b["text"], text_splitter, breadcrumb, 1)
                    all_split_docs.extend(chunks)

    elif file_ext == ".docx":
        import docx

        doc = docx.Document(str(file_path))
        current_page = 1
        chars_on_page = 0
        PAGE_CHAR_THRESHOLD = 2500  # ~450-500 words standard A4 single-spaced page

        def _has_page_break(element) -> bool:
            for node in element.iter():
                tag = node.tag.lower()
                if tag.endswith("lastrenderedpagebreak"):
                    return True
                if tag.endswith("br"):
                    for k, v in node.attrib.items():
                        if k.lower().endswith("type") and str(v).lower() == "page":
                            return True
            return False

        # Collect raw document elements in exact document order
        raw_elements = []
        for child in doc.element.body.iterchildren():
            if _has_page_break(child):
                current_page += 1
                chars_on_page = 0

            if child.tag.endswith("p"):
                # Extract paragraph text
                text = "".join(node.text for node in child.iter() if node.tag.endswith("t") and node.text).strip()
                if text:
                    chars_on_page += len(text)
                    if chars_on_page >= PAGE_CHAR_THRESHOLD:
                        current_page += 1
                        chars_on_page = len(text)
                    raw_elements.append({"kind": "p", "text": text, "page": current_page})

            elif child.tag.endswith("tbl"):
                # Extract table as structured Markdown
                from docx.table import Table

                t = Table(child, doc)
                rows_data = []
                for row in t.rows:
                    row_cells = [cell.text.replace("\n", " ").replace("|", "/").strip() for cell in row.cells]
                    rows_data.append(row_cells)

                if rows_data:
                    header = rows_data[0]
                    col_count = max(len(header), 1)
                    md_lines = [
                        "| " + " | ".join(header) + " |",
                        "| " + " | ".join(["---"] * col_count) + " |",
                    ]
                    for r in rows_data[1:]:
                        padded = r + [""] * (col_count - len(r)) if len(r) < col_count else r[:col_count]
                        md_lines.append("| " + " | ".join(padded) + " |")

                    raw_table_md = "\n".join(md_lines).strip()
                    if raw_table_md:
                        chars_on_page += len(raw_table_md)
                        if chars_on_page >= PAGE_CHAR_THRESHOLD:
                            current_page += 1
                            chars_on_page = len(raw_table_md)
                        raw_elements.append({"kind": "tbl", "text": raw_table_md, "page": current_page})

        recent_heading: str = ""
        # 1. Build contextual table chunks: enrich each table with its section heading,
        # immediate introductory paragraph, and immediate explanation/calculation rules.
        # This guarantees CrossEncoder and dense retrieval score compound multi-aspect
        # queries (e.g. rate + weight rule + service name) directly to the table chunk.
        for i, el in enumerate(raw_elements):
            if el["kind"] == "p":
                txt = el["text"]
                if len(txt) < 120 or (txt and txt[0].isdigit()):
                    recent_heading = txt
            elif el["kind"] == "tbl":
                t_md = el["text"]
                t_page = el["page"]
                ctx_parts = []
                if recent_heading:
                    ctx_parts.append(f"### {recent_heading}")

                # Immediate preceding intro paragraph
                if i > 0 and raw_elements[i - 1]["kind"] == "p":
                    prev_txt = raw_elements[i - 1]["text"]
                    if prev_txt != recent_heading and len(prev_txt) < 400:
                        ctx_parts.append(prev_txt)

                ctx_parts.append(t_md)

                # Immediate following explanatory / formula paragraph
                if i + 1 < len(raw_elements) and raw_elements[i + 1]["kind"] == "p":
                    next_txt = raw_elements[i + 1]["text"]
                    if len(next_txt) < 500:
                        ctx_parts.append(next_txt)

                rich_table_content = "\n\n".join(ctx_parts)
                all_split_docs.append(
                    Document(page_content=rich_table_content, metadata={"page": t_page, "is_table": True})
                )

        # 2. Accumulate prose per page and split with text_splitter for standard narrative passages.
        # Track the last section heading seen on or before each page so the breadcrumb is accurate.
        page_prose: dict = {}
        page_last_heading: dict = {}  # page_num -> last heading text seen up to that page
        running_heading = ""
        for el in raw_elements:
            if el["kind"] == "p":
                if _is_section_heading(el["text"]):
                    running_heading = el["text"]
                page_last_heading[el["page"]] = running_heading
                page_prose.setdefault(el["page"], []).append(el["text"])

        for p_num, p_texts in sorted(page_prose.items()):
            heading = page_last_heading.get(p_num, "")
            breadcrumb = _build_breadcrumb(filename, heading)
            page_text = "\n\n".join(p_texts)
            p_chunks = _chunk_text_with_breadcrumb(page_text, text_splitter, breadcrumb, p_num)
            all_split_docs.extend(p_chunks)

        total_pages = max(1, current_page)

        # Safety fallback: if iterchildren() extracted no chunks, use standard doc.paragraphs
        if not all_split_docs and doc.paragraphs:
            fallback_page = 1
            fallback_chars = 0
            for p in doc.paragraphs:
                p_text = p.text.strip()
                if not p_text:
                    continue
                fallback_chars += len(p_text)
                if fallback_chars >= PAGE_CHAR_THRESHOLD:
                    fallback_page += 1
                    fallback_chars = len(p_text)

                p_chunks = text_splitter.split_documents([
                    Document(page_content=p_text, metadata={"page": fallback_page})
                ])
                all_split_docs.extend(p_chunks)

            total_pages = max(1, fallback_page)

    elif file_ext == ".csv":
        import csv
        import io

        total_pages = 1

        # Safe encoding detection (Excel utf-8-sig BOM, utf-8, latin-1)
        raw_text = None
        for enc in ("utf-8-sig", "utf-8", "latin-1"):
            try:
                with open(file_path, "r", encoding=enc) as f:
                    raw_text = f.read()
                break
            except (UnicodeDecodeError, LookupError):
                continue

        if not raw_text:
            raise ValueError("Could not decode CSV file content.")

        reader = csv.reader(io.StringIO(raw_text))
        rows = list(reader)

        if rows:
            clean_rows = [
                [cell.replace("\n", " ").replace("|", "/").strip() for cell in row]
                for row in rows
                if any(cell.strip() for cell in row)
            ]
            if clean_rows:
                header = clean_rows[0]
                col_count = max(len(header), 1)
                data_rows = clean_rows[1:]

                header_md = "| " + " | ".join(header) + " |"
                sep_md = "| " + " | ".join(["---"] * col_count) + " |"
                base_header_lines = [header_md, sep_md]
                base_header_chars = len(header_md) + len(sep_md) + 2

                if not data_rows:
                    all_split_docs.append(
                        Document(page_content="\n".join(base_header_lines), metadata={"page": 1, "is_table": True})
                    )
                else:
                    # Dynamic character-aware table chunking:
                    # Target ~800-1000 characters per chunk (max 8 rows) to strictly prevent LLM context overflow
                    # while preserving tabular markdown headers on every chunk for retrieval accuracy.
                    target_chunk_chars = chunk_size or settings.CHUNK_SIZE
                    current_rows: List[str] = []
                    current_chars = base_header_chars
                    chunk_page = 1

                    for row in data_rows:
                        padded = row + [""] * (col_count - len(row)) if len(row) < col_count else row[:col_count]
                        row_line = "| " + " | ".join(padded) + " |"
                        row_chars = len(row_line) + 1

                        # If adding this row exceeds target and we already have rows, flush chunk
                        if current_rows and ((current_chars + row_chars > target_chunk_chars) or len(current_rows) >= 8):
                            table_md = "\n".join(base_header_lines + current_rows).strip()
                            all_split_docs.append(
                                Document(page_content=table_md, metadata={"page": chunk_page, "is_table": True})
                            )
                            chunk_page += 1
                            current_rows = [row_line]
                            current_chars = base_header_chars + row_chars
                        else:
                            current_rows.append(row_line)
                            current_chars += row_chars

                    if current_rows:
                        table_md = "\n".join(base_header_lines + current_rows).strip()
                        all_split_docs.append(
                            Document(page_content=table_md, metadata={"page": chunk_page, "is_table": True})
                        )

                total_pages = max(1, len(all_split_docs))

    else:
        raise ValueError(f"Unsupported file type: {file_ext}")

    # Attach tenant, document and index metadata to every chunk
    chunks: List[Document] = []
    for idx, doc_item in enumerate(all_split_docs):
        content = doc_item.page_content.strip()
        if not content:
            continue

        page_num = doc_item.metadata.get("page", 1)
        meta = {
            "tenant_id": tenant_id,
            "document_id": document_id,
            "source": filename,
            "page": page_num,
            "total_pages": total_pages,
            "chunk_index": idx,
        }
        if doc_item.metadata.get("is_table"):
            meta["is_table"] = True

        chunks.append(
            Document(
                page_content=content,
                metadata=meta,
            )
        )

    return chunks
