# SPDX-License-Identifier: AGPL-3.0-or-later
import gzip
import html
import json
import logging
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urlencode

import requests
import streamlit as st

try:
    import pypandoc
    _bundled_pandoc = os.path.join(
        os.path.dirname(os.path.realpath(pypandoc.__file__)), "files", "pandoc"
    )
    if os.path.isfile(_bundled_pandoc) and os.access(_bundled_pandoc, os.X_OK):
        os.environ.setdefault("PYPANDOC_PANDOC", _bundled_pandoc)
except ImportError:
    pypandoc = None

try:
    import pymupdf4llm
except ImportError:
    pymupdf4llm = None

try:
    import fitz
except ImportError:
    fitz = None


st.set_page_config(
    page_title="arXiv to Markdown & Org-mode",
    page_icon="📄",
    layout="centered",
    initial_sidebar_state="collapsed",
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Accepts URLs from arxiv.org (abs/pdf/html/src) or ar5iv.org, arXiv: prefixes, or bare IDs.
ARXIV_ID_PATTERN = re.compile(
    r'(?:(?:https?://)?(?:www\.)?(?:export\.)?(?:arxiv\.org/(?:abs|pdf|html|src)|ar5iv\.org/(?:abs|html))/|arxiv:\s*)'
    r'(\d{4}\.\d{4,5}(?:v\d+)?|[a-z\-]+(?:\.[a-z\-]+)?/\d{7}(?:v\d+)?)',
    re.IGNORECASE,
)
BARE_ARXIV_ID_PATTERN = re.compile(
    r'^(\d{4}\.\d{4,5}(?:v\d+)?|[a-z\-]+(?:\.[a-z\-]+)?/\d{7}(?:v\d+)?)$',
    re.IGNORECASE,
)

TEX_MAIN_CANDIDATES = ['main.tex', 'ms.tex', 'paper.tex', 'article.tex', 'root.tex', 'text.tex']

EXAMPLE_PAPERS = [
    ("Parrondo Walks", "1702.05927"),
    ("Light-Matter", "2101.12545"),
    ("AC-Driven TLS", "2203.03410"),
]


class ProcessLogger:
    def __init__(self, on_log: Optional[Callable[[str, str], None]] = None):
        self.entries: List[Tuple[str, str, str]] = []
        self.on_log = on_log

    def log(self, message: str, level: str = "info"):
        timestamp = time.strftime("%H:%M:%S")
        self.entries.append((level, message, timestamp))
        if level == "error":
            logger.error(message)
        elif level == "warning":
            logger.warning(message)
        else:
            logger.info(message)
        if self.on_log is not None:
            try:
                self.on_log(message, level)
            except Exception:
                pass

    def get_logs_html(self) -> str:
        rows = []
        for level, msg, ts in self.entries:
            safe_level = html.escape(level)
            safe_msg = html.escape(msg)
            safe_ts = html.escape(ts)
            rows.append(
                f'<div class="log-entry {safe_level}">'
                f'<span class="log-ts">[{safe_ts}]</span>'
                f'<span class="log-lvl">{safe_level.upper()}</span>'
                f'<span class="log-msg">{safe_msg}</span>'
                f'</div>'
            )
        return "".join(rows)


def extract_arxiv_id(input_str: str) -> Optional[str]:
    if not input_str:
        return None
    cleaned = input_str.strip()
    if not cleaned:
        return None

    # Strip common URL query/fragment suffixes and trailing .pdf
    cleaned_no_query = cleaned.split('?', 1)[0].split('#', 1)[0].rstrip('/')
    if cleaned_no_query.lower().endswith('.pdf'):
        cleaned_no_query = cleaned_no_query[:-4]

    match = ARXIV_ID_PATTERN.search(cleaned_no_query)
    if match:
        return match.group(1)

    bare_match = BARE_ARXIV_ID_PATTERN.match(cleaned_no_query)
    if bare_match:
        return bare_match.group(1)

    return None


def fetch_arxiv_metadata(arxiv_id: str) -> Optional[Dict[str, object]]:
    """Fetch paper title, authors, and publication year from the arXiv Atom API."""
    api_url = f"https://export.arxiv.org/api/query?id_list={arxiv_id}"
    try:
        resp = requests.get(api_url, timeout=5)
        resp.raise_for_status()
        root = ET.fromstring(resp.text)
        ns = {'atom': 'http://www.w3.org/2005/Atom'}
        entry = root.find('atom:entry', ns)
        if entry is None:
            return None

        title_el = entry.find('atom:title', ns)
        title = re.sub(r'\s+', ' ', title_el.text or '').strip() if title_el is not None else ""
        if not title or title.lower() == "error":
            return None

        authors = []
        for author_el in entry.findall('atom:author', ns):
            name_el = author_el.find('atom:name', ns)
            if name_el is not None and name_el.text:
                authors.append(name_el.text.strip())

        published_el = entry.find('atom:published', ns)
        year = ""
        if published_el is not None and published_el.text:
            year = published_el.text.strip()[:4]

        return {
            "title": title,
            "authors": authors,
            "year": year,
        }
    except Exception:
        return None


def download_file(url: str, dest_path: str, process_logger: ProcessLogger, timeout: int = 60) -> bool:
    try:
        process_logger.log(f"Downloading: {url}")
        response = requests.get(url, stream=True, timeout=timeout)
        response.raise_for_status()
        with open(dest_path, 'wb') as f:
            for chunk in response.iter_content(chunk_size=8192):
                f.write(chunk)
        process_logger.log("Download complete", "success")
        return True
    except requests.exceptions.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            process_logger.log(f"Not found (404): {url}", "warning")
        else:
            process_logger.log(f"HTTP error: {e}", "error")
        return False
    except Exception as e:
        process_logger.log(f"Download failed: {e}", "error")
        return False


def extract_archive(archive_path: str, extract_dir: str, process_logger: ProcessLogger) -> bool:
    """Extract a .tar.*/.gz archive or single-file gzip/plain TeX source into extract_dir."""
    try:
        process_logger.log("Extracting source archive")
        try:
            with tarfile.open(archive_path, 'r:*') as tar:
                try:
                    tar.extractall(extract_dir, filter="data")
                except TypeError:
                    tar.extractall(extract_dir)
            process_logger.log("Source archive extracted", "success")
            return True
        except (tarfile.TarError, EOFError, OSError):
            pass

        try:
            with gzip.open(archive_path, 'rb') as f_in:
                raw = f_in.read()
            if raw and not raw.lstrip().startswith(b'%PDF'):
                out_path = os.path.join(extract_dir, 'main.tex')
                with open(out_path, 'wb') as f_out:
                    f_out.write(raw)
                process_logger.log("Extracted single gzipped TeX source", "success")
                return True
        except (gzip.BadGzipFile, EOFError, OSError):
            pass

        try:
            with open(archive_path, 'rb') as f_in:
                raw = f_in.read()
            head = raw[:4096]
            if (
                raw
                and not raw.lstrip().startswith(b'%PDF')
                and any(tok in head for tok in (b'\\documentclass', b'\\documentstyle', b'\\begin{document}'))
            ):
                out_path = os.path.join(extract_dir, 'main.tex')
                with open(out_path, 'wb') as f_out:
                    f_out.write(raw)
                process_logger.log("Copied uncompressed single TeX source", "success")
                return True
        except OSError:
            pass

        process_logger.log("Extraction failed: unsupported or unreadable source archive", "warning")
        return False
    except Exception as e:
        process_logger.log(f"Extraction failed: {e}", "error")
        return False


def find_main_tex_file(tex_dir: str, process_logger: ProcessLogger) -> Optional[str]:
    tex_files = []
    for root, _, files in os.walk(tex_dir):
        for f in files:
            if f.endswith('.tex'):
                full_path = os.path.join(root, f)
                rel_path = os.path.relpath(full_path, tex_dir)
                tex_files.append((rel_path, full_path))

    if not tex_files:
        process_logger.log("No .tex files found in source archive", "warning")
        return None

    for candidate in TEX_MAIN_CANDIDATES:
        for rel, full in tex_files:
            if rel == candidate or rel.endswith('/' + candidate):
                process_logger.log(f"Found main TeX file: {rel}", "success")
                return full

    for rel, full in tex_files:
        try:
            with open(full, 'r', encoding='utf-8', errors='ignore') as f:
                content = f.read(5000)
                if r'\documentclass' in content:
                    process_logger.log(f"Found main TeX file (documentclass): {rel}", "success")
                    return full
        except Exception:
            continue

    largest = max(tex_files, key=lambda x: os.path.getsize(x[1]))
    process_logger.log(f"Using largest TeX file as main: {largest[0]}", "warning")
    return largest[1]


def resolve_inputs(main_tex_path: str, process_logger: ProcessLogger, visited: Optional[set] = None) -> str:
    if visited is None:
        visited = set()

    main_tex_path = os.path.abspath(main_tex_path)
    if main_tex_path in visited:
        return ""
    next_visited = visited | {main_tex_path}

    tex_dir = os.path.dirname(main_tex_path)

    try:
        with open(main_tex_path, 'r', encoding='utf-8', errors='ignore') as f:
            content = f.read()
    except Exception as e:
        process_logger.log(f"Failed to read {main_tex_path}: {e}", "error")
        return ""

    input_pattern = re.compile(r'\\(?:input|include)\{([^}]+)\}')

    def replace_input(match):
        raw_ref = match.group(1).strip()
        candidates = [raw_ref] if os.path.splitext(raw_ref)[1] else [raw_ref, f"{raw_ref}.tex"]

        included_path = None
        for cand in candidates:
            direct = os.path.join(tex_dir, cand)
            if os.path.isfile(direct):
                included_path = direct
                break

        if included_path is None:
            for cand in candidates:
                basename = os.path.basename(cand)
                for root, _, files in os.walk(tex_dir):
                    if basename in files:
                        included_path = os.path.join(root, basename)
                        break
                if included_path is not None:
                    break

        if included_path and os.path.isfile(included_path):
            process_logger.log(f"Resolving \\input{{{raw_ref}}}")
            return resolve_inputs(included_path, process_logger, next_visited)

        process_logger.log(f"Included file not found: {raw_ref}", "warning")
        return match.group(0)

    resolved_lines = []
    for line in content.splitlines():
        comment_match = re.search(r'(?<!\\)(?:\\\\)*%', line)
        code_part = line[:comment_match.start()] if comment_match else line
        comment_part = line[comment_match.start():] if comment_match else ""
        if r'\input' in code_part or r'\include' in code_part:
            resolved_lines.append(input_pattern.sub(replace_input, code_part) + comment_part)
        else:
            resolved_lines.append(line)

    return "\n".join(resolved_lines)


def _flatten_table_cell_macros(tex: str) -> str:
    """Flatten \\makecell, \\thead, and \\shortstack inside LaTeX tables so Pandoc parses them."""
    pattern = re.compile(r'\\(?:makecell|thead|shortstack)(?:\[[^\]]*\])?\{')
    out: List[str] = []
    i = 0
    while i < len(tex):
        m = pattern.search(tex, i)
        if not m:
            out.append(tex[i:])
            break
        out.append(tex[i:m.start()])
        j = m.end()
        depth = 1
        while j < len(tex) and depth > 0:
            if tex[j] == '{' and (j == 0 or tex[j - 1] != '\\'):
                depth += 1
            elif tex[j] == '}' and (j == 0 or tex[j - 1] != '\\'):
                depth -= 1
            j += 1
        inner = tex[m.end():j - 1]
        inner = re.sub(r'\\\\(?:\[[^\]]*\])?', ' ', inner)
        out.append(inner)
        i = j
    return "".join(out)


def _normalize_colspec(colspec: str) -> str:
    """Map tabularx/tabulary column letters (X, L, R, C, J) outside braces to l/r/c."""
    mapping = {'X': 'l', 'L': 'l', 'R': 'r', 'C': 'c', 'J': 'l'}
    out: List[str] = []
    depth = 0
    for ch in colspec:
        if ch == '{':
            depth += 1
            out.append(ch)
        elif ch == '}' and depth > 0:
            depth -= 1
            out.append(ch)
        elif depth == 0 and ch in mapping:
            out.append(mapping[ch])
        else:
            out.append(ch)
    return "".join(out)


def _preprocess_tex(tex_content: str) -> str:
    """Normalize LaTeX wrappers, table cell macros, and glue primitives for Pandoc."""
    # Pandoc's LaTeX reader drops \\begin{abstract} entirely; surface it as a section.
    tex_content = re.sub(
        r'\\begin\{abstract\}(?:\[[^\]]*\])?',
        r'\n\\section*{Abstract}\n',
        tex_content,
    )
    tex_content = re.sub(r'\\end\{abstract\}', '', tex_content)
    # Placement args (e.g. [!htbp]) make Pandoc emit raw-HTML figures/tables whose
    # captions vanish when raw_html is disabled; placement is meaningless in Markdown.
    tex_content = re.sub(
        r'\\begin\{(figure\*?|table\*?)\}\s*\[[^\]]*\]',
        r'\\begin{\1}',
        tex_content,
    )
    # \\cmidrule(lr){2-4} otherwise leaks "(lr) 2-4" into table header cells.
    tex_content = re.sub(r'\\cmidrule(?:\([^)]*\))?\{[^}]*\}', '', tex_content)
    tex_content = re.sub(
        r'\\begin\{CJK\*?\}(?:\[[^\]]*\])?(?:\{[^}]*\}){1,2}',
        '',
        tex_content,
    )
    tex_content = re.sub(r'\\end\{CJK\*?\}', '', tex_content)
    tex_content = re.sub(
        r'\\[hv]skip\s*[-+]?\d*\.?\d+\s*(?:em|ex|pt|bp|in|cm|mm|pc|dd|cc|sp|mu|px)'
        r'(?:\s+(?:plus|minus)\s*[-+]?\d*\.?\d+\s*(?:em|ex|pt|bp|in|cm|mm|pc|dd|cc|sp|mu|px|fil+))*',
        ' ',
        tex_content,
    )
    tex_content = _flatten_table_cell_macros(tex_content)
    tex_content = re.sub(
        r'\\begin\{(?:tabularx|tabulary|xltabular|tabular\*)\}\{[^}]*\}\{([^}]*)\}',
        lambda m: f"\\begin{{tabular}}{{{_normalize_colspec(m.group(1))}}}",
        tex_content,
    )
    tex_content = re.sub(r'\\end\{(?:tabularx|tabulary|xltabular|tabular\*)\}', r'\\end{tabular}', tex_content)
    tex_content = re.sub(
        r'\\begin\{wrapfigure\}(?:\[[^\]]*\])?\{[^}]*\}\{[^}]*\}',
        r'\\begin{figure}',
        tex_content,
    )
    tex_content = re.sub(r'\\end\{wrapfigure\}', r'\\end{figure}', tex_content)
    return tex_content


_EMPTY_PIPE_ROW_RE = re.compile(r'^\|(?:\s*\|)+\s*$')
_SEP_PIPE_ROW_RE = re.compile(r'^\|(?:\s*:?-+:?\s*\|)+\s*$')
_ANY_PIPE_ROW_RE = re.compile(r'^\|.*\|\s*$')
_INLINE_MATH_IN_CELL_RE = re.compile(r'(?<!\$)\$(?!\$)([^$\n]+?)(?<!\$)\$(?!\$)')


def _escape_pipes_in_table_math(row: str) -> str:
    """Escape | inside inline $...$ math spans on pipe-table rows so GFM doesn't split cells."""
    def _repl(match: re.Match) -> str:
        inner = match.group(1)
        if '|' not in inner:
            return match.group(0)
        inner = re.sub(r'(?<!\\)\|\|', r'\\Vert{}', inner)
        inner = re.sub(r'(?<!\\)\|', r'\\vert{}', inner)
        return f"${inner.strip()}$"

    return _INLINE_MATH_IN_CELL_RE.sub(_repl, row)


def _clean_markdown_tables(markdown: str) -> str:
    """Promote empty pipe-table headers, protect math pipes, and clean captions."""
    lines = markdown.splitlines()
    n = len(lines)
    out: List[str] = []
    i = 0

    while i < n:
        # Detect a pipe table block starting at line i
        if (
            i + 1 < n
            and _ANY_PIPE_ROW_RE.match(lines[i])
            and _SEP_PIPE_ROW_RE.match(lines[i + 1])
        ):
            table_lines: List[str] = []
            while i < n and _ANY_PIPE_ROW_RE.match(lines[i]):
                table_lines.append(lines[i])
                i += 1

            # If header row is completely empty and a data row exists, promote row 2 to header
            if len(table_lines) >= 3 and _EMPTY_PIPE_ROW_RE.match(table_lines[0]):
                table_lines[0], table_lines[2] = table_lines[2], table_lines[0]
                # Remove the now-empty row at index 2 if it's empty
                if _EMPTY_PIPE_ROW_RE.match(table_lines[2]):
                    table_lines.pop(2)

            for idx, tbl_ln in enumerate(table_lines):
                if idx == 1:
                    out.append(tbl_ln)
                else:
                    out.append(_escape_pipes_in_table_math(tbl_ln))

            # Check for a Pandoc table caption immediately or after one blank line
            cap_idx = i
            if cap_idx < n and lines[cap_idx].strip() == "":
                cap_idx += 1
            if cap_idx < n and re.match(r'^:\s+\S', lines[cap_idx]):
                cap_text = re.sub(r'^:\s+', '', lines[cap_idx]).strip()
                cap_text = re.sub(r'\s*\{#[^}]+\}\s*$', '', cap_text).strip()
                if cap_text:
                    out.append("")
                    out.append(f"*{cap_text}*")
                i = cap_idx + 1
            continue

        out.append(lines[i])
        i += 1

    return "\n".join(out)


def _strip_pandoc_link_attrs(markdown: str) -> str:
    """Strip Pandoc `{...}` attribute blocks after links/images (`](url){#id width=...}`).

    link_attributes must stay enabled or Pandoc's Markdown writer silently drops
    implicit-figure captions; the attribute suffixes are then removed here so
    output stays plain CommonMark.
    """
    return re.sub(r'\]\(([^()\s]+)\)\{[^{}\n]*\}', r'](\1)', markdown)


def _collect_bibliography_files(tex_dir: str, tex_content: str) -> Dict[str, str]:
    """Collect .bib files referenced by \\bibliography/\\addbibresource (fallback: all .bib)."""
    names: List[str] = []
    for grp in re.findall(
        r'\\(?:bibliography|addbibresource)\*?(?:\[[^\]]*\])?\{([^}]+)\}', tex_content
    ):
        names.extend(n.strip() for n in grp.split(',') if n.strip())
    wanted = {
        (n if n.lower().endswith('.bib') else f'{n}.bib').lower() for n in names
    }
    files: Dict[str, str] = {}
    for root, _, filenames in os.walk(tex_dir):
        for fname in filenames:
            if not fname.lower().endswith('.bib'):
                continue
            if wanted and fname.lower() not in wanted:
                continue
            try:
                with open(os.path.join(root, fname), 'r', encoding='utf-8', errors='ignore') as f:
                    files[fname] = f.read()
            except OSError:
                continue
    return files


_KATEX_MACRO_RE = re.compile(r'\\(comm|acomm|ketbra|braket|ket|bra|Tr)\*?(?![A-Za-z])')


def _extract_braced_arg(s: str, start: int) -> Optional[Tuple[str, int]]:
    """Extract a balanced {...} argument starting at or after whitespace from start."""
    n = len(s)
    i = start
    while i < n and s[i].isspace():
        i += 1
    if i >= n or s[i] != '{':
        return None
    depth = 1
    j = i + 1
    while j < n:
        ch = s[j]
        if ch in ('{', '}'):
            k = j - 1
            bs = 0
            while k >= i + 1 and s[k] == '\\':
                bs += 1
                k -= 1
            if bs % 2 == 0:
                depth += 1 if ch == '{' else -1
                if depth == 0:
                    return s[i + 1:j], j + 1
        j += 1
    return None


def _normalize_katex_macros(expr: str) -> str:
    """Rewrite unsupported physics/dsfont/bbm/mbox macros into KaTeX-safe LaTeX."""
    expr = re.sub(r'\\mbox(?=\s*\{)', r'\\text', expr)
    expr = re.sub(r'\\(?:mathds|mathbbm)(?=\s*\{)', r'\\mathbb', expr)
    out: List[str] = []
    pos = 0
    while pos < len(expr):
        m = _KATEX_MACRO_RE.search(expr, pos)
        if not m:
            out.append(expr[pos:])
            break
        out.append(expr[pos:m.start()])
        cmd = m.group(1)
        after = m.end()
        if cmd in ('comm', 'acomm'):
            arg1 = _extract_braced_arg(expr, after)
            arg2 = _extract_braced_arg(expr, arg1[1]) if arg1 else None
            if arg1 and arg2:
                a1 = _normalize_katex_macros(arg1[0])
                a2 = _normalize_katex_macros(arg2[0])
                out.append(f"[{a1}, {a2}]" if cmd == 'comm' else f"\\{{{a1}, {a2}\\}}")
                pos = arg2[1]
                continue
        elif cmd == 'ket':
            # \\ket{X} from physics/braket/qcircuit — unknown to KaTeX.
            arg1 = _extract_braced_arg(expr, after)
            if arg1:
                a1 = _normalize_katex_macros(arg1[0])
                out.append(f"\\left|{a1}\\right\\rangle")
                pos = arg1[1]
                continue
        elif cmd == 'bra':
            arg1 = _extract_braced_arg(expr, after)
            if arg1:
                a1 = _normalize_katex_macros(arg1[0])
                out.append(f"\\left\\langle{a1}\\right|")
                pos = arg1[1]
                continue
        elif cmd == 'braket':
            arg1 = _extract_braced_arg(expr, after)
            if arg1:
                arg2 = _extract_braced_arg(expr, arg1[1])
                a1 = _normalize_katex_macros(arg1[0])
                if arg2:
                    a2 = _normalize_katex_macros(arg2[0])
                    out.append(f"\\left\\langle{a1} \\mid {a2}\\right\\rangle")
                    pos = arg2[1]
                elif '|' in a1:
                    out.append(f"\\left\\langle{a1.replace('|', chr(92) + 'mid ')}\\right\\rangle")
                    pos = arg1[1]
                else:
                    out.append(f"\\left\\langle{a1}\\right\\rangle")
                    pos = arg1[1]
                continue
        elif cmd == 'ketbra':
            arg1 = _extract_braced_arg(expr, after)
            if arg1:
                arg2 = _extract_braced_arg(expr, arg1[1])
                a1 = _normalize_katex_macros(arg1[0])
                a2 = _normalize_katex_macros(arg2[0]) if arg2 else a1
                out.append(f"\\left|{a1}\\right\\rangle\\left\\langle{a2}\\right|")
                pos = arg2[1] if arg2 else arg1[1]
                continue
        elif cmd == 'Tr':
            arg1 = _extract_braced_arg(expr, after)
            if arg1:
                a1 = _normalize_katex_macros(arg1[0])
                out.append(f"\\operatorname{{Tr}}({a1})")
                pos = arg1[1]
                continue
            out.append(r'\operatorname{Tr}')
            pos = after
            continue
        out.append(m.group(0))
        pos = after
    return "".join(out)


def _clean_katex_math_body(body: str) -> str:
    """Clean TeX comments, unsupported macros, split envs, and indentation for KaTeX/CommonMark."""
    body = re.sub(r'(?m)^\s*%.*(?:\r?\n)?', '', body)
    body = re.sub(r'\\label\{[^}]*\}', '', body)
    body = re.sub(r'\\(?:nonumber|notag)\b', '', body)
    body = _normalize_katex_macros(body)
    body = re.sub(
        r'\\(?:tiny|scriptsize|footnotesize|small|normalsize|large|Large|LARGE|huge|Huge)\b',
        '',
        body,
    )
    body = body.replace(r'\begin{split}', r'\begin{aligned}').replace(r'\end{split}', r'\end{aligned}')
    body = re.sub(r'\\mathrm\s+([A-Za-z]+)', r'\\mathrm{\1}', body)
    # Strip blank lines and indentation so CommonMark never splits math into a code block
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    return "\n".join(lines)


def _normalize_markdown_math(markdown: str) -> str:
    """Normalize Pandoc math environments and tables into clean KaTeX-safe Markdown."""
    if not markdown or not markdown.strip():
        return ""
    # Convert equation/align/gather/eqnarray/multline (wrapped or bare) into KaTeX-safe $$ blocks
    env_map = {
        'equation': None,
        'align': 'aligned',
        'gather': 'gathered',
        'eqnarray': 'aligned',
        'multline': 'gathered',
    }
    for env, katex_env in env_map.items():
        def _fmt_env(body: str, inner: Optional[str] = katex_env, src_env: str = env) -> str:
            if src_env == 'eqnarray':
                body = re.sub(r'&\s*([=+\-<>]|\\[A-Za-z]+)\s*&', r'&\1 ', body)
            cleaned_body = _clean_katex_math_body(body)
            if not cleaned_body:
                return ""
            if inner:
                return f"\n\n$$\n\\begin{{{inner}}}\n{cleaned_body}\n\\end{{{inner}}}\n$$\n\n"
            return f"\n\n$$\n{cleaned_body}\n$$\n\n"

        wrapped_pat = rf'\$\$\s*\\begin\{{{env}(\*?)\}}(.*?)\\end\{{{env}\1\}}\s*\$\$'
        markdown = re.sub(wrapped_pat, lambda m: _fmt_env(m.group(2)), markdown, flags=re.DOTALL)
        bare_pat = rf'\\begin\{{{env}(\*?)\}}(.*?)\\end\{{{env}\1\}}'
        markdown = re.sub(bare_pat, lambda m: _fmt_env(m.group(2)), markdown, flags=re.DOTALL)

    # Clean any remaining $$...$$ display math blocks and ensure surrounding blank lines
    def _clean_display_math(match: re.Match) -> str:
        cleaned_body = _clean_katex_math_body(match.group(1))
        if not cleaned_body:
            return ""
        return f"\n\n$$\n{cleaned_body}\n$$\n\n"

    markdown = re.sub(r'[ \t]*\$\$(.*?)\$\$[ \t]*', _clean_display_math, markdown, flags=re.DOTALL)
    # Normalize unsupported physics/dsfont/bbm/mbox macros inside inline $...$ spans as well
    markdown = _INLINE_MATH_IN_CELL_RE.sub(
        lambda m: f"${_normalize_katex_macros(m.group(1))}$",
        markdown,
    )
    # Strip Pandoc raw-HTML spacer comments (e.g. `<!-- -->`{=html})
    markdown = re.sub(r'`<!--\s*-->`\{=html\}', '', markdown)
    markdown = _strip_pandoc_link_attrs(markdown)
    markdown = _clean_markdown_tables(markdown)
    # Collapse excessive blank lines
    markdown = re.sub(r'\n{3,}', '\n\n', markdown)
    cleaned = markdown.strip()
    return (cleaned + '\n') if cleaned else ""


def _get_pandoc_version_str() -> str:
    if pypandoc is not None:
        try:
            return str(pypandoc.get_pandoc_version())
        except Exception:
            pass
    return "unknown"


def _materialize_bibliography_args(
    bibliography_files: Optional[Dict[str, str]],
) -> Tuple[List[str], Optional[tempfile.TemporaryDirectory]]:
    """Write .bib contents to a temp dir and return pandoc --citeproc args for them."""
    if not bibliography_files:
        return [], None
    tmpdir = tempfile.TemporaryDirectory()
    args: List[str] = []
    for name, content in bibliography_files.items():
        bib_path = os.path.join(tmpdir.name, os.path.basename(name))
        try:
            with open(bib_path, 'w', encoding='utf-8') as f:
                f.write(content)
        except OSError:
            continue
        args += ['--citeproc', f'--bibliography={bib_path}']
    if not args:
        tmpdir.cleanup()
        return [], None
    return args, tmpdir


def _run_pandoc_convert_text(tex_content: str, to_format: str, extra_args: List[str]) -> str:
    """Run Pandoc latex->to_format on in-memory TeX; raise RuntimeError on failure."""
    if pypandoc:
        return pypandoc.convert_text(
            tex_content, to_format, format='latex', extra_args=extra_args,
        )
    with tempfile.NamedTemporaryFile(mode='w', suffix='.tex', delete=False, encoding='utf-8') as f:
        f.write(tex_content)
        tex_file = f.name
    try:
        result = subprocess.run(
            ['pandoc', tex_file, '-f', 'latex', '-t', to_format, *extra_args],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or 'pandoc failed')
        return result.stdout
    finally:
        if os.path.exists(tex_file):
            os.unlink(tex_file)


def _convert_tex_with_citeproc(
    tex_content: str,
    to_format: str,
    base_extra_args: List[str],
    bibliography_files: Optional[Dict[str, str]],
    process_logger: ProcessLogger,
) -> Optional[str]:
    """Pandoc-convert TeX, resolving citations via --citeproc when .bib files exist.

    Falls back to plain conversion (raw [@key] citations) if citeproc fails, so a
    malformed .bib can never lose the whole document.
    """
    citeproc_args, bib_tmpdir = _materialize_bibliography_args(bibliography_files)
    try:
        if citeproc_args:
            try:
                return _run_pandoc_convert_text(
                    tex_content, to_format, base_extra_args + citeproc_args,
                )
            except Exception as e:
                process_logger.log(
                    f"Citeproc conversion failed ({e}); retrying without bibliography",
                    "warning",
                )
        return _run_pandoc_convert_text(tex_content, to_format, base_extra_args)
    except Exception as e:
        process_logger.log(f"Pandoc conversion failed: {e}", "error")
        return None
    finally:
        if bib_tmpdir is not None:
            bib_tmpdir.cleanup()


def _build_markdown_header(arxiv_id: str, meta: Optional[Dict[str, object]]) -> str:
    """Build a Markdown title/author header from arXiv metadata.

    Pandoc drops \\title/\\author/affiliations from the TeX body, so the
    Markdown output gets its document heading from the arXiv API instead
    (mirrors _build_org_header for Org-mode).
    """
    title = meta["title"] if meta and meta.get("title") else f"arXiv:{arxiv_id}"
    lines = [f"# {title}", ""]
    if meta and meta.get("authors"):
        authors = ", ".join(str(a) for a in meta["authors"])  # type: ignore[attr-defined]
        lines.append(authors)
        lines.append("")
    bits = [f"arXiv:{arxiv_id}"]
    if meta and meta.get("year"):
        bits.append(str(meta["year"]))
    bits.append(f"https://arxiv.org/abs/{arxiv_id}")
    lines.append(" · ".join(bits))
    lines.append("")
    lines.append("---")
    lines.append("")
    return "\n".join(lines)


def convert_tex_to_markdown(
    tex_content: str,
    process_logger: ProcessLogger,
    bibliography_files: Optional[Dict[str, str]] = None,
    arxiv_id: Optional[str] = None,
    meta: Optional[Dict[str, object]] = None,
) -> Optional[str]:
    process_logger.log(f"Converting LaTeX to Markdown via Pandoc {_get_pandoc_version_str()}")
    # NOTE: link_attributes must stay enabled — disabling it makes Pandoc drop
    # implicit-figure captions entirely. Attribute suffixes are stripped later
    # by _strip_pandoc_link_attrs.
    pandoc_format = (
        "markdown"
        "-simple_tables-multiline_tables-grid_tables"
        "-raw_html-fenced_divs-native_divs-native_spans-bracketed_spans"
        "-header_attributes"
        "+pipe_tables+tex_math_dollars"
    )
    extra_args = ['--wrap=none', '--strip-comments']

    output = _convert_tex_with_citeproc(
        tex_content, pandoc_format, extra_args, bibliography_files, process_logger,
    )
    if output is None:
        return None

    normalized = _normalize_markdown_math(output)
    process_logger.log("LaTeX to Markdown conversion complete", "success")
    if arxiv_id and normalized:
        return _build_markdown_header(arxiv_id, meta) + normalized
    return normalized


def _normalize_org_output(org_text: str) -> str:
    """Unwrap invalid nested \\[\\begin{env}...\\end{env}\\] delimiters in Pandoc Org output."""
    if not org_text or not org_text.strip():
        return ""
    org_text = re.sub(
        r'\\\[\s*(\\begin\{(equation|align|gather|multline|eqnarray)\*?\}.*?\\end\{\2\*?\})\s*\\\]',
        r'\n\n\1\n\n',
        org_text,
        flags=re.DOTALL,
    )
    org_text = re.sub(
        r'([^\n])[ \t]*(\\begin\{(?:equation|align|gather|multline|eqnarray)\*?\})',
        r'\1\n\n\2',
        org_text,
    )
    org_text = re.sub(
        r'([^\n])[ \t]*(\\\[.*?\\\])',
        r'\1\n\n\2',
        org_text,
        flags=re.DOTALL,
    )
    org_text = re.sub(r'\n{3,}', '\n\n', org_text)
    cleaned = org_text.strip()
    return (cleaned + '\n') if cleaned else ""


def _build_org_header(arxiv_id: str, meta: Optional[Dict[str, object]]) -> str:
    """Build an idiomatic Emacs Org-mode metadata header."""
    title = meta["title"] if meta and meta.get("title") else f"arXiv:{arxiv_id}"
    lines = [f"#+TITLE: {title}"]
    if meta and meta.get("authors"):
        authors = ", ".join(str(a) for a in meta["authors"])  # type: ignore[attr-defined]
        lines.append(f"#+AUTHOR: {authors}")
    if meta and meta.get("year"):
        lines.append(f"#+DATE: {meta['year']}")
    lines.append(f"#+URL: https://arxiv.org/abs/{arxiv_id}")
    return "\n".join(lines) + "\n\n"


def convert_tex_to_org(
    tex_content: str,
    process_logger: ProcessLogger,
    arxiv_id: str,
    meta: Optional[Dict[str, object]] = None,
    bibliography_files: Optional[Dict[str, str]] = None,
) -> Optional[str]:
    process_logger.log(f"Converting LaTeX to Org-mode via Pandoc {_get_pandoc_version_str()}")
    extra_args = ['--wrap=none', '--strip-comments']

    output = _convert_tex_with_citeproc(
        tex_content, 'org', extra_args, bibliography_files, process_logger,
    )
    if output is None or not output.strip():
        return None

    cleaned = _normalize_org_output(output)
    if not cleaned:
        return None
    process_logger.log("LaTeX to Org-mode conversion complete", "success")
    return _build_org_header(arxiv_id, meta) + cleaned


def convert_markdown_to_org(
    md_content: str,
    process_logger: ProcessLogger,
    arxiv_id: str,
    meta: Optional[Dict[str, object]] = None,
) -> Optional[str]:
    process_logger.log("Converting PDF Markdown to Org-mode")
    header = _build_org_header(arxiv_id, meta)
    try:
        if pypandoc:
            output = pypandoc.convert_text(
                md_content,
                'org',
                format='markdown',
                extra_args=['--wrap=none'],
            )
        else:
            with tempfile.NamedTemporaryFile(mode='w', suffix='.md', delete=False, encoding='utf-8') as f:
                f.write(md_content)
                md_file = f.name
            try:
                result = subprocess.run(
                    ['pandoc', md_file, '-f', 'markdown', '-t', 'org', '--wrap=none'],
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                if result.returncode != 0:
                    raise RuntimeError(result.stderr)
                output = result.stdout
            finally:
                if os.path.exists(md_file):
                    os.unlink(md_file)

        if output and output.strip():
            cleaned = _normalize_org_output(output)
            if cleaned:
                process_logger.log("Markdown to Org-mode conversion complete", "success")
                return header + cleaned
    except Exception as e:
        process_logger.log(f"Pandoc Markdown->Org failed ({e}), using basic heading fallback", "warning")

    # Pure-Python fallback: convert Markdown ATX headings to Org stars
    fallback_lines = []
    for line in md_content.splitlines():
        m = re.match(r'^(#{1,6})\s+(.*)$', line)
        if m:
            fallback_lines.append(f"{'*' * len(m.group(1))} {m.group(2)}")
        else:
            fallback_lines.append(line)
    fallback_body = re.sub(r'\n{3,}', '\n\n', "\n".join(fallback_lines)).strip() + '\n'
    return header + fallback_body


def _clean_pdf_markdown(md_text: str) -> str:
    """Strip PDF-extractor HTML comments, raw sup/u tags, <br> tags, and replacement chars."""
    if not md_text or not md_text.strip():
        return ""
    md_text = re.sub(r'<!--.*?-->', '', md_text, flags=re.DOTALL)
    md_text = re.sub(r'<br\s*/?>', '\n', md_text, flags=re.IGNORECASE)
    md_text = re.sub(r'</?(?:sup|u)\b[^>]*>', '', md_text, flags=re.IGNORECASE)
    md_text = md_text.replace('\ufffd', '')
    md_text = re.sub(r'\n{3,}', '\n\n', md_text)
    cleaned = md_text.strip()
    return (cleaned + '\n') if cleaned else ""


def convert_pdf_to_markdown(arxiv_id: str, process_logger: ProcessLogger) -> Optional[str]:
    process_logger.log("Attempting PDF fallback conversion")
    pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"

    with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as f:
        pdf_path = f.name

    try:
        if not download_file(pdf_url, pdf_path, process_logger):
            return None

        if pymupdf4llm:
            process_logger.log("Converting PDF to Markdown using pymupdf4llm")
            try:
                md_text = _clean_pdf_markdown(pymupdf4llm.to_markdown(pdf_path))
                if md_text:
                    process_logger.log("PDF to Markdown conversion complete", "success")
                    return md_text
            except Exception as e:
                process_logger.log(f"pymupdf4llm failed: {e}", "error")

        if fitz:
            process_logger.log("Converting PDF to Markdown using PyMuPDF")
            try:
                doc = fitz.open(pdf_path)
                md_parts = []
                for page_num in range(len(doc)):
                    page = doc[page_num]
                    text = page.get_text("text")
                    if text.strip():
                        md_parts.append(f"## Page {page_num + 1}\n\n{text.strip()}")
                doc.close()
                if md_parts:
                    cleaned_md = _clean_pdf_markdown("\n\n".join(md_parts))
                    if cleaned_md:
                        process_logger.log("PDF to Markdown conversion complete", "success")
                        return cleaned_md
            except Exception as e:
                process_logger.log(f"PyMuPDF failed: {e}", "error")

        process_logger.log("No PDF conversion library available (need pymupdf4llm or PyMuPDF)", "error")
        return None
    finally:
        if os.path.exists(pdf_path):
            os.unlink(pdf_path)


def process_arxiv(
    arxiv_id: str,
    process_logger: ProcessLogger,
    output_format: str = "markdown",
    meta: Optional[Dict[str, object]] = None,
) -> Dict[str, object]:
    process_logger.log(f"Processing arXiv:{arxiv_id} ({output_format})")

    with tempfile.TemporaryDirectory() as tmpdir:
        src_url = f"https://arxiv.org/src/{arxiv_id}"
        archive_path = os.path.join(tmpdir, "source.tar.gz")

        if download_file(src_url, archive_path, process_logger):
            if extract_archive(archive_path, tmpdir, process_logger):
                main_tex = find_main_tex_file(tmpdir, process_logger)
                if main_tex:
                    process_logger.log("Resolving \\input and \\include commands")
                    full_tex = _preprocess_tex(resolve_inputs(main_tex, process_logger))
                    bib_files = _collect_bibliography_files(tmpdir, full_tex)
                    if bib_files:
                        process_logger.log(
                            f"Found bibliography file(s): {', '.join(sorted(bib_files))} (resolving citations)"
                        )
                    if full_tex.strip():
                        if output_format == "org":
                            org_text = convert_tex_to_org(full_tex, process_logger, arxiv_id, meta, bib_files)
                            if org_text and len(org_text.strip()) >= 200:
                                preview_md = convert_tex_to_markdown(full_tex, process_logger, bib_files, arxiv_id, meta)
                                return {
                                    "output": org_text,
                                    "preview_markdown": preview_md,
                                    "used_tex": True,
                                    "raw_tex": full_tex,
                                    "bib_files": bib_files,
                                    "raw_pdf_md": None,
                                }
                        else:
                            markdown = convert_tex_to_markdown(full_tex, process_logger, bib_files, arxiv_id, meta)
                            if markdown and len(markdown.strip()) >= 200:
                                return {
                                    "output": markdown,
                                    "preview_markdown": markdown,
                                    "used_tex": True,
                                    "raw_tex": full_tex,
                                    "bib_files": bib_files,
                                    "raw_pdf_md": None,
                                }
                        process_logger.log("TeX conversion produced empty/insufficient output", "warning")

    process_logger.log("TeX source unavailable or conversion failed — trying PDF fallback", "warning")
    pdf_md = convert_pdf_to_markdown(arxiv_id, process_logger)
    if pdf_md:
        # raw_pdf_md stays headerless (Org conversion adds its own header);
        # Markdown output/preview get the arXiv metadata header prepended.
        md_with_header = _build_markdown_header(arxiv_id, meta) + pdf_md
        if output_format == "org":
            org_text = convert_markdown_to_org(pdf_md, process_logger, arxiv_id, meta)
            return {
                "output": org_text,
                "preview_markdown": md_with_header,
                "used_tex": False,
                "raw_tex": None,
                "raw_pdf_md": pdf_md,
            }
        return {
            "output": md_with_header,
            "preview_markdown": md_with_header,
            "used_tex": False,
            "raw_tex": None,
            "raw_pdf_md": pdf_md,
        }

    return {
        "output": None,
        "preview_markdown": None,
        "used_tex": False,
        "raw_tex": None,
        "raw_pdf_md": None,
    }


def compute_markdown_stats(markdown: str) -> Dict[str, str]:
    words = len(markdown.split())
    tokens = max(1, round(len(markdown) / 4))
    size_bytes = len(markdown.encode('utf-8'))
    if size_bytes >= 1024 * 1024:
        size_label = f"{size_bytes / (1024 * 1024):.1f} MB"
    elif size_bytes >= 1024:
        size_label = f"{size_bytes / 1024:.1f} KB"
    else:
        size_label = f"{size_bytes} B"
    return {
        "words": f"{words:,}",
        "tokens": f"~{tokens:,}",
        "size": size_label,
    }


_DEFAULT_GITHUB_REPO = "jishnurajendran/arxiv2md"
_APP_BASE_URL = "https://arxiv2md-0007.streamlit.app"


def _get_github_config() -> Tuple[Optional[str], str]:
    """Read optional GITHUB_TOKEN and GITHUB_REPO from Streamlit secrets or env."""
    token: Optional[str] = None
    repo = _DEFAULT_GITHUB_REPO
    try:
        token_val = st.secrets.get("GITHUB_TOKEN")
        if token_val:
            token = str(token_val).strip()
        repo_val = st.secrets.get("GITHUB_REPO")
        if repo_val:
            repo = str(repo_val).strip()
    except Exception:
        pass
    if not token:
        env_tok = os.environ.get("GITHUB_TOKEN", "").strip()
        token = env_tok or None
    env_repo = os.environ.get("GITHUB_REPO", "").strip()
    if env_repo:
        repo = env_repo
    return token, repo


@st.cache_resource
def _get_reported_cache() -> set:
    """In-memory deduplication cache across runs in this server process."""
    return set()


def _strip_fenced_code(text: str) -> str:
    return re.sub(r'```[\s\S]*?```', '', text)


def audit_conversion_output(
    arxiv_id: str,
    output_format: str,
    used_tex: bool,
    output_text: Optional[str],
    preview_markdown: Optional[str],
    process_logger: ProcessLogger,
) -> List[Dict[str, str]]:
    """Run fast heuristic checks to catch silent LaTeX, table, or HTML rendering issues."""
    findings: List[Dict[str, str]] = []

    if not output_text or not output_text.strip():
        tail = "\n".join(f"[{lvl.upper()}] {msg}" for lvl, msg, _ in process_logger.entries[-5:])
        findings.append({
            "code": "conversion_failed",
            "summary": "Conversion returned empty output.",
            "snippet": tail[:200],
        })
        return findings

    if not used_tex:
        warn_lines = [
            f"[{lvl.upper()}] {msg}"
            for lvl, msg, _ in process_logger.entries
            if lvl in ("warning", "error")
        ]
        findings.append({
            "code": "pdf_fallback",
            "summary": "TeX source conversion fell back to PDF extraction.",
            "snippet": "\n".join(warn_lines[-3:])[:200],
        })

    prev = preview_markdown or ""
    prev_no_code = _strip_fenced_code(prev)

    # 1. KaTeX-unsupported macros or bare & inside display math
    katex_bad_re = re.compile(
        r'\\(?:mbox(?=\s*\{)|ket\*?(?=\s*\{)|bra\*?(?=\s*\{)|braket\b|nonumber\b|notag\b|begin\{(?:eqnarray|split)\b|footnotesize\b|scriptsize\b|intertext\b|hdashline\b)'
    )
    math_issues: List[str] = []
    for m in re.finditer(r'\$\$(.*?)\$\$|(?<!\$)\$(?!\$)([^$\n]+?)(?<!\$)\$(?!\$)', prev_no_code, re.DOTALL):
        body = m.group(1) if m.group(1) is not None else m.group(2)
        if katex_bad_re.search(body):
            math_issues.append(body.strip()[:160])
            break
        if m.group(1) is not None and '&' in body and r'\begin{' not in body:
            math_issues.append(body.strip()[:160])
            break
    if math_issues:
        findings.append({
            "code": "katex_unsupported_macro",
            "summary": "Preview math contains KaTeX-unsupported commands or bare alignment.",
            "snippet": math_issues[0][:200],
        })

    # 2. Unbalanced standalone $$ lines
    standalone_dd = re.findall(r'^\$\$\s*$', prev_no_code, re.M)
    if len(standalone_dd) % 2 != 0:
        findings.append({
            "code": "unbalanced_display_math",
            "summary": f"Odd count ({len(standalone_dd)}) of standalone $$ display-math fences.",
            "snippet": "",
        })

    # 3. Unparsed raw LaTeX table text outside code & display math
    prev_no_math = re.sub(r'\$\$.*?\$\$', '', prev_no_code, flags=re.DOTALL)
    for ln in prev_no_math.splitlines():
        stripped = ln.strip()
        if not stripped or stripped.startswith('|'):
            continue
        has_colspec = bool(re.search(r'\b[lcr]{2,}\|[lcr|]{3,}\b', stripped))
        has_tbl_macro = bool(re.search(r'\\(?:multicolumn|multirow|toprule|midrule|bottomrule)\b', stripped))
        has_tex_row = (
            not re.match(r'^[-*+]\s|^\d+\.\s', stripped)
            and len(re.findall(r'(?<!\\)\s&\s', stripped)) >= 2
            and stripped.endswith('\\')
        )
        if has_colspec or has_tbl_macro or has_tex_row:
            findings.append({
                "code": "unparsed_latex_table",
                "summary": "Raw LaTeX tabular syntax leaked into rendered output.",
                "snippet": stripped[:200],
            })
            break

    # 4. Raw HTML leaks
    if re.search(r'`<!--\s*-->`\{=html\}', prev_no_code):
        findings.append({
            "code": "raw_html_leak",
            "summary": "Pandoc raw-HTML spacer (`<!-- -->`{=html}) leaked into Markdown.",
            "snippet": "`<!-- -->`{=html}",
        })
    else:
        prev_no_inline_code = re.sub(r'`[^`\n]+`', '', prev_no_code)
        m_html = re.search(r'(?:<(?:table|math|sup|u)\b[^>]*>|<!--[^>]*-->)', prev_no_inline_code, re.IGNORECASE)
        if m_html:
            idx = max(0, m_html.start() - 30)
            findings.append({
                "code": "raw_html_leak",
                "summary": "Raw HTML tags or comments appeared in rendered Preview text.",
                "snippet": prev_no_inline_code[idx:idx + 180].strip()[:200],
            })

    # 5. Nested display-math delimiters in Org-mode
    if output_format == "org":
        m_org = re.search(r'\\\[\s*\\begin\{(?:equation|align|gather|multline|eqnarray)\*?\}', output_text)
        if m_org:
            findings.append({
                "code": "nested_org_math",
                "summary": "Org output contains invalid \\[\\begin{...}\\] nested math.",
                "snippet": output_text[max(0, m_org.start() - 20):m_org.end() + 100][:200],
            })

    return findings


def build_issue_payload(
    arxiv_id: str,
    output_format: str,
    used_tex: bool,
    findings: List[Dict[str, str]],
    log_entries: List[Tuple[str, str, str]],
    user_note: str = "",
    is_auto: bool = True,
) -> Tuple[str, str, List[str]]:
    """Build GitHub Issue (title, body, labels) for auto or user reports."""
    if is_auto:
        codes = ", ".join(f["code"] for f in findings) if findings else "issue"
        title = f"[auto] arXiv:{arxiv_id} — {codes}"[:120]
        labels = ["auto-report"]
    else:
        clean_note = re.sub(r'\s+', ' ', user_note).strip()
        short_note = (clean_note[:60] + "…") if len(clean_note) > 60 else (clean_note or "Rendering issue")
        title = f"[user] arXiv:{arxiv_id} ({output_format}) — {short_note}"[:120]
        labels = ["user-report"]

    ts_utc = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
    source_label = "TeX source" if used_tex else "PDF fallback"
    app_link = f"{_APP_BASE_URL}/?id={arxiv_id}" + ("&format=org" if output_format == "org" else "")

    lines = [
        f"**Paper:** [`arXiv:{arxiv_id}`](https://arxiv.org/abs/{arxiv_id}) · [Open in app]({app_link})",
        f"**Format:** `{output_format}` · **Source:** `{source_label}` · **Pandoc:** `{_get_pandoc_version_str()}`",
        f"**Reported:** {ts_utc}",
        "",
    ]
    if user_note.strip():
        lines.extend(["### User Note", user_note.strip(), ""])

    if findings:
        lines.append("### Detected Findings")
        for f in findings:
            lines.append(f"- **`{f['code']}`**: {f['summary']}")
            if f.get("snippet"):
                lines.append(f"  ```text\n  {f['snippet'][:200]}\n  ```")
        lines.append("")

    log_tail = log_entries[-25:]
    if log_tail:
        log_body = "\n".join(f"[{ts}] {lvl.upper():7s} {msg}" for lvl, msg, ts in log_tail)
        lines.extend([
            "<details>",
            "<summary>Conversion Log</summary>",
            "",
            "```text",
            log_body,
            "```",
            "</details>",
        ])

    return title, "\n".join(lines), labels


def submit_github_issue(
    token: Optional[str],
    repo: str,
    title: str,
    body: str,
    labels: List[str],
    dedupe_arxiv_id: Optional[str] = None,
) -> Tuple[bool, str]:
    """Create a GitHub issue via REST API; returns (ok, url_or_reason)."""
    if not token:
        return False, "not_configured"

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    base_url = f"https://api.github.com/repos/{repo}/issues"

    try:
        if dedupe_arxiv_id:
            resp = requests.get(
                base_url,
                headers=headers,
                params={"state": "open", "per_page": 50},
                timeout=6,
            )
            if resp.status_code == 200:
                needle = f"arXiv:{dedupe_arxiv_id}"
                for issue in resp.json():
                    ititle = str(issue.get("title", ""))
                    if "[auto]" in ititle and needle in ititle:
                        return True, "already_reported"

        payload: Dict[str, object] = {"title": title, "body": body, "labels": labels}
        post_resp = requests.post(base_url, headers=headers, json=payload, timeout=8)
        if post_resp.status_code == 422:
            # Retry without labels in case repo lacks the label and token can't create labels
            post_resp = requests.post(
                base_url,
                headers=headers,
                json={"title": title, "body": body},
                timeout=8,
            )
        if post_resp.status_code in (200, 201):
            return True, str(post_resp.json().get("html_url", ""))
        logger.warning("GitHub issue creation failed (%s): %s", post_resp.status_code, post_resp.text[:200])
        return False, f"HTTP {post_resp.status_code}"
    except Exception as exc:
        logger.warning("GitHub issue reporting error: %s", exc)
        return False, str(exc)


def auto_report_async(
    arxiv_id: str,
    output_format: str,
    used_tex: bool,
    output_text: Optional[str],
    preview_markdown: Optional[str],
    process_logger: ProcessLogger,
) -> List[Dict[str, str]]:
    """Audit conversion output and asynchronously file a deduplicated GitHub issue if needed."""
    findings = audit_conversion_output(
        arxiv_id=arxiv_id,
        output_format=output_format,
        used_tex=used_tex,
        output_text=output_text,
        preview_markdown=preview_markdown,
        process_logger=process_logger,
    )
    if not findings:
        return []

    token, repo = _get_github_config()
    if not token:
        return findings

    cache = _get_reported_cache()
    cache_key = (arxiv_id, tuple(sorted(f["code"] for f in findings)))
    if cache_key in cache:
        return findings
    cache.add(cache_key)

    log_snapshot = list(process_logger.entries)
    title, body, labels = build_issue_payload(
        arxiv_id=arxiv_id,
        output_format=output_format,
        used_tex=used_tex,
        findings=findings,
        log_entries=log_snapshot,
        is_auto=True,
    )
    threading.Thread(
        target=submit_github_issue,
        args=(token, repo, title, body, labels, arxiv_id),
        daemon=True,
    ).start()
    return findings


def inject_styles(compact_top: bool, output_format: str = "markdown"):
    top_pad = "1.25rem" if compact_top else "3.25rem"
    is_org = output_format == "org"
    accent = "#136157" if is_org else "#B31B1B"
    accent_hover = "#0E4C44" if is_org else "#961515"
    accent_ring = "rgba(19, 97, 87, 0.12)" if is_org else "rgba(179, 27, 27, 0.11)"
    accent_shadow = "rgba(19, 97, 87, 0.22)" if is_org else "rgba(179, 27, 27, 0.22)"
    css = f"""
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&family=Newsreader:ital,opsz,wght@0,6..72,500;0,6..72,600;0,6..72,700;1,6..72,500&display=swap');

:root {{
    --bg: #FAF9F6;
    --surface: #FFFFFF;
    --surface-muted: #F2EFEA;
    --border: #E5E1D8;
    --border-strong: #D6D0C4;
    --text: #1C1917;
    --text-secondary: #57534E;
    --text-muted: #78716C;
    --crimson: #B31B1B;
    --crimson-hover: #961515;
    --crimson-soft: rgba(179, 27, 27, 0.08);
    --teal: #136157;
    --teal-soft: rgba(19, 97, 87, 0.10);
    --accent: {accent};
    --accent-hover: {accent_hover};
    --accent-ring: {accent_ring};
    --accent-shadow: {accent_shadow};
    --green-bg: #ECFDF5;
    --green-text: #065F46;
    --green-border: #A7F3D0;
    --amber-bg: #FFFBEB;
    --amber-text: #92400E;
    --amber-border: #FDE68A;
}}

html, body, [data-testid="stAppViewContainer"] {{
    background-color: var(--bg);
    color: var(--text);
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
}}

/* Hide default Streamlit chrome cleanly without leaving top gaps */
header[data-testid="stHeader"] {{
    height: 0 !important;
    min-height: 0 !important;
    visibility: hidden !important;
}}
#MainMenu, footer, [data-testid="stToolbar"], [data-testid="stDecoration"], .stDeployButton {{
    display: none !important;
}}

/* Collapse zero-height helper and style-only containers so they create no gaps */
div[data-testid="stElementContainer"]:has(> div.stMarkdown style) {{
    display: none !important;
}}
div[data-testid="stElementContainer"]:has(iframe[height="0"]),
.st-key-autofocus_helper {{
    position: fixed !important;
    width: 0 !important;
    height: 0 !important;
    overflow: hidden !important;
    opacity: 0 !important;
    pointer-events: none !important;
}}

/* Centered editorial container */
.stMainBlockContainer {{
    max-width: 860px !important;
    padding: {top_pad} 1.5rem 4rem !important;
}}

/* Landing hero */
.hero-wrap {{
    text-align: center;
    margin-bottom: 1.5rem;
}}
.st-key-landing_brand_home_btn {{
    width: 100% !important;
    display: flex !important;
    justify-content: center !important;
    margin-bottom: 0 !important;
}}
.st-key-landing_brand_home_btn .stButton {{
    width: auto !important;
    margin: 0 auto !important;
}}
.st-key-landing_brand_home_btn button[data-testid="stBaseButton-secondary"] {{
    background: var(--surface) !important;
    border: 1px solid var(--border) !important;
    border-radius: 999px !important;
    padding: 5px 12px 5px 6px !important;
    min-height: auto !important;
    height: auto !important;
    color: var(--text-secondary) !important;
    box-shadow: 0 1px 3px rgba(28, 25, 23, 0.04) !important;
    cursor: pointer !important;
}}
.st-key-landing_brand_home_btn button[data-testid="stBaseButton-secondary"]:hover {{
    border-color: var(--accent) !important;
    color: var(--accent) !important;
    background: var(--surface) !important;
}}
.st-key-landing_brand_home_btn button[data-testid="stBaseButton-secondary"] p {{
    display: inline-flex !important;
    align-items: center !important;
    gap: 8px !important;
    font-size: 0.8125rem !important;
    font-weight: 600 !important;
    margin: 0 !important;
    line-height: 1.3 !important;
}}
.st-key-landing_brand_home_btn button[data-testid="stBaseButton-secondary"] p::before {{
    content: "arXiv";
    background: var(--accent);
    color: #FFFFFF;
    padding: 2px 9px;
    border-radius: 999px;
    font-family: 'Newsreader', Georgia, serif;
    font-weight: 700;
    font-size: 0.85rem;
    letter-spacing: 0.01em;
    transition: background-color 0.25s ease;
}}
.st-key-landing_brand_home_btn button[data-testid="stBaseButton-secondary"]:hover p::before {{
    background: var(--accent-hover);
}}
.hero-title {{
    font-family: 'Newsreader', Georgia, serif;
    font-size: clamp(2rem, 4.4vw, 2.85rem);
    font-weight: 600;
    line-height: 1.12;
    letter-spacing: -0.02em;
    color: var(--text);
    margin: 0 0 0.65rem 0;
}}
.hero-subtitle {{
    font-size: 1.03rem;
    line-height: 1.55;
    color: var(--text-secondary);
    max-width: 560px;
    margin: 0 auto !important;
    text-align: center !important;
}}

/* Compact top bar when results are shown */
.st-key-compact_topbar {{
    margin-bottom: -0.35rem;
}}
.st-key-compact_topbar [data-testid="stHorizontalBlock"] {{
    align-items: center !important;
}}
.st-key-brand_home_btn {{
    width: fit-content !important;
}}
.st-key-brand_home_btn .stButton {{
    width: auto !important;
}}
.st-key-brand_home_btn button[data-testid="stBaseButton-secondary"] {{
    width: auto !important;
    justify-content: flex-start !important;
    background: transparent !important;
    border: none !important;
    box-shadow: none !important;
    padding: 2px 6px 2px 0 !important;
    min-height: auto !important;
    height: auto !important;
    color: var(--text) !important;
    cursor: pointer !important;
}}
.st-key-brand_home_btn button[data-testid="stBaseButton-secondary"]:hover {{
    background: transparent !important;
    border: none !important;
    color: var(--accent) !important;
}}
.st-key-brand_home_btn button[data-testid="stBaseButton-secondary"]:focus-visible {{
    outline: 2px solid var(--accent) !important;
    outline-offset: 2px !important;
    border-radius: 8px !important;
}}
.st-key-brand_home_btn button[data-testid="stBaseButton-secondary"] p {{
    display: inline-flex !important;
    align-items: center !important;
    gap: 8px !important;
    font-family: 'Newsreader', Georgia, serif !important;
    font-size: 1.25rem !important;
    font-weight: 700 !important;
    letter-spacing: -0.01em !important;
    margin: 0 !important;
    line-height: 1.2 !important;
}}
.st-key-brand_home_btn button[data-testid="stBaseButton-secondary"] p::before {{
    content: "arXiv";
    background: var(--accent);
    color: #FFFFFF;
    padding: 2px 9px;
    border-radius: 7px;
    font-size: 0.9rem;
    font-weight: 700;
    transition: background-color 0.25s ease;
}}
.st-key-brand_home_btn button[data-testid="stBaseButton-secondary"]:hover p::before {{
    background: var(--accent-hover);
}}
.compact-tagline-wrap {{
    text-align: right;
}}
.compact-tagline {{
    font-size: 0.82rem;
    color: var(--text-muted);
}}

/* Focal URL Input Card */
.st-key-url_card {{
    background: var(--surface) !important;
    border: 1.5px solid var(--border-strong) !important;
    border-radius: 16px !important;
    padding: 1.25rem 1.35rem 1.15rem !important;
    box-shadow: 0 12px 32px rgba(28, 25, 23, 0.06), 0 2px 6px rgba(28, 25, 23, 0.04) !important;
    transition: border-color 0.16s ease, box-shadow 0.16s ease !important;
}}
.st-key-url_card:focus-within {{
    border-color: var(--accent) !important;
    box-shadow: 0 0 0 4px var(--accent-ring), 0 12px 32px rgba(28, 25, 23, 0.07) !important;
}}
.st-key-url_card [data-testid="stForm"] {{
    border: none !important;
    padding: 0 !important;
}}
.st-key-url_card [data-testid="InputInstructions"] {{
    display: none !important;
}}
.st-key-url_card [data-testid="stTextInput"] > div > div {{
    background-color: var(--bg) !important;
    border: 1px solid var(--border) !important;
    border-radius: 10px !important;
    min-height: 50px !important;
    transition: background-color 0.15s ease, border-color 0.15s ease !important;
}}
.st-key-url_card [data-testid="stTextInput"] > div > div:focus-within {{
    background-color: var(--surface) !important;
    border-color: var(--accent) !important;
}}
.st-key-url_card [data-testid="stTextInput"] input {{
    font-family: 'Inter', sans-serif !important;
    font-size: 1rem !important;
    color: var(--text) !important;
    height: 48px !important;
    padding: 0 14px !important;
}}
.st-key-url_card [data-testid="stTextInput"] input::placeholder {{
    color: #8A847C !important;
}}

/* Primary Convert & Download buttons */
.st-key-url_card button[kind="primaryFormSubmit"],
.st-key-url_card button[kind="primary"],
.st-key-result_header button[kind="primary"],
button[data-testid="stBaseButton-primaryFormSubmit"],
button[data-testid="stBaseButton-primary"] {{
    background-color: var(--accent) !important;
    border-color: var(--accent) !important;
    color: #FFFFFF !important;
    font-weight: 600 !important;
    border-radius: 10px !important;
    transition: background-color 0.18s ease, transform 0.1s ease, box-shadow 0.18s ease !important;
    box-shadow: 0 2px 6px var(--accent-shadow) !important;
}}
.st-key-url_card button[data-testid="stBaseButton-primaryFormSubmit"] {{
    min-height: 50px !important;
    font-size: 0.98rem !important;
}}
button[data-testid="stBaseButton-primaryFormSubmit"]:hover,
button[data-testid="stBaseButton-primary"]:hover {{
    background-color: var(--accent-hover) !important;
    border-color: var(--accent-hover) !important;
    color: #FFFFFF !important;
}}
button[data-testid="stBaseButton-primaryFormSubmit"]:active,
button[data-testid="stBaseButton-primary"]:active {{
    transform: translateY(1px);
}}

.url-hint {{
    display: block;
    font-size: 0.8rem;
    line-height: 1.5;
    color: var(--text-muted);
    margin: 0.55rem 0 0 0.15rem;
}}
.url-hint code {{
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.76rem;
    background: var(--surface-muted);
    color: var(--text-secondary);
    padding: 1px 6px;
    border-radius: 5px;
}}

/* Example chips row */
.examples-caption {{
    text-align: center;
    font-size: 0.8rem;
    font-weight: 500;
    color: var(--text-muted);
    margin: 0.85rem 0 0.25rem 0;
}}
.st-key-examples_row button[data-testid="stBaseButton-secondary"] {{
    background: var(--surface) !important;
    border: 1px solid var(--border) !important;
    border-radius: 999px !important;
    color: var(--text-secondary) !important;
    font-size: 0.82rem !important;
    font-weight: 500 !important;
    padding: 0.38rem 0.85rem !important;
    min-height: 36px !important;
    box-shadow: 0 1px 2px rgba(28, 25, 23, 0.03) !important;
}}
.st-key-examples_row button[data-testid="stBaseButton-secondary"]:hover {{
    border-color: var(--crimson) !important;
    color: var(--crimson) !important;
    background: #FFF9F9 !important;
}}

/* Subtle 3-column feature strip on landing */
.features-grid {{
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 14px;
    margin-top: 2rem;
}}
.feature-item {{
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 1rem 1.05rem;
}}
.feature-title {{
    font-size: 0.88rem;
    font-weight: 600;
    color: var(--text);
    margin: 0 0 0.25rem 0;
}}
.feature-desc {{
    font-size: 0.81rem;
    line-height: 1.48;
    color: var(--text-secondary);
    margin: 0;
}}

/* Result Header Card */
.st-key-result_header {{
    background: var(--surface) !important;
    border: 1px solid var(--border) !important;
    border-radius: 14px !important;
    padding: 1.25rem 1.4rem !important;
    box-shadow: 0 2px 10px rgba(28, 25, 23, 0.04) !important;
}}
.paper-title {{
    font-family: 'Newsreader', Georgia, serif;
    font-size: 1.45rem;
    font-weight: 600;
    line-height: 1.25;
    color: var(--text);
    margin: 0 0 0.35rem 0;
}}
.paper-authors {{
    font-size: 0.875rem;
    color: var(--text-secondary);
    margin: 0 0 0.75rem 0;
    line-height: 1.45;
}}
.meta-pills {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    margin-bottom: 0.25rem;
}}
.pill {{
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 0.78rem;
    font-weight: 500;
    border: 1px solid var(--border);
    background: var(--surface-muted);
    color: var(--text-secondary);
}}
.pill.tex {{
    background: var(--green-bg);
    color: var(--green-text);
    border-color: var(--green-border);
}}
.pill.pdf {{
    background: var(--amber-bg);
    color: var(--amber-text);
    border-color: var(--amber-border);
}}
.pill.fmt-md {{
    background: var(--crimson-soft);
    color: var(--crimson);
    border-color: rgba(179, 27, 27, 0.22);
    font-weight: 600;
}}
.pill.fmt-org {{
    background: var(--teal-soft);
    color: var(--teal);
    border-color: rgba(19, 97, 87, 0.24);
    font-weight: 600;
}}
.preview-org-note {{
    font-size: 0.82rem;
    color: var(--text-secondary);
    background: var(--bg);
    border: 1px solid var(--border);
    border-left: 3px solid var(--teal);
    border-radius: 8px;
    padding: 0.55rem 0.85rem;
    margin-bottom: 1.15rem;
}}
.pill-link {{
    text-decoration: none !important;
    color: var(--crimson) !important;
    background: var(--crimson-soft);
    border-color: rgba(179, 27, 27, 0.22);
    font-family: 'JetBrains Mono', monospace;
}}
.pill-link:hover {{
    background: rgba(179, 27, 27, 0.14);
}}

/* Secondary buttons & Report issue popover in result header */
.st-key-result_header button[data-testid="stBaseButton-secondary"],
.st-key-result_header [data-testid="stPopover"] > button {{
    background: var(--surface) !important;
    border: 1px solid var(--border-strong) !important;
    color: var(--text) !important;
    border-radius: 10px !important;
    font-weight: 500 !important;
    min-height: 40px !important;
}}
.st-key-result_header button[data-testid="stBaseButton-secondary"]:hover,
.st-key-result_header [data-testid="stPopover"] > button:hover {{
    border-color: var(--text-secondary) !important;
    background: var(--surface-muted) !important;
}}
.st-key-result_header button[data-testid="stBaseButton-primary"] {{
    min-height: 40px !important;
}}

/* Tabs styling */
[data-testid="stTabs"] [role="tablist"] {{
    gap: 1.25rem;
    border-bottom: 1px solid var(--border);
}}
[data-testid="stTabs"] button[role="tab"] {{
    font-family: 'Inter', sans-serif !important;
    font-size: 0.92rem !important;
    font-weight: 500 !important;
    color: var(--text-secondary) !important;
    padding: 0.6rem 0.2rem !important;
}}
[data-testid="stTabs"] button[role="tab"][aria-selected="true"] {{
    color: var(--accent) !important;
    font-weight: 600 !important;
}}

/* Preview Document Sheet */
.st-key-preview_card {{
    background: var(--surface) !important;
    border: 1px solid var(--border) !important;
    border-radius: 14px !important;
    padding: 2rem 2.25rem !important;
    box-shadow: 0 2px 12px rgba(28, 25, 23, 0.03) !important;
}}
.st-key-preview_card h1,
.st-key-preview_card h2,
.st-key-preview_card h3 {{
    font-family: 'Newsreader', Georgia, serif !important;
    color: var(--text) !important;
    letter-spacing: -0.01em;
}}
.st-key-preview_card h1 {{
    font-size: 1.75rem !important;
    border-bottom: 1px solid var(--border);
    padding-bottom: 0.35rem;
}}
.st-key-preview_card h2 {{
    font-size: 1.35rem !important;
    margin-top: 1.6rem !important;
}}
.st-key-preview_card p,
.st-key-preview_card li {{
    font-size: 0.98rem !important;
    line-height: 1.72 !important;
    color: #292524 !important;
}}
.st-key-preview_card blockquote {{
    border-left: 3px solid var(--crimson) !important;
    background: var(--bg);
    padding: 0.6rem 1rem !important;
    color: var(--text-secondary) !important;
    border-radius: 0 8px 8px 0;
}}
.st-key-preview_card table {{
    display: block !important;
    width: 100% !important;
    overflow-x: auto !important;
    border-collapse: collapse !important;
    margin: 1.25rem 0 !important;
    font-size: 0.875rem !important;
}}
.st-key-preview_card th {{
    background: var(--surface-muted) !important;
    color: var(--text) !important;
    font-weight: 600 !important;
    white-space: nowrap !important;
    padding: 0.55rem 0.75rem !important;
    border-bottom: 1.5px solid var(--border-strong) !important;
}}
.st-key-preview_card td {{
    padding: 0.5rem 0.75rem !important;
    border-bottom: 1px solid var(--border) !important;
    vertical-align: middle !important;
}}
.st-key-preview_card tbody tr:nth-child(even) {{
    background: rgba(242, 239, 234, 0.35);
}}
.st-key-preview_card .katex-display {{
    overflow-x: auto !important;
    overflow-y: hidden !important;
    padding: 0.25rem 0 !important;
}}

/* Conversion log panel */
.logs-box {{
    background: #1C1917;
    color: #E7E5E4;
    border-radius: 12px;
    padding: 1rem 1.15rem;
    font-family: 'JetBrains Mono', monospace;
    font-size: 0.8rem;
    line-height: 1.65;
    max-height: 440px;
    overflow-y: auto;
    border: 1px solid #292524;
}}
.log-entry {{
    display: flex;
    gap: 10px;
    padding: 3px 0;
    border-bottom: 1px solid rgba(255, 255, 255, 0.05);
}}
.log-entry:last-child {{
    border-bottom: none;
}}
.log-ts {{
    color: #A8A29E;
    flex-shrink: 0;
}}
.log-lvl {{
    font-weight: 600;
    width: 62px;
    flex-shrink: 0;
}}
.log-entry.info .log-lvl {{ color: #60A5FA; }}
.log-entry.success .log-lvl {{ color: #34D399; }}
.log-entry.warning .log-lvl {{ color: #FBBF24; }}
.log-entry.error .log-lvl {{ color: #F87171; }}
.log-msg {{
    color: #F5F5F4;
    word-break: break-word;
}}

@media (max-width: 640px) {{
    .stMainBlockContainer {{
        padding: 1.25rem 0.9rem 3rem !important;
    }}
    .features-grid {{
        grid-template-columns: 1fr;
    }}
    .st-key-preview_card {{
        padding: 1.25rem 1.1rem !important;
    }}
}}
.app-footer {{
    margin-top: 2.5rem;
    padding-top: 1rem;
    border-top: 1px solid var(--border);
    text-align: center;
    font-size: 0.78rem;
    color: var(--text-muted);
}}
.app-footer a {{
    color: var(--text-secondary);
    text-decoration: none;
}}
.app-footer a:hover {{
    color: var(--accent);
    text-decoration: underline;
}}
</style>
"""
    st.markdown(css, unsafe_allow_html=True)


_VISCOUS_TOGGLE_HTML = """
<div class="vf-wrap" data-state="markdown">
  <svg class="vf-svg-defs" width="0" height="0" aria-hidden="true" focusable="false">
    <defs>
      <filter id="vf-gooey" x="-30%" y="-40%" width="160%" height="180%">
        <feGaussianBlur in="SourceGraphic" stdDeviation="4.5" result="blur" />
        <feColorMatrix in="blur" mode="matrix"
          values="1 0 0 0 0  0 1 0 0 0  0 0 1 0 0  0 0 0 21 -9" result="goo" />
        <feComposite in="SourceGraphic" in2="goo" operator="atop" />
      </filter>
    </defs>
  </svg>
  <button type="button" class="vf-label vf-label-md" data-target="markdown">Markdown</button>
  <button type="button" role="switch" class="vf-switch" aria-checked="false" aria-label="Toggle between Markdown and Org-mode output">
    <span class="vf-track">
      <span class="vf-meniscus"></span>
    </span>
    <span class="vf-goo-stage" aria-hidden="true">
      <span class="vf-blob vf-blob-main"></span>
      <span class="vf-blob vf-blob-trail-1"></span>
      <span class="vf-blob vf-blob-trail-2"></span>
    </span>
    <span class="vf-gloss" aria-hidden="true"></span>
  </button>
  <button type="button" class="vf-label vf-label-org" data-target="org">Org-mode</button>
</div>
"""

_VISCOUS_TOGGLE_CSS = """
.vf-wrap {
    display: inline-flex;
    align-items: center;
    justify-content: flex-end;
    gap: 10px;
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
    user-select: none;
    padding: 2px 0;
    width: 100%;
}
.vf-svg-defs {
    position: absolute;
    width: 0;
    height: 0;
    overflow: hidden;
    pointer-events: none;
}
.vf-label {
    background: none;
    border: none;
    padding: 4px 6px;
    margin: 0;
    font-family: inherit;
    font-size: 0.84rem;
    font-weight: 500;
    color: #78716C;
    cursor: pointer;
    border-radius: 6px;
    transition: color 0.25s ease, transform 0.2s ease;
    line-height: 1.2;
}
.vf-label:hover {
    color: #1C1917;
}
.vf-wrap[data-state="markdown"] .vf-label-md {
    color: #B31B1B;
    font-weight: 600;
}
.vf-wrap[data-state="org"] .vf-label-org {
    color: #136157;
    font-weight: 600;
}
.vf-switch {
    position: relative;
    width: 68px;
    height: 32px;
    padding: 0;
    margin: 0;
    border: none;
    background: transparent;
    cursor: pointer;
    flex-shrink: 0;
    outline: none;
    border-radius: 999px;
}
.vf-switch:focus-visible {
    box-shadow: 0 0 0 3px rgba(179, 27, 27, 0.22);
}
.vf-wrap[data-state="org"] .vf-switch:focus-visible {
    box-shadow: 0 0 0 3px rgba(19, 97, 87, 0.24);
}
.vf-track {
    position: absolute;
    inset: 0;
    border-radius: 999px;
    background: #EFECE6;
    border: 1.5px solid #D6D0C4;
    box-shadow: inset 0 2px 5px rgba(28, 25, 23, 0.10);
    overflow: hidden;
    transition: border-color 0.35s ease, background-color 0.35s ease;
}
.vf-wrap[data-state="markdown"] .vf-track {
    border-color: rgba(179, 27, 27, 0.28);
}
.vf-wrap[data-state="org"] .vf-track {
    border-color: rgba(19, 97, 87, 0.32);
    background: #E8F1EF;
}
.vf-meniscus {
    position: absolute;
    inset: 0;
    background: radial-gradient(circle at 22% 50%, rgba(179, 27, 27, 0.14), transparent 62%);
    opacity: 0.9;
    transition: transform 0.55s cubic-bezier(0.22, 1, 0.36, 1), background 0.4s ease;
}
.vf-wrap[data-state="org"] .vf-meniscus {
    background: radial-gradient(circle at 78% 50%, rgba(19, 97, 87, 0.18), transparent 62%);
}
.vf-goo-stage {
    position: absolute;
    inset: 0;
    filter: url(#vf-gooey);
    pointer-events: none;
    overflow: visible;
}
.vf-blob {
    position: absolute;
    border-radius: 999px;
    background: #B31B1B;
    will-change: transform, background-color;
}
.vf-wrap[data-state="org"] .vf-blob {
    background: #136157;
}
.vf-blob-main {
    width: 24px;
    height: 24px;
    top: 4px;
    left: 4px;
    transform: translateX(0px);
    transition:
        transform 0.52s cubic-bezier(0.34, 1.48, 0.64, 1),
        background-color 0.42s ease;
}
.vf-blob-trail-1 {
    width: 17px;
    height: 17px;
    top: 7.5px;
    left: 7.5px;
    transform: translateX(0px);
    transition:
        transform 0.62s cubic-bezier(0.22, 1, 0.36, 1) 0.05s,
        background-color 0.42s ease;
}
.vf-blob-trail-2 {
    width: 11px;
    height: 11px;
    top: 10.5px;
    left: 10.5px;
    transform: translateX(0px);
    transition:
        transform 0.68s cubic-bezier(0.22, 1, 0.36, 1) 0.105s,
        background-color 0.42s ease;
}
.vf-wrap[data-state="org"] .vf-blob-main,
.vf-wrap[data-state="org"] .vf-blob-trail-1,
.vf-wrap[data-state="org"] .vf-blob-trail-2 {
    transform: translateX(36px);
}
.vf-switch.vf-flowing .vf-blob-main {
    animation: vfStretch 0.54s cubic-bezier(0.34, 1.35, 0.64, 1);
}
@keyframes vfStretch {
    0% { scale: 1 1; }
    35% { scale: 1.36 0.82; }
    72% { scale: 0.92 1.08; }
    100% { scale: 1 1; }
}
.vf-gloss {
    position: absolute;
    top: 8px;
    left: 10px;
    width: 9px;
    height: 5px;
    border-radius: 999px;
    background: rgba(255, 255, 255, 0.52);
    transform: translateX(0px) rotate(-14deg);
    pointer-events: none;
    transition: transform 0.52s cubic-bezier(0.34, 1.48, 0.64, 1);
}
.vf-wrap[data-state="org"] .vf-gloss {
    transform: translateX(36px) rotate(-14deg);
}
@media (max-width: 640px) {
    .vf-wrap {
        justify-content: flex-start;
        margin-top: 4px;
    }
}
@media (prefers-reduced-motion: reduce) {
    .vf-blob-main, .vf-blob-trail-1, .vf-blob-trail-2, .vf-gloss, .vf-track, .vf-meniscus {
        transition-duration: 0.01ms !important;
        transition-delay: 0ms !important;
    }
    .vf-switch.vf-flowing .vf-blob-main {
        animation: none !important;
    }
}
"""

_VISCOUS_TOGGLE_JS = """
export default function(component) {
    const { data, setTriggerValue, parentElement } = component;
    const root = parentElement.querySelector('.vf-wrap');
    if (!root) return;

    const btn = root.querySelector('.vf-switch');
    const lblMd = root.querySelector('.vf-label-md');
    const lblOrg = root.querySelector('.vf-label-org');

    const incomingFmt = (data && data.format === 'org') ? 'org' : 'markdown';
    if (!root._vfPending) {
        root.dataset.state = incomingFmt;
        btn.setAttribute('aria-checked', String(incomingFmt === 'org'));
    }

    if (!root._vfBound) {
        root._vfBound = true;
        let flowTimer = null;
        let commitTimer = null;

        const applyFormat = (nextFmt) => {
            const current = root.dataset.state === 'org' ? 'org' : 'markdown';
            if (nextFmt === current) return;

            root._vfPending = true;
            root.dataset.state = nextFmt;
            btn.setAttribute('aria-checked', String(nextFmt === 'org'));

            btn.classList.remove('vf-flowing');
            void btn.offsetWidth;
            btn.classList.add('vf-flowing');

            if (flowTimer) clearTimeout(flowTimer);
            flowTimer = setTimeout(() => {
                btn.classList.remove('vf-flowing');
            }, 580);

            if (commitTimer) clearTimeout(commitTimer);
            commitTimer = setTimeout(() => {
                root._vfPending = false;
                setTriggerValue('format', nextFmt);
            }, 240);
        };

        btn.onclick = () => {
            const cur = root.dataset.state === 'org' ? 'org' : 'markdown';
            applyFormat(cur === 'org' ? 'markdown' : 'org');
        };
        lblMd.onclick = () => applyFormat('markdown');
        lblOrg.onclick = () => applyFormat('org');
    }
}
"""

_VISCOUS_TOGGLE = (
    st.components.v2.component(
        "viscous_format_toggle",
        html=_VISCOUS_TOGGLE_HTML,
        css=_VISCOUS_TOGGLE_CSS,
        js=_VISCOUS_TOGGLE_JS,
        isolate_styles=False,
    )
    if hasattr(st.components, "v2")
    else None
)


def render_format_toggle():
    """Render the viscous fluid Markdown <-> Org-mode toggle and handle switches."""
    current_fmt = st.session_state.output_format
    if _VISCOUS_TOGGLE is not None:
        result = _VISCOUS_TOGGLE(
            key="format_toggle",
            data={"format": current_fmt},
            on_format_change=lambda: None,
        )
        selected = getattr(result, "format", None)
        if selected in ("markdown", "org") and selected != current_fmt:
            _switch_output_format(selected)
    else:
        use_org = st.toggle("Org-mode output", value=(current_fmt == "org"), key="format_toggle_fallback")
        target = "org" if use_org else "markdown"
        if target != current_fmt:
            _switch_output_format(target)


def render_copy_button(text: str, label: str = "Copy Markdown"):
    """Render a self-contained, theme-matched Copy button."""
    payload = json.dumps(text).replace("</", "<\\/")
    safe_label = html.escape(label)
    js_label = json.dumps(label)
    html_snippet = f"""
<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8" />
<style>
  html, body {{
    margin: 0;
    padding: 0;
    background: transparent;
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
  }}
  #copy-btn {{
    width: 100%;
    height: 40px;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 7px;
    background: #FFFFFF;
    color: #1C1917;
    border: 1px solid #D6D0C4;
    border-radius: 10px;
    font-family: inherit;
    font-size: 14px;
    font-weight: 500;
    cursor: pointer;
    box-sizing: border-box;
    transition: background-color 0.15s ease, border-color 0.15s ease, color 0.15s ease;
  }}
  #copy-btn:hover {{
    background: #F2EFEA;
    border-color: #78716C;
  }}
  #copy-btn.copied {{
    background: #ECFDF5;
    border-color: #A7F3D0;
    color: #065F46;
  }}
</style>
</head>
<body>
  <button id="copy-btn" type="button" onclick="copyText()">
    <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
      <rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect>
      <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path>
    </svg>
    <span id="copy-label">{safe_label}</span>
  </button>
  <script>
    const COPY_TEXT = {payload};
    const DEFAULT_LABEL = {js_label};
    async function copyText() {{
      const btn = document.getElementById('copy-btn');
      const lbl = document.getElementById('copy-label');
      let ok = false;
      try {{
        if (navigator.clipboard && window.isSecureContext) {{
          await navigator.clipboard.writeText(COPY_TEXT);
          ok = true;
        }}
      }} catch (e) {{}}
      if (!ok) {{
        const ta = document.createElement('textarea');
        ta.value = COPY_TEXT;
        ta.style.position = 'fixed';
        ta.style.opacity = '0';
        document.body.appendChild(ta);
        ta.select();
        try {{ ok = document.execCommand('copy'); }} catch (e) {{}}
        document.body.removeChild(ta);
      }}
      if (ok) {{
        btn.classList.add('copied');
        lbl.textContent = '✓ Copied!';
        setTimeout(() => {{
          btn.classList.remove('copied');
          lbl.textContent = DEFAULT_LABEL;
        }}, 2000);
      }}
    }}
  </script>
</body>
</html>
"""
    if hasattr(st, "iframe"):
        st.iframe(html_snippet, height=42)
    else:
        import streamlit.components.v1 as components
        components.html(html_snippet, height=42)


def inject_autofocus():
    """Focus the main arXiv URL input box on initial load."""
    focus_script = """
        <script>
        (function() {
            function focusInput() {
                try {
                    const doc = window.parent ? window.parent.document : document;
                    const input = doc.querySelector('input[aria-label="arXiv URL or paper ID"]');
                    if (input && doc.activeElement !== input && !input.value) {
                        input.focus();
                    }
                } catch (e) {}
            }
            setTimeout(focusInput, 120);
        })();
        </script>
        """
    with st.container(key="autofocus_helper"):
        if hasattr(st, "iframe"):
            st.iframe(focus_script, height=1)
        else:
            import streamlit.components.v1 as components
            components.html(focus_script, height=0)


def _init_state():
    defaults = {
        "result_output": None,
        "preview_markdown": None,
        "used_fallback": False,
        "output_format": "markdown",
        "format_cache": {},
        "cached_source": None,
        "process_logger": ProcessLogger(),
        "arxiv_id": "",
        "paper_meta": None,
        "error_message": None,
        "trigger_convert": False,
        "pending_input": None,
        "query_bootstrapped": False,
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v

    # Support deep-linking via ?id=1706.03762&format=org
    if not st.session_state.query_bootstrapped:
        st.session_state.query_bootstrapped = True
        qp_fmt = str(st.query_params.get("format", "")).lower()
        if qp_fmt == "org":
            st.session_state.output_format = "org"
        qp_id = st.query_params.get("id")
        if qp_id and st.session_state.result_output is None and not st.session_state.trigger_convert:
            parsed = extract_arxiv_id(str(qp_id))
            if parsed:
                st.session_state.pending_input = parsed
                st.session_state.arxiv_id = parsed
                st.session_state.trigger_convert = True


def _sync_format_query_param(fmt: str):
    if fmt == "org":
        st.query_params["format"] = "org"
    elif "format" in st.query_params:
        del st.query_params["format"]


def _switch_output_format(new_format: str):
    st.session_state.output_format = new_format
    _sync_format_query_param(new_format)

    arxiv_id = st.session_state.arxiv_id
    if st.session_state.result_output is not None and arxiv_id:
        cache_key = (arxiv_id, new_format)
        cached = st.session_state.format_cache.get(cache_key)
        if cached:
            st.session_state.result_output = cached["output"]
            st.session_state.preview_markdown = cached["preview_markdown"]
            st.session_state.used_fallback = cached["used_fallback"]
            st.rerun()

        src = st.session_state.cached_source or {}
        if src.get("arxiv_id") == arxiv_id:
            proc_logger = st.session_state.process_logger
            meta = st.session_state.paper_meta
            converted = None
            preview_md = st.session_state.preview_markdown
            used_fallback = st.session_state.used_fallback

            if src.get("raw_tex"):
                if new_format == "org":
                    converted = convert_tex_to_org(src["raw_tex"], proc_logger, arxiv_id, meta, src.get("bib_files"))
                    if not preview_md:
                        preview_md = convert_tex_to_markdown(src["raw_tex"], proc_logger, src.get("bib_files"), arxiv_id, meta)
                else:
                    converted = convert_tex_to_markdown(src["raw_tex"], proc_logger, src.get("bib_files"), arxiv_id, meta)
                    preview_md = converted
                used_fallback = False
            elif src.get("raw_pdf_md"):
                if new_format == "org":
                    converted = convert_markdown_to_org(src["raw_pdf_md"], proc_logger, arxiv_id, meta)
                    preview_md = _build_markdown_header(arxiv_id, meta) + src["raw_pdf_md"]
                else:
                    converted = _build_markdown_header(arxiv_id, meta) + src["raw_pdf_md"]
                    preview_md = converted
                used_fallback = True

            if converted:
                st.session_state.result_output = converted
                st.session_state.preview_markdown = preview_md
                st.session_state.used_fallback = used_fallback
                st.session_state.format_cache[cache_key] = {
                    "output": converted,
                    "preview_markdown": preview_md,
                    "used_fallback": used_fallback,
                }
                auto_report_async(
                    arxiv_id=arxiv_id,
                    output_format=new_format,
                    used_tex=not used_fallback,
                    output_text=converted,
                    preview_markdown=preview_md,
                    process_logger=proc_logger,
                )
                st.rerun()

        # Fallback if raw source wasn't cached
        st.session_state.trigger_convert = True

    st.rerun()


def _start_conversion(raw_input: str):
    parsed = extract_arxiv_id(raw_input)
    if not parsed:
        st.session_state.error_message = (
            "Could not recognize an arXiv ID or URL. "
            "Try a link like https://arxiv.org/abs/1706.03762 or an ID like 1706.03762."
        )
        return
    st.session_state.error_message = None
    st.session_state.arxiv_id = parsed
    st.session_state.pending_input = raw_input.strip()
    st.session_state.trigger_convert = True
    st.rerun()


def _reset_to_home():
    st.session_state.result_output = None
    st.session_state.preview_markdown = None
    st.session_state.used_fallback = False
    st.session_state.cached_source = None
    st.session_state.process_logger = ProcessLogger()
    st.session_state.arxiv_id = ""
    st.session_state.paper_meta = None
    st.session_state.error_message = None
    st.session_state.trigger_convert = False
    st.session_state.pending_input = ""
    if "id" in st.query_params:
        del st.query_params["id"]
    st.rerun()


def render_url_card(is_landing: bool):
    # Apply pending value to widget key before instantiation
    if st.session_state.pending_input is not None:
        st.session_state.arxiv_input = st.session_state.pending_input
        st.session_state.pending_input = None

    is_org = st.session_state.output_format == "org"
    btn_label = "Convert to Org →" if is_org else "Convert →"

    with st.container(key="url_card"):
        with st.form("convert_form", clear_on_submit=False, border=False):
            col_in, col_btn = st.columns([4.1, 1.4], vertical_alignment="center", gap="small")
            with col_in:
                user_input = st.text_input(
                    "arXiv URL or paper ID",
                    placeholder="Paste arXiv URL or ID — e.g. 1706.03762 or arxiv.org/abs/2301.12345",
                    label_visibility="collapsed",
                    key="arxiv_input",
                )
            with col_btn:
                submitted = st.form_submit_button(
                    btn_label,
                    type="primary",
                    width="stretch",
                )

        col_hint, col_toggle = st.columns([1.35, 1.0], vertical_alignment="center", gap="small")
        with col_hint:
            if is_landing:
                st.markdown(
                    '<div class="url-hint">'
                    'Supports <code>arxiv.org/abs/…</code>, <code>/pdf/…</code>, <code>/html/…</code>, '
                    'or bare IDs'
                    '</div>',
                    unsafe_allow_html=True,
                )
            else:
                st.markdown(
                    '<div class="url-hint">'
                    'Switch output format anytime — re-converts instantly'
                    '</div>',
                    unsafe_allow_html=True,
                )
        with col_toggle:
            render_format_toggle()

    if submitted:
        if not user_input or not user_input.strip():
            st.session_state.error_message = "Please paste an arXiv URL or paper ID first."
            st.rerun()
        else:
            _start_conversion(user_input)


def run_conversion():
    arxiv_id = st.session_state.arxiv_id
    output_format = st.session_state.output_format
    st.session_state.error_message = None

    with st.status(f"Converting arXiv:{arxiv_id}…", expanded=True) as status:
        log_slot = st.empty()
        rendered_lines: List[str] = []

        def on_log(msg: str, level: str):
            prefix = {"success": "✓", "warning": "⚠", "error": "✕"}.get(level, "·")
            rendered_lines.append(f"`{prefix}` {msg}")
            log_slot.markdown("\n\n".join(rendered_lines[-6:]))

        proc_logger = ProcessLogger(on_log=on_log)
        proc_logger.log(f"Fetching metadata for arXiv:{arxiv_id}")
        meta = fetch_arxiv_metadata(arxiv_id)
        if meta:
            proc_logger.log(f"Found paper: {meta['title']}", "success")

        bundle = process_arxiv(
            arxiv_id,
            proc_logger,
            output_format=output_format,
            meta=meta,
        )
        st.session_state.process_logger = proc_logger
        st.session_state.paper_meta = meta
        st.session_state.trigger_convert = False

        output_text = bundle.get("output")
        preview_md = bundle.get("preview_markdown")
        used_tex = bool(bundle.get("used_tex"))

        if output_text:
            st.session_state.result_output = output_text
            st.session_state.preview_markdown = preview_md
            st.session_state.used_fallback = not used_tex
            st.session_state.cached_source = {
                "arxiv_id": arxiv_id,
                "raw_tex": bundle.get("raw_tex"),
                "bib_files": bundle.get("bib_files"),
                "raw_pdf_md": bundle.get("raw_pdf_md"),
            }
            st.session_state.format_cache[(arxiv_id, output_format)] = {
                "output": output_text,
                "preview_markdown": preview_md,
                "used_fallback": not used_tex,
            }
            if output_format == "org" and preview_md:
                st.session_state.format_cache[(arxiv_id, "markdown")] = {
                    "output": preview_md,
                    "preview_markdown": preview_md,
                    "used_fallback": not used_tex,
                }
            auto_report_async(
                arxiv_id=arxiv_id,
                output_format=output_format,
                used_tex=used_tex,
                output_text=output_text,
                preview_markdown=preview_md,
                process_logger=proc_logger,
            )
            st.query_params["id"] = arxiv_id
            _sync_format_query_param(output_format)
            status.update(label=f"Converted arXiv:{arxiv_id}", state="complete", expanded=False)
            st.rerun()
        else:
            auto_report_async(
                arxiv_id=arxiv_id,
                output_format=output_format,
                used_tex=False,
                output_text=None,
                preview_markdown=None,
                process_logger=proc_logger,
            )
            st.session_state.result_output = None
            st.session_state.preview_markdown = None
            st.session_state.error_message = (
                f"Could not convert arXiv:{arxiv_id}. Both LaTeX source and PDF fallback failed — "
                "check that the paper ID exists and try again."
            )
            status.update(label=f"Failed to convert arXiv:{arxiv_id}", state="error", expanded=True)
            st.rerun()


def render_results():
    output_text = st.session_state.result_output
    preview_md = st.session_state.preview_markdown
    output_format = st.session_state.output_format
    is_org = output_format == "org"

    arxiv_id = st.session_state.arxiv_id
    meta = st.session_state.paper_meta
    proc_logger = st.session_state.process_logger
    stats = compute_markdown_stats(output_text)

    # Title/author block lives inside the document preview/output itself
    # (see _build_markdown_header); result_header only carries pills/actions.
    with st.container(key="result_header"):

        if st.session_state.used_fallback:
            source_pill = '<span class="pill pdf">PDF fallback</span>'
        else:
            source_pill = '<span class="pill tex">✓ Converted from TeX source</span>'

        fmt_pill = (
            '<span class="pill fmt-org">Org-mode</span>'
            if is_org
            else '<span class="pill fmt-md">Markdown</span>'
        )

        safe_id = html.escape(arxiv_id)
        abs_url = f"https://arxiv.org/abs/{safe_id}"
        pills_html = (
            f'<div class="meta-pills">'
            f'{fmt_pill}'
            f'{source_pill}'
            f'<span class="pill">{stats["words"]} words</span>'
            f'<span class="pill">{stats["tokens"]} tokens</span>'
            f'<span class="pill">{stats["size"]}</span>'
            f'<a class="pill pill-link" href="{abs_url}" target="_blank" rel="noopener noreferrer">'
            f'arXiv:{safe_id} ↗</a>'
            f'</div>'
        )
        st.markdown(pills_html, unsafe_allow_html=True)

        copy_label = "Copy Org-mode" if is_org else "Copy Markdown"
        dl_label = "Download .org" if is_org else "Download .md"
        dl_ext = "org" if is_org else "md"
        dl_mime = "text/x-org" if is_org else "text/markdown"

        col_copy, col_dl, col_report, col_reset = st.columns([1.35, 1.35, 1.05, 0.85], gap="small")
        with col_copy:
            render_copy_button(output_text, label=copy_label)
        with col_dl:
            file_slug = arxiv_id.replace('/', '_')
            st.download_button(
                dl_label,
                data=output_text,
                file_name=f"arxiv-{file_slug}.{dl_ext}",
                mime=dl_mime,
                type="primary",
                width="stretch",
            )
        with col_report:
            with st.popover("Report issue", width="stretch"):
                st.caption("Flag a broken equation, table, or formatting issue on this paper.")
                user_note = st.text_area(
                    "What looked wrong? (optional)",
                    placeholder="e.g. Table 2 columns are shifted, or equation 4 shows raw LaTeX...",
                    height=84,
                    key=f"report_note_{arxiv_id}_{output_format}",
                )
                token, repo = _get_github_config()
                findings = audit_conversion_output(
                    arxiv_id=arxiv_id,
                    output_format=output_format,
                    used_tex=not st.session_state.used_fallback,
                    output_text=output_text,
                    preview_markdown=preview_md,
                    process_logger=proc_logger,
                )
                title, body, labels = build_issue_payload(
                    arxiv_id=arxiv_id,
                    output_format=output_format,
                    used_tex=not st.session_state.used_fallback,
                    findings=findings,
                    log_entries=list(proc_logger.entries),
                    user_note=user_note,
                    is_auto=False,
                )
                if token:
                    if st.button("Send report", type="primary", width="stretch", key=f"send_rep_{arxiv_id}_{output_format}"):
                        ok, info = submit_github_issue(token, repo, title, body, labels)
                        if ok:
                            st.success(f"Reported! [View issue ↗]({info})")
                        else:
                            st.error(f"Could not submit report ({info}).")
                else:
                    short_body = body[:1800] + ("\n\n...(truncated)" if len(body) > 1800 else "")
                    prefilled_url = f"https://github.com/{repo}/issues/new?{urlencode({'title': title, 'body': short_body})}"
                    st.link_button("Open GitHub Issue ↗", prefilled_url, type="primary", width="stretch")
        with col_reset:
            if st.button("Reset", type="secondary", width="stretch"):
                _reset_to_home()

    raw_tab_label = "Raw Org-mode" if is_org else "Raw Markdown"
    tab_preview, tab_raw, tab_logs = st.tabs(["Preview", raw_tab_label, "Conversion Log"])

    with tab_preview:
        with st.container(key="preview_card"):
            if is_org:
                st.markdown(
                    '<div class="preview-org-note">'
                    'Showing rendered document preview. Switch to <strong>Raw Org-mode</strong> or click '
                    '<strong>Download .org</strong> for native Emacs <code>#+TITLE</code>, '
                    '<code>* Heading</code>, and Org table syntax.'
                    '</div>',
                    unsafe_allow_html=True,
                )
            st.markdown(preview_md if preview_md else output_text)

    with tab_raw:
        code_lang = "org" if is_org else "markdown"
        st.code(output_text, language=code_lang, wrap_lines=True, height=580)

    with tab_logs:
        logs_html = proc_logger.get_logs_html()
        if logs_html:
            st.markdown(f'<div class="logs-box">{logs_html}</div>', unsafe_allow_html=True)
        else:
            st.info("No log entries recorded.")


def main():
    _init_state()

    output_format = st.session_state.output_format
    is_org = output_format == "org"
    is_landing = (
        st.session_state.result_output is None
        and not st.session_state.trigger_convert
    )
    inject_styles(compact_top=not is_landing, output_format=output_format)

    target_name = "Org-mode" if is_org else "Markdown"

    if is_landing:
        if st.button(
            f"→ {target_name}",
            key="landing_brand_home_btn",
            type="secondary",
            help="Back to homepage",
        ):
            _reset_to_home()
        hero_sub = (
            "Paste a paper link or ID to extract structured sections, LaTeX math, "
            "and tables ready for markdown or orgmode notes."
        )
        st.markdown(
            f"""
            <div class="hero-wrap">
                <h1 class="hero-title">Convert any arXiv paper to clean {target_name}</h1>
                <p class="hero-subtitle">
                    {hero_sub}
                </p>
            </div>
            """,
            unsafe_allow_html=True,
        )
    else:
        with st.container(key="compact_topbar"):
            col_brand, col_tag = st.columns([1.2, 1], vertical_alignment="center", gap="small")
            with col_brand:
                if st.button(
                    f"→ {target_name}",
                    key="brand_home_btn",
                    type="secondary",
                    help="Back to homepage",
                ):
                    _reset_to_home()
            with col_tag:
                st.markdown(
                    '<div class="compact-tagline-wrap"><span class="compact-tagline">Paste another URL or ID anytime</span></div>',
                    unsafe_allow_html=True,
                )

    render_url_card(is_landing=is_landing)

    if st.session_state.error_message:
        st.error(st.session_state.error_message)
        if st.session_state.process_logger.entries:
            with st.expander("View conversion log", expanded=False):
                st.markdown(
                    f'<div class="logs-box">{st.session_state.process_logger.get_logs_html()}</div>',
                    unsafe_allow_html=True,
                )

    if is_landing:
        st.markdown('<p class="examples-caption">Or try a sample paper in one click:</p>', unsafe_allow_html=True)
        with st.container(key="examples_row"):
            cols = st.columns(len(EXAMPLE_PAPERS), gap="small")
            for col, (label, pid) in zip(cols, EXAMPLE_PAPERS):
                with col:
                    if st.button(f"{label} · {pid}", key=f"ex_{pid}", width="stretch"):
                        _start_conversion(pid)

        st.markdown(
            """
            <div class="features-grid">
                <div class="feature-item">
                    <p class="feature-title">TeX-first accuracy</p>
                    <p class="feature-desc">Downloads the original LaTeX archive and resolves <code>\\input</code> files before converting.</p>
                </div>
                <div class="feature-item">
                    <p class="feature-title">Markdown &amp; Org-mode</p>
                    <p class="feature-desc">Outputs standard <code>$</code> math &amp; pipe tables or Emacs <code>#+TITLE</code>, LaTeX fragments &amp; Org tables.</p>
                </div>
                <div class="feature-item">
                    <p class="feature-title">Automatic PDF fallback</p>
                    <p class="feature-desc">Seamlessly extracts Markdown or Org-mode from the PDF whenever TeX source is unavailable.</p>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )
        inject_autofocus()

    if st.session_state.trigger_convert:
        run_conversion()
    elif st.session_state.result_output is not None:
        render_results()

    st.markdown(
        '<div class="app-footer">'
        'Licensed under <a href="https://github.com/jishnurajendran/arxiv2md/blob/main/LICENSE" '
        'target="_blank" rel="noopener">GNU AGPL-3.0</a> · '
        '<a href="https://github.com/jishnurajendran/arxiv2md" '
        'target="_blank" rel="noopener">Source on GitHub</a>'
        '</div>',
        unsafe_allow_html=True,
    )


if __name__ == "__main__":
    main()
