"""Multi-language virtual codebase indexer, manifest renderer, and on-demand `code.load` server
for Java, Rust, and C repositories.

Mirrors the exact wire protocol of `tinker_py.codebase` (`code.load`, `code.search`, `code.list`)
while providing language-aware brace/declaration symbol indexing for `.java`, `.rs`, `.c`, and `.h`.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import re
from typing import Any

from tinker_py.codebase import (
    ADAPTIVE_MANIFEST_FILE_THRESHOLD,
    CODE_LIST_OPERATION,
    CODE_LIST_TOOL_SPEC,
    CODE_LOAD_OPERATION,
    CODE_SEARCH_OPERATION,
    CODE_SEARCH_TOOL_SPEC,
    MAX_CODE_LOAD_BATCH,
    MAX_CODE_LOAD_RESPONSE_BYTES,
    WHOLE_FILE_THRESHOLD_BYTES,
    is_multifile_task,
    normalize_codebase_files,
    normalize_rel_path,
    serve_code_list,
    serve_code_search,
)

MULTILANG_CODE_LOAD_TOOL_DESCRIPTION = (
    "Load source code from repository files on demand. "
    'Pass {"arguments": [req1, ...]} where each request is '
    '{"path": "src/Utils.java"} (whole file; prefer for small files <= 3 KB to save round-trips), '
    '{"path": "src/parser.rs", "symbol": "parse_expr"} (symbol snippet with headers/imports; prefer for large files), '
    'or {"path": "src/ringbuf.c", "start_line": 10, "end_line": 60} (bounded 1-based line range). '
    "Multiple requests may be batched in one call."
)


def _json_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _strip_comments_preserve_lines(source: str) -> str:
    """Strip // and /* ... */ comments and string contents while preserving newline counts."""
    out: list[str] = []
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            while i < n and source[i] != "\n":
                out.append(" ")
                i += 1
        elif ch == "/" and nxt == "*":
            out.append("  ")
            i += 2
            while i < n:
                if source[i] == "*" and i + 1 < n and source[i + 1] == "/":
                    out.append("  ")
                    i += 2
                    break
                out.append("\n" if source[i] == "\n" else " ")
                i += 1
        elif ch == '"':
            out.append('"')
            i += 1
            while i < n:
                c = source[i]
                if c == "\\" and i + 1 < n:
                    out.append("  ")
                    i += 2
                    continue
                if c == '"':
                    out.append('"')
                    i += 1
                    break
                out.append("\n" if c == "\n" else " ")
                i += 1
        elif ch == "'":
            out.append("'")
            i += 1
            # Rust lifetimes like 'a vs char literals 'x' / '\n'
            if i < n and source[i] == "\\":
                while i < n and source[i] != "'" and source[i] != "\n":
                    out.append(" ")
                    i += 1
                if i < n and source[i] == "'":
                    out.append("'")
                    i += 1
            elif i + 1 < n and source[i + 1] == "'":
                out.append(" ")
                out.append("'")
                i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def normalized_multilang_source_digest(source: str) -> str:
    """Whitespace- and comment-normalized SHA-256 digest of Java/Rust/C source."""
    stripped = _strip_comments_preserve_lines(source)
    collapsed = re.sub(r"\s+", " ", stripped).strip()
    return hashlib.sha256(collapsed.encode("utf-8")).hexdigest()


def normalized_multilang_multifile_hash(files: dict[str, str], entry_file: str) -> str:
    parts = [[rel_path, normalized_multilang_source_digest(files[rel_path])] for rel_path in sorted(files.keys())]
    payload = _json_compact({"entryFile": entry_file, "files": parts})
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class MLFileSymbol:
    name: str
    kind: str
    start_line: int
    end_line: int


@dataclass(frozen=True)
class MLFileIndex:
    path: str
    bytes: int
    lines: int
    symbols: tuple[MLFileSymbol, ...]
    header_ranges: tuple[tuple[int, int], ...]


def _find_matching_brace_line(clean_lines: list[str], start_idx: int) -> int:
    depth = 0
    seen_open = False
    for idx in range(start_idx, len(clean_lines)):
        for ch in clean_lines[idx]:
            if ch == "{":
                depth += 1
                seen_open = True
            elif ch == "}":
                depth -= 1
                if seen_open and depth <= 0:
                    return idx + 1
    return min(len(clean_lines), start_idx + 1)


