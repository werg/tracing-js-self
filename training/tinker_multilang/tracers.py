"""Lightweight, deterministic lexical block-level semantic trace instrumentors
and causal trace renderers for Java, Rust, C, C++20, Bash/Shell, and Perl (`DB::DB`).

Key invariants:
1. Student prompts ALWAYS show 100% clean, uninstrumented, idiomatic source.
2. Instrumentation runs ONLY on a temporary copy (or via isolated BASH_ENV for Bash)
   during reference export, and the execution engine asserts 100% behavioral parity
   against 2x uninstrumented native compilation/execution.
3. Trace events are written to a dedicated file/FD via env var `TINKER_TRACE_FILE`
   or `TINKER_TRACE_FD`, so `stdout` and `stderr` remain 100% pristine (critical for CLI tasks).
4. Host I/O RPC inserts synchronous `turn_split` markers into the trace file
   before delivering each tool response, guaranteeing strict causal partitioning
   with zero future leakage across turns.
"""

from __future__ import annotations

import json
import re
from typing import Any


def _compact_ws(text: str, max_len: int = 96) -> str:
    collapsed = re.sub(r"\s+", " ", text).strip()
    if len(collapsed) > max_len:
        return collapsed[: max_len - 3] + "..."
    return collapsed


def _c_escape(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


def _scan_tokens(source: str, language: str) -> list[tuple[str, int, int]]:
    """Lex source into non-comment/non-string structural spans and significant chars.

    Returns list of (kind, start, end) where kind is one of:
      'brace_open', 'brace_close', 'paren_open', 'paren_close', 'semi', 'other'
    Comments and string/char literals are skipped cleanly.
    """
    n = len(source)
    i = 0
    tokens: list[tuple[str, int, int]] = []
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        # Line comment
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and source[i] != "\n":
                i += 1
            continue
        # Block comment
        if ch == "/" and nxt == "*":
            i += 2
            while i < n:
                if source[i] == "*" and i + 1 < n and source[i + 1] == "/":
                    i += 2
                    break
                i += 1
            continue
        # Rust raw string r"...", r#"..."#, br#"..."#
        if language == "rust" and (
            (ch == "r" and nxt in ('"', "#"))
            or (ch == "b" and nxt == "r" and i + 2 < n and source[i + 2] in ('"', "#"))
        ):
            j = i + (2 if ch == "b" else 1)
            hashes = 0
            while j < n and source[j] == "#":
                hashes += 1
                j += 1
            if j < n and source[j] == '"':
                j += 1
                end_seq = '"' + ("#" * hashes)
                pos = source.find(end_seq, j)
                i = n if pos < 0 else pos + len(end_seq)
                continue
        # C++ raw string literal R"delim(...)delim"
        if language == "cpp" and ch == "R" and nxt == '"' and (i == 0 or not (source[i - 1].isalnum() or source[i - 1] == "_")):
            j = i + 2
            delim_start = j
            while j < n and source[j] != "(" and source[j] != "\n" and (j - delim_start) <= 16:
                j += 1
            if j < n and source[j] == "(":
                delim = source[delim_start:j]
                end_seq = ")" + delim + '"'
                pos = source.find(end_seq, j + 1)
                i = n if pos < 0 else pos + len(end_seq)
                continue
        # Java text block """..."""
        if language == "java" and source[i : i + 3] == '"""':
            pos = source.find('"""', i + 3)
            i = n if pos < 0 else pos + 3
            continue
        # Double-quoted string
        if ch == '"':
            i += 1
            while i < n:
                if source[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if source[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        # Single-quoted char literal (careful with Rust lifetimes like 'a and C++14 digit separators like 1'000)
        if ch == "'":
            if language == "cpp" and i > 0 and (source[i - 1].isalnum() or source[i - 1] == "_"):
                i += 1
                continue
            if language == "rust":
                if i + 1 < n and source[i + 1] == "\\":
                    i += 2
                    while i < n and source[i] != "'" and source[i] != "\n":
                        i += 1
                    if i < n and source[i] == "'":
                        i += 1
                    continue
                if i + 2 < n and source[i + 2] == "'":
                    i += 3
                    continue
                # Lifetime token
                i += 1
                continue
            i += 1
            while i < n:
                if source[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if source[i] == "'":
                    i += 1
                    break
                i += 1
            continue
        # C/C++ preprocessor line (#include, #define, ...)
        if language in ("c", "cpp") and ch == "#":
            while i < n:
                if source[i] == "\\" and i + 1 < n and source[i + 1] == "\n":
                    i += 2
                    continue
                if source[i] == "\n":
                    i += 1
                    break
                i += 1
            continue

        if ch == "{":
            tokens.append(("brace_open", i, i + 1))
        elif ch == "}":
            tokens.append(("brace_close", i, i + 1))
        elif ch == "(":
            tokens.append(("paren_open", i, i + 1))
        elif ch == ")":
            tokens.append(("paren_close", i, i + 1))
        elif ch == ";":
            tokens.append(("semi", i, i + 1))
        i += 1
    return tokens


def _header_before_brace(source: str, brace_pos: int, prev_delim_pos: int) -> str:
    start = max(prev_delim_pos + 1, brace_pos - 260)
    segment = source[start:brace_pos]
    # Strip line/block comments and C/C++ preprocessor directives inside header segment
    segment = re.sub(r"//[^\n]*", " ", segment)
    segment = re.sub(r"/\*[\s\S]*?\*/", " ", segment)
    segment = re.sub(r"(?m)^\s*#[^\n]*", " ", segment)
    return segment.strip()


def _extract_balanced_parens_from_end(header: str) -> tuple[str, str] | None:
    """Given `... kw (cond)`, return (prefix_before_paren, cond) if header ends with `)`."""
    s = header.rstrip()
    if not s.endswith(")"):
        return None
    depth = 0
    for idx in range(len(s) - 1, -1, -1):
        if s[idx] == ")":
            depth += 1
        elif s[idx] == "(":
            depth -= 1
            if depth == 0:
                return s[:idx].strip(), s[idx + 1 : -1].strip()
    return None


def _apply_insertions(source: str, insertions: list[tuple[int, str]]) -> str:
    if not insertions:
        return source
    out: list[str] = []
    cursor = 0
    for pos, text in sorted(insertions, key=lambda pair: pair[0]):
        out.append(source[cursor:pos])
        out.append(text)
        cursor = pos
    out.append(source[cursor:])
    return "".join(out)


# ---------------------------------------------------------------------------
# Java Instrumentor & Runtime Helper
# ---------------------------------------------------------------------------

JAVA_TRACE_HELPER_CLASS = r"""
package _tinker_rt;

public final class __TinkerTrace {
    private static java.io.PrintWriter writer;
    private static int eventCount = 0;
    private static final int MAX_EVENTS = 2500;
    private static String lastLoopKey = null;
    private static int lastLoopCount = 0;

    private static synchronized java.io.PrintWriter getWriter() {
        if (writer != null) return writer;
        String path = System.getenv("TINKER_TRACE_FILE");
        if (path == null || path.isEmpty()) return null;
        try {
            writer = new java.io.PrintWriter(new java.io.BufferedWriter(
                new java.io.FileWriter(path, true)), true);
            Runtime.getRuntime().addShutdownHook(new Thread(__TinkerTrace::flushLoop));
        } catch (Exception ignored) {
            return null;
        }
        return writer;
    }

    private static String esc(String s) {
        if (s == null) return "null";
        StringBuilder sb = new StringBuilder(s.length() + 8);
        for (int i = 0; i < s.length(); i++) {
            char c = s.charAt(i);
            if (c == '\\') sb.append("\\\\");
            else if (c == '"') sb.append("\\\"");
            else if (c == '\n') sb.append("\\n");
            else if (c == '\r') sb.append("\\r");
            else if (c == '\t') sb.append("\\t");
            else if (c < 0x20) sb.append(' ');
            else sb.append(c);
        }
        return sb.toString();
    }

    public static synchronized void flushLoop() {
        if (lastLoopKey != null && lastLoopCount > 0) {
            java.io.PrintWriter w = getWriter();
            if (w != null && eventCount < MAX_EVENTS) {
                eventCount++;
                w.println("{\"ev\":\"loop\",\"msg\":\"" + esc(lastLoopKey) + "\",\"count\":" + lastLoopCount + "}");
                w.flush();
            }
        }
        lastLoopKey = null;
        lastLoopCount = 0;
    }

    public static synchronized void ev(String kind, String msg) {
        flushLoop();
        java.io.PrintWriter w = getWriter();
        if (w == null || eventCount >= MAX_EVENTS) return;
        eventCount++;
        w.println("{\"ev\":\"" + esc(kind) + "\",\"msg\":\"" + esc(msg) + "\"}");
        w.flush();
    }

    public static synchronized void loop(String hdr) {
        if (hdr.equals(lastLoopKey)) {
            lastLoopCount++;
            return;
        }
        flushLoop();
        lastLoopKey = hdr;
        lastLoopCount = 1;
    }

    public static void enter(String fn) { ev("enter", fn); }
    public static void branch(String msg) { ev("branch", msg); }
    public static void caught(Throwable t) {
        String name = t == null ? "Throwable" : t.getClass().getSimpleName();
        String m = t == null ? "" : (t.getMessage() == null ? "" : t.getMessage());
        ev("catch", name + (m.isEmpty() ? "" : ": " + m));
    }
}
""".strip() + "\n"

_JAVA_SKIP_CLASS_RE = re.compile(r"\b(class|interface|enum|record)\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_JAVA_METHOD_HDR_RE = re.compile(
    r"(?:^|\s)([A-Za-z_][A-Za-z0-9_]*)\s*$"
)
_JAVA_NON_METHODS = frozenset({"if", "else", "for", "while", "switch", "catch", "try", "finally", "synchronized", "do", "new", "return", "throw"})


def instrument_java_source(source: str, *, class_prefix: str = "") -> str:
    """Inject clean `__TinkerTrace` calls into Java methods, branches, loops, catch & finally blocks."""
    tokens = _scan_tokens(source, "java")
    insertions: list[tuple[int, str]] = []
    class_stack: list[tuple[int, str]] = []
    brace_depth = 0
    paren_depth = 0
    prev_delim = -1

    for kind, start, end in tokens:
        if kind == "paren_open":
            paren_depth += 1
            continue
        if kind == "paren_close":
            paren_depth = max(0, paren_depth - 1)
            continue
        if kind == "brace_open":
            if paren_depth > 0:
                brace_depth += 1
                prev_delim = start
                continue
            hdr = _header_before_brace(source, start, prev_delim)
            # Check if opening a class/interface/enum/record
            m_cls = _JAVA_SKIP_CLASS_RE.search(hdr)
            if m_cls and not re.search(r"\bnew\s+", hdr):
                brace_depth += 1
                class_stack.append((brace_depth, m_cls.group(2)))
                prev_delim = start
                continue

            # Skip anonymous array/initializer braces (`= {`, `new int[] {`, `, {`, `( {`)
            trimmed_hdr = hdr.rstrip()
            if (
                not trimmed_hdr
                or trimmed_hdr.endswith(("=", ",", "(", "[", "]", "->", ":"))
                or re.search(r"\bnew\s+[A-Za-z0-9_<>\[\].]+\s*(?:\([^)]*\))?\s*$", trimmed_hdr)
            ):
                brace_depth += 1
                prev_delim = start
                continue

            cur_class = class_stack[-1][1] if class_stack else class_prefix
            paren = _extract_balanced_parens_from_end(trimmed_hdr)

            if re.search(r"(?:^|\b)else\s*$", trimmed_hdr):
                insertions.append((end, ' _tinker_rt.__TinkerTrace.branch("else");'))
            elif re.search(r"(?:^|\b)finally\s*$", trimmed_hdr):
                insertions.append((end, ' _tinker_rt.__TinkerTrace.ev("finally", "finally");'))
            elif re.search(r"(?:^|\b)try\s*$", trimmed_hdr):
                insertions.append((end, ' _tinker_rt.__TinkerTrace.ev("try", "try");'))
            elif re.search(r"(?:^|\b)do\s*$", trimmed_hdr):
                insertions.append((end, ' _tinker_rt.__TinkerTrace.loop("do-while");'))
            elif paren is not None:
                before_p, inside_p = paren
                if re.search(r"(?:^|\b)else\s+if\s*$", before_p):
                    cond = _compact_ws(inside_p, 72)
                    insertions.append((end, f' _tinker_rt.__TinkerTrace.branch("else if ({_c_escape(cond)}) -> true");'))
                elif re.search(r"(?:^|\b)if\s*$", before_p):
                    cond = _compact_ws(inside_p, 72)
                    insertions.append((end, f' _tinker_rt.__TinkerTrace.branch("if ({_c_escape(cond)}) -> true");'))
                elif re.search(r"(?:^|\b)for\s*$", before_p):
                    cond = _compact_ws(inside_p, 72)
                    insertions.append((end, f' _tinker_rt.__TinkerTrace.loop("for ({_c_escape(cond)})");'))
                elif re.search(r"(?:^|\b)while\s*$", before_p):
                    cond = _compact_ws(inside_p, 72)
                    insertions.append((end, f' _tinker_rt.__TinkerTrace.loop("while ({_c_escape(cond)})");'))
                elif re.search(r"(?:^|\b)catch\s*$", before_p):
                    parts = inside_p.strip().split()
                    ex_var = parts[-1] if parts else ""
                    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", ex_var):
                        insertions.append((end, f" _tinker_rt.__TinkerTrace.caught({ex_var});"))
                    else:
                        insertions.append((end, f' _tinker_rt.__TinkerTrace.ev("catch", "{_c_escape(_compact_ws(inside_p, 64))}");'))
                elif re.search(r"(?:^|\b)(?:switch|synchronized|try)\s*$", before_p):
                    pass
                else:
                    # Potential method or constructor at class body depth
                    # Strip `throws ...` before paren check doesn't apply here; handled below
                    m_fn = _JAVA_METHOD_HDR_RE.search(before_p)
                    if m_fn and brace_depth >= 1 and class_stack and brace_depth == class_stack[-1][0]:
                        fn_name = m_fn.group(1)
                        # Skip constructors (cannot call before super()/this()!)
                        if fn_name not in _JAVA_NON_METHODS and fn_name != cur_class:
                            label = f"{cur_class}.{fn_name}" if cur_class else fn_name
                            insertions.append((end, f' _tinker_rt.__TinkerTrace.enter("{_c_escape(label)}");'))
            else:
                # Handle `method(...) throws SomeException {`
                m_throws = re.search(r"\)\s*throws\s+[A-Za-z0-9_.,\s]+$", trimmed_hdr)
                if m_throws and class_stack and brace_depth == class_stack[-1][0]:
                    before_throws = trimmed_hdr[: m_throws.start() + 1]
                    paren2 = _extract_balanced_parens_from_end(before_throws)
                    if paren2 is not None:
                        m_fn = _JAVA_METHOD_HDR_RE.search(paren2[0])
                        if m_fn:
                            fn_name = m_fn.group(1)
                            if fn_name not in _JAVA_NON_METHODS and fn_name != cur_class:
                                label = f"{cur_class}.{fn_name}" if cur_class else fn_name
                                insertions.append((end, f' _tinker_rt.__TinkerTrace.enter("{_c_escape(label)}");'))

            brace_depth += 1
            prev_delim = start
        elif kind == "brace_close":
            if class_stack and brace_depth == class_stack[-1][0]:
                class_stack.pop()
            brace_depth = max(0, brace_depth - 1)
            prev_delim = start
        elif kind == "semi":
            if paren_depth == 0:
                prev_delim = start

    return _apply_insertions(source, insertions)


# ---------------------------------------------------------------------------
# Rust Instrumentor & Runtime Helper
# ---------------------------------------------------------------------------

RUST_TRACE_MODULE = r"""
pub mod __tinker_trace {
    use std::fs::OpenOptions;
    use std::io::Write;
    use std::sync::Mutex;

    struct State {
        count: usize,
        last_loop: Option<(String, usize)>,
    }

    static STATE: Mutex<State> = Mutex::new(State { count: 0, last_loop: None });
    const MAX_EVENTS: usize = 2500;

    fn esc(s: &str) -> String {
        let mut out = String::with_capacity(s.len() + 8);
        for c in s.chars() {
            match c {
                '\\' => out.push_str("\\\\"),
                '"' => out.push_str("\\\""),
                '\n' => out.push_str("\\n"),
                '\r' => out.push_str("\\r"),
                '\t' => out.push_str("\\t"),
                c if (c as u32) < 0x20 => out.push(' '),
                c => out.push(c),
            }
        }
        out
    }

    fn write_line(line: &str) {
        if let Ok(path) = std::env::var("TINKER_TRACE_FILE") {
            if !path.is_empty() {
                if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(&path) {
                    let _ = writeln!(f, "{}", line);
                    let _ = f.flush();
                }
            }
        }
    }

    fn flush_locked(st: &mut State) {
        if let Some((key, cnt)) = st.last_loop.take() {
            if cnt > 0 && st.count < MAX_EVENTS {
                st.count += 1;
                write_line(&format!("{{\"ev\":\"loop\",\"msg\":\"{}\",\"count\":{}}}", esc(&key), cnt));
            }
        }
    }

    pub fn flush() {
        if let Ok(mut st) = STATE.lock() {
            flush_locked(&mut st);
        }
    }

    pub fn ev(kind: &str, msg: &str) {
        if let Ok(mut st) = STATE.lock() {
            flush_locked(&mut st);
            if st.count >= MAX_EVENTS {
                return;
            }
            st.count += 1;
            write_line(&format!("{{\"ev\":\"{}\",\"msg\":\"{}\"}}", esc(kind), esc(msg)));
        }
    }

    pub fn enter(name: &str) { ev("enter", name); }
    pub fn branch(msg: &str) { ev("branch", msg); }

    pub fn loop_iter(hdr: &str) {
        if let Ok(mut st) = STATE.lock() {
            if let Some((ref k, ref mut c)) = st.last_loop {
                if k == hdr {
                    *c += 1;
                    return;
                }
            }
            flush_locked(&mut st);
            st.last_loop = Some((hdr.to_string(), 1));
        }
    }
}
""".strip() + "\n"

_RUST_FN_RE = re.compile(r"\bfn\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_RUST_CONST_FN_RE = re.compile(r"\bconst\s+(?:unsafe\s+)?fn\b")
_RUST_TYPE_BLOCK_RE = re.compile(r"\b(?:struct|enum|trait|impl|mod|union|extern)\b")


def instrument_rust_source(source: str, *, module_prefix: str = "") -> str:
    """Inject clean `crate::__tinker_trace` hooks into Rust functions, branches, loops, and match arms."""
    tokens = _scan_tokens(source, "rust")
    insertions: list[tuple[int, str]] = []
    prev_delim = -1
    fn_depth_stack: list[int] = []
    brace_depth = 0

    for kind, start, end in tokens:
        if kind == "brace_open":
            hdr = _header_before_brace(source, start, prev_delim)
            # Take only the tail after any unmatched opening paren/bracket or `=>`
            trimmed = hdr.strip()
            in_fn = len(fn_depth_stack) > 0

            # Skip `const fn` and type/module/impl definitions
            if _RUST_CONST_FN_RE.search(trimmed):
                brace_depth += 1
                prev_delim = start
                continue

            if not in_fn:
                m_fn = _RUST_FN_RE.search(trimmed)
                # Ensure this is an actual fn body (not `struct Foo` or `impl Foo` or `trait Bar`)
                if m_fn and not re.search(r"\b(?:struct|enum|trait|mod|union)\b", trimmed[: m_fn.start()]):
                    # Avoid `impl Foo {` accidentally matching nothing — already guarded by m_fn
                    fn_name = m_fn.group(1)
                    label = f"{module_prefix}::{fn_name}" if module_prefix else fn_name
                    insertions.append((end, f' crate::__tinker_trace::enter("{_c_escape(label)}");'))
                    brace_depth += 1
                    fn_depth_stack.append(brace_depth)
                    prev_delim = start
                    continue
                brace_depth += 1
                prev_delim = start
                continue

            # Inside a function body: check nested fn, if/else, for/while/loop, match arm `pat => {`
            m_fn = _RUST_FN_RE.search(trimmed)
            if m_fn and not re.search(r"\b(?:struct|enum|trait|mod|union)\b", trimmed[: m_fn.start()]):
                fn_name = m_fn.group(1)
                insertions.append((end, f' crate::__tinker_trace::enter("{_c_escape(fn_name)}");'))
                brace_depth += 1
                fn_depth_stack.append(brace_depth)
                prev_delim = start
                continue

            # Match arm block: `<pat> => {` (ignore closures `|x| {` and `match expr {`)
            if trimmed.endswith("=>"):
                arm_pat = _compact_ws(trimmed[:-2].split("\n")[-1], 64)
                if arm_pat:
                    insertions.append((end, f' crate::__tinker_trace::branch("match {_c_escape(arm_pat)}");'))
            elif re.search(r"(?:^|\b)else\s*$", trimmed):
                insertions.append((end, ' crate::__tinker_trace::branch("else");'))
            elif re.search(r"(?:^|\b)loop\s*$", trimmed):
                insertions.append((end, ' crate::__tinker_trace::loop_iter("loop");'))
            else:
                # Check for leading/trailing control keyword in current expression
                # Split on `=` / `return` / `=>` if this is e.g. `let x = if cond {`
                m_ctrl = re.search(r"(?:^|[=;({\n])\s*(else\s+if|if|for|while)\s+(.+)$", trimmed, re.DOTALL)
                if m_ctrl:
                    kw = re.sub(r"\s+", " ", m_ctrl.group(1))
                    cond = _compact_ws(m_ctrl.group(2), 72)
                    # Guard against struct literals or `if !match x {` inside conditions
                    if not re.search(r"\b[A-Z][A-Za-z0-9_]*\s*$", cond) and not re.search(r"\bmatch\b", cond):
                        if kw in ("if", "else if"):
                            insertions.append((end, f' crate::__tinker_trace::branch("{kw} {_c_escape(cond)} -> true");'))
                        else:
                            insertions.append((end, f' crate::__tinker_trace::loop_iter("{kw} {_c_escape(cond)}");'))

            brace_depth += 1
            prev_delim = start
        elif kind == "brace_close":
            if fn_depth_stack and brace_depth == fn_depth_stack[-1]:
                fn_depth_stack.pop()
            brace_depth = max(0, brace_depth - 1)
            prev_delim = start
        elif kind == "semi":
            prev_delim = start

    return _apply_insertions(source, insertions)


# ---------------------------------------------------------------------------
# C Instrumentor & Runtime Helper
# ---------------------------------------------------------------------------

C_TRACE_HEADER = r"""
#ifndef TINKER_TRACE_H
#define TINKER_TRACE_H
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static FILE *__tinker_trace_fp = NULL;
static int __tinker_trace_inited = 0;
static int __tinker_trace_count = 0;
static char __tinker_last_loop[160] = "";
static int __tinker_last_loop_count = 0;

static void __tinker_trace_esc(FILE *f, const char *s) {
    if (!s) { fputs("null", f); return; }
    for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
        if (*p == '\\') fputs("\\\\", f);
        else if (*p == '"') fputs("\\\"", f);
        else if (*p == '\n') fputs("\\n", f);
        else if (*p == '\r') fputs("\\r", f);
        else if (*p == '\t') fputs("\\t", f);
        else if (*p < 0x20) fputc(' ', f);
        else fputc(*p, f);
    }
}

static FILE *__tinker_trace_open(void);

static void __tinker_trace_flush_loop(void) {
    if (__tinker_last_loop_count > 0 && __tinker_last_loop[0] != '\0') {
        FILE *f = __tinker_trace_open();
        if (f && __tinker_trace_count < 2500) {
            __tinker_trace_count++;
            fputs("{\"ev\":\"loop\",\"msg\":\"", f);
            __tinker_trace_esc(f, __tinker_last_loop);
            fprintf(f, "\",\"count\":%d}\n", __tinker_last_loop_count);
            fflush(f);
        }
    }
    __tinker_last_loop[0] = '\0';
    __tinker_last_loop_count = 0;
}

static FILE *__tinker_trace_open(void) {
    if (!__tinker_trace_inited) {
        __tinker_trace_inited = 1;
        const char *path = getenv("TINKER_TRACE_FILE");
        if (path && path[0] != '\0') {
            __tinker_trace_fp = fopen(path, "a");
            atexit(__tinker_trace_flush_loop);
        }
    }
    return __tinker_trace_fp;
}

static void __tinker_trace_ev(const char *kind, const char *msg) {
    __tinker_trace_flush_loop();
    FILE *f = __tinker_trace_open();
    if (!f || __tinker_trace_count >= 2500) return;
    __tinker_trace_count++;
    fputs("{\"ev\":\"", f);
    __tinker_trace_esc(f, kind);
    fputs("\",\"msg\":\"", f);
    __tinker_trace_esc(f, msg);
    fputs("\"}\n", f);
    fflush(f);
}

static void __tinker_trace_loop(const char *hdr) {
    if (strcmp(__tinker_last_loop, hdr) == 0) {
        __tinker_last_loop_count++;
        return;
    }
    __tinker_trace_flush_loop();
    strncpy(__tinker_last_loop, hdr, sizeof(__tinker_last_loop) - 1);
    __tinker_last_loop[sizeof(__tinker_last_loop) - 1] = '\0';
    __tinker_last_loop_count = 1;
}
#endif
""".strip() + "\n"

_C_NON_FUNC_KW = frozenset({"if", "else", "for", "while", "switch", "do", "struct", "enum", "union", "typedef", "return"})


def instrument_c_source(source: str) -> str:
    """Inject clean `__tinker_trace_*` hooks into C functions, branches, and loops."""
    tokens = _scan_tokens(source, "c")
    insertions: list[tuple[int, str]] = []
    brace_depth = 0
    paren_depth = 0
    prev_delim = -1

    for kind, start, end in tokens:
        if kind == "paren_open":
            paren_depth += 1
            continue
        if kind == "paren_close":
            paren_depth = max(0, paren_depth - 1)
            continue
        if kind == "brace_open":
            if paren_depth > 0:
                brace_depth += 1
                prev_delim = start
                continue
            hdr = _header_before_brace(source, start, prev_delim)
            trimmed = hdr.strip()

            # Skip initializers (`= {`, `, {`, `( {`, `] {`, compound literals `) {` where inside parens is type)
            if not trimmed or trimmed.endswith(("=", ",", "(", "[", "]", ":")):
                brace_depth += 1
                prev_delim = start
                continue

            if re.search(r"\b(?:struct|enum|union)\b", trimmed) and "(" not in trimmed:
                brace_depth += 1
                prev_delim = start
                continue

            paren = _extract_balanced_parens_from_end(trimmed)
            if brace_depth == 0:
                if paren is not None:
                    before_p, _inside_p = paren
                    m_fn = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\s*$", before_p)
                    if m_fn and m_fn.group(1) not in _C_NON_FUNC_KW:
                        fn_name = m_fn.group(1)
                        insertions.append((end, f' __tinker_trace_ev("enter", "{_c_escape(fn_name)}");'))
            else:
                if re.search(r"(?:^|\b)else\s*$", trimmed):
                    insertions.append((end, ' __tinker_trace_ev("branch", "else");'))
                elif re.search(r"(?:^|\b)do\s*$", trimmed):
                    insertions.append((end, ' __tinker_trace_loop("do-while");'))
                elif paren is not None:
                    before_p, inside_p = paren
                    if re.search(r"(?:^|\b)else\s+if\s*$", before_p):
                        cond = _compact_ws(inside_p, 72)
                        insertions.append((end, f' __tinker_trace_ev("branch", "else if ({_c_escape(cond)}) -> true");'))
                    elif re.search(r"(?:^|\b)if\s*$", before_p):
                        cond = _compact_ws(inside_p, 72)
                        insertions.append((end, f' __tinker_trace_ev("branch", "if ({_c_escape(cond)}) -> true");'))
                    elif re.search(r"(?:^|\b)for\s*$", before_p):
                        cond = _compact_ws(inside_p, 72)
                        insertions.append((end, f' __tinker_trace_loop("for ({_c_escape(cond)})");'))
                    elif re.search(r"(?:^|\b)while\s*$", before_p):
                        cond = _compact_ws(inside_p, 72)
                        insertions.append((end, f' __tinker_trace_loop("while ({_c_escape(cond)})");'))

            brace_depth += 1
            prev_delim = start
        elif kind == "brace_close":
            brace_depth = max(0, brace_depth - 1)
            prev_delim = start
        elif kind == "semi":
            if paren_depth == 0:
                prev_delim = start

    return '#include "__tinker_trace.h"\n' + _apply_insertions(source, insertions)


# ---------------------------------------------------------------------------
# C++20 Instrumentor & Runtime Helper (inline globals for multi-TU safety)
# ---------------------------------------------------------------------------

CPP_TRACE_HEADER = r"""
#ifndef TINKER_CPP_TRACE_HPP
#define TINKER_CPP_TRACE_HPP
#include <concepts>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <string>
#include <type_traits>

namespace __tinker_rt {
inline std::FILE *trace_fp = nullptr;
inline int trace_inited = 0;
inline int trace_count = 0;
inline char last_loop[160] = "";
inline int last_loop_count = 0;

inline void esc(std::FILE *f, const char *s) {
    if (!s) { std::fputs("null", f); return; }
    for (const unsigned char *p = reinterpret_cast<const unsigned char *>(s); *p; ++p) {
        if (*p == '\\') std::fputs("\\\\", f);
        else if (*p == '"') std::fputs("\\\"", f);
        else if (*p == '\n') std::fputs("\\n", f);
        else if (*p == '\r') std::fputs("\\r", f);
        else if (*p == '\t') std::fputs("\\t", f);
        else if (*p < 0x20) std::fputc(' ', f);
        else std::fputc(*p, f);
    }
}

inline std::FILE *open_fp();

inline void flush_loop() {
    if (last_loop_count > 0 && last_loop[0] != '\0') {
        std::FILE *f = open_fp();
        if (f && trace_count < 2500) {
            ++trace_count;
            std::fputs("{\"ev\":\"loop\",\"msg\":\"", f);
            esc(f, last_loop);
            std::fprintf(f, "\",\"count\":%d}\n", last_loop_count);
            std::fflush(f);
        }
    }
    last_loop[0] = '\0';
    last_loop_count = 0;
}

inline std::FILE *open_fp() {
    if (!trace_inited) {
        trace_inited = 1;
        const char *path = std::getenv("TINKER_TRACE_FILE");
        if (path && path[0] != '\0') {
            trace_fp = std::fopen(path, "a");
            std::atexit(flush_loop);
        }
    }
    return trace_fp;
}

inline void ev(const char *kind, const char *msg) {
    flush_loop();
    std::FILE *f = open_fp();
    if (!f || trace_count >= 2500) return;
    ++trace_count;
    std::fputs("{\"ev\":\"", f);
    esc(f, kind);
    std::fputs("\",\"msg\":\"", f);
    esc(f, msg);
    std::fputs("\"}\n", f);
    std::fflush(f);
}

inline void loop_iter(const char *hdr) {
    if (std::strcmp(last_loop, hdr) == 0) {
        ++last_loop_count;
        return;
    }
    flush_loop();
    std::strncpy(last_loop, hdr, sizeof(last_loop) - 1);
    last_loop[sizeof(last_loop) - 1] = '\0';
    last_loop_count = 1;
}

template <typename T>
inline void caught(const T &ex, const char *label) {
    if constexpr (std::derived_from<std::decay_t<T>, std::exception>) {
        std::string msg = std::string(label) + ": " + ex.what();
        ev("catch", msg.c_str());
    } else {
        ev("catch", label);
    }
}
} // namespace __tinker_rt
#endif
""".strip() + "\n"

_CPP_NON_FUNC_KW = frozenset({
    "if", "else", "for", "while", "switch", "do", "struct", "class", "enum", "union",
    "typedef", "return", "try", "catch", "namespace", "using", "new", "delete", "throw",
    "co_return", "co_yield", "requires", "decltype", "sizeof", "alignof", "noexcept",
})
_CPP_SCOPE_DECL_RE = re.compile(
    r"\b(class|struct|enum\s+class|enum|union|namespace)\s+(?:final\s+)?([A-Za-z_][A-Za-z0-9_]*)\b"
)


def _strip_cpp_ctor_init_list(hdr: str) -> str:
    """Strip constructor member-initializer list `: a(x), b(y)` after closing `)` at paren depth 0."""
    depth = 0
    angle = 0
    seen_paren_close = False
    i = 0
    n = len(hdr)
    while i < n:
        ch = hdr[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
            if depth == 0:
                seen_paren_close = True
        elif ch == "<" and depth == 0:
            angle += 1
        elif ch == ">" and depth == 0 and angle > 0:
            angle -= 1
        elif ch == ":" and depth == 0 and angle == 0 and seen_paren_close:
            prev_c = hdr[i - 1] if i > 0 else ""
            next_c = hdr[i + 1] if i + 1 < n else ""
            if prev_c != ":" and next_c != ":":
                return hdr[:i].rstrip()
        i += 1
    return hdr


def _strip_cpp_fn_qualifiers(hdr: str) -> str:
    """Strip trailing C++ method qualifiers (`const`, `noexcept(...)`, `override`, `final`, `-> Ret`)."""
    s = _strip_cpp_ctor_init_list(hdr).rstrip()
    # Remove trailing `-> ReturnType` if present at paren depth 0
    # Iteratively strip trailing qualifiers after final `)`
    changed = True
    while changed:
        changed = False
        m_trail = re.search(
            r"\)\s*(?:const|volatile|mutable|override|final|&|&&|noexcept(?:\s*\([^)]*\))?|\s*->\s*[^({;]+)+\s*$",
            s,
        )
        if m_trail:
            s = s[: m_trail.start() + 1].rstrip()
            changed = True
    return s


def instrument_cpp_source(source: str) -> str:
    """Inject clean `__tinker_rt::*` hooks into C++20 functions, methods, ctors, dtors, branches, loops, try/catch."""
    tokens = _scan_tokens(source, "cpp")
    insertions: list[tuple[int, str]] = []
    brace_depth = 0
    paren_depth = 0
    prev_delim = -1
    # Stack of (brace_depth_inside, kind, name) for class/struct/namespace/enum/union
    scope_stack: list[tuple[int, str, str]] = []
    # Stack of brace_depth_inside for active function/method/ctor/dtor bodies
    fn_depth_stack: list[int] = []

    for kind, start, end in tokens:
        if kind == "paren_open":
            paren_depth += 1
            continue
        if kind == "paren_close":
            paren_depth = max(0, paren_depth - 1)
            continue
        if kind == "brace_open":
            if paren_depth > 0:
                brace_depth += 1
                prev_delim = start
                continue
            hdr = _header_before_brace(source, start, prev_delim)
            trimmed = hdr.strip()
            in_fn = len(fn_depth_stack) > 0

            # Skip initializers (`= {`, `, {`, `( {`, `[ {`, `] {`, `-> {`)
            if not trimmed or trimmed.endswith(("=", ",", "(", "[", "]", "->")):
                brace_depth += 1
                prev_delim = start
                continue

            if not in_fn:
                # Check for namespace / class / struct / enum / union declaration
                # Must not be a function whose return/param type contains `struct Foo`
                m_scope = _CPP_SCOPE_DECL_RE.search(trimmed)
                is_type_scope = False
                if m_scope:
                    before_kw = trimmed[: m_scope.start()].strip()
                    after_name = trimmed[m_scope.end() :].strip()
                    # A class/struct/namespace def does not have `(` before its name unless inside template<...>
                    if "(" not in after_name and "(" not in before_kw:
                        is_type_scope = True
                if is_type_scope and m_scope is not None:
                    brace_depth += 1
                    skind = m_scope.group(1).split()[0]
                    sname = m_scope.group(2)
                    scope_stack.append((brace_depth, skind, sname))
                    prev_delim = start
                    continue
                # Anonymous namespace `namespace {` or `extern "C" {`
                if re.search(r"(?:^|\b)(?:namespace|extern\s+\"[^\"]+\")\s*$", trimmed):
                    brace_depth += 1
                    scope_stack.append((brace_depth, "namespace", ""))
                    prev_delim = start
                    continue

                # Skip constexpr / consteval functions (including uppercase CONSTEXPR macros)
                if re.search(r"\b(?:constexpr|consteval|[A-Z0-9_]*CONSTEXPR[A-Z0-9_]*)\b", trimmed):
                    brace_depth += 1
                    fn_depth_stack.append(brace_depth)
                    prev_delim = start
                    continue

                # Skip lambdas at namespace/class initializer scope (`[...] (...) {`)
                if re.search(r"\]\s*(?:<[^>]*>)?\s*\(", trimmed):
                    brace_depth += 1
                    fn_depth_stack.append(brace_depth)
                    prev_delim = start
                    continue

                cleaned_hdr = _strip_cpp_fn_qualifiers(trimmed)
                paren = _extract_balanced_parens_from_end(cleaned_hdr)
                if paren is not None:
                    before_p, _inside_p = paren
                    # Match operator overloads, destructors (~Name), qualified (A::B), or regular identifiers
                    m_op = re.search(r"(operator\s*(?:\(\)|\[\]|[^\s(]+))\s*$", before_p)
                    m_fn = re.search(r"((?:[A-Za-z_][A-Za-z0-9_]*::)*~?[A-Za-z_][A-Za-z0-9_]*)\s*$", before_p)
                    fn_raw = m_op.group(1) if m_op else (m_fn.group(1) if m_fn else "")
                    base_name = fn_raw.split("::")[-1] if fn_raw else ""
                    if fn_raw and base_name not in _CPP_NON_FUNC_KW and not before_p.rstrip().endswith((":", "?")):
                        # Qualify with enclosing class/struct if inside one
                        enclosing_cls = ""
                        for _d, sk, sn in reversed(scope_stack):
                            if sk in ("class", "struct") and sn:
                                enclosing_cls = sn
                                break
                        label = (
                            f"{enclosing_cls}::{fn_raw}"
                            if (enclosing_cls and "::" not in fn_raw)
                            else fn_raw
                        )
                        if base_name.startswith("~"):
                            ev_kind = "dtor"
                        elif enclosing_cls and base_name == enclosing_cls:
                            ev_kind = "ctor"
                        else:
                            ev_kind = "enter"
                        insertions.append((end, f' __tinker_rt::ev("{ev_kind}", "{_c_escape(label)}");'))
                        brace_depth += 1
                        fn_depth_stack.append(brace_depth)
                        prev_delim = start
                        continue

                brace_depth += 1
                prev_delim = start
                continue

            # Inside a function body (`in_fn == True`): only instrument control-flow blocks
            if re.search(r"(?:^|\b)else\s*$", trimmed):
                insertions.append((end, ' __tinker_rt::ev("branch", "else");'))
            elif re.search(r"(?:^|\b)try\s*$", trimmed):
                insertions.append((end, ' __tinker_rt::ev("try", "try");'))
            elif re.search(r"(?:^|\b)do\s*$", trimmed):
                insertions.append((end, ' __tinker_rt::loop_iter("do-while");'))
            else:
                paren = _extract_balanced_parens_from_end(trimmed)
                if paren is not None:
                    before_p, inside_p = paren
                    if re.search(r"(?:^|\b)else\s+if(?:\s+constexpr)?\s*$", before_p):
                        cond = _compact_ws(inside_p, 72)
                        insertions.append((end, f' __tinker_rt::ev("branch", "else if ({_c_escape(cond)}) -> true");'))
                    elif re.search(r"(?:^|\b)if(?:\s+constexpr)?\s*$", before_p):
                        cond = _compact_ws(inside_p, 72)
                        insertions.append((end, f' __tinker_rt::ev("branch", "if ({_c_escape(cond)}) -> true");'))
                    elif re.search(r"(?:^|\b)for\s*$", before_p):
                        cond = _compact_ws(inside_p, 72)
                        insertions.append((end, f' __tinker_rt::loop_iter("for ({_c_escape(cond)})");'))
                    elif re.search(r"(?:^|\b)while\s*$", before_p):
                        cond = _compact_ws(inside_p, 72)
                        insertions.append((end, f' __tinker_rt::loop_iter("while ({_c_escape(cond)})");'))
                    elif re.search(r"(?:^|\b)catch\s*$", before_p):
                        inside_clean = inside_p.strip()
                        if inside_clean == "...":
                            insertions.append((end, ' __tinker_rt::ev("catch", "...");'))
                        else:
                            m_var = re.search(r"([A-Za-z_][A-Za-z0-9_]*)\s*$", inside_clean)
                            ex_var = m_var.group(1) if m_var else ""
                            type_part = _compact_ws(inside_clean[: m_var.start()].strip(), 56) if m_var else _compact_ws(inside_clean, 56)
                            if ex_var and type_part and ex_var not in ("int", "double", "char", "bool", "long", "short", "const", "auto", "exception"):
                                insertions.append((end, f' __tinker_rt::caught({ex_var}, "{_c_escape(type_part)}");'))
                            else:
                                insertions.append((end, f' __tinker_rt::ev("catch", "{_c_escape(_compact_ws(inside_clean, 64))}");'))

            brace_depth += 1
            prev_delim = start
        elif kind == "brace_close":
            if fn_depth_stack and brace_depth == fn_depth_stack[-1]:
                fn_depth_stack.pop()
            if scope_stack and brace_depth == scope_stack[-1][0]:
                scope_stack.pop()
            brace_depth = max(0, brace_depth - 1)
            prev_delim = start
        elif kind == "semi":
            if paren_depth == 0:
                prev_delim = start

    return '#include "__tinker_trace.hpp"\n' + _apply_insertions(source, insertions)


# ---------------------------------------------------------------------------
# Bash / Shell + AWK + jq Deterministic DEBUG-Trap Semantic Tracer
# ---------------------------------------------------------------------------

BASH_TRACE_ENV_SCRIPT = r"""
unset BASH_ENV
__tinker_tr_cnt=0
__tinker_tr_dbg() {
  local __rc=$?
  local __fn="${FUNCNAME[1]:-main}"
  local __ln="${BASH_LINENO[0]:-0}"
  local __cmd="${BASH_COMMAND:-}"
  if [[ "$__fn" == __tinker_tr_* || "$__cmd" == *__tinker_tr_* ]]; then return 0; fi
  if (( __tinker_tr_cnt >= 2500 )); then return 0; fi
  __tinker_tr_cnt=$((__tinker_tr_cnt + 1))
  if [[ -n "${TINKER_TRACE_FD:-}" ]]; then
    printf '%s\t%s\t%s\t%s\n' "$__fn" "$__ln" "$__rc" "${__cmd//$'\n'/ }" >&"${TINKER_TRACE_FD}" 2>/dev/null || true
  fi
  return 0
}
set -T
trap __tinker_tr_dbg DEBUG
""".strip() + "\n"


def parse_bash_raw_trace_to_jsonl(raw_tsv: str) -> str:
    """Convert raw Bash DEBUG-trap TSV lines (`fn\\tlineno\\tprev_rc\\tcmd`) into JSONL trace events."""
    events: list[dict[str, Any]] = []
    cur_fn = "main"
    last_cmd_key: str | None = None
    last_cmd_count = 0

    def _flush_cmd() -> None:
        nonlocal last_cmd_key, last_cmd_count
        if last_cmd_key is not None and last_cmd_count > 0:
            if last_cmd_count > 1:
                events.append({"ev": "loop", "msg": last_cmd_key, "count": last_cmd_count})
            else:
                events.append({"ev": "cmd", "msg": last_cmd_key})
        last_cmd_key = None
        last_cmd_count = 0

    for line in raw_tsv.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 3)
        if len(parts) != 4:
            continue
        fn, _lineno, prev_rc_str, cmd_raw = parts
        cmd = _compact_ws(cmd_raw, 96)
        if not cmd or any(tok in cmd for tok in ("__tinker_tr_", "TINKER_TRACE_FD", "BASH_ENV", "trap __tinker_tr_")):
            continue
        if fn == "source" and cmd.startswith("trap "):
            continue

        try:
            prev_rc = int(prev_rc_str)
        except ValueError:
            prev_rc = 0

        if prev_rc != 0:
            _flush_cmd()
            events.append({"ev": "rc", "msg": f"prev_exit={prev_rc}"})

        if fn != cur_fn:
            cur_fn = fn
            if fn not in ("main", "source"):
                _flush_cmd()
                events.append({"ev": "enter", "msg": fn})

        if cmd == last_cmd_key:
            last_cmd_count += 1
        else:
            _flush_cmd()
            last_cmd_key = cmd
            last_cmd_count = 1

    _flush_cmd()
    return "\n".join(json.dumps(ev, ensure_ascii=False, separators=(",", ":")) for ev in events) + ("\n" if events else "")


# ---------------------------------------------------------------------------
# Perl Built-In DB::DB Semantic Tracer (`Devel::TinkerTrace`)
# ---------------------------------------------------------------------------

PERL_TRACE_MODULE = r"""
package DB;
use strict;

my $TFH;
my $EVENT_COUNT = 0;
my $MAX_EVENTS = 2500;
my @CALL_STACK = ();
my $LAST_LOOP_KEY = undef;
my $LAST_LOOP_COUNT = 0;
my $LAST_CAP = "";
my $LAST_ERR = "";
my %SEEN_LINE = ();

BEGIN {
    $^P |= 0x400;
    if (defined $ENV{TINKER_TRACE_FILE} && length $ENV{TINKER_TRACE_FILE}) {
        open($TFH, ">>:raw", $ENV{TINKER_TRACE_FILE});
    }
}

sub _esc {
    my ($s) = @_;
    $s = "" unless defined $s;
    $s =~ s/\\/\\\\/g;
    $s =~ s/"/\\"/g;
    $s =~ s/\n/\\n/g;
    $s =~ s/\r/\\r/g;
    $s =~ s/\t/\\t/g;
    $s =~ s/[\x00-\x1f]/ /g;
    return $s;
}

sub _compact {
    my ($s, $lim) = @_;
    $lim ||= 88;
    $s = "" unless defined $s;
    $s =~ s/^\s+|\s+$//g;
    $s =~ s/\s+/ /g;
    $s =~ s/\s+at\s+\S+\s+line\s+\d+\.?\s*$//;
    if (length($s) > $lim) {
        $s = substr($s, 0, $lim - 3) . "...";
    }
    return $s;
}

sub tinker_flush_loop {
    return unless $TFH;
    if (defined $LAST_LOOP_KEY && $LAST_LOOP_COUNT > 0) {
        if ($EVENT_COUNT < $MAX_EVENTS) {
            $EVENT_COUNT++;
            my $line = '{"ev":"loop","msg":"' . _esc($LAST_LOOP_KEY) . '","count":' . $LAST_LOOP_COUNT . "}\n";
            syswrite($TFH, $line);
        }
    }
    $LAST_LOOP_KEY = undef;
    $LAST_LOOP_COUNT = 0;
}

sub _emit {
    my ($ev, $msg) = @_;
    return unless $TFH;
    tinker_flush_loop();
    return if $EVENT_COUNT >= $MAX_EVENTS;
    $EVENT_COUNT++;
    my $line = '{"ev":"' . _esc($ev) . '","msg":"' . _esc($msg) . "\"}\n";
    syswrite($TFH, $line);
}

sub tinker_emit_io {
    my ($msg) = @_;
    _emit("io", _compact($msg, 88));
}

sub _is_ignored_file {
    my ($file) = @_;
    return 1 unless defined $file;
    return 1 if $file =~ m{^/usr/|^/lib/|Devel/TinkerTrace\.pm$|(?:/|^)Host\.pm$|__tinker_perl_harness\.pl$|^\(eval};
    return 0;
}

sub DB {
    return unless $TFH;
    return if $EVENT_COUNT >= $MAX_EVENTS;

    # Capture caller regex matches and eval error BEFORE running any regex in DB::DB
    my $c1 = defined($1) ? "$1" : undef;
    my $c2 = defined($2) ? "$2" : undef;
    my $c3 = defined($3) ? "$3" : undef;
    my $raw_err = "";
    if (defined $@ && $@ ne "") {
        $raw_err = ref($@) ? ref($@) : "$@";
    }

    local ($!, $^E, $?, $_, $,, $\);

    my ($pkg, $file, $line) = caller(0);
    return if _is_ignored_file($file);

    # Compute current user call-stack frames
    my @frames = ();
    my $d = 1;
    while (my @c = caller($d)) {
        my ($cf, $csub) = ($c[1], $c[3]);
        if (defined $csub && $csub ne "(eval)" && $csub !~ /^DB::/ && $csub !~ /::(?:BEGIN|END|INIT|CHECK|UNITCHECK)$/ && !_is_ignored_file($cf)) {
            unshift @frames, $csub;
        }
        $d++;
        last if $d > 40;
    }

    # Emit ret / enter transitions by diffing @CALL_STACK vs @frames
    my $common = 0;
    while ($common < scalar(@CALL_STACK) && $common < scalar(@frames) && $CALL_STACK[$common] eq $frames[$common]) {
        $common++;
    }
    while (scalar(@CALL_STACK) > $common) {
        my $left = pop @CALL_STACK;
        _emit("ret", $left);
    }
    for (my $i = $common; $i < scalar(@frames); $i++) {
        push @CALL_STACK, $frames[$i];
        _emit("enter", $frames[$i]);
    }

    # Emit eval error transitions
    my $norm_err = _compact($raw_err, 80);
    if ($norm_err ne $LAST_ERR) {
        $LAST_ERR = $norm_err;
        if ($norm_err ne "") {
            _emit("catch", "eval: $norm_err");
        }
    }

    # Emit regex capture transitions
    my @caps = ();
    push @caps, '$1=' . _compact($c1, 28) if defined $c1;
    push @caps, '$2=' . _compact($c2, 28) if defined $c2;
    push @caps, '$3=' . _compact($c3, 24) if defined $c3;
    my $cap_str = join(" ", @caps);
    if ($cap_str ne $LAST_CAP) {
        $LAST_CAP = $cap_str;
        if ($cap_str ne "") {
            _emit("regex", $cap_str);
        }
    }

    # Inspect source line for branch & loop checkpoints
    my $lines_ref;
    { no strict "refs"; $lines_ref = \@{"main::_<$file"}; }
    my $src = ($lines_ref && defined $lines_ref->[$line]) ? _compact($lines_ref->[$line], 80) : "";
    return unless length($src);

    my $loc_key = "L$line: $src";
    if ($src =~ /^(?:for|foreach|while|until)\b/) {
        if (defined $LAST_LOOP_KEY && $LAST_LOOP_KEY eq $loc_key) {
            $LAST_LOOP_COUNT++;
        } else {
            tinker_flush_loop();
            $LAST_LOOP_KEY = $loc_key;
            $LAST_LOOP_COUNT = 1;
        }
        return;
    }

    if ($src =~ /^(?:if|elsif|unless|when)\b/) {
        _emit("branch", $loc_key);
        return;
    }

    # Collapse repeated non-header loop body hits cleanly
    my $hit = ++$SEEN_LINE{"$file:$line"};
    if ($hit > 1 && defined $LAST_LOOP_KEY) {
        $LAST_LOOP_COUNT++;
    }
}

END {
    tinker_flush_loop();
    while (@CALL_STACK) {
        my $left = pop @CALL_STACK;
        _emit("ret", $left);
    }
}

1;
""".strip() + "\n"


# ---------------------------------------------------------------------------
# Causal Succinct Trace Renderer
# ---------------------------------------------------------------------------

_FORBIDDEN_TRACE_SUBSTRINGS = (
    "__TinkerTrace",
    "__tinker_trace",
    "__tinker_rt",
    "__tinker_tr_",
    "__TinkerHarness",
    "__tinker_perl_harness",
    "Devel::TinkerTrace",
    "TinkerTrace",
    "TINKER_TRACE_FILE",
    "TINKER_TRACE_FD",
    "TINKER_HOST_",
)


def parse_trace_turns(
    raw_trace_text: str,
    *,
    num_turns: int,
    trace_format: str = "compact",
    max_lines_per_turn: int | None = None,
) -> list[list[str]]:
    """Parse raw JSONL trace events into causally partitioned succinct trace turns.

    `turn_split` markers partition events so turn `k` contains ONLY events that
    occurred strictly before external call `k` (and final turn contains events
    after the last external call).
    """
    if trace_format == "actions-only":
        return [[] for _ in range(num_turns)]

    limit = max_lines_per_turn if max_lines_per_turn is not None else (36 if trace_format == "compact" else 80)
    buckets: list[list[str]] = [[]]

    for raw_line in raw_trace_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        ev = obj.get("ev")
        if ev == "turn_split":
            buckets.append([])
            continue
        msg = str(obj.get("msg") or "").strip()
        if not msg or any(bad in msg for bad in _FORBIDDEN_TRACE_SUBSTRINGS):
            continue
        if ev == "enter":
            formatted = f"call {msg}"
        elif ev == "ret":
            formatted = f"return {msg}"
        elif ev == "regex":
            formatted = f"regex {msg}"
        elif ev == "ctor":
            formatted = f"ctor {msg}"
        elif ev == "dtor":
            formatted = f"dtor {msg}"
        elif ev == "branch":
            formatted = f"branch {msg}"
        elif ev == "loop":
            cnt = int(obj.get("count", 1))
            formatted = f"loop {msg} x{cnt}" if cnt > 1 else f"loop {msg}"
        elif ev == "catch":
            formatted = f"catch {msg}"
        elif ev == "try":
            formatted = "enter try"
        elif ev == "finally":
            formatted = "enter finally"
        elif ev == "cmd":
            formatted = f"cmd {msg}"
        elif ev == "rc":
            formatted = f"rc {msg}"
        elif ev == "io":
            formatted = f"io {msg}"
        elif ev == "state":
            formatted = f"state {msg}"
        elif ev == "panic":
            formatted = f"panic {msg}"
        else:
            formatted = f"{ev}: {msg}" if ev else msg

        cur = buckets[-1]
        # Collapse identical consecutive lines for succinctness
        if cur and cur[-1] == formatted:
            continue
        if len(cur) < limit:
            cur.append(formatted)

    # Align bucket count to exact num_turns
    while len(buckets) < num_turns:
        buckets.append([])
    if len(buckets) > num_turns:
        overflow: list[str] = []
        for extra in buckets[num_turns - 1 :]:
            overflow.extend(extra)
        buckets = buckets[: num_turns - 1] + [overflow[:limit]]

    return buckets


__all__ = [
    "BASH_TRACE_ENV_SCRIPT",
    "CPP_TRACE_HEADER",
    "C_TRACE_HEADER",
    "JAVA_TRACE_HELPER_CLASS",
    "PERL_TRACE_MODULE",
    "RUST_TRACE_MODULE",
    "instrument_c_source",
    "instrument_cpp_source",
    "instrument_java_source",
    "instrument_rust_source",
    "parse_bash_raw_trace_to_jsonl",
    "parse_trace_turns",
]
