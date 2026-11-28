#!/usr/bin/env python3
"""Wave 4 — Next-Gen Real-World Execution Data Builder (Python).

Builds >= 135 brand-new, genuinely executed, 2x deterministic, live-session-verified,
pre-exported Python execution tasks exercising all four brand-new Environment Un-Limits:
  - Track A (`executionKind: "cli"`): Real-world OSS-backed CLI tools, mini `pytest`
    test runners, and DevOps/Unix CLI utilities reading `argv`, `stdin`, `env`, and
    virtual FS files, producing exact `exitCode`, `stdout`, `stderr`, and
    `expectedFinalWorld` — with counterfactual flag/stdin/FS pairs.
  - Track B (`worldMode: "stateful"`): Multi-step live stateful virtual-world
    workflows (`fs.mkdir`, `fs.writeText`, `fs.readText`, `fs.appendText`,
    `fs.rename`, `fs.unlink`, `fs.copyFile`, `fs.readdir`, `fs.exists`,
    `fs.isFile`, `fs.isDir`, `fs.stat`, `kv.get/set/delete/has/keys`,
    `env.get/has/keys`, plus `http.request` & `shell.exec`), verified against
    `initialWorld` + `expectedFinalWorld` — with counterfactual world-state pairs.
  - Track C (>120-file OSS repos using `code.list` + `code.search` + `code.load`):
    Real-world cached Python OSS repositories with 140..450 `.py` files (strictly
    above `ADAPTIVE_MANIFEST_FILE_THRESHOLD = 120`), triggering the Adaptive
    Directory-Summary Manifest and demonstrating clean `code.list` / `code.search`
    -> `code.load` -> execution navigation within the 64,500-token context budget.

Every emitted row is verified 2x independently through live `PythonExecutionSession`
/ `create_cli_session` replays, checked for `_is_preexported_row` compatibility,
bounded within 64,500 total context tokens / 19,500 max turn tokens, and audited for
5-axis zero leakage against RealExecBench v1.
"""

from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import posixpath
import re
import sys
import traceback
import types
from typing import Any
import warnings

warnings.filterwarnings("ignore", category=SyntaxWarning)

try:
    import tiktoken as _tiktoken  # type: ignore[import-not-found]
    _TIKTOKEN_ENC = _tiktoken.get_encoding("cl100k_base")
except Exception:
    _TIKTOKEN_ENC = None

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TRAINING_DIR = str(_REPO_ROOT / "training")
if _TRAINING_DIR not in sys.path:
    sys.path.insert(0, _TRAINING_DIR)

from tinker_py.codebase import (  # noqa: E402
    ADAPTIVE_MANIFEST_FILE_THRESHOLD,
    CODE_LIST_OPERATION,
    CODE_LOAD_OPERATION,
    CODE_SEARCH_OPERATION,
    WHOLE_FILE_THRESHOLD_BYTES,
    VirtualCodebaseFinder,
    guest_filename_for,
    index_file_symbols,
    load_virtual_entry_module,
    normalize_codebase_files,
    resolve_enclosing_top_level_symbol,
)
from tinker_py.codec import encode_readable, realize_graph  # noqa: E402
from tinker_py.execution import (  # noqa: E402
    TINKER_PY_EXECUTION_SCHEMA,
    StatefulVirtualWorld,
    assistant_thinking_text,
    assistant_visible_text,
    create_cli_session,
    create_python_session,
    is_stateful_world_operation,
    prepare_python_task,
)

DEFAULT_REALEXEC_BENCHMARK = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/benchmark.jsonl")
DEFAULT_REALEXEC_MANIFEST = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/manifest.json")
DEFAULT_STAGE8_EVAL_MANIFEST = Path("/home/werg/tracing-js-self/runs/messy-v6-stage8/eval-manifest-260.json")
DEFAULT_OUTPUT_DIR = _REPO_ROOT / "runs/wave4-nextgen-cli-stateful-search"
OSS_CACHE_ROOTS = (Path("/tmp/oss-py-wave3-cache"), Path("/tmp/oss-py-scale-cache"))

MAX_CONTEXT_TOKENS = 64_500
MAX_INITIAL_PROMPT_TOKENS = 44_000
MAX_TURN_TOKENS = 19_500


# ---------------------------------------------------------------------------
# Token counting & schema helpers
# ---------------------------------------------------------------------------