_JAVA_DECL_RE = re.compile(
    r"^\s*(?:(?:public|protected|private|static|final|abstract|sealed|non-sealed|strictfp)\s+)*"
    r"(class|interface|enum|record)\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)
_JAVA_METHOD_RE = re.compile(
    r"^\s*(?:(?:public|protected|private|static|final|synchronized|abstract|default|native)\s+)+"
    r"(?:<[^>]+>\s+)?[A-Za-z_][A-Za-z0-9_<>\[\]., ?]*\s+([A-Za-z_][A-Za-z0-9_]*)\s*\("
)
_RUST_ITEM_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?(?:const\s+)?"
    r"(fn|struct|enum|trait|mod|type|const|static)\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)
_RUST_IMPL_RE = re.compile(
    r"^\s*(?:unsafe\s+)?impl(?:<[^>]*>)?\s+(?:[A-Za-z0-9_:<>]+\s+for\s+)?([A-Za-z_][A-Za-z0-9_]*)\b"
)
_C_FUNC_RE = re.compile(
    r"^\s*(?:(?:static|inline|extern|const|unsigned|signed|struct|enum)\s+)*"
    r"[A-Za-z_][A-Za-z0-9_]*[\s*]+([A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*$"
)
_C_TYPE_RE = re.compile(
    r"^\s*(?:typedef\s+)?(struct|enum|union)\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)
_C_DEFINE_RE = re.compile(r"^\s*#\s*define\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_C_CONTROL_KW = frozenset({"if", "for", "while", "switch", "else", "do", "return", "sizeof"})


def _detect_lang_from_path(path: str, language: str | None = None) -> str:
    if language in ("java", "rust", "c"):
        return language
    lower = path.lower()
    if lower.endswith(".java"):
        return "java"
    if lower.endswith(".rs"):
        return "rust"
    return "c"


@lru_cache(maxsize=4096)
def index_multilang_file(source: str, path: str = "", language: str = "") -> MLFileIndex:
    lang = _detect_lang_from_path(path, language or None)
    src_bytes = len(source.encode("utf-8"))
    raw_lines = source.splitlines()
    clean_lines = _strip_comments_preserve_lines(source).splitlines()
    if len(clean_lines) < len(raw_lines):
        clean_lines.extend([""] * (len(raw_lines) - len(clean_lines)))

    symbols: list[MLFileSymbol] = []
    header_ranges: list[tuple[int, int]] = []
    seen_names: set[str] = set()
    brace_depth = 0

    for idx, clean in enumerate(clean_lines):
        lineno = idx + 1
        stripped = clean.strip()
        if lang == "java":
            if stripped.startswith(("package ", "import ")):
                header_ranges.append((lineno, lineno))
            m_cls = _JAVA_DECL_RE.match(clean)
            if m_cls:
                kind, name = m_cls.group(1), m_cls.group(2)
                end_line = _find_matching_brace_line(clean_lines, idx)
                if name not in seen_names:
                    seen_names.add(name)
                    symbols.append(MLFileSymbol(name=name, kind=kind, start_line=lineno, end_line=end_line))
            elif brace_depth == 1:
                m_meth = _JAVA_METHOD_RE.match(clean)
                if m_meth and m_meth.group(1) not in _C_CONTROL_KW:
                    name = m_meth.group(1)
                    end_line = _find_matching_brace_line(clean_lines, idx) if "{" in clean or (idx + 1 < len(clean_lines) and "{" in clean_lines[idx + 1]) else lineno
                    if name not in seen_names:
                        seen_names.add(name)
                        symbols.append(MLFileSymbol(name=name, kind="method", start_line=lineno, end_line=end_line))
        elif lang == "rust":
            if stripped.startswith(("use ", "mod ")) and stripped.endswith(";"):
                header_ranges.append((lineno, lineno))
            if brace_depth == 0:
                m_item = _RUST_ITEM_RE.match(clean)
                if m_item:
                    kind, name = m_item.group(1), m_item.group(2)
                    end_line = _find_matching_brace_line(clean_lines, idx) if "{" in clean or not stripped.endswith(";") else lineno
                    if name not in seen_names:
                        seen_names.add(name)
                        symbols.append(MLFileSymbol(name=name, kind=kind, start_line=lineno, end_line=end_line))
                else:
                    m_impl = _RUST_IMPL_RE.match(clean)
                    if m_impl:
                        name = f"impl_{m_impl.group(1)}"
                        end_line = _find_matching_brace_line(clean_lines, idx)
                        if name not in seen_names:
                            seen_names.add(name)
                            symbols.append(MLFileSymbol(name=name, kind="impl", start_line=lineno, end_line=end_line))
            elif brace_depth == 1:
                m_fn = _RUST_ITEM_RE.match(clean)
                if m_fn and m_fn.group(1) == "fn":
                    name = m_fn.group(2)
                    end_line = _find_matching_brace_line(clean_lines, idx)
                    if name not in seen_names:
                        seen_names.add(name)
                        symbols.append(MLFileSymbol(name=name, kind="fn", start_line=lineno, end_line=end_line))
        else:
            if stripped.startswith("#include"):
                header_ranges.append((lineno, lineno))
            m_def = _C_DEFINE_RE.match(clean)
            if m_def:
                name = m_def.group(1)
                if name not in seen_names:
                    seen_names.add(name)
                    symbols.append(MLFileSymbol(name=name, kind="macro", start_line=lineno, end_line=lineno))
            elif brace_depth == 0:
                m_type = _C_TYPE_RE.match(clean)
                if m_type and ("{" in clean or (idx + 1 < len(clean_lines) and "{" in clean_lines[idx + 1])):
                    kind, name = m_type.group(1), m_type.group(2)
                    end_line = _find_matching_brace_line(clean_lines, idx)
                    if name not in seen_names:
                        seen_names.add(name)
                        symbols.append(MLFileSymbol(name=name, kind=kind, start_line=lineno, end_line=end_line))
                else:
                    m_fn = _C_FUNC_RE.match(clean)
                    if m_fn and m_fn.group(1) not in _C_CONTROL_KW and not stripped.startswith("#"):
                        # Check that an opening brace appears within next 2 lines
                        window = "\n".join(clean_lines[idx : min(len(clean_lines), idx + 3)])
                        if "{" in window and not stripped.endswith(";"):
                            name = m_fn.group(1)
                            end_line = _find_matching_brace_line(clean_lines, idx)
                            if name not in seen_names:
                                seen_names.add(name)
                                symbols.append(MLFileSymbol(name=name, kind="function", start_line=lineno, end_line=end_line))
        brace_depth += clean.count("{") - clean.count("}")
        if brace_depth < 0:
            brace_depth = 0

    return MLFileIndex(
        path=path,
        bytes=src_bytes,
        lines=len(raw_lines),
        symbols=tuple(symbols),
        header_ranges=tuple(header_ranges),
    )


def render_multilang_manifest(
    files: dict[str, str],
    entry_file: str,
    initial_loaded_files: list[str] | None = None,
    *,
    language: str = "",
) -> str:
    norm_entry = normalize_rel_path(entry_file)
    loaded_set = set(initial_loaded_files) if initial_loaded_files is not None else {norm_entry}
    ordered_paths = [norm_entry] + sorted(p for p in files.keys() if p != norm_entry)
    lines = [
        "Repository files (call `code.load` on demand; load small files whole to save round-trips, "
        "or specific symbols from large files to save tokens):"
    ]
    for path in ordered_paths:
        idx = index_multilang_file(files[path], path, language)
        size_kb = idx.bytes / 1024.0
        loaded_tag = " [loaded]" if path in loaded_set else ""
        syms = [s.name for s in idx.symbols[:12]]
        if len(idx.symbols) > 12:
            syms.append("...")
        if syms:
            lines.append(f"- {path} ({size_kb:.1f} KB, {idx.lines} lines){loaded_tag}: {', '.join(syms)}")
        else:
            lines.append(f"- {path} ({size_kb:.1f} KB, {idx.lines} lines){loaded_tag}")
    return "\n".join(lines)


def _merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not ranges:
        return []
    ordered = sorted(ranges)
    merged = [ordered[0]]
    for s, e in ordered[1:]:
        ps, pe = merged[-1]
        if s <= pe + 1:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def serve_multilang_code_load(
    files: dict[str, str],
    requests: Any,
    *,
    language: str = "",
    max_response_bytes: int = MAX_CODE_LOAD_RESPONSE_BYTES,
) -> list[dict[str, Any]]:
    if isinstance(requests, dict):
        req_list: list[Any] = [requests]
    elif isinstance(requests, (list, tuple)):
        req_list = list(requests)
        if len(req_list) == 1 and isinstance(req_list[0], (list, tuple)):
            req_list = list(req_list[0])
    else:
        req_list = [requests]

    if not req_list:
        return [{"error": "empty code.load request list"}]
    req_list = req_list[:MAX_CODE_LOAD_BATCH]

    results: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    used_bytes = 0

    for raw_req in req_list:
        if not isinstance(raw_req, dict):
            results.append({"error": "invalid request: expected object with 'path'"})
            continue
        raw_path = raw_req.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            results.append({"error": "missing or invalid 'path'", "available_files": sorted(files.keys())[:32]})
            continue
        try:
            norm_path = normalize_rel_path(raw_path)
        except TypeError:
            results.append({"path": raw_path, "error": "file not found", "available_files": sorted(files.keys())[:32]})
            continue
        if norm_path not in files:
            results.append({"path": norm_path, "error": "file not found", "available_files": sorted(files.keys())[:32]})
            continue

        has_symbol = "symbol" in raw_req and raw_req["symbol"] is not None
        has_range = ("start_line" in raw_req and raw_req["start_line"] is not None) or (
            "end_line" in raw_req and raw_req["end_line"] is not None
        )
        if has_symbol:
            dedup_key = _json_compact(["symbol", norm_path, str(raw_req["symbol"]).strip()])
        elif has_range:
            dedup_key = _json_compact(["range", norm_path, raw_req.get("start_line"), raw_req.get("end_line")])
        else:
            dedup_key = _json_compact(["file", norm_path])
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        src = files[norm_path]
        src_lines = src.splitlines()
        total_lines = len(src_lines)
        idx = index_multilang_file(src, norm_path, language)

        item: dict[str, Any]
        if has_symbol:
            sym_name = str(raw_req["symbol"]).strip()
            match = next((s for s in idx.symbols if s.name == sym_name), None)
            if match is None and "." in sym_name:
                tail = sym_name.rsplit(".", 1)[-1]
                match = next((s for s in idx.symbols if s.name == tail), None)
            if match is None:
                item = {
                    "path": norm_path,
                    "symbol": sym_name,
                    "error": "symbol not found",
                    "available_symbols": [s.name for s in idx.symbols[:32]],
                }
            else:
                selected = [*idx.header_ranges, (match.start_line, match.end_line)]
                merged = _merge_ranges(selected)
                blocks: list[str] = []
                prev_end: int | None = None
                for s, e in merged:
                    if prev_end is not None and s > prev_end + 1:
                        blocks.append(f"// ... (lines {prev_end + 1}-{s - 1} omitted)")
                    blocks.append("\n".join(src_lines[s - 1 : e]))
                    prev_end = e
                item = {
                    "path": norm_path,
                    "mode": "symbol",
                    "symbol": match.name,
                    "start_line": match.start_line,
                    "end_line": match.end_line,
                    "total_lines": total_lines,
                    "content": "\n".join(blocks),
                }
        elif has_range:
            sl = raw_req.get("start_line", 1)
            el = raw_req.get("end_line", total_lines)
            if not isinstance(sl, int) or isinstance(sl, bool) or not isinstance(el, int) or isinstance(el, bool):
                item = {"path": norm_path, "error": "start_line and end_line must be integers"}
            else:
                sl = max(1, min(sl, max(1, total_lines)))
                el = max(sl, min(el, max(1, total_lines)))
                item = {
                    "path": norm_path,
                    "mode": "range",
                    "start_line": sl,
                    "end_line": el,
                    "total_lines": total_lines,
                    "content": "\n".join(src_lines[sl - 1 : el]),
                }
        else:
            item = {
                "path": norm_path,
                "mode": "file",
                "total_lines": total_lines,
                "content": src,
            }

        item_bytes = len(_json_compact(item).encode("utf-8"))
        if results and used_bytes + item_bytes > max_response_bytes:
            results.append({"path": norm_path, "truncated": True, "error": "response size limit reached"})
            break
        results.append(item)
        used_bytes += item_bytes

    return results


__all__ = [
    "ADAPTIVE_MANIFEST_FILE_THRESHOLD",
    "CODE_LIST_OPERATION",
    "CODE_LIST_TOOL_SPEC",
    "CODE_LOAD_OPERATION",
    "CODE_SEARCH_OPERATION",
    "CODE_SEARCH_TOOL_SPEC",
    "MULTILANG_CODE_LOAD_TOOL_DESCRIPTION",
    "WHOLE_FILE_THRESHOLD_BYTES",
    "MLFileIndex",
    "MLFileSymbol",
    "index_multilang_file",
    "is_multifile_task",
    "normalize_codebase_files",
    "normalize_rel_path",
    "normalized_multilang_multifile_hash",
    "normalized_multilang_source_digest",
    "render_multilang_manifest",
    "serve_code_list",
    "serve_code_search",
    "serve_multilang_code_load",
]
