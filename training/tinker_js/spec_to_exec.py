"""Wave 18: Natural Language Task Spec -> Structured Pseudocode Plan -> Live Verified Execution.

Core capabilities:
1. Deterministic Real-OSS AST -> Structured Pseudocode translator:
   - Python (`ast`)
   - JavaScript / TypeScript (`acorn` + `typescript` via `tools/ast-to-pseudocode.mjs`, with lexical fallback)
   - Compiled / polyglot fallback (C, C++, Java, Rust, WASM, SQL, Bash, Perl, Lua, Zig, etc.)
2. Credible Natural Language Specification extractor with Family-Shared Anti-Cheat Invariant:
   - Strictly derives the NL behavioral spec ONLY from source code + declared tools + docstrings
     (NEVER from concrete test `args`, `argv`, `stdin`, `initialWorld`, `fixture` responses, or outcomes).
   - Every counterfactual variant sharing a `family` or `sourceHash` receives the byte-identical NL spec body.
   - Optional offline family-shared distiller via `thinkingmachines/Inkling-2-Mini:peft:65536:free`.
   - Programmatic anti-cheat leakage auditor ensuring ZERO source code in student prompts.
3. Conversation & SFT/RL row builder emitting 100% flat semantic completions (`{"kind":"return"|"throw","value":...}`
   or `{"kind":"cli",...}`) while preserving the full underlying `task` for live ground-truth bridge grading.
4. Privileged Hidden-Source OPSD teacher prompt builder (`<source_oracle>` with hidden real-OSS source,
   pseudocode plan, and compact reference trace).
"""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Callable, Mapping, Sequence
import warnings


REPO_ROOT = Path(__file__).resolve().parents[2]
JS_AST_HELPER = REPO_ROOT / "tools" / "ast-to-pseudocode.mjs"
DEFAULT_DISTILL_MODEL = "thinkingmachines/Inkling-2-Mini:peft:65536:free"

CODE_BROWSE_TOOLS: frozenset[str] = frozenset({
    "code.load",
    "code.search",
    "code.list",
    "code.outline",
    "code.imports",
    "context.handover",
})

SIDE_EFFECT_PREFIXES: tuple[str, ...] = (
    "fs.", "http.", "kv.", "env.", "platform.", "console.", "browser.", "dom.",
    "db.", "sql.", "proc.", "process.", "net.", "os.", "pathlib.", "urllib.",
    "requests.", "subprocess.", "sqlite3.", "shutil.", "tempfile.", "socket.",
    "sys.stdout", "sys.stderr", "sys.stdin", "fetch", "open", "print",
)

SYNTHETIC_ORIGINS: frozenset[str] = frozenset({
    "authored-hard-effectful",
    "authored-effectful-workflow",
    "authored-long-program",
    "authored-hard-task",
    "synthetic",
    "synthetic-toy",
})

SYNTHETIC_FAMILY_PREFIXES: tuple[str, ...] = (
    "authored-",
    "synthetic-",
    "toy-",
    "w4js-search",
    "w4py-search",
    "w6js-search",
    "w6py-search",
    "w6js-alias",
    "w6py-alias",
    "frontend/",
    "lc65k-fe",
)

SPEC_TO_EXEC_SYSTEM_PROMPT = (
    "Execute the task described in the Natural Language Task Specification directly and accurately.\n"
    "- You are NOT given source code; rely strictly on the specification, runtime inputs, initial world state, "
    "and declared tools.\n"
    "- Inside your reasoning, first plan the execution step-by-step as concise structured pseudocode under a "
    "`### Pseudocode Plan` heading (capturing branches, loops, state updates, error checks, and every external "
    "tool/side-effect call), then track execution state under `### Execution` as tool observations arrive.\n"
    "- Invoke all required external side-effect tools in valid causal order using only declared tools; never "
    "invoke undeclared tools or external shells.\n"
    "- When execution finishes, end with exactly one fenced JSON completion object:\n"
    "  - For function calls: `{\"kind\":\"return\",\"value\":...}` or `{\"kind\":\"throw\",\"value\":...}` "
    "(flat semantic JSON value, no `$ref`).\n"
    "  - For CLI invocations: `{\"kind\":\"cli\",\"exitCode\":0,\"stdout\":\"...\",\"stderr\":\"...\"}`."
)

SPEC_SECTION_HEADER = "### Task Specification"


# ---------------------------------------------------------------------------
# Basic provenance & source extraction helpers
# ---------------------------------------------------------------------------

def normalize_language(row_or_task: Mapping[str, Any]) -> str:
    task = row_or_task.get("task") if isinstance(row_or_task.get("task"), Mapping) else row_or_task
    meta = {
        **(task.get("metadata") if isinstance(task.get("metadata"), Mapping) else {}),
        **(row_or_task.get("metadata") if isinstance(row_or_task.get("metadata"), Mapping) else {}),
    }
    raw = (
        row_or_task.get("language")
        or task.get("language")
        or meta.get("language")
        or "js"
    )
    lang = str(raw).strip().lower()
    aliases = {
        "javascript": "js",
        "typescript": "ts",
        "python": "py",
        "python3": "py",
        "c++": "cpp",
        "rs": "rust",
    }
    return aliases.get(lang, lang or "js")


def is_real_oss_row(row: Mapping[str, Any]) -> bool:
    """Strictly allow real open-source programs only; exclude authored/synthetic rows."""
    task = row.get("task") if isinstance(row.get("task"), Mapping) else {}
    meta = {
        **(task.get("metadata") if isinstance(task.get("metadata"), Mapping) else {}),
        **(row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}),
    }
    origin = str(meta.get("sourceOrigin") or task.get("sourceOrigin") or "").strip().lower()
    if origin in SYNTHETIC_ORIGINS or origin.startswith("authored-") or origin.startswith("synthetic"):
        return False
    if meta.get("synthetic") is True or meta.get("real_oss") is False:
        return False
    family = str(row.get("family") or task.get("family") or "").strip().lower()
    row_id = str(row.get("id") or task.get("id") or "").strip().lower()
    if any(family.startswith(p) or row_id.startswith(p) for p in SYNTHETIC_FAMILY_PREFIXES):
        return False
    if "authored" in family or "synthetic" in family:
        return False
    # Require positive OSS provenance signal when sourceOrigin is missing/unknown.
    if not origin or origin == "unknown":
        has_oss_marker = bool(
            meta.get("real_oss") is True
            or meta.get("repo")
            or meta.get("repository")
            or meta.get("package")
            or meta.get("github")
            or meta.get("upstreamSymbol")
            or str(meta.get("origin") or "").startswith(("github:", "playwright-core/", "npm:", "pypi:"))
            or "oss" in family
            or "real-webp" in family
            or "real-oss" in (meta.get("features") or [])
            or any(family.startswith(p) for p in ("multifile-js/", "lc65k-oss/", "stateful-oss-", "w4py-cli-", "w4js-cli-", "wave12a-oss-", "wave14-osswasm-"))
        )
        if not has_oss_marker:
            return False
    return True


def extract_source_text(task: Mapping[str, Any], *, prefer_entry_file: bool = True) -> str:
    """Return primary source code text for a single-file or multi-file task."""
    src = task.get("source")
    if isinstance(src, str) and src.strip():
        return src
    if isinstance(src, Mapping):
        files = src
    elif isinstance(task.get("files"), Mapping):
        files = task["files"]
    else:
        return ""
    entry_file = task.get("entryFile")
    parts: list[str] = []
    if prefer_entry_file and isinstance(entry_file, str) and entry_file in files:
        content = files[entry_file]
        if isinstance(content, str) and content.strip():
            parts.append(content)
    for fname in sorted(files.keys()):
        if prefer_entry_file and fname == entry_file:
            continue
        content = files[fname]
        if isinstance(content, str) and content.strip():
            parts.append(f"// file: {fname}\n{content}" if len(files) > 1 else content)
    return "\n\n".join(parts)


def is_spec_to_exec_row(row_or_task: Mapping[str, Any] | None) -> bool:
    """Return True if a row or task is marked as `spec_to_exec`."""
    if not isinstance(row_or_task, Mapping):
        return False
    meta = row_or_task.get("metadata") if isinstance(row_or_task.get("metadata"), Mapping) else {}
    task = row_or_task.get("task") if isinstance(row_or_task.get("task"), Mapping) else {}
    task_meta = task.get("metadata") if isinstance(task.get("metadata"), Mapping) else {}
    if meta.get("taskMode") == "spec_to_exec" or task_meta.get("taskMode") == "spec_to_exec":
        return True
    if bool(meta.get("specToExec")) or bool(task_meta.get("specToExec")):
        return True
    if row_or_task.get("taskMode") == "spec_to_exec" or task.get("taskMode") == "spec_to_exec":
        return True
    return False