def _json_compact(val: Any) -> str:
    s = json.dumps(val, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return s.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029").replace("\x85", "\\u0085")


def _count_tokens(text: str) -> int:
    if not text:
        return 0
    if _TIKTOKEN_ENC is not None:
        return len(_TIKTOKEN_ENC.encode(text, disallowed_special=()))
    return int(len(text) / 3.2) + 1


def _message_tokens(msg: dict[str, Any]) -> int:
    total = 4
    content = msg.get("content")
    if isinstance(content, str):
        total += _count_tokens(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                total += _count_tokens(str(part.get("thinking") or part.get("text") or ""))
    tcs = msg.get("tool_calls")
    if isinstance(tcs, list):
        total += _count_tokens(_json_compact(tcs))
    return total


def _episode_token_stats(messages: list[dict[str, Any]]) -> tuple[int, int, int]:
    total = 0
    max_turn = 0
    init_prompt = 0
    in_init = True
    for msg in messages:
        t = _message_tokens(msg)
        total += t
        if msg.get("role") == "assistant":
            in_init = False
            max_turn = max(max_turn, t)
        elif in_init:
            init_prompt += t
    return total, max_turn, init_prompt


def _is_preexported_row(item: dict[str, Any]) -> bool:
    return (
        isinstance(item, dict)
        and isinstance(item.get("messages"), list)
        and bool(item["messages"])
        and isinstance(item.get("sourceHash"), str)
        and bool(item["sourceHash"])
        and isinstance(item.get("task"), dict)
        and isinstance(item.get("split_component"), str)
        and bool(item["split_component"])
    )


def _make_assistant_tool_call(op: str, args: list[Any], call_id: str, thinking: str = "") -> dict[str, Any]:
    tc = [
        {
            "type": "function",
            "id": call_id,
            "function": {
                "name": op,
                "arguments": _json_compact({"arguments": args}),
            },
        }
    ]
    if thinking.strip():
        return {
            "role": "assistant",
            "content": [{"type": "thinking", "thinking": thinking.strip()}],
            "tool_calls": tc,
        }
    return {"role": "assistant", "content": "", "tool_calls": tc}


def _make_assistant_completion(action: dict[str, Any], thinking: str = "") -> dict[str, Any]:
    block = "```json\n" + _json_compact(action) + "\n```"
    if thinking.strip():
        return {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": thinking.strip()},
                {"type": "text", "text": block},
            ],
        }
    return {"role": "assistant", "content": block}


# ---------------------------------------------------------------------------
# Zero-leakage forbidden sets loader
# ---------------------------------------------------------------------------


def load_realexecbench_forbidden(
    benchmark_path: Path = DEFAULT_REALEXEC_BENCHMARK,
    manifest_path: Path = DEFAULT_REALEXEC_MANIFEST,
) -> dict[str, set[str]]:
    forbidden: dict[str, set[str]] = {
        "id": set(),
        "family": set(),
        "sourceHash": set(),
        "split_component": set(),
        "repo": set(),
    }
    if benchmark_path.exists():
        for line in benchmark_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            for k in ("id", "family", "sourceHash", "split_component"):
                v = row.get(k)
                if isinstance(v, str) and v:
                    forbidden[k].add(v)
            meta = row.get("metadata") or {}
            task = row.get("task") or {}
            for container in (row, meta, task):
                for rk in ("repo", "ossRepo", "sourceRepo"):
                    rv = container.get(rk)
                    if isinstance(rv, str) and rv:
                        forbidden["repo"].add(rv)
    if manifest_path.exists():
        m = json.loads(manifest_path.read_text(encoding="utf-8"))
        for ids in (m.get("task_ids_by_track") or {}).values():
            for tid in ids:
                if isinstance(tid, str) and tid:
                    forbidden["id"].add(tid)
    return forbidden


# ---------------------------------------------------------------------------
# Cached OSS repo file loader
# ---------------------------------------------------------------------------


def find_oss_repo_dir(repo_name: str) -> Path | None:
    for root in OSS_CACHE_ROOTS:
        cand = root / repo_name
        if cand.is_dir():
            return cand
    return None


def load_oss_py_files(
    repo_name: str,
    *,
    pkg_root: str | None = None,
    include_tests: bool = False,
    priority_subdirs: tuple[str, ...] = (),
    max_files: int = 380,
    max_file_bytes: int = 450_000,
) -> dict[str, str]:
    base = find_oss_repo_dir(repo_name)
    if base is None:
        raise FileNotFoundError(f"Cached OSS repo not found: {repo_name}")
    skip = {
        ".git", "__pycache__", "docs", "doc", "benchmarks", "benchmark",
        "examples", "example", "build", "dist", "node_modules", "fuzzing",
        "stubs", "artwork", "logo", ".tox", ".mypy_cache", ".pytest_cache",
        "scripts", "tools", "vendor_licenses", "changelog.d",
    }
    if not include_tests:
        skip.update({"tests", "test", "testing", "beartype_test", "tests_functional"})

    sr = (base / pkg_root) if pkg_root else base
    files: dict[str, str] = {}

    def _walk(walk_root: Path, rel_base: Path) -> None:
        if not walk_root.exists():
            return
        if walk_root.is_file():
            if walk_root.suffix == ".py" and walk_root.stat().st_size <= max_file_bytes:
                rel = walk_root.relative_to(rel_base).as_posix()
                if rel not in files:
                    try:
                        files[rel] = walk_root.read_text(encoding="utf-8")
                    except Exception:
                        pass
            return
        for r, dirs, fns in os.walk(walk_root):
            dirs[:] = sorted(d for d in dirs if d not in skip and not d.startswith("."))
            for fn in sorted(fns):
                if not fn.endswith(".py"):
                    continue
                fp = Path(r) / fn
                if fp.stat().st_size > max_file_bytes:
                    continue
                rel = fp.relative_to(rel_base).as_posix()
                if rel in files:
                    continue
                try:
                    files[rel] = fp.read_text(encoding="utf-8")
                except Exception:
                    continue
                if len(files) >= max_files:
                    return
            if len(files) >= max_files:
                return

    for psub in priority_subdirs:
        _walk(sr / psub, sr)
    _walk(sr, sr)
    if include_tests and pkg_root:
        for tname in ("tests", "test", "testing"):
            if (base / tname).exists() and len(files) < max_files:
                _walk(base / tname, base)
    return files


# ---------------------------------------------------------------------------
# Live Stateful Virtual World + CLI Python Runtime Harness
# ---------------------------------------------------------------------------


class _VirtualFileHandle:
    def __init__(self, runtime: _LiveWorldRuntime, path: str, mode: str) -> None:
        self._rt = runtime
        self._path = path
        self._mode = mode
        self._buf: list[str] = []
        self._read_content: str | None = None
        if "r" in mode and "w" not in mode and "a" not in mode:
            self._read_content = runtime.world_call("fs.readText", [path])
        self._pos = 0

    def __enter__(self) -> _VirtualFileHandle:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def read(self, size: int = -1) -> str:
        if self._read_content is None:
            return ""
        if size is None or size < 0:
            out = self._read_content[self._pos :]
            self._pos = len(self._read_content)
            return out
        out = self._read_content[self._pos : self._pos + size]
        self._pos += len(out)
        return out

    def readlines(self) -> list[str]:
        return self.read().splitlines(keepends=True)

    def __iter__(self):
        return iter(self.readlines())

    def write(self, data: str) -> int:
        self._buf.append(data)
        return len(data)

    def close(self) -> None:
        if "w" in self._mode:
            self._rt.world_call("fs.writeText", [self._path, "".join(self._buf)])
        elif "a" in self._mode:
            self._rt.world_call("fs.appendText", [self._path, "".join(self._buf)])


class _VirtualPath:
    def __init__(self, runtime: _LiveWorldRuntime, path: str) -> None:
        self._rt = runtime
        self._p = path

    def __str__(self) -> str:
        return self._p

    def __truediv__(self, other: Any) -> _VirtualPath:
        return _VirtualPath(self._rt, posixpath.join(self._p, str(other)))

    @property
    def name(self) -> str:
        return posixpath.basename(self._p)

    @property
    def parent(self) -> _VirtualPath:
        return _VirtualPath(self._rt, posixpath.dirname(self._p) or ".")

    def exists(self) -> bool:
        return bool(self._rt.world_call("fs.exists", [self._p]))

    def is_file(self) -> bool:
        return bool(self._rt.world_call("fs.isFile", [self._p]))

    def is_dir(self) -> bool:
        return bool(self._rt.world_call("fs.isDir", [self._p]))

    def read_text(self, encoding: str = "utf-8") -> str:
        return str(self._rt.world_call("fs.readText", [self._p]))

    def write_text(self, data: str, encoding: str = "utf-8") -> int:
        self._rt.world_call("fs.writeText", [self._p, data])
        return len(data)

    def mkdir(self, parents: bool = False, exist_ok: bool = False) -> None:
        opts = {"recursive": bool(parents)} if not parents else None
        args = [self._p, opts] if opts is not None else [self._p]
        self._rt.world_call("fs.mkdir", args)

    def unlink(self) -> None:
        self._rt.world_call("fs.unlink", [self._p])

    def rename(self, target: Any) -> _VirtualPath:
        dst = str(target)
        self._rt.world_call("fs.rename", [self._p, dst])
        return _VirtualPath(self._rt, dst)

    def iterdir(self) -> list[_VirtualPath]:
        names = self._rt.world_call("fs.readdir", [self._p])
        return [_VirtualPath(self._rt, posixpath.join(self._p, n)) for n in names]


class _LiveWorldRuntime:
    """Executes Python code live against StatefulVirtualWorld + mocked HTTP/shell,
    recording every tool call in exact execution order."""

    def __init__(
        self,
        initial_world: dict[str, Any] | None = None,
        http_handlers: list[dict[str, Any]] | None = None,
        shell_handlers: list[dict[str, Any]] | None = None,
    ) -> None:
        self.world = StatefulVirtualWorld(initial_world or {})
        self.http_queue = list(http_handlers or [])
        self.shell_queue = list(shell_handlers or [])
        self.recorded_calls: list[dict[str, Any]] = []
        self.non_world_fixture_calls: list[dict[str, Any]] = []

    def _raise_world_error(self, err_obj: dict[str, Any]) -> None:
        name = err_obj.get("name", "OSError")
        msg = err_obj.get("message", "virtual world error")
        exc_map = {
            "FileNotFoundError": FileNotFoundError,
            "FileExistsError": FileExistsError,
            "NotADirectoryError": NotADirectoryError,
            "IsADirectoryError": IsADirectoryError,
            "PermissionError": PermissionError,
        }
        cls = exc_map.get(name, OSError)
        raise cls(msg)

    def world_call(self, op: str, args: list[Any]) -> Any:
        status, value = self.world.execute(op, args)
        self.recorded_calls.append({
            "operation": op,
            "arguments": copy.deepcopy(args),
            "status": status,
            "result": copy.deepcopy(value),
        })
        if status == "rejected":
            self._raise_world_error(value)
        return value

    def http_call(self, req: dict[str, Any]) -> dict[str, Any]:
        clean_req: dict[str, Any] = {
            "method": str(req.get("method", "GET")).upper(),
            "url": str(req["url"]),
        }
        if req.get("headers"):
            clean_req["headers"] = {str(k): str(v) for k, v in req["headers"].items()}
        if req.get("body") is not None:
            clean_req["body"] = str(req["body"])
        if not self.http_queue:
            raise RuntimeError(f"Unexpected http.request: {clean_req}")
        spec = self.http_queue.pop(0)
        status = spec.get("status", "fulfilled")
        result = copy.deepcopy(spec["result"])
        rec = {
            "operation": "http.request",
            "arguments": [clean_req],
            "status": status,
            "result": result,
        }
        self.recorded_calls.append(rec)
        self.non_world_fixture_calls.append(copy.deepcopy(rec))
        if status == "rejected":
            raise RuntimeError(result.get("message", "HTTP request failed"))
        return result

    def shell_call(self, cmd_args: list[str], *, shell: bool = False) -> dict[str, Any]:
        payload = {"args": list(cmd_args), "shell": bool(shell)}
        if not self.shell_queue:
            raise RuntimeError(f"Unexpected shell.exec: {payload}")
        spec = self.shell_queue.pop(0)
        status = spec.get("status", "fulfilled")
        result = copy.deepcopy(spec["result"])
        rec = {
            "operation": "shell.exec",
            "arguments": [payload],
            "status": status,
            "result": result,
        }
        self.recorded_calls.append(rec)
        self.non_world_fixture_calls.append(copy.deepcopy(rec))
        if status == "rejected":
            raise RuntimeError(result.get("message", "shell.exec failed"))
        return result

    def build_namespace_bindings(self) -> dict[str, Any]:
        rt = self

        class _FsProxy:
            @staticmethod
            def exists(p: str) -> bool:
                return bool(rt.world_call("fs.exists", [str(p)]))

            @staticmethod
            def is_file(p: str) -> bool:
                return bool(rt.world_call("fs.isFile", [str(p)]))

            @staticmethod
            def is_dir(p: str) -> bool:
                return bool(rt.world_call("fs.isDir", [str(p)]))

            @staticmethod
            def stat(p: str) -> dict[str, Any]:
                return dict(rt.world_call("fs.stat", [str(p)]))

            @staticmethod
            def readdir(p: str) -> list[str]:
                return list(rt.world_call("fs.readdir", [str(p)]))

            @staticmethod
            def read_text(p: str) -> str:
                return str(rt.world_call("fs.readText", [str(p)]))

            @staticmethod
            def write_text(p: str, text: str) -> None:
                rt.world_call("fs.writeText", [str(p), str(text)])

            @staticmethod
            def append_text(p: str, text: str) -> None:
                rt.world_call("fs.appendText", [str(p), str(text)])

            @staticmethod
            def mkdir(p: str) -> None:
                rt.world_call("fs.mkdir", [str(p)])

            @staticmethod
            def unlink(p: str) -> None:
                rt.world_call("fs.unlink", [str(p)])

            @staticmethod
            def rename(old_p: str, new_p: str) -> None:
                rt.world_call("fs.rename", [str(old_p), str(new_p)])

            @staticmethod
            def copy_file(src_p: str, dst_p: str) -> None:
                rt.world_call("fs.copyFile", [str(src_p), str(dst_p)])

        class _KvProxy:
            @staticmethod
            def get(k: str) -> Any:
                return rt.world_call("kv.get", [str(k)])

            @staticmethod
            def set(k: str, v: Any) -> None:
                rt.world_call("kv.set", [str(k), v])

            @staticmethod
            def delete(k: str) -> bool:
                return bool(rt.world_call("kv.delete", [str(k)]))

            @staticmethod
            def has(k: str) -> bool:
                return bool(rt.world_call("kv.has", [str(k)]))

            @staticmethod
            def keys() -> list[str]:
                return list(rt.world_call("kv.keys", []))

        class _EnvProxy:
            @staticmethod
            def get(k: str, default: Any = None) -> Any:
                val = rt.world_call("env.get", [str(k)])
                return default if val is None else val

            @staticmethod
            def has(k: str) -> bool:
                return bool(rt.world_call("env.has", [str(k)]))

            @staticmethod
            def keys() -> list[str]:
                return list(rt.world_call("env.keys", []))

        class _HttpProxy:
            @staticmethod
            def request(method: str, url: str, headers: dict[str, str] | None = None, body: str | None = None) -> dict[str, Any]:
                req: dict[str, Any] = {"method": method, "url": url}
                if headers:
                    req["headers"] = headers
                if body is not None:
                    req["body"] = body
                return rt.http_call(req)

        class _ShellProxy:
            @staticmethod
            def exec(args: list[str], *, shell: bool = False) -> dict[str, Any]:
                return rt.shell_call(args, shell=shell)

        def _vopen(path: Any, mode: str = "r", encoding: str = "utf-8") -> _VirtualFileHandle:
            return _VirtualFileHandle(rt, str(path), mode)

        def _vpath(p: Any) -> _VirtualPath:
            return _VirtualPath(rt, str(p))

        return {
            "fs": _FsProxy(),
            "kv": _KvProxy(),
            "env": _EnvProxy(),
            "http": _HttpProxy(),
            "shell": _ShellProxy(),
            "vopen": _vopen,
            "VPath": _vpath,
        }


def _execute_python_live(
    *,
    source: str | None = None,
    files: dict[str, str] | None = None,
    entry_file: str | None = None,
    entry: str = "run",
    args: list[Any] | None = None,
    execution_kind: str = "function",
    argv: list[str] | None = None,
    stdin_text: str = "",
    initial_world: dict[str, Any] | None = None,
    http_handlers: list[dict[str, Any]] | None = None,
    shell_handlers: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute Python single-file or multi-file program/CLI live and record all calls,
    code.load events, stdout/stderr/exitCode (or return/throw outcome), and finalWorld."""
    rt = _LiveWorldRuntime(initial_world, http_handlers, shell_handlers)
    bindings = rt.build_namespace_bindings()

    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()

    code_load_events: list[dict[str, Any]] = []
    finder: VirtualCodebaseFinder | None = None
    pre_modules = set(sys.modules.keys())
    orig_argv = sys.argv
    orig_stdin = sys.stdin
    orig_stdout = sys.stdout
    orig_stderr = sys.stderr
    orig_trace = sys.gettrace()

    try:
        if execution_kind == "cli":
            sys.argv = list(argv or ["python", entry_file or "cli.py"])
            sys.stdin = io.StringIO(stdin_text)
            sys.stdout = stdout_buf
            sys.stderr = stderr_buf

        guest_builtins = dict(__builtins__ if isinstance(__builtins__, dict) else __builtins__.__dict__)
        if execution_kind == "cli":
            def _cli_print(*pargs: Any, sep: str = " ", end: str = "\n", file: Any = None, flush: bool = False) -> None:
                target = stdout_buf if file is None else file
                target.write(sep.join(str(a) for a in pargs) + end)
            guest_builtins["print"] = _cli_print

        if files is not None and entry_file is not None:
            norm_files, norm_entry, _ = normalize_codebase_files(files, entry_file)
            file_bytes = {p: len(s.encode("utf-8")) for p, s in norm_files.items()}
            file_indices = {p: index_file_symbols(s, p) for p, s in norm_files.items()}
            guest_to_rel = {guest_filename_for(p): p for p in norm_files}
            loaded_files = {norm_entry}
            loaded_syms: set[tuple[str, str]] = set()
            trace_enabled = False

            def _trace_calls(frame: Any, event: str, arg: Any) -> Any:
                if not trace_enabled or event != "call":
                    return None
                rel = guest_to_rel.get(frame.f_code.co_filename)
                if rel is None or rel in loaded_files:
                    return None
                idx = file_indices[rel]
                sym = resolve_enclosing_top_level_symbol(idx, frame.f_code.co_firstlineno)
                if sym is None or file_bytes[rel] <= WHOLE_FILE_THRESHOLD_BYTES:
                    loaded_files.add(rel)
                    req: dict[str, Any] = {"path": rel}
                else:
                    key = (rel, sym)
                    if key in loaded_syms:
                        return None
                    loaded_syms.add(key)
                    req = {"path": rel, "symbol": sym}
                rt.recorded_calls.append({
                    "operation": CODE_LOAD_OPERATION,
                    "arguments": [req],
                    "status": "fulfilled",
                    "result": None,
                })
                code_load_events.append(req)
                return None

            entry_mod, finder = load_virtual_entry_module(norm_files, norm_entry, guest_builtins, bindings)
            fn = getattr(entry_mod, entry)
            trace_enabled = True
            sys.settrace(_trace_calls)
        else:
            assert source is not None
            ns: dict[str, Any] = {"__builtins__": guest_builtins, "__name__": "__main__", **bindings}
            exec(compile(source, "<wave4>", "exec"), ns)
            fn = ns[entry]

        if execution_kind == "cli":
            exit_code = 0
            try:
                ret = fn(list(argv[1:] if argv and len(argv) >= 1 else []))
                if isinstance(ret, int) and not isinstance(ret, bool):
                    exit_code = ret
            except SystemExit as se:
                if se.code is None:
                    exit_code = 0
                elif isinstance(se.code, int):
                    exit_code = int(se.code)
                else:
                    stderr_buf.write(str(se.code) + "\n")
                    exit_code = 1
            except Exception as exc:
                stderr_buf.write(f"{type(exc).__name__}: {exc}\n")
                exit_code = 1
            return {
                "kind": "cli",
                "exitCode": exit_code,
                "stdout": stdout_buf.getvalue(),
                "stderr": stderr_buf.getvalue(),
                "recorded_calls": rt.recorded_calls,
                "non_world_fixture_calls": rt.non_world_fixture_calls,
                "final_world": rt.world.snapshot(),
                "code_load_events": code_load_events,
            }
        else:
            call_args = copy.deepcopy(args or [])
            try:
                val = fn(*call_args)
                outcome = {
                    "kind": "return",
                    "arguments": encode_readable(call_args),
                    "value": encode_readable(val),
                }
            except Exception as exc:
                outcome = {
                    "kind": "throw",
                    "arguments": encode_readable(call_args),
                    "value": {"name": type(exc).__name__, "message": str(exc)},
                }
            return {
                "kind": outcome["kind"],
                "expectedOutcome": outcome,
                "recorded_calls": rt.recorded_calls,
                "non_world_fixture_calls": rt.non_world_fixture_calls,
                "final_world": rt.world.snapshot(),
                "code_load_events": code_load_events,
            }
    finally:
        sys.settrace(orig_trace)
        sys.argv = orig_argv
        sys.stdin = orig_stdin
        sys.stdout = orig_stdout
        sys.stderr = orig_stderr
        if finder is not None:
            if finder in sys.meta_path:
                sys.meta_path.remove(finder)
            for mod_name in finder.managed_module_names():
                sys.modules.pop(mod_name, None)
        for mod_name in list(sys.modules.keys()):
            if mod_name not in pre_modules:
                sys.modules.pop(mod_name, None)


def _replay_and_verify_twice(
    task: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    is_cli: bool,
) -> dict[str, Any]:
    """Replay full conversation through TWO fresh live grading sessions and verify
    100% deterministic pass, exact initial prompt, and exact observations."""
    grades: list[dict[str, Any]] = []
    for run_idx in range(2):
        prepared = prepare_python_task(task, trace_format="actions-only")
        sess = create_cli_session(prepared) if is_cli else create_python_session(prepared)
        try:
            init_len = len(sess.messages)
            if messages[:init_len] != sess.messages:
                raise AssertionError(f"Replay #{run_idx + 1}: initial prompt mismatch")
            idx = init_len
            gen_tokens = 0
            while idx < len(messages):
                msg = messages[idx]
                idx += 1
                if msg.get("role") != "assistant":
                    raise AssertionError(f"Replay #{run_idx + 1}: expected assistant turn at {idx - 1}")
                gen_tokens += _message_tokens(msg)
                step_res = sess.step(msg, gen_tokens)
                if step_res["done"]:
                    if not step_res["grade"]["success"] or not step_res["grade"]["complete"]:
                        raise AssertionError(
                            f"Replay #{run_idx + 1}: failed grade={step_res['grade']}"
                        )
                    if idx != len(messages):
                        raise AssertionError(f"Replay #{run_idx + 1}: trailing messages after done")
                else:
                    for obs in step_res["messages"]:
                        if idx >= len(messages) or messages[idx] != obs:
                            raise AssertionError(
                                f"Replay #{run_idx + 1}: observation mismatch at msg {idx}"
                            )
                        idx += 1
            final_grade = sess.grade()
            if not final_grade["success"] or not final_grade["complete"]:
                raise AssertionError(f"Replay #{run_idx + 1}: incomplete grade={final_grade}")
            grades.append(final_grade)
        finally:
            sess.close()

    if grades[0] != grades[1]:
        raise AssertionError("2x live replay grades differed!")
    return grades[0]


def _build_verified_live_row(
    *,
    task_id: str,
    family: str,
    track: str,
    split_component: str,
    source: str | None = None,
    files: dict[str, str] | None = None,
    entry_file: str | None = None,
    entry: str = "run",
    args: list[Any] | None = None,
    execution_kind: str = "function",
    argv: list[str] | None = None,
    stdin_text: str = "",
    world_mode: str = "scripted",
    initial_world: dict[str, Any] | None = None,
    http_handlers: list[dict[str, Any]] | None = None,
    shell_handlers: list[dict[str, Any]] | None = None,
    declared_tools: list[str] | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute live 2x for determinism, build causal messages via live session, and
    replay-verify 2x independently."""
    run1 = _execute_python_live(
        source=source,
        files=files,
        entry_file=entry_file,
        entry=entry,
        args=args,
        execution_kind=execution_kind,
        argv=argv,
        stdin_text=stdin_text,
        initial_world=initial_world,
        http_handlers=http_handlers,
        shell_handlers=shell_handlers,
    )
    run2 = _execute_python_live(
        source=source,
        files=files,
        entry_file=entry_file,
        entry=entry,
        args=args,
        execution_kind=execution_kind,
        argv=argv,
        stdin_text=stdin_text,
        initial_world=initial_world,
        http_handlers=http_handlers,
        shell_handlers=shell_handlers,
    )
    if run1 != run2:
        raise AssertionError(f"{task_id}: non-deterministic live execution across 2 runs")

    expected_final_world: dict[str, Any] | None = None
    if world_mode == "stateful":
        iw = initial_world or {}
        snap = run1["final_world"]
        efw: dict[str, Any] = {}
        if "fs" in iw or snap["fs"]:
            efw["fs"] = snap["fs"]
        if "kv" in iw or snap["kv"]:
            efw["kv"] = snap["kv"]
        expected_final_world = efw

    # Collect extra declared tools for http.request / shell.exec when used
    decl = set(declared_tools or [])
    for c in run1["non_world_fixture_calls"]:
        decl.add(c["operation"])

    task: dict[str, Any] = {
        "id": task_id,
        "family": family,
        "language": "py",
        "entry": entry,
        "args": encode_readable(args or []),
        "fixture": {"calls": run1["non_world_fixture_calls"]},
    }
    if files is not None and entry_file is not None:
        task["files"] = files
        task["entryFile"] = entry_file
    else:
        assert source is not None
        task["source"] = source
    if execution_kind == "cli":
        task["executionKind"] = "cli"
        task["argv"] = list(argv or ["python", entry_file or "cli.py"])
        task["stdin"] = stdin_text
        task["expectedCli"] = {
            "exitCode": run1["exitCode"],
            "stdout": run1["stdout"],
            "stderr": run1["stderr"],
        }
    else:
        task["expectedOutcome"] = run1["expectedOutcome"]
    if world_mode == "stateful":
        task["worldMode"] = "stateful"
        task["initialWorld"] = copy.deepcopy(initial_world or {})
        task["expectedFinalWorld"] = expected_final_world
    if decl:
        task["declaredTools"] = sorted(decl)

    prepared = prepare_python_task(task, trace_format="actions-only")
    sess = create_cli_session(prepared) if execution_kind == "cli" else create_python_session(prepared)
    try:
        messages = copy.deepcopy(sess.messages)
        call_seq = 0
        # Batch consecutive code.load calls when helpful or emit in causal order
        for rec in run1["recorded_calls"]:
            call_seq += 1
            op = rec["operation"]
            cargs = encode_readable(rec["arguments"])
            cid = f"call_{call_seq}"
            if op == CODE_LOAD_OPERATION:
                target_p = rec["arguments"][0].get("path", "")
                target_sym = rec["arguments"][0].get("symbol")
                think = f"Load {target_p}" + (f" ({target_sym})" if target_sym else "") + " to trace imported logic."
            elif op.startswith("fs.") or op.startswith("kv.") or op.startswith("env."):
                think = f"Execute stateful world operation {op}({', '.join(repr(a)[:60] for a in rec['arguments'])})."
            else:
                think = f"Invoke external operation {op}."
            asst = _make_assistant_tool_call(op, cargs, cid, thinking=think)
            step_res = sess.step(asst, 0)
            if step_res["done"]:
                raise AssertionError(f"{task_id}: unexpected early done at call #{call_seq} ({op}): {step_res['grade']}")
            messages.append(asst)
            messages.extend(step_res["messages"])

        if execution_kind == "cli":
            comp_action = {
                "type": "complete",
                "kind": "cli",
                "exitCode": run1["exitCode"],
                "stdout": run1["stdout"],
                "stderr": run1["stderr"],
            }
            comp_think = f"CLI finished with exitCode={run1['exitCode']}, stdout={len(run1['stdout'])}B, stderr={len(run1['stderr'])}B."
        else:
            eo = run1["expectedOutcome"]
            comp_action = {
                "type": "complete",
                "kind": eo["kind"],
                "arguments": eo["arguments"],
                "value": eo["value"],
            }
            comp_think = f"Execution completed ({eo['kind']}); final virtual world state verified."
        final_asst = _make_assistant_completion(comp_action, thinking=comp_think)
        fin = sess.step(final_asst, 0)
        if not fin["done"] or not fin["grade"]["success"] or not fin["grade"]["complete"]:
            raise AssertionError(f"{task_id}: completion failed: {fin['grade']}")
        messages.append(final_asst)
    finally:
        sess.close()

    total_tok, max_turn_tok, init_prompt_tok = _episode_token_stats(messages)
    if total_tok > MAX_CONTEXT_TOKENS or max_turn_tok > MAX_TURN_TOKENS or init_prompt_tok > MAX_INITIAL_PROMPT_TOKENS:
        raise ValueError(
            f"{task_id}: token budget exceeded (total={total_tok}, init={init_prompt_tok}, maxTurn={max_turn_tok})"
        )

    grade = _replay_and_verify_twice(prepared["task"], messages, is_cli=(execution_kind == "cli"))

    meta: dict[str, Any] = {
        "wave": "wave4",
        "track": track,
        "language": "py",
        "executionKind": execution_kind,
        "worldMode": world_mode,
        "sourceVerified": True,
        "replayVerified2x": True,
        "initialPromptTokens": init_prompt_tok,
        "totalContextTokens": total_tok,
        "maxTurnTokens": max_turn_tok,
        "externalCalls": grade["expectedExternalCalls"],
        "codeLoadCalls": grade["codeLoadCalls"],
        "worldCalls": grade.get("worldCalls", 0),
        "fileCount": len(files) if files else 1,
        **(extra_meta or {}),
    }
    row = {
        "schema": TINKER_PY_EXECUTION_SCHEMA,
        "id": prepared["id"],
        "family": prepared["family"],
        "sourceHash": prepared["sourceHash"],
        "split_component": split_component,
        "task": prepared["task"],
        "messages": messages,
        "metadata": meta,
    }
    if not _is_preexported_row(row):
        raise AssertionError(f"{task_id}: failed _is_preexported_row check")
    return row


# ---------------------------------------------------------------------------
# TRACK A — Real-World CLI & Test-Runner Tasks (executionKind: "cli")
# ---------------------------------------------------------------------------


def build_track_a_py_tasks() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    def _add(spec: dict[str, Any]) -> None:
        try:
            row = _build_verified_live_row(track="track_a_cli", **spec)
            rows.append(row)
        except Exception as exc:
            print(f"[Track A PY SKIP] {spec.get('task_id')}: {type(exc).__name__}: {exc}", file=sys.stderr)

    # --- A1: 12 Real OSS Library-Backed Multi-File CLI Tools (2-3 counterfactuals each) ---
    oss_cli_specs: list[dict[str, Any]] = [
        # 1. tomli TOML query/validator CLI
        {
            "repo": "hukkin__tomli",
            "pkg_root": "src",
            "family": "w4py-cli-tomli-query",
            "cli_code": """import argparse, json, sys
import tomli

def main(argv):
    p = argparse.ArgumentParser(prog="tomlq")
    p.add_argument("--file", default=None)
    p.add_argument("--key", default=None)
    p.add_argument("--out", default=None)
    try:
        ns = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    raw = fs.read_text(ns.file) if ns.file else sys.stdin.read()
    try:
        doc = tomli.loads(raw)
    except Exception as exc:
        sys.stderr.write(f"toml error: {exc}\\n")
        return 2
    val = doc
    if ns.key:
        for part in ns.key.split("."):
            if not isinstance(val, dict) or part not in val:
                sys.stderr.write(f"missing key: {ns.key}\\n")
                return 1
            val = val[part]
    rendered = json.dumps(val, sort_keys=True) + "\\n"
    if ns.out:
        fs.write_text(ns.out, rendered)
    sys.stdout.write(rendered)
    return 0
""",
            "cases": [
                ("ok-nested-out", ["tomlq", "--file", "/cfg/app.toml", "--key", "server.port", "--out", "/tmp/port.json"], "", {"fs": {"/cfg/app.toml": "[server]\nhost = '0.0.0.0'\nport = 8443\n"}}, "stateful"),
                ("missing-key", ["tomlq", "--file", "/cfg/app.toml", "--key", "server.tls"], "", {"fs": {"/cfg/app.toml": "[server]\nhost = '0.0.0.0'\nport = 8443\n"}}, "stateful"),
                ("syntax-error", ["tomlq"], "[broken\nx = = 1\n", None, "scripted"),
            ],
        },
        # 2. tomli-w JSON-to-TOML serializer CLI
        {
            "repo": "hukkin__tomli-w",
            "pkg_root": "src",
            "family": "w4py-cli-tomli-w-emit",
            "cli_code": """import argparse, json, sys
import tomli_w

def main(argv):
    p = argparse.ArgumentParser(prog="json2toml")
    p.add_argument("--multiline", action="store_true")
    p.add_argument("--out", default=None)
    try:
        ns = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    try:
        data = json.loads(sys.stdin.read())
    except Exception as exc:
        sys.stderr.write(f"invalid json: {exc}\\n")
        return 2
    if not isinstance(data, dict):
        sys.stderr.write("root must be a JSON object\\n")
        return 1
    out = tomli_w.dumps(data, multiline_strings=ns.multiline)
    if ns.out:
        fs.write_text(ns.out, out)
    sys.stdout.write(out)
    return 0
""",
            "cases": [
                ("ok-write", ["json2toml", "--out", "/out/cfg.toml"], '{"service":{"name":"api","replicas":3}}', {"fs": {"/out/README": "gen"}}, "stateful"),
                ("non-object-err", ["json2toml"], "[1, 2, 3]", None, "scripted"),
            ],
        },
        # 3. iniconfig INI inspector CLI
        {
            "repo": "pytest-dev__iniconfig",
            "pkg_root": "src",
            "family": "w4py-cli-iniconfig-inspect",
            "cli_code": """import argparse, json, sys
from iniconfig import IniConfig

def main(argv):
    p = argparse.ArgumentParser(prog="iniq")
    p.add_argument("--file", required=True)
    p.add_argument("--section", required=True)
    p.add_argument("--key", default=None)
    try:
        ns = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    text = fs.read_text(ns.file)
    ini = IniConfig(ns.file, text)
    if ns.section not in ini:
        sys.stderr.write(f"section not found: {ns.section}\\n")
        return 1
    sec = dict(ini[ns.section])
    if ns.key:
        if ns.key not in sec:
            sys.stderr.write(f"key not found: {ns.key}\\n")
            return 1
        sys.stdout.write(sec[ns.key] + "\\n")
    else:
        sys.stdout.write(json.dumps(sec, sort_keys=True) + "\\n")
    return 0
""",
            "cases": [
                ("ok-section", ["iniq", "--file", "/repo/pytest.ini", "--section", "pytest"], "", {"fs": {"/repo/pytest.ini": "[pytest]\naddopts = -q\ntestpaths = tests\n"}}, "stateful"),
                ("missing-sec", ["iniq", "--file", "/repo/pytest.ini", "--section", "mypy"], "", {"fs": {"/repo/pytest.ini": "[pytest]\naddopts = -q\n"}}, "stateful"),
            ],
        },
        # 4. semver CLI bump/compare/write
        {
            "repo": "python-semver__python-semver",
            "pkg_root": "src",
            "family": "w4py-cli-semver-tool",
            "cli_code": """import argparse, sys
import semver

def main(argv):
    p = argparse.ArgumentParser(prog="semv")
    p.add_argument("cmd", choices=["bump", "match"])
    p.add_argument("version")
    p.add_argument("arg")
    p.add_argument("--write", default=None)
    try:
        ns = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    try:
        v = semver.Version.parse(ns.version)
    except ValueError as exc:
        sys.stderr.write(f"bad version: {exc}\\n")
        return 2
    if ns.cmd == "bump":
        if ns.arg == "major": nxt = str(v.bump_major())
        elif ns.arg == "minor": nxt = str(v.bump_minor())
        elif ns.arg == "patch": nxt = str(v.bump_patch())
        else:
            sys.stderr.write(f"unknown part: {ns.arg}\\n")
            return 2
        if ns.write:
            fs.write_text(ns.write, nxt + "\\n")
        sys.stdout.write(nxt + "\\n")
        return 0
    ok = v.match(ns.arg)
    sys.stdout.write(("match\\n") if ok else ("no-match\\n"))
    return 0 if ok else 1
""",
            "cases": [
                ("bump-minor-write", ["semv", "bump", "2.4.9", "minor", "--write", "/app/VERSION"], "", {"fs": {"/app/VERSION": "2.4.9\n"}}, "stateful"),
                ("match-fail", ["semv", "match", "1.8.0", ">=2.0.0"], "", None, "scripted"),
                ("invalid-semver", ["semv", "bump", "v1.bad", "patch"], "", None, "scripted"),
            ],
        },
        # 5. pathspec .gitignore matcher CLI
        {
            "repo": "cpburnz__python-pathspec",
            "pkg_root": None,
            "family": "w4py-cli-pathspec-ignore",
            "cli_code": """import argparse, sys
import pathspec

def main(argv):
    p = argparse.ArgumentParser(prog="ignchk")
    p.add_argument("--ignore-file", required=True)
    p.add_argument("--invert", action="store_true")
    try:
        ns = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    patterns = fs.read_text(ns.ignore_file).splitlines()
    spec = pathspec.PathSpec.from_lines("gitwildmatch", patterns)
    candidates = [ln.strip() for ln in sys.stdin.read().splitlines() if ln.strip()]
    matched = [c for c in candidates if (not spec.match_file(c) if ns.invert else spec.match_file(c))]
    for m in matched:
        sys.stdout.write(m + "\\n")
    return 0 if matched else 1
""",
            "cases": [
                ("ignored-only", ["ignchk", "--ignore-file", "/repo/.gitignore"], "app.py\ndebug.log\nkeep.log\nbuild/out.o\n", {"fs": {"/repo/.gitignore": "*.log\n!keep.log\nbuild/\n"}}, "stateful"),
                ("inverted-kept", ["ignchk", "--ignore-file", "/repo/.gitignore", "--invert"], "app.py\ndebug.log\nkeep.log\nbuild/out.o\n", {"fs": {"/repo/.gitignore": "*.log\n!keep.log\nbuild/\n"}}, "stateful"),
            ],
        },
        # 6. pyjson5 JSON5 transpiler CLI
        {
            "repo": "dpranke__pyjson5",
            "pkg_root": None,
            "family": "w4py-cli-json5-fmt",
            "cli_code": """import argparse, json, sys
import json5

def main(argv):
    p = argparse.ArgumentParser(prog="json5fmt")
    p.add_argument("--sort-keys", action="store_true")
    p.add_argument("--out", default=None)
    try:
        ns = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    try:
        obj = json5.loads(sys.stdin.read())
    except Exception as exc:
        sys.stderr.write(f"json5 parse error: {exc}\\n")
        return 2
    text = json.dumps(obj, sort_keys=ns.sort_keys, separators=(",", ":")) + "\\n"
    if ns.out:
        fs.write_text(ns.out, text)
    sys.stdout.write(text)
    return 0
""",
            "cases": [
                ("valid-sorted", ["json5fmt", "--sort-keys", "--out", "/tmp/clean.json"], "{ // cfg\n z: 1, a: [2, 3,], }\n", {"fs": {}}, "stateful"),
                ("bad-syntax", ["json5fmt"], "{ a: [1, 2 }", None, "scripted"),
            ],
        },
        # 7. hjson config parser CLI
        {
            "repo": "hjson__hjson-py",
            "pkg_root": None,
            "family": "w4py-cli-hjson-conv",
            "cli_code": """import argparse, json, sys
import hjson

def main(argv):
    p = argparse.ArgumentParser(prog="hjsonq")
    p.add_argument("--require-key", action="append", default=[])
    try:
        ns = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    data = dict(hjson.loads(sys.stdin.read()))
    missing = [k for k in ns.require_key if k not in data]
    if missing:
        sys.stderr.write("missing: " + ",".join(missing) + "\\n")
        return 1
    sys.stdout.write(json.dumps(data, sort_keys=True) + "\\n")
    return 0
""",
            "cases": [
                ("all-keys-ok", ["hjsonq", "--require-key", "host", "--require-key", "port"], "# db\nhost: db.local\nport: 5432\n", None, "scripted"),
                ("missing-req", ["hjsonq", "--require-key", "host", "--require-key", "password"], "host: db.local\nport: 5432\n", None, "scripted"),
            ],
        },
        # 8. dpath deep query/mutate CLI
        {
            "repo": "dpath-maintainers__dpath-python",
            "pkg_root": None,
            "family": "w4py-cli-dpath-query",
            "cli_code": """import argparse, json, sys
import dpath

def main(argv):
    p = argparse.ArgumentParser(prog="dpathcli")
    p.add_argument("action", choices=["get", "values", "set"])
    p.add_argument("glob")
    p.add_argument("--val", default=None)
    p.add_argument("--file", required=True)
    try:
        ns = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    doc = json.loads(fs.read_text(ns.file))
    if ns.action == "values":
        res = dpath.values(doc, ns.glob)
        sys.stdout.write(json.dumps(res) + "\\n")
        return 0 if res else 1
    if ns.action == "get":
        try:
            res = dpath.get(doc, ns.glob)
        except KeyError:
            sys.stderr.write(f"not found: {ns.glob}\\n")
            return 1
        sys.stdout.write(json.dumps(res) + "\\n")
        return 0
    dpath.set(doc, ns.glob, json.loads(ns.val))
    fs.write_text(ns.file, json.dumps(doc, sort_keys=True))
    sys.stdout.write("updated\\n")
    return 0
""",
            "cases": [
                ("values-glob", ["dpathcli", "values", "services/*/port", "--file", "/cfg/mesh.json"], "", {"fs": {"/cfg/mesh.json": '{"services":{"api":{"port":8080},"auth":{"port":8081}}}'}}, "stateful"),
                ("set-inplace", ["dpathcli", "set", "services/api/port", "--val", "9090", "--file", "/cfg/mesh.json"], "", {"fs": {"/cfg/mesh.json": '{"services":{"api":{"port":8080}}}'}}, "stateful"),
            ],
        },
        # 9. price-parser invoice extractor CLI
        {
            "repo": "scrapinghub__price-parser",
            "pkg_root": None,
            "family": "w4py-cli-price-extract",
            "cli_code": """import argparse, json, sys
from price_parser import Price

def main(argv):
    p = argparse.ArgumentParser(prog="pricecli")
    p.add_argument("--strict", action="store_true")
    try:
        ns = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    out = []
    for ln in sys.stdin.read().splitlines():
        if not ln.strip(): continue
        pr = Price.fromstring(ln)
        if pr.amount is None:
            if ns.strict:
                sys.stderr.write(f"unparseable: {ln}\\n")
                return 1
            continue
        out.append({"amount": str(pr.amount), "currency": pr.currency})
    sys.stdout.write(json.dumps(out) + "\\n")
    return 0
""",
            "cases": [
                ("lenient-ok", ["pricecli"], "$19.95\nno-price-here\n€42,50\n", None, "scripted"),
                ("strict-fail", ["pricecli", "--strict"], "$19.95\nno-price-here\n", None, "scripted"),
            ],
        },
        # 10. jsonpointer RFC 6901 CLI
        {
            "repo": "stefankoegl__python-json-pointer",
            "pkg_root": None,
            "family": "w4py-cli-jsonpointer",
            "cli_code": """import argparse, json, sys
import jsonpointer

def main(argv):
    p = argparse.ArgumentParser(prog="jptr")
    p.add_argument("pointer")
    p.add_argument("--set", dest="set_val", default=None)
    try:
        ns = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    doc = json.loads(sys.stdin.read())
    try:
        if ns.set_val is not None:
            res = jsonpointer.set_pointer(doc, ns.pointer, json.loads(ns.set_val), inplace=False)
            sys.stdout.write(json.dumps(res, sort_keys=True) + "\\n")
        else:
            res = jsonpointer.resolve_pointer(doc, ns.pointer)
            sys.stdout.write(json.dumps(res, sort_keys=True) + "\\n")
        return 0
    except Exception as exc:
        sys.stderr.write(f"pointer error: {exc}\\n")
        return 1
""",
            "cases": [
                ("resolve-escaped", ["jptr", "/a~1b/1"], '{"a/b":["x","y","z"]}', None, "scripted"),
                ("set-pointer", ["jptr", "/meta/ver", "--set", "2"], '{"meta":{"ver":1}}', None, "scripted"),
                ("missing-target", ["jptr", "/nope/0"], '{"a":1}', None, "scripted"),
            ],
        },
        # 11. croniter schedule CLI
        {
            "repo": "kiorky__croniter",
            "pkg_root": "src",
            "family": "w4py-cli-croniter-next",
            "cli_code": """import argparse, sys
from datetime import datetime
from croniter import croniter

def main(argv):
    p = argparse.ArgumentParser(prog="cronnext")
    p.add_argument("expr")
    p.add_argument("--base", default="2025-01-01T00:00:00")
    p.add_argument("-n", type=int, default=3)
    try:
        ns = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    if not croniter.is_valid(ns.expr):
        sys.stderr.write(f"invalid cron: {ns.expr}\\n")
        return 2
    base = datetime.fromisoformat(ns.base)
    it = croniter(ns.expr, base)
    for _ in range(ns.n):
        sys.stdout.write(it.get_next(datetime).isoformat() + "\\n")
    return 0
""",
            "cases": [
                ("valid-3", ["cronnext", "*/20 9 * * *", "--base", "2025-03-01T08:50:00", "-n", "3"], "", None, "scripted"),
                ("invalid-expr", ["cronnext", "99 99 * * *"], "", None, "scripted"),
            ],
        },
        # 12. ConfigObj CLI
        {
            "repo": "DiffSK__configobj",
            "pkg_root": "src",
            "family": "w4py-cli-configobj-edit",
            "cli_code": """import argparse, json, sys
from configobj import ConfigObj

def main(argv):
    p = argparse.ArgumentParser(prog="cfgobj")
    p.add_argument("--file", required=True)
    p.add_argument("--section", required=True)
    p.add_argument("--set", dest="set_kv", default=None)
    try:
        ns = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    lines = fs.read_text(ns.file).splitlines()
    cfg = ConfigObj(lines)
    if ns.section not in cfg:
        sys.stderr.write(f"unknown section: {ns.section}\\n")
        return 1
    if ns.set_kv:
        k, v = ns.set_kv.split("=", 1)
        cfg[ns.section][k] = v
        fs.write_text(ns.file, "\\n".join(cfg.write()) + "\\n")
    sys.stdout.write(json.dumps(dict(cfg[ns.section]), sort_keys=True) + "\\n")
    return 0
""",
            "cases": [
                ("read-sec", ["cfgobj", "--file", "/etc/svc.ini", "--section", "cache"], "", {"fs": {"/etc/svc.ini": "[cache]\nttl = 60\nbackend = mem\n"}}, "stateful"),
                ("mutate-sec", ["cfgobj", "--file", "/etc/svc.ini", "--section", "cache", "--set", "ttl=120"], "", {"fs": {"/etc/svc.ini": "[cache]\nttl = 60\nbackend = mem\n"}}, "stateful"),
            ],
        },
    ]

    for spec in oss_cli_specs:
        base_files = load_oss_py_files(spec["repo"], pkg_root=spec["pkg_root"], max_files=60)
        base_files["cli.py"] = spec["cli_code"]
        for suffix, argv, stdin_s, iw, wmode in spec["cases"]:
            _add({
                "task_id": f"{spec['family']}-{suffix}",
                "family": spec["family"],
                "split_component": f"w4py:{spec['family']}",
                "files": copy.deepcopy(base_files),
                "entry_file": "cli.py",
                "entry": "main",
                "execution_kind": "cli",
                "argv": argv,
                "stdin_text": stdin_s,
                "world_mode": wmode,
                "initial_world": iw,
                "extra_meta": {"ossRepo": spec["repo"], "cliKind": "oss-library-cli"},
            })

    # --- A2: 6 Mini `pytest` Multi-File Test-Runner CLI Suites (2-3 counterfactuals each) ---
    pytest_runner_code = """import argparse, json, sys

def run_suite(tests, pattern=None, fail_fast=False, report_path=None):
    selected = [(name, fn) for name, fn in tests if (not pattern or pattern in name)]
    passed, failed = 0, []
    for name, fn in selected:
        try:
            fn()
            passed += 1
            sys.stdout.write(f"PASSED {name}\\n")
        except AssertionError as exc:
            failed.append((name, str(exc) or "assertion failed"))
            sys.stdout.write(f"FAILED {name}: {failed[-1][1]}\\n")
            if fail_fast:
                break
        except Exception as exc:
            failed.append((name, f"{type(exc).__name__}: {exc}"))
            sys.stdout.write(f"ERROR {name}: {failed[-1][1]}\\n")
            if fail_fast:
                break
    summary = f"summary: {passed} passed, {len(failed)} failed (of {len(selected)} selected)\\n"
    sys.stdout.write(summary)
    if report_path:
        fs.write_text(report_path, json.dumps({"passed": passed, "failed": [n for n, _ in failed], "selected": len(selected)}, sort_keys=True))
    return 1 if failed else 0

def cli_dispatch(argv, tests):
    p = argparse.ArgumentParser(prog="mini-pytest")
    p.add_argument("-k", dest="pattern", default=None)
    p.add_argument("-x", "--exitfirst", action="store_true")
    p.add_argument("--report", default=None)
    try:
        ns = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    return run_suite(tests, pattern=ns.pattern, fail_fast=ns.exitfirst, report_path=ns.report)
"""

    mini_pytest_suites = [
        (
            "w4py-pytest-ledger",
            {
                "app/ledger.py": """def apply_entries(balance, entries):
    for kind, amt in entries:
        if kind == "credit": balance += amt
        elif kind == "debit":
            if amt > balance: raise ValueError("overdraft")
            balance -= amt
    return balance
""",
                "tests/test_ledger.py": """from app.ledger import apply_entries
def test_credit_debit():
    assert apply_entries(100, [("credit", 50), ("debit", 30)]) == 120
def test_overdraft_raises():
    try:
        apply_entries(20, [("debit", 25)])
        assert False, "expected overdraft"
    except ValueError as e:
        assert "overdraft" in str(e)
def test_strict_fee():
    mode = env.get("FEE_MODE", "off")
    res = apply_entries(100, [("debit", 10)])
    expected = 89 if mode == "on" else 90
    assert res == expected, f"got {res} expected {expected}"
TESTS = [("test_credit_debit", test_credit_debit), ("test_overdraft_raises", test_overdraft_raises), ("test_strict_fee", test_strict_fee)]
""",
            },
            [
                ("all-pass", ["mini-pytest", "--report", "/tmp/report.json"], {"fs": {}, "env": {"FEE_MODE": "off"}}, "stateful"),
                ("env-fail", ["mini-pytest", "--report", "/tmp/report.json"], {"fs": {}, "env": {"FEE_MODE": "on"}}, "stateful"),
                ("filter-k-pass", ["mini-pytest", "-k", "overdraft"], {"fs": {}, "env": {"FEE_MODE": "on"}}, "stateful"),
            ],
        ),
        (
            "w4py-pytest-router",
            {
                "app/router.py": """def match_route(pattern, path):
    pp, sp = pattern.strip("/").split("/"), path.strip("/").split("/")
    if len(pp) != len(sp): return None
    params = {}
    for a, b in zip(pp, sp):
        if a.startswith(":"): params[a[1:]] = b
        elif a != b: return None
    return params
""",
                "tests/test_router.py": """from app.router import match_route
def test_static():
    assert match_route("/api/health", "/api/health") == {}
def test_param():
    assert match_route("/users/:id/posts/:pid", "/users/7/posts/99") == {"id": "7", "pid": "99"}
def test_trailing_bug():
    assert match_route("/v1/:item", "/v1/a/b") == {"item": "a/b"}, "nested slash mismatch"
def test_after_fail():
    assert match_route("/a", "/b") is None
TESTS = [("test_static", test_static), ("test_param", test_param), ("test_trailing_bug", test_trailing_bug), ("test_after_fail", test_after_fail)]
""",
            },
            [
                ("full-run-1fail", ["mini-pytest"], None, "scripted"),
                ("failfast-x", ["mini-pytest", "-x"], None, "scripted"),
                ("filter-param-ok", ["mini-pytest", "-k", "param"], None, "scripted"),
            ],
        ),
        (
            "w4py-pytest-policy",
            {
                "app/policy.py": """def allow_deploy(env_name, checks_ok, approvers):
    if not checks_ok: return False
    if env_name == "prod": return approvers >= 2
    return approvers >= 1
""",
                "tests/test_policy.py": """from app.policy import allow_deploy
def test_staging_ok():
    assert allow_deploy("staging", True, 1) is True
def test_prod_two():
    assert allow_deploy("prod", True, 2) is True
def test_prod_one_denied():
    assert allow_deploy("prod", True, 1) is False
TESTS = [("test_staging_ok", test_staging_ok), ("test_prod_two", test_prod_two), ("test_prod_one_denied", test_prod_one_denied)]
""",
            },
            [
                ("pass-report", ["mini-pytest", "--report", "/ci/junit.json"], {"fs": {}}, "stateful"),
                ("bad-flag-exit2", ["mini-pytest", "--unknown-flag"], None, "scripted"),
            ],
        ),
        (
            "w4py-pytest-csv-etl",
            {
                "app/etl.py": """def normalize_rows(rows):
    return [{"id": int(r["id"]), "score": round(float(r["score"]), 1)} for r in rows if r.get("active") == "1"]
""",
                "tests/test_etl.py": """from app.etl import normalize_rows
def test_filters_inactive():
    out = normalize_rows([{"id": "1", "score": "9.14", "active": "1"}, {"id": "2", "score": "5.0", "active": "0"}])
    assert out == [{"id": 1, "score": 9.1}]
def test_rounding():
    out = normalize_rows([{"id": "3", "score": "2.66", "active": "1"}])
    assert out[0]["score"] == 2.7
TESTS = [("test_filters_inactive", test_filters_inactive), ("test_rounding", test_rounding)]
""",
            },
            [
                ("all-pass", ["mini-pytest", "--report", "/out/etl.json"], {"fs": {}}, "stateful"),
                ("k-rounding", ["mini-pytest", "-k", "round"], None, "scripted"),
            ],
        ),
        (
            "w4py-pytest-ttl-cache",
            {
                "app/cache.py": """class TTLCache:
    def __init__(self, ttl):
        self.ttl = ttl
        self.store = {}
    def put(self, k, v, now):
        self.store[k] = (v, now + self.ttl)
    def get(self, k, now):
        item = self.store.get(k)
        if not item or now >= item[1]: return None
        return item[0]
""",
                "tests/test_cache.py": """from app.cache import TTLCache
def test_hit_before_expiry():
    c = TTLCache(10); c.put("a", 1, 100)
    assert c.get("a", 109) == 1
def test_miss_at_boundary():
    c = TTLCache(10); c.put("a", 1, 100)
    assert c.get("a", 110) is None
def test_boundary_expect_hit_fails():
    c = TTLCache(10); c.put("a", 1, 100)
    assert c.get("a", 110) == 1, "expired at exact ttl boundary"
TESTS = [("test_hit_before_expiry", test_hit_before_expiry), ("test_miss_at_boundary", test_miss_at_boundary), ("test_boundary_expect_hit_fails", test_boundary_expect_hit_fails)]
""",
            },
            [
                ("full-1fail", ["mini-pytest"], None, "scripted"),
                ("filter-hit-ok", ["mini-pytest", "-k", "hit_before"], None, "scripted"),
            ],
        ),
        (
            "w4py-pytest-dag-topo",
            {
                "app/dag.py": """def topo_sort(edges):
    nodes = sorted({u for e in edges for u in e})
    indeg = {n: 0 for n in nodes}
    adj = {n: [] for n in nodes}
    for u, v in edges:
        adj[u].append(v); indeg[v] += 1
    q = [n for n in nodes if indeg[n] == 0]
    out = []
    while q:
        q.sort()
        cur = q.pop(0)
        out.append(cur)
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            if indeg[nxt] == 0: q.append(nxt)
    if len(out) != len(nodes): raise ValueError("cycle")
    return out
""",
                "tests/test_dag.py": """from app.dag import topo_sort
def test_linear():
    assert topo_sort([("a", "b"), ("b", "c")]) == ["a", "b", "c"]
def test_cycle_error():
    try:
        topo_sort([("a", "b"), ("b", "a")])
        assert False, "expected cycle"
    except ValueError as e:
        assert "cycle" in str(e)
TESTS = [("test_linear", test_linear), ("test_cycle_error", test_cycle_error)]
""",
            },
            [
                ("pass-all", ["mini-pytest", "--report", "/tmp/dag.json"], {"fs": {}}, "stateful"),
                ("filter-cycle", ["mini-pytest", "-k", "cycle"], None, "scripted"),
            ],
        ),
    ]

    for fam, pkg_files, cases in mini_pytest_suites:
        test_mod = next(k for k in pkg_files if k.startswith("tests/test_"))[:-3].replace("/", ".")
        all_files = {
            "app/__init__.py": "",
            "tests/__init__.py": "",
            "runner_lib.py": pytest_runner_code,
            **pkg_files,
            "run_tests.py": f"from runner_lib import cli_dispatch\nfrom {test_mod} import TESTS\n\ndef main(argv):\n    return cli_dispatch(argv, TESTS)\n",
        }
        for suffix, argv, iw, wmode in cases:
            _add({
                "task_id": f"{fam}-{suffix}",
                "family": fam,
                "split_component": f"w4py:{fam}",
                "files": copy.deepcopy(all_files),
                "entry_file": "run_tests.py",
                "entry": "main",
                "execution_kind": "cli",
                "argv": argv,
                "stdin_text": "",
                "world_mode": wmode,
                "initial_world": iw,
                "extra_meta": {"cliKind": "mini-pytest-runner"},
            })

    # --- A3: 6 Classic Unix / DevOps CLI Utilities (with counterfactual flag/stdin/env/FS pairs) ---
    unix_clis = [
        (
            "w4py-cli-envsubst",
            """import argparse, re, sys

def main(argv):
    p = argparse.ArgumentParser(prog="envsubst")
    p.add_argument("--strict", action="store_true")
    p.add_argument("--out", default=None)
    try:
        ns = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    tpl = sys.stdin.read()
    missing = []
    def repl(m):
        name = m.group(1)
        val = env.get(name)
        if val is None:
            missing.append(name)
            return ""
        return val
    rendered = re.sub(r"\\$\\{([A-Z0-9_]+)\\}", repl, tpl)
    if ns.strict and missing:
        sys.stderr.write("unset vars: " + ",".join(sorted(set(missing))) + "\\n")
        return 1
    if ns.out:
        fs.write_text(ns.out, rendered)
    sys.stdout.write(rendered)
    return 0
""",
            [
                ("ok-write", ["envsubst", "--strict", "--out", "/etc/app.conf"], "host=${HOST}\nport=${PORT}\n", {"fs": {}, "env": {"HOST": "10.0.0.5", "PORT": "8080"}}, "stateful"),
                ("strict-missing", ["envsubst", "--strict"], "host=${HOST}\nkey=${API_KEY}\n", {"fs": {}, "env": {"HOST": "10.0.0.5"}}, "stateful"),
                ("lenient-missing", ["envsubst"], "host=${HOST}\nkey=${API_KEY}\n", {"fs": {}, "env": {"HOST": "10.0.0.5"}}, "stateful"),
            ],
        ),
        (
            "w4py-cli-csv-agg",
            """import argparse, csv, io, json, sys

def main(argv):
    p = argparse.ArgumentParser(prog="csvagg")
    p.add_argument("--group-by", required=True)
    p.add_argument("--sum-col", required=True)
    p.add_argument("--min-total", type=float, default=None)
    try:
        ns = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    reader = csv.DictReader(io.StringIO(sys.stdin.read()))
    totals = {}
    for row in reader:
        k = row[ns.group_by]
        totals[k] = round(totals.get(k, 0.0) + float(row[ns.sum_col]), 2)
    if ns.min_total is not None:
        totals = {k: v for k, v in totals.items() if v >= ns.min_total}
    sys.stdout.write(json.dumps(totals, sort_keys=True) + "\\n")
    return 0 if totals else 1
""",
            [
                ("all-groups", ["csvagg", "--group-by", "dept", "--sum-col", "cost"], "dept,cost\neng,120.5\nops,40.0\neng,79.5\n", None, "scripted"),
                ("filtered-empty", ["csvagg", "--group-by", "dept", "--sum-col", "cost", "--min-total", "500"], "dept,cost\neng,120.5\nops,40.0\n", None, "scripted"),
            ],
        ),
        (
            "w4py-cli-log-audit",
            """import argparse, json, sys

def main(argv):
    p = argparse.ArgumentParser(prog="logaudit")
    p.add_argument("--file", required=True)
    p.add_argument("--max-errors", type=int, default=0)
    try:
        ns = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    counts = {"INFO": 0, "WARN": 0, "ERROR": 0}
    for ln in fs.read_text(ns.file).splitlines():
        for lvl in counts:
            if ln.startswith(lvl + " "):
                counts[lvl] += 1
    sys.stdout.write(json.dumps(counts, sort_keys=True) + "\\n")
    if counts["ERROR"] > ns.max_errors:
        sys.stderr.write(f"error budget exceeded: {counts['ERROR']} > {ns.max_errors}\\n")
        return 1
    return 0
""",
            [
                ("budget-ok", ["logaudit", "--file", "/var/log/app.log", "--max-errors", "2"], "", {"fs": {"/var/log/app.log": "INFO boot\nWARN slow\nERROR timeout\nINFO ok\n"}}, "stateful"),
                ("budget-exceeded", ["logaudit", "--file", "/var/log/app.log", "--max-errors", "0"], "", {"fs": {"/var/log/app.log": "INFO boot\nERROR timeout\nERROR retry\n"}}, "stateful"),
            ],
        ),
        (
            "w4py-cli-dotenv-lint",
            """import argparse, sys

def main(argv):
    p = argparse.ArgumentParser(prog="dotenvlint")
    p.add_argument("--file", required=True)
    p.add_argument("--fix", action="store_true")
    try:
        ns = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    raw = fs.read_text(ns.file)
    pairs = {}
    dups = []
    for ln in raw.splitlines():
        s = ln.strip()
        if not s or s.startswith("#"): continue
        k, v = s.split("=", 1)
        if k in pairs: dups.append(k)
        pairs[k] = v
    normalized = "\\n".join(f"{k}={pairs[k]}" for k in sorted(pairs)) + "\\n"
    if ns.fix:
        fs.write_text(ns.file, normalized)
        sys.stdout.write(f"fixed {len(pairs)} keys (removed {len(dups)} dups)\\n")
        return 0
    if dups or raw != normalized:
        sys.stderr.write(f"lint failed: dups={dups} sorted={raw == normalized}\\n")
        return 1
    sys.stdout.write("clean\\n")
    return 0
""",
            [
                ("check-fail", ["dotenvlint", "--file", "/app/.env"], "", {"fs": {"/app/.env": "Z=1\nA=2\nZ=3\n"}}, "stateful"),
                ("fix-writes", ["dotenvlint", "--file", "/app/.env", "--fix"], "", {"fs": {"/app/.env": "Z=1\nA=2\nZ=3\n"}}, "stateful"),
                ("already-clean", ["dotenvlint", "--file", "/app/.env"], "", {"fs": {"/app/.env": "A=2\nZ=3\n"}}, "stateful"),
            ],
        ),
        (
            "w4py-cli-sha-manifest",
            """import argparse, hashlib, json, sys

def main(argv):
    p = argparse.ArgumentParser(prog="shamanifest")
    p.add_argument("cmd", choices=["generate", "verify"])
    p.add_argument("--dir", required=True)
    p.add_argument("--manifest", required=True)
    try:
        ns = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    names = sorted(fs.readdir(ns.dir))
    hashes = {n: hashlib.sha256(fs.read_text(ns.dir.rstrip("/") + "/" + n).encode()).hexdigest()[:16] for n in names}
    if ns.cmd == "generate":
        fs.write_text(ns.manifest, json.dumps(hashes, sort_keys=True))
        sys.stdout.write(f"wrote {len(hashes)} digests\\n")
        return 0
    expected = json.loads(fs.read_text(ns.manifest))
    bad = [k for k in sorted(set(expected) | set(hashes)) if expected.get(k) != hashes.get(k)]
    if bad:
        sys.stderr.write("mismatch: " + ",".join(bad) + "\\n")
        return 1
    sys.stdout.write("verified ok\\n")
    return 0
""",
            [
                ("generate", ["shamanifest", "generate", "--dir", "/pkg", "--manifest", "/pkg.sha"], "", {"fs": {"/pkg/a.txt": "alpha", "/pkg/b.txt": "beta"}}, "stateful"),
                ("verify-ok", ["shamanifest", "verify", "--dir", "/pkg", "--manifest", "/pkg.sha"], "", {"fs": {"/pkg/a.txt": "alpha", "/pkg.sha": '{"a.txt":"8ed3f6ad685b959e"}'}}, "stateful"),
                ("verify-tampered", ["shamanifest", "verify", "--dir", "/pkg", "--manifest", "/pkg.sha"], "", {"fs": {"/pkg/a.txt": "tampered", "/pkg.sha": '{"a.txt":"8ed3f6ad685b959e"}'}}, "stateful"),
            ],
        ),
        (
            "w4py-cli-md-toc",
            """import argparse, re, sys

def main(argv):
    p = argparse.ArgumentParser(prog="mdtoc")
    p.add_argument("--file", required=True)
    p.add_argument("--write", default=None)
    try:
        ns = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    lines = fs.read_text(ns.file).splitlines()
    toc = []
    for ln in lines:
        m = re.match(r"^(#{1,3})\\s+(.+)$", ln)
        if m:
            lvl = len(m.group(1))
            title = m.group(2).strip()
            slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
            toc.append("  " * (lvl - 1) + f"- [{title}](#{slug})")
    if not toc:
        sys.stderr.write("no headings found\\n")
        return 1
    out = "\\n".join(toc) + "\\n"
    if ns.write:
        fs.write_text(ns.write, out)
    sys.stdout.write(out)
    return 0
""",
            [
                ("toc-write", ["mdtoc", "--file", "/docs/guide.md", "--write", "/docs/TOC.md"], "", {"fs": {"/docs/guide.md": "# Intro\nText\n## Quick Start\n### Flags\n"}}, "stateful"),
                ("no-headings", ["mdtoc", "--file", "/docs/plain.md"], "", {"fs": {"/docs/plain.md": "Just plain text.\n"}}, "stateful"),
            ],
        ),
    ]

    for fam, src, cases in unix_clis:
        for suffix, argv, stdin_s, iw, wmode in cases:
            _add({
                "task_id": f"{fam}-{suffix}",
                "family": fam,
                "split_component": f"w4py:{fam}",
                "source": src,
                "entry": "main",
                "execution_kind": "cli",
                "argv": argv,
                "stdin_text": stdin_s,
                "world_mode": wmode,
                "initial_world": iw,
                "extra_meta": {"cliKind": "unix-devops-cli"},
            })

    return rows


# ---------------------------------------------------------------------------
# TRACK B — Live Stateful Virtual World Tasks (worldMode: "stateful")
# ---------------------------------------------------------------------------


def build_track_b_py_tasks() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    def _add(spec: dict[str, Any]) -> None:
        try:
            row = _build_verified_live_row(track="track_b_stateful_world", world_mode="stateful", **spec)
            rows.append(row)
        except Exception as exc:
            print(f"[Track B PY SKIP] {spec.get('task_id')}: {type(exc).__name__}: {exc}", file=sys.stderr)

    # 20 distinct stateful workflow families, each with 2-3 counterfactual initialWorld states!
    workflows: list[dict[str, Any]] = [
        # 1. Atomic staging & rename publish
        {
            "family": "w4py-sw-atomic-publish",
            "source": """def run(slug, body):
    if fs.exists("/srv/publish.lock"):
        return {"status": "locked", "rev": kv.get("rev")}
    fs.write_text("/srv/publish.lock", slug)
    fs.mkdir("/srv/releases")
    draft = f"/srv/releases/{slug}.tmp"
    final = f"/srv/releases/{slug}.txt"
    fs.write_text(draft, body)
    fs.rename(draft, final)
    fs.unlink("/srv/publish.lock")
    rev = (kv.get("rev") or 0) + 1
    kv.set("rev", rev)
    kv.set("latest", slug)
    return {"status": "published", "rev": rev}
""",
            "args": ["v4", "release-notes-v4"],
            "cases": [
                ("unlocked-publishes", {"fs": {"/srv/releases/v3.txt": "old"}, "kv": {"rev": 3}}, [], []),
                ("locked-aborts", {"fs": {"/srv/publish.lock": "other", "/srv/releases/v3.txt": "old"}, "kv": {"rev": 3}}, [], []),
            ],
        },
        # 2. WAL log compactor
        {
            "family": "w4py-sw-wal-compactor",
            "source": """import json
def run():
    segs = sorted(n for n in fs.readdir("/wal") if n.endswith(".log"))
    limit = int(env.get("COMPACT_MIN", "2"))
    if len(segs) < limit:
        return {"compacted": False, "segments": len(segs)}
    state = json.loads(fs.read_text("/wal/snapshot.json")) if fs.exists("/wal/snapshot.json") else {}
    for seg in segs:
        p = "/wal/" + seg
        for ln in fs.read_text(p).splitlines():
            k, v = ln.split("=", 1)
            state[k] = int(v)
        fs.unlink(p)
    fs.write_text("/wal/snapshot.json", json.dumps(state, sort_keys=True))
    kv.set("wal_epoch", (kv.get("wal_epoch") or 0) + 1)
    return {"compacted": True, "keys": len(state)}
""",
            "args": [],
            "cases": [
                ("compacts-2segs", {"fs": {"/wal/001.log": "a=1\nb=2\n", "/wal/002.log": "b=9\nc=4\n", "/wal/snapshot.json": '{"a":0}'}, "kv": {"wal_epoch": 5}, "env": {"COMPACT_MIN": "2"}}, [], []),
                ("below-threshold", {"fs": {"/wal/001.log": "a=1\n"}, "kv": {"wal_epoch": 5}, "env": {"COMPACT_MIN": "3"}}, [], []),
            ],
        },
        # 3. Config migrator with backup + rollback
        {
            "family": "w4py-sw-config-migrator",
            "source": """import json
def run():
    cur_ver = kv.get("schema_version") or 1
    if cur_ver >= 2:
        return {"migrated": False, "version": cur_ver}
    fs.copy_file("/etc/app.json", "/etc/app.json.bak")
    cfg = json.loads(fs.read_text("/etc/app.json"))
    if "port" not in cfg:
        fs.copy_file("/etc/app.json.bak", "/etc/app.json")
        fs.unlink("/etc/app.json.bak")
        return {"migrated": False, "error": "missing-port"}
    cfg["listen"] = f"0.0.0.0:{cfg.pop('port')}"
    cfg["version"] = 2
    fs.write_text("/etc/app.json", json.dumps(cfg, sort_keys=True))
    kv.set("schema_version", 2)
    return {"migrated": True, "listen": cfg["listen"]}
""",
            "args": [],
            "cases": [
                ("upgrades-v1-to-v2", {"fs": {"/etc/app.json": '{"port":8080,"name":"web"}'}, "kv": {"schema_version": 1}}, [], []),
                ("already-v2", {"fs": {"/etc/app.json": '{"listen":"0.0.0.0:8080","version":2}'}, "kv": {"schema_version": 2}}, [], []),
                ("missing-port-rollback", {"fs": {"/etc/app.json": '{"name":"broken"}'}, "kv": {"schema_version": 1}}, [], []),
            ],
        },
        # 4. DLQ HTTP replayer (hybrid stateful FS/KV + strict http.request!)
        {
            "family": "w4py-sw-dlq-replayer",
            "source": """def run():
    url = env.get("INGEST_URL")
    jobs = sorted(fs.readdir("/var/dlq"))
    ok, fail = 0, 0
    for name in jobs:
        src = "/var/dlq/" + name
        payload = fs.read_text(src)
        resp = http.request("POST", url, {"Content-Type": "application/json"}, payload)
        if resp["status"] == 200:
            fs.rename(src, "/var/done/" + name)
            ok += 1
        else:
            fs.append_text("/var/dlq.err", f"{name}:{resp['status']}\\n")
            fail += 1
    kv.set("dlq_ok", (kv.get("dlq_ok") or 0) + ok)
    kv.set("dlq_fail", (kv.get("dlq_fail") or 0) + fail)
    return {"ok": ok, "fail": fail}
""",
            "args": [],
            "cases": [
                (
                    "all-200-moved",
                    {"fs": {"/var/dlq/j1.json": '{"id":1}', "/var/dlq/j2.json": '{"id":2}'}, "kv": {"dlq_ok": 1, "dlq_fail": 0}, "env": {"INGEST_URL": "https://ingest.test/v1"}},
                    [
                        {"status": "fulfilled", "result": {"status": 200, "url": "https://ingest.test/v1", "headers": {}, "body": "ok"}},
                        {"status": "fulfilled", "result": {"status": 200, "url": "https://ingest.test/v1", "headers": {}, "body": "ok"}},
                    ],
                    [],
                ),
                (
                    "second-503-logged",
                    {"fs": {"/var/dlq/j1.json": '{"id":1}', "/var/dlq/j2.json": '{"id":2}'}, "kv": {"dlq_ok": 1, "dlq_fail": 0}, "env": {"INGEST_URL": "https://ingest.test/v1"}},
                    [
                        {"status": "fulfilled", "result": {"status": 200, "url": "https://ingest.test/v1", "headers": {}, "body": "ok"}},
                        {"status": "fulfilled", "result": {"status": 503, "url": "https://ingest.test/v1", "headers": {}, "body": "busy"}},
                    ],
                    [],
                ),
            ],
        },
        # 5. Artifact cache GC with fs.stat + kv.keys + kv.delete
        {
            "family": "w4py-sw-artifact-gc",
            "source": """def run(max_bytes):
    names = sorted(fs.readdir("/cache"))
    sizes = [(n, fs.stat("/cache/" + n)["size"]) for n in names]
    total = sum(sz for _, sz in sizes)
    evicted = []
    for n, sz in sizes:
        if total <= max_bytes: break
        fs.unlink("/cache/" + n)
        kv.delete("art:" + n)
        total -= sz
        evicted.append(n)
    return {"evicted": evicted, "remainingBytes": total, "kvKeys": kv.keys()}
""",
            "args": [12],
            "cases": [
                ("tight-evicts-two", {"fs": {"/cache/a.bin": "12345678", "/cache/b.bin": "12345678", "/cache/c.bin": "12345"}, "kv": {"art:a.bin": 1, "art:b.bin": 2, "art:c.bin": 3}}, [], []),
                ("already-under-quota", {"fs": {"/cache/a.bin": "1234", "/cache/b.bin": "5678"}, "kv": {"art:a.bin": 1, "art:b.bin": 2}}, [], []),
            ],
        },
        # 6. Multi-tenant workspace provisioner
        {
            "family": "w4py-sw-tenant-provision",
            "source": """import json
def run(tenant):
    region = env.get("REGION", "us-east")
    root = f"/tenants/{tenant}"
    if kv.has("tenant:" + tenant):
        info = kv.get("tenant:" + tenant)
        info["revisions"] += 1
        kv.set("tenant:" + tenant, info)
        fs.append_text(root + "/audit.log", f"upgraded:{region}\\n")
        return {"action": "upgraded", "revisions": info["revisions"]}
    fs.mkdir(root + "/data")
    fs.copy_file("/templates/default.conf", root + "/app.conf")
    fs.write_text(root + "/audit.log", f"created:{region}\\n")
    kv.set("tenant:" + tenant, {"region": region, "revisions": 1})
    return {"action": "created", "region": region}
""",
            "args": ["acme"],
            "cases": [
                ("new-tenant", {"fs": {"/templates/default.conf": "timeout=30\n"}, "kv": {}, "env": {"REGION": "eu-west"}}, [], []),
                ("existing-upgrade", {"fs": {"/templates/default.conf": "timeout=30\n", "/tenants/acme/app.conf": "timeout=30\n", "/tenants/acme/audit.log": "created:us-east\n"}, "kv": {"tenant:acme": {"region": "us-east", "revisions": 1}}, "env": {"REGION": "us-east"}}, [], []),
            ],
        },
        # 7. Secret key rotator
        {
            "family": "w4py-sw-secret-rotator",
            "source": """import hashlib
def run(force):
    active = kv.get("key_id")
    if not force and kv.get("cooldown") is True:
        return {"rotated": False, "active": active}
    salt = env.get("ROTATE_SALT", "s0")
    nxt_id = f"k{int(active[1:]) + 1}"
    secret = hashlib.sha256(f"{nxt_id}:{salt}".encode()).hexdigest()[:16]
    if fs.exists("/secrets/current.key"):
        fs.rename("/secrets/current.key", "/secrets/previous.key")
    fs.write_text("/secrets/current.key", secret)
    fs.append_text("/secrets/rotation.log", f"{active}->{nxt_id}\\n")
    kv.set("key_id", nxt_id)
    kv.delete("expired_key")
    return {"rotated": True, "active": nxt_id}
""",
            "args": [False],
            "cases": [
                ("rotates-cleanly", {"fs": {"/secrets/current.key": "oldsecret0000000"}, "kv": {"key_id": "k4", "cooldown": False, "expired_key": "k2"}, "env": {"ROTATE_SALT": "prod-2026"}}, [], []),
                ("cooldown-blocks", {"fs": {"/secrets/current.key": "oldsecret0000000"}, "kv": {"key_id": "k4", "cooldown": True}, "env": {"ROTATE_SALT": "prod-2026"}}, [], []),
            ],
        },
        # 8. Build artifact pipeline (hybrid stateful FS/KV + strict shell.exec!)
        {
            "family": "w4py-sw-build-pipeline",
            "source": """def run(target):
    res = shell.exec(["make", target])
    if res["returncode"] != 0:
        fs.write_text("/build/FAILED", res["stderr"])
        kv.set("last_status", "failed")
        return {"ok": False, "rc": res["returncode"]}
    fs.mkdir("/dist")
    fs.copy_file("/build/out.whl", f"/dist/{target}.whl")
    fs.write_text("/dist/BUILD.txt", res["stdout"].strip())
    kv.set("last_status", "ok")
    kv.set("last_artifact", f"/dist/{target}.whl")
    return {"ok": True, "artifact": f"/dist/{target}.whl"}
""",
            "args": ["release"],
            "cases": [
                ("build-ok", {"fs": {"/build/out.whl": "WHEEL-BYTES"}, "kv": {"last_status": "none"}}, [], [{"status": "fulfilled", "result": {"returncode": 0, "stdout": "build-42\n", "stderr": ""}}]),
                ("build-fail", {"fs": {"/build/out.whl": "OLD"}, "kv": {"last_status": "ok"}}, [], [{"status": "fulfilled", "result": {"returncode": 2, "stdout": "", "stderr": "compile error"}}]),
            ],
        },
        # 9. Feature flag remote sync (hybrid http.request + KV + FS)
        {
            "family": "w4py-sw-flag-sync",
            "source": """import json
def run():
    etag = kv.get("flags_etag") or ""
    resp = http.request("GET", "https://flags.test/v2", {"If-None-Match": etag})
    if resp["status"] == 304:
        return {"changed": False, "etag": etag}
    data = json.loads(resp["body"])
    for k, v in sorted(data.items()):
        if v is None: kv.delete("flag:" + k)
        else: kv.set("flag:" + k, v)
    new_etag = resp["headers"].get("etag", "e1")
    kv.set("flags_etag", new_etag)
    fs.write_text("/etc/flags.json", json.dumps(data, sort_keys=True))
    return {"changed": True, "etag": new_etag}
""",
            "args": [],
            "cases": [
                ("200-updates", {"fs": {}, "kv": {"flags_etag": "v1", "flag:old": True}}, [{"status": "fulfilled", "result": {"status": 200, "url": "https://flags.test/v2", "headers": {"etag": "v2"}, "body": '{"beta":true,"old":null}'}}], []),
                ("304-not-modified", {"fs": {"/etc/flags.json": '{"beta":false}'}, "kv": {"flags_etag": "v2", "flag:beta": False}}, [{"status": "fulfilled", "result": {"status": 304, "url": "https://flags.test/v2", "headers": {}, "body": ""}}], []),
            ],
        },
        # 10. Log rotator based on fs.stat & env MAX_BYTES
        {
            "family": "w4py-sw-log-rotator",
            "source": """def run(line):
    max_b = int(env.get("MAX_BYTES", "20"))
    st = fs.stat("/var/app.log")
    if st["size"] + len(line) + 1 > max_b:
        if fs.exists("/var/app.log.1"):
            fs.unlink("/var/app.log.1")
        fs.rename("/var/app.log", "/var/app.log.1")
        fs.write_text("/var/app.log", line + "\\n")
        rot = (kv.get("rotations") or 0) + 1
        kv.set("rotations", rot)
        return {"rotated": True, "rotations": rot}
    fs.append_text("/var/app.log", line + "\\n")
    return {"rotated": False, "size": st["size"] + len(line) + 1}
""",
            "args": ["EVENT-OK"],
            "cases": [
                ("over-limit-rotates", {"fs": {"/var/app.log": "0123456789012345\n", "/var/app.log.1": "stale\n"}, "kv": {"rotations": 2}, "env": {"MAX_BYTES": "20"}}, [], []),
                ("under-limit-appends", {"fs": {"/var/app.log": "hi\n"}, "kv": {"rotations": 2}, "env": {"MAX_BYTES": "40"}}, [], []),
            ],
        },
        # 11. Multi-file spool ledger processor
        {
            "family": "w4py-sw-spool-ledger",
            "files": {
                "lib/__init__.py": "",
                "lib/rules.py": """def apply_tx(bal, delta):
    nxt = bal + delta
    if nxt < 0: return None
    return nxt
""",
                "processor.py": """import json
from lib.rules import apply_tx
def run():
    accepted, rejected = [], []
    for name in sorted(fs.readdir("/spool/in")):
        p = "/spool/in/" + name
        tx = json.loads(fs.read_text(p))
        acct = "bal:" + tx["acct"]
        cur = kv.get(acct) or 0
        nxt = apply_tx(cur, tx["delta"])
        if nxt is None:
            fs.rename(p, "/spool/reject/" + name)
            rejected.append(name)
        else:
            kv.set(acct, nxt)
            fs.write_text("/spool/out/" + name, json.dumps({"acct": tx["acct"], "balance": nxt}, sort_keys=True))
            fs.unlink(p)
            accepted.append(name)
    return {"accepted": accepted, "rejected": rejected}
""",
            },
            "entry_file": "processor.py",
            "args": [],
            "cases": [
                ("both-accepted", {"fs": {"/spool/in/t1.json": '{"acct":"u1","delta":50}', "/spool/in/t2.json": '{"acct":"u1","delta":-20}'}, "kv": {"bal:u1": 100}}, [], []),
                ("second-rejected-overdraft", {"fs": {"/spool/in/t1.json": '{"acct":"u1","delta":-30}', "/spool/in/t2.json": '{"acct":"u1","delta":-90}'}, "kv": {"bal:u1": 50}}, [], []),
            ],
        },
        # 12. Package cache + HTTP fallback installer
        {
            "family": "w4py-sw-pkg-cache-install",
            "source": """import json
def run(pkg):
    cache_p = f"/cache/{pkg}.tgz"
    vendor_p = f"/vendor/{pkg}.tgz"
    if fs.is_file(cache_p):
        fs.copy_file(cache_p, vendor_p)
        kv.set("installed:" + pkg, "cache")
        return {"source": "cache", "pkg": pkg}
    resp = http.request("GET", f"https://registry.test/{pkg}.tgz")
    if resp["status"] != 200:
        return {"source": "error", "status": resp["status"]}
    fs.write_text(cache_p, resp["body"])
    fs.copy_file(cache_p, vendor_p)
    kv.set("installed:" + pkg, "network")
    return {"source": "network", "pkg": pkg}
""",
            "args": ["zlib-1.2"],
            "cases": [
                ("warm-cache-hit", {"fs": {"/cache/zlib-1.2.tgz": "TARBALL"}, "kv": {}}, [], []),
                ("cold-cache-http", {"fs": {}, "kv": {}}, [{"status": "fulfilled", "result": {"status": 200, "url": "https://registry.test/zlib-1.2.tgz", "headers": {}, "body": "REMOTE-TAR"}}], []),
            ],
        },
        # 13. Backup checksum verifier & restorer
        {
            "family": "w4py-sw-backup-restore",
            "source": """import hashlib
def run(name):
    bak = "/backups/" + name
    if not fs.is_file(bak):
        return {"restored": False, "reason": "missing"}
    data = fs.read_text(bak)
    digest = hashlib.sha256(data.encode()).hexdigest()[:12]
    expected = kv.get("sha:" + name)
    if digest != expected:
        fs.write_text("/app/CORRUPT", f"{name}:{digest}!={expected}")
        return {"restored": False, "reason": "checksum"}
    fs.copy_file(bak, "/app/" + name)
    if fs.exists("/app/CORRUPT"):
        fs.unlink("/app/CORRUPT")
    kv.set("last_restored", name)
    return {"restored": True, "digest": digest}
""",
            "args": ["db.sql"],
            "cases": [
                ("checksum-ok", {"fs": {"/backups/db.sql": "SELECT 1;", "/app/CORRUPT": "old"}, "kv": {"sha:db.sql": hashlib.sha256(b"SELECT 1;").hexdigest()[:12]}}, [], []),
                ("checksum-mismatch", {"fs": {"/backups/db.sql": "SELECT 2;"}, "kv": {"sha:db.sql": hashlib.sha256(b"SELECT 1;").hexdigest()[:12]}}, [], []),
            ],
        },
        # 14. Queue worker lease + shell.exec processor
        {
            "family": "w4py-sw-worker-lease",
            "source": """def run(job_id):
    lease_key = "lease:" + job_id
    if kv.has(lease_key):
        return {"skipped": True, "owner": kv.get(lease_key)}
    worker = env.get("WORKER_ID", "w1")
    kv.set(lease_key, worker)
    job_path = f"/jobs/{job_id}.cmd"
    cmd = fs.read_text(job_path).strip().split()
    res = shell.exec(cmd)
    fs.write_text(f"/results/{job_id}.out", res["stdout"])
    fs.unlink(job_path)
    kv.delete(lease_key)
    kv.set("done:" + job_id, res["returncode"])
    return {"skipped": False, "rc": res["returncode"]}
""",
            "args": ["j42"],
            "cases": [
                ("acquires-runs-cleans", {"fs": {"/jobs/j42.cmd": "python check.py --fast"}, "kv": {}, "env": {"WORKER_ID": "node-7"}}, [], [{"status": "fulfilled", "result": {"returncode": 0, "stdout": "ALL-OK\n", "stderr": ""}}]),
                ("already-leased-skips", {"fs": {"/jobs/j42.cmd": "python check.py --fast"}, "kv": {"lease:j42": "node-3"}, "env": {"WORKER_ID": "node-7"}}, [], []),
            ],
        },
        # 15. Schema migration drift guard
        {
            "family": "w4py-sw-migration-guard",
            "source": """def run():
    applied = set(kv.get("applied") or [])
    migs = sorted(n for n in fs.readdir("/migrations") if n.endswith(".sql"))
    pending = [m for m in migs if m not in applied]
    if not pending:
        return {"appliedNow": [], "total": len(applied)}
    for m in pending:
        sql = fs.read_text("/migrations/" + m).strip()
        fs.append_text("/db/applied.log", f"{m}: {sql}\\n")
        applied.add(m)
    kv.set("applied", sorted(applied))
    return {"appliedNow": pending, "total": len(applied)}
""",
            "args": [],
            "cases": [
                ("applies-two-pending", {"fs": {"/migrations/001.sql": "CREATE TABLE a;", "/migrations/002.sql": "CREATE TABLE b;", "/migrations/003.sql": "ALTER TABLE b;"}, "kv": {"applied": ["001.sql"]}}, [], []),
                ("none-pending", {"fs": {"/migrations/001.sql": "CREATE TABLE a;"}, "kv": {"applied": ["001.sql"]}}, [], []),
            ],
        },
        # 16. Webhook outbox dispatcher
        {
            "family": "w4py-sw-webhook-outbox",
            "source": """def run():
    endpoint = env.get("WEBHOOK_URL")
    sent, retried = 0, 0
    for fn in sorted(fs.readdir("/outbox")):
        p = "/outbox/" + fn
        body = fs.read_text(p)
        resp = http.request("POST", endpoint, {"X-Event": fn}, body)
        if 200 <= resp["status"] < 300:
            fs.unlink(p)
            sent += 1
        else:
            fs.rename(p, "/retry/" + fn)
            retried += 1
    kv.set("sent_total", (kv.get("sent_total") or 0) + sent)
    return {"sent": sent, "retried": retried}
""",
            "args": [],
            "cases": [
                ("delivered-202", {"fs": {"/outbox/e1.json": '{"ev":"paid"}'}, "kv": {"sent_total": 4}, "env": {"WEBHOOK_URL": "https://hooks.test/rx"}}, [{"status": "fulfilled", "result": {"status": 202, "url": "https://hooks.test/rx", "headers": {}, "body": "queued"}}], []),
                ("failed-500-retry", {"fs": {"/outbox/e1.json": '{"ev":"paid"}'}, "kv": {"sent_total": 4}, "env": {"WEBHOOK_URL": "https://hooks.test/rx"}}, [{"status": "fulfilled", "result": {"status": 500, "url": "https://hooks.test/rx", "headers": {}, "body": "err"}}], []),
            ],
        },
        # 17. TLS cert bundle builder
        {
            "family": "w4py-sw-cert-bundle",
            "source": """import hashlib
def run():
    mode = env.get("TLS_ENV", "dev")
    leaf = fs.read_text("/certs/leaf.pem").strip()
    fs.write_text("/certs/bundle.pem", leaf + "\\n")
    if mode == "prod":
        if not fs.is_file("/certs/inter.pem"):
            raise FileNotFoundError("prod requires /certs/inter.pem")
        fs.append_text("/certs/bundle.pem", fs.read_text("/certs/inter.pem").strip() + "\\n")
    fp = hashlib.sha256(fs.read_text("/certs/bundle.pem").encode()).hexdigest()[:12]
    kv.set("bundle_fp", fp)
    return {"mode": mode, "fp": fp}
""",
            "args": [],
            "cases": [
                ("prod-with-inter", {"fs": {"/certs/leaf.pem": "LEAF-PEM", "/certs/inter.pem": "INTER-PEM"}, "kv": {}, "env": {"TLS_ENV": "prod"}}, [], []),
                ("dev-leaf-only", {"fs": {"/certs/leaf.pem": "LEAF-PEM"}, "kv": {}, "env": {"TLS_ENV": "dev"}}, [], []),
                ("prod-missing-throws", {"fs": {"/certs/leaf.pem": "LEAF-PEM"}, "kv": {}, "env": {"TLS_ENV": "prod"}}, [], []),
            ],
        },
        # 18. Incident state snapshot collector
        {
            "family": "w4py-sw-incident-snap",
            "source": """import json
def run(inc_id):
    env_keys = env.keys()
    kv_keys = kv.keys()
    logs = sorted(fs.readdir("/var/log"))
    out_dir = f"/incidents/{inc_id}"
    fs.mkdir(out_dir)
    snap = {"envKeys": env_keys, "kvKeys": kv_keys, "logs": logs, "sev": env.get("SEV", "low")}
    fs.write_text(out_dir + "/snapshot.json", json.dumps(snap, sort_keys=True))
    kv.set("last_incident", inc_id)
    return snap
""",
            "args": ["INC-99"],
            "cases": [
                ("sev-high", {"fs": {"/var/log/api.log": "ok", "/var/log/db.log": "err"}, "kv": {"alerts": 3}, "env": {"SEV": "high", "CLUSTER": "c1"}}, [], []),
                ("sev-default", {"fs": {"/var/log/api.log": "ok"}, "kv": {}, "env": {"CLUSTER": "c2"}}, [], []),
            ],
        },
        # 19. Canary config swap with health probe
        {
            "family": "w4py-sw-canary-swap",
            "source": """def run():
    fs.copy_file("/cfg/canary.toml", "/cfg/staging.toml")
    probe = http.request("GET", "https://canary.test/health")
    if probe["status"] == 200:
        fs.rename("/cfg/staging.toml", "/cfg/active.toml")
        kv.set("lane", "canary")
        return {"promoted": True, "lane": "canary"}
    fs.unlink("/cfg/staging.toml")
    kv.set("lane", "stable")
    return {"promoted": False, "lane": "stable"}
""",
            "args": [],
            "cases": [
                ("healthy-promotes", {"fs": {"/cfg/canary.toml": "rate=20\n", "/cfg/active.toml": "rate=10\n"}, "kv": {"lane": "stable"}}, [{"status": "fulfilled", "result": {"status": 200, "url": "https://canary.test/health", "headers": {}, "body": "ok"}}], []),
                ("unhealthy-reverts", {"fs": {"/cfg/canary.toml": "rate=20\n", "/cfg/active.toml": "rate=10\n"}, "kv": {"lane": "stable"}}, [{"status": "fulfilled", "result": {"status": 503, "url": "https://canary.test/health", "headers": {}, "body": "degraded"}}], []),
            ],
        },
        # 20. Multi-file stateful inverted-index builder
        {
            "family": "w4py-sw-doc-indexer",
            "files": {
                "idx/__init__.py": "",
                "idx/tokenize.py": """import re
def tokens(text):
    return sorted({w.lower() for w in re.findall(r"[a-zA-Z]{3,}", text)})
""",
                "indexer.py": """import json
from idx.tokenize import tokens
def run():
    inv = {}
    docs = sorted(n for n in fs.readdir("/docs") if fs.is_file("/docs/" + n))
    for d in docs:
        for tok in tokens(fs.read_text("/docs/" + d)):
            inv.setdefault(tok, []).append(d)
    fs.mkdir("/index")
    fs.write_text("/index/terms.json", json.dumps(inv, sort_keys=True))
    kv.set("doc_count", len(docs))
    kv.set("term_count", len(inv))
    return {"docs": len(docs), "terms": len(inv)}
""",
            },
            "entry_file": "indexer.py",
            "args": [],
            "cases": [
                ("two-docs", {"fs": {"/docs/a.txt": "Alpha beta", "/docs/b.txt": "Beta gamma"}, "kv": {"doc_count": 0}}, [], []),
                ("three-docs", {"fs": {"/docs/a.txt": "Alpha beta", "/docs/b.txt": "Beta gamma", "/docs/c.txt": "Delta alpha"}, "kv": {"doc_count": 2}}, [], []),
            ],
        },
    ]

    for wf in workflows:
        for suffix, iw, http_h, shell_h in wf["cases"]:
            spec: dict[str, Any] = {
                "task_id": f"{wf['family']}-{suffix}",
                "family": wf["family"],
                "split_component": f"w4py:{wf['family']}",
                "entry": "run",
                "args": wf["args"],
                "initial_world": iw,
                "http_handlers": http_h,
                "shell_handlers": shell_h,
                "extra_meta": {"hasHttp": bool(http_h), "hasShell": bool(shell_h)},
            }
            if "files" in wf:
                spec["files"] = copy.deepcopy(wf["files"])
                spec["entry_file"] = wf["entry_file"]
            else:
                spec["source"] = wf["source"]
            _add(spec)

    return rows


# ---------------------------------------------------------------------------
# TRACK C — Massive >120-File OSS Repos Using code.list + code.search + code.load
# ---------------------------------------------------------------------------


def _build_track_c_py_row(
    *,
    task_id: str,
    family: str,
    repo_name: str,
    files: dict[str, str],
    entry_file: str,
    entry: str,
    args: list[Any],
    list_req: dict[str, Any],
    search_req: dict[str, Any],
    load_reqs_hint: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute on real >120-file Python OSS repo via prepare_python_task, then build
    authentic code.list + code.search -> code.load -> execution conversation and verify 2x."""
    if len(files) <= ADAPTIVE_MANIFEST_FILE_THRESHOLD:
        raise ValueError(f"{task_id}: expected >{ADAPTIVE_MANIFEST_FILE_THRESHOLD} files, got {len(files)}")

    task: dict[str, Any] = {
        "id": task_id,
        "family": family,
        "language": "py",
        "files": files,
        "entryFile": entry_file,
        "entry": entry,
        "args": encode_readable(args),
        "fixture": {"calls": []},
        "timeoutMs": 30000,
    }
    prepared = prepare_python_task(task, trace_format="actions-only")

    # Collect causal code.load calls emitted by MultiFilePythonTracer
    traced_loads: list[dict[str, Any]] = []
    seen_loads: set[str] = set()
    for eff in prepared["effects"]:
        if eff.get("kind") == "dispatch" and eff.get("operation") == CODE_LOAD_OPERATION:
            cargs = realize_graph(eff["arguments"])
            for req in cargs:
                key = _json_compact(req)
                if key not in seen_loads:
                    seen_loads.add(key)
                    traced_loads.append(req)
    if not traced_loads and load_reqs_hint:
        traced_loads = list(load_reqs_hint)

    # Cap total code.load turns cleanly so we stay well inside 64,500 tokens while loading real files
    sess = create_python_session(prepared)
    try:
        messages = copy.deepcopy(sess.messages)
        # Assert Adaptive Directory-Summary Manifest and code.search + code.list declarations!
        sys_user = messages[-1]["content"]
        if "adaptive directory summary" not in sys_user:
            raise AssertionError(f"{task_id}: adaptive directory summary manifest not triggered!")
        decl_names = {t["function"]["name"] for t in json.loads(messages[1]["content"])}
        if not ({CODE_LIST_OPERATION, CODE_SEARCH_OPERATION, CODE_LOAD_OPERATION} <= decl_names):
            raise AssertionError(f"{task_id}: missing code.list/code.search/code.load in tool_declare")

        call_num = 0

        # Step 1: code.list to browse the target directory from the adaptive manifest
        call_num += 1
        asst_list = _make_assistant_tool_call(
            CODE_LIST_OPERATION,
            [list_req],
            f"call_{call_num}",
            thinking=f"Repository has {len(files)} files (adaptive manifest). Browse directory `{list_req.get('prefix', '')}` with code.list to locate relevant modules.",
        )
        r_list = sess.step(asst_list, 0)
        if r_list["done"]:
            raise AssertionError(f"{task_id}: code.list unexpectedly terminated session")
        messages.append(asst_list)
        messages.extend(r_list["messages"])

        # Step 2: code.search to pinpoint exact symbol/definition location
        call_num += 1
        asst_search = _make_assistant_tool_call(
            CODE_SEARCH_OPERATION,
            [search_req],
            f"call_{call_num}",
            thinking=f"Search repository for `{search_req['query']}` using code.search to find exact file and line.",
        )
        r_search = sess.step(asst_search, 0)
        if r_search["done"]:
            raise AssertionError(f"{task_id}: code.search unexpectedly terminated session")
        messages.append(asst_search)
        messages.extend(r_search["messages"])

        # Step 3: batch targeted code.load calls for the executed files/symbols (keeping budget crisp)
        # If traced_loads is empty (e.g. C-wrapped/cached call), load top match from code.search result!
        if not traced_loads and r_search.get("messages"):
            try:
                search_obs = json.loads(r_search["messages"][0]["content"]).get("value") or {}
                matches = search_obs.get("matches") or []
                if matches:
                    m0 = matches[0]
                    mp = m0.get("path")
                    ml = int(m0.get("line") or 1)
                    if mp in files:
                        idx = index_file_symbols(files[mp], mp)
                        sym = resolve_enclosing_top_level_symbol(idx, ml)
                        if sym:
                            traced_loads.append({"path": mp, "symbol": sym})
                        else:
                            traced_loads.append({"path": mp, "start_line": max(1, ml - 5), "end_line": ml + 45})
            except Exception:
                pass
        # Pick up to 6 most relevant traced loads so context stays comfortably <= 50K tokens
        selected_loads: list[dict[str, Any]] = []
        used_est_bytes = 0
        for req in traced_loads:
            p = req.get("path", "")
            if p not in files:
                continue
            est = 2500 if "symbol" in req else len(files[p].encode("utf-8"))
            if selected_loads and used_est_bytes + est > 28_000:
                break
            selected_loads.append(req)
            used_est_bytes += est
            if len(selected_loads) >= 6:
                break
        if selected_loads:
            # Split into batches of at most 3 requests
            for i in range(0, len(selected_loads), 3):
                batch = selected_loads[i : i + 3]
                call_num += 1
                desc = ", ".join(
                    f"{r['path']}:{r['symbol']}" if "symbol" in r else r["path"] for r in batch
                )
                asst_load = _make_assistant_tool_call(
                    CODE_LOAD_OPERATION,
                    batch,
                    f"call_{call_num}",
                    thinking=f"Load targeted implementation via code.load: {desc}.",
                )
                r_load = sess.step(asst_load, 0)
                if r_load["done"]:
                    raise AssertionError(f"{task_id}: code.load unexpectedly terminated session")
                messages.append(asst_load)
                messages.extend(r_load["messages"])

        # Step 4: Final verified completion with concise causal trace summary
        roots = realize_graph(prepared["outcome"]["graph"])
        val = roots.pop()
        encoded_comp = encode_readable({"arguments": roots, "value": val})
        comp_action = {
            "type": "complete",
            "kind": prepared["outcome"]["kind"],
            "arguments": encoded_comp["arguments"],
            "value": encoded_comp["value"],
        }
        trace_turns = prepared.get("traceTurns") or []
        trace_lines: list[str] = []
        for t in trace_turns:
            if isinstance(t, list):
                trace_lines.extend(t)
        # Keep concise causal summary (<= 35 lines)
        if len(trace_lines) > 35:
            trace_lines = trace_lines[:20] + ["..."] + trace_lines[-14:]
        think_text = "\n".join(trace_lines) if trace_lines else f"Traced {entry} across {len(selected_loads)} loaded modules -> {prepared['outcome']['kind']}."
        final_asst = _make_assistant_completion(comp_action, thinking=think_text)
        fin = sess.step(final_asst, 0)
        if not fin["done"] or not fin["grade"]["success"] or not fin["grade"]["complete"]:
            raise AssertionError(f"{task_id}: final completion failed: {fin['grade']}")
        messages.append(final_asst)
    finally:
        sess.close()

    total_tok, max_turn_tok, init_prompt_tok = _episode_token_stats(messages)
    if total_tok > MAX_CONTEXT_TOKENS or max_turn_tok > MAX_TURN_TOKENS or init_prompt_tok > MAX_INITIAL_PROMPT_TOKENS:
        raise ValueError(
            f"{task_id}: token budget exceeded (total={total_tok}, init={init_prompt_tok}, maxTurn={max_turn_tok})"
        )

    # Verify 2x independently through fresh live PythonExecutionSession replays
    grade = _replay_and_verify_twice(prepared["task"], messages, is_cli=False)

    row = {
        "schema": TINKER_PY_EXECUTION_SCHEMA,
        "id": prepared["id"],
        "family": prepared["family"],
        "sourceHash": prepared["sourceHash"],
        "split_component": f"w4py-oss-search:{repo_name}",
        "task": prepared["task"],
        "messages": messages,
        "metadata": {
            "wave": "wave4",
            "track": "track_c_code_search",
            "language": "py",
            "executionKind": "function",
            "worldMode": "scripted",
            "ossRepo": repo_name,
            "multifile": True,
            "adaptiveManifest": True,
            "fileCount": len(files),
            "codeLoadCalls": grade["codeLoadCalls"],
            "codeLoadBytes": grade["codeLoadBytes"],
            "sourceVerified": True,
            "replayVerified2x": True,
            "initialPromptTokens": init_prompt_tok,
            "totalContextTokens": total_tok,
            "maxTurnTokens": max_turn_tok,
        },
    }
    if not _is_preexported_row(row):
        raise AssertionError(f"{task_id}: failed _is_preexported_row")
    return row


def build_track_c_py_tasks() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    # 15+ distinct real-world >120-file Python OSS repositories
    repo_specs: list[dict[str, Any]] = [
        {
            "repo": "keon__algorithms",
            "pkg_root": None,
            "include_tests": False,
            "priority": ("algorithms/sorting", "algorithms/graph", "algorithms/dp", "algorithms/strings", "algorithms/tree"),
            "max_files": 320,
            "tasks": [
                (
                    "merge-sort",
                    "from algorithms.sorting.merge_sort import merge_sort\n\ndef run(nums):\n    return merge_sort(list(nums))\n",
                    [[9, 2, 7, 1, 5, 3]],
                    {"prefix": "algorithms/sorting/", "glob": "*.py", "includeSymbols": True, "maxEntries": 30},
                    {"query": "def merge_sort", "pathPrefix": "algorithms/sorting/", "maxResults": 10},
                ),
                (
                    "dijkstra-or-bfs",
                    "from algorithms.graph.check_bipartite import check_bipartite\n\ndef run(adj):\n    return check_bipartite(adj)\n",
                    [[[0, 1, 0, 1], [1, 0, 1, 0], [0, 1, 0, 1], [1, 0, 1, 0]]],
                    {"prefix": "algorithms/graph/", "glob": "*.py", "includeSymbols": True, "maxEntries": 30},
                    {"query": "def check_bipartite", "pathPrefix": "algorithms/graph/", "maxResults": 10},
                ),
                (
                    "quick-sort",
                    "from algorithms.sorting.quick_sort import quick_sort\n\ndef run(nums):\n    return quick_sort(list(nums))\n",
                    [[14, 3, 8, 1, 12, 6]],
                    {"prefix": "algorithms/sorting/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def quick_sort", "pathPrefix": "algorithms/sorting/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "facelessuser__coloraide",
            "pkg_root": None,
            "include_tests": False,
            "priority": ("coloraide",),
            "max_files": 290,
            "tasks": [
                (
                    "algebra-lerp",
                    "from coloraide import algebra\n\ndef run(a, b, t):\n    return [round(algebra.lerp(a, b, t), 4), round(algebra.clamp(t * 2.5, 0.0, 1.0), 4)]\n",
                    [10.0, 50.0, 0.35],
                    {"prefix": "coloraide/", "glob": "*.py", "includeSymbols": True, "maxEntries": 35},
                    {"query": "def lerp", "pathPrefix": "coloraide/", "maxResults": 10},
                ),
                (
                    "algebra-matmul",
                    "from coloraide import algebra\n\ndef run(m, v):\n    return [round(x, 4) for x in algebra.matmul_x(m, v)]\n",
                    [[[2.0, 0.0, 1.0], [0.0, 3.0, 0.0], [1.0, 0.0, 4.0]], [1.0, 2.0, 3.0]],
                    {"prefix": "coloraide/", "glob": "*.py", "maxEntries": 35},
                    {"query": "def matmul", "pathPrefix": "coloraide/", "maxResults": 10},
                ),
                (
                    "util-round",
                    "from coloraide import util\n\ndef run(val, prec):\n    return util.fmt_float(val, prec)\n",
                    [3.1415926, 4],
                    {"prefix": "coloraide/", "glob": "*.py", "maxEntries": 35},
                    {"query": "def fmt_float", "pathPrefix": "coloraide/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "mchaput__whoosh",
            "pkg_root": "src",
            "include_tests": True,
            "priority": ("whoosh",),
            "max_files": 180,
            "tasks": [
                (
                    "stemming-analyzer",
                    "from whoosh.analysis import StemmingAnalyzer\n\ndef run(text):\n    return [t.text for t in StemmingAnalyzer()(text)]\n",
                    ["Searching indexed documents quickly"],
                    {"prefix": "whoosh/analysis/", "glob": "*.py", "includeSymbols": True, "maxEntries": 25},
                    {"query": "def StemmingAnalyzer", "pathPrefix": "whoosh/analysis/", "maxResults": 10},
                ),
                (
                    "ngram-filter",
                    "from whoosh.analysis import NgramTokenizer\n\ndef run(word):\n    return [t.text for t in NgramTokenizer(2, 3)(word)]\n",
                    ["wave"],
                    {"prefix": "whoosh/analysis/", "glob": "*.py", "maxEntries": 25},
                    {"query": "class NgramTokenizer", "pathPrefix": "whoosh/", "maxResults": 10},
                ),
                (
                    "query-parser",
                    "from whoosh.qparser import QueryParser\nfrom whoosh.fields import Schema, TEXT\n\ndef run(q):\n    s = Schema(body=TEXT)\n    return str(QueryParser('body', s).parse(q))\n",
                    ["python AND (cli OR search)"],
                    {"prefix": "whoosh/qparser/", "glob": "*.py", "includeSymbols": True, "maxEntries": 25},
                    {"query": "class QueryParser", "pathPrefix": "whoosh/qparser/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "dry-python__returns",
            "pkg_root": None,
            "include_tests": True,
            "priority": ("returns",),
            "max_files": 220,
            "tasks": [
                (
                    "result-bind",
                    "from returns.result import Success, Failure\n\ndef run(x):\n    r = Success(x).bind(lambda v: Success(v * 2) if v > 0 else Failure('neg'))\n    return r.value_or(-1)\n",
                    [21],
                    {"prefix": "returns/", "glob": "*.py", "includeSymbols": True, "maxEntries": 35},
                    {"query": "class Success", "pathPrefix": "returns/", "maxResults": 10},
                ),
                (
                    "maybe-chain",
                    "from returns.maybe import Some, Nothing\n\ndef run(xs):\n    out = []\n    for x in xs:\n        m = Some(x).map(lambda v: v + 5) if x is not None else Nothing\n        out.append(m.value_or(0))\n    return out\n",
                    [[1, None, 10]],
                    {"prefix": "returns/", "glob": "*.py", "maxEntries": 35},
                    {"query": "class Some", "pathPrefix": "returns/", "maxResults": 10},
                ),
                (
                    "pipeline-flow",
                    "from returns.pipeline import flow\n\ndef run(n):\n    return flow(n, lambda x: x + 3, lambda x: x * 4, lambda x: x - 2)\n",
                    [7],
                    {"prefix": "returns/", "glob": "*.py", "maxEntries": 35},
                    {"query": "def flow", "pathPrefix": "returns/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "avian2__unidecode",
            "pkg_root": None,
            "include_tests": False,
            "priority": ("unidecode",),
            "max_files": 220,
            "tasks": [
                (
                    "latin-diacritics",
                    "from unidecode import unidecode\n\ndef run(text):\n    return unidecode(text)\n",
                    ["ko\u017eu\u0161\u010dek caf\u00e9 na\u00efve"],
                    {"prefix": "unidecode/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def unidecode", "pathPrefix": "unidecode/", "maxResults": 10},
                ),
                (
                    "cyrillic-greek",
                    "from unidecode import unidecode\n\ndef run(text):\n    return unidecode(text)\n",
                    ["\u041f\u0440\u0438\u0432\u0435\u0442 \u0391\u03b8\u03ae\u03bd\u03b1"],
                    {"prefix": "unidecode/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def _unidecode", "pathPrefix": "unidecode/", "maxResults": 10},
                ),
                (
                    "cjk-translit",
                    "from unidecode import unidecode\n\ndef run(text):\n    return unidecode(text).strip()\n",
                    ["\u5317\u4eac"],
                    {"prefix": "unidecode/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def unidecode_expect_ascii", "pathPrefix": "unidecode/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "python-poetry__poetry-core",
            "pkg_root": "src",
            "include_tests": True,
            "priority": ("poetry/core",),
            "max_files": 320,
            "tasks": [
                (
                    "version-caret",
                    "from poetry.core.constraints.version import parse_constraint, Version\n\ndef run(spec, cand):\n    c = parse_constraint(spec)\n    return [str(c), c.allows(Version.parse(cand))]\n",
                    ["^1.4.0", "1.9.2"],
                    {"prefix": "poetry/core/constraints/version/", "glob": "*.py", "includeSymbols": True, "maxEntries": 30},
                    {"query": "def parse_constraint", "pathPrefix": "poetry/core/constraints/", "maxResults": 10},
                ),
                (
                    "version-intersect",
                    "from poetry.core.constraints.version import parse_constraint\n\ndef run(a, b):\n    return str(parse_constraint(a).intersect(parse_constraint(b)))\n",
                    [">=1.2.0,<2.0.0", ">=1.5.0,<3.0.0"],
                    {"prefix": "poetry/core/constraints/version/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def intersect", "pathPrefix": "poetry/core/constraints/version/", "maxResults": 10},
                ),
                (
                    "marker-parse",
                    "from poetry.core.version.markers import parse_marker\n\ndef run(expr, env_d):\n    return parse_marker(expr).validate(env_d)\n",
                    ["python_version >= '3.10' and sys_platform == 'linux'", {"python_version": "3.11", "sys_platform": "linux"}],
                    {"prefix": "poetry/core/version/", "glob": "*.py", "includeSymbols": True, "maxEntries": 25},
                    {"query": "def parse_marker", "pathPrefix": "poetry/core/version/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "collective__icalendar",
            "pkg_root": "src",
            "include_tests": True,
            "priority": ("icalendar",),
            "max_files": 360,
            "tasks": [
                (
                    "build-calendar",
                    "from icalendar import Calendar, Event\n\ndef run(summary):\n    c = Calendar()\n    c.add('prodid', '-//Wave4//EN')\n    c.add('version', '2.0')\n    e = Event()\n    e.add('summary', summary)\n    c.add_component(e)\n    txt = c.to_ical().decode('utf-8')\n    return 'SUMMARY:' + summary in txt and 'BEGIN:VEVENT' in txt\n",
                    ["Launch Review"],
                    {"prefix": "icalendar/", "glob": "*.py", "includeSymbols": True, "maxEntries": 30},
                    {"query": "class Calendar", "pathPrefix": "icalendar/", "maxResults": 10},
                ),
                (
                    "parse-ical",
                    "from icalendar import Calendar\n\ndef run(raw):\n    c = Calendar.from_ical(raw)\n    return [str(comp.get('summary')) for comp in c.walk('VEVENT')]\n",
                    ["BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nSUMMARY:Standup\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"],
                    {"prefix": "icalendar/", "glob": "*.py", "maxEntries": 30},
                    {"query": "def from_ical", "pathPrefix": "icalendar/", "maxResults": 10},
                ),
                (
                    "prop-vtext",
                    "from icalendar.prop import vText\n\ndef run(s):\n    return vText(s).to_ical().decode('utf-8')\n",
                    ["Hello, world; next\\nline"],
                    {"prefix": "icalendar/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class vText", "pathPrefix": "icalendar/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "lepture__authlib",
            "pkg_root": None,
            "include_tests": True,
            "priority": ("authlib/common", "authlib/oauth2"),
            "max_files": 300,
            "tasks": [
                (
                    "url-encode-decode",
                    "from authlib.common.urls import url_encode, url_decode\n\ndef run(pairs):\n    enc = url_encode(pairs)\n    return [enc, url_decode(enc)]\n",
                    [[["scope", "read write"], ["state", "xyz-9"]]],
                    {"prefix": "authlib/common/", "glob": "*.py", "includeSymbols": True, "maxEntries": 25},
                    {"query": "def url_encode", "pathPrefix": "authlib/common/", "maxResults": 10},
                ),
                (
                    "add-params-uri",
                    "from authlib.common.urls import add_params_to_uri\n\ndef run(uri, params):\n    return add_params_to_uri(uri, params)\n",
                    ["https://auth.test/authorize?client_id=abc", [("response_type", "code"), ("state", "s1")]],
                    {"prefix": "authlib/common/", "glob": "*.py", "maxEntries": 25},
                    {"query": "def add_params_to_uri", "pathPrefix": "authlib/common/", "maxResults": 10},
                ),
                (
                    "base64-urlsafe",
                    "from authlib.common.encoding import urlsafe_b64encode, urlsafe_b64decode\n\ndef run(msg):\n    enc = urlsafe_b64encode(msg.encode()).decode()\n    return [enc, urlsafe_b64decode(enc.encode()).decode()]\n",
                    ["oauth2-pkce-verifier"],
                    {"prefix": "authlib/common/", "glob": "*.py", "maxEntries": 25},
                    {"query": "def urlsafe_b64encode", "pathPrefix": "authlib/common/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "tiangolo__typer",
            "pkg_root": None,
            "include_tests": True,
            "priority": ("typer",),
            "max_files": 260,
            "tasks": [
                (
                    "option-info",
                    "from typer.models import OptionInfo\n\ndef run(default_v, help_s):\n    o = OptionInfo(default=default_v, help=help_s, envvar='APP_COUNT')\n    return {'default': o.default, 'help': o.help, 'envvar': o.envvar}\n",
                    [10, "Number of retries"],
                    {"prefix": "typer/", "glob": "*.py", "includeSymbols": True, "maxEntries": 30},
                    {"query": "class OptionInfo", "pathPrefix": "typer/", "maxResults": 10},
                ),
                (
                    "argument-info",
                    "from typer.models import ArgumentInfo\n\ndef run(metavar):\n    a = ArgumentInfo(default='input.txt', metavar=metavar, show_default=True)\n    return [a.default, a.metavar, a.show_default]\n",
                    ["FILE"],
                    {"prefix": "typer/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class ArgumentInfo", "pathPrefix": "typer/", "maxResults": 10},
                ),
                (
                    "default-placeholder",
                    "from typer.models import DefaultPlaceholder\n\ndef run(val):\n    d = DefaultPlaceholder(val)\n    return [d.value, bool(d)]\n",
                    [42],
                    {"prefix": "typer/", "glob": "*.py", "maxEntries": 30},
                    {"query": "class DefaultPlaceholder", "pathPrefix": "typer/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "jmcnamara__XlsxWriter",
            "pkg_root": None,
            "include_tests": True,
            "priority": ("xlsxwriter",),
            "max_files": 280,
            "tasks": [
                (
                    "rowcol-to-cell",
                    "from xlsxwriter.utility import xl_rowcol_to_cell, xl_cell_to_rowcol\n\ndef run(r, c):\n    cell = xl_rowcol_to_cell(r, c, row_abs=True)\n    return [cell, list(xl_cell_to_rowcol(cell))]\n",
                    [9, 27],
                    {"prefix": "xlsxwriter/", "glob": "*.py", "includeSymbols": True, "maxEntries": 35},
                    {"query": "def xl_rowcol_to_cell", "pathPrefix": "xlsxwriter/", "maxResults": 10},
                ),
                (
                    "xl-range",
                    "from xlsxwriter.utility import xl_range, xl_range_abs\n\ndef run(r1, c1, r2, c2):\n    return [xl_range(r1, c1, r2, c2), xl_range_abs(r1, c1, r2, c2)]\n",
                    [0, 0, 4, 3],
                    {"prefix": "xlsxwriter/", "glob": "*.py", "maxEntries": 35},
                    {"query": "def xl_range", "pathPrefix": "xlsxwriter/", "maxResults": 10},
                ),
                (
                    "quote-sheetname",
                    "from xlsxwriter.utility import quote_sheetname\n\ndef run(names):\n    return [quote_sheetname(n) for n in names]\n",
                    [["Sheet1", "Q1 Sales", "O'Brien"]],
                    {"prefix": "xlsxwriter/", "glob": "*.py", "maxEntries": 35},
                    {"query": "def quote_sheetname", "pathPrefix": "xlsxwriter/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "joke2k__faker",
            "pkg_root": None,
            "include_tests": False,
            "priority": ("faker/utils", "faker/__init__.py", "faker/typing.py"),
            "max_files": 240,
            "tasks": [
                (
                    "slugify",
                    "from faker.utils.text import slugify\n\ndef run(s):\n    return slugify(s)\n",
                    ["Wave 4: Real-World Search & CLI!"],
                    {"prefix": "faker/utils/", "glob": "*.py", "includeSymbols": True, "maxEntries": 25},
                    {"query": "def slugify", "pathPrefix": "faker/utils/", "maxResults": 10},
                ),
                (
                    "luhn-checksum",
                    "from faker.utils.checksums import calculate_luhn, luhn_checksum\n\ndef run(num):\n    chk = calculate_luhn(num)\n    return [chk, luhn_checksum(num * 10 + chk)]\n",
                    [7992739871],
                    {"prefix": "faker/utils/", "glob": "*.py", "maxEntries": 25},
                    {"query": "def calculate_luhn", "pathPrefix": "faker/utils/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "eliben__pyelftools",
            "pkg_root": None,
            "include_tests": True,
            "priority": ("elftools",),
            "max_files": 200,
            "tasks": [
                (
                    "bytes2str",
                    "from elftools.common.utils import bytes2str, merge_dicts\n\ndef run(raw):\n    return [bytes2str(raw.encode()), merge_dicts({'a': 1}, {'b': 2})]\n",
                    ["elf-symtab"],
                    {"prefix": "elftools/common/", "glob": "*.py", "includeSymbols": True, "maxEntries": 25},
                    {"query": "def bytes2str", "pathPrefix": "elftools/common/", "maxResults": 10},
                ),
                (
                    "parse-uleb128",
                    "import io\nfrom elftools.common.utils import struct_parse\nfrom elftools.construct import ULEB128\n\ndef run(raw_ints):\n    return struct_parse(ULEB128('v'), io.BytesIO(bytes(raw_ints)))\n",
                    [[0xE5, 0x8E, 0x26]],
                    {"prefix": "elftools/common/", "glob": "*.py", "maxEntries": 25},
                    {"query": "def struct_parse", "pathPrefix": "elftools/common/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "facelessuser__pymdown-extensions",
            "pkg_root": None,
            "include_tests": True,
            "priority": ("pymdownx",),
            "max_files": 220,
            "tasks": [
                (
                    "slugify-case",
                    "from pymdownx import slugs\n\ndef run(title):\n    return [slugs.slugify(case='lower')(title, '-'), slugs.slugify(case='folded')(title, '_')]\n",
                    ["Hello, Wave 4 World!"],
                    {"prefix": "pymdownx/", "glob": "*.py", "includeSymbols": True, "maxEntries": 35},
                    {"query": "def slugify", "pathPrefix": "pymdownx/", "maxResults": 10},
                ),
                (
                    "util-escape-chars",
                    "from pymdownx import util\n\ndef run(s):\n    return util.escape_chars(None, s)\n",
                    ["plain_text"],
                    {"prefix": "pymdownx/", "glob": "*.py", "maxEntries": 35},
                    {"query": "def escape_chars", "pathPrefix": "pymdownx/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "jg-rp__python-jsonpath",
            "pkg_root": None,
            "include_tests": True,
            "priority": ("jsonpath",),
            "max_files": 200,
            "tasks": [
                (
                    "findall-filter",
                    "import jsonpath\n\ndef run(doc, query):\n    return jsonpath.findall(query, doc)\n",
                    [{"books": [{"t": "a", "p": 8}, {"t": "b", "p": 25}, {"t": "c", "p": 12}]}, "$.books[?@.p < 15].t"],
                    {"prefix": "jsonpath/", "glob": "*.py", "includeSymbols": True, "maxEntries": 35},
                    {"query": "def findall", "pathPrefix": "jsonpath/", "maxResults": 10},
                ),
                (
                    "pointer-resolve",
                    "import jsonpath\n\ndef run(doc, ptr):\n    return jsonpath.JSONPointer(ptr).resolve(doc)\n",
                    [{"items": [{"id": 10}, {"id": 20}]}, "/items/1/id"],
                    {"prefix": "jsonpath/", "glob": "*.py", "maxEntries": 35},
                    {"query": "class JSONPointer", "pathPrefix": "jsonpath/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "drkjam__netaddr",
            "pkg_root": None,
            "include_tests": True,
            "priority": ("netaddr",),
            "max_files": 200,
            "tasks": [
                (
                    "cidr-merge",
                    "from netaddr import cidr_merge\n\ndef run(cidrs):\n    return [str(n) for n in cidr_merge(cidrs)]\n",
                    [["10.0.0.0/25", "10.0.0.128/25", "10.0.2.0/24"]],
                    {"prefix": "netaddr/ip/", "glob": "*.py", "includeSymbols": True, "maxEntries": 25},
                    {"query": "def cidr_merge", "pathPrefix": "netaddr/", "maxResults": 10},
                ),
                (
                    "ipset-diff",
                    "from netaddr import IPSet\n\ndef run(a, b):\n    s = IPSet(a) - IPSet(b)\n    return [str(c) for c in s.iter_cidrs()]\n",
                    [["192.168.0.0/24"], ["192.168.0.128/25"]],
                    {"prefix": "netaddr/ip/", "glob": "*.py", "maxEntries": 25},
                    {"query": "class IPSet", "pathPrefix": "netaddr/ip/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "scrapinghub__number-parser",
            "pkg_root": None,
            "include_tests": True,
            "priority": ("number_parser", "number_parser_data"),
            "max_files": 200,
            "tasks": [
                (
                    "parse-number",
                    "from number_parser import parse_number\n\ndef run(phrases):\n    return [parse_number(p) for p in phrases]\n",
                    [["two hundred and forty two", "three thousand fifty"]],
                    {"prefix": "number_parser/", "glob": "*.py", "includeSymbols": True, "maxEntries": 25},
                    {"query": "def parse_number", "pathPrefix": "number_parser/", "maxResults": 10},
                ),
                (
                    "parse-sentence",
                    "from number_parser import parse\n\ndef run(text):\n    return parse(text)\n",
                    ["We shipped forty two crates on day twenty one"],
                    {"prefix": "number_parser/", "glob": "*.py", "maxEntries": 25},
                    {"query": "def parse(", "pathPrefix": "number_parser/", "maxResults": 10},
                ),
            ],
        },
    ]

    # Also build 4 realistic 165-file multi-package Python enterprise monorepos (>120 files each!)
    def _build_py_monorepo(prefix: str, domain_modules: dict[str, str], entry_code: str) -> dict[str, str]:
        files: dict[str, str] = {}
        domains = [
            "accounts", "analytics", "auth", "billing", "catalog",
            "compliance", "dispatch", "events", "inventory", "ledger",
            "metrics", "notify", "policy", "scheduler", "storage",
        ]
        files["svc/__init__.py"] = ""
        for d_idx, dom in enumerate(domains):
            files[f"svc/{dom}/__init__.py"] = ""
            for m in range(10):
                rel = f"svc/{dom}/mod_{m:02d}.py"
                files[rel] = (
                    f'MODULE_TAG = "{prefix}:{dom}:{m}"\n'
                    f"def calc_{d_idx}_{m}(x):\n    return x * {(d_idx % 5) + 1} + {m}\n"
                    f"def label_{d_idx}_{m}(name):\n    return f'{{MODULE_TAG}}:{{name}}'\n"
                )
        files.update(domain_modules)
        files["wave4_entry.py"] = entry_code
        return files

    py_monorepos: list[dict[str, Any]] = [
        {
            "repo": "wave4-py-mono-billing-platform",
            "modules": {
                "svc/billing/proration.py": (
                    "def prorate_cents(monthly_cents, used_days, total_days):\n"
                    "    return (monthly_cents * used_days + total_days // 2) // total_days\n"
                ),
                "svc/compliance/vat_calc.py": (
                    "VAT_RATES = {'DE': 0.19, 'FR': 0.20, 'UK': 0.20, 'US': 0.0}\n"
                    "def compute_vat(net_cents, country, reverse_charge=False):\n"
                    "    if reverse_charge:\n        return 0\n"
                    "    return int(round(net_cents * VAT_RATES.get(country, 0.10)))\n"
                ),
            },
            "tasks": [
                (
                    "prorate-de-vat",
                    "from svc.billing.proration import prorate_cents\nfrom svc.compliance.vat_calc import compute_vat\n\ndef run(monthly, used, total, country, rev):\n    net = prorate_cents(monthly, used, total)\n    vat = compute_vat(net, country, rev)\n    return {'net': net, 'vat': vat, 'gross': net + vat}\n",
                    [9900, 12, 30, "DE", False],
                    {"prefix": "svc/billing/", "glob": "*.py", "includeSymbols": True, "maxEntries": 25},
                    {"query": "def compute_vat", "pathPrefix": "svc/", "maxResults": 10},
                ),
                (
                    "prorate-reverse-charge",
                    "from svc.billing.proration import prorate_cents\nfrom svc.compliance.vat_calc import compute_vat\n\ndef run(monthly, used, total, country, rev):\n    net = prorate_cents(monthly, used, total)\n    vat = compute_vat(net, country, rev)\n    return {'net': net, 'vat': vat, 'gross': net + vat}\n",
                    [15000, 20, 30, "FR", True],
                    {"prefix": "svc/compliance/", "glob": "*.py", "includeSymbols": True, "maxEntries": 25},
                    {"query": "def prorate_cents", "pathPrefix": "svc/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "wave4-py-mono-query-compiler",
            "modules": {
                "svc/catalog/planner.py": (
                    "def choose_index(columns, indexes):\n"
                    "    best = None\n"
                    "    for name, idx_cols in sorted(indexes.items()):\n"
                    "        score = 0\n"
                    "        for c in idx_cols:\n"
                    "            if c in columns:\n                score += 1\n            else:\n                break\n"
                    "        if score > 0 and (best is None or score > best[0]):\n"
                    "            best = (score, name)\n"
                    "    return best[1] if best else 'SEQ_SCAN'\n"
                ),
                "svc/storage/cost_model.py": (
                    "def estimate_cost(rows, plan_name):\n"
                    "    if plan_name == 'SEQ_SCAN':\n        return rows * 2\n"
                    "    return max(5, rows // 10 + 4)\n"
                ),
            },
            "tasks": [
                (
                    "index-scan-cost",
                    "from svc.catalog.planner import choose_index\nfrom svc.storage.cost_model import estimate_cost\n\ndef run(cols, indexes, rows):\n    plan = choose_index(cols, indexes)\n    return {'plan': plan, 'cost': estimate_cost(rows, plan)}\n",
                    [["tenant_id", "created_at"], {"idx_a": ["status"], "idx_b": ["tenant_id", "created_at", "id"]}, 5000],
                    {"prefix": "svc/catalog/", "glob": "*.py", "includeSymbols": True, "maxEntries": 25},
                    {"query": "def estimate_cost", "pathPrefix": "svc/", "maxResults": 10},
                ),
                (
                    "seq-scan-fallback",
                    "from svc.catalog.planner import choose_index\nfrom svc.storage.cost_model import estimate_cost\n\ndef run(cols, indexes, rows):\n    plan = choose_index(cols, indexes)\n    return {'plan': plan, 'cost': estimate_cost(rows, plan)}\n",
                    [["email"], {"idx_a": ["status"], "idx_b": ["tenant_id", "created_at"]}, 1200],
                    {"prefix": "svc/storage/", "glob": "*.py", "includeSymbols": True, "maxEntries": 25},
                    {"query": "def choose_index", "pathPrefix": "svc/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "wave4-py-mono-release-orchestrator",
            "modules": {
                "svc/policy/freeze_window.py": (
                    "def check_gate(env_name, failing_tests, approvals, frozen):\n"
                    "    if failing_tests > 0:\n        return {'allow': False, 'reason': 'tests-failing'}\n"
                    "    if env_name == 'prod' and frozen:\n        return {'allow': False, 'reason': 'freeze-active'}\n"
                    "    needed = 2 if env_name == 'prod' else 1\n"
                    "    if approvals < needed:\n        return {'allow': False, 'reason': 'insufficient-approvals'}\n"
                    "    return {'allow': True, 'reason': 'approved'}\n"
                ),
                "svc/scheduler/wave_plan.py": (
                    "def rollout_batches(nodes, pct):\n"
                    "    step = max(1, (len(nodes) * pct) // 100)\n"
                    "    return [nodes[i : i + step] for i in range(0, len(nodes), step)]\n"
                ),
            },
            "tasks": [
                (
                    "prod-approved-waves",
                    "from svc.policy.freeze_window import check_gate\nfrom svc.scheduler.wave_plan import rollout_batches\n\ndef run(env_name, fails, appr, frozen, nodes, pct):\n    gate = check_gate(env_name, fails, appr, frozen)\n    return {'gate': gate, 'waves': rollout_batches(nodes, pct) if gate['allow'] else []}\n",
                    ["prod", 0, 2, False, ["n1", "n2", "n3", "n4", "n5"], 40],
                    {"prefix": "svc/policy/", "glob": "*.py", "includeSymbols": True, "maxEntries": 25},
                    {"query": "def rollout_batches", "pathPrefix": "svc/", "maxResults": 10},
                ),
                (
                    "prod-frozen-blocked",
                    "from svc.policy.freeze_window import check_gate\nfrom svc.scheduler.wave_plan import rollout_batches\n\ndef run(env_name, fails, appr, frozen, nodes, pct):\n    gate = check_gate(env_name, fails, appr, frozen)\n    return {'gate': gate, 'waves': rollout_batches(nodes, pct) if gate['allow'] else []}\n",
                    ["prod", 0, 3, True, ["n1", "n2", "n3", "n4"], 50],
                    {"prefix": "svc/scheduler/", "glob": "*.py", "includeSymbols": True, "maxEntries": 25},
                    {"query": "def check_gate", "pathPrefix": "svc/", "maxResults": 10},
                ),
            ],
        },
        {
            "repo": "wave4-py-mono-telemetry-mesh",
            "modules": {
                "svc/metrics/quantiles.py": (
                    "def percentile(values, p):\n"
                    "    s = sorted(values)\n"
                    "    idx = min(len(s) - 1, max(0, int((len(s) - 1) * p)))\n"
                    "    return s[idx]\n"
                ),
                "svc/notify/pager.py": (
                    "def classify_latency(p95_ms, sla_ms):\n"
                    "    if p95_ms > sla_ms * 2:\n        return 'CRITICAL'\n"
                    "    if p95_ms > sla_ms:\n        return 'WARN'\n"
                    "    return 'OK'\n"
                ),
            },
            "tasks": [
                (
                    "latency-warn",
                    "from svc.metrics.quantiles import percentile\nfrom svc.notify.pager import classify_latency\n\ndef run(samples, sla):\n    p95 = percentile(samples, 0.95)\n    return {'p95': p95, 'status': classify_latency(p95, sla)}\n",
                    [[40, 55, 60, 80, 95, 110, 145, 160, 210, 260], 150],
                    {"prefix": "svc/metrics/", "glob": "*.py", "includeSymbols": True, "maxEntries": 25},
                    {"query": "def classify_latency", "pathPrefix": "svc/", "maxResults": 10},
                ),
                (
                    "latency-ok",
                    "from svc.metrics.quantiles import percentile\nfrom svc.notify.pager import classify_latency\n\ndef run(samples, sla):\n    p95 = percentile(samples, 0.95)\n    return {'p95': p95, 'status': classify_latency(p95, sla)}\n",
                    [[20, 25, 30, 35, 40, 45, 50, 60, 75, 90], 150],
                    {"prefix": "svc/notify/", "glob": "*.py", "includeSymbols": True, "maxEntries": 25},
                    {"query": "def percentile", "pathPrefix": "svc/", "maxResults": 10},
                ),
            ],
        },
    ]

    for mr in py_monorepos:
        for suffix, entry_code, args, list_req, search_req in mr["tasks"]:
            files = _build_py_monorepo(mr["repo"], mr["modules"], entry_code)
            tid = f"w4py-search-{mr['repo']}-{suffix}"
            fam = f"w4py-search:{mr['repo']}:{suffix}"
            try:
                row = _build_track_c_py_row(
                    task_id=tid,
                    family=fam,
                    repo_name=mr["repo"],
                    files=files,
                    entry_file="wave4_entry.py",
                    entry="run",
                    args=args,
                    list_req=list_req,
                    search_req=search_req,
                )
                rows.append(row)
                print(f"    [Track C PY OK] {tid} files={len(files)} initTok={row['metadata']['initialPromptTokens']} totTok={row['metadata']['totalContextTokens']}", flush=True)
            except Exception as exc:
                print(f"[Track C PY SKIP] {tid}: {type(exc).__name__}: {exc}", file=sys.stderr)

    for rspec in repo_specs:
        repo = rspec["repo"]
        try:
            base_files = load_oss_py_files(
                repo,
                pkg_root=rspec["pkg_root"],
                include_tests=rspec["include_tests"],
                priority_subdirs=rspec["priority"],
                max_files=rspec["max_files"],
            )
        except Exception as exc:
            print(f"[Track C PY SKIP REPO] {repo}: {exc}", file=sys.stderr)
            continue

        if len(base_files) <= ADAPTIVE_MANIFEST_FILE_THRESHOLD:
            print(
                f"[Track C PY SKIP REPO] {repo}: only {len(base_files)} files (need >{ADAPTIVE_MANIFEST_FILE_THRESHOLD})",
                file=sys.stderr,
            )
            continue

        slug = repo.lower().replace("__", "-").replace("_", "-")
        for suffix, entry_code, args, list_req, search_req in rspec["tasks"]:
            files = copy.deepcopy(base_files)
            files["wave4_entry.py"] = entry_code
            tid = f"w4py-search-{slug}-{suffix}"
            fam = f"w4py-search:{repo}:{suffix}"
            try:
                row = _build_track_c_py_row(
                    task_id=tid,
                    family=fam,
                    repo_name=repo,
                    files=files,
                    entry_file="wave4_entry.py",
                    entry="run",
                    args=args,
                    list_req=list_req,
                    search_req=search_req,
                )
                rows.append(row)
                print(f"    [Track C PY OK] {tid} files={len(files)} initTok={row['metadata']['initialPromptTokens']} totTok={row['metadata']['totalContextTokens']}", flush=True)
            except Exception as exc:
                print(f"[Track C PY SKIP] {tid}: {type(exc).__name__}: {exc}", file=sys.stderr)

    return rows


# ---------------------------------------------------------------------------
# Main CLI + 5-axis zero-leakage audit
# ---------------------------------------------------------------------------


def run_zero_leakage_check(rows: list[dict[str, Any]], forbidden: dict[str, set[str]]) -> dict[str, Any]:
    overlaps: dict[str, list[str]] = {k: [] for k in ("id", "family", "sourceHash", "split_component", "repo")}
    for r in rows:
        for k in ("id", "family", "sourceHash", "split_component"):
            v = r.get(k)
            if isinstance(v, str) and v in forbidden[k]:
                overlaps[k].append(v)
        repo = (r.get("metadata") or {}).get("ossRepo")
        if isinstance(repo, str) and repo in forbidden["repo"]:
            overlaps["repo"].append(repo)
    counts = {k: len(set(v)) for k, v in overlaps.items()}
    return {
        "passed": all(c == 0 for c in counts.values()),
        "overlapCounts": counts,
        "overlaps": {k: sorted(set(v))[:10] for k, v in overlaps.items()},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Wave 4 Python CLI + Stateful-World + >120f Code-Search dataset")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--realexec-benchmark", type=Path, default=DEFAULT_REALEXEC_BENCHMARK)
    parser.add_argument("--realexec-manifest", type=Path, default=DEFAULT_REALEXEC_MANIFEST)
    args = parser.parse_args()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    forbidden = load_realexecbench_forbidden(args.realexec_benchmark, args.realexec_manifest)

    print("Building Python Wave 4 Track A (CLI & Test Runners)...", flush=True)
    track_a = build_track_a_py_tasks()
    print(f"  Track A PY: {len(track_a)} verified tasks across {len({r['family'] for r in track_a})} families", flush=True)

    print("Building Python Wave 4 Track B (Stateful Virtual World)...", flush=True)
    track_b = build_track_b_py_tasks()
    print(f"  Track B PY: {len(track_b)} verified tasks across {len({r['family'] for r in track_b})} families", flush=True)

    print("Building Python Wave 4 Track C (>120-file OSS code.list + code.search + code.load)...", flush=True)
    track_c = build_track_c_py_tasks()
    print(
        f"  Track C PY: {len(track_c)} verified tasks across {len({r['metadata']['ossRepo'] for r in track_c})} OSS repos",
        flush=True,
    )

    all_rows = track_a + track_b + track_c
    # Deduplicate task IDs cleanly
    seen_ids: set[str] = set()
    unique_rows: list[dict[str, Any]] = []
    for r in all_rows:
        if r["id"] in seen_ids:
            continue
        seen_ids.add(r["id"])
        unique_rows.append(r)

    leak = run_zero_leakage_check(unique_rows, forbidden)
    if not leak["passed"]:
        raise RuntimeError(f"Zero-leakage check FAILED: {leak}")

    out_jsonl = args.out_dir / "py-tasks.jsonl"
    with out_jsonl.open("w", encoding="utf-8") as fh:
        for r in unique_rows:
            fh.write(_json_compact(r) + "\n")

    summary = {
        "schema": "wave4-py-summary/1",
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "totalTasks": len(unique_rows),
        "byTrack": {
            "track_a_cli": len(track_a),
            "track_b_stateful_world": len(track_b),
            "track_c_code_search": len(track_c),
        },
        "uniqueFamilies": len({r["family"] for r in unique_rows}),
        "uniqueTrackCFamilies": len({r["family"] for r in track_c}),
        "uniqueTrackCOssRepos": sorted({r["metadata"]["ossRepo"] for r in track_c}),
        "maxContextTokens": max((r["metadata"]["totalContextTokens"] for r in unique_rows), default=0),
        "maxTurnTokens": max((r["metadata"]["maxTurnTokens"] for r in unique_rows), default=0),
        "trackCFileCountRange": [
            min((r["metadata"]["fileCount"] for r in track_c), default=0),
            max((r["metadata"]["fileCount"] for r in track_c), default=0),
        ],
        "zeroLeakage": leak,
    }
    (args.out_dir / "py-summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
