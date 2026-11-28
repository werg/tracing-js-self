#!/usr/bin/env python3
"""Wave 5 Semantic Python Dev-Server & End-to-End Integration Task Builder.

Builds >= 90 verified, pre-exported multi-file Python execution tasks across >= 25
distinct real-world WSGI/ASGI dev-server & integration application families
(>= 40 verified counterfactual causal pairs).

Each application bundles REAL pure-Python OSS libraries from the local caches
(`/tmp/oss-py-scale-cache`, `/tmp/oss-py-wave3-cache`, `/tmp/stateful-oss-cache/py`)
together with realistic multi-file application layers (`app.py`, `routes/*.py`,
`middleware/*.py`, `models/*.py`, `services/*.py`, `schemas/*.py`, plus distractor
modules) totaling 15-120 files and 8K-52K tokens per task.

Every scenario drives 4-6 sequential stateful HTTP requests through real
in-process Bottle / Starlette (ASGI) / Falcon (WSGI) / Routes handlers backed by
in-memory SQLite or TinyDB, virtual FS (`fs.*`), environment config (`env.get`),
outbound webhooks (`http.request`), structured logging (`platform.log`), and
deterministic clocks (`platform.time`).

Every admitted task is verified 2x independently across PYTHONHASHSEED=101 and
PYTHONHASHSEED=202, replayed step-by-step through `create_python_session`,
checked for strict cl100k_base token budgets (total <= 64,000, Turn-1 <= 43,000,
max single turn <= 19,500), validated with `_is_preexported_row`, audited for
causal-prefix counterfactual divergence, and checked for 0 leakage against
`realexecbench-v1`.
"""

from __future__ import annotations

import argparse
import ast
import concurrent.futures
import copy
from datetime import datetime, timezone
import hashlib
import http.server
import json
import os
from pathlib import Path
import queue
import shutil
import socketserver
import statistics
import subprocess
import sys
import tempfile
import threading
from typing import Any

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
    CODE_LOAD_OPERATION,
    normalized_multifile_source_hash,
)
from tinker_py.codec import encode_readable  # noqa: E402
from tinker_py.execution import (  # noqa: E402
    _audit_causal_prefix_pair,
    audit_python_supervision,
    create_python_session,
    export_python_example,
    prepare_python_task,
)

DEFAULT_BENCHMARK_JSONL = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/benchmark.jsonl")
DEFAULT_BENCHMARK_MANIFEST = Path("/home/werg/tracing-js-self/runs/realexecbench-v1/manifest.json")
DEFAULT_EVAL_MANIFEST_260 = Path("/home/werg/tracing-js-self/runs/messy-v6-stage8/eval-manifest-260.json")
DEFAULT_OUTPUT_DIR = _REPO_ROOT / "runs/wave5-devserver-py"

HASH_SEED_PASS1 = "101"
HASH_SEED_PASS2 = "202"

MAX_CONTEXT_TOKENS = 64_000
MAX_TURN1_TOKENS = 43_000
MAX_SINGLE_TURN_TOKENS = 19_500
MIN_FILES = 15
MAX_FILES = 120

CACHE_ROOTS = (
    Path("/tmp/stateful-oss-cache/py"),
    Path("/tmp/oss-py-scale-cache"),
    Path("/tmp/oss-py-wave3-cache"),
)


def _json_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _sha256(value: Any) -> str:
    text = value if isinstance(value, str) else _json_compact(value)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _count_tokens(text: str) -> int:
    if _TIKTOKEN_ENC is not None:
        return len(_TIKTOKEN_ENC.encode(text, disallowed_special=()))
    return max(1, (len(text) + 3) // 4)


def _is_preexported_row(item: dict[str, Any]) -> bool:
    return (
        isinstance(item.get("messages"), list)
        and bool(item["messages"])
        and isinstance(item.get("sourceHash"), str)
        and isinstance(item.get("task"), dict)
    )


def _stats(values: list[int]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "min": 0, "p50": 0, "p95": 0, "max": 0, "mean": 0.0}
    ordered = sorted(values)
    n = len(ordered)
    p95_idx = min(n - 1, max(0, int(0.95 * (n - 1))))
    return {
        "count": n,
        "min": ordered[0],
        "p50": int(statistics.median(ordered)),
        "p95": ordered[p95_idx],
        "max": ordered[-1],
        "mean": round(sum(ordered) / n, 1),
    }


def _find_cached_repo(repo_name: str) -> Path:
    for root in CACHE_ROOTS:
        cand = root / repo_name
        if cand.is_dir() and any(cand.iterdir()):
            return cand
    raise FileNotFoundError(f"Cached repo {repo_name!r} not found in {CACHE_ROOTS}")


def _load_pkg(
    repo_name: str,
    subpath: str,
    *,
    single_file: str | None = None,
    max_file_bytes: int = 380_000,
    exclude_substrings: tuple[str, ...] = ("tests/", "benchmark", "mypy_plugin", "__main__", "cli.py", "ipython.py"),
) -> dict[str, str]:
    repo_dir = _find_cached_repo(repo_name)
    files: dict[str, str] = {}
    if single_file:
        src_path = repo_dir / subpath / single_file if subpath != "." else repo_dir / single_file
        if not src_path.is_file():
            raise FileNotFoundError(f"Missing {src_path}")
        text = src_path.read_text(encoding="utf-8", errors="ignore")
        ast.parse(text)
        files[single_file] = text
        return files

    base = repo_dir / subpath if subpath != "." else repo_dir
    if not base.is_dir():
        raise FileNotFoundError(f"Missing package dir {base}")
    parent = base.parent
    for fp in sorted(base.rglob("*.py")):
        rel = fp.relative_to(parent).as_posix()
        if any(ex in rel for ex in exclude_substrings):
            continue
        raw = fp.read_bytes()
        if b"\x00" in raw or len(raw) > max_file_bytes:
            continue
        text = raw.decode("utf-8", errors="ignore")
        try:
            ast.parse(text)
        except SyntaxError:
            continue
        files[rel] = text
    if not files:
        raise RuntimeError(f"No valid .py files collected from {base}")
    return files


# ---------------------------------------------------------------------------
# Forbidden benchmark loader (RealExecBench v1)
# ---------------------------------------------------------------------------


def _load_forbidden_benchmark(
    benchmark_jsonl: Path,
    benchmark_manifest: Path,
    eval_manifest_260: Path = DEFAULT_EVAL_MANIFEST_260,
) -> dict[str, set[str]]:
    forbidden: dict[str, set[str]] = {
        "ids": set(),
        "families": set(),
        "sourceHashes": set(),
        "split_components": set(),
        "normalized_source_sha256": set(),
        "repos": set(),
    }
    if benchmark_jsonl.is_file():
        for line in benchmark_jsonl.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if isinstance(row.get("id"), str):
                forbidden["ids"].add(row["id"])
            if isinstance(row.get("family"), str):
                forbidden["families"].add(row["family"])
            if isinstance(row.get("sourceHash"), str):
                forbidden["sourceHashes"].add(row["sourceHash"])
                forbidden["normalized_source_sha256"].add(row["sourceHash"])
            task_obj = row.get("task") or {}
            if isinstance(task_obj.get("files"), dict) and isinstance(task_obj.get("entryFile"), str):
                try:
                    forbidden["normalized_source_sha256"].add(
                        normalized_multifile_source_hash(task_obj["files"], task_obj["entryFile"])
                    )
                except Exception:
                    pass
            elif isinstance(task_obj.get("source"), str):
                forbidden["normalized_source_sha256"].add(_sha256(task_obj["source"]))
            if isinstance(row.get("split_component"), str):
                forbidden["split_components"].add(row["split_component"])
            meta = row.get("metadata") or {}
            repo = meta.get("repo")
            if isinstance(repo, str) and repo:
                forbidden["repos"].add(repo.lower())
                if "__" in repo:
                    forbidden["repos"].add(repo.split("__", 1)[1].lower())
    if benchmark_manifest.is_file():
        man = json.loads(benchmark_manifest.read_text(encoding="utf-8"))
        for ids in (man.get("task_ids_by_track") or {}).values():
            for tid in ids:
                if isinstance(tid, str):
                    forbidden["ids"].add(tid)
    if eval_manifest_260.is_file():
        em = json.loads(eval_manifest_260.read_text(encoding="utf-8"))
        for ids in (em.get("splits") or {}).values():
            for tid in ids:
                if isinstance(tid, str):
                    forbidden["ids"].add(tid)
    return forbidden


# ---------------------------------------------------------------------------
# Deterministic local HTTP server + Live I/O capture probe
# ---------------------------------------------------------------------------


class _DeterministicHttpServer:
    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, dict[str, str], bytes] | list[tuple[int, dict[str, str], bytes]]] = {}
        self._call_counts: dict[str, int] = {}
        self._server: socketserver.TCPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    def start(self) -> int:
        owner = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return None

            def _serve(self) -> None:
                spec = owner.routes.get(self.path)
                if spec is None:
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    body = b'{"error":"not_found"}'
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if isinstance(spec, list):
                    idx = owner._call_counts.get(self.path, 0)
                    owner._call_counts[self.path] = idx + 1
                    status, headers, body = spec[min(idx, len(spec) - 1)]
                else:
                    status, headers, body = spec
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                self._serve()

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length > 0:
                    _ = self.rfile.read(length)
                self._serve()

            def do_PUT(self) -> None:
                self.do_POST()

            def do_DELETE(self) -> None:
                self._serve()

        class _ReusableTCPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = _ReusableTCPServer(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.port

    def set_routes(self, routes: dict[str, Any]) -> None:
        self.routes = dict(routes)
        self._call_counts = {}

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


_LIVE_CAPTURE_SCRIPT = r"""
import asyncio
import builtins
import inspect
import io
import json
import os
import random
import signal
import sys
import time
import uuid

sys.path.insert(0, sys.argv[1])
from tinker_py.codebase import (
    guest_filename_for,
    load_virtual_entry_module,
    normalize_codebase_files,
)
from tinker_py.codec import decode_readable, encode_exception, encode_readable
from tinker_py.http_tools import DEFAULT_HTTP_TIMEOUT_S, MAX_HTTP_BODY_BYTES, install_live_http_hooks
from tinker_py.io_tools import (
    DEFAULT_SUBPROCESS_TIMEOUT_S,
    MAX_IO_BYTES,
    MAX_LIVE_CALLS,
    install_live_io_hooks,
    is_guest_caller,
)

def _on_alarm(_sig, _frame):
    raise TimeoutError("live capture timeout")

if hasattr(signal, "SIGALRM"):
    signal.signal(signal.SIGALRM, _on_alarm)
    signal.setitimer(signal.ITIMER_REAL, 15.0)

real_stdout = sys.stdout
try:
    req = json.loads(sys.stdin.read())
    files, entry_file, _init = normalize_codebase_files(req["files"], req["entryFile"])
    all_src = "\n".join(files.values())
    entry = req["entry"]
    args = decode_readable(req["args"])

    recorded = []
    time_counter = [0]
    uuid_counter = [0]
    io_depth = [0]
    real_time = time.time
    real_monotonic = time.monotonic

    def _next_det_time():
        val = 1710000000.0 + time_counter[0] * 1.5
        time_counter[0] += 1
        return val

    def _rec_print(*p_args, **_kwargs):
        if io_depth[0] > 0:
            return
        if len(recorded) >= MAX_LIVE_CALLS:
            raise RuntimeError("too many recorded calls")
        recorded.append({
            "operation": "platform.print",
            "arguments": encode_readable(list(p_args)),
            "status": "fulfilled",
            "result": None,
        })

    def _rec_time():
        if not is_guest_caller(io_depth):
            return real_time()
        val = _next_det_time()
        recorded.append({
            "operation": "platform.time",
            "arguments": [],
            "status": "fulfilled",
            "result": val,
        })
        return val

    def _rec_monotonic():
        if not is_guest_caller(io_depth):
            return real_monotonic()
        val = _next_det_time()
        recorded.append({
            "operation": "platform.time",
            "arguments": [],
            "status": "fulfilled",
            "result": val,
        })
        return val

    enable_urllib = ("urllib" in all_src) or ("urlopen" in all_src)
    enable_requests = "requests" in all_src
    if enable_urllib or enable_requests:
        install_live_http_hooks(
            recorded,
            max_body_bytes=MAX_HTTP_BODY_BYTES,
            default_timeout=DEFAULT_HTTP_TIMEOUT_S,
            enable_urllib=enable_urllib,
            enable_requests=enable_requests,
            io_depth=io_depth,
        )

    time.time = _rec_time
    time.monotonic = _rec_monotonic
    random.seed(17)

    guest_builtins = dict(vars(builtins))
    guest_builtins["print"] = _rec_print
    flush_io = install_live_io_hooks(
        recorded,
        io_depth=io_depth,
        guest_builtins=guest_builtins,
        max_io_bytes=MAX_IO_BYTES,
        max_recorded_calls=MAX_LIVE_CALLS,
        default_subprocess_timeout=DEFAULT_SUBPROCESS_TIMEOUT_S,
        next_time_fn=_next_det_time,
    )

    orig_uuid4_hook = uuid.uuid4
    def _det_uuid4():
        if not is_guest_caller(io_depth):
            return orig_uuid4_hook()
        idx = uuid_counter[0]
        uuid_counter[0] += 1
        u = str(uuid.UUID(int=0x11112222333344445555666677770000 + idx))
        recorded.append({
            "operation": "platform.uuid",
            "arguments": [],
            "status": "fulfilled",
            "result": u,
        })
        return uuid.UUID(u)
    uuid.uuid4 = _det_uuid4

    touched_non_entry = set()
    guest_to_rel = {guest_filename_for(p): p for p in files}

    def _trace(frame, event, _arg):
        if event == "call":
            rel = guest_to_rel.get(frame.f_code.co_filename)
            if rel and rel != entry_file:
                touched_non_entry.add(rel)
        return None

    sys.stdout = io.StringIO()
    kind = "return"
    try:
        entry_mod, _finder = load_virtual_entry_module(files, entry_file, guest_builtins, {})
        fn = getattr(entry_mod, entry, None)
        if not callable(fn):
            raise TypeError(f"Entry {entry!r} not callable")
        sys.settrace(_trace)
        try:
            res = fn(*args)
            if inspect.isawaitable(res):
                res = asyncio.run(res)
            flush_io()
        except Exception as exc:
            kind = "throw"
            res = encode_exception(exc)
        finally:
            sys.settrace(None)
    finally:
        sys.stdout = real_stdout
        if hasattr(signal, "SIGALRM"):
            signal.setitimer(signal.ITIMER_REAL, 0.0)

    enc_out = encode_readable({"arguments": args, "value": res})
    real_stdout.write(json.dumps({
        "ok": True,
        "kind": kind,
        "result": enc_out,
        "recordedCalls": recorded,
        "touchedFiles": sorted(touched_non_entry),
    }, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n")
except Exception as exc:
    sys.stdout = real_stdout
    if hasattr(signal, "SIGALRM"):
        signal.setitimer(signal.ITIMER_REAL, 0.0)
    real_stdout.write(json.dumps({
        "ok": False,
        "error": f"{type(exc).__name__}: {exc}",
    }, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")
"""


def _seed_workspace(workdir: Path, world_files: dict[str, str]) -> None:
    for rel, content in world_files.items():
        target = workdir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


def _run_live_capture(
    *,
    files: dict[str, str],
    entry_file: str,
    entry: str,
    args: list[Any],
    world_files: dict[str, str],
    world_env: dict[str, str],
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="wave5-devsrv-") as tmp:
        workdir = Path(tmp)
        _seed_workspace(workdir, world_files)
        clean_env: dict[str, str] = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(workdir),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONHASHSEED": HASH_SEED_PASS1,
        }
        clean_env.update(world_env)
        payload = {
            "files": files,
            "entryFile": entry_file,
            "entry": entry,
            "args": encode_readable(args),
        }
        proc = subprocess.run(
            [sys.executable, "-c", _LIVE_CAPTURE_SCRIPT, _TRAINING_DIR],
            input=json.dumps(payload, ensure_ascii=True, separators=(",", ":")),
            capture_output=True,
            text=True,
            cwd=workdir,
            env=clean_env,
            timeout=25,
            check=False,
        )
        stdout = proc.stdout.strip()
        if not stdout:
            return {"ok": False, "error": f"Empty probe stdout (rc={proc.returncode}): {proc.stderr.strip()[-400:]}"}
        return json.loads(stdout.splitlines()[-1])


# ---------------------------------------------------------------------------
# 2x Cross-PYTHONHASHSEED Verification Harness (101 vs 202 + Live Replay)
# ---------------------------------------------------------------------------