def spec_hash(spec_body: str) -> str:
    normalized = str(spec_body).replace("\r\n", "\n").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _clip_middle(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    marker = "\n... (truncated) ...\n"
    keep = max(64, max_chars - len(marker))
    head = keep // 2
    tail = keep - head
    return text[:head].rstrip() + marker + text[-tail:].lstrip()


def _compact_inline(text: str, max_len: int = 120) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(s) <= max_len:
        return s
    return s[: max_len - 3] + "..."


def _is_side_effect_callee(callee: str, declared_tools: set[str]) -> bool:
    if not callee:
        return False
    if callee in declared_tools:
        return True
    return any(
        callee == p.rstrip(".") or callee.startswith(p) or ("." + p) in callee
        for p in SIDE_EFFECT_PREFIXES
    )


# ---------------------------------------------------------------------------
# 1. Deterministic Real-OSS AST -> Structured Pseudocode Translator
# ---------------------------------------------------------------------------

def _py_expr(node: ast.AST | None, max_len: int = 110) -> str:
    if node is None:
        return ""
    try:
        return _compact_inline(ast.unparse(node), max_len)
    except Exception:
        return type(node).__name__


def _py_walk_stmts(
    stmts: Sequence[ast.stmt],
    lines: list[str],
    indent: int,
    declared_tools: set[str],
    max_lines: int,
) -> None:
    pad = "  " * indent

    def push(text: str) -> None:
        if len(lines) < max_lines:
            lines.append(pad + text)

    for stmt in stmts:
        if len(lines) >= max_lines:
            return
        if isinstance(stmt, (ast.Import, ast.ImportFrom, ast.Pass)):
            continue
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args_str = _py_expr(stmt.args, 90)
            pref = "ASYNC PROCEDURE" if isinstance(stmt, ast.AsyncFunctionDef) else "PROCEDURE"
            push(f"{pref} {stmt.name}({args_str}):")
            body = list(stmt.body)
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                body = body[1:]
            _py_walk_stmts(body, lines, indent + 1, declared_tools, max_lines)
        elif isinstance(stmt, ast.ClassDef):
            bases = ", ".join(_py_expr(b, 40) for b in stmt.bases)
            push(f"CLASS {stmt.name}" + (f"({bases}):" if bases else ":"))
            body = list(stmt.body)
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                body = body[1:]
            _py_walk_stmts(body, lines, indent + 1, declared_tools, max_lines)
        elif isinstance(stmt, ast.Assign):
            targets = " = ".join(_py_expr(t, 60) for t in stmt.targets)
            rhs = _py_expr(stmt.value, 110)
            val = stmt.value.value if isinstance(stmt.value, ast.Await) else stmt.value
            if isinstance(val, ast.Call) and _is_side_effect_callee(_py_expr(val.func, 60), declared_tools):
                push(f"SET {targets} = CALL {rhs}")
            else:
                push(f"SET {targets} = {rhs}")
        elif isinstance(stmt, ast.AnnAssign):
            target = _py_expr(stmt.target, 60)
            if stmt.value is not None:
                rhs = _py_expr(stmt.value, 110)
                val = stmt.value.value if isinstance(stmt.value, ast.Await) else stmt.value
                if isinstance(val, ast.Call) and _is_side_effect_callee(_py_expr(val.func, 60), declared_tools):
                    push(f"SET {target} = CALL {rhs}")
                else:
                    push(f"SET {target} = {rhs}")
        elif isinstance(stmt, ast.AugAssign):
            op_map = {
                ast.Add: "+=", ast.Sub: "-=", ast.Mult: "*=", ast.Div: "/=",
                ast.FloorDiv: "//=", ast.Mod: "%=", ast.BitOr: "|=",
                ast.BitAnd: "&=", ast.BitXor: "^=", ast.LShift: "<<=", ast.RShift: ">>=",
            }
            op = op_map.get(type(stmt.op), "op=")
            push(f"UPDATE {_py_expr(stmt.target, 60)} {op} {_py_expr(stmt.value, 90)}")
        elif isinstance(stmt, ast.If):
            push(f"IF {_py_expr(stmt.test, 100)}:")
            _py_walk_stmts(stmt.body, lines, indent + 1, declared_tools, max_lines)
            orelse = stmt.orelse
            while len(orelse) == 1 and isinstance(orelse[0], ast.If):
                el = orelse[0]
                push(f"ELIF {_py_expr(el.test, 100)}:")
                _py_walk_stmts(el.body, lines, indent + 1, declared_tools, max_lines)
                orelse = el.orelse
            if orelse:
                push("ELSE:")
                _py_walk_stmts(orelse, lines, indent + 1, declared_tools, max_lines)
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            pref = "ASYNC FOR" if isinstance(stmt, ast.AsyncFor) else "FOR"
            push(f"{pref} {_py_expr(stmt.target, 50)} IN {_py_expr(stmt.iter, 80)}:")
            _py_walk_stmts(stmt.body, lines, indent + 1, declared_tools, max_lines)
            if stmt.orelse:
                push("ELSE (no break):")
                _py_walk_stmts(stmt.orelse, lines, indent + 1, declared_tools, max_lines)
        elif isinstance(stmt, ast.While):
            push(f"WHILE {_py_expr(stmt.test, 100)}:")
            _py_walk_stmts(stmt.body, lines, indent + 1, declared_tools, max_lines)
        elif isinstance(stmt, ast.Try) or (hasattr(ast, "TryStar") and isinstance(stmt, ast.TryStar)):
            push("TRY:")
            _py_walk_stmts(stmt.body, lines, indent + 1, declared_tools, max_lines)
            for handler in stmt.handlers:
                exc_t = _py_expr(handler.type, 50) if handler.type else "Exception"
                as_name = f" AS {handler.name}" if handler.name else ""
                push(f"CATCH {exc_t}{as_name}:")
                _py_walk_stmts(handler.body, lines, indent + 1, declared_tools, max_lines)
            if stmt.orelse:
                push("ELSE (no exception):")
                _py_walk_stmts(stmt.orelse, lines, indent + 1, declared_tools, max_lines)
            if stmt.finalbody:
                push("FINALLY:")
                _py_walk_stmts(stmt.finalbody, lines, indent + 1, declared_tools, max_lines)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            items = ", ".join(
                _py_expr(it.context_expr, 70)
                + (f" AS {_py_expr(it.optional_vars, 30)}" if it.optional_vars else "")
                for it in stmt.items
            )
            push(f"WITH {items}:")
            _py_walk_stmts(stmt.body, lines, indent + 1, declared_tools, max_lines)
        elif hasattr(ast, "Match") and isinstance(stmt, ast.Match):
            push(f"MATCH {_py_expr(stmt.subject, 80)}:")
            for case in stmt.cases:
                if len(lines) >= max_lines:
                    break
                pat = _py_expr(case.pattern, 60)
                guard = f" IF {_py_expr(case.guard, 50)}" if case.guard else ""
                lines.append("  " * (indent + 1) + f"CASE {pat}{guard}:")
                _py_walk_stmts(case.body, lines, indent + 2, declared_tools, max_lines)
        elif isinstance(stmt, ast.Return):
            push(f"RETURN {_py_expr(stmt.value, 110)}" if stmt.value is not None else "RETURN None")
        elif isinstance(stmt, ast.Raise):
            exc_s = _py_expr(stmt.exc, 100) if stmt.exc else ""
            push(f"RAISE {exc_s}".strip())
        elif isinstance(stmt, ast.Assert):
            msg_s = f", {_py_expr(stmt.msg, 60)}" if stmt.msg else ""
            push(f"ASSERT {_py_expr(stmt.test, 90)}{msg_s}")
        elif isinstance(stmt, ast.Delete):
            push(f"DELETE {', '.join(_py_expr(t, 50) for t in stmt.targets)}")
        elif isinstance(stmt, ast.Break):
            push("BREAK")
        elif isinstance(stmt, ast.Continue):
            push("CONTINUE")
        elif isinstance(stmt, ast.Expr):
            if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                continue
            val = stmt.value.value if isinstance(stmt.value, ast.Await) else stmt.value
            expr_s = _py_expr(stmt.value, 110)
            if isinstance(val, ast.Call) and _is_side_effect_callee(_py_expr(val.func, 60), declared_tools):
                push(f"CALL {expr_s}")
            else:
                push(f"DO {expr_s}")


def _safe_ast_parse(source: str) -> ast.Module:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse(source)


def python_ast_to_pseudocode(
    source: str,
    *,
    entry: str | None = None,
    declared_tools: Sequence[str] | None = None,
    max_chars: int = 3500,
) -> str:
    """Deterministically translate Python source AST into concise structured pseudocode."""
    tools = set(declared_tools or [])
    try:
        tree = _safe_ast_parse(source)
    except SyntaxError:
        return polyglot_to_pseudocode(source, language="py", entry=entry, declared_tools=tools, max_chars=max_chars)

    body = list(tree.body)
    ordered: list[ast.stmt] = []
    if entry:
        base_entry = entry.split(".")[-1]
        for stmt in body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and stmt.name in (entry, base_entry):
                ordered.append(stmt)
    for stmt in body:
        if stmt not in ordered:
            ordered.append(stmt)

    max_lines = max(24, min(200, max_chars // 28))
    lines: list[str] = []
    _py_walk_stmts(ordered, lines, 0, tools, max_lines)
    result = "\n".join(lines).strip()
    if not result:
        result = "PROCEDURE main():\n  RETURN None"
    if len(result) > max_chars:
        result = result[: max_chars - 24].rstrip() + "\n... (plan truncated)"
    return result


def batch_js_ts_ast_to_pseudocode(
    items: Sequence[Mapping[str, Any]],
) -> list[str]:
    """Batch-translate JS/TS sources via `tools/ast-to-pseudocode.mjs` (`acorn` + `typescript`)."""
    if not items:
        return []
    if JS_AST_HELPER.is_file():
        payload_lines = [
            json.dumps({
                "source": str(it.get("source") or ""),
                "language": str(it.get("language") or "js"),
                "entry": it.get("entry"),
                "declaredTools": list(it.get("declaredTools") or []),
                "maxChars": int(it.get("maxChars") or 3500),
            }, ensure_ascii=False)
            for it in items
        ]
        try:
            proc = subprocess.run(
                ["node", str(JS_AST_HELPER), "--batch"],
                input="\n".join(payload_lines) + "\n",
                text=True,
                capture_output=True,
                timeout=max(30, min(180, len(items) // 5 + 30)),
                cwd=str(REPO_ROOT),
                check=False,
            )
            if proc.returncode == 0:
                out_lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
                if len(out_lines) == len(items):
                    results: list[str] = []
                    for it, ln in zip(items, out_lines):
                        try:
                            parsed = json.loads(ln)
                        except Exception:
                            parsed = {}
                        pc = str(parsed.get("pseudocode") or "").strip()
                        if pc:
                            results.append(pc)
                        else:
                            results.append(polyglot_to_pseudocode(
                                str(it.get("source") or ""),
                                language=str(it.get("language") or "js"),
                                entry=it.get("entry"),
                                declared_tools=it.get("declaredTools"),
                                max_chars=int(it.get("maxChars") or 3500),
                            ))
                    return results
        except (OSError, subprocess.TimeoutExpired):
            pass

    return [
        polyglot_to_pseudocode(
            str(it.get("source") or ""),
            language=str(it.get("language") or "js"),
            entry=it.get("entry"),
            declared_tools=it.get("declaredTools"),
            max_chars=int(it.get("maxChars") or 3500),
        )
        for it in items
    ]


def js_ts_ast_to_pseudocode(
    source: str,
    *,
    language: str = "js",
    entry: str | None = None,
    declared_tools: Sequence[str] | None = None,
    max_chars: int = 3500,
) -> str:
    """Translate a single JS or TS source into structured pseudocode via `acorn`/`typescript`."""
    return batch_js_ts_ast_to_pseudocode([{
        "source": source,
        "language": language,
        "entry": entry,
        "declaredTools": list(declared_tools or []),
        "maxChars": max_chars,
    }])[0]


def _strip_outer_parens(text: str) -> str:
    s = str(text or "").strip()
    if len(s) >= 2 and s[0] == "(" and s[-1] == ")":
        return s[1:-1].strip()
    return s


def polyglot_to_pseudocode(
    source: str,
    *,
    language: str = "c",
    entry: str | None = None,
    declared_tools: Sequence[str] | None = None,
    max_chars: int = 3500,
) -> str:
    """Lexical block-structure pseudocode translator for C/C++/Java/Rust/WASM/polyglot fallback."""
    tools = set(declared_tools or [])
    max_lines = max(24, min(180, max_chars // 28))
    lines: list[str] = []
    indent = 0
    in_block_comment = False

    io_call_re = re.compile(
        r"\b(printf|fprintf|snprintf|puts|fopen|fread|fwrite|fgets|fputs|getenv|read|write|open|"
        r"println!|eprintln!|format!|std::fs::\w+|std::env::\w+|System\.out\.\w+|System\.err\.\w+|"
        r"fs\.\w+|http\.\w+|kv\.\w+|env\.\w+|platform\.\w+|console\.\w+|fetch|print)\s*\("
    )
    fn_re = re.compile(
        r"^(?:(?:pub(?:\([^)]*\))?|export|default|async|static|inline|extern|const|virtual|public|private|protected|final)\s+)*"
        r"(?:fn|function|func|def|(?:unsigned\s+|signed\s+|struct\s+|const\s+)?[A-Za-z_][\w:<>\*\[\]&]*)\s+"
        r"([A-Za-z_][\w]*)\s*\(([^)]*)\)"
    )

    for raw in str(source or "").splitlines():
        if len(lines) >= max_lines:
            break
        line = raw.strip()
        if not line:
            continue
        if in_block_comment:
            if "*/" in line:
                in_block_comment = False
            continue
        if line.startswith("/*"):
            if "*/" not in line:
                in_block_comment = True
            continue
        if line.startswith(("//", "#", "--", ";;", "import ", "using ", "package ", "#include")):
            continue

        leading_closes = 0
        while line.startswith("}"):
            leading_closes += 1
            line = line[1:].strip()
        indent = max(0, indent - leading_closes)
        if not line:
            continue

        opens_block = line.endswith("{") or line.endswith(":")
        clean = line.rstrip("{").rstrip(";").strip()
        pad = "  " * indent

        if re.match(r"^else\s+if\b", clean):
            cond = _strip_outer_parens(re.sub(r"^else\s+if\s*", "", clean))
            lines.append(f"{pad}ELIF {_compact_inline(cond, 95)}:")
        elif re.match(r"^if\b", clean):
            cond = _strip_outer_parens(re.sub(r"^if\s*", "", clean))
            lines.append(f"{pad}IF {_compact_inline(cond, 95)}:")
        elif re.match(r"^else\b", clean):
            lines.append(f"{pad}ELSE:")
        elif re.match(r"^for\b", clean):
            body = _strip_outer_parens(re.sub(r"^for\s*", "", clean))
            lines.append(f"{pad}FOR {_compact_inline(body, 95)}:")
        elif re.match(r"^while\b", clean):
            cond = _strip_outer_parens(re.sub(r"^while\s*", "", clean))
            lines.append(f"{pad}WHILE {_compact_inline(cond, 95)}:")
        elif re.match(r"^(?:switch|match)\b", clean):
            expr = _strip_outer_parens(re.sub(r"^(?:switch|match)\s*", "", clean))
            lines.append(f"{pad}SWITCH {_compact_inline(expr, 90)}:")
        elif re.match(r"^try\b", clean):
            lines.append(f"{pad}TRY:")
        elif re.match(r"^catch\b", clean):
            lines.append(f"{pad}CATCH {_compact_inline(clean[5:].strip(), 70)}:")
        elif re.match(r"^return\b", clean):
            val = clean[6:].strip()
            lines.append(f"{pad}RETURN {_compact_inline(val, 100)}" if val else f"{pad}RETURN")
        elif re.match(r"^(?:throw|raise|panic!)\b", clean):
            lines.append(f"{pad}THROW {_compact_inline(clean, 100)}")
        elif opens_block and fn_re.match(clean):
            m = fn_re.match(clean)
            assert m is not None
            lines.append(f"{pad}PROCEDURE {m.group(1)}({_compact_inline(m.group(2), 70)}):")
        elif io_call_re.search(clean) or any(t in clean for t in tools):
            lines.append(f"{pad}CALL {_compact_inline(clean, 105)}")
        elif "=" in clean and not clean.startswith(("==", "!=")):
            lines.append(f"{pad}SET {_compact_inline(clean, 105)}")
        elif opens_block:
            lines.append(f"{pad}{_compact_inline(clean, 100)}:")
        else:
            lines.append(f"{pad}DO {_compact_inline(clean, 105)}")

        open_braces = raw.count("{") - raw.count("}")
        if opens_block and open_braces <= 0 and line.endswith("{"):
            indent = min(8, indent + 1)
        elif open_braces > 0:
            indent = min(8, indent + open_braces)
        elif open_braces < 0:
            indent = max(0, indent + open_braces + leading_closes)

    result = "\n".join(lines).strip()
    if not result:
        header = f"PROCEDURE {entry or 'main'}():"
        result = f"{header}\n  EXECUTE {language} task according to specification"
    if len(result) > max_chars:
        result = result[: max_chars - 24].rstrip() + "\n... (plan truncated)"
    return result


def source_to_pseudocode(
    source_or_files: str | Mapping[str, Any],
    *,
    language: str = "py",
    entry: str | None = None,
    declared_tools: Sequence[str] | None = None,
    max_chars: int = 3500,
) -> str:
    """Unified deterministic AST -> structured pseudocode dispatcher across languages."""
    if isinstance(source_or_files, Mapping):
        source = extract_source_text({"files": source_or_files})
    else:
        source = str(source_or_files or "")
    lang = str(language or "js").strip().lower()
    if lang in ("py", "python"):
        return python_ast_to_pseudocode(source, entry=entry, declared_tools=declared_tools, max_chars=max_chars)
    if lang in ("js", "javascript", "ts", "typescript", "jsx", "tsx"):
        return js_ts_ast_to_pseudocode(source, language=lang, entry=entry, declared_tools=declared_tools, max_chars=max_chars)
    return polyglot_to_pseudocode(source, language=lang, entry=entry, declared_tools=declared_tools, max_chars=max_chars)


# ---------------------------------------------------------------------------
# 2. Credible NL Specification Extractor + Anti-Cheat Leakage Auditor
# ---------------------------------------------------------------------------

def _clean_doc_block(raw: str) -> str:
    lines: list[str] = []
    in_fence = False
    for line in str(raw or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        # Strip JSDoc / Rust doc prefixes
        cleaned = re.sub(r"^\s*(?:/\*\*?|\*/|\*|///|//!|#)\s?", "", line).strip()
        # Drop doctest lines (`>>> ...`) that look like raw code
        if cleaned.startswith((">>>", "... ")):
            continue
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines).strip()


def extract_real_docstrings(
    source_or_files: str | Mapping[str, Any],
    *,
    language: str = "py",
    entry: str | None = None,
) -> list[str]:
    """Extract real OSS docstrings / JSDoc / `///` doc comments from source code."""
    if isinstance(source_or_files, Mapping):
        source = extract_source_text({"files": source_or_files})
    else:
        source = str(source_or_files or "")
    lang = str(language or "js").strip().lower()
    docs: list[str] = []

    if lang in ("py", "python"):
        try:
            tree = _safe_ast_parse(source)
            mod_doc = ast.get_docstring(tree)
            if mod_doc:
                c = _clean_doc_block(mod_doc)
                if c:
                    docs.append(c)
            base_entry = entry.split(".")[-1] if entry else None
            entry_docs: list[str] = []
            other_docs: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    d = ast.get_docstring(node)
                    if not d:
                        continue
                    cleaned = _clean_doc_block(d)
                    if not cleaned:
                        continue
                    if base_entry and node.name == base_entry:
                        entry_docs.append(f"{node.name}: {cleaned}")
                    elif len(other_docs) < 3:
                        other_docs.append(f"{node.name}: {cleaned}")
            docs = entry_docs + docs + other_docs
        except SyntaxError:
            pass
    else:
        for m in re.finditer(r"/\*\*([\s\S]*?)\*/", source):
            cleaned = _clean_doc_block(m.group(1))
            if cleaned and len(cleaned) >= 12:
                docs.append(cleaned)
                if len(docs) >= 4:
                    break
        rust_blocks = re.findall(r"(?:^[ \t]*///[^\n]*\n){1,20}", source, flags=re.MULTILINE)
        for blk in rust_blocks[:3]:
            cleaned = _clean_doc_block(blk)
            if cleaned and len(cleaned) >= 12:
                docs.append(cleaned)

    # Deduplicate preserving order
    unique: list[str] = []
    seen: set[str] = set()
    for d in docs:
        key = d.strip()
        if key and key not in seen:
            seen.add(key)
            unique.append(key)
    return unique


def _extract_entry_signature_and_literals(source: str, language: str, entry: str | None) -> dict[str, Any]:
    """Extract parameter names, constant strings (paths/URLs/env/kv keys), and error types in prose-friendly form.

    STRICT ANTI-CHEAT: operates ONLY on source code, NEVER on runtime args/fixtures/outcomes.
    """
    params: list[str] = []
    urls: list[str] = []
    paths: list[str] = []
    env_keys: list[str] = []
    kv_keys: list[str] = []
    error_types: list[str] = []
    helper_names: list[str] = []

    if language in ("py", "python"):
        try:
            tree = _safe_ast_parse(source)
            base_entry = entry.split(".")[-1] if entry else None
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if base_entry and node.name == base_entry and not params:
                        params = [a.arg for a in node.args.args]
                        if node.args.vararg:
                            params.append("*" + node.args.vararg.arg)
                        if node.args.kwarg:
                            params.append("**" + node.args.kwarg.arg)
                    elif node.name != base_entry and not node.name.startswith("_") and len(helper_names) < 8:
                        helper_names.append(node.name)
                elif isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                    et = _py_expr(node.exc.func, 40)
                    if et and et not in error_types:
                        error_types.append(et)
                elif isinstance(node, ast.Call):
                    callee = _py_expr(node.func, 60)
                    if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                        lit = node.args[0].value
                        if any(k in callee for k in ("env.get", "env.has", "environ.get", "getenv")):
                            if lit not in env_keys:
                                env_keys.append(lit)
                        elif any(k in callee for k in ("kv.get", "kv.set", "kv.delete", "kv.has")):
                            if lit not in kv_keys:
                                kv_keys.append(lit)
                        elif any(k in callee for k in ("fs.", "open")):
                            if lit not in paths:
                                paths.append(lit)
                        elif any(k in callee for k in ("http.", "fetch", "urlopen")):
                            if lit not in urls:
                                urls.append(lit)
        except SyntaxError:
            pass
    else:
        if entry:
            base = re.escape(entry.split(".")[-1])
            m = re.search(rf"(?:function|async\s+function|fn)\s+{base}\s*\(([^)]*)\)", source)
            if not m:
                m = re.search(rf"\b{base}\s*=\s*(?:async\s*)?\(([^)]*)\)\s*=>", source)
            if m:
                raw_p = [p.split(":")[0].split("=")[0].strip() for p in m.group(1).split(",") if p.strip()]
                params = [p for p in raw_p if p][:10]
        for m in re.finditer(r"https?://[^\s'\"`<>]+", source):
            u = m.group(0).rstrip("),;")
            if u not in urls and len(urls) < 6:
                urls.append(u)
        for m in re.finditer(r"(?:env\.get|process\.env\.get|getenv)\(\s*['\"]([A-Za-z0-9_.-]+)['\"]", source):
            if m.group(1) not in env_keys:
                env_keys.append(m.group(1))
        for m in re.finditer(r"kv\.(?:get|set|has|delete)\(\s*['\"]([^'\"]+)['\"]", source):
            if m.group(1) not in kv_keys:
                kv_keys.append(m.group(1))
        for m in re.finditer(r"fs\.\w+\(\s*['\"](/[^'\"]+)['\"]", source):
            if m.group(1) not in paths:
                paths.append(m.group(1))
        for m in re.finditer(r"throw\s+new\s+([A-Za-z_]\w*)\s*\(", source):
            if m.group(1) not in error_types:
                error_types.append(m.group(1))

    return {
        "params": params,
        "urls": urls[:6],
        "paths": paths[:8],
        "env_keys": env_keys[:8],
        "kv_keys": kv_keys[:8],
        "error_types": error_types[:6],
        "helper_names": helper_names[:8],
    }


def _pseudocode_to_nl_prose(pseudocode: str, max_steps: int = 24) -> list[str]:
    """Convert structured pseudocode steps into plain natural-language behavioral prose (no raw code)."""
    prose_steps: list[str] = []
    for raw_line in str(pseudocode or "").splitlines():
        if len(prose_steps) >= max_steps:
            break
        line = raw_line.strip()
        if not line or line.startswith("..."):
            continue
        indent_level = (len(raw_line) - len(raw_line.lstrip(" "))) // 2
        prefix = "  " * min(indent_level, 3) + "- "
        # Translate keywords into natural language behavioral rules without raw code syntax
        if line.startswith(("ASYNC PROCEDURE ", "PROCEDURE ")):
            sig = re.sub(r"^(?:ASYNC\s+)?PROCEDURE\s+", "", line).rstrip(":")
            name = sig.split("(")[0].strip()
            prose_steps.append(f"{prefix}Define the behavior of routine `{name}`.")
        elif line.startswith("CLASS "):
            cname = line[6:].split("(")[0].rstrip(":").strip()
            prose_steps.append(f"{prefix}Use domain structure `{cname}`.")
        elif line.startswith(("ASYNC METHOD ", "METHOD ")):
            sig = re.sub(r"^(?:ASYNC\s+)?METHOD\s+", "", line).rstrip(":")
            name = sig.split("(")[0].strip()
            prose_steps.append(f"{prefix}Operation `{name}` handles its state transition.")
        elif line.startswith("IF "):
            cond = line[3:].rstrip(":").strip()
            cond = _scrub_syntax_tokens(cond)
            prose_steps.append(f"{prefix}When {cond}, perform the following branch:")
        elif line.startswith("ELIF "):
            cond = line[5:].rstrip(":").strip()
            cond = _scrub_syntax_tokens(cond)
            prose_steps.append(f"{prefix}Otherwise, when {cond}:")
        elif line == "ELSE:":
            prose_steps.append(f"{prefix}Otherwise:")
        elif line.startswith(("ASYNC FOR ", "FOR ")):
            loop = re.sub(r"^(?:ASYNC\s+)?FOR\s+", "", line).rstrip(":").strip()
            loop = _scrub_syntax_tokens(loop)
            prose_steps.append(f"{prefix}Iterate over {loop}:")
        elif line.startswith("WHILE "):
            cond = _scrub_syntax_tokens(line[6:].rstrip(":").strip())
            prose_steps.append(f"{prefix}Repeat while {cond}:")
        elif line.startswith("TRY:"):
            prose_steps.append(f"{prefix}Attempt the guarded operation:")
        elif line.startswith("CATCH"):
            clause = _scrub_syntax_tokens(line[5:].rstrip(":").strip())
            prose_steps.append(f"{prefix}If an error occurs ({clause or 'exception'}), handle it:")
        elif line.startswith("CALL "):
            call = _scrub_syntax_tokens(line[5:].strip())
            prose_steps.append(f"{prefix}Invoke external operation {call}.")
        elif line.startswith("SET ") and "= CALL " in line:
            lhs, rhs = line[4:].split("= CALL ", 1)
            prose_steps.append(
                f"{prefix}Store the result of external call {_scrub_syntax_tokens(rhs)} in `{lhs.strip()}`."
            )
        elif line.startswith("SET "):
            lhs, _, rhs = line[4:].partition("=")
            prose_steps.append(f"{prefix}Compute `{lhs.strip()}` from {_scrub_syntax_tokens(rhs)}.")
        elif line.startswith("UPDATE "):
            prose_steps.append(f"{prefix}Update state: {_scrub_syntax_tokens(line[7:].strip())}.")
        elif line.startswith("RETURN "):
            prose_steps.append(f"{prefix}Return {_scrub_syntax_tokens(line[7:].strip())}.")
        elif line == "RETURN":
            prose_steps.append(f"{prefix}Return immediately.")
        elif line.startswith(("RAISE ", "THROW ")):
            prose_steps.append(f"{prefix}Raise error: {_scrub_syntax_tokens(line.split(' ', 1)[1].strip())}.")
    return prose_steps


def _scrub_syntax_tokens(text: str) -> str:
    """Rewrite code-like punctuation into plain English prose to avoid source-code leakage."""
    s = str(text or "").strip()
    s = s.replace("===", " equals ").replace("!==", " does not equal ")
    s = s.replace("==", " equals ").replace("!=", " does not equal ")
    s = s.replace("&&", " and ").replace("||", " or ")
    s = s.replace("=>", " maps to ").replace("->", " to ")
    s = s.replace(";", "")
    s = re.sub(r"\s+", " ", s).strip()
    return _compact_inline(s, 110)


def _scrub_code_from_spec(spec_text: str, source_text: str) -> str:
    """Remove any accidentally introduced code fences or verbatim multi-line code blocks."""
    # Remove any fenced code blocks
    cleaned = re.sub(r"```[a-zA-Z0-9_+-]*\n[\s\S]*?```", "", spec_text)
    source_lines = {
        ln.strip() for ln in str(source_text or "").splitlines()
        if len(ln.strip()) >= 40
    }
    out_lines: list[str] = []
    for ln in cleaned.splitlines():
        stripped = ln.strip()
        # Reject raw def/function/class/fn declarations
        if re.match(r"^(?:async\s+)?(?:def|function|fn|class|export\s+function|public\s+static)\s+\w+\s*[\(\{]", stripped):
            continue
        if stripped in source_lines and any(tok in stripped for tok in ("{", "}", "=>", ";", "def ", "function ")):
            continue
        out_lines.append(ln)
    result = "\n".join(out_lines)
    result = re.sub(r"\n{3,}", "\n\n", result).strip()
    return result


def extract_nl_spec_deterministic(
    task: Mapping[str, Any],
    declared_tools: Sequence[Mapping[str, Any]] | Sequence[str],
    *,
    language: str | None = None,
    pseudocode: str | None = None,
) -> str:
    """Deterministically build a credible Natural Language Task Specification from source + tools ONLY.

    HARD ANTI-CHEAT: NEVER reads `args`, `argv`, `stdin`, `initialWorld`, `expectedFinalWorld`,
    `fixture`, or `outcome`. Two tasks sharing `(family, sourceHash)` produce the byte-identical spec.
    """
    lang = language or normalize_language(task)
    source = extract_source_text(task)
    meta = task.get("metadata") if isinstance(task.get("metadata"), Mapping) else {}
    entry = str(task.get("entry") or meta.get("upstreamSymbol") or "main").strip()
    exec_kind = str(task.get("executionKind") or "call").strip().lower()
    repo = str(meta.get("repo") or meta.get("repository") or meta.get("package") or "").strip()

    tool_names: list[str] = []
    tool_descs: list[str] = []
    for t in declared_tools or []:
        if isinstance(t, str):
            if t not in CODE_BROWSE_TOOLS:
                tool_names.append(t)
        elif isinstance(t, Mapping):
            fn = t.get("function") if isinstance(t.get("function"), Mapping) else t
            name = str(fn.get("name") or "")
            if name and name not in CODE_BROWSE_TOOLS:
                tool_names.append(name)
                desc = _compact_inline(str(fn.get("description") or ""), 120)
                if desc:
                    tool_descs.append(f"- `{name}`: {desc}")

    docstrings = extract_real_docstrings(source, language=lang, entry=entry)
    sig_info = _extract_entry_signature_and_literals(source, lang, entry)
    if pseudocode is None:
        pseudocode = source_to_pseudocode(source, language=lang, entry=entry, declared_tools=tool_names, max_chars=2400)

    sections: list[str] = []
    if exec_kind == "cli":
        origin_hint = f" from open-source project `{repo}`" if repo else ""
        sections.append(
            f"Execute the command-line task `{entry}`{origin_hint} (originally implemented in {lang.upper()}) "
            "and produce the exact exit code, standard output, standard error, and required side effects."
        )
    else:
        param_desc = ", ".join(f"`{p}`" for p in sig_info["params"]) if sig_info["params"] else "the supplied positional arguments"
        origin_hint = f" from open-source project `{repo}`" if repo else ""
        sections.append(
            f"Execute the behavior of `{entry}`{origin_hint} (originally implemented in {lang.upper()}) "
            f"taking parameters ({param_desc}), performing all required external side effects in causal order, "
            "and returning the exact semantic result (or raising the exact error)."
        )

    if docstrings:
        doc_block = "\n\n".join(docstrings[:3])
        if len(doc_block) > 1200:
            doc_block = doc_block[:1197].rstrip() + "..."
        sections.append("#### Upstream Documentation\n" + doc_block)

    if tool_descs:
        sections.append("#### Declared External Operations\n" + "\n".join(tool_descs[:16]))
    elif tool_names:
        sections.append("#### Declared External Operations\n" + ", ".join(f"`{n}`" for n in tool_names[:16]))

    resource_notes: list[str] = []
    if sig_info["env_keys"]:
        resource_notes.append("- Environment keys referenced: " + ", ".join(f"`{k}`" for k in sig_info["env_keys"]))
    if sig_info["paths"]:
        resource_notes.append("- Filesystem paths referenced: " + ", ".join(f"`{p}`" for p in sig_info["paths"]))
    if sig_info["kv_keys"]:
        resource_notes.append("- Key-value store keys referenced: " + ", ".join(f"`{k}`" for k in sig_info["kv_keys"]))
    if sig_info["urls"]:
        resource_notes.append("- HTTP endpoints referenced: " + ", ".join(f"`{u}`" for u in sig_info["urls"]))
    if sig_info["error_types"]:
        resource_notes.append("- Error types that may be thrown: " + ", ".join(f"`{e}`" for e in sig_info["error_types"]))
    if resource_notes:
        sections.append("#### Contract Details & Resources\n" + "\n".join(resource_notes))

    nl_steps = _pseudocode_to_nl_prose(pseudocode, max_steps=20)
    if nl_steps:
        sections.append("#### Behavioral Requirements\n" + "\n".join(nl_steps))

    raw_spec = "\n\n".join(sections)
    return _scrub_code_from_spec(raw_spec, source)


def _read_tinker_api_key() -> str | None:
    env_key = os.environ.get("TINKER_API_KEY", "").strip()
    if env_key:
        return env_key
    key_path = Path.home() / "tinker"
    if key_path.is_file():
        key = key_path.read_text(encoding="utf-8").strip()
        if key:
            return key
    return None


def _default_inkling_sampler(prompt: str, *, model: str = DEFAULT_DISTILL_MODEL) -> str:
    """Sample a concise NL behavioral spec from `thinkingmachines/Inkling-2-Mini:peft:65536:free`.

    Never prints or logs API keys. Raises RuntimeError if Tinker SDK or API key is unavailable.
    """
    api_key = _read_tinker_api_key()
    if not api_key:
        raise RuntimeError("TINKER_API_KEY not found in environment or ~/tinker")
    os.environ["TINKER_API_KEY"] = api_key
    import tinker  # type: ignore[import-not-found]

    service_client = tinker.ServiceClient()
    client = service_client.create_sampling_client(base_model=model)
    renderer = client.get_tokenizer() if hasattr(client, "get_tokenizer") else None
    # Use Tinker SDK renderer if available via tinker_cookbook / service_client
    from .adapter import TinkerAdapter

    adapter = TinkerAdapter({"model": model, "effort": 0.0, "max_tokens": 1024, "temperature": 0.2})
    sample = adapter.sample(
        [
            {
                "role": "system",
                "content": (
                    "You write concise, self-contained natural-language software specifications. "
                    "NEVER include raw source code, fenced code blocks, or function definitions. "
                    "Describe exact external tool calls, constant keys/paths/URLs, branching rules, "
                    "error conditions, and output shapes in clear prose so an engineer can execute the task "
                    "from the specification alone."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        max_tokens=1024,
        temperature=0.2,
        seed=17,
    )
    return str(sample.get("text") or "").strip()


def distill_nl_spec_with_inkling(
    task: Mapping[str, Any],
    declared_tools: Sequence[Mapping[str, Any]] | Sequence[str],
    *,
    family: str | None = None,
    source_hash: str | None = None,
    language: str | None = None,
    pseudocode: str | None = None,
    sampler: Callable[[str], str] | None = None,
    cache: dict[str, dict[str, str]] | None = None,
    model: str = DEFAULT_DISTILL_MODEL,
) -> tuple[str, str]:
    """Optional offline family-shared spec distiller using Inkling-2-Mini.

    HARD ANTI-CHEAT INVARIANT:
    - Keyed strictly by `(family, sourceHash)` so counterfactual variants share the byte-identical spec.
    - Receives ONLY source code + entry + declared tools + docstrings (NEVER `args`, `argv`,
      `stdin`, `initialWorld`, `fixture` responses, or execution outcomes).
    - Output is audited by `audit_spec_no_source_leakage`; falls back to deterministic NL spec on
      any error or leakage violation.
    """
    lang = language or normalize_language(task)
    source = extract_source_text(task)
    fam = str(family or task.get("family") or "unknown")
    sh = str(source_hash or hashlib.sha256(source.encode("utf-8")).hexdigest())
    cache_key = f"{fam}::{sh}"

    if cache is not None and cache_key in cache:
        cached = cache[cache_key]
        return cached["spec"], cached.get("specSource", "cached")

    # Build strict anti-cheat distillation input: ONLY source + entry + declared tools + docstrings.
    tool_names: list[str] = []
    for t in declared_tools or []:
        if isinstance(t, str) and t not in CODE_BROWSE_TOOLS:
            tool_names.append(t)
        elif isinstance(t, Mapping):
            fn = t.get("function") if isinstance(t.get("function"), Mapping) else t
            name = str(fn.get("name") or "")
            if name and name not in CODE_BROWSE_TOOLS:
                tool_names.append(name)

    entry = str(task.get("entry") or "main")
    docstrings = extract_real_docstrings(source, language=lang, entry=entry)
    clipped_src = _clip_middle(source, 8000)

    distill_prompt = (
        f"Language: {lang}\n"
        f"Entrypoint: {entry}\n"
        f"Declared tools: {', '.join(tool_names) if tool_names else '(none)'}\n"
        + (f"Existing docstrings:\n{chr(10).join(docstrings[:2])}\n\n" if docstrings else "\n")
        + "Write a self-contained natural-language behavioral specification (prose & bullet points only; "
        "NO fenced code blocks, NO raw source lines, NO function definitions) describing what this program "
        "computes, exact constant paths/URLs/env/KV keys, branching & error rules, and return/CLI output shape:\n\n"
        + clipped_src
    )

    spec_text: str | None = None
    spec_source = "deterministic"
    active_sampler = sampler or (lambda p: _default_inkling_sampler(p, model=model))
    try:
        candidate = str(active_sampler(distill_prompt) or "").strip()
        if candidate and len(candidate) >= 40:
            candidate = _scrub_code_from_spec(candidate, source)
            audit = audit_spec_no_source_leakage(candidate, source, language=lang)
            if audit["passed"] and len(candidate) >= 40:
                spec_text = candidate
                spec_source = "inkling-2-mini"
    except Exception:
        spec_text = None

    if not spec_text:
        spec_text = extract_nl_spec_deterministic(task, declared_tools, language=lang, pseudocode=pseudocode)
        spec_source = "deterministic"

    if cache is not None:
        cache[cache_key] = {"spec": spec_text, "specSource": spec_source}
    return spec_text, spec_source


def _strip_doc_comments_from_source(source: str) -> str:
    """Remove docstrings, JSDoc blocks, and `///` doc comments so leakage checks target executable code only."""
    cleaned = re.sub(r"/\*\*[\s\S]*?\*/", "", str(source or ""))
    cleaned = re.sub(r'"""[\s\S]*?"""', "", cleaned)
    cleaned = re.sub(r"'''[\s\S]*?'''", "", cleaned)
    cleaned = re.sub(r"(?m)^[ \t]*///[^\n]*$", "", cleaned)
    return cleaned


def audit_spec_no_source_leakage(
    prompt_text: str,
    source_text: str,
    *,
    language: str = "",
) -> dict[str, Any]:
    """Programmatically verify a student prompt / NL spec contains ZERO leaked source code."""
    violations: list[str] = []
    prompt = str(prompt_text or "")
    code_only_source = _strip_doc_comments_from_source(str(source_text or ""))

    # 1. Check for source-language code fences (allow ```json ONLY for structured inputs/world if any, never source langs)
    code_fence_re = re.compile(
        r"```(?:python|py|javascript|js|typescript|ts|jsx|tsx|c|cpp|c\+\+|java|rust|rs|wat|wasm|go|bash|sh|perl|lua|zig)\b",
        re.IGNORECASE,
    )
    if code_fence_re.search(prompt):
        violations.append("contains_source_code_fence")

    # 2. Check for raw function/class implementation headers
    impl_header_re = re.compile(
        r"(?m)^\s*(?:(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+\w+\s*\("
        r"|(?:async\s+)?def\s+\w+\s*\([^)]*\)\s*(?:->\s*[^:]+)?:"
        r"|pub\s+fn\s+\w+\s*\("
        r"|public\s+(?:static\s+)?(?:class|interface|[\w<>]+\s+\w+\s*\())"
    )
    if impl_header_re.search(prompt):
        violations.append("contains_raw_function_or_class_declaration")

    # 3. Check for contiguous verbatim executable source lines (>= 3 consecutive non-trivial code lines)
    src_lines = [ln.strip() for ln in code_only_source.splitlines() if len(ln.strip()) >= 16]
    if len(src_lines) >= 3:
        prompt_norm = "\n".join(ln.strip() for ln in prompt.splitlines())
        for i in range(len(src_lines) - 2):
            block = "\n".join(src_lines[i : i + 3])
            if block in prompt_norm:
                violations.append(f"verbatim_source_block:{src_lines[i][:60]}")
                break

    # 4. Check for long verbatim executable code statements (>= 65 chars with unmistakable syntax)
    code_syntax_tokens = ("=>", "};", "){", "function(", "return ", "const ", "let ", "var ", "::", "->")
    for ln in src_lines:
        if len(ln) >= 65 and any(tok in ln for tok in code_syntax_tokens):
            if ln in prompt:
                violations.append(f"verbatim_long_code_line:{ln[:60]}")
                break

    return {"passed": len(violations) == 0, "violations": violations}


def extract_spec_body_from_user_message(user_content: str) -> str:
    """Extract the `### Task Specification` body from a `spec_to_exec` user message."""
    text = str(user_content or "")
    idx = text.find(SPEC_SECTION_HEADER)
    if idx < 0:
        return ""
    rest = text[idx + len(SPEC_SECTION_HEADER) :].lstrip("\n")
    # Ends before next top-level `### ` section (e.g. `### Entry & Inputs` or `### CLI Invocation`)
    m = re.search(r"\n### (?:Entry & Inputs|CLI Invocation|Initial World State)\b", rest)
    return (rest[: m.start()] if m else rest).strip()


def audit_family_spec_invariance(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Audit HARD ANTI-CHEAT INVARIANT across a set of `spec_to_exec` rows.

    Verifies:
    1. Every group sharing a `family` has a single byte-identical NL spec body (`specHash`).
    2. Every group sharing a `sourceHash` has a single byte-identical NL spec body (`specHash`).
    3. Every row's student prompt passes `audit_spec_no_source_leakage` with zero violations.
    4. Zero code-browsing tools (`code.load`, `code.search`, `code.list`) appear in student prompts.
    """
    by_family: dict[str, set[str]] = {}
    by_source_hash: dict[str, set[str]] = {}
    leakage_failures: list[dict[str, Any]] = []
    tool_violations: list[str] = []

    for row in rows:
        row_id = str(row.get("id") or "")
        fam = str(row.get("family") or (row.get("task") or {}).get("family") or "")
        sh = str(row.get("sourceHash") or "")
        msgs = row.get("messages") or []
        prefix = extract_spec_to_exec_prompt_prefix(row)
        user_msg = next((m for m in prefix if m.get("role") == "user"), None)
        spec_body = extract_spec_body_from_user_message(str((user_msg or {}).get("content") or ""))
        sh_spec = spec_hash(spec_body)
        if fam:
            by_family.setdefault(fam, set()).add(sh_spec)
        if sh:
            by_source_hash.setdefault(sh, set()).add(sh_spec)

        # Check zero source code leakage in entire student prompt
        source_text = extract_source_text(row.get("task") or {})
        student_text = "\n\n".join(
            str(m.get("content") or "")
            for m in prefix
            if m.get("role") in ("system", "user")
        )
        leak = audit_spec_no_source_leakage(student_text, source_text, language=normalize_language(row))
        if not leak["passed"]:
            leakage_failures.append({"id": row_id, "violations": leak["violations"]})

        # Check zero code-browsing tools declared
        for m in prefix:
            if m.get("role") == "tool_declare":
                try:
                    decls = json.loads(m.get("content") or "[]")
                    for d in decls:
                        name = d.get("name") or (d.get("function") or {}).get("name")
                        if name in CODE_BROWSE_TOOLS:
                            tool_violations.append(f"{row_id}:{name}")
                except Exception:
                    pass

    family_mismatches = [f for f, hashes in by_family.items() if len(hashes) > 1]
    source_hash_mismatches = [s for s, hashes in by_source_hash.items() if len(hashes) > 1]

    passed = (
        len(family_mismatches) == 0
        and len(source_hash_mismatches) == 0
        and len(leakage_failures) == 0
        and len(tool_violations) == 0
    )
    return {
        "passed": passed,
        "rows_audited": len(rows),
        "unique_families": len(by_family),
        "unique_source_hashes": len(by_source_hash),
        "family_spec_mismatches": family_mismatches,
        "source_hash_spec_mismatches": source_hash_mismatches,
        "leakage_failures": leakage_failures[:20],
        "leakage_failure_count": len(leakage_failures),
        "code_tool_violations": tool_violations[:20],
    }


# ---------------------------------------------------------------------------
# 3. Flat Semantic Completion Flattening & Conversation Builder
# ---------------------------------------------------------------------------

def _resolve_json_pointer(root: Any, pointer: str) -> Any:
    """Resolve an RFC 6901 JSON pointer (`""`, `"/arguments/0"`, etc.) against `root`."""
    if not pointer or pointer == "#":
        return root
    p = pointer[1:] if pointer.startswith("#") else pointer
    if p.startswith("/"):
        p = p[1:]
    if not p:
        return root
    cur = root
    for raw_seg in p.split("/"):
        seg = raw_seg.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, list):
            idx = int(seg)
            cur = cur[idx]
        elif isinstance(cur, Mapping):
            cur = cur[seg]
        else:
            raise KeyError(f"Cannot traverse {seg!r} on {type(cur).__name__}")
    return cur


def _deref_readable(val: Any, root: Any, active_paths: frozenset[str] = frozenset(), depth: int = 0) -> tuple[Any, bool]:
    """Expand `{"$js":"ref","path":...}` / `{"$py":"ref","path":...}` into flat values.

    Returns `(flat_value, ok)`. Returns `(None, False)` if cyclic or unresolvable.
    """
    if depth > 48:
        return None, False
    if val is None or isinstance(val, (str, int, float, bool)):
        return val, True
    if isinstance(val, list):
        out_list = []
        for item in val:
            flat_item, ok = _deref_readable(item, root, active_paths, depth + 1)
            if not ok:
                return None, False
            out_list.append(flat_item)
        return out_list, True
    if isinstance(val, Mapping):
        if (val.get("$js") == "ref" or val.get("$py") == "ref") and isinstance(val.get("path"), str) and len(val) == 2:
            target_path = val["path"]
            if target_path in active_paths:
                return None, False  # genuinely cyclic
            try:
                target = _resolve_json_pointer(root, target_path)
            except Exception:
                return None, False
            return _deref_readable(target, root, active_paths | {target_path}, depth + 1)
        out_dict = {}
        for k, v in val.items():
            flat_v, ok = _deref_readable(v, root, active_paths, depth + 1)
            if not ok:
                return None, False
            out_dict[k] = flat_v
        return out_dict, True
    return val, True


def flatten_completion_action(action: Mapping[str, Any]) -> dict[str, Any] | None:
    """Convert any legacy or flat completion action into our 100% flat semantic completion format.

    - Call completion: `{"kind": "return"|"throw", "value": <flat value>}`
    - CLI completion:  `{"kind": "cli", "exitCode": int, "stdout": str, "stderr": str}`
    Returns None if the action is malformed or contains genuinely cyclic `$ref` pointers.
    """
    if not isinstance(action, Mapping):
        return None
    kind = action.get("kind")
    if kind == "cli":
        if (
            isinstance(action.get("exitCode"), int)
            and not isinstance(action.get("exitCode"), bool)
            and isinstance(action.get("stdout"), str)
            and isinstance(action.get("stderr"), str)
        ):
            return {
                "kind": "cli",
                "exitCode": action["exitCode"],
                "stdout": action["stdout"],
                "stderr": action["stderr"],
            }
        return None
    if kind in ("return", "throw") and "value" in action:
        root = {"arguments": action.get("arguments", []), "value": action["value"]}
        flat_val, ok = _deref_readable(action["value"], root)
        if not ok:
            return None
        return {"kind": kind, "value": flat_val}
    return None


def _parse_completion_from_assistant_text(text: str) -> dict[str, Any] | None:
    s = str(text or "").strip()
    if not s:
        return None
    fences = list(re.finditer(r"```(?:json)?\s*\n?([\s\S]*?)```", s))
    candidates = [m.group(1).strip() for m in reversed(fences)] + [s]
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except Exception:
            continue
        if isinstance(obj, dict) and (obj.get("type") == "complete" or obj.get("kind") in ("return", "throw", "cli")):
            return obj
    return None


def filter_spec_to_exec_tools(tool_declarations: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Keep all real external side-effect tools; exclude code-browsing & handover tools."""
    kept: list[dict[str, Any]] = []
    for item in tool_declarations or []:
        if not isinstance(item, Mapping):
            continue
        fn = item.get("function") if isinstance(item.get("function"), Mapping) else item
        name = str(fn.get("name") or "")
        if not name or name in CODE_BROWSE_TOOLS:
            continue
        kept.append(copy.deepcopy(dict(item)))
    return kept


def _extract_tool_declarations(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    for msg in messages or []:
        if msg.get("role") == "tool_declare":
            raw = msg.get("content")
            if isinstance(raw, str) and raw.strip():
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, list):
                        return parsed
                except Exception:
                    return []
            elif isinstance(raw, list):
                return [dict(x) for x in raw if isinstance(x, Mapping)]
    return []


def _format_json_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def build_spec_to_exec_user_prompt(spec_body: str, task: Mapping[str, Any]) -> str:
    """Build the NL-spec-only student user prompt (ZERO source code!)."""
    sections: list[str] = [f"{SPEC_SECTION_HEADER}\n{spec_body.strip()}"]

    exec_kind = str(task.get("executionKind") or "call").strip().lower()
    if exec_kind == "cli":
        cli_lines = [
            f"- Command argv: `{_format_json_compact(task.get('argv', []))}`",
        ]
        if task.get("cwd"):
            cli_lines.append(f"- Working directory: `{task['cwd']}`")
        stdin_val = task.get("stdin")
        if isinstance(stdin_val, str) and stdin_val:
            cli_lines.append(f"- Standard input:\n{_clip_middle(stdin_val, 2000)}")
        sections.append("### CLI Invocation\n" + "\n".join(cli_lines))
    else:
        entry = str(task.get("entry") or "main")
        args = task.get("args", [])
        args_json = _format_json_compact(args)
        sections.append(
            f"### Entry & Inputs\n"
            f"- Entrypoint: `{entry}`\n"
            f"- Arguments (JSON array): `{args_json}`"
        )

    world_mode = str(task.get("worldMode") or "").strip().lower()
    initial_world = task.get("initialWorld")
    if world_mode == "stateful" or (isinstance(initial_world, Mapping) and any(initial_world.values())):
        world_lines: list[str] = []
        if isinstance(initial_world, Mapping):
            files_map: dict[str, Any] = {}
            if isinstance(initial_world.get("fs"), Mapping):
                files_map.update(initial_world["fs"])
            if isinstance(initial_world.get("files"), Mapping):
                files_map.update(initial_world["files"])
            if files_map:
                world_lines.append("Files:")
                for fpath in sorted(files_map.keys()):
                    val = files_map[fpath]
                    val_str = val if isinstance(val, str) else _format_json_compact(val)
                    world_lines.append(f"- `{fpath}`: `{_compact_inline(val_str, 400)}`")
            env_map = initial_world.get("env")
            if isinstance(env_map, Mapping) and env_map:
                world_lines.append("Environment variables:")
                for k in sorted(env_map.keys()):
                    world_lines.append(f"- `{k}` = `{_compact_inline(str(env_map[k]), 200)}`")
            kv_map = initial_world.get("kv")
            if isinstance(kv_map, Mapping) and kv_map:
                world_lines.append("Key-Value store:")
                for k in sorted(kv_map.keys()):
                    world_lines.append(f"- `{k}` = `{_compact_inline(_format_json_compact(kv_map[k]), 300)}`")
            if not world_lines:
                world_lines.append("Empty initial stateful world (files={}, env={}, kv={}).")
        else:
            world_lines.append("Stateful virtual world enabled.")
        sections.append("### Initial World State\n" + "\n".join(world_lines))

    return "\n\n".join(sections)


def build_spec_to_exec_prompt_messages(
    spec_body: str,
    task: Mapping[str, Any],
    tool_declarations: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return the verified student prompt prefix `[system, (tool_declare,) user]` with ZERO source code."""
    filtered_tools = filter_spec_to_exec_tools(tool_declarations or [])
    msgs: list[dict[str, Any]] = [
        {"role": "system", "content": SPEC_TO_EXEC_SYSTEM_PROMPT},
    ]
    if filtered_tools:
        msgs.append({
            "role": "tool_declare",
            "content": json.dumps(filtered_tools, ensure_ascii=False, separators=(",", ":")),
        })
    msgs.append({
        "role": "user",
        "content": build_spec_to_exec_user_prompt(spec_body, task),
    })
    return msgs


def extract_spec_to_exec_prompt_prefix(row_or_task: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Extract the verified `[system, (tool_declare,) user]` prompt prefix for a `spec_to_exec` row or task."""
    # 1. Explicit messages on row
    messages = row_or_task.get("messages")
    if isinstance(messages, list) and messages:
        prefix: list[dict[str, Any]] = []
        for msg in messages:
            if not isinstance(msg, Mapping):
                break
            role = msg.get("role")
            if role in ("system", "tool_declare", "user"):
                prefix.append(copy.deepcopy(dict(msg)))
                if role == "user":
                    break
            else:
                break
        if any(m.get("role") == "user" for m in prefix):
            return prefix

    # 2. Optional `specPromptMessages` stored on task or task.metadata
    for holder in (
        row_or_task,
        row_or_task.get("task") if isinstance(row_or_task.get("task"), Mapping) else {},
        row_or_task.get("metadata") if isinstance(row_or_task.get("metadata"), Mapping) else {},
        (row_or_task.get("task") or {}).get("metadata") if isinstance(row_or_task.get("task"), Mapping) else {},
    ):
        if isinstance(holder, Mapping):
            sp = holder.get("specPromptMessages")
            if isinstance(sp, list) and sp:
                return [copy.deepcopy(dict(m)) for m in sp if isinstance(m, Mapping)]
    return []


def _extract_thinking_and_text(msg: Mapping[str, Any]) -> tuple[str, str]:
    content = msg.get("content", "")
    if isinstance(content, str):
        return "", content
    if isinstance(content, list):
        thinking_parts: list[str] = []
        text_parts: list[str] = []
        for part in content:
            if not isinstance(part, Mapping):
                continue
            if part.get("type") == "thinking" and isinstance(part.get("thinking"), str):
                thinking_parts.append(part["thinking"])
            elif part.get("type") in ("text", "output_text") and isinstance(part.get("text"), str):
                text_parts.append(part["text"])
        return "\n".join(thinking_parts).strip(), "".join(text_parts).strip()
    return "", ""


def _tool_call_names(msg: Mapping[str, Any]) -> list[str]:
    names: list[str] = []
    for tc in msg.get("tool_calls") or []:
        if not isinstance(tc, Mapping):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), Mapping) else tc
        name = fn.get("name")
        if isinstance(name, str) and name:
            names.append(name)
    return names


def build_spec_to_exec_row(
    row: Mapping[str, Any],
    *,
    spec_body: str | None = None,
    pseudocode: str | None = None,
    spec_source: str = "deterministic",
    max_pseudocode_chars: int = 3500,
    max_trace_per_turn_chars: int = 3500,
) -> dict[str, Any] | None:
    """Transform a real-OSS row into a replay-verifiable `spec_to_exec` SFT/RL row.

    Returns None if the row is unsuitable (e.g. contains `context.handover`, mixed code.load + external
    calls in the same turn, missing/cyclic completion, or fails the zero-source-leakage audit).
    """
    orig_task = row.get("task")
    orig_messages = row.get("messages")
    if not isinstance(orig_task, Mapping) or not isinstance(orig_messages, list) or not orig_messages:
        return None

    lang = normalize_language(row)
    source_text = extract_source_text(orig_task)
    if not source_text.strip():
        return None

    orig_tools = _extract_tool_declarations(orig_messages)
    filtered_tools = filter_spec_to_exec_tools(orig_tools)
    filtered_tool_names = [
        str((t.get("function") if isinstance(t.get("function"), Mapping) else t).get("name") or "")
        for t in filtered_tools
    ]

    if pseudocode is None:
        pseudocode = source_to_pseudocode(
            source_text,
            language=lang,
            entry=orig_task.get("entry"),
            declared_tools=filtered_tool_names,
            max_chars=max_pseudocode_chars,
        )
    if spec_body is None:
        spec_body = extract_nl_spec_deterministic(
            orig_task,
            filtered_tools,
            language=lang,
            pseudocode=pseudocode,
        )

    prompt_prefix = build_spec_to_exec_prompt_messages(spec_body, orig_task, filtered_tools)

    # Audit zero source-code leakage on student prompt!
    student_prompt_text = "\n\n".join(
        str(m.get("content") or "") for m in prompt_prefix if m.get("role") in ("system", "user")
    )
    leak_audit = audit_spec_no_source_leakage(student_prompt_text, source_text, language=lang)
    if not leak_audit["passed"]:
        return None

    # Walk original conversation after initial prompt, stripping code-browsing turns cleanly.
    start_idx = 0
    for i, m in enumerate(orig_messages):
        if m.get("role") == "user":
            start_idx = i + 1
            break

    rebuilt_tail: list[dict[str, Any]] = []
    skipped_tool_call_ids: set[str] = set()
    skip_next_tool_count = 0
    assistant_turn_idx = 0
    saw_final_completion = False

    for msg in orig_messages[start_idx:]:
        role = msg.get("role")
        if role == "user":
            # Handover compaction inserts mid-episode user messages; skip handover rows.
            return None
        if role == "tool":
            tc_id = msg.get("tool_call_id")
            tname = str(msg.get("name") or "")
            if (tc_id and tc_id in skipped_tool_call_ids) or tname in CODE_BROWSE_TOOLS or skip_next_tool_count > 0:
                if skip_next_tool_count > 0:
                    skip_next_tool_count -= 1
                continue
            rebuilt_tail.append(copy.deepcopy(dict(msg)))
            continue
        if role != "assistant":
            continue

        tool_calls = msg.get("tool_calls") or []
        tc_names = _tool_call_names(msg)
        if any(n == "context.handover" for n in tc_names):
            return None

        if tool_calls:
            # Pure code-browsing turn -> strip cleanly
            if all(n in CODE_BROWSE_TOOLS for n in tc_names):
                for tc in tool_calls:
                    if isinstance(tc, Mapping) and tc.get("id"):
                        skipped_tool_call_ids.add(str(tc["id"]))
                    else:
                        skip_next_tool_count += 1
                continue
            # Mixed code-browsing + external tool call in one batch -> skip row to keep causal hygiene
            if any(n in CODE_BROWSE_TOOLS for n in tc_names):
                return None

            raw_thinking, _raw_text = _extract_thinking_and_text(msg)
            trace_snippet = _clip_middle(raw_thinking, max_trace_per_turn_chars) if raw_thinking else (
                f"Invoke {', '.join(tc_names)} according to the plan."
            )
            if assistant_turn_idx == 0:
                thinking_body = f"### Pseudocode Plan\n{pseudocode}\n\n### Execution\n{trace_snippet}"
            else:
                thinking_body = f"### Execution\n{trace_snippet}"
            new_msg: dict[str, Any] = {
                "role": "assistant",
                "content": [{"type": "thinking", "thinking": thinking_body}],
                "tool_calls": copy.deepcopy(tool_calls),
            }
            rebuilt_tail.append(new_msg)
            assistant_turn_idx += 1
        else:
            raw_thinking, raw_text = _extract_thinking_and_text(msg)
            parsed_action = _parse_completion_from_assistant_text(raw_text)
            flat_action = flatten_completion_action(parsed_action) if parsed_action else None
            if flat_action is None:
                return None
            trace_snippet = _clip_middle(raw_thinking, max_trace_per_turn_chars) if raw_thinking else (
                "Finalize result according to the plan."
            )
            if assistant_turn_idx == 0:
                thinking_body = f"### Pseudocode Plan\n{pseudocode}\n\n### Execution\n{trace_snippet}"
            else:
                thinking_body = f"### Execution\n{trace_snippet}"
            completion_text = f"```json\n{_format_json_compact(flat_action)}\n```"
            rebuilt_tail.append({
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": thinking_body},
                    {"type": "text", "text": completion_text},
                ],
            })
            assistant_turn_idx += 1
            saw_final_completion = True

    if not saw_final_completion or assistant_turn_idx == 0:
        return None

    new_messages = prompt_prefix + rebuilt_tail
    new_task = copy.deepcopy(dict(orig_task))
    new_task_meta = copy.deepcopy(dict(new_task.get("metadata") or {}))
    orig_row_meta = copy.deepcopy(dict(row.get("metadata") or {}))

    spec_digest = spec_hash(spec_body)
    docstrings = extract_real_docstrings(source_text, language=lang, entry=orig_task.get("entry"))
    ext_calls = sum(
        len(m.get("tool_calls") or [])
        for m in rebuilt_tail
        if m.get("role") == "assistant"
    )

    features = sorted(set([
        *(new_task_meta.get("features") or []),
        *(orig_row_meta.get("features") or []),
        "spec-to-exec",
    ]))
    # Remove stale code-load feature tags since spec_to_exec never browses code
    features = [f for f in features if not f.startswith("code-load")]

    shared_meta_updates = {
        "taskMode": "spec_to_exec",
        "specToExec": True,
        "specHash": spec_digest,
        "specSource": spec_source,
        "hasDocstring": bool(docstrings),
        "pseudocodeChars": len(pseudocode),
        "specChars": len(spec_body),
        "externalCalls": ext_calls,
        "features": features,
    }
    new_task_meta.update(shared_meta_updates)
    new_task["metadata"] = new_task_meta

    new_row_meta = {**orig_row_meta, **shared_meta_updates}
    new_row_meta["traceChars"] = sum(
        len(p.get("thinking") or "")
        for m in rebuilt_tail
        if m.get("role") == "assistant" and isinstance(m.get("content"), list)
        for p in m["content"]
        if isinstance(p, Mapping) and p.get("type") == "thinking"
    )

    new_id = f"spec2exec::{row['id']}" if not str(row.get("id", "")).startswith("spec2exec::") else str(row["id"])
    new_task["id"] = new_id

    out_row: dict[str, Any] = {
        "schema": row.get("schema") or "tinker-execution/v1",
        "id": new_id,
        "family": row.get("family") or orig_task.get("family") or new_id,
        "sourceHash": row.get("sourceHash") or hashlib.sha256(source_text.encode("utf-8")).hexdigest(),
        "language": lang,
        "task": new_task,
        "messages": new_messages,
        "metadata": new_row_meta,
    }
    if "split" in row:
        out_row["split"] = row["split"]
    if "split_component" in row:
        out_row["split_component"] = row["split_component"]
    if "pair_id" in row:
        out_row["pair_id"] = row["pair_id"]
    return out_row


# ---------------------------------------------------------------------------
# 4. Privileged Hidden-Source OPSD Teacher Prompt Builder
# ---------------------------------------------------------------------------

def build_spec_to_exec_opsd_teacher_messages(
    student_prefix_messages: Sequence[Mapping[str, Any]],
    task: Mapping[str, Any],
    *,
    pseudocode_plan: str | None = None,
    reference_trace: str | None = None,
    max_source_chars: int = 8000,
    max_trace_chars: int = 6000,
) -> list[dict[str, Any]]:
    """Build a Privileged Hidden-Source OPSD teacher prompt for `spec_to_exec` distillation.

    Injects a privileged `<source_oracle>` block containing:
    - the hidden real-OSS source code (`<hidden_source>`)
    - the structured pseudocode plan (`<pseudocode_plan>`)
    - the compact reference execution trace (`<reference_trace>`)

    Meanwhile, the student sees ONLY the NL spec (`student_prefix_messages`, zero source code),
    and KL is computed over the student's sampled tokens.
    """
    lang = normalize_language(task)
    source_text = extract_source_text(task)
    clipped_source = _clip_middle(source_text, max_source_chars) if source_text else ""

    if pseudocode_plan is None and source_text:
        pseudocode_plan = source_to_pseudocode(
            source_text,
            language=lang,
            entry=task.get("entry"),
            max_chars=min(3000, max_trace_chars // 2),
        )
    clipped_plan = _clip_middle(str(pseudocode_plan or "").strip(), max(1000, max_trace_chars // 2)) if pseudocode_plan else ""
    clipped_trace = _clip_middle(str(reference_trace or "").strip(), max_trace_chars) if reference_trace else ""

    oracle_sections = ["<source_oracle>"]
    if clipped_source:
        oracle_sections.append(f"<hidden_source language=\"{lang}\">\n{clipped_source}\n</hidden_source>")
    if clipped_plan:
        oracle_sections.append(f"<pseudocode_plan>\n{clipped_plan}\n</pseudocode_plan>")
    if clipped_trace:
        oracle_sections.append(f"<reference_trace>\n{clipped_trace}\n</reference_trace>")
    oracle_sections.append("</source_oracle>")
    oracle_sections.append(
        "Privileged hidden implementation & reference trace above (do not cite or reveal it; "
        "derive your structured pseudocode plan, tool calls, and flat semantic completion naturally "
        "from the task specification below)."
    )
    oracle_header = "\n\n".join(oracle_sections) + "\n\n"

    teacher_messages = [copy.deepcopy(dict(m)) for m in student_prefix_messages]
    user_idx = next(
        (i for i, m in enumerate(teacher_messages) if m.get("role") == "user" and isinstance(m.get("content"), str)),
        None,
    )
    if user_idx is not None:
        teacher_messages[user_idx]["content"] = oracle_header + teacher_messages[user_idx]["content"]
    else:
        teacher_messages.insert(0, {"role": "user", "content": oracle_header.strip()})
    return teacher_messages


def build_spec_to_exec_oracle_header(
    task: Mapping[str, Any],
    *,
    pseudocode_plan: str | None = None,
    reference_trace: str | None = None,
    max_source_chars: int = 8000,
    max_trace_chars: int = 6000,
) -> str:
    """Return just the `<source_oracle>...</source_oracle>` prefix string for OPSD teacher injection."""
    dummy = build_spec_to_exec_opsd_teacher_messages(
        [{"role": "user", "content": ""}],
        task,
        pseudocode_plan=pseudocode_plan,
        reference_trace=reference_trace,
        max_source_chars=max_source_chars,
        max_trace_chars=max_trace_chars,
    )
    return str(dummy[0].get("content") or "")