class _PyWorkerClient:
    """Thread-safe persistent client for `tools/tinker-execution-py.py` with explicit PYTHONHASHSEED."""

    def __init__(self, hash_seed: str = HASH_SEED_PASS2) -> None:
        self._hash_seed = hash_seed
        self._lock = threading.Lock()
        self._seq = 0
        self._proc: subprocess.Popen[str] | None = None
        self._start()

    def _start(self) -> None:
        self._proc = subprocess.Popen(
            [sys.executable, str(_REPO_ROOT / "tools/tinker-execution-py.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            env={**os.environ, "PYTHONPATH": _TRAINING_DIR, "PYTHONHASHSEED": self._hash_seed},
        )
        health = self._raw_request("health")
        if not health.get("schema"):
            raise RuntimeError(f"Unhealthy worker: {health}")

    def _raw_request(self, op: str, **kwargs: Any) -> Any:
        assert self._proc is not None and self._proc.stdin and self._proc.stdout
        self._seq += 1
        req_id = f"req-{self._seq}"
        payload = {"id": req_id, "op": op, **kwargs}
        self._proc.stdin.write(_json_compact(payload) + "\n")
        self._proc.stdin.flush()
        line = self._proc.stdout.readline()
        if not line:
            err = self._proc.stderr.read() if self._proc.stderr else ""
            raise RuntimeError(f"Worker EOF on {op}: {err[-300:]}")
        resp = json.loads(line)
        if not resp.get("ok"):
            raise RuntimeError(f"Worker error on {op}: {resp.get('error')}")
        return resp["result"]

    def request(self, op: str, **kwargs: Any) -> Any:
        with self._lock:
            try:
                return self._raw_request(op, **kwargs)
            except Exception:
                self.close_unlocked()
                self._start()
                raise

    def close_unlocked(self) -> None:
        if self._proc is not None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
                self._proc.wait(timeout=3)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            finally:
                for stream in (self._proc.stdout, self._proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass
            self._proc = None

    def close(self) -> None:
        with self._lock:
            self.close_unlocked()


def _extract_declared_and_used_tools(messages: list[dict[str, Any]]) -> tuple[set[str], list[str]]:
    declared: set[str] = set()
    used: list[str] = []
    for msg in messages:
        if msg.get("role") == "tool_declare":
            try:
                for item in json.loads(msg["content"]):
                    name = (item.get("function") or {}).get("name")
                    if isinstance(name, str):
                        declared.add(name)
            except Exception:
                pass
        elif msg.get("role") == "assistant" and isinstance(msg.get("tool_calls"), list):
            for tc in msg["tool_calls"]:
                name = (tc.get("function") or {}).get("name")
                if isinstance(name, str):
                    used.append(name)
    return declared, used


def _measure_tokens(messages: list[dict[str, Any]]) -> dict[str, int]:
    turn1_end = 3 if (len(messages) > 1 and messages[1].get("role") == "tool_declare") else 2
    turn1_toks = _count_tokens(_json_compact(messages[:turn1_end]))
    full_toks = _count_tokens(_json_compact(messages))
    max_turn_toks = 0
    for m in messages:
        t = _count_tokens(_json_compact(m))
        if t > max_turn_toks:
            max_turn_toks = t
    return {"total": full_toks, "turn1": turn1_toks, "max_turn": max_turn_toks}


def _replay_via_bridge(worker: _PyWorkerClient, task: dict[str, Any], messages: list[dict[str, Any]], expected_ext_calls: int) -> None:
    started = worker.request("start", task=task)
    sid = started["sessionId"]
    try:
        start_idx = next(i for i, m in enumerate(messages) if m.get("role") == "user") + 1
        idx = start_idx
        while idx < len(messages):
            m = messages[idx]
            idx += 1
            if m.get("role") != "assistant":
                raise RuntimeError(f"Expected assistant message at {idx - 1}")
            step_res = worker.request("step", sessionId=sid, action=m, generatedTokens=0)
            for obs in step_res["messages"]:
                if idx >= len(messages) or messages[idx] != obs:
                    raise RuntimeError(f"Bridge observation mismatch at {idx}")
                idx += 1
        grade = worker.request("grade", sessionId=sid)
        if not grade.get("success"):
            raise RuntimeError(f"Bridge replay grade failed: {grade}")
        if int(grade.get("externalCalls", -1)) != expected_ext_calls:
            raise RuntimeError(f"Bridge externalCalls mismatch: {grade.get('externalCalls')} != {expected_ext_calls}")
    finally:
        try:
            worker.request("close", sessionId=sid)
        except Exception:
            pass


def _verify_task_2x(
    task: dict[str, Any],
    worker_pool_101: queue.Queue[_PyWorkerClient],
    worker_pool_202: queue.Queue[_PyWorkerClient],
    *,
    trace_format: str = "compact",
) -> dict[str, Any]:
    files = task.get("files") or {}
    if not (MIN_FILES <= len(files) <= MAX_FILES):
        raise RuntimeError(f"File count {len(files)} outside [{MIN_FILES}, {MAX_FILES}]")

    def _export_both(fmt_name: str) -> tuple[dict[str, Any], dict[str, Any]]:
        w1 = worker_pool_101.get()
        try:
            ex1 = w1.request("export", task=task, traceFormat=fmt_name, reasoningChannel="thinking")
        finally:
            worker_pool_101.put(w1)
        w2 = worker_pool_202.get()
        try:
            ex2 = w2.request("export", task=task, traceFormat=fmt_name, reasoningChannel="thinking")
        finally:
            worker_pool_202.put(w2)
        return ex1, ex2

    fmt = trace_format
    pass1, pass2 = _export_both(fmt)

    if pass1["sourceHash"] != pass2["sourceHash"] or pass1["messages"] != pass2["messages"]:
        if fmt == "compact":
            fmt = "actions-only"
            pass1, pass2 = _export_both(fmt)
            if pass1["sourceHash"] != pass2["sourceHash"] or pass1["messages"] != pass2["messages"]:
                raise RuntimeError("Non-deterministic across PYTHONHASHSEED 101 vs 202 (even actions-only)")
        else:
            raise RuntimeError("Non-deterministic across PYTHONHASHSEED 101 vs 202")

    toks = _measure_tokens(pass1["messages"])
    if (toks["total"] > MAX_CONTEXT_TOKENS or toks["turn1"] > MAX_TURN1_TOKENS or toks["max_turn"] > MAX_SINGLE_TURN_TOKENS) and fmt == "compact":
        fmt = "actions-only"
        pass1, pass2 = _export_both(fmt)
        if pass1["sourceHash"] != pass2["sourceHash"] or pass1["messages"] != pass2["messages"]:
            raise RuntimeError("Non-deterministic across PYTHONHASHSEED 101 vs 202 (actions-only)")
        toks = _measure_tokens(pass1["messages"])

    if toks["total"] > MAX_CONTEXT_TOKENS:
        raise RuntimeError(f"Context tokens exceeded: {toks['total']} > {MAX_CONTEXT_TOKENS}")
    if toks["turn1"] > MAX_TURN1_TOKENS:
        raise RuntimeError(f"Turn-1 tokens exceeded: {toks['turn1']} > {MAX_TURN1_TOKENS}")
    if toks["max_turn"] > MAX_SINGLE_TURN_TOKENS:
        raise RuntimeError(f"Max turn tokens exceeded: {toks['max_turn']} > {MAX_SINGLE_TURN_TOKENS}")

    meta1 = pass1.get("metadata") or {}
    trace_audit = meta1.get("traceAudit") or {}
    ext_calls = int(meta1.get("externalCalls", 0))
    if ext_calls < 1:
        raise RuntimeError("Task has 0 external I/O calls")
    code_load_calls = int(meta1.get("codeLoadCalls") or trace_audit.get("codeLoadCalls") or 0)
    code_load_bytes = int(meta1.get("codeLoadBytes") or trace_audit.get("codeLoadBytes") or 0)
    if code_load_calls < 1:
        raise RuntimeError("Task has 0 code.load calls")

    declared, used = _extract_declared_and_used_tools(pass1["messages"])
    undeclared = [op for op in used if op not in declared]
    if undeclared:
        raise RuntimeError(f"Undeclared tools used: {sorted(set(undeclared))}")

    # 2x Live bridge replay verification across PYTHONHASHSEED=101 and PYTHONHASHSEED=202
    w1 = worker_pool_101.get()
    try:
        _replay_via_bridge(w1, task, pass1["messages"], ext_calls)
    finally:
        worker_pool_101.put(w1)
    w2 = worker_pool_202.get()
    try:
        _replay_via_bridge(w2, task, pass2["messages"], ext_calls)
    finally:
        worker_pool_202.put(w2)

    loaded_paths: set[str] = set(task.get("initialLoadedFiles") or [task["entryFile"]])
    for m in pass1["messages"]:
        if m.get("role") == "assistant" and isinstance(m.get("tool_calls"), list):
            for tc in m["tool_calls"]:
                fn = tc.get("function") or {}
                if fn.get("name") == CODE_LOAD_OPERATION:
                    raw_a = json.loads(fn.get("arguments") or "{}")
                    for req in raw_a.get("arguments") or []:
                        if isinstance(req, dict) and isinstance(req.get("path"), str):
                            loaded_paths.add(req["path"])

    non_cl_ops = [op for op in used if op != CODE_LOAD_OPERATION]
    norm_src_sha = normalized_multifile_source_hash(files, task["entryFile"])
    est_repo_tokens = sum(_count_tokens(src) for src in files.values())
    row = dict(pass1)
    row["split_component"] = _sha256(f"{pass1['family']}:{pass1['sourceHash']}")
    if (task.get("metadata") or {}).get("pair_id"):
        row["pair_id"] = task["metadata"]["pair_id"]
    row["metadata"] = {
        **(task.get("metadata") or {}),
        **meta1,
        "multifile": True,
        "codeLoadCalls": code_load_calls,
        "codeLoadBytes": code_load_bytes,
        "normalized_source_sha256": norm_src_sha,
        "estRepoTokens": est_repo_tokens,
        "tiktokenTokens": toks["total"],
        "turn1Tokens": toks["turn1"],
        "maxTurnTokens": toks["max_turn"],
        "fileCount": len(files),
        "loadedFileCount": len(loaded_paths),
        "loadedFiles": sorted(loaded_paths),
        "distractorCount": len(files) - len(loaded_paths),
        "externalOps": sorted(set(non_cl_ops)),
        "deterministic2xVerified": True,
        "pythonHashSeeds": [HASH_SEED_PASS1, HASH_SEED_PASS2],
        "liveReplayVerified": True,
        "bridgeReplay2xVerified": True,
    }
    if not _is_preexported_row(row):
        raise RuntimeError("Failed _is_preexported_row check")
    return row


# ---------------------------------------------------------------------------
# Shared Realistic Multi-File App Scaffolding & Distractor Modules
# ---------------------------------------------------------------------------

_WSGI_DISPATCH_HELPER = '''"""Deterministic in-process WSGI request dispatcher."""
import io
import json


def dispatch_wsgi(app, method: str, path: str, body=None, headers=None, query_string: str = ""):
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    env = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query_string,
        "SERVER_NAME": "localhost",
        "SERVER_PORT": "8080",
        "wsgi.version": (1, 0),
        "wsgi.url_scheme": "http",
        "wsgi.input": io.BytesIO(raw),
        "wsgi.errors": io.StringIO(),
        "wsgi.multithread": False,
        "wsgi.multiprocess": False,
        "wsgi.run_once": False,
        "CONTENT_LENGTH": str(len(raw)),
        "CONTENT_TYPE": "application/json",
    }
    for k, v in (headers or {}).items():
        env["HTTP_" + k.upper().replace("-", "_")] = str(v)
    captured = {"status": 500, "headers": {}}

    def start_response(status, resp_headers, exc_info=None):
        captured["status"] = int(status.split(" ", 1)[0])
        captured["headers"] = {hk.lower(): hv for hk, hv in resp_headers}

    chunks = app(env, start_response)
    raw_out = b"".join(chunks).decode("utf-8")
    try:
        parsed = json.loads(raw_out) if raw_out else None
    except ValueError:
        parsed = raw_out
    return {"status": captured["status"], "headers": captured["headers"], "body": parsed}
'''

_ASGI_DISPATCH_HELPER = '''"""Deterministic in-process ASGI 3.0 request dispatcher."""
import json


async def dispatch_asgi(app, method: str, path: str, body=None, headers=None, query_string: str = ""):
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    hdr_list = [(b"content-type", b"application/json")]
    for k, v in (headers or {}).items():
        hdr_list.append((k.lower().encode("utf-8"), str(v).encode("utf-8")))
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": raw, "more_body": False}
        return {"type": "http.disconnect"}

    out = {"status": 500, "headers": {}, "body": b""}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = int(msg["status"])
            out["headers"] = {k.decode("utf-8"): v.decode("utf-8") for k, v in msg.get("headers", [])}
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": query_string.encode("utf-8"),
        "headers": hdr_list,
        "client": ("127.0.0.1", 12345),
        "server": ("devserver", 8080),
    }
    await app(scope, receive, send)
    raw_out = out["body"].decode("utf-8")
    try:
        parsed = json.loads(raw_out) if raw_out else None
    except ValueError:
        parsed = raw_out
    return {"status": out["status"], "headers": out["headers"], "body": parsed}
'''

_DISTRACTOR_APP_MODULES: dict[str, str] = {
    "config/__init__.py": "",
    "config/settings.py": '''"""Default server configuration settings (overridable via environment)."""

DEFAULT_SETTINGS = {
    "service_name": "devserver-api",
    "timeout_ms": 2500,
    "max_batch_size": 100,
    "cors_origins": ["https://app.internal"],
}


def get_setting(key: str, default=None):
    return DEFAULT_SETTINGS.get(key, default)
''',
    "middleware/__init__.py": "",
    "middleware/cors.py": '''"""CORS header helper for browser preflight responses."""

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "https://app.internal",
    "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": "Authorization, Content-Type, Idempotency-Key, X-OTP-Code",
}


def apply_cors(headers: dict) -> dict:
    merged = dict(headers)
    merged.update(CORS_HEADERS)
    return merged
''',
    "routes/__init__.py": "",
    "routes/health.py": '''"""Readiness and liveness probe payload builder."""


def liveness_payload(service: str, uptime_s: float) -> dict:
    return {"status": "ok", "service": service, "uptime_s": round(uptime_s, 3)}
''',
    "services/__init__.py": "",
    "services/metrics.py": '''"""In-memory counter registry for request latency and status codes."""


class MetricsRegistry:
    def __init__(self) -> None:
        self.counters: dict[str, int] = {}

    def incr(self, name: str, delta: int = 1) -> int:
        self.counters[name] = self.counters.get(name, 0) + delta
        return self.counters[name]

    def snapshot(self) -> dict[str, int]:
        return dict(sorted(self.counters.items()))
''',
    "models/__init__.py": "",
    "models/migrations.py": '''"""Schema version metadata for local sqlite3 migrations."""

MIGRATION_VERSION = 3


def migration_banner() -> str:
    return f"schema-v{MIGRATION_VERSION}"
''',
    "schemas/__init__.py": "",
    "schemas/errors.py": '''"""Standard RFC-7807 error envelope formatter."""


def error_envelope(code: str, detail: str, status: int = 400) -> dict:
    return {"error": code, "detail": detail, "status": status}
''',
}


def _pad_to_min_files(files: dict[str, str], min_files: int = 18, max_files: int = 115) -> dict[str, str]:
    """Ensure codebase has realistic 15-120 files using distractor OSS/app modules."""
    out = dict(files)
    for k, v in _DISTRACTOR_APP_MODULES.items():
        if len(out) >= max_files:
            break
        out.setdefault(k, v)
    distractor_pkgs = [
        ("un33k__python-slugify", "slugify", None),
        ("tkem__cachetools", "src/cachetools", None),
        ("hukkin__tomli", "src/tomli", None),
        ("hukkin__tomli-w", "src/tomli_w", None),
        ("pallets__cachelib", "src/cachelib", None),
        ("theskumar__python-dotenv", "src/dotenv", None),
    ]
    for repo_name, sub, sf in distractor_pkgs:
        if len(out) >= min_files:
            break
        try:
            pkg = _load_pkg(repo_name, sub, single_file=sf)
            for pk, pv in pkg.items():
                if len(out) >= max_files:
                    break
                out.setdefault(pk, pv)
        except Exception:
            continue
    return out


# ---------------------------------------------------------------------------
# 26 Multi-File Integration App Families (4 variants = 2 causal pairs each)
# ---------------------------------------------------------------------------


def build_all_scenarios(http_server: _DeterministicHttpServer) -> list[dict[str, Any]]:
    base_url = f"http://127.0.0.1:{http_server.port}"
    scenarios: list[dict[str, Any]] = []

    def _add_app(
        *,
        slug: str,
        framework: str,
        oss_repos: list[str],
        files: dict[str, str],
        entry_file: str,
        entry: str,
        args: list[Any],
        pairs: list[tuple[str, dict[str, Any], dict[str, Any]]],
        features: list[str],
        initial_loaded_files: list[str] | None = None,
    ) -> None:
        full_files = _pad_to_min_files(files, min_files=18, max_files=115)
        init_loaded = list(initial_loaded_files) if initial_loaded_files else [entry_file]
        if framework == "falcon" and initial_loaded_files is None:
            for fp in ("falcon/app.py", "falcon/routing/compiled.py", "falcon/app_helpers.py"):
                if fp in full_files:
                    init_loaded.append(fp)
        for pair_slug, var_a, var_b in pairs:
            scenarios.append({
                "slug": slug,
                "pair_slug": pair_slug,
                "pair_id": f"wave5-devserver:{slug}:{pair_slug}",
                "framework": framework,
                "oss_repos": oss_repos,
                "files": full_files,
                "entry_file": entry_file,
                "entry": entry,
                "initial_loaded_files": init_loaded,
                "args": args,
                "variants": [var_a, var_b],
                "features": ["wave5-devserver", "causal-pair", "multi-file", "code-load", framework, *features],
            })

    # Preload reusable OSS packages
    bottle_pkg = _load_pkg("bottlepy__bottle", ".", single_file="bottle.py")
    starlette_pkg = {
        **_load_pkg("agronholm__anyio", "src/anyio"),
        **_load_pkg("encode__starlette", "starlette"),
    }
    falcon_pkg = _load_pkg(
        "falconry__falcon",
        "falcon",
        exclude_substrings=("tests/", "benchmark", "mypy_plugin", "__main__", "cli.py", "ipython.py", "falcon/asgi/", "falcon/testing/"),
    )
    routes_pkg = {
        **_load_pkg("benjaminp__six", ".", single_file="six.py"),
        **_load_pkg("bbangert__routes", "routes"),
    }
    itsdangerous_pkg = _load_pkg("pallets__itsdangerous", "src/itsdangerous")
    pyjwt_pkg = _load_pkg("jpadilla__pyjwt", "jwt")
    pyotp_pkg = _load_pkg("pyauth__pyotp", "src/pyotp")
    pybreaker_pkg = _load_pkg("danielfm__pybreaker", "src/pybreaker")
    tinydb_pkg = _load_pkg("msiemens__tinydb", "tinydb")
    voluptuous_pkg = _load_pkg("alecthomas__voluptuous", "voluptuous")
    typesystem_pkg = _load_pkg("encode__typesystem", "typesystem")
    marshmallow_pkg = _load_pkg("marshmallow-code__marshmallow", "src/marshmallow")
    cerberus_pkg = _load_pkg("pyeve__cerberus", "cerberus")
    pypika_pkg = _load_pkg("kayak__pypika", "pypika")
    chevron_pkg = _load_pkg("noahmorrison__chevron", "chevron")
    mako_pkg = {
        **_load_pkg("pallets__markupsafe", "src/markupsafe"),
        **_load_pkg("sqlalchemy__mako", "mako"),
    }
    cachetools_pkg = _load_pkg("tkem__cachetools", "src/cachetools")
    cachelib_pkg = _load_pkg("pallets__cachelib", "src/cachelib")
    dotenv_pkg = _load_pkg("theskumar__python-dotenv", "src/dotenv")
    tomli_pkg = {
        **_load_pkg("hukkin__tomli", "src/tomli"),
        **_load_pkg("hukkin__tomli-w", "src/tomli_w"),
    }
    structlog_pkg = _load_pkg("hynek__structlog", "src/structlog")
    slugify_pkg = _load_pkg("un33k__python-slugify", "slugify")
    cfgv_pkg = _load_pkg("asottile__cfgv", ".", single_file="cfgv.py")

    # -----------------------------------------------------------------------
    # 1. bottle_orders_itsdangerous (Bottle + ItsDangerous + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="bottle_orders_itsdangerous",
        framework="bottle",
        oss_repos=["bottlepy__bottle", "pallets__itsdangerous"],
        files={
            **bottle_pkg,
            **itsdangerous_pkg,
            "services/wsgi_driver.py": _WSGI_DISPATCH_HELPER,
            "middleware/auth.py": '''import hashlib
from itsdangerous import BadSignature, URLSafeTimedSerializer

def hash_pw(pw: str) -> str:
    return hashlib.sha256(("order-salt:" + pw).encode("utf-8")).hexdigest()

def issue_token(secret: str, email: str, role: str) -> str:
    return URLSafeTimedSerializer(secret, salt="orders-v1").dumps({"email": email, "role": role})

def verify_token(secret: str, token: str):
    try:
        return URLSafeTimedSerializer(secret, salt="orders-v1").loads(token, max_age=3600)
    except BadSignature:
        return None
''',
            "models/db.py": '''import sqlite3

def create_db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT UNIQUE, pw_hash TEXT, role TEXT)")
    conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY AUTOINCREMENT, user_email TEXT, sku TEXT, qty INTEGER, status TEXT)")
    return conn
''',
            "routes/orders.py": '''import json
import urllib.error
import urllib.request
from bottle import Bottle, request, response
from middleware.auth import hash_pw, issue_token, verify_token
from models.db import create_db

def build_app(secret: str, webhook_url: str, opener):
    app = Bottle()
    db = create_db()

    @app.post("/auth/signup")
    def signup():
        d = json.loads(request.body.read().decode("utf-8"))
        db.execute("INSERT INTO users (email, pw_hash, role) VALUES (?, ?, ?)", (d["email"], hash_pw(d["password"]), "buyer"))
        db.commit()
        response.status = 201
        return json.dumps({"email": d["email"], "created": True})

    @app.post("/auth/login")
    def login():
        d = json.loads(request.body.read().decode("utf-8"))
        row = db.execute("SELECT email, pw_hash, role FROM users WHERE email = ?", (d["email"],)).fetchone()
        if not row or row[1] != hash_pw(d["password"]):
            response.status = 401
            return json.dumps({"error": "invalid_credentials"})
        return json.dumps({"token": issue_token(secret, row[0], row[2])})

    @app.post("/orders")
    def create_order():
        auth = request.headers.get("Authorization", "")
        claims = verify_token(secret, auth[7:]) if auth.startswith("Bearer ") else None
        if not claims:
            response.status = 401
            return json.dumps({"error": "unauthorized"})
        d = json.loads(request.body.read().decode("utf-8"))
        if int(d.get("qty", 0)) <= 0:
            response.status = 422
            return json.dumps({"error": "invalid_qty"})
        cur = db.execute("INSERT INTO orders (user_email, sku, qty, status) VALUES (?, ?, ?, ?)", (claims["email"], d["sku"], int(d["qty"]), "pending"))
        oid = cur.lastrowid
        wh_status = opener(webhook_url, {"order_id": oid, "sku": d["sku"], "qty": int(d["qty"])})
        if wh_status >= 500:
            db.rollback()
            response.status = 503
            return json.dumps({"error": "fulfillment_unavailable", "rolled_back": True})
        db.execute("UPDATE orders SET status = ? WHERE id = ?", ("confirmed", oid))
        db.commit()
        response.status = 201
        return json.dumps({"id": oid, "status": "confirmed"})

    @app.get("/orders")
    def list_orders():
        rows = db.execute("SELECT id, sku, qty, status FROM orders ORDER BY id").fetchall()
        return json.dumps({"orders": [{"id": r[0], "sku": r[1], "qty": r[2], "status": r[3]} for r in rows]})

    @app.route("/orders/<oid:int>/cancel", method="PATCH")
    def cancel_order(oid):
        cur = db.execute("UPDATE orders SET status = ? WHERE id = ? AND status = ?", ("cancelled", oid, "confirmed"))
        db.commit()
        if cur.rowcount == 0:
            response.status = 404
            return json.dumps({"error": "not_found_or_not_confirmed"})
        return json.dumps({"id": oid, "status": "cancelled"})

    return app, db
''',
            "app.py": '''import json
import logging
import os
import urllib.error
import urllib.request
from routes.orders import build_app
from services.wsgi_driver import dispatch_wsgi

def _send_webhook(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)

def run(batch_path: str):
    secret = os.getenv("APP_SECRET", "default-secret")
    wh_url = os.getenv("FULFILL_WEBHOOK_URL", "http://127.0.0.1/fulfill")
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(secret, wh_url, _send_webhook)
    token = None
    responses = []
    for step in reqs:
        hdrs = dict(step.get("headers") or {})
        if step.get("use_token") and token:
            hdrs["Authorization"] = "Bearer " + token
        res = dispatch_wsgi(app, step["method"], step["path"], step.get("body"), hdrs)
        if step["path"] == "/auth/login" and res["status"] == 200:
            token = res["body"]["token"]
        responses.append({"status": res["status"], "body": res["body"]})
    rows = db.execute("SELECT id, sku, qty, status FROM orders ORDER BY id").fetchall()
    logging.info("orders_flow_complete count=%d", len(rows))
    with open("orders_snapshot.json", "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"orders": rows}, sort_keys=True))
    return {"responses": responses, "persisted_orders": len(rows)}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/batch.json"],
        pairs=[
            (
                "happy_vs_forged_token",
                {
                    "label": "happy_checkout",
                    "files": {
                        "requests/batch.json": json.dumps([
                            {"method": "POST", "path": "/auth/signup", "body": {"email": "ada@shop.test", "password": "pw1"}},
                            {"method": "POST", "path": "/auth/login", "body": {"email": "ada@shop.test", "password": "pw1"}},
                            {"method": "POST", "path": "/orders", "body": {"sku": "SKU-A1", "qty": 3}, "use_token": True},
                            {"method": "GET", "path": "/orders"},
                        ])
                    },
                    "env": {"APP_SECRET": "prod-key-1", "FULFILL_WEBHOOK_URL": f"{base_url}/fulfill"},
                    "http_routes": {"/fulfill": (202, {"Content-Type": "application/json"}, b'{"accepted":true}')},
                },
                {
                    "label": "forged_token_401",
                    "files": {
                        "requests/batch.json": json.dumps([
                            {"method": "POST", "path": "/auth/signup", "body": {"email": "ada@shop.test", "password": "pw1"}},
                            {"method": "POST", "path": "/auth/login", "body": {"email": "ada@shop.test", "password": "pw1"}},
                            {"method": "POST", "path": "/orders", "body": {"sku": "SKU-A1", "qty": 3}, "headers": {"Authorization": "Bearer forged.sig.token"}},
                            {"method": "GET", "path": "/orders"},
                        ])
                    },
                    "env": {"APP_SECRET": "prod-key-1", "FULFILL_WEBHOOK_URL": f"{base_url}/fulfill"},
                    "http_routes": {"/fulfill": (202, {"Content-Type": "application/json"}, b'{"accepted":true}')},
                },
            ),
            (
                "cancel_vs_webhook_rollback",
                {
                    "label": "cancel_after_create",
                    "files": {
                        "requests/batch.json": json.dumps([
                            {"method": "POST", "path": "/auth/signup", "body": {"email": "bob@shop.test", "password": "pw2"}},
                            {"method": "POST", "path": "/auth/login", "body": {"email": "bob@shop.test", "password": "pw2"}},
                            {"method": "POST", "path": "/orders", "body": {"sku": "SKU-B2", "qty": 2}, "use_token": True},
                            {"method": "PATCH", "path": "/orders/1/cancel"},
                            {"method": "GET", "path": "/orders"},
                        ])
                    },
                    "env": {"APP_SECRET": "prod-key-2", "FULFILL_WEBHOOK_URL": f"{base_url}/fulfill"},
                    "http_routes": {"/fulfill": (202, {"Content-Type": "application/json"}, b'{"accepted":true}')},
                },
                {
                    "label": "webhook_503_rollback",
                    "files": {
                        "requests/batch.json": json.dumps([
                            {"method": "POST", "path": "/auth/signup", "body": {"email": "bob@shop.test", "password": "pw2"}},
                            {"method": "POST", "path": "/auth/login", "body": {"email": "bob@shop.test", "password": "pw2"}},
                            {"method": "POST", "path": "/orders", "body": {"sku": "SKU-B2", "qty": 2}, "use_token": True},
                            {"method": "PATCH", "path": "/orders/1/cancel"},
                            {"method": "GET", "path": "/orders"},
                        ])
                    },
                    "env": {"APP_SECRET": "prod-key-2", "FULFILL_WEBHOOK_URL": f"{base_url}/fulfill"},
                    "http_routes": {"/fulfill": (503, {"Content-Type": "application/json"}, b'{"error":"down"}')},
                },
            ),
        ],
        features=["bottle", "itsdangerous", "sqlite3", "http-io", "fs-io", "env-io"],
    )

    # -----------------------------------------------------------------------
    # 2. starlette_tickets_jwt (Starlette ASGI + PyJWT + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="starlette_tickets_jwt",
        framework="starlette",
        oss_repos=["encode__starlette", "agronholm__anyio", "jpadilla__pyjwt"],
        files={
            **starlette_pkg,
            **pyjwt_pkg,
            "services/asgi_driver.py": _ASGI_DISPATCH_HELPER,
            "middleware/jwt_auth.py": '''import jwt

def issue_jwt(secret: str, user: str, role: str) -> str:
    return jwt.encode({"sub": user, "role": role, "exp": 1799999999}, secret, algorithm="HS256")

def verify_jwt(secret: str, token: str):
    try:
        return jwt.decode(token, secret, algorithms=["HS256"], options={"verify_exp": False})
    except jwt.InvalidTokenError:
        return None
''',
            "models/tickets_db.py": '''import sqlite3

def create_tickets_db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE tickets (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, priority TEXT, assignee TEXT, status TEXT)")
    conn.execute("CREATE TABLE comments (id INTEGER PRIMARY KEY AUTOINCREMENT, ticket_id INTEGER, author TEXT, body TEXT)")
    return conn
''',
            "routes/tickets.py": '''import json
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from middleware.jwt_auth import issue_jwt, verify_jwt
from models.tickets_db import create_tickets_db

def build_app(secret: str, pager_url: str, opener):
    db = create_tickets_db()

    async def login(request):
        d = await request.json()
        if d.get("password") != "triage-pass":
            return JSONResponse({"error": "bad_credentials"}, status_code=401)
        return JSONResponse({"token": issue_jwt(secret, d["user"], d.get("role", "agent"))})

    def _auth(request):
        raw = request.headers.get("authorization", "")
        return verify_jwt(secret, raw[7:]) if raw.startswith("Bearer ") else None

    async def create_ticket(request):
        claims = _auth(request)
        if not claims:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        d = await request.json()
        if d.get("priority") not in ("low", "medium", "high", "crit"):
            return JSONResponse({"error": "invalid_priority"}, status_code=422)
        cur = db.execute("INSERT INTO tickets (title, priority, assignee, status) VALUES (?, ?, ?, ?)", (d["title"], d["priority"], "unassigned", "open"))
        tid = cur.lastrowid
        db.commit()
        paged = None
        if d["priority"] == "crit":
            paged = opener(pager_url, {"ticket_id": tid, "title": d["title"]})
        return JSONResponse({"id": tid, "status": "open", "paged": paged}, status_code=201)

    async def assign_ticket(request):
        claims = _auth(request)
        if not claims:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        tid = int(request.path_params["tid"])
        d = await request.json()
        cur = db.execute("UPDATE tickets SET assignee = ?, status = ? WHERE id = ?", (d["assignee"], "in_progress", tid))
        db.commit()
        if cur.rowcount == 0:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return JSONResponse({"id": tid, "assignee": d["assignee"], "status": "in_progress"})

    async def add_comment(request):
        claims = _auth(request)
        if not claims:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        tid = int(request.path_params["tid"])
        d = await request.json()
        db.execute("INSERT INTO comments (ticket_id, author, body) VALUES (?, ?, ?)", (tid, claims["sub"], d["body"]))
        db.commit()
        return JSONResponse({"ticket_id": tid, "author": claims["sub"]}, status_code=201)

    async def get_ticket(request):
        tid = int(request.path_params["tid"])
        row = db.execute("SELECT id, title, priority, assignee, status FROM tickets WHERE id = ?", (tid,)).fetchone()
        if not row:
            return JSONResponse({"error": "not_found"}, status_code=404)
        cmts = db.execute("SELECT author, body FROM comments WHERE ticket_id = ? ORDER BY id", (tid,)).fetchall()
        return JSONResponse({"id": row[0], "title": row[1], "priority": row[2], "assignee": row[3], "status": row[4], "comments": [{"author": c[0], "body": c[1]} for c in cmts]})

    app = Starlette(routes=[
        Route("/auth/login", login, methods=["POST"]),
        Route("/tickets", create_ticket, methods=["POST"]),
        Route("/tickets/{tid:int}/assign", assign_ticket, methods=["PATCH"]),
        Route("/tickets/{tid:int}/comments", add_comment, methods=["POST"]),
        Route("/tickets/{tid:int}", get_ticket, methods=["GET"]),
    ])
    return app, db
''',
            "app.py": '''import json
import os
import urllib.error
import urllib.request
from routes.tickets import build_app
from services.asgi_driver import dispatch_asgi

def _notify_pager(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)

async def run(batch_path: str):
    secret = os.getenv("JWT_HMAC_KEY", "jwt-secret-key-at-least-32-bytes-long")
    pager_url = os.getenv("PAGER_URL", "http://127.0.0.1/pager")
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(secret, pager_url, _notify_pager)
    token = None
    out = []
    for step in reqs:
        hdrs = dict(step.get("headers") or {})
        if step.get("use_token") and token:
            hdrs["Authorization"] = "Bearer " + token
        res = await dispatch_asgi(app, step["method"], step["path"], step.get("body"), hdrs)
        if step["path"] == "/auth/login" and res["status"] == 200:
            token = res["body"]["token"]
        out.append({"status": res["status"], "body": res["body"]})
    rows = db.execute("SELECT id, status FROM tickets ORDER BY id").fetchall()
    with open("triage_summary.json", "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"tickets": rows}, sort_keys=True))
    return {"responses": out, "ticket_count": len(rows)}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/tickets.json"],
        pairs=[
            (
                "happy_vs_bad_jwt",
                {
                    "label": "happy_triage",
                    "files": {
                        "requests/tickets.json": json.dumps([
                            {"method": "POST", "path": "/auth/login", "body": {"user": "alice", "password": "triage-pass"}},
                            {"method": "POST", "path": "/tickets", "body": {"title": "API 500", "priority": "crit"}, "use_token": True},
                            {"method": "PATCH", "path": "/tickets/1/assign", "body": {"assignee": "bob"}, "use_token": True},
                            {"method": "POST", "path": "/tickets/1/comments", "body": {"body": "investigating"}, "use_token": True},
                            {"method": "GET", "path": "/tickets/1"},
                        ])
                    },
                    "env": {"JWT_HMAC_KEY": "starlette-jwt-key-1234567890abcdef", "PAGER_URL": f"{base_url}/pager"},
                    "http_routes": {"/pager": (202, {"Content-Type": "application/json"}, b'{"paged":true}')},
                },
                {
                    "label": "bad_jwt_401",
                    "files": {
                        "requests/tickets.json": json.dumps([
                            {"method": "POST", "path": "/auth/login", "body": {"user": "alice", "password": "triage-pass"}},
                            {"method": "POST", "path": "/tickets", "body": {"title": "API 500", "priority": "crit"}, "headers": {"Authorization": "Bearer invalid.jwt.token"}},
                            {"method": "PATCH", "path": "/tickets/1/assign", "body": {"assignee": "bob"}, "use_token": True},
                            {"method": "POST", "path": "/tickets/1/comments", "body": {"body": "investigating"}, "use_token": True},
                            {"method": "GET", "path": "/tickets/1"},
                        ])
                    },
                    "env": {"JWT_HMAC_KEY": "starlette-jwt-key-1234567890abcdef", "PAGER_URL": f"{base_url}/pager"},
                    "http_routes": {"/pager": (202, {"Content-Type": "application/json"}, b'{"paged":true}')},
                },
            ),
            (
                "pager_ok_vs_502",
                {
                    "label": "pager_202_ok",
                    "files": {
                        "requests/tickets.json": json.dumps([
                            {"method": "POST", "path": "/auth/login", "body": {"user": "sre", "password": "triage-pass"}},
                            {"method": "POST", "path": "/tickets", "body": {"title": "DB deadlock", "priority": "crit"}, "use_token": True},
                            {"method": "POST", "path": "/tickets/1/comments", "body": {"body": "restarted"}, "use_token": True},
                            {"method": "GET", "path": "/tickets/1"},
                        ])
                    },
                    "env": {"JWT_HMAC_KEY": "starlette-jwt-key-1234567890abcdef", "PAGER_URL": f"{base_url}/pager"},
                    "http_routes": {"/pager": (202, {"Content-Type": "application/json"}, b'{"paged":true}')},
                },
                {
                    "label": "pager_502_degraded",
                    "files": {
                        "requests/tickets.json": json.dumps([
                            {"method": "POST", "path": "/auth/login", "body": {"user": "sre", "password": "triage-pass"}},
                            {"method": "POST", "path": "/tickets", "body": {"title": "DB deadlock", "priority": "crit"}, "use_token": True},
                            {"method": "POST", "path": "/tickets/1/comments", "body": {"body": "restarted"}, "use_token": True},
                            {"method": "GET", "path": "/tickets/1"},
                        ])
                    },
                    "env": {"JWT_HMAC_KEY": "starlette-jwt-key-1234567890abcdef", "PAGER_URL": f"{base_url}/pager"},
                    "http_routes": {"/pager": (502, {"Content-Type": "application/json"}, b'{"error":"bad_gateway"}')},
                },
            ),
        ],
        features=["starlette", "asgi", "pyjwt", "sqlite3", "http-io", "fs-io", "env-io"],
    )

    # -----------------------------------------------------------------------
    # 3. starlette_payments_pybreaker (Starlette ASGI + PyBreaker + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="starlette_payments_pybreaker",
        framework="starlette",
        oss_repos=["encode__starlette", "agronholm__anyio", "danielfm__pybreaker"],
        files={
            **starlette_pkg,
            **pybreaker_pkg,
            "services/asgi_driver.py": _ASGI_DISPATCH_HELPER,
            "models/ledger.py": '''import sqlite3

def create_ledger():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE charges (id INTEGER PRIMARY KEY AUTOINCREMENT, idem_key TEXT UNIQUE, amount_cents INTEGER, status TEXT)")
    return conn
''',
            "services/gateway.py": '''import pybreaker

class GatewayError(RuntimeError):
    pass

def make_breaker(fail_max: int = 2):
    return pybreaker.CircuitBreaker(fail_max=fail_max, reset_timeout=60)
''',
            "routes/charges.py": '''import pybreaker
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from models.ledger import create_ledger
from services.gateway import GatewayError, make_breaker

def build_app(gateway_url: str, opener):
    db = create_ledger()
    breaker = make_breaker(fail_max=2)

    async def create_charge(request):
        idem = request.headers.get("idempotency-key")
        if not idem:
            return JSONResponse({"error": "missing_idempotency_key"}, status_code=400)
        existing = db.execute("SELECT id, status FROM charges WHERE idem_key = ?", (idem,)).fetchone()
        if existing:
            return JSONResponse({"error": "duplicate_idempotency_key", "existing_id": existing[0]}, status_code=409)
        d = await request.json()
        amt = int(d["amount_cents"])
        def _call():
            st = opener(gateway_url, {"idem_key": idem, "amount_cents": amt})
            if st >= 500:
                raise GatewayError(f"upstream_{st}")
            return st
        try:
            breaker.call(_call)
        except pybreaker.CircuitBreakerError:
            return JSONResponse({"error": "circuit_open", "state": breaker.current_state}, status_code=503)
        except GatewayError:
            return JSONResponse({"error": "gateway_failed", "state": breaker.current_state}, status_code=502)
        cur = db.execute("INSERT INTO charges (idem_key, amount_cents, status) VALUES (?, ?, ?)", (idem, amt, "captured"))
        db.commit()
        return JSONResponse({"id": cur.lastrowid, "status": "captured", "breaker": breaker.current_state}, status_code=201)

    async def list_charges(request):
        rows = db.execute("SELECT id, idem_key, amount_cents, status FROM charges ORDER BY id").fetchall()
        return JSONResponse({"charges": [{"id": r[0], "idem_key": r[1], "amount_cents": r[2], "status": r[3]} for r in rows]})

    async def refund_charge(request):
        cid = int(request.path_params["cid"])
        cur = db.execute("UPDATE charges SET status = ? WHERE id = ? AND status = ?", ("refunded", cid, "captured"))
        db.commit()
        if cur.rowcount == 0:
            return JSONResponse({"error": "charge_not_found"}, status_code=404)
        return JSONResponse({"id": cid, "status": "refunded"})

    app = Starlette(routes=[
        Route("/charges", create_charge, methods=["POST"]),
        Route("/charges", list_charges, methods=["GET"]),
        Route("/charges/{cid:int}/refund", refund_charge, methods=["POST"]),
    ])
    return app, db, breaker
''',
            "app.py": '''import json
import os
import urllib.error
import urllib.request
from routes.charges import build_app
from services.asgi_driver import dispatch_asgi

def _post_gateway(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)

async def run(batch_path: str):
    gw_url = os.getenv("GATEWAY_URL", "http://127.0.0.1/charge")
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db, breaker = build_app(gw_url, _post_gateway)
    resps = [await dispatch_asgi(app, s["method"], s["path"], s.get("body"), s.get("headers")) for s in reqs]
    summary = [{"status": r["status"], "body": r["body"]} for r in resps]
    with open("ledger_out.json", "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"breaker": breaker.current_state, "count": len(resps)}, sort_keys=True))
    return {"responses": summary, "breaker_state": breaker.current_state}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/charges.json"],
        pairs=[
            (
                "refund_vs_duplicate_idem",
                {
                    "label": "charge_and_refund",
                    "files": {
                        "requests/charges.json": json.dumps([
                            {"method": "POST", "path": "/charges", "body": {"amount_cents": 2500}, "headers": {"Idempotency-Key": "k-1"}},
                            {"method": "POST", "path": "/charges", "body": {"amount_cents": 1200}, "headers": {"Idempotency-Key": "k-2"}},
                            {"method": "POST", "path": "/charges/1/refund"},
                            {"method": "GET", "path": "/charges"},
                        ])
                    },
                    "env": {"GATEWAY_URL": f"{base_url}/charge"},
                    "http_routes": {"/charge": (200, {"Content-Type": "application/json"}, b'{"ok":true}')},
                },
                {
                    "label": "duplicate_idempotency_409",
                    "files": {
                        "requests/charges.json": json.dumps([
                            {"method": "POST", "path": "/charges", "body": {"amount_cents": 2500}, "headers": {"Idempotency-Key": "k-1"}},
                            {"method": "POST", "path": "/charges", "body": {"amount_cents": 2500}, "headers": {"Idempotency-Key": "k-1"}},
                            {"method": "POST", "path": "/charges/1/refund"},
                            {"method": "GET", "path": "/charges"},
                        ])
                    },
                    "env": {"GATEWAY_URL": f"{base_url}/charge"},
                    "http_routes": {"/charge": (200, {"Content-Type": "application/json"}, b'{"ok":true}')},
                },
            ),
            (
                "breaker_open_vs_recovery",
                {
                    "label": "gateway_503_opens_breaker",
                    "files": {
                        "requests/charges.json": json.dumps([
                            {"method": "POST", "path": "/charges", "body": {"amount_cents": 500}, "headers": {"Idempotency-Key": "b-1"}},
                            {"method": "POST", "path": "/charges", "body": {"amount_cents": 500}, "headers": {"Idempotency-Key": "b-2"}},
                            {"method": "POST", "path": "/charges", "body": {"amount_cents": 500}, "headers": {"Idempotency-Key": "b-3"}},
                            {"method": "GET", "path": "/charges"},
                        ])
                    },
                    "env": {"GATEWAY_URL": f"{base_url}/charge"},
                    "http_routes": {"/charge": (503, {"Content-Type": "application/json"}, b'{"err":"down"}')},
                },
                {
                    "label": "gateway_recovers_on_second",
                    "files": {
                        "requests/charges.json": json.dumps([
                            {"method": "POST", "path": "/charges", "body": {"amount_cents": 500}, "headers": {"Idempotency-Key": "b-1"}},
                            {"method": "POST", "path": "/charges", "body": {"amount_cents": 500}, "headers": {"Idempotency-Key": "b-2"}},
                            {"method": "POST", "path": "/charges", "body": {"amount_cents": 500}, "headers": {"Idempotency-Key": "b-3"}},
                            {"method": "GET", "path": "/charges"},
                        ])
                    },
                    "env": {"GATEWAY_URL": f"{base_url}/charge"},
                    "http_routes": {
                        "/charge": [
                            (503, {"Content-Type": "application/json"}, b'{"err":"blip"}'),
                            (200, {"Content-Type": "application/json"}, b'{"ok":true}'),
                            (200, {"Content-Type": "application/json"}, b'{"ok":true}'),
                        ]
                    },
                },
            ),
        ],
        features=["starlette", "asgi", "pybreaker", "sqlite3", "http-io", "fs-io", "env-io"],
    )

    # -----------------------------------------------------------------------
    # 4. bottle_vault_pyotp (Bottle + PyOTP + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="bottle_vault_pyotp",
        framework="bottle",
        oss_repos=["bottlepy__bottle", "pyauth__pyotp"],
        files={
            **bottle_pkg,
            **pyotp_pkg,
            "services/wsgi_driver.py": _WSGI_DISPATCH_HELPER,
            "middleware/otp.py": '''import pyotp

def verify_otp(secret_b32: str, code: str, ts: int) -> bool:
    return bool(pyotp.TOTP(secret_b32).verify(code, for_time=ts, valid_window=0))
''',
            "routes/vault.py": '''import json
import sqlite3
from bottle import Bottle, request, response
from middleware.otp import verify_otp

def build_app(totp_secret: str, fixed_ts: int):
    app = Bottle()
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE secrets (k TEXT PRIMARY KEY, val TEXT)")
    db.execute("CREATE TABLE audit (id INTEGER PRIMARY KEY AUTOINCREMENT, op TEXT, k TEXT, allowed INTEGER)")

    def _check_otp():
        code = request.headers.get("X-OTP-Code", "")
        ok = verify_otp(totp_secret, code, fixed_ts)
        return ok

    @app.post("/vault/secrets")
    def put_secret():
        d = json.loads(request.body.read().decode("utf-8"))
        if not _check_otp():
            db.execute("INSERT INTO audit (op, k, allowed) VALUES (?, ?, ?)", ("write", d["key"], 0))
            db.commit()
            response.status = 403
            return json.dumps({"error": "invalid_otp"})
        db.execute("INSERT OR REPLACE INTO secrets (k, val) VALUES (?, ?)", (d["key"], d["value"]))
        db.execute("INSERT INTO audit (op, k, allowed) VALUES (?, ?, ?)", ("write", d["key"], 1))
        db.commit()
        response.status = 201
        return json.dumps({"stored": d["key"]})

    @app.get("/vault/secrets/<key>")
    def get_secret(key):
        if not _check_otp():
            db.execute("INSERT INTO audit (op, k, allowed) VALUES (?, ?, ?)", ("read", key, 0))
            db.commit()
            response.status = 403
            return json.dumps({"error": "invalid_otp"})
        row = db.execute("SELECT val FROM secrets WHERE k = ?", (key,)).fetchone()
        if not row:
            response.status = 404
            return json.dumps({"error": "not_found"})
        db.execute("INSERT INTO audit (op, k, allowed) VALUES (?, ?, ?)", ("read", key, 1))
        db.commit()
        return json.dumps({"key": key, "value": row[0]})

    @app.delete("/vault/secrets/<key>")
    def del_secret(key):
        cur = db.execute("DELETE FROM secrets WHERE k = ?", (key,))
        db.execute("INSERT INTO audit (op, k, allowed) VALUES (?, ?, ?)", ("delete", key, 1 if cur.rowcount else 0))
        db.commit()
        if cur.rowcount == 0:
            response.status = 404
            return json.dumps({"error": "not_found"})
        return json.dumps({"deleted": key})

    @app.get("/vault/audit")
    def list_audit():
        rows = db.execute("SELECT op, k, allowed FROM audit ORDER BY id").fetchall()
        return json.dumps({"audit": [{"op": r[0], "key": r[1], "allowed": bool(r[2])} for r in rows]})

    return app, db
''',
            "app.py": '''import json
import os
import time
from routes.vault import build_app
from services.wsgi_driver import dispatch_wsgi

def run(batch_path: str):
    totp_secret = os.getenv("TOTP_SECRET", "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")
    fixed_ts = int(time.time())
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(totp_secret, fixed_ts)
    resps = [{"status": r["status"], "body": r["body"]} for r in (dispatch_wsgi(app, s["method"], s["path"], s.get("body"), s.get("headers")) for s in reqs)]
    audit_rows = db.execute("SELECT op, k, allowed FROM audit ORDER BY id").fetchall()
    with open("vault_audit.json", "w", encoding="utf-8") as fh:
        fh.write(json.dumps(audit_rows))
    return {"responses": resps, "audit_count": len(audit_rows)}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/vault.json"],
        pairs=[
            (
                "valid_vs_bad_otp",
                {
                    "label": "valid_totp_access",
                    "files": {
                        "requests/vault.json": json.dumps([
                            {"method": "POST", "path": "/vault/secrets", "body": {"key": "db_pw", "value": "s3cr3t"}, "headers": {"X-OTP-Code": "013015"}},
                            {"method": "GET", "path": "/vault/secrets/db_pw", "headers": {"X-OTP-Code": "013015"}},
                            {"method": "DELETE", "path": "/vault/secrets/db_pw"},
                            {"method": "GET", "path": "/vault/audit"},
                        ])
                    },
                    "env": {"TOTP_SECRET": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"},
                },
                {
                    "label": "invalid_totp_403",
                    "files": {
                        "requests/vault.json": json.dumps([
                            {"method": "POST", "path": "/vault/secrets", "body": {"key": "db_pw", "value": "s3cr3t"}, "headers": {"X-OTP-Code": "000000"}},
                            {"method": "GET", "path": "/vault/secrets/db_pw", "headers": {"X-OTP-Code": "000000"}},
                            {"method": "DELETE", "path": "/vault/secrets/db_pw"},
                            {"method": "GET", "path": "/vault/audit"},
                        ])
                    },
                    "env": {"TOTP_SECRET": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"},
                },
            ),
            (
                "rotate_vs_missing",
                {
                    "label": "rotate_and_read",
                    "files": {
                        "requests/vault.json": json.dumps([
                            {"method": "POST", "path": "/vault/secrets", "body": {"key": "api_key", "value": "v1"}, "headers": {"X-OTP-Code": "013015"}},
                            {"method": "POST", "path": "/vault/secrets", "body": {"key": "api_key", "value": "v2"}, "headers": {"X-OTP-Code": "013015"}},
                            {"method": "GET", "path": "/vault/secrets/api_key", "headers": {"X-OTP-Code": "013015"}},
                            {"method": "GET", "path": "/vault/audit"},
                        ])
                    },
                    "env": {"TOTP_SECRET": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"},
                },
                {
                    "label": "missing_secret_404",
                    "files": {
                        "requests/vault.json": json.dumps([
                            {"method": "POST", "path": "/vault/secrets", "body": {"key": "api_key", "value": "v1"}, "headers": {"X-OTP-Code": "013015"}},
                            {"method": "DELETE", "path": "/vault/secrets/api_key"},
                            {"method": "GET", "path": "/vault/secrets/api_key", "headers": {"X-OTP-Code": "013015"}},
                            {"method": "GET", "path": "/vault/audit"},
                        ])
                    },
                    "env": {"TOTP_SECRET": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"},
                },
            ),
        ],
        features=["bottle", "pyotp", "sqlite3", "fs-io", "env-io", "time-io"],
    )

    # -----------------------------------------------------------------------
    # 5. starlette_flags_voluptuous (Starlette + Voluptuous + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="starlette_flags_voluptuous",
        framework="starlette",
        oss_repos=["encode__starlette", "agronholm__anyio", "alecthomas__voluptuous"],
        files={
            **starlette_pkg,
            **voluptuous_pkg,
            "services/asgi_driver.py": _ASGI_DISPATCH_HELPER,
            "schemas/flag_schema.py": '''from voluptuous import All, In, Invalid, Length, Range, Required, Schema

FLAG_SCHEMA = Schema({
    Required("key"): All(str, Length(min=2, max=40)),
    Required("rollout_pct"): All(int, Range(min=0, max=100)),
    Required("env_tier"): In(["dev", "staging", "prod"]),
    Required("enabled"): bool,
})

def validate_flag(payload: dict):
    return FLAG_SCHEMA(payload)
''',
            "routes/flags.py": '''import json
import sqlite3
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from voluptuous import Invalid
from schemas.flag_schema import validate_flag

def build_app(active_tier: str):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE flags (k TEXT PRIMARY KEY, rollout_pct INTEGER, env_tier TEXT, enabled INTEGER)")

    async def upsert_flag(request):
        raw = await request.json()
        try:
            clean = validate_flag(raw)
        except Invalid as exc:
            return JSONResponse({"error": "validation_error", "msg": str(exc)}, status_code=422)
        db.execute("INSERT OR REPLACE INTO flags (k, rollout_pct, env_tier, enabled) VALUES (?, ?, ?, ?)", (clean["key"], clean["rollout_pct"], clean["env_tier"], int(clean["enabled"])))
        db.commit()
        return JSONResponse({"key": clean["key"], "saved": True}, status_code=201)

    async def evaluate(request):
        d = await request.json()
        row = db.execute("SELECT rollout_pct, env_tier, enabled FROM flags WHERE k = ?", (d["key"],)).fetchone()
        if not row:
            return JSONResponse({"error": "flag_not_found"}, status_code=404)
        pct, tier, enabled = row
        bucket = int(d.get("bucket", 0))
        active = bool(enabled) and (tier == active_tier) and (bucket < pct)
        return JSONResponse({"key": d["key"], "active": active, "tier": active_tier})

    async def delete_flag(request):
        k = request.path_params["key"]
        cur = db.execute("DELETE FROM flags WHERE k = ?", (k,))
        db.commit()
        if cur.rowcount == 0:
            return JSONResponse({"error": "flag_not_found"}, status_code=404)
        return JSONResponse({"deleted": k})

    async def list_flags(request):
        rows = db.execute("SELECT k, rollout_pct, env_tier, enabled FROM flags ORDER BY k").fetchall()
        return JSONResponse({"flags": [{"key": r[0], "pct": r[1], "tier": r[2], "enabled": bool(r[3])} for r in rows]})

    app = Starlette(routes=[
        Route("/flags", upsert_flag, methods=["POST"]),
        Route("/flags", list_flags, methods=["GET"]),
        Route("/evaluate", evaluate, methods=["POST"]),
        Route("/flags/{key}", delete_flag, methods=["DELETE"]),
    ])
    return app, db
''',
            "app.py": '''import json
import os
from routes.flags import build_app
from services.asgi_driver import dispatch_asgi

async def run(batch_path: str):
    tier = os.getenv("DEPLOY_TIER", "prod")
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(tier)
    out = [{"status": r["status"], "body": r["body"]} for r in [await dispatch_asgi(app, s["method"], s["path"], s.get("body")) for s in reqs]]
    rows = db.execute("SELECT k, enabled FROM flags ORDER BY k").fetchall()
    with open("flags_state.json", "w", encoding="utf-8") as fh:
        fh.write(json.dumps(rows))
    return {"responses": out, "flag_count": len(rows)}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/flags.json"],
        pairs=[
            (
                "valid_vs_invalid_schema",
                {
                    "label": "valid_rollout_prod",
                    "files": {
                        "requests/flags.json": json.dumps([
                            {"method": "POST", "path": "/flags", "body": {"key": "new_checkout", "rollout_pct": 50, "env_tier": "prod", "enabled": True}},
                            {"method": "POST", "path": "/evaluate", "body": {"key": "new_checkout", "bucket": 25}},
                            {"method": "POST", "path": "/evaluate", "body": {"key": "new_checkout", "bucket": 80}},
                            {"method": "GET", "path": "/flags"},
                        ])
                    },
                    "env": {"DEPLOY_TIER": "prod"},
                },
                {
                    "label": "invalid_schema_422",
                    "files": {
                        "requests/flags.json": json.dumps([
                            {"method": "POST", "path": "/flags", "body": {"key": "new_checkout", "rollout_pct": 150, "env_tier": "prod", "enabled": True}},
                            {"method": "POST", "path": "/evaluate", "body": {"key": "new_checkout", "bucket": 25}},
                            {"method": "POST", "path": "/evaluate", "body": {"key": "new_checkout", "bucket": 80}},
                            {"method": "GET", "path": "/flags"},
                        ])
                    },
                    "env": {"DEPLOY_TIER": "prod"},
                },
            ),
            (
                "tier_match_vs_mismatch",
                {
                    "label": "staging_tier_matches",
                    "files": {
                        "requests/flags.json": json.dumps([
                            {"method": "POST", "path": "/flags", "body": {"key": "dark_ui", "rollout_pct": 100, "env_tier": "staging", "enabled": True}},
                            {"method": "POST", "path": "/evaluate", "body": {"key": "dark_ui", "bucket": 10}},
                            {"method": "DELETE", "path": "/flags/dark_ui"},
                            {"method": "GET", "path": "/flags"},
                        ])
                    },
                    "env": {"DEPLOY_TIER": "staging"},
                },
                {
                    "label": "prod_tier_mismatch",
                    "files": {
                        "requests/flags.json": json.dumps([
                            {"method": "POST", "path": "/flags", "body": {"key": "dark_ui", "rollout_pct": 100, "env_tier": "staging", "enabled": True}},
                            {"method": "POST", "path": "/evaluate", "body": {"key": "dark_ui", "bucket": 10}},
                            {"method": "DELETE", "path": "/flags/dark_ui"},
                            {"method": "GET", "path": "/flags"},
                        ])
                    },
                    "env": {"DEPLOY_TIER": "prod"},
                },
            ),
        ],
        features=["starlette", "asgi", "voluptuous", "sqlite3", "fs-io", "env-io"],
    )

    # -----------------------------------------------------------------------
    # 6. routes_invoices_chevron (Routes + Chevron + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="routes_invoices_chevron",
        framework="routes",
        oss_repos=["bbangert__routes", "benjaminp__six", "noahmorrison__chevron"],
        files={
            **routes_pkg,
            **chevron_pkg,
            "services/wsgi_driver.py": _WSGI_DISPATCH_HELPER,
            "services/renderer.py": '''import chevron

def render_invoice(tpl_text: str, invoice: dict) -> str:
    return chevron.render(tpl_text, invoice)
''',
            "routes/invoices.py": '''import io
import json
import sqlite3
from routes import Mapper
from services.renderer import render_invoice

def build_app(tpl_path: str, mailer_url: str, opener):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE invoices (id INTEGER PRIMARY KEY AUTOINCREMENT, customer TEXT, total_cents INTEGER, finalized INTEGER)")
    db.execute("CREATE TABLE line_items (id INTEGER PRIMARY KEY AUTOINCREMENT, invoice_id INTEGER, desc TEXT, cents INTEGER)")
    mapper = Mapper()
    mapper.connect("create_inv", "/invoices", controller="create_inv", conditions=dict(method=["POST"]))
    mapper.connect("add_item", "/invoices/{iid}/items", controller="add_item", conditions=dict(method=["POST"]))
    mapper.connect("finalize", "/invoices/{iid}/finalize", controller="finalize", conditions=dict(method=["POST"]))
    mapper.connect("get_inv", "/invoices/{iid}", controller="get_inv", conditions=dict(method=["GET"]))

    def app(environ, start_response):
        m = mapper.match(environ["PATH_INFO"], environ)
        if not m:
            start_response("404 Not Found", [("Content-Type", "application/json")])
            return [b'{"error":"not_found"}']
        ctrl = m["controller"]
        raw = environ["wsgi.input"].read(int(environ.get("CONTENT_LENGTH") or 0))
        body = json.loads(raw.decode("utf-8")) if raw else {}
        if ctrl == "create_inv":
            cur = db.execute("INSERT INTO invoices (customer, total_cents, finalized) VALUES (?, 0, 0)", (body["customer"],))
            db.commit()
            start_response("201 Created", [("Content-Type", "application/json")])
            return [json.dumps({"id": cur.lastrowid, "customer": body["customer"]}).encode()]
        if ctrl == "add_item":
            iid = int(m["iid"])
            inv = db.execute("SELECT finalized FROM invoices WHERE id = ?", (iid,)).fetchone()
            if not inv:
                start_response("404 Not Found", [("Content-Type", "application/json")])
                return [b'{"error":"invoice_not_found"}']
            if inv[0]:
                start_response("409 Conflict", [("Content-Type", "application/json")])
                return [b'{"error":"already_finalized"}']
            db.execute("INSERT INTO line_items (invoice_id, desc, cents) VALUES (?, ?, ?)", (iid, body["desc"], int(body["cents"])))
            db.execute("UPDATE invoices SET total_cents = total_cents + ? WHERE id = ?", (int(body["cents"]), iid))
            db.commit()
            start_response("201 Created", [("Content-Type", "application/json")])
            return [json.dumps({"invoice_id": iid, "added": body["desc"]}).encode()]
        if ctrl == "finalize":
            iid = int(m["iid"])
            inv = db.execute("SELECT customer, total_cents, finalized FROM invoices WHERE id = ?", (iid,)).fetchone()
            if not inv:
                start_response("404 Not Found", [("Content-Type", "application/json")])
                return [b'{"error":"invoice_not_found"}']
            if inv[2]:
                start_response("409 Conflict", [("Content-Type", "application/json")])
                return [b'{"error":"already_finalized"}']
            try:
                with open(tpl_path, "r", encoding="utf-8") as fh:
                    tpl_src = fh.read()
            except FileNotFoundError:
                start_response("500 Internal Server Error", [("Content-Type", "application/json")])
                return [b'{"error":"missing_template"}']
            items = [{"desc": r[0], "cents": r[1]} for r in db.execute("SELECT desc, cents FROM line_items WHERE invoice_id = ? ORDER BY id", (iid,)).fetchall()]
            rendered = render_invoice(tpl_src, {"id": iid, "customer": inv[0], "total_cents": inv[1], "items": items})
            wh_st = opener(mailer_url, {"invoice_id": iid, "html": rendered})
            db.execute("UPDATE invoices SET finalized = 1 WHERE id = ?", (iid,))
            db.commit()
            with open(f"out_invoice_{iid}.html", "w", encoding="utf-8") as fh:
                fh.write(rendered)
            start_response("200 OK", [("Content-Type", "application/json")])
            return [json.dumps({"id": iid, "finalized": True, "mailer_status": wh_st}).encode()]
        iid = int(m["iid"])
        inv = db.execute("SELECT id, customer, total_cents, finalized FROM invoices WHERE id = ?", (iid,)).fetchone()
        start_response("200 OK", [("Content-Type", "application/json")])
        return [json.dumps({"id": inv[0], "customer": inv[1], "total_cents": inv[2], "finalized": bool(inv[3])}).encode()]

    return app, db
''',
            "app.py": '''import json
import os
import urllib.error
import urllib.request
from routes.invoices import build_app
from services.wsgi_driver import dispatch_wsgi

def _send_mail(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)

def run(batch_path: str):
    tpl_path = os.getenv("INVOICE_TPL", "templates/invoice.mustache")
    mailer_url = os.getenv("MAILER_URL", "http://127.0.0.1/mail")
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(tpl_path, mailer_url, _send_mail)
    resps = [{"status": r["status"], "body": r["body"]} for r in (dispatch_wsgi(app, s["method"], s["path"], s.get("body")) for s in reqs)]
    return {"responses": resps}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/invoices.json"],
        pairs=[
            (
                "render_vs_missing_tpl",
                {
                    "label": "finalize_and_send",
                    "files": {
                        "templates/invoice.mustache": "<h1>Invoice #{{id}} for {{customer}}</h1><ul>{{#items}}<li>{{desc}}: {{cents}}</li>{{/items}}</ul><p>Total: {{total_cents}}</p>",
                        "requests/invoices.json": json.dumps([
                            {"method": "POST", "path": "/invoices", "body": {"customer": "Acme Co"}},
                            {"method": "POST", "path": "/invoices/1/items", "body": {"desc": "API Plan", "cents": 4900}},
                            {"method": "POST", "path": "/invoices/1/items", "body": {"desc": "Support", "cents": 1500}},
                            {"method": "POST", "path": "/invoices/1/finalize"},
                            {"method": "GET", "path": "/invoices/1"},
                        ]),
                    },
                    "env": {"INVOICE_TPL": "templates/invoice.mustache", "MAILER_URL": f"{base_url}/mail"},
                    "http_routes": {"/mail": (202, {"Content-Type": "application/json"}, b'{"queued":true}')},
                },
                {
                    "label": "missing_template_500",
                    "files": {
                        "requests/invoices.json": json.dumps([
                            {"method": "POST", "path": "/invoices", "body": {"customer": "Acme Co"}},
                            {"method": "POST", "path": "/invoices/1/items", "body": {"desc": "API Plan", "cents": 4900}},
                            {"method": "POST", "path": "/invoices/1/items", "body": {"desc": "Support", "cents": 1500}},
                            {"method": "POST", "path": "/invoices/1/finalize"},
                            {"method": "GET", "path": "/invoices/1"},
                        ]),
                    },
                    "env": {"INVOICE_TPL": "templates/invoice.mustache", "MAILER_URL": f"{base_url}/mail"},
                    "http_routes": {"/mail": (202, {"Content-Type": "application/json"}, b'{"queued":true}')},
                },
            ),
            (
                "locked_after_finalize",
                {
                    "label": "add_before_finalize",
                    "files": {
                        "templates/invoice.mustache": "<div>{{customer}}={{total_cents}}</div>",
                        "requests/invoices.json": json.dumps([
                            {"method": "POST", "path": "/invoices", "body": {"customer": "Beta LLC"}},
                            {"method": "POST", "path": "/invoices/1/items", "body": {"desc": "Seats", "cents": 3000}},
                            {"method": "POST", "path": "/invoices/1/finalize"},
                            {"method": "GET", "path": "/invoices/1"},
                        ]),
                    },
                    "env": {"INVOICE_TPL": "templates/invoice.mustache", "MAILER_URL": f"{base_url}/mail"},
                    "http_routes": {"/mail": (202, {"Content-Type": "application/json"}, b'{"queued":true}')},
                },
                {
                    "label": "add_after_finalize_409",
                    "files": {
                        "templates/invoice.mustache": "<div>{{customer}}={{total_cents}}</div>",
                        "requests/invoices.json": json.dumps([
                            {"method": "POST", "path": "/invoices", "body": {"customer": "Beta LLC"}},
                            {"method": "POST", "path": "/invoices/1/items", "body": {"desc": "Seats", "cents": 3000}},
                            {"method": "POST", "path": "/invoices/1/finalize"},
                            {"method": "POST", "path": "/invoices/1/items", "body": {"desc": "Late Fee", "cents": 500}},
                        ]),
                    },
                    "env": {"INVOICE_TPL": "templates/invoice.mustache", "MAILER_URL": f"{base_url}/mail"},
                    "http_routes": {"/mail": (202, {"Content-Type": "application/json"}, b'{"queued":true}')},
                },
            ),
        ],
        features=["routes", "chevron", "sqlite3", "http-io", "fs-io", "env-io"],
    )

    # -----------------------------------------------------------------------
    # 7. starlette_sessions_cachelib (Starlette + Cachelib + ItsDangerous + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="starlette_sessions_cachelib",
        framework="starlette",
        oss_repos=["encode__starlette", "agronholm__anyio", "pallets__cachelib", "pallets__itsdangerous"],
        files={
            **starlette_pkg,
            **cachelib_pkg,
            **itsdangerous_pkg,
            "services/asgi_driver.py": _ASGI_DISPATCH_HELPER,
            "routes/cart.py": '''import sqlite3
from cachelib import SimpleCache
from itsdangerous import BadSignature, URLSafeSerializer
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

def build_app(secret: str, stock_url: str, opener):
    cache = SimpleCache()
    signer = URLSafeSerializer(secret, salt="cart-sid")
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE checkouts (id INTEGER PRIMARY KEY AUTOINCREMENT, sid TEXT, items_json TEXT, total_qty INTEGER)")

    def _sid(request):
        tok = request.headers.get("x-session", "")
        if not tok:
            return None
        try:
            return signer.loads(tok)["sid"]
        except BadSignature:
            return None

    async def create_session(request):
        d = await request.json()
        sid = d["sid"]
        cache.set(f"cart:{sid}", {}, timeout=600)
        return JSONResponse({"session_token": signer.dumps({"sid": sid})}, status_code=201)

    async def add_item(request):
        sid = _sid(request)
        if not sid:
            return JSONResponse({"error": "invalid_session"}, status_code=401)
        d = await request.json()
        cart = dict(cache.get(f"cart:{sid}") or {})
        sku = d["sku"]
        cart[sku] = cart.get(sku, 0) + int(d["qty"])
        cache.set(f"cart:{sid}", cart, timeout=600)
        return JSONResponse({"cart": cart})

    async def get_cart(request):
        sid = _sid(request)
        if not sid:
            return JSONResponse({"error": "invalid_session"}, status_code=401)
        return JSONResponse({"cart": cache.get(f"cart:{sid}") or {}})

    async def checkout(request):
        sid = _sid(request)
        if not sid:
            return JSONResponse({"error": "invalid_session"}, status_code=401)
        cart = dict(cache.get(f"cart:{sid}") or {})
        if not cart:
            return JSONResponse({"error": "empty_cart"}, status_code=400)
        st = opener(stock_url, {"sid": sid, "cart": cart})
        if st >= 400:
            return JSONResponse({"error": "stock_unavailable"}, status_code=409)
        total = sum(cart.values())
        import json
        cur = db.execute("INSERT INTO checkouts (sid, items_json, total_qty) VALUES (?, ?, ?)", (sid, json.dumps(cart, sort_keys=True), total))
        db.commit()
        cache.delete(f"cart:{sid}")
        return JSONResponse({"checkout_id": cur.lastrowid, "total_qty": total}, status_code=201)

    app = Starlette(routes=[
        Route("/sessions", create_session, methods=["POST"]),
        Route("/cart/items", add_item, methods=["POST"]),
        Route("/cart", get_cart, methods=["GET"]),
        Route("/cart/checkout", checkout, methods=["POST"]),
    ])
    return app, db
''',
            "app.py": '''import json
import os
import urllib.error
import urllib.request
from routes.cart import build_app
from services.asgi_driver import dispatch_asgi

def _reserve_stock(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)

async def run(batch_path: str):
    secret = os.getenv("SESSION_SECRET", "cart-secret")
    stock_url = os.getenv("STOCK_URL", "http://127.0.0.1/stock")
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(secret, stock_url, _reserve_stock)
    tok = None
    resps = []
    for s in reqs:
        hdrs = dict(s.get("headers") or {})
        if s.get("use_session") and tok:
            hdrs["X-Session"] = tok
        r = await dispatch_asgi(app, s["method"], s["path"], s.get("body"), hdrs)
        if s["path"] == "/sessions" and r["status"] == 201:
            tok = r["body"]["session_token"]
        resps.append({"status": r["status"], "body": r["body"]})
    rows = db.execute("SELECT id, sid, total_qty FROM checkouts ORDER BY id").fetchall()
    with open("checkouts.json", "w", encoding="utf-8") as fh:
        fh.write(json.dumps(rows))
    return {"responses": resps, "checkout_count": len(rows)}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/cart.json"],
        pairs=[
            (
                "checkout_vs_tampered_sid",
                {
                    "label": "checkout_clears_cart",
                    "files": {
                        "requests/cart.json": json.dumps([
                            {"method": "POST", "path": "/sessions", "body": {"sid": "s1"}},
                            {"method": "POST", "path": "/cart/items", "body": {"sku": "PEN", "qty": 2}, "use_session": True},
                            {"method": "POST", "path": "/cart/items", "body": {"sku": "BOOK", "qty": 1}, "use_session": True},
                            {"method": "POST", "path": "/cart/checkout", "use_session": True},
                            {"method": "GET", "path": "/cart", "use_session": True},
                        ])
                    },
                    "env": {"SESSION_SECRET": "k1", "STOCK_URL": f"{base_url}/stock"},
                    "http_routes": {"/stock": (200, {"Content-Type": "application/json"}, b'{"reserved":true}')},
                },
                {
                    "label": "tampered_session_401",
                    "files": {
                        "requests/cart.json": json.dumps([
                            {"method": "POST", "path": "/sessions", "body": {"sid": "s1"}},
                            {"method": "POST", "path": "/cart/items", "body": {"sku": "PEN", "qty": 2}, "headers": {"X-Session": "bad.tok"}},
                            {"method": "POST", "path": "/cart/checkout", "use_session": True},
                            {"method": "GET", "path": "/cart", "use_session": True},
                        ])
                    },
                    "env": {"SESSION_SECRET": "k1", "STOCK_URL": f"{base_url}/stock"},
                    "http_routes": {"/stock": (200, {"Content-Type": "application/json"}, b'{"reserved":true}')},
                },
            ),
            (
                "stock_ok_vs_shortage",
                {
                    "label": "stock_reserved_ok",
                    "files": {
                        "requests/cart.json": json.dumps([
                            {"method": "POST", "path": "/sessions", "body": {"sid": "s2"}},
                            {"method": "POST", "path": "/cart/items", "body": {"sku": "GPU", "qty": 1}, "use_session": True},
                            {"method": "POST", "path": "/cart/checkout", "use_session": True},
                            {"method": "GET", "path": "/cart", "use_session": True},
                        ])
                    },
                    "env": {"SESSION_SECRET": "k2", "STOCK_URL": f"{base_url}/stock"},
                    "http_routes": {"/stock": (200, {"Content-Type": "application/json"}, b'{"reserved":true}')},
                },
                {
                    "label": "stock_shortage_409",
                    "files": {
                        "requests/cart.json": json.dumps([
                            {"method": "POST", "path": "/sessions", "body": {"sid": "s2"}},
                            {"method": "POST", "path": "/cart/items", "body": {"sku": "GPU", "qty": 1}, "use_session": True},
                            {"method": "POST", "path": "/cart/checkout", "use_session": True},
                            {"method": "GET", "path": "/cart", "use_session": True},
                        ])
                    },
                    "env": {"SESSION_SECRET": "k2", "STOCK_URL": f"{base_url}/stock"},
                    "http_routes": {"/stock": (409, {"Content-Type": "application/json"}, b'{"error":"out_of_stock"}')},
                },
            ),
        ],
        features=["starlette", "asgi", "cachelib", "itsdangerous", "sqlite3", "http-io", "fs-io", "env-io"],
    )

    # -----------------------------------------------------------------------
    # 8. bottle_config_dotenv (Bottle + python-dotenv + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="bottle_config_dotenv",
        framework="bottle",
        oss_repos=["bottlepy__bottle", "theskumar__python-dotenv"],
        files={
            **bottle_pkg,
            **dotenv_pkg,
            "services/wsgi_driver.py": _WSGI_DISPATCH_HELPER,
            "routes/tenants.py": '''import json
import os
import sqlite3
from bottle import Bottle, request, response
from dotenv import dotenv_values

def build_app(base_env_path: str, sync_url: str, opener):
    base_cfg = dict(dotenv_values(base_env_path, interpolate=False)) if os.path.exists(base_env_path) else {"LOG_LEVEL": "INFO"}
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE tenants (id TEXT PRIMARY KEY, cfg_json TEXT)")
    app = Bottle()

    @app.post("/tenants")
    def create_tenant():
        d = json.loads(request.body.read().decode("utf-8"))
        merged = {**base_cfg, **(d.get("overrides") or {})}
        db.execute("INSERT INTO tenants (id, cfg_json) VALUES (?, ?)", (d["id"], json.dumps(merged, sort_keys=True)))
        db.commit()
        response.status = 201
        return json.dumps({"id": d["id"], "keys": sorted(merged.keys())})

    @app.put("/tenants/<tid>/config")
    def update_tenant(tid):
        row = db.execute("SELECT cfg_json FROM tenants WHERE id = ?", (tid,)).fetchone()
        if not row:
            response.status = 404
            return json.dumps({"error": "tenant_not_found"})
        cur_cfg = json.loads(row[0])
        cur_cfg.update(json.loads(request.body.read().decode("utf-8")))
        db.execute("UPDATE tenants SET cfg_json = ? WHERE id = ?", (json.dumps(cur_cfg, sort_keys=True), tid))
        db.commit()
        return json.dumps({"id": tid, "updated": True})

    @app.post("/tenants/<tid>/sync")
    def sync_tenant(tid):
        row = db.execute("SELECT cfg_json FROM tenants WHERE id = ?", (tid,)).fetchone()
        if not row:
            response.status = 404
            return json.dumps({"error": "tenant_not_found"})
        cfg = json.loads(row[0])
        st = opener(sync_url, {"tenant": tid, "config": cfg})
        if st >= 400:
            response.status = 502
            return json.dumps({"error": "sync_rejected", "upstream_status": st})
        lines = [f"{k}={cfg[k]}" for k in sorted(cfg)]
        with open(f"export_{tid}.env", "w", encoding="utf-8") as fh:
            fh.write("\\n".join(lines) + "\\n")
        return json.dumps({"id": tid, "synced": True})

    @app.get("/tenants/<tid>")
    def get_tenant(tid):
        row = db.execute("SELECT cfg_json FROM tenants WHERE id = ?", (tid,)).fetchone()
        if not row:
            response.status = 404
            return json.dumps({"error": "tenant_not_found"})
        return json.dumps({"id": tid, "config": json.loads(row[0])})

    return app, db
''',
            "app.py": '''import json
import os
import urllib.error
import urllib.request
from routes.tenants import build_app
from services.wsgi_driver import dispatch_wsgi

def _push_cfg(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)

def run(batch_path: str):
    env_path = os.getenv("BASE_ENV_PATH", "config/base.env")
    sync_url = os.getenv("SYNC_URL", "http://127.0.0.1/sync")
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(env_path, sync_url, _push_cfg)
    resps = [{"status": r["status"], "body": r["body"]} for r in (dispatch_wsgi(app, s["method"], s["path"], s.get("body")) for s in reqs)]
    return {"responses": resps}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/tenants.json"],
        pairs=[
            (
                "env_present_vs_missing",
                {
                    "label": "base_env_present",
                    "files": {
                        "config/base.env": "REGION=eu-west\nPOOL_SIZE=12\n",
                        "requests/tenants.json": json.dumps([
                            {"method": "POST", "path": "/tenants", "body": {"id": "acme", "overrides": {"TIER": "pro"}}},
                            {"method": "PUT", "path": "/tenants/acme/config", "body": {"POOL_SIZE": "24"}},
                            {"method": "POST", "path": "/tenants/acme/sync"},
                            {"method": "GET", "path": "/tenants/acme"},
                        ]),
                    },
                    "env": {"BASE_ENV_PATH": "config/base.env", "SYNC_URL": f"{base_url}/sync"},
                    "http_routes": {"/sync": (200, {"Content-Type": "application/json"}, b'{"ok":true}')},
                },
                {
                    "label": "base_env_missing_fallback",
                    "files": {
                        "requests/tenants.json": json.dumps([
                            {"method": "POST", "path": "/tenants", "body": {"id": "acme", "overrides": {"TIER": "pro"}}},
                            {"method": "PUT", "path": "/tenants/acme/config", "body": {"POOL_SIZE": "24"}},
                            {"method": "POST", "path": "/tenants/acme/sync"},
                            {"method": "GET", "path": "/tenants/acme"},
                        ]),
                    },
                    "env": {"BASE_ENV_PATH": "config/base.env", "SYNC_URL": f"{base_url}/sync"},
                    "http_routes": {"/sync": (200, {"Content-Type": "application/json"}, b'{"ok":true}')},
                },
            ),
            (
                "sync_ok_vs_403",
                {
                    "label": "sync_accepted",
                    "files": {
                        "config/base.env": "REGION=us-east\n",
                        "requests/tenants.json": json.dumps([
                            {"method": "POST", "path": "/tenants", "body": {"id": "nova", "overrides": {}}},
                            {"method": "POST", "path": "/tenants/nova/sync"},
                            {"method": "GET", "path": "/tenants/nova"},
                            {"method": "GET", "path": "/tenants/missing"},
                        ]),
                    },
                    "env": {"BASE_ENV_PATH": "config/base.env", "SYNC_URL": f"{base_url}/sync"},
                    "http_routes": {"/sync": (200, {"Content-Type": "application/json"}, b'{"ok":true}')},
                },
                {
                    "label": "sync_403_rejected",
                    "files": {
                        "config/base.env": "REGION=us-east\n",
                        "requests/tenants.json": json.dumps([
                            {"method": "POST", "path": "/tenants", "body": {"id": "nova", "overrides": {}}},
                            {"method": "POST", "path": "/tenants/nova/sync"},
                            {"method": "GET", "path": "/tenants/nova"},
                            {"method": "GET", "path": "/tenants/missing"},
                        ]),
                    },
                    "env": {"BASE_ENV_PATH": "config/base.env", "SYNC_URL": f"{base_url}/sync"},
                    "http_routes": {"/sync": (403, {"Content-Type": "application/json"}, b'{"err":"forbidden"}')},
                },
            ),
        ],
        features=["bottle", "python-dotenv", "sqlite3", "http-io", "fs-io", "env-io"],
    )

    # -----------------------------------------------------------------------
    # 9. bottle_ratelimit_cachetools (Bottle + Cachetools TTLCache + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="bottle_ratelimit_cachetools",
        framework="bottle",
        oss_repos=["bottlepy__bottle", "tkem__cachetools"],
        files={
            **bottle_pkg,
            **cachetools_pkg,
            "services/wsgi_driver.py": _WSGI_DISPATCH_HELPER,
            "routes/gateway.py": '''import json
import sqlite3
from bottle import Bottle, request, response
from cachetools import TTLCache

def build_app(quota_limit: int, upstream_url: str, opener):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE api_keys (k TEXT PRIMARY KEY, active INTEGER, total_calls INTEGER)")
    windows = TTLCache(maxsize=64, ttl=60)
    app = Bottle()

    @app.post("/keys")
    def create_key():
        d = json.loads(request.body.read().decode("utf-8"))
        db.execute("INSERT INTO api_keys (k, active, total_calls) VALUES (?, ?, 0)", (d["key"], int(d.get("active", True))))
        db.commit()
        response.status = 201
        return json.dumps({"key": d["key"], "active": bool(d.get("active", True))})

    @app.post("/proxy/infer")
    def proxy_infer():
        api_key = request.headers.get("X-API-Key", "")
        row = db.execute("SELECT active, total_calls FROM api_keys WHERE k = ?", (api_key,)).fetchone()
        if not row or not row[0]:
            response.status = 403
            return json.dumps({"error": "invalid_or_revoked_key"})
        used = windows.get(api_key, 0)
        if used >= quota_limit:
            response.status = 429
            return json.dumps({"error": "rate_limited", "limit": quota_limit})
        d = json.loads(request.body.read().decode("utf-8"))
        st = opener(upstream_url, d)
        if st >= 500:
            response.status = 504
            return json.dumps({"error": "upstream_error"})
        windows[api_key] = used + 1
        db.execute("UPDATE api_keys SET total_calls = total_calls + 1 WHERE k = ?", (api_key,))
        db.commit()
        return json.dumps({"ok": True, "remaining": quota_limit - (used + 1)})

    @app.get("/keys/<api_key>/usage")
    def get_usage(api_key):
        row = db.execute("SELECT active, total_calls FROM api_keys WHERE k = ?", (api_key,)).fetchone()
        if not row:
            response.status = 404
            return json.dumps({"error": "not_found"})
        return json.dumps({"key": api_key, "active": bool(row[0]), "total_calls": row[1]})

    return app, db
''',
            "app.py": '''import json
import os
import urllib.error
import urllib.request
from routes.gateway import build_app
from services.wsgi_driver import dispatch_wsgi

def _call_upstream(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)

def run(batch_path: str):
    limit = int(os.getenv("RATE_LIMIT", "2"))
    up_url = os.getenv("UPSTREAM_URL", "http://127.0.0.1/infer")
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(limit, up_url, _call_upstream)
    resps = [{"status": r["status"], "body": r["body"]} for r in (dispatch_wsgi(app, s["method"], s["path"], s.get("body"), s.get("headers")) for s in reqs)]
    return {"responses": resps}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/gateway.json"],
        pairs=[
            (
                "within_vs_exceeds_quota",
                {
                    "label": "within_quota_200",
                    "files": {
                        "requests/gateway.json": json.dumps([
                            {"method": "POST", "path": "/keys", "body": {"key": "k-live", "active": True}},
                            {"method": "POST", "path": "/proxy/infer", "body": {"prompt": "hi"}, "headers": {"X-API-Key": "k-live"}},
                            {"method": "POST", "path": "/proxy/infer", "body": {"prompt": "bye"}, "headers": {"X-API-Key": "k-live"}},
                            {"method": "POST", "path": "/proxy/infer", "body": {"prompt": "3rd"}, "headers": {"X-API-Key": "k-live"}},
                            {"method": "GET", "path": "/keys/k-live/usage"},
                        ])
                    },
                    "env": {"RATE_LIMIT": "3", "UPSTREAM_URL": f"{base_url}/infer"},
                    "http_routes": {"/infer": (200, {"Content-Type": "application/json"}, b'{"out":"ok"}')},
                },
                {
                    "label": "exceeds_quota_429",
                    "files": {
                        "requests/gateway.json": json.dumps([
                            {"method": "POST", "path": "/keys", "body": {"key": "k-live", "active": True}},
                            {"method": "POST", "path": "/proxy/infer", "body": {"prompt": "hi"}, "headers": {"X-API-Key": "k-live"}},
                            {"method": "POST", "path": "/proxy/infer", "body": {"prompt": "bye"}, "headers": {"X-API-Key": "k-live"}},
                            {"method": "POST", "path": "/proxy/infer", "body": {"prompt": "3rd"}, "headers": {"X-API-Key": "k-live"}},
                            {"method": "GET", "path": "/keys/k-live/usage"},
                        ])
                    },
                    "env": {"RATE_LIMIT": "2", "UPSTREAM_URL": f"{base_url}/infer"},
                    "http_routes": {"/infer": (200, {"Content-Type": "application/json"}, b'{"out":"ok"}')},
                },
            ),
            (
                "revoked_key_vs_upstream_504",
                {
                    "label": "revoked_key_403",
                    "files": {
                        "requests/gateway.json": json.dumps([
                            {"method": "POST", "path": "/keys", "body": {"key": "k-dead", "active": False}},
                            {"method": "POST", "path": "/proxy/infer", "body": {"prompt": "hi"}, "headers": {"X-API-Key": "k-dead"}},
                            {"method": "GET", "path": "/keys/k-dead/usage"},
                            {"method": "GET", "path": "/keys/unknown/usage"},
                        ])
                    },
                    "env": {"RATE_LIMIT": "2", "UPSTREAM_URL": f"{base_url}/infer"},
                    "http_routes": {"/infer": (200, {"Content-Type": "application/json"}, b'{"out":"ok"}')},
                },
                {
                    "label": "upstream_504_no_charge",
                    "files": {
                        "requests/gateway.json": json.dumps([
                            {"method": "POST", "path": "/keys", "body": {"key": "k-dead", "active": True}},
                            {"method": "POST", "path": "/proxy/infer", "body": {"prompt": "hi"}, "headers": {"X-API-Key": "k-dead"}},
                            {"method": "GET", "path": "/keys/k-dead/usage"},
                            {"method": "GET", "path": "/keys/unknown/usage"},
                        ])
                    },
                    "env": {"RATE_LIMIT": "2", "UPSTREAM_URL": f"{base_url}/infer"},
                    "http_routes": {"/infer": (504, {"Content-Type": "application/json"}, b'{"err":"timeout"}')},
                },
            ),
        ],
        features=["bottle", "cachetools", "sqlite3", "http-io", "fs-io", "env-io"],
    )

    # -----------------------------------------------------------------------
    # 10. starlette_cms_slugify (Starlette + Slugify + Chevron + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="starlette_cms_slugify",
        framework="starlette",
        oss_repos=["encode__starlette", "agronholm__anyio", "un33k__python-slugify", "noahmorrison__chevron"],
        files={
            **starlette_pkg,
            **slugify_pkg,
            **chevron_pkg,
            "services/asgi_driver.py": _ASGI_DISPATCH_HELPER,
            "routes/cms.py": '''import sqlite3
import chevron
from slugify import slugify
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

def build_app(cdn_url: str, opener):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE articles (id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT UNIQUE, title TEXT, body TEXT, published INTEGER)")

    async def create_article(request):
        d = await request.json()
        sl = slugify(d["title"])
        exists = db.execute("SELECT id FROM articles WHERE slug = ?", (sl,)).fetchone()
        if exists:
            return JSONResponse({"error": "duplicate_slug", "slug": sl}, status_code=409)
        cur = db.execute("INSERT INTO articles (slug, title, body, published) VALUES (?, ?, ?, 0)", (sl, d["title"], d["body"]))
        db.commit()
        return JSONResponse({"id": cur.lastrowid, "slug": sl, "published": False}, status_code=201)

    async def patch_article(request):
        aid = int(request.path_params["aid"])
        d = await request.json()
        cur = db.execute("UPDATE articles SET body = ? WHERE id = ?", (d["body"], aid))
        db.commit()
        if cur.rowcount == 0:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return JSONResponse({"id": aid, "updated": True})

    async def publish_article(request):
        aid = int(request.path_params["aid"])
        row = db.execute("SELECT slug, title, body FROM articles WHERE id = ?", (aid,)).fetchone()
        if not row:
            return JSONResponse({"error": "not_found"}, status_code=404)
        html = chevron.render("<article><h1>{{title}}</h1><p>{{body}}</p></article>", {"title": row[1], "body": row[2]})
        with open(f"public_{row[0]}.html", "w", encoding="utf-8") as fh:
            fh.write(html)
        cdn_st = opener(cdn_url, {"slug": row[0]})
        db.execute("UPDATE articles SET published = 1 WHERE id = ?", (aid,))
        db.commit()
        return JSONResponse({"slug": row[0], "published": True, "cdn_status": cdn_st})

    async def get_public(request):
        sl = request.path_params["slug"]
        row = db.execute("SELECT title, body, published FROM articles WHERE slug = ?", (sl,)).fetchone()
        if not row or not row[2]:
            return JSONResponse({"error": "not_published"}, status_code=404)
        return JSONResponse({"slug": sl, "title": row[0], "body": row[1]})

    app = Starlette(routes=[
        Route("/articles", create_article, methods=["POST"]),
        Route("/articles/{aid:int}", patch_article, methods=["PATCH"]),
        Route("/articles/{aid:int}/publish", publish_article, methods=["POST"]),
        Route("/articles/{slug}", get_public, methods=["GET"]),
    ])
    return app, db
''',
            "app.py": '''import json
import os
import urllib.error
import urllib.request
from routes.cms import build_app
from services.asgi_driver import dispatch_asgi

def _purge_cdn(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)

async def run(batch_path: str):
    cdn_url = os.getenv("CDN_PURGE_URL", "http://127.0.0.1/purge")
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(cdn_url, _purge_cdn)
    resps = [{"status": r["status"], "body": r["body"]} for r in [await dispatch_asgi(app, s["method"], s["path"], s.get("body")) for s in reqs]]
    return {"responses": resps}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/cms.json"],
        pairs=[
            (
                "publish_vs_dup_slug",
                {
                    "label": "publish_and_purge",
                    "files": {
                        "requests/cms.json": json.dumps([
                            {"method": "POST", "path": "/articles", "body": {"title": "Hello World 2026!", "body": "v1"}},
                            {"method": "PATCH", "path": "/articles/1", "body": {"body": "v2"}},
                            {"method": "POST", "path": "/articles/1/publish"},
                            {"method": "GET", "path": "/articles/hello-world-2026"},
                        ])
                    },
                    "env": {"CDN_PURGE_URL": f"{base_url}/purge"},
                    "http_routes": {"/purge": (200, {"Content-Type": "application/json"}, b'{"purged":true}')},
                },
                {
                    "label": "duplicate_slug_409",
                    "files": {
                        "requests/cms.json": json.dumps([
                            {"method": "POST", "path": "/articles", "body": {"title": "Hello World 2026!", "body": "v1"}},
                            {"method": "POST", "path": "/articles", "body": {"title": "hello---world 2026", "body": "dup"}},
                            {"method": "POST", "path": "/articles/1/publish"},
                            {"method": "GET", "path": "/articles/hello-world-2026"},
                        ])
                    },
                    "env": {"CDN_PURGE_URL": f"{base_url}/purge"},
                    "http_routes": {"/purge": (200, {"Content-Type": "application/json"}, b'{"purged":true}')},
                },
            ),
            (
                "draft_404_vs_cdn_502",
                {
                    "label": "draft_not_published_404",
                    "files": {
                        "requests/cms.json": json.dumps([
                            {"method": "POST", "path": "/articles", "body": {"title": "Draft Post", "body": "wip"}},
                            {"method": "GET", "path": "/articles/draft-post"},
                            {"method": "POST", "path": "/articles/1/publish"},
                            {"method": "GET", "path": "/articles/draft-post"},
                        ])
                    },
                    "env": {"CDN_PURGE_URL": f"{base_url}/purge"},
                    "http_routes": {"/purge": (200, {"Content-Type": "application/json"}, b'{"purged":true}')},
                },
                {
                    "label": "cdn_purge_502_reported",
                    "files": {
                        "requests/cms.json": json.dumps([
                            {"method": "POST", "path": "/articles", "body": {"title": "Draft Post", "body": "wip"}},
                            {"method": "GET", "path": "/articles/draft-post"},
                            {"method": "POST", "path": "/articles/1/publish"},
                            {"method": "GET", "path": "/articles/draft-post"},
                        ])
                    },
                    "env": {"CDN_PURGE_URL": f"{base_url}/purge"},
                    "http_routes": {"/purge": (502, {"Content-Type": "application/json"}, b'{"err":"cdn"}')},
                },
            ),
        ],
        features=["starlette", "asgi", "slugify", "chevron", "sqlite3", "http-io", "fs-io", "env-io"],
    )

    # -----------------------------------------------------------------------
    # 11. routes_toml_registry (Routes + Tomli + Tomli-w + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="routes_toml_registry",
        framework="routes",
        oss_repos=["bbangert__routes", "benjaminp__six", "hukkin__tomli", "hukkin__tomli-w"],
        files={
            **routes_pkg,
            **tomli_pkg,
            "services/wsgi_driver.py": _WSGI_DISPATCH_HELPER,
            "routes/registry.py": '''import json
import sqlite3
import tomli
import tomli_w
from routes import Mapper

def build_app():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE releases (pkg TEXT, ver TEXT, deps_json TEXT, yanked INTEGER, PRIMARY KEY (pkg, ver))")
    mapper = Mapper()
    mapper.connect("pub", "/packages/publish", controller="pub", conditions=dict(method=["POST"]))
    mapper.connect("lock", "/packages/{pkg}/lockfile", controller="lock", conditions=dict(method=["GET"]))
    mapper.connect("yank", "/packages/{pkg}/versions/{ver}/yank", controller="yank", conditions=dict(method=["POST"]))

    def app(environ, start_response):
        m = mapper.match(environ["PATH_INFO"], environ)
        if not m:
            start_response("404 Not Found", [("Content-Type", "application/json")])
            return [b'{"error":"not_found"}']
        ctrl = m["controller"]
        raw = environ["wsgi.input"].read(int(environ.get("CONTENT_LENGTH") or 0))
        body = json.loads(raw.decode("utf-8")) if raw else {}
        if ctrl == "pub":
            try:
                manifest = tomli.loads(body["toml"])
                pkg = manifest["package"]["name"]
                ver = manifest["package"]["version"]
                deps = manifest.get("dependencies") or {}
            except Exception:
                start_response("400 Bad Request", [("Content-Type", "application/json")])
                return [b'{"error":"invalid_toml_manifest"}']
            exists = db.execute("SELECT 1 FROM releases WHERE pkg = ? AND ver = ?", (pkg, ver)).fetchone()
            if exists:
                start_response("409 Conflict", [("Content-Type", "application/json")])
                return [b'{"error":"version_exists"}']
            db.execute("INSERT INTO releases (pkg, ver, deps_json, yanked) VALUES (?, ?, ?, 0)", (pkg, ver, json.dumps(deps, sort_keys=True)))
            db.commit()
            start_response("201 Created", [("Content-Type", "application/json")])
            return [json.dumps({"pkg": pkg, "ver": ver}).encode()]
        if ctrl == "yank":
            cur = db.execute("UPDATE releases SET yanked = 1 WHERE pkg = ? AND ver = ?", (m["pkg"], m["ver"]))
            db.commit()
            if cur.rowcount == 0:
                start_response("404 Not Found", [("Content-Type", "application/json")])
                return [b'{"error":"not_found"}']
            start_response("200 OK", [("Content-Type", "application/json")])
            return [json.dumps({"pkg": m["pkg"], "ver": m["ver"], "yanked": True}).encode()]
        rows = db.execute("SELECT ver, deps_json FROM releases WHERE pkg = ? AND yanked = 0 ORDER BY ver", (m["pkg"],)).fetchall()
        lock_doc = {"package": m["pkg"], "versions": {r[0]: json.loads(r[1]) for r in rows}}
        toml_out = tomli_w.dumps(lock_doc)
        with open(f"lockfile_{m['pkg']}.toml", "w", encoding="utf-8") as fh:
            fh.write(toml_out)
        start_response("200 OK", [("Content-Type", "application/json")])
        return [json.dumps({"pkg": m["pkg"], "toml": toml_out}).encode()]

    return app, db
''',
            "app.py": '''import json
from routes.registry import build_app
from services.wsgi_driver import dispatch_wsgi

def run(batch_path: str):
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app()
    resps = [{"status": r["status"], "body": r["body"]} for r in (dispatch_wsgi(app, s["method"], s["path"], s.get("body")) for s in reqs)]
    return {"responses": resps}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/registry.json"],
        pairs=[
            (
                "valid_vs_bad_toml",
                {
                    "label": "valid_toml_publish",
                    "files": {
                        "requests/registry.json": json.dumps([
                            {"method": "POST", "path": "/packages/publish", "body": {"toml": "[package]\nname='core'\nversion='1.0.0'\n[dependencies]\nhttp='2.1'\n"}},
                            {"method": "POST", "path": "/packages/publish", "body": {"toml": "[package]\nname='core'\nversion='1.1.0'\n[dependencies]\nhttp='2.2'\n"}},
                            {"method": "POST", "path": "/packages/core/versions/1.0.0/yank"},
                            {"method": "GET", "path": "/packages/core/lockfile"},
                        ])
                    },
                    "env": {},
                },
                {
                    "label": "malformed_toml_400",
                    "files": {
                        "requests/registry.json": json.dumps([
                            {"method": "POST", "path": "/packages/publish", "body": {"toml": "[package]\nname='core'\nversion='1.0.0'\n"}},
                            {"method": "POST", "path": "/packages/publish", "body": {"toml": "[package\nmissing_bracket"}},
                            {"method": "POST", "path": "/packages/core/versions/1.0.0/yank"},
                            {"method": "GET", "path": "/packages/core/lockfile"},
                        ])
                    },
                    "env": {},
                },
            ),
            (
                "dup_version_vs_yank",
                {
                    "label": "publish_two_versions",
                    "files": {
                        "requests/registry.json": json.dumps([
                            {"method": "POST", "path": "/packages/publish", "body": {"toml": "[package]\nname='cli'\nversion='0.1.0'\n"}},
                            {"method": "POST", "path": "/packages/publish", "body": {"toml": "[package]\nname='cli'\nversion='0.2.0'\n"}},
                            {"method": "GET", "path": "/packages/cli/lockfile"},
                            {"method": "POST", "path": "/packages/cli/versions/0.2.0/yank"},
                        ])
                    },
                    "env": {},
                },
                {
                    "label": "duplicate_version_409",
                    "files": {
                        "requests/registry.json": json.dumps([
                            {"method": "POST", "path": "/packages/publish", "body": {"toml": "[package]\nname='cli'\nversion='0.1.0'\n"}},
                            {"method": "POST", "path": "/packages/publish", "body": {"toml": "[package]\nname='cli'\nversion='0.1.0'\n"}},
                            {"method": "GET", "path": "/packages/cli/lockfile"},
                            {"method": "POST", "path": "/packages/cli/versions/0.2.0/yank"},
                        ])
                    },
                    "env": {},
                },
            ),
        ],
        features=["routes", "tomli", "tomli-w", "sqlite3", "fs-io"],
    )

    # -----------------------------------------------------------------------
    # 12. bottle_audit_structlog (Bottle + Structlog + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="bottle_audit_structlog",
        framework="bottle",
        oss_repos=["bottlepy__bottle", "hynek__structlog"],
        files={
            **bottle_pkg,
            **structlog_pkg,
            "services/wsgi_driver.py": _WSGI_DISPATCH_HELPER,
            "services/audit_logger.py": '''import io
import structlog

def make_logger():
    buf = io.StringIO()
    structlog.configure(
        processors=[structlog.processors.JSONRenderer(sort_keys=True)],
        logger_factory=structlog.PrintLoggerFactory(file=buf),
    )
    return structlog.get_logger("audit"), buf
''',
            "routes/audit.py": '''import json
import sqlite3
from bottle import Bottle, request, response
from services.audit_logger import make_logger

def build_app(strict_mode: bool, siem_url: str, opener):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT, action TEXT, severity TEXT)")
    log, buf = make_logger()
    app = Bottle()

    @app.post("/events")
    def ingest():
        d = json.loads(request.body.read().decode("utf-8"))
        if strict_mode and d.get("severity") not in ("info", "warn", "crit"):
            response.status = 422
            return json.dumps({"error": "invalid_severity"})
        db.execute("INSERT INTO events (actor, action, severity) VALUES (?, ?, ?)", (d["actor"], d["action"], d.get("severity", "info")))
        db.commit()
        log.info("audit.event", actor=d["actor"], action=d["action"], severity=d.get("severity", "info"))
        response.status = 201
        return json.dumps({"recorded": True})

    @app.post("/reports/export")
    def export_siem():
        rows = db.execute("SELECT id, actor, action, severity FROM events ORDER BY id").fetchall()
        ndjson = buf.getvalue()
        with open("audit_stream.jsonl", "w", encoding="utf-8") as fh:
            fh.write(ndjson)
        st = opener(siem_url, {"count": len(rows), "stream": ndjson})
        if st >= 500:
            response.status = 503
            return json.dumps({"error": "siem_unavailable", "exported_local": len(rows)})
        return json.dumps({"exported": len(rows), "siem_status": st})

    @app.get("/events")
    def list_events():
        rows = db.execute("SELECT id, actor, action, severity FROM events ORDER BY id").fetchall()
        return json.dumps({"events": [{"id": r[0], "actor": r[1], "action": r[2], "severity": r[3]} for r in rows]})

    return app, db
''',
            "app.py": '''import json
import os
import urllib.error
import urllib.request
from routes.audit import build_app
from services.wsgi_driver import dispatch_wsgi

def _post_siem(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)

def run(batch_path: str):
    strict = os.getenv("STRICT_AUDIT", "1") == "1"
    siem_url = os.getenv("SIEM_URL", "http://127.0.0.1/siem")
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(strict, siem_url, _post_siem)
    resps = [{"status": r["status"], "body": r["body"]} for r in (dispatch_wsgi(app, s["method"], s["path"], s.get("body")) for s in reqs)]
    return {"responses": resps}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/audit.json"],
        pairs=[
            (
                "siem_ok_vs_503",
                {
                    "label": "normal_audit_export",
                    "files": {
                        "requests/audit.json": json.dumps([
                            {"method": "POST", "path": "/events", "body": {"actor": "u1", "action": "login", "severity": "info"}},
                            {"method": "POST", "path": "/events", "body": {"actor": "u1", "action": "role.grant", "severity": "crit"}},
                            {"method": "POST", "path": "/reports/export"},
                            {"method": "GET", "path": "/events"},
                        ])
                    },
                    "env": {"STRICT_AUDIT": "1", "SIEM_URL": f"{base_url}/siem"},
                    "http_routes": {"/siem": (202, {"Content-Type": "application/json"}, b'{"ingested":true}')},
                },
                {
                    "label": "siem_webhook_503",
                    "files": {
                        "requests/audit.json": json.dumps([
                            {"method": "POST", "path": "/events", "body": {"actor": "u1", "action": "login", "severity": "info"}},
                            {"method": "POST", "path": "/events", "body": {"actor": "u1", "action": "role.grant", "severity": "crit"}},
                            {"method": "POST", "path": "/reports/export"},
                            {"method": "GET", "path": "/events"},
                        ])
                    },
                    "env": {"STRICT_AUDIT": "1", "SIEM_URL": f"{base_url}/siem"},
                    "http_routes": {"/siem": (503, {"Content-Type": "application/json"}, b'{"err":"siem_down"}')},
                },
            ),
            (
                "strict_vs_permissive_severity",
                {
                    "label": "strict_rejects_422",
                    "files": {
                        "requests/audit.json": json.dumps([
                            {"method": "POST", "path": "/events", "body": {"actor": "u2", "action": "ping", "severity": "trace"}},
                            {"method": "POST", "path": "/events", "body": {"actor": "u2", "action": "logout", "severity": "info"}},
                            {"method": "POST", "path": "/reports/export"},
                            {"method": "GET", "path": "/events"},
                        ])
                    },
                    "env": {"STRICT_AUDIT": "1", "SIEM_URL": f"{base_url}/siem"},
                    "http_routes": {"/siem": (202, {"Content-Type": "application/json"}, b'{"ingested":true}')},
                },
                {
                    "label": "permissive_accepts_201",
                    "files": {
                        "requests/audit.json": json.dumps([
                            {"method": "POST", "path": "/events", "body": {"actor": "u2", "action": "ping", "severity": "trace"}},
                            {"method": "POST", "path": "/events", "body": {"actor": "u2", "action": "logout", "severity": "info"}},
                            {"method": "POST", "path": "/reports/export"},
                            {"method": "GET", "path": "/events"},
                        ])
                    },
                    "env": {"STRICT_AUDIT": "0", "SIEM_URL": f"{base_url}/siem"},
                    "http_routes": {"/siem": (202, {"Content-Type": "application/json"}, b'{"ingested":true}')},
                },
            ),
        ],
        features=["bottle", "structlog", "sqlite3", "http-io", "fs-io", "env-io"],
    )

    # -----------------------------------------------------------------------
    # 13. starlette_forms_typesystem (Starlette + Typesystem + ItsDangerous + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="starlette_forms_typesystem",
        framework="starlette",
        oss_repos=["encode__starlette", "agronholm__anyio", "encode__typesystem", "pallets__itsdangerous"],
        files={
            **starlette_pkg,
            **typesystem_pkg,
            **itsdangerous_pkg,
            "services/asgi_driver.py": _ASGI_DISPATCH_HELPER,
            "schemas/kyc.py": '''import typesystem

ApplicantSchema = typesystem.Object(
    properties={
        "full_name": typesystem.String(min_length=3, max_length=80),
        "age": typesystem.Integer(minimum=18, maximum=120),
        "country": typesystem.Choice(choices=["US", "DE", "JP", "GB"]),
    },
    required=["full_name", "age", "country"],
)
''',
            "routes/kyc.py": '''import sqlite3
from itsdangerous import URLSafeSerializer
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
import typesystem
from schemas.kyc import ApplicantSchema

def build_app(secret: str, kyc_url: str, opener):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE apps (id INTEGER PRIMARY KEY AUTOINCREMENT, full_name TEXT, age INTEGER, country TEXT, status TEXT)")
    signer = URLSafeSerializer(secret, salt="kyc-receipt")

    async def create_app(request):
        raw = await request.json()
        try:
            obj = ApplicantSchema.validate(raw)
        except typesystem.ValidationError as exc:
            return JSONResponse({"error": "validation_error", "messages": dict(exc)}, status_code=422)
        cur = db.execute("INSERT INTO apps (full_name, age, country, status) VALUES (?, ?, ?, ?)", (obj["full_name"], obj["age"], obj["country"], "draft"))
        db.commit()
        return JSONResponse({"id": cur.lastrowid, "status": "draft"}, status_code=201)

    async def patch_app(request):
        aid = int(request.path_params["aid"])
        raw = await request.json()
        row = db.execute("SELECT full_name, age, country FROM apps WHERE id = ?", (aid,)).fetchone()
        if not row:
            return JSONResponse({"error": "not_found"}, status_code=404)
        merged = {"full_name": raw.get("full_name", row[0]), "age": raw.get("age", row[1]), "country": raw.get("country", row[2])}
        try:
            obj = ApplicantSchema.validate(merged)
        except typesystem.ValidationError as exc:
            return JSONResponse({"error": "validation_error", "messages": dict(exc)}, status_code=422)
        db.execute("UPDATE apps SET full_name = ?, age = ?, country = ? WHERE id = ?", (obj["full_name"], obj["age"], obj["country"], aid))
        db.commit()
        return JSONResponse({"id": aid, "status": "draft"})

    async def submit_app(request):
        aid = int(request.path_params["aid"])
        row = db.execute("SELECT full_name, country FROM apps WHERE id = ?", (aid,)).fetchone()
        if not row:
            return JSONResponse({"error": "not_found"}, status_code=404)
        st = opener(kyc_url, {"id": aid, "full_name": row[0], "country": row[1]})
        if st >= 400:
            db.execute("UPDATE apps SET status = ? WHERE id = ?", ("rejected", aid))
            db.commit()
            return JSONResponse({"id": aid, "status": "rejected"}, status_code=402)
        db.execute("UPDATE apps SET status = ? WHERE id = ?", ("approved", aid))
        db.commit()
        return JSONResponse({"id": aid, "status": "approved", "receipt": signer.dumps({"id": aid, "status": "approved"})})

    async def get_app(request):
        aid = int(request.path_params["aid"])
        row = db.execute("SELECT id, full_name, age, country, status FROM apps WHERE id = ?", (aid,)).fetchone()
        if not row:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return JSONResponse({"id": row[0], "full_name": row[1], "age": row[2], "country": row[3], "status": row[4]})

    app = Starlette(routes=[
        Route("/applications", create_app, methods=["POST"]),
        Route("/applications/{aid:int}", patch_app, methods=["PATCH"]),
        Route("/applications/{aid:int}/submit", submit_app, methods=["POST"]),
        Route("/applications/{aid:int}", get_app, methods=["GET"]),
    ])
    return app, db
''',
            "app.py": '''import json
import os
import urllib.error
import urllib.request
from routes.kyc import build_app
from services.asgi_driver import dispatch_asgi

def _check_kyc(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)

async def run(batch_path: str):
    secret = os.getenv("KYC_SECRET", "kyc-sign-key")
    kyc_url = os.getenv("KYC_URL", "http://127.0.0.1/kyc")
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(secret, kyc_url, _check_kyc)
    resps = [{"status": r["status"], "body": r["body"]} for r in [await dispatch_asgi(app, s["method"], s["path"], s.get("body")) for s in reqs]]
    return {"responses": resps}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/kyc.json"],
        pairs=[
            (
                "valid_vs_underage",
                {
                    "label": "valid_kyc_approved",
                    "files": {
                        "requests/kyc.json": json.dumps([
                            {"method": "POST", "path": "/applications", "body": {"full_name": "Kenji Sato", "age": 29, "country": "JP"}},
                            {"method": "PATCH", "path": "/applications/1", "body": {"country": "DE"}},
                            {"method": "POST", "path": "/applications/1/submit"},
                            {"method": "GET", "path": "/applications/1"},
                        ])
                    },
                    "env": {"KYC_SECRET": "kyc1", "KYC_URL": f"{base_url}/kyc"},
                    "http_routes": {"/kyc": (200, {"Content-Type": "application/json"}, b'{"verified":true}')},
                },
                {
                    "label": "underage_422",
                    "files": {
                        "requests/kyc.json": json.dumps([
                            {"method": "POST", "path": "/applications", "body": {"full_name": "Kenji Sato", "age": 16, "country": "JP"}},
                            {"method": "PATCH", "path": "/applications/1", "body": {"country": "DE"}},
                            {"method": "POST", "path": "/applications/1/submit"},
                            {"method": "GET", "path": "/applications/1"},
                        ])
                    },
                    "env": {"KYC_SECRET": "kyc1", "KYC_URL": f"{base_url}/kyc"},
                    "http_routes": {"/kyc": (200, {"Content-Type": "application/json"}, b'{"verified":true}')},
                },
            ),
            (
                "kyc_approved_vs_rejected",
                {
                    "label": "kyc_webhook_approved",
                    "files": {
                        "requests/kyc.json": json.dumps([
                            {"method": "POST", "path": "/applications", "body": {"full_name": "Jane Doe", "age": 34, "country": "US"}},
                            {"method": "POST", "path": "/applications/1/submit"},
                            {"method": "GET", "path": "/applications/1"},
                            {"method": "GET", "path": "/applications/99"},
                        ])
                    },
                    "env": {"KYC_SECRET": "kyc2", "KYC_URL": f"{base_url}/kyc"},
                    "http_routes": {"/kyc": (200, {"Content-Type": "application/json"}, b'{"verified":true}')},
                },
                {
                    "label": "kyc_webhook_rejected_402",
                    "files": {
                        "requests/kyc.json": json.dumps([
                            {"method": "POST", "path": "/applications", "body": {"full_name": "Jane Doe", "age": 34, "country": "US"}},
                            {"method": "POST", "path": "/applications/1/submit"},
                            {"method": "GET", "path": "/applications/1"},
                            {"method": "GET", "path": "/applications/99"},
                        ])
                    },
                    "env": {"KYC_SECRET": "kyc2", "KYC_URL": f"{base_url}/kyc"},
                    "http_routes": {"/kyc": (402, {"Content-Type": "application/json"}, b'{"verified":false}')},
                },
            ),
        ],
        features=["starlette", "asgi", "typesystem", "itsdangerous", "sqlite3", "http-io", "fs-io", "env-io"],
    )

    # -----------------------------------------------------------------------
    # 14. wsgi_sql_pypika (WSGI + Pypika + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="wsgi_sql_pypika",
        framework="wsgi",
        oss_repos=["kayak__pypika"],
        files={
            **pypika_pkg,
            "services/wsgi_driver.py": _WSGI_DISPATCH_HELPER,
            "models/analytics.py": '''import sqlite3
from pypika import Query, Table, functions as fn

METRICS = Table("metrics")

def create_metrics_db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE metrics (id INTEGER PRIMARY KEY AUTOINCREMENT, svc TEXT, latency_ms INTEGER)")
    return conn

def build_summary_sql(min_latency: int, svc_filter: str | None = None) -> str:
    q = (
        Query.from_(METRICS)
        .select(METRICS.svc, fn.Count(METRICS.id), fn.Sum(METRICS.latency_ms))
        .where(METRICS.latency_ms >= min_latency)
        .groupby(METRICS.svc)
        .orderby(METRICS.svc)
    )
    if svc_filter:
        q = q.where(METRICS.svc == svc_filter)
    return str(q)
''',
            "routes/metrics_api.py": '''import json
import urllib.parse
from models.analytics import build_summary_sql, create_metrics_db

def build_app():
    db = create_metrics_db()

    def app(environ, start_response):
        method = environ["REQUEST_METHOD"]
        path = environ["PATH_INFO"]
        if method == "POST" and path == "/metrics":
            raw = environ["wsgi.input"].read(int(environ.get("CONTENT_LENGTH") or 0))
            d = json.loads(raw.decode("utf-8"))
            cur = db.execute("INSERT INTO metrics (svc, latency_ms) VALUES (?, ?)", (d["svc"], int(d["latency_ms"])))
            db.commit()
            start_response("201 Created", [("Content-Type", "application/json")])
            return [json.dumps({"id": cur.lastrowid}).encode()]
        if method == "DELETE" and path.startswith("/metrics/"):
            mid = int(path.rsplit("/", 1)[-1])
            cur = db.execute("DELETE FROM metrics WHERE id = ?", (mid,))
            db.commit()
            if cur.rowcount == 0:
                start_response("404 Not Found", [("Content-Type", "application/json")])
                return [b'{"error":"not_found"}']
            start_response("200 OK", [("Content-Type", "application/json")])
            return [json.dumps({"deleted": mid}).encode()]
        if method == "GET" and path == "/metrics/summary":
            qs = urllib.parse.parse_qs(environ.get("QUERY_STRING", ""))
            min_lat = int(qs.get("min_ms", ["0"])[0])
            svc_f = qs.get("svc", [None])[0]
            sql = build_summary_sql(min_lat, svc_f)
            rows = db.execute(sql).fetchall()
            start_response("200 OK", [("Content-Type", "application/json")])
            return [json.dumps({"sql": sql, "rows": [{"svc": r[0], "count": r[1], "sum_ms": r[2]} for r in rows]}).encode()]
        start_response("404 Not Found", [("Content-Type", "application/json")])
        return [b'{"error":"not_found"}']

    return app, db
''',
            "app.py": '''import json
from routes.metrics_api import build_app
from services.wsgi_driver import dispatch_wsgi

def run(batch_path: str):
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app()
    resps = [{"status": r["status"], "body": r["body"]} for r in (dispatch_wsgi(app, s["method"], s["path"], s.get("body"), query_string=s.get("qs", "")) for s in reqs)]
    return {"responses": resps}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/metrics.json"],
        pairs=[
            (
                "filtered_vs_unfiltered",
                {
                    "label": "filtered_high_latency",
                    "files": {
                        "requests/metrics.json": json.dumps([
                            {"method": "POST", "path": "/metrics", "body": {"svc": "auth", "latency_ms": 20}},
                            {"method": "POST", "path": "/metrics", "body": {"svc": "auth", "latency_ms": 150}},
                            {"method": "POST", "path": "/metrics", "body": {"svc": "pay", "latency_ms": 200}},
                            {"method": "GET", "path": "/metrics/summary", "qs": "min_ms=100"},
                        ])
                    },
                    "env": {},
                },
                {
                    "label": "unfiltered_all_rows",
                    "files": {
                        "requests/metrics.json": json.dumps([
                            {"method": "POST", "path": "/metrics", "body": {"svc": "auth", "latency_ms": 20}},
                            {"method": "POST", "path": "/metrics", "body": {"svc": "auth", "latency_ms": 150}},
                            {"method": "POST", "path": "/metrics", "body": {"svc": "pay", "latency_ms": 200}},
                            {"method": "GET", "path": "/metrics/summary", "qs": "min_ms=0"},
                        ])
                    },
                    "env": {},
                },
            ),
            (
                "delete_vs_keep",
                {
                    "label": "delete_and_reaggregate",
                    "files": {
                        "requests/metrics.json": json.dumps([
                            {"method": "POST", "path": "/metrics", "body": {"svc": "search", "latency_ms": 40}},
                            {"method": "POST", "path": "/metrics", "body": {"svc": "search", "latency_ms": 60}},
                            {"method": "DELETE", "path": "/metrics/1"},
                            {"method": "GET", "path": "/metrics/summary", "qs": "svc=search"},
                        ])
                    },
                    "env": {},
                },
                {
                    "label": "delete_missing_404",
                    "files": {
                        "requests/metrics.json": json.dumps([
                            {"method": "POST", "path": "/metrics", "body": {"svc": "search", "latency_ms": 40}},
                            {"method": "POST", "path": "/metrics", "body": {"svc": "search", "latency_ms": 60}},
                            {"method": "DELETE", "path": "/metrics/99"},
                            {"method": "GET", "path": "/metrics/summary", "qs": "svc=search"},
                        ])
                    },
                    "env": {},
                },
            ),
        ],
        features=["wsgi", "pypika", "sqlite3", "fs-io"],
    )

    # -----------------------------------------------------------------------
    # 15. starlette_rbac_pyjwt (Starlette + PyJWT + Cachetools + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="starlette_rbac_pyjwt",
        framework="starlette",
        oss_repos=["encode__starlette", "agronholm__anyio", "jpadilla__pyjwt", "tkem__cachetools"],
        files={
            **starlette_pkg,
            **pyjwt_pkg,
            **cachetools_pkg,
            "services/asgi_driver.py": _ASGI_DISPATCH_HELPER,
            "routes/docs.py": '''import sqlite3
from cachetools import TTLCache
import jwt
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

def build_app(secret: str):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE docs (id INTEGER PRIMARY KEY AUTOINCREMENT, org TEXT, title TEXT)")
    revoked_jtis = TTLCache(maxsize=128, ttl=3600)

    def _claims(request):
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer "):
            return None
        try:
            c = jwt.decode(auth[7:], secret, algorithms=["HS256"], options={"verify_exp": False})
        except jwt.InvalidTokenError:
            return None
        if c.get("jti") in revoked_jtis:
            return None
        return c

    async def mint_token(request):
        d = await request.json()
        tok = jwt.encode({"sub": d["user"], "org": d["org"], "role": d["role"], "jti": d["jti"]}, secret, algorithm="HS256")
        return JSONResponse({"token": tok})

    async def revoke_token(request):
        d = await request.json()
        revoked_jtis[d["jti"]] = True
        return JSONResponse({"revoked": d["jti"]})

    async def create_doc(request):
        c = _claims(request)
        if not c:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if c["role"] not in ("editor", "admin"):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        d = await request.json()
        cur = db.execute("INSERT INTO docs (org, title) VALUES (?, ?)", (c["org"], d["title"]))
        db.commit()
        return JSONResponse({"id": cur.lastrowid, "org": c["org"]}, status_code=201)

    async def get_doc(request):
        c = _claims(request)
        if not c:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        did = int(request.path_params["did"])
        row = db.execute("SELECT id, org, title FROM docs WHERE id = ? AND org = ?", (did, c["org"])).fetchone()
        if not row:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return JSONResponse({"id": row[0], "org": row[1], "title": row[2]})

    async def delete_doc(request):
        c = _claims(request)
        if not c:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if c["role"] != "admin":
            return JSONResponse({"error": "admin_required"}, status_code=403)
        did = int(request.path_params["did"])
        cur = db.execute("DELETE FROM docs WHERE id = ? AND org = ?", (did, c["org"]))
        db.commit()
        if cur.rowcount == 0:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return JSONResponse({"deleted": did})

    app = Starlette(routes=[
        Route("/auth/token", mint_token, methods=["POST"]),
        Route("/auth/revoke", revoke_token, methods=["POST"]),
        Route("/docs", create_doc, methods=["POST"]),
        Route("/docs/{did:int}", get_doc, methods=["GET"]),
        Route("/docs/{did:int}", delete_doc, methods=["DELETE"]),
    ])
    return app, db
''',
            "app.py": '''import json
import os
from routes.docs import build_app
from services.asgi_driver import dispatch_asgi

async def run(batch_path: str):
    secret = os.getenv("RBAC_JWT_KEY", "rbac-hmac-secret-key-32bytes-minimum")
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(secret)
    tokens = {}
    resps = []
    for s in reqs:
        hdrs = dict(s.get("headers") or {})
        if s.get("as_user") and s["as_user"] in tokens:
            hdrs["Authorization"] = "Bearer " + tokens[s["as_user"]]
        r = await dispatch_asgi(app, s["method"], s["path"], s.get("body"), hdrs)
        if s["path"] == "/auth/token" and r["status"] == 200:
            tokens[s["body"]["user"]] = r["body"]["token"]
        resps.append({"status": r["status"], "body": r["body"]})
    return {"responses": resps}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/rbac.json"],
        pairs=[
            (
                "admin_vs_editor_delete",
                {
                    "label": "admin_full_lifecycle",
                    "files": {
                        "requests/rbac.json": json.dumps([
                            {"method": "POST", "path": "/auth/token", "body": {"user": "adm", "org": "acme", "role": "admin", "jti": "j1"}},
                            {"method": "POST", "path": "/docs", "body": {"title": "Roadmap"}, "as_user": "adm"},
                            {"method": "GET", "path": "/docs/1", "as_user": "adm"},
                            {"method": "DELETE", "path": "/docs/1", "as_user": "adm"},
                        ])
                    },
                    "env": {"RBAC_JWT_KEY": "rbac-hmac-secret-key-32bytes-minimum"},
                },
                {
                    "label": "editor_delete_forbidden_403",
                    "files": {
                        "requests/rbac.json": json.dumps([
                            {"method": "POST", "path": "/auth/token", "body": {"user": "ed", "org": "acme", "role": "editor", "jti": "j2"}},
                            {"method": "POST", "path": "/docs", "body": {"title": "Roadmap"}, "as_user": "ed"},
                            {"method": "GET", "path": "/docs/1", "as_user": "ed"},
                            {"method": "DELETE", "path": "/docs/1", "as_user": "ed"},
                        ])
                    },
                    "env": {"RBAC_JWT_KEY": "rbac-hmac-secret-key-32bytes-minimum"},
                },
            ),
            (
                "org_isolation_vs_revoked",
                {
                    "label": "cross_org_isolated_404",
                    "files": {
                        "requests/rbac.json": json.dumps([
                            {"method": "POST", "path": "/auth/token", "body": {"user": "u_a", "org": "orgA", "role": "admin", "jti": "ja"}},
                            {"method": "POST", "path": "/auth/token", "body": {"user": "u_b", "org": "orgB", "role": "admin", "jti": "jb"}},
                            {"method": "POST", "path": "/docs", "body": {"title": "SecretA"}, "as_user": "u_a"},
                            {"method": "GET", "path": "/docs/1", "as_user": "u_b"},
                        ])
                    },
                    "env": {"RBAC_JWT_KEY": "rbac-hmac-secret-key-32bytes-minimum"},
                },
                {
                    "label": "revoked_jti_401",
                    "files": {
                        "requests/rbac.json": json.dumps([
                            {"method": "POST", "path": "/auth/token", "body": {"user": "u_a", "org": "orgA", "role": "admin", "jti": "ja"}},
                            {"method": "POST", "path": "/docs", "body": {"title": "SecretA"}, "as_user": "u_a"},
                            {"method": "POST", "path": "/auth/revoke", "body": {"jti": "ja"}},
                            {"method": "GET", "path": "/docs/1", "as_user": "u_a"},
                        ])
                    },
                    "env": {"RBAC_JWT_KEY": "rbac-hmac-secret-key-32bytes-minimum"},
                },
            ),
        ],
        features=["starlette", "asgi", "pyjwt", "cachetools", "sqlite3", "fs-io", "env-io"],
    )

    # -----------------------------------------------------------------------
    # 16. bottle_jobs_cfgv (Bottle + Cfgv + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="bottle_jobs_cfgv",
        framework="bottle",
        oss_repos=["bottlepy__bottle", "asottile__cfgv"],
        files={
            **bottle_pkg,
            **cfgv_pkg,
            "services/wsgi_driver.py": _WSGI_DISPATCH_HELPER,
            "schemas/job_spec.py": '''import cfgv

JOB_SCHEMA = cfgv.Map(
    "CronJob",
    "id",
    cfgv.Required("id", cfgv.check_string),
    cfgv.Required("cron", cfgv.check_string),
    cfgv.Optional("enabled", cfgv.check_bool, True),
)
''',
            "routes/jobs.py": '''import json
import sqlite3
from bottle import Bottle, request, response
import cfgv
from schemas.job_spec import JOB_SCHEMA

def build_app(runner_url: str, opener):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, cron TEXT, enabled INTEGER, runs INTEGER, last_status INTEGER)")
    app = Bottle()

    @app.post("/jobs")
    def create_job():
        raw = json.loads(request.body.read().decode("utf-8"))
        try:
            clean = cfgv.validate(raw, JOB_SCHEMA)
        except cfgv.ValidationError as exc:
            response.status = 422
            return json.dumps({"error": "invalid_job_spec", "detail": str(exc)})
        db.execute("INSERT INTO jobs (id, cron, enabled, runs, last_status) VALUES (?, ?, ?, 0, 0)", (clean["id"], clean["cron"], int(clean["enabled"])))
        db.commit()
        response.status = 201
        return json.dumps({"id": clean["id"], "enabled": clean["enabled"]})

    @app.post("/jobs/<jid>/trigger")
    def trigger_job(jid):
        row = db.execute("SELECT enabled, runs FROM jobs WHERE id = ?", (jid,)).fetchone()
        if not row:
            response.status = 404
            return json.dumps({"error": "not_found"})
        if not row[0]:
            response.status = 409
            return json.dumps({"error": "job_paused"})
        st = opener(runner_url, {"job_id": jid, "run_no": row[1] + 1})
        db.execute("UPDATE jobs SET runs = runs + 1, last_status = ? WHERE id = ?", (st, jid))
        db.commit()
        if st >= 500:
            response.status = 502
            return json.dumps({"error": "worker_failed", "status": st})
        return json.dumps({"id": jid, "runs": row[1] + 1, "worker_status": st})

    @app.route("/jobs/<jid>/pause", method="PATCH")
    def pause_job(jid):
        cur = db.execute("UPDATE jobs SET enabled = 0 WHERE id = ?", (jid,))
        db.commit()
        if cur.rowcount == 0:
            response.status = 404
            return json.dumps({"error": "not_found"})
        return json.dumps({"id": jid, "enabled": False})

    @app.get("/jobs/<jid>")
    def get_job(jid):
        row = db.execute("SELECT id, cron, enabled, runs, last_status FROM jobs WHERE id = ?", (jid,)).fetchone()
        if not row:
            response.status = 404
            return json.dumps({"error": "not_found"})
        return json.dumps({"id": row[0], "cron": row[1], "enabled": bool(row[2]), "runs": row[3], "last_status": row[4]})

    return app, db
''',
            "app.py": '''import json
import os
import urllib.error
import urllib.request
from routes.jobs import build_app
from services.wsgi_driver import dispatch_wsgi

def _invoke_runner(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)

def run(batch_path: str):
    runner_url = os.getenv("JOB_RUNNER_URL", "http://127.0.0.1/run-job")
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(runner_url, _invoke_runner)
    resps = [{"status": r["status"], "body": r["body"]} for r in (dispatch_wsgi(app, s["method"], s["path"], s.get("body")) for s in reqs)]
    return {"responses": resps}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/jobs.json"],
        pairs=[
            (
                "trigger_vs_invalid_cfgv",
                {
                    "label": "schedule_and_trigger",
                    "files": {
                        "requests/jobs.json": json.dumps([
                            {"method": "POST", "path": "/jobs", "body": {"id": "nightly", "cron": "0 2 * * *"}},
                            {"method": "POST", "path": "/jobs/nightly/trigger"},
                            {"method": "PATCH", "path": "/jobs/nightly/pause"},
                            {"method": "GET", "path": "/jobs/nightly"},
                        ])
                    },
                    "env": {"JOB_RUNNER_URL": f"{base_url}/run-job"},
                    "http_routes": {"/run-job": (200, {"Content-Type": "application/json"}, b'{"done":true}')},
                },
                {
                    "label": "invalid_job_cfgv_422",
                    "files": {
                        "requests/jobs.json": json.dumps([
                            {"method": "POST", "path": "/jobs", "body": {"id": "nightly", "enabled": "yes"}},
                            {"method": "POST", "path": "/jobs/nightly/trigger"},
                            {"method": "PATCH", "path": "/jobs/nightly/pause"},
                            {"method": "GET", "path": "/jobs/nightly"},
                        ])
                    },
                    "env": {"JOB_RUNNER_URL": f"{base_url}/run-job"},
                    "http_routes": {"/run-job": (200, {"Content-Type": "application/json"}, b'{"done":true}')},
                },
            ),
            (
                "pause_vs_worker_500",
                {
                    "label": "pause_blocks_trigger_409",
                    "files": {
                        "requests/jobs.json": json.dumps([
                            {"method": "POST", "path": "/jobs", "body": {"id": "etl", "cron": "0 * * * *"}},
                            {"method": "PATCH", "path": "/jobs/etl/pause"},
                            {"method": "POST", "path": "/jobs/etl/trigger"},
                            {"method": "GET", "path": "/jobs/etl"},
                        ])
                    },
                    "env": {"JOB_RUNNER_URL": f"{base_url}/run-job"},
                    "http_routes": {"/run-job": (200, {"Content-Type": "application/json"}, b'{"done":true}')},
                },
                {
                    "label": "worker_500_marks_failed",
                    "files": {
                        "requests/jobs.json": json.dumps([
                            {"method": "POST", "path": "/jobs", "body": {"id": "etl", "cron": "0 * * * *"}},
                            {"method": "POST", "path": "/jobs/etl/trigger"},
                            {"method": "PATCH", "path": "/jobs/etl/pause"},
                            {"method": "GET", "path": "/jobs/etl"},
                        ])
                    },
                    "env": {"JOB_RUNNER_URL": f"{base_url}/run-job"},
                    "http_routes": {"/run-job": (500, {"Content-Type": "application/json"}, b'{"err":"crash"}')},
                },
            ),
        ],
        features=["bottle", "cfgv", "sqlite3", "http-io", "fs-io", "env-io"],
    )

    # -----------------------------------------------------------------------
    # 17. wsgi_webhooks_itsdangerous (WSGI + ItsDangerous + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="wsgi_webhooks_itsdangerous",
        framework="wsgi",
        oss_repos=["pallets__itsdangerous"],
        files={
            **itsdangerous_pkg,
            "services/wsgi_driver.py": _WSGI_DISPATCH_HELPER,
            "routes/webhooks.py": '''import json
import sqlite3
from itsdangerous import BadSignature, TimestampSigner

def build_app(signing_key: str, target_url: str, opener):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE endpoints (id TEXT PRIMARY KEY, active INTEGER)")
    db.execute("CREATE TABLE deliveries (id INTEGER PRIMARY KEY AUTOINCREMENT, ep_id TEXT, sig TEXT, status_code INTEGER)")
    signer = TimestampSigner(signing_key, salt="wh-sig")

    def app(environ, start_response):
        method = environ["REQUEST_METHOD"]
        path = environ["PATH_INFO"]
        raw = environ["wsgi.input"].read(int(environ.get("CONTENT_LENGTH") or 0))
        d = json.loads(raw.decode("utf-8")) if raw else {}
        if method == "POST" and path == "/endpoints":
            db.execute("INSERT INTO endpoints (id, active) VALUES (?, ?)", (d["id"], int(d.get("active", True))))
            db.commit()
            start_response("201 Created", [("Content-Type", "application/json")])
            return [json.dumps({"id": d["id"]}).encode()]
        if method == "POST" and path == "/deliveries":
            row = db.execute("SELECT active FROM endpoints WHERE id = ?", (d["ep_id"],)).fetchone()
            if not row:
                start_response("404 Not Found", [("Content-Type", "application/json")])
                return [b'{"error":"endpoint_not_found"}']
            if not row[0]:
                start_response("409 Conflict", [("Content-Type", "application/json")])
                return [b'{"error":"endpoint_disabled"}']
            body_str = json.dumps(d["event"], sort_keys=True)
            sig = signer.sign(body_str).decode("utf-8")
            st = opener(target_url, {"payload": body_str, "sig": sig})
            db.execute("INSERT INTO deliveries (ep_id, sig, status_code) VALUES (?, ?, ?)", (d["ep_id"], sig, st))
            db.commit()
            start_response("502 Bad Gateway" if st >= 500 else "202 Accepted", [("Content-Type", "application/json")])
            return [json.dumps({"delivered": st < 500, "status_code": st, "sig": sig}).encode()]
        if method == "GET" and path == "/deliveries":
            rows = db.execute("SELECT id, ep_id, status_code FROM deliveries ORDER BY id").fetchall()
            start_response("200 OK", [("Content-Type", "application/json")])
            return [json.dumps({"deliveries": [{"id": r[0], "ep_id": r[1], "status_code": r[2]} for r in rows]}).encode()]
        if method == "POST" and path == "/verify":
            try:
                raw_p = signer.unsign(d["sig"], max_age=300).decode("utf-8")
                start_response("200 OK", [("Content-Type", "application/json")])
                return [json.dumps({"valid": True, "payload": json.loads(raw_p)}).encode()]
            except BadSignature:
                start_response("401 Unauthorized", [("Content-Type", "application/json")])
                return [b'{"valid":false}']
        start_response("404 Not Found", [("Content-Type", "application/json")])
        return [b'{"error":"not_found"}']

    return app, db
''',
            "app.py": '''import json
import os
import urllib.error
import urllib.request
from routes.webhooks import build_app
from services.wsgi_driver import dispatch_wsgi

def _deliver(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)

def run(batch_path: str):
    key = os.getenv("WH_SIGNING_KEY", "wh-secret")
    target = os.getenv("WH_TARGET_URL", "http://127.0.0.1/hook")
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(key, target, _deliver)
    last_sig = None
    resps = []
    for s in reqs:
        body = copy_body = dict(s.get("body") or {}) if isinstance(s.get("body"), dict) else s.get("body")
        if s.get("use_last_sig") and last_sig:
            copy_body["sig"] = last_sig
        r = dispatch_wsgi(app, s["method"], s["path"], copy_body)
        if s["path"] == "/deliveries" and isinstance(r["body"], dict) and r["body"].get("sig"):
            last_sig = r["body"]["sig"]
        resps.append({"status": r["status"], "body": {"valid": r["body"].get("valid"), "delivered": r["body"].get("delivered"), "status_code": r["body"].get("status_code"), "error": r["body"].get("error"), "deliveries": r["body"].get("deliveries")}})
    return {"responses": resps}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/webhooks.json"],
        pairs=[
            (
                "signed_vs_tampered",
                {
                    "label": "signed_delivery_verified",
                    "files": {
                        "requests/webhooks.json": json.dumps([
                            {"method": "POST", "path": "/endpoints", "body": {"id": "ep1", "active": True}},
                            {"method": "POST", "path": "/deliveries", "body": {"ep_id": "ep1", "event": {"type": "paid"}}},
                            {"method": "POST", "path": "/verify", "body": {}, "use_last_sig": True},
                            {"method": "GET", "path": "/deliveries"},
                        ])
                    },
                    "env": {"WH_SIGNING_KEY": "wh-k1", "WH_TARGET_URL": f"{base_url}/hook"},
                    "http_routes": {"/hook": (200, {"Content-Type": "application/json"}, b'{"rx":true}')},
                },
                {
                    "label": "tampered_sig_401",
                    "files": {
                        "requests/webhooks.json": json.dumps([
                            {"method": "POST", "path": "/endpoints", "body": {"id": "ep1", "active": True}},
                            {"method": "POST", "path": "/deliveries", "body": {"ep_id": "ep1", "event": {"type": "paid"}}},
                            {"method": "POST", "path": "/verify", "body": {"sig": "tampered.sig.val"}},
                            {"method": "GET", "path": "/deliveries"},
                        ])
                    },
                    "env": {"WH_SIGNING_KEY": "wh-k1", "WH_TARGET_URL": f"{base_url}/hook"},
                    "http_routes": {"/hook": (200, {"Content-Type": "application/json"}, b'{"rx":true}')},
                },
            ),
            (
                "disabled_vs_deadletter",
                {
                    "label": "endpoint_disabled_409",
                    "files": {
                        "requests/webhooks.json": json.dumps([
                            {"method": "POST", "path": "/endpoints", "body": {"id": "ep2", "active": False}},
                            {"method": "POST", "path": "/deliveries", "body": {"ep_id": "ep2", "event": {"type": "ship"}}},
                            {"method": "GET", "path": "/deliveries"},
                            {"method": "POST", "path": "/deliveries", "body": {"ep_id": "missing", "event": {"type": "x"}}},
                        ])
                    },
                    "env": {"WH_SIGNING_KEY": "wh-k2", "WH_TARGET_URL": f"{base_url}/hook"},
                    "http_routes": {"/hook": (200, {"Content-Type": "application/json"}, b'{"rx":true}')},
                },
                {
                    "label": "receiver_502_deadletter",
                    "files": {
                        "requests/webhooks.json": json.dumps([
                            {"method": "POST", "path": "/endpoints", "body": {"id": "ep2", "active": True}},
                            {"method": "POST", "path": "/deliveries", "body": {"ep_id": "ep2", "event": {"type": "ship"}}},
                            {"method": "GET", "path": "/deliveries"},
                            {"method": "POST", "path": "/deliveries", "body": {"ep_id": "missing", "event": {"type": "x"}}},
                        ])
                    },
                    "env": {"WH_SIGNING_KEY": "wh-k2", "WH_TARGET_URL": f"{base_url}/hook"},
                    "http_routes": {"/hook": (502, {"Content-Type": "application/json"}, b'{"err":"dead"}')},
                },
            ),
        ],
        features=["wsgi", "itsdangerous", "sqlite3", "http-io", "fs-io", "env-io", "time-io"],
    )

    # -----------------------------------------------------------------------
    # 18. starlette_inventory_tinydb (Starlette + TinyDB + PyOTP)
    # -----------------------------------------------------------------------
    _add_app(
        slug="starlette_inventory_tinydb",
        framework="starlette",
        oss_repos=["encode__starlette", "agronholm__anyio", "msiemens__tinydb", "pyauth__pyotp"],
        files={
            **starlette_pkg,
            **tinydb_pkg,
            **pyotp_pkg,
            "services/asgi_driver.py": _ASGI_DISPATCH_HELPER,
            "routes/inventory.py": '''import pyotp
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from tinydb import Query, TinyDB
from tinydb.storages import MemoryStorage

def build_app(otp_secret: str, fixed_ts: int, po_url: str, opener):
    tdb = TinyDB(storage=MemoryStorage)
    Item = Query()

    async def create_item(request):
        d = await request.json()
        tdb.insert({"sku": d["sku"], "qty": int(d["qty"]), "reorder_at": int(d.get("reorder_at", 2))})
        return JSONResponse({"sku": d["sku"], "qty": int(d["qty"])}, status_code=201)

    async def reserve(request):
        sku = request.path_params["sku"]
        d = await request.json()
        need = int(d["qty"])
        doc = tdb.get(Item.sku == sku)
        if not doc:
            return JSONResponse({"error": "sku_not_found"}, status_code=404)
        if doc["qty"] < need:
            return JSONResponse({"error": "insufficient_stock", "available": doc["qty"]}, status_code=409)
        new_qty = doc["qty"] - need
        tdb.update({"qty": new_qty}, Item.sku == sku)
        po_sent = None
        if new_qty <= doc["reorder_at"]:
            po_sent = opener(po_url, {"sku": sku, "remaining": new_qty})
        return JSONResponse({"sku": sku, "remaining": new_qty, "po_status": po_sent})

    async def restock(request):
        sku = request.path_params["sku"]
        code = request.headers.get("x-otp-code", "")
        if not pyotp.TOTP(otp_secret).verify(code, for_time=fixed_ts, valid_window=0):
            return JSONResponse({"error": "invalid_supervisor_otp"}, status_code=403)
        d = await request.json()
        doc = tdb.get(Item.sku == sku)
        if not doc:
            return JSONResponse({"error": "sku_not_found"}, status_code=404)
        new_qty = doc["qty"] + int(d["qty"])
        tdb.update({"qty": new_qty}, Item.sku == sku)
        return JSONResponse({"sku": sku, "qty": new_qty})

    async def list_items(request):
        docs = sorted(tdb.all(), key=lambda r: r["sku"])
        return JSONResponse({"items": docs})

    app = Starlette(routes=[
        Route("/items", create_item, methods=["POST"]),
        Route("/items", list_items, methods=["GET"]),
        Route("/items/{sku}/reserve", reserve, methods=["POST"]),
        Route("/items/{sku}/restock", restock, methods=["POST"]),
    ])
    return app, tdb
''',
            "app.py": '''import json
import os
import time
import urllib.error
import urllib.request
from routes.inventory import build_app
from services.asgi_driver import dispatch_asgi

def _send_po(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)

async def run(batch_path: str):
    sec = os.getenv("SUPERVISOR_OTP", "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")
    ts = int(time.time())
    po_url = os.getenv("PO_WEBHOOK_URL", "http://127.0.0.1/po")
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, tdb = build_app(sec, ts, po_url, _send_po)
    resps = [{"status": r["status"], "body": r["body"]} for r in [await dispatch_asgi(app, s["method"], s["path"], s.get("body"), s.get("headers")) for s in reqs]]
    with open("inventory_final.json", "w", encoding="utf-8") as fh:
        fh.write(json.dumps(sorted(tdb.all(), key=lambda x: x["sku"]), sort_keys=True))
    return {"responses": resps}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/inv.json"],
        pairs=[
            (
                "reserve_vs_oversell",
                {
                    "label": "reserve_and_restock_ok",
                    "files": {
                        "requests/inv.json": json.dumps([
                            {"method": "POST", "path": "/items", "body": {"sku": "BOLT", "qty": 10, "reorder_at": 2}},
                            {"method": "POST", "path": "/items/BOLT/reserve", "body": {"qty": 4}},
                            {"method": "POST", "path": "/items/BOLT/restock", "body": {"qty": 5}, "headers": {"X-OTP-Code": "013015"}},
                            {"method": "GET", "path": "/items"},
                        ])
                    },
                    "env": {"SUPERVISOR_OTP": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP", "PO_WEBHOOK_URL": f"{base_url}/po"},
                    "http_routes": {"/po": (201, {"Content-Type": "application/json"}, b'{"po":"created"}')},
                },
                {
                    "label": "insufficient_stock_409",
                    "files": {
                        "requests/inv.json": json.dumps([
                            {"method": "POST", "path": "/items", "body": {"sku": "BOLT", "qty": 3, "reorder_at": 2}},
                            {"method": "POST", "path": "/items/BOLT/reserve", "body": {"qty": 5}},
                            {"method": "POST", "path": "/items/BOLT/restock", "body": {"qty": 5}, "headers": {"X-OTP-Code": "013015"}},
                            {"method": "GET", "path": "/items"},
                        ])
                    },
                    "env": {"SUPERVISOR_OTP": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP", "PO_WEBHOOK_URL": f"{base_url}/po"},
                    "http_routes": {"/po": (201, {"Content-Type": "application/json"}, b'{"po":"created"}')},
                },
            ),
            (
                "bad_otp_vs_low_stock_po",
                {
                    "label": "restock_bad_otp_403",
                    "files": {
                        "requests/inv.json": json.dumps([
                            {"method": "POST", "path": "/items", "body": {"sku": "NUT", "qty": 4, "reorder_at": 2}},
                            {"method": "POST", "path": "/items/NUT/reserve", "body": {"qty": 3}},
                            {"method": "POST", "path": "/items/NUT/restock", "body": {"qty": 10}, "headers": {"X-OTP-Code": "999999"}},
                            {"method": "GET", "path": "/items"},
                        ])
                    },
                    "env": {"SUPERVISOR_OTP": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP", "PO_WEBHOOK_URL": f"{base_url}/po"},
                    "http_routes": {"/po": (201, {"Content-Type": "application/json"}, b'{"po":"created"}')},
                },
                {
                    "label": "low_stock_po_webhook_503",
                    "files": {
                        "requests/inv.json": json.dumps([
                            {"method": "POST", "path": "/items", "body": {"sku": "NUT", "qty": 4, "reorder_at": 2}},
                            {"method": "POST", "path": "/items/NUT/reserve", "body": {"qty": 3}},
                            {"method": "POST", "path": "/items/NUT/restock", "body": {"qty": 10}, "headers": {"X-OTP-Code": "013015"}},
                            {"method": "GET", "path": "/items"},
                        ])
                    },
                    "env": {"SUPERVISOR_OTP": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP", "PO_WEBHOOK_URL": f"{base_url}/po"},
                    "http_routes": {"/po": (503, {"Content-Type": "application/json"}, b'{"err":"po_down"}')},
                },
            ),
        ],
        features=["starlette", "asgi", "tinydb", "pyotp", "http-io", "fs-io", "env-io", "time-io"],
    )

    # -----------------------------------------------------------------------
    # 19. bottle_experiments_voluptuous (Bottle + Voluptuous + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="bottle_experiments_voluptuous",
        framework="bottle",
        oss_repos=["bottlepy__bottle", "alecthomas__voluptuous"],
        files={
            **bottle_pkg,
            **voluptuous_pkg,
            "services/wsgi_driver.py": _WSGI_DISPATCH_HELPER,
            "schemas/experiment.py": '''from voluptuous import All, Invalid, Length, Range, Required, Schema

EXP_SCHEMA = Schema({
    Required("key"): All(str, Length(min=2, max=32)),
    Required("control_pct"): All(int, Range(min=1, max=99)),
    Required("treatment_pct"): All(int, Range(min=1, max=99)),
})

def validate_experiment(d: dict) -> dict:
    clean = EXP_SCHEMA(d)
    if clean["control_pct"] + clean["treatment_pct"] != 100:
        raise Invalid("arm weights must sum to 100")
    return clean
''',
            "routes/experiments.py": '''import json
import sqlite3
from bottle import Bottle, request, response
from voluptuous import Invalid
from schemas.experiment import validate_experiment

def build_app():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE experiments (k TEXT PRIMARY KEY, control_pct INTEGER, active INTEGER)")
    db.execute("CREATE TABLE assignments (exp_k TEXT, user_id TEXT, arm TEXT, converted INTEGER, PRIMARY KEY (exp_k, user_id))")
    app = Bottle()

    @app.post("/experiments")
    def create_exp():
        raw = json.loads(request.body.read().decode("utf-8"))
        try:
            clean = validate_experiment(raw)
        except Invalid as exc:
            response.status = 422
            return json.dumps({"error": "invalid_experiment", "msg": str(exc)})
        db.execute("INSERT INTO experiments (k, control_pct, active) VALUES (?, ?, 1)", (clean["key"], clean["control_pct"]))
        db.commit()
        response.status = 201
        return json.dumps({"key": clean["key"], "active": True})

    @app.post("/experiments/<key>/assign")
    def assign(key):
        exp = db.execute("SELECT control_pct, active FROM experiments WHERE k = ?", (key,)).fetchone()
        if not exp:
            response.status = 404
            return json.dumps({"error": "not_found"})
        if not exp[1]:
            response.status = 409
            return json.dumps({"error": "experiment_paused"})
        d = json.loads(request.body.read().decode("utf-8"))
        uid = d["user_id"]
        prev = db.execute("SELECT arm FROM assignments WHERE exp_k = ? AND user_id = ?", (key, uid)).fetchone()
        if prev:
            return json.dumps({"user_id": uid, "arm": prev[0]})
        arm = "control" if int(d.get("bucket", 0)) < exp[0] else "treatment"
        db.execute("INSERT INTO assignments (exp_k, user_id, arm, converted) VALUES (?, ?, ?, 0)", (key, uid, arm))
        db.commit()
        return json.dumps({"user_id": uid, "arm": arm})

    @app.post("/experiments/<key>/convert")
    def convert(key):
        d = json.loads(request.body.read().decode("utf-8"))
        cur = db.execute("UPDATE assignments SET converted = 1 WHERE exp_k = ? AND user_id = ?", (key, d["user_id"]))
        db.commit()
        if cur.rowcount == 0:
            response.status = 404
            return json.dumps({"error": "assignment_not_found"})
        return json.dumps({"user_id": d["user_id"], "converted": True})

    @app.route("/experiments/<key>/pause", method="PATCH")
    def pause_exp(key):
        db.execute("UPDATE experiments SET active = 0 WHERE k = ?", (key,))
        db.commit()
        return json.dumps({"key": key, "active": False})

    @app.get("/experiments/<key>/stats")
    def stats(key):
        rows = db.execute("SELECT arm, COUNT(*), SUM(converted) FROM assignments WHERE exp_k = ? GROUP BY arm ORDER BY arm", (key,)).fetchall()
        return json.dumps({"stats": {r[0]: {"assigned": r[1], "converted": r[2] or 0} for r in rows}})

    return app, db
''',
            "app.py": '''import json
from routes.experiments import build_app
from services.wsgi_driver import dispatch_wsgi

def run(batch_path: str):
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app()
    resps = [{"status": r["status"], "body": r["body"]} for r in (dispatch_wsgi(app, s["method"], s["path"], s.get("body")) for s in reqs)]
    return {"responses": resps}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/exp.json"],
        pairs=[
            (
                "assign_vs_bad_weights",
                {
                    "label": "assign_and_convert",
                    "files": {
                        "requests/exp.json": json.dumps([
                            {"method": "POST", "path": "/experiments", "body": {"key": "hero_cta", "control_pct": 50, "treatment_pct": 50}},
                            {"method": "POST", "path": "/experiments/hero_cta/assign", "body": {"user_id": "u1", "bucket": 10}},
                            {"method": "POST", "path": "/experiments/hero_cta/assign", "body": {"user_id": "u2", "bucket": 75}},
                            {"method": "POST", "path": "/experiments/hero_cta/convert", "body": {"user_id": "u2"}},
                            {"method": "GET", "path": "/experiments/hero_cta/stats"},
                        ])
                    },
                    "env": {},
                },
                {
                    "label": "weights_invalid_422",
                    "files": {
                        "requests/exp.json": json.dumps([
                            {"method": "POST", "path": "/experiments", "body": {"key": "hero_cta", "control_pct": 60, "treatment_pct": 60}},
                            {"method": "POST", "path": "/experiments/hero_cta/assign", "body": {"user_id": "u1", "bucket": 10}},
                            {"method": "POST", "path": "/experiments/hero_cta/convert", "body": {"user_id": "u1"}},
                            {"method": "GET", "path": "/experiments/hero_cta/stats"},
                        ])
                    },
                    "env": {},
                },
            ),
            (
                "paused_vs_idempotent_assign",
                {
                    "label": "paused_blocks_assign_409",
                    "files": {
                        "requests/exp.json": json.dumps([
                            {"method": "POST", "path": "/experiments", "body": {"key": "pricing_v2", "control_pct": 50, "treatment_pct": 50}},
                            {"method": "PATCH", "path": "/experiments/pricing_v2/pause"},
                            {"method": "POST", "path": "/experiments/pricing_v2/assign", "body": {"user_id": "u9", "bucket": 20}},
                            {"method": "GET", "path": "/experiments/pricing_v2/stats"},
                        ])
                    },
                    "env": {},
                },
                {
                    "label": "sticky_idempotent_assign",
                    "files": {
                        "requests/exp.json": json.dumps([
                            {"method": "POST", "path": "/experiments", "body": {"key": "pricing_v2", "control_pct": 50, "treatment_pct": 50}},
                            {"method": "POST", "path": "/experiments/pricing_v2/assign", "body": {"user_id": "u9", "bucket": 20}},
                            {"method": "POST", "path": "/experiments/pricing_v2/assign", "body": {"user_id": "u9", "bucket": 90}},
                            {"method": "GET", "path": "/experiments/pricing_v2/stats"},
                        ])
                    },
                    "env": {},
                },
            ),
        ],
        features=["bottle", "voluptuous", "sqlite3", "fs-io"],
    )

    # -----------------------------------------------------------------------
    # 20. wsgi_templates_mako (lightweight WSGI router + Mako + Markupsafe + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="wsgi_templates_mako",
        framework="wsgi",
        oss_repos=["sqlalchemy__mako", "pallets__markupsafe"],
        files={
            **mako_pkg,
            "services/wsgi_driver.py": _WSGI_DISPATCH_HELPER,
            "routes/notifications.py": '''import json
import sqlite3
from mako.exceptions import MakoException
from mako.template import Template

def build_app(dispatch_url: str, opener):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE templates (name TEXT PRIMARY KEY, src TEXT)")
    db.execute("CREATE TABLE notifications (id INTEGER PRIMARY KEY AUTOINCREMENT, tpl TEXT, recipient TEXT, status INTEGER)")

    def app(environ, start_response):
        method = environ["REQUEST_METHOD"]
        path = environ["PATH_INFO"]
        raw = environ["wsgi.input"].read(int(environ.get("CONTENT_LENGTH") or 0))
        body = json.loads(raw.decode("utf-8")) if raw else {}
        if method == "POST" and path == "/templates":
            db.execute("INSERT OR REPLACE INTO templates (name, src) VALUES (?, ?)", (body["name"], body["src"]))
            db.commit()
            start_response("201 Created", [("Content-Type", "application/json")])
            return [json.dumps({"name": body["name"]}).encode()]
        if method == "POST" and path == "/notifications/send":
            row = db.execute("SELECT src FROM templates WHERE name = ?", (body["tpl"],)).fetchone()
            if not row:
                start_response("404 Not Found", [("Content-Type", "application/json")])
                return [b'{"error":"template_not_found"}']
            try:
                rendered = Template(row[0]).render(**(body.get("ctx") or {}))
            except Exception as exc:
                start_response("422 Unprocessable Entity", [("Content-Type", "application/json")])
                return [json.dumps({"error": "render_error", "detail": str(exc)}).encode()]
            st = opener(dispatch_url, {"to": body["to"], "html": rendered})
            cur = db.execute("INSERT INTO notifications (tpl, recipient, status) VALUES (?, ?, ?)", (body["tpl"], body["to"], st))
            db.commit()
            with open(f"out_notif_{cur.lastrowid}.html", "w", encoding="utf-8") as fh:
                fh.write(rendered)
            code_str = "202 Accepted" if st < 400 else "429 Too Many Requests"
            start_response(code_str, [("Content-Type", "application/json")])
            return [json.dumps({"id": cur.lastrowid, "gateway_status": st}).encode()]
        if method == "GET" and path == "/notifications":
            rows = db.execute("SELECT id, tpl, recipient, status FROM notifications ORDER BY id").fetchall()
            start_response("200 OK", [("Content-Type", "application/json")])
            return [json.dumps({"notifications": [{"id": r[0], "tpl": r[1], "to": r[2], "status": r[3]} for r in rows]}).encode()]
        start_response("404 Not Found", [("Content-Type", "application/json")])
        return [b'{"error":"not_found"}']

    return app, db
''',
            "app.py": '''import json
import os
import urllib.error
import urllib.request
from routes.notifications import build_app
from services.wsgi_driver import dispatch_wsgi

def _send_notif(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)

def run(batch_path: str):
    url = os.getenv("MAIL_GATEWAY_URL", "http://127.0.0.1/send")
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(url, _send_notif)
    resps = [{"status": r["status"], "body": r["body"]} for r in (dispatch_wsgi(app, s["method"], s["path"], s.get("body")) for s in reqs)]
    return {"responses": resps}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/notif.json"],
        pairs=[
            (
                "render_vs_missing_var",
                {
                    "label": "render_and_dispatch",
                    "files": {
                        "requests/notif.json": json.dumps([
                            {"method": "POST", "path": "/templates", "body": {"name": "welcome", "src": "<p>Hi ${user}, plan=${plan}</p>"}},
                            {"method": "POST", "path": "/notifications/send", "body": {"tpl": "welcome", "to": "a@ex.com", "ctx": {"user": "Ada", "plan": "pro"}}},
                            {"method": "GET", "path": "/notifications"},
                        ])
                    },
                    "env": {"MAIL_GATEWAY_URL": f"{base_url}/send"},
                    "http_routes": {"/send": (202, {"Content-Type": "application/json"}, b'{"sent":true}')},
                },
                {
                    "label": "bad_mako_syntax_422",
                    "files": {
                        "requests/notif.json": json.dumps([
                            {"method": "POST", "path": "/templates", "body": {"name": "welcome", "src": "<p>Hi ${1 / 0}</p>"}},
                            {"method": "POST", "path": "/notifications/send", "body": {"tpl": "welcome", "to": "a@ex.com", "ctx": {}}},
                            {"method": "GET", "path": "/notifications"},
                        ])
                    },
                    "env": {"MAIL_GATEWAY_URL": f"{base_url}/send"},
                    "http_routes": {"/send": (202, {"Content-Type": "application/json"}, b'{"sent":true}')},
                },
            ),
            (
                "throttled_vs_override",
                {
                    "label": "gateway_429_throttled",
                    "files": {
                        "requests/notif.json": json.dumps([
                            {"method": "POST", "path": "/templates", "body": {"name": "alert", "src": "<b>${msg}</b>"}},
                            {"method": "POST", "path": "/notifications/send", "body": {"tpl": "alert", "to": "ops@ex.com", "ctx": {"msg": "cpu"}}},
                            {"method": "GET", "path": "/notifications"},
                        ])
                    },
                    "env": {"MAIL_GATEWAY_URL": f"{base_url}/send"},
                    "http_routes": {"/send": (429, {"Content-Type": "application/json"}, b'{"err":"rate_limit"}')},
                },
                {
                    "label": "template_override_and_send",
                    "files": {
                        "requests/notif.json": json.dumps([
                            {"method": "POST", "path": "/templates", "body": {"name": "alert", "src": "<b>${msg}</b>"}},
                            {"method": "POST", "path": "/templates", "body": {"name": "alert", "src": "<i>${msg}!</i>"}},
                            {"method": "POST", "path": "/notifications/send", "body": {"tpl": "alert", "to": "ops@ex.com", "ctx": {"msg": "cpu"}}},
                            {"method": "GET", "path": "/notifications"},
                        ])
                    },
                    "env": {"MAIL_GATEWAY_URL": f"{base_url}/send"},
                    "http_routes": {"/send": (202, {"Content-Type": "application/json"}, b'{"sent":true}')},
                },
            ),
        ],
        features=["mako", "markupsafe", "sqlite3", "http-io", "fs-io", "env-io", "time-io"],
    )

    # -----------------------------------------------------------------------
    # 21. starlette_catalog_marshmallow (Starlette + Marshmallow + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="starlette_catalog_marshmallow",
        framework="starlette",
        oss_repos=["encode__starlette", "agronholm__anyio", "marshmallow-code__marshmallow"],
        files={
            **starlette_pkg,
            **marshmallow_pkg,
            "services/asgi_driver.py": _ASGI_DISPATCH_HELPER,
            "schemas/product.py": '''from marshmallow import Schema, fields, validate

class ProductSchema(Schema):
    sku = fields.Str(required=True, validate=validate.Length(min=2, max=24))
    category = fields.Str(required=True, validate=validate.OneOf(["books", "hardware", "saas"]))
    price_cents = fields.Int(required=True, validate=validate.Range(min=100, max=1000000))
''',
            "routes/catalog.py": '''import sqlite3
from marshmallow import ValidationError
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from schemas.product import ProductSchema

def build_app(discount_pct: int):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE products (id INTEGER PRIMARY KEY AUTOINCREMENT, sku TEXT UNIQUE, category TEXT, price_cents INTEGER)")
    schema = ProductSchema()

    async def create_prod(request):
        raw = await request.json()
        try:
            clean = schema.load(raw)
        except ValidationError as exc:
            return JSONResponse({"error": "validation_error", "messages": exc.messages}, status_code=422)
        cur = db.execute("INSERT INTO products (sku, category, price_cents) VALUES (?, ?, ?)", (clean["sku"], clean["category"], clean["price_cents"]))
        db.commit()
        return JSONResponse({"id": cur.lastrowid, "sku": clean["sku"]}, status_code=201)

    async def patch_price(request):
        pid = int(request.path_params["pid"])
        d = await request.json()
        if int(d["price_cents"]) < 100:
            return JSONResponse({"error": "price_too_low"}, status_code=422)
        cur = db.execute("UPDATE products SET price_cents = ? WHERE id = ?", (int(d["price_cents"]), pid))
        db.commit()
        if cur.rowcount == 0:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return JSONResponse({"id": pid, "price_cents": int(d["price_cents"])})

    async def list_prods(request):
        cat = request.query_params.get("category")
        if cat:
            rows = db.execute("SELECT id, sku, category, price_cents FROM products WHERE category = ? ORDER BY id", (cat,)).fetchall()
        else:
            rows = db.execute("SELECT id, sku, category, price_cents FROM products ORDER BY id").fetchall()
        items = [{"id": r[0], "sku": r[1], "category": r[2], "final_cents": (r[3] * (100 - discount_pct)) // 100} for r in rows]
        return JSONResponse({"products": items})

    async def delete_prod(request):
        pid = int(request.path_params["pid"])
        cur = db.execute("DELETE FROM products WHERE id = ?", (pid,))
        db.commit()
        if cur.rowcount == 0:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return JSONResponse({"deleted": pid})

    app = Starlette(routes=[
        Route("/products", create_prod, methods=["POST"]),
        Route("/products", list_prods, methods=["GET"]),
        Route("/products/{pid:int}/price", patch_price, methods=["PATCH"]),
        Route("/products/{pid:int}", delete_prod, methods=["DELETE"]),
    ])
    return app, db
''',
            "app.py": '''import json
import os
from routes.catalog import build_app
from services.asgi_driver import dispatch_asgi

async def run(batch_path: str):
    disc = int(os.getenv("CATALOG_DISCOUNT_PCT", "0"))
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(disc)
    resps = [{"status": r["status"], "body": r["body"]} for r in [await dispatch_asgi(app, s["method"], s["path"], s.get("body"), query_string=s.get("qs", "")) for s in reqs]]
    return {"responses": resps}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/catalog.json"],
        pairs=[
            (
                "crud_vs_negative_price",
                {
                    "label": "catalog_crud_ok",
                    "files": {
                        "requests/catalog.json": json.dumps([
                            {"method": "POST", "path": "/products", "body": {"sku": "BK-1", "category": "books", "price_cents": 2000}},
                            {"method": "PATCH", "path": "/products/1/price", "body": {"price_cents": 2500}},
                            {"method": "GET", "path": "/products", "qs": "category=books"},
                            {"method": "DELETE", "path": "/products/1"},
                        ])
                    },
                    "env": {"CATALOG_DISCOUNT_PCT": "0"},
                },
                {
                    "label": "negative_price_422",
                    "files": {
                        "requests/catalog.json": json.dumps([
                            {"method": "POST", "path": "/products", "body": {"sku": "BK-1", "category": "books", "price_cents": -50}},
                            {"method": "PATCH", "path": "/products/1/price", "body": {"price_cents": 2500}},
                            {"method": "GET", "path": "/products", "qs": "category=books"},
                            {"method": "DELETE", "path": "/products/1"},
                        ])
                    },
                    "env": {"CATALOG_DISCOUNT_PCT": "0"},
                },
            ),
            (
                "discount_vs_full_price",
                {
                    "label": "promo_discount_20pct",
                    "files": {
                        "requests/catalog.json": json.dumps([
                            {"method": "POST", "path": "/products", "body": {"sku": "HW-9", "category": "hardware", "price_cents": 10000}},
                            {"method": "POST", "path": "/products", "body": {"sku": "SA-1", "category": "saas", "price_cents": 5000}},
                            {"method": "GET", "path": "/products"},
                            {"method": "DELETE", "path": "/products/99"},
                        ])
                    },
                    "env": {"CATALOG_DISCOUNT_PCT": "20"},
                },
                {
                    "label": "no_discount_full_price",
                    "files": {
                        "requests/catalog.json": json.dumps([
                            {"method": "POST", "path": "/products", "body": {"sku": "HW-9", "category": "hardware", "price_cents": 10000}},
                            {"method": "POST", "path": "/products", "body": {"sku": "SA-1", "category": "saas", "price_cents": 5000}},
                            {"method": "GET", "path": "/products"},
                            {"method": "DELETE", "path": "/products/99"},
                        ])
                    },
                    "env": {"CATALOG_DISCOUNT_PCT": "0"},
                },
            ),
        ],
        features=["starlette", "asgi", "marshmallow", "sqlite3", "fs-io", "env-io"],
    )

    # -----------------------------------------------------------------------
    # 22. starlette_leads_cerberus (Starlette + Cerberus + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="starlette_leads_cerberus",
        framework="starlette",
        oss_repos=["encode__starlette", "agronholm__anyio", "pyeve__cerberus"],
        files={
            **starlette_pkg,
            **cerberus_pkg,
            "services/asgi_driver.py": _ASGI_DISPATCH_HELPER,
            "routes/leads.py": '''import sqlite3
from cerberus import Validator
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

LEAD_VALIDATOR = Validator({
    "email": {"type": "string", "regex": r"^[^@]+@[^@]+\\.[^@]+$", "required": True},
    "company": {"type": "string", "minlength": 2, "required": True},
    "seats": {"type": "integer", "min": 1, "max": 5000, "required": True},
})

def build_app(crm_url: str, opener):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE leads (id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT UNIQUE, company TEXT, seats INTEGER, stage TEXT)")

    async def ingest_lead(request):
        raw = await request.json()
        if not LEAD_VALIDATOR.validate(raw):
            return JSONResponse({"error": "validation_error", "details": LEAD_VALIDATOR.errors}, status_code=422)
        d = LEAD_VALIDATOR.document
        exists = db.execute("SELECT id FROM leads WHERE email = ?", (d["email"],)).fetchone()
        if exists:
            return JSONResponse({"error": "duplicate_email", "existing_id": exists[0]}, status_code=409)
        cur = db.execute("INSERT INTO leads (email, company, seats, stage) VALUES (?, ?, ?, ?)", (d["email"], d["company"], d["seats"], "new"))
        db.commit()
        return JSONResponse({"id": cur.lastrowid, "stage": "new"}, status_code=201)

    async def qualify_lead(request):
        lid = int(request.path_params["lid"])
        row = db.execute("SELECT email, company, seats FROM leads WHERE id = ?", (lid,)).fetchone()
        if not row:
            return JSONResponse({"error": "not_found"}, status_code=404)
        st = opener(crm_url, {"email": row[0], "company": row[1], "seats": row[2]})
        next_stage = "qualified" if st < 500 else "sync_queued"
        db.execute("UPDATE leads SET stage = ? WHERE id = ?", (next_stage, lid))
        db.commit()
        return JSONResponse({"id": lid, "stage": next_stage, "crm_status": st})

    async def list_leads(request):
        rows = db.execute("SELECT id, email, company, stage FROM leads ORDER BY id").fetchall()
        return JSONResponse({"leads": [{"id": r[0], "email": r[1], "company": r[2], "stage": r[3]} for r in rows]})

    app = Starlette(routes=[
        Route("/leads", ingest_lead, methods=["POST"]),
        Route("/leads", list_leads, methods=["GET"]),
        Route("/leads/{lid:int}/qualify", qualify_lead, methods=["PATCH"]),
    ])
    return app, db
''',
            "app.py": '''import json
import os
import urllib.error
import urllib.request
from routes.leads import build_app
from services.asgi_driver import dispatch_asgi

def _sync_crm(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)

async def run(batch_path: str):
    crm_url = os.getenv("CRM_WEBHOOK_URL", "http://127.0.0.1/crm")
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(crm_url, _sync_crm)
    resps = [{"status": r["status"], "body": r["body"]} for r in [await dispatch_asgi(app, s["method"], s["path"], s.get("body")) for s in reqs]]
    return {"responses": resps}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/leads.json"],
        pairs=[
            (
                "qualify_vs_invalid_email",
                {
                    "label": "qualify_and_sync",
                    "files": {
                        "requests/leads.json": json.dumps([
                            {"method": "POST", "path": "/leads", "body": {"email": "cto@acme.io", "company": "Acme", "seats": 50}},
                            {"method": "PATCH", "path": "/leads/1/qualify"},
                            {"method": "GET", "path": "/leads"},
                        ])
                    },
                    "env": {"CRM_WEBHOOK_URL": f"{base_url}/crm"},
                    "http_routes": {"/crm": (200, {"Content-Type": "application/json"}, b'{"synced":true}')},
                },
                {
                    "label": "invalid_lead_422",
                    "files": {
                        "requests/leads.json": json.dumps([
                            {"method": "POST", "path": "/leads", "body": {"email": "not-an-email", "company": "Acme", "seats": 50}},
                            {"method": "PATCH", "path": "/leads/1/qualify"},
                            {"method": "GET", "path": "/leads"},
                        ])
                    },
                    "env": {"CRM_WEBHOOK_URL": f"{base_url}/crm"},
                    "http_routes": {"/crm": (200, {"Content-Type": "application/json"}, b'{"synced":true}')},
                },
            ),
            (
                "dup_email_vs_crm_503",
                {
                    "label": "duplicate_email_409",
                    "files": {
                        "requests/leads.json": json.dumps([
                            {"method": "POST", "path": "/leads", "body": {"email": "vp@beta.io", "company": "Beta", "seats": 20}},
                            {"method": "POST", "path": "/leads", "body": {"email": "vp@beta.io", "company": "Beta", "seats": 25}},
                            {"method": "PATCH", "path": "/leads/1/qualify"},
                            {"method": "GET", "path": "/leads"},
                        ])
                    },
                    "env": {"CRM_WEBHOOK_URL": f"{base_url}/crm"},
                    "http_routes": {"/crm": (200, {"Content-Type": "application/json"}, b'{"synced":true}')},
                },
                {
                    "label": "crm_503_sync_queued",
                    "files": {
                        "requests/leads.json": json.dumps([
                            {"method": "POST", "path": "/leads", "body": {"email": "vp@beta.io", "company": "Beta", "seats": 20}},
                            {"method": "POST", "path": "/leads", "body": {"email": "eng@beta.io", "company": "Beta", "seats": 25}},
                            {"method": "PATCH", "path": "/leads/1/qualify"},
                            {"method": "GET", "path": "/leads"},
                        ])
                    },
                    "env": {"CRM_WEBHOOK_URL": f"{base_url}/crm"},
                    "http_routes": {"/crm": (503, {"Content-Type": "application/json"}, b'{"err":"crm_down"}')},
                },
            ),
        ],
        features=["starlette", "asgi", "cerberus", "sqlite3", "http-io", "fs-io", "env-io"],
    )

    # -----------------------------------------------------------------------
    # 23. starlette_subscriptions_chevron (Starlette ASGI + Chevron + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="starlette_subscriptions_chevron",
        framework="starlette",
        oss_repos=["encode__starlette", "agronholm__anyio", "noahmorrison__chevron"],
        files={
            **starlette_pkg,
            **chevron_pkg,
            "services/asgi_driver.py": _ASGI_DISPATCH_HELPER,
            "routes/billing.py": '''import sqlite3
import chevron
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

def build_app(charge_url: str, opener):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE plans (id TEXT PRIMARY KEY, price_cents INTEGER)")
    db.execute("CREATE TABLE subs (id INTEGER PRIMARY KEY AUTOINCREMENT, org TEXT, plan_id TEXT, status TEXT)")

    async def create_plan(request):
        d = await request.json()
        db.execute("INSERT INTO plans (id, price_cents) VALUES (?, ?)", (d["id"], int(d["price_cents"])))
        db.commit()
        return JSONResponse({"id": d["id"], "price_cents": int(d["price_cents"])}, status_code=201)

    async def create_sub(request):
        d = await request.json()
        plan = db.execute("SELECT price_cents FROM plans WHERE id = ?", (d["plan_id"],)).fetchone()
        if not plan:
            return JSONResponse({"error": "plan_not_found"}, status_code=404)
        cur = db.execute("INSERT INTO subs (org, plan_id, status) VALUES (?, ?, ?)", (d["org"], d["plan_id"], "active"))
        db.commit()
        return JSONResponse({"id": cur.lastrowid, "plan": d["plan_id"], "status": "active"}, status_code=201)

    async def upgrade_sub(request):
        sid = int(request.path_params["sid"])
        d = await request.json()
        sub = db.execute("SELECT org, plan_id, status FROM subs WHERE id = ?", (sid,)).fetchone()
        new_plan = db.execute("SELECT price_cents FROM plans WHERE id = ?", (d["plan_id"],)).fetchone()
        if not sub or not new_plan:
            return JSONResponse({"error": "sub_or_plan_not_found"}, status_code=404)
        st = opener(charge_url, {"sub_id": sid, "amount_cents": new_plan[0]})
        if st >= 400:
            return JSONResponse({"error": "payment_declined"}, status_code=402)
        db.execute("UPDATE subs SET plan_id = ? WHERE id = ?", (d["plan_id"], sid))
        db.commit()
        receipt = chevron.render("Receipt for {{org}}: upgraded to {{plan}} ({{cents}}c)", {"org": sub[0], "plan": d["plan_id"], "cents": new_plan[0]})
        with open(f"receipt_sub_{sid}.txt", "w", encoding="utf-8") as fh:
            fh.write(receipt)
        return JSONResponse({"id": sid, "plan": d["plan_id"], "receipt": receipt})

    async def cancel_sub(request):
        sid = int(request.path_params["sid"])
        sub = db.execute("SELECT status FROM subs WHERE id = ?", (sid,)).fetchone()
        if not sub:
            return JSONResponse({"error": "not_found"}, status_code=404)
        if sub[0] == "cancelled":
            return JSONResponse({"error": "already_cancelled"}, status_code=409)
        db.execute("UPDATE subs SET status = ? WHERE id = ?", ("cancelled", sid))
        db.commit()
        return JSONResponse({"id": sid, "status": "cancelled"})

    async def get_sub(request):
        sid = int(request.path_params["sid"])
        row = db.execute("SELECT id, org, plan_id, status FROM subs WHERE id = ?", (sid,)).fetchone()
        if not row:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return JSONResponse({"id": row[0], "org": row[1], "plan": row[2], "status": row[3]})

    app = Starlette(routes=[
        Route("/plans", create_plan, methods=["POST"]),
        Route("/subscriptions", create_sub, methods=["POST"]),
        Route("/subscriptions/{sid:int}/upgrade", upgrade_sub, methods=["POST"]),
        Route("/subscriptions/{sid:int}/cancel", cancel_sub, methods=["POST"]),
        Route("/subscriptions/{sid:int}", get_sub, methods=["GET"]),
    ])
    return app, db
''',
            "app.py": '''import json
import os
import urllib.error
import urllib.request
from routes.billing import build_app
from services.asgi_driver import dispatch_asgi

def _charge(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)

async def run(batch_path: str):
    charge_url = os.getenv("BILLING_CHARGE_URL", "http://127.0.0.1/charge")
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(charge_url, _charge)
    resps = [{"status": r["status"], "body": r["body"]} for r in [await dispatch_asgi(app, s["method"], s["path"], s.get("body")) for s in reqs]]
    return {"responses": resps}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/billing.json"],
        pairs=[
            (
                "upgrade_vs_missing_plan",
                {
                    "label": "upgrade_and_cancel",
                    "files": {
                        "requests/billing.json": json.dumps([
                            {"method": "POST", "path": "/plans", "body": {"id": "starter", "price_cents": 1000}},
                            {"method": "POST", "path": "/plans", "body": {"id": "pro", "price_cents": 5000}},
                            {"method": "POST", "path": "/subscriptions", "body": {"org": "acme", "plan_id": "starter"}},
                            {"method": "POST", "path": "/subscriptions/1/upgrade", "body": {"plan_id": "pro"}},
                            {"method": "POST", "path": "/subscriptions/1/cancel"},
                            {"method": "GET", "path": "/subscriptions/1"},
                        ])
                    },
                    "env": {"BILLING_CHARGE_URL": f"{base_url}/charge"},
                    "http_routes": {"/charge": (200, {"Content-Type": "application/json"}, b'{"paid":true}')},
                },
                {
                    "label": "missing_plan_404",
                    "files": {
                        "requests/billing.json": json.dumps([
                            {"method": "POST", "path": "/plans", "body": {"id": "starter", "price_cents": 1000}},
                            {"method": "POST", "path": "/subscriptions", "body": {"org": "acme", "plan_id": "starter"}},
                            {"method": "POST", "path": "/subscriptions/1/upgrade", "body": {"plan_id": "enterprise"}},
                            {"method": "GET", "path": "/subscriptions/1"},
                        ])
                    },
                    "env": {"BILLING_CHARGE_URL": f"{base_url}/charge"},
                    "http_routes": {"/charge": (200, {"Content-Type": "application/json"}, b'{"paid":true}')},
                },
            ),
            (
                "declined_vs_double_cancel",
                {
                    "label": "charge_declined_402",
                    "files": {
                        "requests/billing.json": json.dumps([
                            {"method": "POST", "path": "/plans", "body": {"id": "starter", "price_cents": 1000}},
                            {"method": "POST", "path": "/plans", "body": {"id": "pro", "price_cents": 5000}},
                            {"method": "POST", "path": "/subscriptions", "body": {"org": "beta", "plan_id": "starter"}},
                            {"method": "POST", "path": "/subscriptions/1/upgrade", "body": {"plan_id": "pro"}},
                            {"method": "GET", "path": "/subscriptions/1"},
                        ])
                    },
                    "env": {"BILLING_CHARGE_URL": f"{base_url}/charge"},
                    "http_routes": {"/charge": (402, {"Content-Type": "application/json"}, b'{"err":"declined"}')},
                },
                {
                    "label": "double_cancel_409",
                    "files": {
                        "requests/billing.json": json.dumps([
                            {"method": "POST", "path": "/plans", "body": {"id": "starter", "price_cents": 1000}},
                            {"method": "POST", "path": "/subscriptions", "body": {"org": "beta", "plan_id": "starter"}},
                            {"method": "POST", "path": "/subscriptions/1/cancel"},
                            {"method": "POST", "path": "/subscriptions/1/cancel"},
                            {"method": "GET", "path": "/subscriptions/1"},
                        ])
                    },
                    "env": {"BILLING_CHARGE_URL": f"{base_url}/charge"},
                    "http_routes": {"/charge": (200, {"Content-Type": "application/json"}, b'{"paid":true}')},
                },
            ),
        ],
        features=["starlette", "asgi", "chevron", "sqlite3", "http-io", "fs-io", "env-io"],
    )

    # -----------------------------------------------------------------------
    # 24. bottle_incidents_pybreaker (Bottle + PyBreaker + Cachetools + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="bottle_incidents_pybreaker",
        framework="bottle",
        oss_repos=["bottlepy__bottle", "danielfm__pybreaker", "tkem__cachetools"],
        files={
            **bottle_pkg,
            **pybreaker_pkg,
            **cachetools_pkg,
            "services/wsgi_driver.py": _WSGI_DISPATCH_HELPER,
            "routes/incidents.py": '''import json
import sqlite3
from bottle import Bottle, request, response
from cachetools import LRUCache
import pybreaker

def build_app(pager_url: str, opener):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE incidents (id INTEGER PRIMARY KEY AUTOINCREMENT, service TEXT, severity TEXT, status TEXT)")
    breaker = pybreaker.CircuitBreaker(fail_max=2, reset_timeout=60)
    dedup = LRUCache(maxsize=64)
    app = Bottle()

    @app.post("/incidents")
    def open_incident():
        d = json.loads(request.body.read().decode("utf-8"))
        key = f"{d['service']}:{d['title']}"
        if key in dedup:
            response.status = 200
            return json.dumps({"dedup": True, "incident_id": dedup[key]})
        cur = db.execute("INSERT INTO incidents (service, severity, status) VALUES (?, ?, ?)", (d["service"], d["severity"], "triggered"))
        iid = cur.lastrowid
        db.commit()
        dedup[key] = iid
        def _page():
            st = opener(pager_url, {"incident_id": iid, "severity": d["severity"]})
            if st >= 500:
                raise RuntimeError(f"pager_{st}")
            return st
        try:
            st = breaker.call(_page)
            response.status = 201
            return json.dumps({"id": iid, "paged": st, "breaker": breaker.current_state})
        except pybreaker.CircuitBreakerError:
            response.status = 503
            return json.dumps({"id": iid, "error": "pager_circuit_open", "breaker": breaker.current_state})
        except RuntimeError:
            response.status = 502
            return json.dumps({"id": iid, "error": "pager_failed", "breaker": breaker.current_state})

    @app.route("/incidents/<iid:int>/ack", method="PATCH")
    def ack_incident(iid):
        row = db.execute("SELECT status FROM incidents WHERE id = ?", (iid,)).fetchone()
        if not row:
            response.status = 404
            return json.dumps({"error": "not_found"})
        if row[0] == "acked":
            response.status = 409
            return json.dumps({"error": "already_acked"})
        db.execute("UPDATE incidents SET status = ? WHERE id = ?", ("acked", iid))
        db.commit()
        return json.dumps({"id": iid, "status": "acked"})

    @app.get("/incidents")
    def list_incidents():
        rows = db.execute("SELECT id, service, severity, status FROM incidents ORDER BY id").fetchall()
        return json.dumps({"incidents": [{"id": r[0], "service": r[1], "severity": r[2], "status": r[3]} for r in rows]})

    return app, db
''',
            "app.py": '''import json
import os
import urllib.error
import urllib.request
from routes.incidents import build_app
from services.wsgi_driver import dispatch_wsgi

def _call_pager(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)

def run(batch_path: str):
    pager_url = os.getenv("INCIDENT_PAGER_URL", "http://127.0.0.1/page")
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(pager_url, _call_pager)
    resps = [{"status": r["status"], "body": r["body"]} for r in (dispatch_wsgi(app, s["method"], s["path"], s.get("body")) for s in reqs)]
    return {"responses": resps}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/incidents.json"],
        pairs=[
            (
                "ack_vs_breaker_open",
                {
                    "label": "ack_incident_ok",
                    "files": {
                        "requests/incidents.json": json.dumps([
                            {"method": "POST", "path": "/incidents", "body": {"service": "api", "title": "oom", "severity": "sev1"}},
                            {"method": "POST", "path": "/incidents", "body": {"service": "api", "title": "oom", "severity": "sev1"}},
                            {"method": "PATCH", "path": "/incidents/1/ack"},
                            {"method": "GET", "path": "/incidents"},
                        ])
                    },
                    "env": {"INCIDENT_PAGER_URL": f"{base_url}/page"},
                    "http_routes": {"/page": (202, {"Content-Type": "application/json"}, b'{"paged":true}')},
                },
                {
                    "label": "pager_503_opens_breaker",
                    "files": {
                        "requests/incidents.json": json.dumps([
                            {"method": "POST", "path": "/incidents", "body": {"service": "api", "title": "oom", "severity": "sev1"}},
                            {"method": "POST", "path": "/incidents", "body": {"service": "db", "title": "disk", "severity": "sev1"}},
                            {"method": "POST", "path": "/incidents", "body": {"service": "web", "title": "cpu", "severity": "sev2"}},
                            {"method": "GET", "path": "/incidents"},
                        ])
                    },
                    "env": {"INCIDENT_PAGER_URL": f"{base_url}/page"},
                    "http_routes": {"/page": (503, {"Content-Type": "application/json"}, b'{"err":"down"}')},
                },
            ),
            (
                "double_ack_vs_two_incidents",
                {
                    "label": "duplicate_ack_409",
                    "files": {
                        "requests/incidents.json": json.dumps([
                            {"method": "POST", "path": "/incidents", "body": {"service": "auth", "title": "500s", "severity": "sev1"}},
                            {"method": "PATCH", "path": "/incidents/1/ack"},
                            {"method": "PATCH", "path": "/incidents/1/ack"},
                            {"method": "GET", "path": "/incidents"},
                        ])
                    },
                    "env": {"INCIDENT_PAGER_URL": f"{base_url}/page"},
                    "http_routes": {"/page": (202, {"Content-Type": "application/json"}, b'{"paged":true}')},
                },
                {
                    "label": "two_distinct_incidents",
                    "files": {
                        "requests/incidents.json": json.dumps([
                            {"method": "POST", "path": "/incidents", "body": {"service": "auth", "title": "500s", "severity": "sev1"}},
                            {"method": "POST", "path": "/incidents", "body": {"service": "billing", "title": "lag", "severity": "sev2"}},
                            {"method": "PATCH", "path": "/incidents/1/ack"},
                            {"method": "GET", "path": "/incidents"},
                        ])
                    },
                    "env": {"INCIDENT_PAGER_URL": f"{base_url}/page"},
                    "http_routes": {"/page": (202, {"Content-Type": "application/json"}, b'{"paged":true}')},
                },
            ),
        ],
        features=["bottle", "pybreaker", "cachetools", "sqlite3", "http-io", "fs-io", "env-io"],
    )

    # -----------------------------------------------------------------------
    # 25. starlette_bookings_tinydb (Starlette + TinyDB + Slugify)
    # -----------------------------------------------------------------------
    _add_app(
        slug="starlette_bookings_tinydb",
        framework="starlette",
        oss_repos=["encode__starlette", "agronholm__anyio", "msiemens__tinydb", "un33k__python-slugify"],
        files={
            **starlette_pkg,
            **tinydb_pkg,
            **slugify_pkg,
            "services/asgi_driver.py": _ASGI_DISPATCH_HELPER,
            "routes/bookings.py": '''from slugify import slugify
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from tinydb import Query, TinyDB
from tinydb.storages import MemoryStorage

def build_app():
    tdb = TinyDB(storage=MemoryStorage)
    rooms = tdb.table("rooms")
    bookings = tdb.table("bookings")
    Q = Query()

    async def create_room(request):
        d = await request.json()
        slug = slugify(d["name"])
        rooms.insert({"slug": slug, "name": d["name"], "capacity": int(d["capacity"])})
        return JSONResponse({"slug": slug}, status_code=201)

    async def create_booking(request):
        d = await request.json()
        rslug = d["room"]
        if not rooms.get(Q.slug == rslug):
            return JSONResponse({"error": "room_not_found"}, status_code=404)
        start, end = int(d["start"]), int(d["end"])
        existing = bookings.search(Q.room == rslug)
        for b in existing:
            if not (end <= b["start"] or start >= b["end"]):
                return JSONResponse({"error": "slot_conflict", "conflict_id": b.doc_id}, status_code=409)
        bid = bookings.insert({"room": rslug, "guest": d["guest"], "start": start, "end": end})
        return JSONResponse({"id": bid, "room": rslug, "start": start, "end": end}, status_code=201)

    async def cancel_booking(request):
        bid = int(request.path_params["bid"])
        if not bookings.get(doc_id=bid):
            return JSONResponse({"error": "booking_not_found"}, status_code=404)
        bookings.remove(doc_ids=[bid])
        return JSONResponse({"cancelled": bid})

    async def list_bookings(request):
        rows = sorted(bookings.all(), key=lambda x: (x["room"], x["start"]))
        return JSONResponse({"bookings": rows})

    app = Starlette(routes=[
        Route("/rooms", create_room, methods=["POST"]),
        Route("/bookings", create_booking, methods=["POST"]),
        Route("/bookings", list_bookings, methods=["GET"]),
        Route("/bookings/{bid:int}", cancel_booking, methods=["DELETE"]),
    ])
    return app, bookings
''',
            "app.py": '''import json
from routes.bookings import build_app
from services.asgi_driver import dispatch_asgi

async def run(batch_path: str):
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, bookings = build_app()
    resps = [{"status": r["status"], "body": r["body"]} for r in [await dispatch_asgi(app, s["method"], s["path"], s.get("body")) for s in reqs]]
    with open("bookings_dump.json", "w", encoding="utf-8") as fh:
        fh.write(json.dumps(sorted(bookings.all(), key=lambda x: x["start"])))
    return {"responses": resps, "active_bookings": len(bookings.all())}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/bookings.json"],
        pairs=[
            (
                "disjoint_vs_conflict_slots",
                {
                    "label": "non_overlapping_bookings",
                    "files": {
                        "requests/bookings.json": json.dumps([
                            {"method": "POST", "path": "/rooms", "body": {"name": "Board Room A", "capacity": 12}},
                            {"method": "POST", "path": "/bookings", "body": {"room": "board-room-a", "guest": "alice", "start": 9, "end": 11}},
                            {"method": "POST", "path": "/bookings", "body": {"room": "board-room-a", "guest": "bob", "start": 11, "end": 13}},
                            {"method": "GET", "path": "/bookings"},
                        ])
                    },
                    "env": {},
                },
                {
                    "label": "slot_conflict_409",
                    "files": {
                        "requests/bookings.json": json.dumps([
                            {"method": "POST", "path": "/rooms", "body": {"name": "Board Room A", "capacity": 12}},
                            {"method": "POST", "path": "/bookings", "body": {"room": "board-room-a", "guest": "alice", "start": 9, "end": 11}},
                            {"method": "POST", "path": "/bookings", "body": {"room": "board-room-a", "guest": "bob", "start": 10, "end": 12}},
                            {"method": "GET", "path": "/bookings"},
                        ])
                    },
                    "env": {},
                },
            ),
            (
                "cancel_frees_vs_missing_room",
                {
                    "label": "cancel_frees_slot",
                    "files": {
                        "requests/bookings.json": json.dumps([
                            {"method": "POST", "path": "/rooms", "body": {"name": "Pod 1", "capacity": 4}},
                            {"method": "POST", "path": "/bookings", "body": {"room": "pod-1", "guest": "eve", "start": 14, "end": 16}},
                            {"method": "DELETE", "path": "/bookings/1"},
                            {"method": "POST", "path": "/bookings", "body": {"room": "pod-1", "guest": "dan", "start": 14, "end": 16}},
                            {"method": "GET", "path": "/bookings"},
                        ])
                    },
                    "env": {},
                },
                {
                    "label": "missing_room_404",
                    "files": {
                        "requests/bookings.json": json.dumps([
                            {"method": "POST", "path": "/rooms", "body": {"name": "Pod 1", "capacity": 4}},
                            {"method": "POST", "path": "/bookings", "body": {"room": "pod-99", "guest": "eve", "start": 14, "end": 16}},
                            {"method": "DELETE", "path": "/bookings/1"},
                            {"method": "GET", "path": "/bookings"},
                        ])
                    },
                    "env": {},
                },
            ),
        ],
        features=["starlette", "asgi", "tinydb", "slugify", "fs-io"],
    )

    # -----------------------------------------------------------------------
    # 26. bottle_releases_dotenv (Bottle + python-dotenv + PyOTP + sqlite3)
    # -----------------------------------------------------------------------
    _add_app(
        slug="bottle_releases_dotenv",
        framework="bottle",
        oss_repos=["bottlepy__bottle", "theskumar__python-dotenv", "pyauth__pyotp"],
        files={
            **bottle_pkg,
            **dotenv_pkg,
            **pyotp_pkg,
            "services/wsgi_driver.py": _WSGI_DISPATCH_HELPER,
            "routes/releases.py": '''import json
import os
import sqlite3
from bottle import Bottle, request, response
from dotenv import dotenv_values
import pyotp

def build_app(env_file: str, otp_secret: str, fixed_ts: int, freeze: bool, deploy_url: str, opener):
    base_vars = dict(dotenv_values(env_file, interpolate=False)) if os.path.exists(env_file) else {"CLUSTER": "default"}
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE releases (id INTEGER PRIMARY KEY AUTOINCREMENT, sha TEXT, approved INTEGER, promoted INTEGER)")
    app = Bottle()

    @app.post("/releases")
    def create_rel():
        d = json.loads(request.body.read().decode("utf-8"))
        cur = db.execute("INSERT INTO releases (sha, approved, promoted) VALUES (?, 0, 0)", (d["sha"],))
        db.commit()
        response.status = 201
        return json.dumps({"id": cur.lastrowid, "sha": d["sha"]})

    @app.get("/releases")
    def list_rels():
        rows = db.execute("SELECT id, sha, approved, promoted FROM releases ORDER BY id").fetchall()
        return json.dumps({"releases": [{"id": r[0], "sha": r[1], "approved": bool(r[2]), "promoted": bool(r[3])} for r in rows]})

    @app.post("/releases/<rid:int>/approve")
    def approve_rel(rid):
        code = request.headers.get("X-OTP-Code", "")
        if not pyotp.TOTP(otp_secret).verify(code, for_time=fixed_ts, valid_window=0):
            response.status = 403
            return json.dumps({"error": "invalid_approver_otp"})
        cur = db.execute("UPDATE releases SET approved = 1 WHERE id = ?", (rid,))
        db.commit()
        if cur.rowcount == 0:
            response.status = 404
            return json.dumps({"error": "not_found"})
        return json.dumps({"id": rid, "approved": True})

    @app.post("/releases/<rid:int>/promote")
    def promote_rel(rid):
        if freeze:
            response.status = 423
            return json.dumps({"error": "release_freeze_active"})
        row = db.execute("SELECT sha, approved FROM releases WHERE id = ?", (rid,)).fetchone()
        if not row:
            response.status = 404
            return json.dumps({"error": "not_found"})
        if not row[1]:
            response.status = 409
            return json.dumps({"error": "approval_required"})
        st = opener(deploy_url, {"release_id": rid, "sha": row[0], "cluster": base_vars.get("CLUSTER", "default")})
        if st >= 500:
            response.status = 503
            return json.dumps({"error": "deploy_aborted"})
        db.execute("UPDATE releases SET promoted = 1 WHERE id = ?", (rid,))
        db.commit()
        with open(f"release_rel_{rid}.env", "w", encoding="utf-8") as fh:
            fh.write(f"SHA={row[0]}\\nCLUSTER={base_vars.get('CLUSTER', 'default')}\\n")
        return json.dumps({"id": rid, "promoted": True})

    return app, db
''',
            "app.py": '''import json
import os
import time
import urllib.error
import urllib.request
from routes.releases import build_app
from services.wsgi_driver import dispatch_wsgi

def _deploy(url: str, payload: dict) -> int:
    req = urllib.request.Request(url, data=json.dumps(payload, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return int(resp.status)
    except urllib.error.HTTPError as err:
        return int(err.code)

def run(batch_path: str):
    env_file = os.getenv("DEPLOY_ENV_FILE", "config/deploy.env")
    otp_sec = os.getenv("APPROVER_OTP", "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP")
    freeze = os.getenv("RELEASE_FREEZE", "0") == "1"
    deploy_url = os.getenv("DEPLOY_WEBHOOK_URL", "http://127.0.0.1/deploy")
    ts = int(time.time())
    with open(batch_path, "r", encoding="utf-8") as fh:
        reqs = json.loads(fh.read())
    app, db = build_app(env_file, otp_sec, ts, freeze, deploy_url, _deploy)
    resps = [{"status": r["status"], "body": r["body"]} for r in (dispatch_wsgi(app, s["method"], s["path"], s.get("body"), s.get("headers")) for s in reqs)]
    return {"responses": resps}
''',
        },
        entry_file="app.py",
        entry="run",
        args=["requests/releases.json"],
        pairs=[
            (
                "promote_vs_freeze",
                {
                    "label": "approve_and_promote",
                    "files": {
                        "config/deploy.env": "CLUSTER=prod-eu\n",
                        "requests/releases.json": json.dumps([
                            {"method": "POST", "path": "/releases", "body": {"sha": "abc1234"}},
                            {"method": "POST", "path": "/releases/1/approve", "headers": {"X-OTP-Code": "013015"}},
                            {"method": "POST", "path": "/releases/1/promote"},
                            {"method": "GET", "path": "/releases"},
                        ]),
                    },
                    "env": {"DEPLOY_ENV_FILE": "config/deploy.env", "APPROVER_OTP": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP", "RELEASE_FREEZE": "0", "DEPLOY_WEBHOOK_URL": f"{base_url}/deploy"},
                    "http_routes": {"/deploy": (200, {"Content-Type": "application/json"}, b'{"ok":true}')},
                },
                {
                    "label": "release_freeze_423",
                    "files": {
                        "config/deploy.env": "CLUSTER=prod-eu\n",
                        "requests/releases.json": json.dumps([
                            {"method": "POST", "path": "/releases", "body": {"sha": "abc1234"}},
                            {"method": "POST", "path": "/releases/1/approve", "headers": {"X-OTP-Code": "013015"}},
                            {"method": "POST", "path": "/releases/1/promote"},
                            {"method": "GET", "path": "/releases"},
                        ]),
                    },
                    "env": {"DEPLOY_ENV_FILE": "config/deploy.env", "APPROVER_OTP": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP", "RELEASE_FREEZE": "1", "DEPLOY_WEBHOOK_URL": f"{base_url}/deploy"},
                    "http_routes": {"/deploy": (200, {"Content-Type": "application/json"}, b'{"ok":true}')},
                },
            ),
            (
                "bad_otp_vs_deploy_503",
                {
                    "label": "invalid_approver_otp_403",
                    "files": {
                        "config/deploy.env": "CLUSTER=prod-us\n",
                        "requests/releases.json": json.dumps([
                            {"method": "POST", "path": "/releases", "body": {"sha": "def5678"}},
                            {"method": "POST", "path": "/releases/1/approve", "headers": {"X-OTP-Code": "111111"}},
                            {"method": "POST", "path": "/releases/1/promote"},
                            {"method": "GET", "path": "/releases"},
                        ]),
                    },
                    "env": {"DEPLOY_ENV_FILE": "config/deploy.env", "APPROVER_OTP": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP", "RELEASE_FREEZE": "0", "DEPLOY_WEBHOOK_URL": f"{base_url}/deploy"},
                    "http_routes": {"/deploy": (200, {"Content-Type": "application/json"}, b'{"ok":true}')},
                },
                {
                    "label": "deploy_webhook_503_aborted",
                    "files": {
                        "config/deploy.env": "CLUSTER=prod-us\n",
                        "requests/releases.json": json.dumps([
                            {"method": "POST", "path": "/releases", "body": {"sha": "def5678"}},
                            {"method": "POST", "path": "/releases/1/approve", "headers": {"X-OTP-Code": "013015"}},
                            {"method": "POST", "path": "/releases/1/promote"},
                            {"method": "GET", "path": "/releases"},
                        ]),
                    },
                    "env": {"DEPLOY_ENV_FILE": "config/deploy.env", "APPROVER_OTP": "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP", "RELEASE_FREEZE": "0", "DEPLOY_WEBHOOK_URL": f"{base_url}/deploy"},
                    "http_routes": {"/deploy": (503, {"Content-Type": "application/json"}, b'{"err":"deploy_failed"}')},
                },
            ),
        ],
        features=["bottle", "python-dotenv", "pyotp", "sqlite3", "http-io", "fs-io", "env-io", "time-io"],
    )

    # -----------------------------------------------------------------------
    # 27. cli_migrate_tomli (CLI + Tomli/Tomli-w + SQLite + FS + Webhook)
    # -----------------------------------------------------------------------
    _add_app(
        slug="cli_migrate_tomli",
        framework="cli",
        oss_repos=["hukkin__tomli", "hukkin__tomli-w"],
        files={
            **tomli_pkg,
            "services/db_migrate.py": '''import sqlite3

def apply_migrations(steps: list[dict], target_ver: int) -> dict:
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE schema_migrations (ver INTEGER PRIMARY KEY, name TEXT)")
    applied = []
    for st in sorted(steps, key=lambda x: int(x["version"])):
        ver = int(st["version"])
        if ver > target_ver:
            continue
        db.execute(st["sql"])
        db.execute("INSERT INTO schema_migrations (ver, name) VALUES (?, ?)", (ver, st["name"]))
        applied.append(ver)
    db.commit()
    rows = db.execute("SELECT ver, name FROM schema_migrations ORDER BY ver").fetchall()
    return {"applied": applied, "count": len(rows), "tables": [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()]}
''',
            "app.py": '''import argparse
import json
import os
import urllib.error
import urllib.request
import tomli
import tomli_w
from services.db_migrate import apply_migrations

def run(cli_argv: list[str]):
    parser = argparse.ArgumentParser(prog="db-migrator")
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--target", type=int, default=99)
    parser.add_argument("--report", default="migration_report.toml")
    ns = parser.parse_args(cli_argv)
    notify_url = os.getenv("MIGRATE_NOTIFY_URL", "http://127.0.0.1/migrate")
    with open(ns.manifest, "r", encoding="utf-8") as fh:
        doc = tomli.loads(fh.read())
    res = apply_migrations(doc.get("migrations") or [], ns.target)
    req = urllib.request.Request(notify_url, data=json.dumps(res, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            wh_status = int(resp.status)
    except urllib.error.HTTPError as err:
        wh_status = int(err.code)
    out = {"target": ns.target, "applied": res["applied"], "tables": res["tables"], "webhook_status": wh_status}
    with open(ns.report, "w", encoding="utf-8") as fh:
        fh.write(tomli_w.dumps(out))
    return out
''',
        },
        entry_file="app.py",
        entry="run",
        args=[["--manifest", "migrations.toml", "--target", "2"]],
        pairs=[
            (
                "migrate_full_vs_partial",
                {
                    "label": "target_v2_full",
                    "files": {
                        "migrations.toml": '[[migrations]]\nversion = 1\nname = "users"\nsql = "CREATE TABLE users (id INTEGER PRIMARY KEY)"\n[[migrations]]\nversion = 2\nname = "orders"\nsql = "CREATE TABLE orders (id INTEGER PRIMARY KEY)"\n'
                    },
                    "env": {"MIGRATE_NOTIFY_URL": f"{base_url}/migrate"},
                    "http_routes": {"/migrate": (200, {"Content-Type": "application/json"}, b'{"ok":true}')},
                },
                {
                    "label": "target_v1_partial",
                    "files": {
                        "migrations.toml": '[[migrations]]\nversion = 1\nname = "users"\nsql = "CREATE TABLE users (id INTEGER PRIMARY KEY)"\n[[migrations]]\nversion = 3\nname = "orders"\nsql = "CREATE TABLE orders (id INTEGER PRIMARY KEY)"\n'
                    },
                    "env": {"MIGRATE_NOTIFY_URL": f"{base_url}/migrate"},
                    "http_routes": {"/migrate": (200, {"Content-Type": "application/json"}, b'{"ok":true}')},
                },
            ),
            (
                "webhook_ok_vs_503",
                {
                    "label": "notify_200_ok",
                    "files": {
                        "migrations.toml": '[[migrations]]\nversion = 1\nname = "sessions"\nsql = "CREATE TABLE sessions (id TEXT PRIMARY KEY)"\n'
                    },
                    "env": {"MIGRATE_NOTIFY_URL": f"{base_url}/migrate"},
                    "http_routes": {"/migrate": (200, {"Content-Type": "application/json"}, b'{"ok":true}')},
                },
                {
                    "label": "notify_503_warn",
                    "files": {
                        "migrations.toml": '[[migrations]]\nversion = 1\nname = "sessions"\nsql = "CREATE TABLE sessions (id TEXT PRIMARY KEY)"\n'
                    },
                    "env": {"MIGRATE_NOTIFY_URL": f"{base_url}/migrate"},
                    "http_routes": {"/migrate": (503, {"Content-Type": "application/json"}, b'{"err":"down"}')},
                },
            ),
        ],
        features=["cli", "tomli", "tomli-w", "sqlite3", "http-io", "fs-io", "env-io"],
    )

    # -----------------------------------------------------------------------
    # 28. cli_sync_dotenv (CLI + Dotenv + PyJWT + SQLite + FS + Webhook)
    # -----------------------------------------------------------------------
    _add_app(
        slug="cli_sync_dotenv",
        framework="cli",
        oss_repos=["theskumar__python-dotenv", "jpadilla__pyjwt"],
        files={
            **dotenv_pkg,
            **pyjwt_pkg,
            "services/sync_store.py": '''import sqlite3

def record_sync(env_name: str, keys_count: int, status: int) -> dict:
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE sync_log (env_name TEXT, keys_count INTEGER, status INTEGER)")
    db.execute("INSERT INTO sync_log (env_name, keys_count, status) VALUES (?, ?, ?)", (env_name, keys_count, status))
    db.commit()
    row = db.execute("SELECT env_name, keys_count, status FROM sync_log").fetchone()
    return {"env": row[0], "keys_count": row[1], "status": row[2]}
''',
            "app.py": '''import argparse
import json
import os
import urllib.error
import urllib.request
from dotenv import dotenv_values
import jwt
from services.sync_store import record_sync

def run(cli_argv: list[str]):
    parser = argparse.ArgumentParser(prog="env-sync")
    parser.add_argument("--env-file", required=True)
    parser.add_argument("--profile", required=True)
    ns = parser.parse_args(cli_argv)
    secret = os.getenv("SYNC_JWT_SECRET", "sync-cli-secret-key-32bytes-long")
    sync_url = os.getenv("CONFIG_SYNC_URL", "http://127.0.0.1/cfg-sync")
    vals = dict(dotenv_values(ns.env_file, interpolate=False)) if os.path.exists(ns.env_file) else {}
    tok = jwt.encode({"profile": ns.profile, "keys": sorted(vals.keys())}, secret, algorithm="HS256")
    req = urllib.request.Request(sync_url, data=json.dumps({"profile": ns.profile, "values": vals}, sort_keys=True).encode("utf-8"), headers={"Content-Type": "application/json", "Authorization": "Bearer " + tok}, method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            st = int(resp.status)
    except urllib.error.HTTPError as err:
        st = int(err.code)
    rec = record_sync(ns.profile, len(vals), st)
    with open(f"sync_{ns.profile}.json", "w", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, sort_keys=True))
    return rec
''',
        },
        entry_file="app.py",
        entry="run",
        args=[["--env-file", "prod.env", "--profile", "prod"]],
        pairs=[
            (
                "env_present_vs_empty",
                {
                    "label": "env_keys_synced",
                    "files": {"prod.env": "API_HOST=api.prod\nWORKERS=8\n"},
                    "env": {"SYNC_JWT_SECRET": "sync-cli-secret-key-32bytes-long", "CONFIG_SYNC_URL": f"{base_url}/cfg-sync"},
                    "http_routes": {"/cfg-sync": (200, {"Content-Type": "application/json"}, b'{"ok":true}')},
                },
                {
                    "label": "env_missing_zero_keys",
                    "files": {"README.md": "empty"},
                    "env": {"SYNC_JWT_SECRET": "sync-cli-secret-key-32bytes-long", "CONFIG_SYNC_URL": f"{base_url}/cfg-sync"},
                    "http_routes": {"/cfg-sync": (200, {"Content-Type": "application/json"}, b'{"ok":true}')},
                },
            ),
            (
                "sync_200_vs_401",
                {
                    "label": "sync_accepted_200",
                    "files": {"prod.env": "LOG_LEVEL=WARN\n"},
                    "env": {"SYNC_JWT_SECRET": "sync-cli-secret-key-32bytes-long", "CONFIG_SYNC_URL": f"{base_url}/cfg-sync"},
                    "http_routes": {"/cfg-sync": (200, {"Content-Type": "application/json"}, b'{"ok":true}')},
                },
                {
                    "label": "sync_rejected_401",
                    "files": {"prod.env": "LOG_LEVEL=WARN\n"},
                    "env": {"SYNC_JWT_SECRET": "sync-cli-secret-key-32bytes-long", "CONFIG_SYNC_URL": f"{base_url}/cfg-sync"},
                    "http_routes": {"/cfg-sync": (401, {"Content-Type": "application/json"}, b'{"err":"bad_token"}')},
                },
            ),
        ],
        features=["cli", "python-dotenv", "pyjwt", "sqlite3", "http-io", "fs-io", "env-io"],
    )

    return scenarios


# ---------------------------------------------------------------------------
# Build, Verify 2x, Audit, and Write Outputs
# ---------------------------------------------------------------------------


def build_wave5_devserver_py(
    *,
    output_dir: Path,
    benchmark_jsonl: Path,
    benchmark_manifest: Path,
    eval_manifest_260: Path = DEFAULT_EVAL_MANIFEST_260,
    jobs: int = 4,
) -> dict[str, Any]:
    started = datetime.now(timezone.utc).isoformat()
    os.environ["PYTHONHASHSEED"] = HASH_SEED_PASS1
    output_dir.mkdir(parents=True, exist_ok=True)

    forbidden = _load_forbidden_benchmark(benchmark_jsonl, benchmark_manifest, eval_manifest_260)
    http_server = _DeterministicHttpServer()
    http_server.start()

    captured_pairs: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    try:
        scenarios = build_all_scenarios(http_server)
        print(f"[wave5-devserver-py] Capturing live I/O for {len(scenarios)} pairs ({len(scenarios) * 2} tasks)...", file=sys.stderr, flush=True)
        for idx, scen in enumerate(scenarios, start=1):
            slug = scen["slug"]
            pair_slug = scen["pair_slug"]
            pair_id = scen["pair_id"]
            family = f"wave5-devserver-py/{slug}"
            pair_tasks: list[dict[str, Any]] = []
            pair_ok = True
            for var in scen["variants"]:
                tid = f"wave5-devserver-py-{slug}-{pair_slug}-{var['label']}"
                if tid in forbidden["ids"]:
                    errors.append({"id": tid, "stage": "forbidden_id"})
                    pair_ok = False
                    break
                if family in forbidden["families"]:
                    errors.append({"id": tid, "stage": "forbidden_family"})
                    pair_ok = False
                    break
                http_server.set_routes(var.get("http_routes") or {})
                probe = _run_live_capture(
                    files=scen["files"],
                    entry_file=scen["entry_file"],
                    entry=scen["entry"],
                    args=scen["args"],
                    world_files=var.get("files") or {},
                    world_env=var.get("env") or {},
                )
                if not probe.get("ok") or probe.get("kind") != "return":
                    err_detail = probe.get("error") or f"unexpected kind={probe.get('kind')}: {probe.get('result')}"
                    errors.append({"id": tid, "stage": "live_capture", "error": err_detail})
                    pair_ok = False
                    break
                recorded = probe.get("recordedCalls") or []
                if not recorded:
                    errors.append({"id": tid, "stage": "live_capture", "error": "0 recorded external I/O calls"})
                    pair_ok = False
                    break
                pair_tasks.append({
                    "id": tid,
                    "family": family,
                    "language": "py",
                    "files": scen["files"],
                    "entryFile": scen["entry_file"],
                    "entry": scen["entry"],
                    "initialLoadedFiles": list(scen["initial_loaded_files"]),
                    "args": encode_readable(scen["args"]),
                    "fixture": {"calls": recorded},
                    "randomSeed": 17,
                    "tier": 5,
                    "features": list(scen["features"]),
                    "metadata": {
                        "app_slug": slug,
                        "pair_slug": pair_slug,
                        "variant": var["label"],
                        "pair_id": pair_id,
                        "framework": scen["framework"],
                        "oss_repos": scen["oss_repos"],
                        "touchedNonEntryFiles": probe.get("touchedFiles") or [],
                        "wave5_devserver": True,
                    },
                })
            if pair_ok and len(pair_tasks) == 2:
                captured_pairs.append({"pair_id": pair_id, "slug": slug, "pair_slug": pair_slug, "tasks": pair_tasks})
            if idx % 10 == 0 or idx == len(scenarios):
                print(f"  [capture {idx}/{len(scenarios)}] captured_pairs={len(captured_pairs)} errors={len(errors)}", file=sys.stderr, flush=True)
    finally:
        http_server.stop()

    n_workers = max(1, min(4, jobs))
    workers_101 = [_PyWorkerClient(hash_seed=HASH_SEED_PASS1) for _ in range(n_workers)]
    workers_202 = [_PyWorkerClient(hash_seed=HASH_SEED_PASS2) for _ in range(n_workers)]
    pool_101: queue.Queue[_PyWorkerClient] = queue.Queue()
    pool_202: queue.Queue[_PyWorkerClient] = queue.Queue()
    for w in workers_101:
        pool_101.put(w)
    for w in workers_202:
        pool_202.put(w)

    def _verify_pair(item: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        ta, tb = item["tasks"]
        for fmt in ("compact", "actions-only"):
            try:
                exa = _verify_task_2x(ta, pool_101, pool_202, trace_format=fmt)
                exb = _verify_task_2x(tb, pool_101, pool_202, trace_format=fmt)
                # Align traceFormat across the pair if one variant fell back to actions-only.
                fmt_a = exa["metadata"]["traceFormat"]
                fmt_b = exb["metadata"]["traceFormat"]
                if fmt_a != fmt_b:
                    exa = _verify_task_2x(ta, pool_101, pool_202, trace_format="actions-only")
                    exb = _verify_task_2x(tb, pool_101, pool_202, trace_format="actions-only")
                pair_audit = _audit_causal_prefix_pair(exa["messages"], exb["messages"])
                if not pair_audit.get("testedDivergence"):
                    raise RuntimeError("Counterfactual pair did not diverge on external observations")
                exa["metadata"]["causalPairAudit"] = pair_audit
                exb["metadata"]["causalPairAudit"] = pair_audit
                return [exa, exb], None
            except Exception as exc:
                if fmt == "compact":
                    continue
                return [], {"pair_id": item["pair_id"], "stage": "verify_2x", "error": f"{type(exc).__name__}: {exc}"}
        return [], {"pair_id": item["pair_id"], "stage": "verify_2x", "error": "unreachable"}

    admitted: list[dict[str, Any]] = []
    verified_pair_ids: set[str] = set()
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=n_workers) as pool:
            futs = {pool.submit(_verify_pair, p): p for p in captured_pairs}
            done = 0
            for fut in concurrent.futures.as_completed(futs):
                done += 1
                rows, err = fut.result()
                if err is not None:
                    errors.append(err)
                    print(f"  [ERR] {err['pair_id']}: {err['error']}", file=sys.stderr, flush=True)
                else:
                    admitted.extend(rows)
                    verified_pair_ids.add(futs[fut]["pair_id"])
                if done % 10 == 0 or done == len(captured_pairs):
                    print(f"  [verify {done}/{len(captured_pairs)}] admitted={len(admitted)} pairs={len(verified_pair_ids)} errors={len(errors)}", file=sys.stderr, flush=True)
    finally:
        for w in workers_101:
            w.close()
        for w in workers_202:
            w.close()

    # Sort deterministically by id
    admitted.sort(key=lambda r: r["id"])

    # 5-axis zero-leakage audit against RealExecBench v1 + eval-manifest-260
    overlap = {
        "task_id": [r["id"] for r in admitted if r["id"] in forbidden["ids"]],
        "family": [r["family"] for r in admitted if r["family"] in forbidden["families"]],
        "source_hash": [r["sourceHash"] for r in admitted if r["sourceHash"] in forbidden["sourceHashes"]],
        "split_component": [r["split_component"] for r in admitted if r["split_component"] in forbidden["split_components"]],
        "normalized_source_sha256": [
            r["metadata"]["normalized_source_sha256"]
            for r in admitted
            if r["metadata"]["normalized_source_sha256"] in forbidden["normalized_source_sha256"]
        ],
    }
    repo_overlaps = [
        r["id"]
        for r in admitted
        if any(rp.lower() in forbidden["repos"] or rp.split("__", 1)[-1].lower() in forbidden["repos"] for rp in (r["metadata"].get("oss_repos") or []))
    ]
    overlap_counts = {k: len(v) for k, v in overlap.items()}
    assert all(c == 0 for c in overlap_counts.values()), f"5-axis leakage detected: {overlap}"
    assert len(repo_overlaps) == 0, f"Repo leakage detected: {repo_overlaps}"
    assert all(_is_preexported_row(r) for r in admitted), "Invalid _is_preexported_row detected!"

    # Sample causal supervision audit across verified pairs
    sample_pair_ids = sorted(verified_pair_ids)[:8]
    sample_rows = [r for r in admitted if r.get("pair_id") in sample_pair_ids]
    sup_audit = {"checked": 0, "valid": True}
    if sample_rows:
        sup = audit_python_supervision(sample_rows, {"formats": ["compact"], "samplePerFeature": 30})
        sup_audit = {
            "valid": bool(sup["valid"]),
            "allReplayed": bool(sup["allReplayed"]),
            "checkedTasks": len(sample_rows),
            "causalPairs": int(sup["summary"]["causalPairs"]),
            "causalDivergencesChecked": int(sup["summary"]["causalDivergencesChecked"]),
        }
        assert sup["valid"] and sup["allReplayed"], f"Supervision audit failed: {sup}"

    tasks_path = output_dir / "tasks.jsonl"
    tasks_path.write_text(
        "\n".join(_json_compact(r) for r in admitted) + ("\n" if admitted else ""),
        encoding="utf-8",
    )

    tiktokens = [int(r["metadata"]["tiktokenTokens"]) for r in admitted]
    turn1_toks = [int(r["metadata"]["turn1Tokens"]) for r in admitted]
    max_turn_toks = [int(r["metadata"]["maxTurnTokens"]) for r in admitted]
    repo_toks = [int(r["metadata"]["estRepoTokens"]) for r in admitted]
    file_counts = [int(r["metadata"]["fileCount"]) for r in admitted]
    loaded_counts = [int(r["metadata"]["loadedFileCount"]) for r in admitted]
    cl_calls = [int(r["metadata"]["codeLoadCalls"]) for r in admitted]
    ext_calls = [int(r["metadata"]["externalCalls"]) for r in admitted]

    op_counts: dict[str, int] = {}
    fw_counts: dict[str, int] = {}
    fmt_counts: dict[str, int] = {}
    oss_set: set[str] = set()
    for r in admitted:
        m = r["metadata"]
        fw = m.get("framework", "unknown")
        fw_counts[fw] = fw_counts.get(fw, 0) + 1
        tf = m.get("traceFormat", "unknown")
        fmt_counts[tf] = fmt_counts.get(tf, 0) + 1
        for rp in m.get("oss_repos") or []:
            oss_set.add(rp)
        for call in (r.get("task") or {}).get("fixture", {}).get("calls", []):
            op = call.get("operation", "unknown")
            op_counts[op] = op_counts.get(op, 0) + 1

    audit = {
        "schema": "wave5-devserver-py-audit/2",
        "started": started,
        "finished": datetime.now(timezone.utc).isoformat(),
        "totalTasks": len(admitted),
        "uniqueAppFamilies": len({r["family"] for r in admitted}),
        "uniqueSourceHashes": len({r["sourceHash"] for r in admitted}),
        "causalPairsVerified": len(verified_pair_ids),
        "frameworks": fw_counts,
        "traceFormats": fmt_counts,
        "distinctOssReposUsed": len(oss_set),
        "ossReposUsed": sorted(oss_set),
        "externalOpCallCounts": dict(sorted(op_counts.items())),
        "distributions": {
            "repoFiles": _stats(file_counts),
            "estRepoTokens": _stats(repo_toks),
            "initialPromptTokens": _stats(turn1_toks),
            "totalContextTokens": _stats(tiktokens),
            "maxTurnTokens": _stats(max_turn_toks),
            "loadedFileCount": _stats(loaded_counts),
            "codeLoadCalls": _stats(cl_calls),
            "externalCalls": _stats(ext_calls),
            "in8kTo52kTokens": sum(1 for t in tiktokens if 8000 <= t <= 52000),
            "in8kTo64kTokens": sum(1 for t in tiktokens if 8000 <= t <= 64000),
        },
        "verification": {
            "deterministic2xAllPassed": all(r["metadata"].get("deterministic2xVerified") for r in admitted),
            "liveReplayAllPassed": all(r["metadata"].get("liveReplayVerified") for r in admitted),
            "bridgeReplay2xAllPassed": all(r["metadata"].get("bridgeReplay2xVerified") for r in admitted),
            "preexportedSchemaAllPassed": all(_is_preexported_row(r) for r in admitted),
            "pythonHashSeeds": [HASH_SEED_PASS1, HASH_SEED_PASS2],
            "limits": {
                "maxContextTokens": MAX_CONTEXT_TOKENS,
                "maxTurn1Tokens": MAX_TURN1_TOKENS,
                "maxSingleTurnTokens": MAX_SINGLE_TURN_TOKENS,
                "minFiles": MIN_FILES,
                "maxFiles": MAX_FILES,
            },
            "supervisionSampleAudit": sup_audit,
        },
        "zeroLeakageAudit": {
            "passed": True,
            "checkedRows": len(admitted),
            "benchmarkPath": str(benchmark_jsonl),
            "evalManifest260Path": str(eval_manifest_260),
            "benchmarkForbiddenCounts": {
                "task_id": len(forbidden["ids"]),
                "family": len(forbidden["families"]),
                "source_hash": len(forbidden["sourceHashes"]),
                "split_component": len(forbidden["split_components"]),
                "normalized_source_sha256": len(forbidden["normalized_source_sha256"]),
            },
            "overlapCounts": overlap_counts,
            "overlaps": overlap,
            "repoOverlaps": len(repo_overlaps),
        },
        "errorsCount": len(errors),
        "errors": errors,
        "tasksPath": str(tasks_path.resolve()),
    }
    audit_path = output_dir / "audit.json"
    audit_path.write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")
    return audit


def main() -> int:
    parser = argparse.ArgumentParser(description="Build Wave 5 Semantic Python Dev-Server integration tasks.")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--benchmark-jsonl", type=Path, default=DEFAULT_BENCHMARK_JSONL)
    parser.add_argument("--benchmark-manifest", type=Path, default=DEFAULT_BENCHMARK_MANIFEST)
    parser.add_argument("--eval-manifest-260", type=Path, default=DEFAULT_EVAL_MANIFEST_260)
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()

    audit = build_wave5_devserver_py(
        output_dir=args.output_dir,
        benchmark_jsonl=args.benchmark_jsonl,
        benchmark_manifest=args.benchmark_manifest,
        eval_manifest_260=args.eval_manifest_260,
        jobs=args.jobs,
    )
    print(json.dumps({
        "totalTasks": audit["totalTasks"],
        "uniqueAppFamilies": audit["uniqueAppFamilies"],
        "causalPairsVerified": audit["causalPairsVerified"],
        "frameworks": audit["frameworks"],
        "traceFormats": audit["traceFormats"],
        "distributions": audit["distributions"],
        "zeroLeakageAudit": audit["zeroLeakageAudit"],
        "errorsCount": audit["errorsCount"],
        "tasksPath": audit["tasksPath"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
