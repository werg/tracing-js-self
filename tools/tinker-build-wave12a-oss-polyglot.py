#!/usr/bin/env python3
"""Wave 12A — Track B: Real-World GitHub OSS Multi-File Java, Rust, C & C++ Harvester.

Harvests >= 135 verified pre-exported tasks (>= 35 Java, >= 35 Rust, >= 35 C, >= 30 C++)
across >= 25 genuine open-source GitHub repositories (target: 30-32 repos, ~150-160 tasks,
>= 48 counterfactual causal pairs), featuring:
  1. Genuine multi-file OSS repositories using `code.load` (`mode="imports"`, `mode="outline"`,
     and targeted file/symbol/range loads within token budgets).
  2. Real OSS 1-line AST/semantic mutation counterfactual pairs directly mutating real OSS
     library source files and verified by 2x native execution to diverge.
  3. Stateful Virtual-World Host-I/O & CLI wrappers over real OSS parsers/codecs/hashers
     with batched parallel commutative reads (`env.get`, `fs.readText`, `kv.get`) and
     identical-prompt causal world-flip pairs.
  4. Fault-tolerant harvesting: never crashes the batch on a single repo/task failure;
     logs skipped errors cleanly and preserves all verified trajectories.
"""

from __future__ import annotations

import argparse
from collections import Counter
import concurrent.futures
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_TRAINING_DIR = str(_REPO_ROOT / "training")
if _TRAINING_DIR not in sys.path:
    sys.path.insert(0, _TRAINING_DIR)

from tinker_multilang.execution import (  # noqa: E402
    export_multilang_example,
)
from tinker_py.execution import _audit_causal_prefix_pair  # noqa: E402

try:
    import tiktoken  # type: ignore[import-not-found]
except ImportError:
    tiktoken = None

DEFAULT_OSS_ROOT = Path("/tmp/wave12a-oss")
DEFAULT_OUT_DIR = _REPO_ROOT / "runs/wave12a-oss-polyglot-wasm"

HASH_SEED_1 = "101"
HASH_SEED_2 = "202"
MAX_INITIAL_PROMPT_TOKENS = 40_000
MAX_TOTAL_CONTEXT_TOKENS = 64_000
MAX_TURN_TOKENS = 18_000


def _json_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _sha256(value: Any) -> str:
    text = value if isinstance(value, str) else _json_compact(value)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _count_tokens_cl100k(text: str) -> int:
    if tiktoken is None:
        raise RuntimeError("tiktoken is required for exact cl100k_base token budgets")
    enc = tiktoken.get_encoding("cl100k_base")
    return len(enc.encode(text, disallowed_special=()))


def _msg_token_count(msg: dict[str, Any]) -> int:
    parts: list[str] = [str(msg.get("role", ""))]
    content = msg.get("content")
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for p in content:
            if isinstance(p, dict):
                parts.append(str(p.get("thinking") or p.get("text") or ""))
    if msg.get("tool_calls"):
        parts.append(_json_compact(msg["tool_calls"]))
    return _count_tokens_cl100k("\n".join(parts))


def _measure_row_tokens(messages: list[dict[str, Any]]) -> dict[str, int]:
    init_end = 0
    for i, m in enumerate(messages):
        if m.get("role") == "user":
            init_end = i + 1
            break
    init_toks = sum(_msg_token_count(m) for m in messages[:init_end])
    turn_toks = [_msg_token_count(m) for m in messages[init_end:]]
    return {
        "initialPromptTokens": init_toks,
        "totalContextTokens": init_toks + sum(turn_toks),
        "maxTurnTokens": max(turn_toks) if turn_toks else 0,
    }


OSS_REPOS: dict[str, list[tuple[str, str, str]]] = {
    "c": [
        ("cJSON", "DaveGamble/cJSON", "https://github.com/DaveGamble/cJSON.git"),
        ("jsmn", "zserge/jsmn", "https://github.com/zserge/jsmn.git"),
        ("tiny-regex-c", "kokke/tiny-regex-c", "https://github.com/kokke/tiny-regex-c.git"),
        ("inih", "benhoyt/inih", "https://github.com/benhoyt/inih.git"),
        ("sds", "antirez/sds", "https://github.com/antirez/sds.git"),
        ("crypto-algorithms", "B-Con/crypto-algorithms", "https://github.com/B-Con/crypto-algorithms.git"),
        ("picohttpparser", "h2o/picohttpparser", "https://github.com/h2o/picohttpparser.git"),
        ("tinyexpr", "codeplea/tinyexpr", "https://github.com/codeplea/tinyexpr.git"),
    ],
    "cpp": [
        ("json11", "dropbox/json11", "https://github.com/dropbox/json11.git"),
        ("cpp-base64", "ReneNyffenegger/cpp-base64", "https://github.com/ReneNyffenegger/cpp-base64.git"),
        ("PicoSHA2", "okdshin/PicoSHA2", "https://github.com/okdshin/PicoSHA2.git"),
        ("mINI", "metayeti/mINI", "https://github.com/metayeti/mINI.git"),
        ("semver", "Neargye/semver", "https://github.com/Neargye/semver.git"),
        ("CRCpp", "d-bahr/CRCpp", "https://github.com/d-bahr/CRCpp.git"),
        ("CxxUrl", "chmike/CxxUrl", "https://github.com/chmike/CxxUrl.git"),
        ("tabulate", "p-ranav/argparse", "https://github.com/p-ranav/argparse.git"),
    ],
    "rust": [
        ("tinyjson", "rhysd/tinyjson", "https://github.com/rhysd/tinyjson.git"),
        ("semver", "dtolnay/semver", "https://github.com/dtolnay/semver.git"),
        ("xmlparser", "RazrFalcon/xmlparser", "https://github.com/RazrFalcon/xmlparser.git"),
        ("rust-hex", "KokaKiwi/rust-hex", "https://github.com/KokaKiwi/rust-hex.git"),
        ("glob", "rust-lang/glob", "https://github.com/rust-lang/glob.git"),
        ("rust-crc32fast", "srijs/rust-crc32fast", "https://github.com/srijs/rust-crc32fast.git"),
        ("json-rust", "maciejhirsz/json-rust", "https://github.com/maciejhirsz/json-rust.git"),
        ("rust-base64", "marshallpierce/rust-base64", "https://github.com/marshallpierce/rust-base64.git"),
    ],
    "java": [
        ("minimal-json", "ralfstx/minimal-json", "https://github.com/ralfstx/minimal-json.git"),
        ("semver4j", "vdurmont/semver4j", "https://github.com/vdurmont/semver4j.git"),
        ("JSON-java", "stleary/JSON-java", "https://github.com/stleary/JSON-java.git"),
        ("jsemver", "zafarkhaja/jsemver", "https://github.com/zafarkhaja/jsemver.git"),
        ("diff-match-patch", "google/diff-match-patch", "https://github.com/google/diff-match-patch.git"),
        ("commons-codec", "apache/commons-codec", "https://github.com/apache/commons-codec.git"),
        ("FastCSV", "osiegmar/FastCSV", "https://github.com/osiegmar/FastCSV.git"),
        ("commonmark-java", "commonmark/commonmark-java", "https://github.com/commonmark/commonmark-java.git"),
    ],
}


def ensure_oss_repos(oss_root: Path) -> list[dict[str, str]]:
    """Fault-tolerantly ensure all candidate OSS repos are shallow-cloned."""
    clone_errors: list[dict[str, str]] = []
    for lang, items in OSS_REPOS.items():
        (oss_root / lang).mkdir(parents=True, exist_ok=True)
        for dirname, slug, url in items:
            dst = oss_root / lang / dirname
            if dst.exists():
                continue
            try:
                res = subprocess.run(
                    ["git", "clone", "--depth", "1", "--quiet", url, str(dst)],
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
                if res.returncode != 0:
                    clone_errors.append({"repo": slug, "error": res.stderr.strip()[:200]})
            except Exception as exc:
                clone_errors.append({"repo": slug, "error": str(exc)})
    return clone_errors


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _find_line(source: str, needle: str) -> int:
    for idx, line in enumerate(source.splitlines(), 1):
        if needle in line:
            return idx
    return 1


def _mutate_once(source: str, old: str, new: str, *, label: str) -> str:
    if old not in source:
        raise ValueError(f"Mutation target not found for {label}: {old!r}")
    return source.replace(old, new, 1)


def _smart_code_load_plan(
    files: dict[str, str],
    entry_file: str,
    focus_file: str,
    focus_needle: str | None = None,
    extra_files: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Build a token-budget-safe codeLoadPlan that always exercises `mode="imports"`
    and `mode="outline"`, plus loads the full file (if compact) or the exact window
    around the executed/mutated code so the trace is causally self-contained."""
    plan: list[dict[str, Any]] = [
        {"path": entry_file, "mode": "imports"},
        {"path": focus_file, "mode": "outline"},
    ]
    focus_src = files[focus_file]
    if len(focus_src.encode("utf-8")) <= 16_000:
        plan.append({"path": focus_file})
    else:
        lines = focus_src.splitlines()
        anchor = _find_line(focus_src, focus_needle) if focus_needle else 1
        start = max(1, anchor - 25)
        end = min(len(lines), anchor + 65)
        plan.append({"path": focus_file, "start_line": start, "end_line": end})
    for ef in extra_files or []:
        if ef == entry_file or ef == focus_file or ef not in files:
            continue
        if len(files[ef].encode("utf-8")) <= 10_000:
            plan.append({"path": ef})
        else:
            plan.append({"path": ef, "mode": "outline"})
    return plan


def _mk_task(
    tid: str,
    family: str,
    language: str,
    repo_slug: str,
    *,
    files: dict[str, str],
    entry_file: str,
    code_load_plan: list[dict[str, Any]],
    execution_kind: str = "cli",
    entry: str | None = None,
    args: list[Any] | None = None,
    argv: list[str] | None = None,
    stdin: str = "",
    world_mode: str = "scripted",
    initial_world: dict[str, Any] | None = None,
    batch_reads: bool = False,
    pair_id: str | None = None,
    pair_side: str | None = None,
    pair_kind: str | None = None,
    category: str = "oss-multifile-probe",
    features: list[str] | None = None,
) -> dict[str, Any]:
    task: dict[str, Any] = {
        "id": f"wave12a-oss-{tid}",
        "family": f"wave12a-oss-{family}",
        "language": language,
        "files": files,
        "entryFile": entry_file,
        "executionKind": execution_kind,
        "codeLoadPlan": code_load_plan,
        "worldMode": world_mode,
        "batchCommutativeReads": batch_reads,
        "metadata": {
            "wave": "wave12a-oss-polyglot-wasm",
            "track": "track-b-real-oss-polyglot",
            "repo": repo_slug,
            "origin": f"github:{repo_slug}",
            "category": category,
            "features": list(features or ["real-oss", "multifile", "code-load-outline-imports"]),
        },
    }
    if execution_kind == "function":
        task["entry"] = entry
        task["args"] = list(args or [])
    else:
        task["argv"] = list(argv or [])
        task["stdin"] = stdin
    if initial_world is not None:
        task["initialWorld"] = initial_world
    if pair_id:
        task["metadata"]["pairId"] = pair_id
        task["metadata"]["pairSide"] = pair_side
        task["metadata"]["pairKind"] = pair_kind
    return task


def _add_repo_bundle(
    tasks: list[dict[str, Any]],
    *,
    lang: str,
    short: str,
    repo_slug: str,
    base_files: dict[str, str],
    entry_file: str,
    probe_entry_src: str,
    mut_file: str,
    mut_old: str,
    mut_new: str,
    probe_argv: list[str],
    probe_stdin: str,
    edge_argv: list[str],
    edge_stdin: str,
    io_entry_src: str,
    world_a: dict[str, Any],
    world_b: dict[str, Any],
    extra_load_files: list[str] | None = None,
) -> None:
    """Create 5 rich real-OSS multi-file tasks for one repo:
       - 2x AST 1-line mutation counterfactual pair (base vs 1-line mutated OSS source)
       - 2x Stateful Host-I/O identical-prompt world-flip pair (batched parallel reads)
       - 1x Hard edge-case CLI probe
    """
    fam = f"{lang}-{short}"
    # 1. Pair A: Real OSS 1-line AST mutation counterfactual pair
    files_base = {**base_files, entry_file: probe_entry_src}
    files_mut = {**files_base, mut_file: _mutate_once(base_files[mut_file], mut_old, mut_new, label=f"{lang}/{short}")}
    plan_base = _smart_code_load_plan(files_base, entry_file, mut_file, mut_old, extra_load_files)
    plan_mut = _smart_code_load_plan(files_mut, entry_file, mut_file, mut_new, extra_load_files)
    mut_pid = f"w12a-oss-mut-{lang}-{short}"
    tasks.append(_mk_task(
        f"{lang}-{short}-mut-a", fam, lang, repo_slug,
        files=files_base, entry_file=entry_file, code_load_plan=plan_base,
        argv=probe_argv, stdin=probe_stdin,
        pair_id=mut_pid, pair_side="a", pair_kind="oss-1line-ast-mutation",
        category="oss-ast-mutation",
        features=["real-oss", "multifile", "code-load-outline-imports", "ast-mutation-pair", "counterfactual"],
    ))
    tasks.append(_mk_task(
        f"{lang}-{short}-mut-b", fam, lang, repo_slug,
        files=files_mut, entry_file=entry_file, code_load_plan=plan_mut,
        argv=probe_argv, stdin=probe_stdin,
        pair_id=mut_pid, pair_side="b", pair_kind="oss-1line-ast-mutation",
        category="oss-ast-mutation",
        features=["real-oss", "multifile", "code-load-outline-imports", "ast-mutation-pair", "counterfactual"],
    ))

    # 2. Standalone hard edge-case probe on unmodified OSS library
    tasks.append(_mk_task(
        f"{lang}-{short}-edge", fam, lang, repo_slug,
        files=files_base, entry_file=entry_file, code_load_plan=plan_base,
        argv=edge_argv, stdin=edge_stdin,
        category="oss-edge-probe",
        features=["real-oss", "multifile", "code-load-outline-imports", "cli-edge-case"],
    ))

    # 3. Pair B: Stateful Virtual-World Host-I/O & CLI wrapper with identical-prompt world flip
    files_io = {**base_files, entry_file: io_entry_src}
    plan_io = _smart_code_load_plan(files_io, entry_file, mut_file, mut_old, extra_load_files)
    io_pid = f"w12a-oss-io-{lang}-{short}"
    for side, iw in (("a", world_a), ("b", world_b)):
        tasks.append(_mk_task(
            f"{lang}-{short}-io-{side}", fam, lang, repo_slug,
            files=files_io, entry_file=entry_file, code_load_plan=plan_io,
            world_mode="stateful", initial_world=iw, batch_reads=True,
            pair_id=io_pid, pair_side=side, pair_kind="identical-prompt-world-flip",
            category="oss-stateful-io",
            features=["real-oss", "multifile", "code-load-outline-imports", "stateful-world", "batched-reads", "identical-prompt-pair", "counterfactual"],
        ))


# ===========================================================================
# C Real-World OSS Repositories (8 repos -> 40 tasks, 16 causal pairs)
# ===========================================================================

def build_c_oss_tasks(oss_root: Path, skipped: list[dict[str, str]]) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    croot = oss_root / "c"

    def try_add(name: str, fn: Any) -> None:
        try:
            fn()
        except Exception as exc:
            skipped.append({"language": "c", "repo": name, "error": str(exc)})

    # 1. DaveGamble/cJSON
    def _cjson() -> None:
        d = croot / "cJSON"
        base = {"cJSON.h": _read_text(d / "cJSON.h"), "cJSON.c": _read_text(d / "cJSON.c")}
        probe = r'''#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "cJSON.h"

int main(int argc, char **argv) {
    char buf[4096];
    size_t n = fread(buf, 1, sizeof(buf) - 1, stdin);
    buf[n] = '\0';
    cJSON *root = cJSON_Parse(buf);
    if (!root) { printf("PARSE_ERR\n"); return 1; }
    cJSON *items = cJSON_GetObjectItemCaseSensitive(root, "items");
    int count = cJSON_IsArray(items) ? cJSON_GetArraySize(items) : -1;
    double sum = 0.0;
    for (int i = 0; i < count; i++) {
        cJSON *it = cJSON_GetArrayItem(items, i);
        if (cJSON_IsNumber(it)) sum += it->valuedouble;
    }
    const char *key = (argc > 1) ? argv[1] : "mode";
    cJSON *m = cJSON_GetObjectItemCaseSensitive(root, key);
    printf("count=%d sum=%.1f val=%s\n", count, sum, (m && cJSON_IsString(m)) ? m->valuestring : "none");
    cJSON_Delete(root);
    return 0;
}
'''
        io_src = r'''#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "cJSON.h"
#include "host.h"

int main(void) {
    char raw[4096], mode[64];
    int ok1 = host_fs_read_text("/cfg/payload.json", raw, sizeof(raw));
    int ok2 = host_env_get("SUMMARY_KEY", mode, sizeof(mode));
    if (ok1 <= 0) { printf("NO_FILE\n"); return 1; }
    cJSON *root = cJSON_Parse(raw);
    if (!root) { printf("BAD_JSON\n"); return 2; }
    cJSON *nums = cJSON_GetObjectItemCaseSensitive(root, "nums");
    int n = cJSON_IsArray(nums) ? cJSON_GetArraySize(nums) : 0;
    int total = 0;
    for (int i = 0; i < n; i++) total += cJSON_GetArrayItem(nums, i)->valueint;
    cJSON *out = cJSON_CreateObject();
    cJSON_AddStringToObject(out, "tag", ok2 > 0 ? mode : "default");
    cJSON_AddNumberToObject(out, "count", n);
    cJSON_AddNumberToObject(out, "total", total);
    char *printed = cJSON_PrintUnformatted(out);
    host_fs_write_text("/out/summary.json", printed);
    host_kv_set("last_total", printed);
    printf("%s\n", printed);
    cJSON_free(printed);
    cJSON_Delete(out);
    cJSON_Delete(root);
    return 0;
}
'''
        _add_repo_bundle(
            tasks, lang="c", short="cjson", repo_slug="DaveGamble/cJSON",
            base_files=base, entry_file="main.c", probe_entry_src=probe,
            mut_file="cJSON.c",
            mut_old="        size++;\n        child = child->next;",
            mut_new="        size += 2;\n        child = child->next;",
            probe_argv=["mode"], probe_stdin='{"mode":"strict","items":[10,25,5]}',
            edge_argv=["missing"], edge_stdin='{"mode":"edge","items":[-4,0,4.5,"skip"]}',
            io_entry_src=io_src,
            world_a={"env": {"SUMMARY_KEY": "prod"}, "fs": {"/cfg/payload.json": '{"nums":[3,7,11]}'}, "kv": {}},
            world_b={"env": {"SUMMARY_KEY": "canary"}, "fs": {"/cfg/payload.json": '{"nums":[10,20]}'}, "kv": {}},
            extra_load_files=["cJSON.h"],
        )

    # 2. zserge/jsmn
    def _jsmn() -> None:
        d = croot / "jsmn"
        base = {"jsmn.h": _read_text(d / "jsmn.h")}
        probe = r'''#include <stdio.h>
#include <string.h>
#include "jsmn.h"

int main(void) {
    char buf[2048];
    size_t n = fread(buf, 1, sizeof(buf) - 1, stdin);
    buf[n] = '\0';
    jsmn_parser p;
    jsmntok_t tok[64];
    jsmn_init(&p);
    int r = jsmn_parse(&p, buf, n, tok, 64);
    if (r < 0) { printf("ERR=%d\n", r); return 0; }
    int prims = 0, strs = 0;
    for (int i = 0; i < r; i++) {
        if (tok[i].type == JSMN_PRIMITIVE) prims++;
        else if (tok[i].type == JSMN_STRING) strs++;
    }
    printf("tokens=%d prims=%d strs=%d root_size=%d\n", r, prims, strs, tok[0].size);
    return 0;
}
'''
        io_src = r'''#include <stdio.h>
#include <string.h>
#include "jsmn.h"
#include "host.h"

int main(void) {
    char doc[2048], tag[64];
    host_fs_read_text("/in/doc.json", doc, sizeof(doc));
    host_env_get("DOC_TAG", tag, sizeof(tag));
    jsmn_parser p;
    jsmntok_t tok[64];
    jsmn_init(&p);
    int r = jsmn_parse(&p, doc, strlen(doc), tok, 64);
    char out[256];
    snprintf(out, sizeof(out), "%s:tokens=%d,root=%d", tag, r, r > 0 ? tok[0].size : -1);
    host_fs_write_text("/out/report.txt", out);
    host_kv_set("jsmn_count", out);
    printf("%s\n", out);
    return 0;
}
'''
        _add_repo_bundle(
            tasks, lang="c", short="jsmn", repo_slug="zserge/jsmn",
            base_files=base, entry_file="main.c", probe_entry_src=probe,
            mut_file="jsmn.h",
            mut_old="    if (js[parser->pos] < 32 || js[parser->pos] >= 127) {",
            mut_new="    if (js[parser->pos] < 32 || js[parser->pos] >= 57) {",
            probe_argv=[], probe_stdin='{"id":99,"ok":true,"tags":["x","y"]}',
            edge_argv=[], edge_stdin='{"nested":{"arr":[1,2,null,false]}}',
            io_entry_src=io_src,
            world_a={"env": {"DOC_TAG": "alpha"}, "fs": {"/in/doc.json": '{"a":1,"b":[2,3]}'}, "kv": {}},
            world_b={"env": {"DOC_TAG": "beta"}, "fs": {"/in/doc.json": '{"a":1,"b":2,"c":3}'}, "kv": {}},
        )

    # 3. kokke/tiny-regex-c
    def _tiny_regex() -> None:
        d = croot / "tiny-regex-c"
        base = {"re.h": _read_text(d / "re.h"), "re.c": _read_text(d / "re.c")}
        probe = r'''#include <stdio.h>
#include <string.h>
#include "re.h"

int main(int argc, char **argv) {
    const char *pat = (argc > 1) ? argv[1] : "[a-z]+[0-9]+";
    char line[512];
    int matched = 0, idx = 0;
    while (fgets(line, sizeof(line), stdin)) {
        int mlen = 0;
        int pos = re_match(pat, line, &mlen);
        printf("L%d:pos=%d,len=%d\n", idx++, pos, mlen);
        if (pos >= 0) matched++;
    }
    printf("total=%d\n", matched);
    return 0;
}
'''
        io_src = r'''#include <stdio.h>
#include <string.h>
#include "re.h"
#include "host.h"

int main(void) {
    char pat[128], text[1024];
    host_env_get("REGEX_PAT", pat, sizeof(pat));
    host_fs_read_text("/logs/app.log", text, sizeof(text));
    int mlen = 0;
    int pos = re_match(pat, text, &mlen);
    char out[256];
    snprintf(out, sizeof(out), "pos=%d,len=%d", pos, mlen);
    host_fs_write_text("/out/match.txt", out);
    host_kv_set("regex_hit", pos >= 0 ? "yes" : "no");
    printf("%s\n", out);
    return 0;
}
'''
        _add_repo_bundle(
            tasks, lang="c", short="tiny-regex", repo_slug="kokke/tiny-regex-c",
            base_files=base, entry_file="main.c", probe_entry_src=probe,
            mut_file="re.c",
            mut_old="  return isdigit(c);",
            mut_new="  return isdigit(c) && c != '9';",
            probe_argv=["\\w+\\d+"], probe_stdin="item99\nfoo42\nABC\n",
            edge_argv=["^err_[0-9]+$"], edge_stdin="err_404\nok_200\nerr_0\n",
            io_entry_src=io_src,
            world_a={"env": {"REGEX_PAT": "[0-9]+ms"}, "fs": {"/logs/app.log": "req ok in 48ms"}, "kv": {}},
            world_b={"env": {"REGEX_PAT": "ERR_[0-9]+"}, "fs": {"/logs/app.log": "req ok in 48ms"}, "kv": {}},
            extra_load_files=["re.h"],
        )

    # 4. benhoyt/inih
    def _inih() -> None:
        d = croot / "inih"
        base = {"ini.h": _read_text(d / "ini.h"), "ini.c": _read_text(d / "ini.c")}
        probe = r'''#include <stdio.h>
#include <string.h>
#include "ini.h"

typedef struct { int count; } Ctx;
static int handler(void *user, const char *section, const char *name, const char *value) {
    Ctx *c = (Ctx *)user;
    c->count++;
    printf("[%s]%s=%s\n", section, name, value);
    return 1;
}
int main(void) {
    char buf[2048];
    size_t n = fread(buf, 1, sizeof(buf) - 1, stdin);
    buf[n] = '\0';
    Ctx ctx = {0};
    int err = ini_parse_string(buf, handler, &ctx);
    printf("err=%d count=%d\n", err, ctx.count);
    return 0;
}
'''
        io_src = r'''#include <stdio.h>
#include <string.h>
#include "ini.h"
#include "host.h"

typedef struct { char target[64]; char found[128]; int entries; } Ctx;
static int handler(void *user, const char *section, const char *name, const char *value) {
    Ctx *c = (Ctx *)user;
    c->entries++;
    char full[128];
    snprintf(full, sizeof(full), "%s.%s", section, name);
    if (strcmp(full, c->target) == 0) strncpy(c->found, value, sizeof(c->found) - 1);
    return 1;
}
int main(void) {
    char cfg[2048], key[64];
    host_fs_read_text("/etc/app.ini", cfg, sizeof(cfg));
    host_env_get("INI_KEY", key, sizeof(key));
    Ctx ctx = {"", "MISSING", 0};
    strncpy(ctx.target, key, sizeof(ctx.target) - 1);
    ini_parse_string(cfg, handler, &ctx);
    char out[256];
    snprintf(out, sizeof(out), "%s=%s (n=%d)", key, ctx.found, ctx.entries);
    host_fs_write_text("/out/ini_val.txt", out);
    host_kv_set(key, ctx.found);
    printf("%s\n", out);
    return 0;
}
'''
        _add_repo_bundle(
            tasks, lang="c", short="inih", repo_slug="benhoyt/inih",
            base_files=base, entry_file="main.c", probe_entry_src=probe,
            mut_file="ini.c",
            mut_old="           !(was_space && strchr(INI_INLINE_COMMENT_PREFIXES, *s))) {",
            mut_new="           !strchr(INI_INLINE_COMMENT_PREFIXES, *s)) {",
            probe_argv=[], probe_stdin="[db]\nurl = host;port=5432 ; comment\nretries = 3\n",
            edge_argv=[], edge_stdin="; header comment\n[sec]\nk1 = v1  \nk2 = a=b\n",
            io_entry_src=io_src,
            world_a={"env": {"INI_KEY": "db.port"}, "fs": {"/etc/app.ini": "[db]\nhost = pg01\nport = 5432\n"}, "kv": {}},
            world_b={"env": {"INI_KEY": "db.host"}, "fs": {"/etc/app.ini": "[db]\nhost = pg02\nport = 6432\n"}, "kv": {}},
            extra_load_files=["ini.h"],
        )

    # 5. antirez/sds
    def _sds() -> None:
        d = croot / "sds"
        base = {
            "sds.h": _read_text(d / "sds.h"),
            "sds.c": _read_text(d / "sds.c"),
            "sdsalloc.h": _read_text(d / "sdsalloc.h"),
        }
        probe = r'''#include <stdio.h>
#include <string.h>
#include "sds.h"

int main(int argc, char **argv) {
    const char *raw = (argc > 1) ? argv[1] : "  ::redis-sds::  ";
    const char *cset = (argc > 2) ? argv[2] : " :";
    sds s = sdsnew(raw);
    sdstrim(s, cset);
    sdsmapchars(s, "-", "_", 1);
    printf("out=[%s] len=%zu\n", s, sdslen(s));
    sdsfree(s);
    return 0;
}
'''
        io_src = r'''#include <stdio.h>
#include <string.h>
#include "sds.h"
#include "host.h"

int main(void) {
    char raw[512], trimset[64];
    host_fs_read_text("/in/token.txt", raw, sizeof(raw));
    host_env_get("TRIM_CHARS", trimset, sizeof(trimset));
    sds s = sdsnew(raw);
    sdstrim(s, trimset);
    sdstoupper(s);
    char out[512];
    snprintf(out, sizeof(out), "%s:%zu", s, sdslen(s));
    host_fs_write_text("/out/clean.txt", out);
    host_kv_set("clean_tok", s);
    printf("%s\n", out);
    sdsfree(s);
    return 0;
}
'''
        _add_repo_bundle(
            tasks, lang="c", short="sds", repo_slug="antirez/sds",
            base_files=base, entry_file="main.c", probe_entry_src=probe,
            mut_file="sds.c",
            mut_old="    len = (ep-sp)+1;",
            mut_new="    len = (ep-sp);",
            probe_argv=["  ::redis-sds::  ", " :"], probe_stdin="",
            edge_argv=["---alpha-beta---", "-"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {"TRIM_CHARS": " \n[]"}, "fs": {"/in/token.txt": "  [alpha-9]\n"}, "kv": {}},
            world_b={"env": {"TRIM_CHARS": " \n[]#"}, "fs": {"/in/token.txt": " ##[omega-3]##\n"}, "kv": {}},
            extra_load_files=["sds.h"],
        )

    # 6. B-Con/crypto-algorithms (sha256 + base64)
    def _crypto_algos() -> None:
        d = croot / "crypto-algorithms"
        base = {
            "sha256.h": _read_text(d / "sha256.h"),
            "sha256.c": _read_text(d / "sha256.c"),
            "base64.h": _read_text(d / "base64.h"),
            "base64.c": _read_text(d / "base64.c"),
        }
        probe = r'''#include <stdio.h>
#include <string.h>
#include "sha256.h"
#include "base64.h"

int main(int argc, char **argv) {
    const char *msg = (argc > 1) ? argv[1] : "hello-oss";
    BYTE hash[SHA256_BLOCK_SIZE];
    SHA256_CTX ctx;
    sha256_init(&ctx);
    sha256_update(&ctx, (const BYTE *)msg, strlen(msg));
    sha256_final(&ctx, hash);
    BYTE b64[128];
    size_t blen = base64_encode((const BYTE *)msg, b64, strlen(msg), 0);
    b64[blen] = '\0';
    printf("b64=%s sha=", (char *)b64);
    for (int i = 0; i < 8; i++) printf("%02x", hash[i]);
    printf("\n");
    return 0;
}
'''
        io_src = r'''#include <stdio.h>
#include <string.h>
#include "sha256.h"
#include "base64.h"
#include "host.h"

int main(void) {
    char msg[512], salt[64];
    host_fs_read_text("/in/secret.txt", msg, sizeof(msg));
    host_env_get("HASH_SALT", salt, sizeof(salt));
    char joined[600];
    snprintf(joined, sizeof(joined), "%s:%s", salt, msg);
    BYTE hash[SHA256_BLOCK_SIZE];
    SHA256_CTX ctx;
    sha256_init(&ctx);
    sha256_update(&ctx, (const BYTE *)joined, strlen(joined));
    sha256_final(&ctx, hash);
    BYTE b64[128];
    size_t blen = base64_encode(hash, b64, 8, 0);
    b64[blen] = '\0';
    host_fs_write_text("/out/digest.b64", (char *)b64);
    host_kv_set("digest", (char *)b64);
    printf("%s\n", (char *)b64);
    return 0;
}
'''
        _add_repo_bundle(
            tasks, lang="c", short="crypto-algorithms", repo_slug="B-Con/crypto-algorithms",
            base_files=base, entry_file="main.c", probe_entry_src=probe,
            mut_file="base64.c",
            mut_old="\t\t\tout[idx2 + 3] = '=';",
            mut_new="\t\t\tout[idx2 + 3] = '_';",
            probe_argv=["oss-c-1"], probe_stdin="",
            edge_argv=["ab"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {"HASH_SALT": "s1"}, "fs": {"/in/secret.txt": "payload-A"}, "kv": {}},
            world_b={"env": {"HASH_SALT": "s2"}, "fs": {"/in/secret.txt": "payload-A"}, "kv": {}},
            extra_load_files=["base64.h", "sha256.h"],
        )

    # 7. h2o/picohttpparser
    def _picohttp() -> None:
        d = croot / "picohttpparser"
        base = {
            "picohttpparser.h": _read_text(d / "picohttpparser.h"),
            "picohttpparser.c": _read_text(d / "picohttpparser.c"),
        }
        probe = r'''#include <stdio.h>
#include <string.h>
#include "picohttpparser.h"

int main(void) {
    char buf[2048];
    size_t n = fread(buf, 1, sizeof(buf) - 1, stdin);
    const char *method, *path;
    size_t mlen, plen, num_headers = 16;
    int minor_version;
    struct phr_header headers[16];
    int pret = phr_parse_request(buf, n, &method, &mlen, &path, &plen, &minor_version, headers, &num_headers, 0);
    printf("ret=%d method=%.*s path=%.*s ver=1.%d hdrs=%zu\n",
           pret, (int)(pret > 0 ? mlen : 0), pret > 0 ? method : "",
           (int)(pret > 0 ? plen : 0), pret > 0 ? path : "",
           pret > 0 ? minor_version : -1, num_headers);
    return 0;
}
'''
        io_src = r'''#include <stdio.h>
#include <string.h>
#include "picohttpparser.h"
#include "host.h"

int main(void) {
    char req[2048], target_hdr[64];
    host_fs_read_text("/net/req.http", req, sizeof(req));
    host_env_get("INSPECT_HDR", target_hdr, sizeof(target_hdr));
    const char *method, *path;
    size_t mlen, plen, nh = 16;
    int minor = 0;
    struct phr_header hdrs[16];
    int pret = phr_parse_request(req, strlen(req), &method, &mlen, &path, &plen, &minor, hdrs, &nh, 0);
    char hval[128] = "NONE";
    if (pret > 0) {
        for (size_t i = 0; i < nh; i++) {
            if (hdrs[i].name_len == strlen(target_hdr) && strncmp(hdrs[i].name, target_hdr, hdrs[i].name_len) == 0) {
                size_t cp = hdrs[i].value_len < sizeof(hval) - 1 ? hdrs[i].value_len : sizeof(hval) - 1;
                memcpy(hval, hdrs[i].value, cp);
                hval[cp] = '\0';
            }
        }
    }
    char out[256];
    snprintf(out, sizeof(out), "%.*s %.*s -> %s", (int)mlen, method, (int)plen, path, hval);
    host_fs_write_text("/out/route.txt", out);
    host_kv_set("http_route", out);
    printf("%s\n", out);
    return 0;
}
'''
        _add_repo_bundle(
            tasks, lang="c", short="picohttpparser", repo_slug="h2o/picohttpparser",
            base_files=base, entry_file="main.c", probe_entry_src=probe,
            mut_file="picohttpparser.c",
            mut_old="    PARSE_INT(minor_version, 1, '0', '9');",
            mut_new="    PARSE_INT(minor_version, 1, '0', '0');",
            probe_argv=[], probe_stdin="GET /api/v2/items HTTP/1.1\r\nHost: example.org\r\nX-Role: admin\r\n\r\n",
            edge_argv=[], edge_stdin="POST /submit HTTP/1.0\r\nContent-Length: 0\r\n\r\n",
            io_entry_src=io_src,
            world_a={"env": {"INSPECT_HDR": "Host"}, "fs": {"/net/req.http": "GET /health HTTP/1.1\r\nHost: svc-a.internal\r\n\r\n"}, "kv": {}},
            world_b={"env": {"INSPECT_HDR": "X-Tenant"}, "fs": {"/net/req.http": "POST /ingest HTTP/1.1\r\nHost: svc-b\r\nX-Tenant: acme\r\n\r\n"}, "kv": {}},
            extra_load_files=["picohttpparser.h"],
        )

    # 8. codeplea/tinyexpr
    def _tinyexpr() -> None:
        d = croot / "tinyexpr"
        base = {"tinyexpr.h": _read_text(d / "tinyexpr.h"), "tinyexpr.c": _read_text(d / "tinyexpr.c")}
        probe = r'''#include <stdio.h>
#include "tinyexpr.h"

int main(int argc, char **argv) {
    const char *expr = (argc > 1) ? argv[1] : "(2 + 3) * 4 - 6 / 2";
    int err = 0;
    double res = te_interp(expr, &err);
    printf("err=%d res=%.4f\n", err, res);
    return 0;
}
'''
        io_src = r'''#include <stdio.h>
#include <stdlib.h>
#include "tinyexpr.h"
#include "host.h"

int main(void) {
    char formula[256], xstr[64];
    host_fs_read_text("/calc/formula.txt", formula, sizeof(formula));
    host_env_get("VAR_X", xstr, sizeof(xstr));
    double x = atof(xstr);
    te_variable vars[] = {{"x", &x, TE_VARIABLE, NULL}};
    int err = 0;
    te_expr *e = te_compile(formula, vars, 1, &err);
    double val = e ? te_eval(e) : 0.0;
    if (e) te_free(e);
    char out[128];
    snprintf(out, sizeof(out), "err=%d val=%.2f", err, val);
    host_fs_write_text("/out/result.txt", out);
    host_kv_set("calc_out", out);
    printf("%s\n", out);
    return 0;
}
'''
        _add_repo_bundle(
            tasks, lang="c", short="tinyexpr", repo_slug="codeplea/tinyexpr",
            base_files=base, entry_file="main.c", probe_entry_src=probe,
            mut_file="tinyexpr.c",
            mut_old="static double add(double a, double b) {return a + b;}",
            mut_new="static double add(double a, double b) {return a + b + 1.0;}",
            probe_argv=["(2 + 3) * 4 - 6 / 2"], probe_stdin="",
            edge_argv=["2 ^ 3 + sqrt(16) * 2.5"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {"VAR_X": "5"}, "fs": {"/calc/formula.txt": "x * x + 2 * x + 1"}, "kv": {}},
            world_b={"env": {"VAR_X": "8"}, "fs": {"/calc/formula.txt": "x * x - 3 * x + 4"}, "kv": {}},
            extra_load_files=["tinyexpr.h"],
        )

    for name, fn in [
        ("DaveGamble/cJSON", _cjson),
        ("zserge/jsmn", _jsmn),
        ("kokke/tiny-regex-c", _tiny_regex),
        ("benhoyt/inih", _inih),
        ("antirez/sds", _sds),
        ("B-Con/crypto-algorithms", _crypto_algos),
        ("h2o/picohttpparser", _picohttp),
        ("codeplea/tinyexpr", _tinyexpr),
    ]:
        try_add(name, fn)

    return tasks


# ===========================================================================
# C++20 Real-World OSS Repositories (8 repos -> 40 tasks, 16 causal pairs)
# ===========================================================================

def build_cpp_oss_tasks(oss_root: Path, skipped: list[dict[str, str]]) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    cpproot = oss_root / "cpp"

    def try_add(name: str, fn: Any) -> None:
        try:
            fn()
        except Exception as exc:
            skipped.append({"language": "cpp", "repo": name, "error": str(exc)})

    # 1. dropbox/json11
    def _json11() -> None:
        d = cpproot / "json11"
        base = {"json11.hpp": _read_text(d / "json11.hpp"), "json11.cpp": _read_text(d / "json11.cpp")}
        probe = r'''#include <iostream>
#include <sstream>
#include "json11.hpp"

int main() {
    std::ostringstream ss;
    ss << std::cin.rdbuf();
    std::string err;
    auto doc = json11::Json::parse(ss.str(), err);
    if (!err.empty()) { std::cout << "ERR:" << err << "\n"; return 1; }
    int total = 0;
    for (const auto &v : doc["vals"].array_items()) total += v.int_value();
    json11::Json out = json11::Json::object{{"ok", true}, {"sum", total}, {"name", doc["name"].string_value()}};
    std::cout << out.dump() << "\n";
    return 0;
}
'''
        io_src = r'''#include <iostream>
#include "json11.hpp"
#include "host.hpp"

int main() {
    auto raw = host::fs_read_text("/data/event.json").value_or("{}");
    auto env = host::env_get("ENV_NAME").value_or("dev");
    std::string err;
    auto doc = json11::Json::parse(raw, err);
    int score = doc["base"].int_value() + (env == "prod" ? 10 : 1);
    json11::Json out = json11::Json::object{{"env", env}, {"score", score}};
    std::string s = out.dump();
    host::fs_write_text("/out/event.json", s);
    host::kv_set("last_event", s);
    std::cout << s << "\n";
    return 0;
}
'''
        _add_repo_bundle(
            tasks, lang="cpp", short="json11", repo_slug="dropbox/json11",
            base_files=base, entry_file="main.cpp", probe_entry_src=probe,
            mut_file="json11.cpp",
            mut_old='    snprintf(buf, sizeof buf, "%d", value);',
            mut_new='    snprintf(buf, sizeof buf, "%d", value + 1);',
            probe_argv=[], probe_stdin='{"name":"alpha","vals":[4,8,15]}',
            edge_argv=[], edge_stdin='{"name":"neg","vals":[-10,3,7]}',
            io_entry_src=io_src,
            world_a={"env": {"ENV_NAME": "prod"}, "fs": {"/data/event.json": '{"base":40}'}, "kv": {}},
            world_b={"env": {"ENV_NAME": "stage"}, "fs": {"/data/event.json": '{"base":40}'}, "kv": {}},
            extra_load_files=["json11.hpp"],
        )

    # 2. ReneNyffenegger/cpp-base64
    def _cpp_base64() -> None:
        d = cpproot / "cpp-base64"
        base = {"base64.h": _read_text(d / "base64.h"), "base64.cpp": _read_text(d / "base64.cpp")}
        probe = r'''#include <iostream>
#include <string>
#include "base64.h"

int main(int argc, char **argv) {
    std::string raw = (argc > 1) ? std::string(argv[1]) : std::string("a+b/c>d?e");
    std::string url_enc = base64_encode(raw, true);
    std::string dec = base64_decode(url_enc);
    std::cout << url_enc << "|" << dec << "\n";
    return 0;
}
'''
        io_src = r'''#include <iostream>
#include <string>
#include "base64.h"
#include "host.hpp"

int main() {
    std::string payload = host::fs_read_text("/in/msg.txt").value_or("");
    std::string mode = host::env_get("B64_URL").value_or("0");
    bool url_safe = (mode == "1");
    std::string enc = base64_encode(payload, url_safe);
    host::fs_write_text("/out/msg.b64", enc);
    host::kv_set("b64_len", std::to_string(enc.size()));
    std::cout << enc << "\n";
    return 0;
}
'''
        _add_repo_bundle(
            tasks, lang="cpp", short="cpp-base64", repo_slug="ReneNyffenegger/cpp-base64",
            base_files=base, entry_file="main.cpp", probe_entry_src=probe,
            mut_file="base64.cpp",
            mut_old="    else if (chr == '+' || chr == '-') return 62;",
            mut_new="    else if (chr == '+') return 62;",
            probe_argv=[">>>???"], probe_stdin="",
            edge_argv=["Wave12A-C++20"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {"B64_URL": "1"}, "fs": {"/in/msg.txt": ">>>???"}, "kv": {}},
            world_b={"env": {"B64_URL": "0"}, "fs": {"/in/msg.txt": ">>>???"}, "kv": {}},
            extra_load_files=["base64.h"],
        )

    # 3. okdshin/PicoSHA2
    def _picosha2() -> None:
        d = cpproot / "PicoSHA2"
        base = {"picosha2.h": _read_text(d / "picosha2.h")}
        probe = r'''#include <iostream>
#include <string>
#include "picosha2.h"

int main(int argc, char **argv) {
    std::string msg = (argc > 1) ? argv[1] : "picosha2-oss";
    std::string hex = picosha2::hash256_hex_string(msg);
    std::cout << hex.substr(0, 16) << "\n";
    return 0;
}
'''
        io_src = r'''#include <iostream>
#include <string>
#include "picosha2.h"
#include "host.hpp"

int main() {
    auto body = host::fs_read_text("/in/artifact.txt").value_or("");
    auto expected = host::kv_get("expected_prefix").value_or("");
    std::string digest = picosha2::hash256_hex_string(body).substr(0, 12);
    std::string status = (digest == expected) ? "MATCH" : "MISMATCH";
    host::fs_write_text("/out/verify.txt", status + ":" + digest);
    host::kv_set("last_digest", digest);
    std::cout << status << ":" << digest << "\n";
    return 0;
}
'''
        _add_repo_bundle(
            tasks, lang="cpp", short="picosha2", repo_slug="okdshin/PicoSHA2",
            base_files=base, entry_file="main.cpp", probe_entry_src=probe,
            mut_file="picosha2.h",
            mut_old="inline word_t ch(word_t x, word_t y, word_t z) { return (x & y) ^ ((~x) & z); }",
            mut_new="inline word_t ch(word_t x, word_t y, word_t z) { return (x & y) ^ (x & z); }",
            probe_argv=["picosha2-oss"], probe_stdin="",
            edge_argv=[""], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {}, "fs": {"/in/artifact.txt": "release-v1"}, "kv": {"expected_prefix": "000000000000"}},
            world_b={"env": {}, "fs": {"/in/artifact.txt": "release-v2"}, "kv": {"expected_prefix": "000000000000"}},
        )

    # 4. metayeti/mINI
    def _mini() -> None:
        d = cpproot / "mINI"
        base = {"mini/ini.h": _read_text(d / "src/mini/ini.h")}
        probe = r'''#include <iostream>
#include <string>
#include "mini/ini.h"

int main() {
    std::string line;
    int sections = 0, keys = 0, comments = 0;
    while (std::getline(std::cin, line)) {
        mINI::INIParser::T_ParseValues vals;
        auto kind = mINI::INIParser::parseLine(line, vals);
        if (kind == mINI::INIParser::PDataType::PDATA_SECTION) sections++;
        else if (kind == mINI::INIParser::PDataType::PDATA_KEYVALUE) {
            keys++;
            std::cout << vals.first << "=" << vals.second << "\n";
        } else if (kind == mINI::INIParser::PDataType::PDATA_COMMENT) comments++;
    }
    std::cout << "sec=" << sections << " kv=" << keys << " cmt=" << comments << "\n";
    return 0;
}
'''
        io_src = r'''#include <iostream>
#include <sstream>
#include <string>
#include "mini/ini.h"
#include "host.hpp"

int main() {
    auto raw = host::fs_read_text("/etc/service.ini").value_or("");
    auto want = host::env_get("WANT_KEY").value_or("port");
    std::istringstream iss(raw);
    std::string line, section, found = "MISSING";
    while (std::getline(iss, line)) {
        mINI::INIParser::T_ParseValues vals;
        auto kind = mINI::INIParser::parseLine(line, vals);
        if (kind == mINI::INIParser::PDataType::PDATA_SECTION) section = vals.first;
        else if (kind == mINI::INIParser::PDataType::PDATA_KEYVALUE && vals.first == want) {
            found = section + ":" + vals.second;
        }
    }
    host::fs_write_text("/out/found.txt", found);
    host::kv_set("ini_res", found);
    std::cout << found << "\n";
    return 0;
}
'''
        _add_repo_bundle(
            tasks, lang="cpp", short="mini", repo_slug="metayeti/mINI",
            base_files=base, entry_file="main.cpp", probe_entry_src=probe,
            mut_file="mini/ini.h",
            mut_old="			if (firstCharacter == ';')",
            mut_new="			if (firstCharacter == ';' || firstCharacter == '#')",
            probe_argv=[], probe_stdin="[server]\n#hash=kept_or_comment\n;semi comment\nport = 8080\n",
            edge_argv=[], edge_stdin="[a]\nk1 = v1\n[b]\nk2 = v2\n",
            io_entry_src=io_src,
            world_a={"env": {"WANT_KEY": "port"}, "fs": {"/etc/service.ini": "[http]\nport=8080\nhost=0.0.0.0\n"}, "kv": {}},
            world_b={"env": {"WANT_KEY": "host"}, "fs": {"/etc/service.ini": "[http]\nport=9090\nhost=127.0.0.1\n"}, "kv": {}},
        )

    # 5. Neargye/semver
    def _cpp_semver() -> None:
        d = cpproot / "semver"
        base = {"semver.hpp": _read_text(d / "include/semver.hpp")}
        probe = r'''#include <iostream>
#include <string>
#include "semver.hpp"

int main(int argc, char **argv) {
    std::string s1 = (argc > 1) ? argv[1] : "1.2.3-alpha.2";
    std::string s2 = (argc > 2) ? argv[2] : "1.2.3-alpha.10";
    semver::version<> v1, v2;
    bool ok1 = static_cast<bool>(semver::parse(s1, v1));
    bool ok2 = static_cast<bool>(semver::parse(s2, v2));
    int cmp = (v1 < v2) ? -1 : ((v1 > v2) ? 1 : 0);
    std::cout << ok1 << "," << ok2 << ",cmp=" << cmp << "," << v1.to_string() << "\n";
    return 0;
}
'''
        io_src = r'''#include <iostream>
#include <string>
#include "semver.hpp"
#include "host.hpp"

int main() {
    auto cur_s = host::fs_read_text("/app/VERSION").value_or("0.0.0");
    auto min_s = host::env_get("MIN_VER").value_or("1.0.0");
    semver::version<> cur, minv;
    semver::parse(cur_s, cur);
    semver::parse(min_s, minv);
    std::string gate = (cur >= minv) ? "ALLOW" : "BLOCK";
    std::string out = gate + ":" + cur.to_string();
    host::fs_write_text("/out/gate.txt", out);
    host::kv_set("release_gate", gate);
    std::cout << out << "\n";
    return 0;
}
'''
        _add_repo_bundle(
            tasks, lang="cpp", short="neargye-semver", repo_slug="Neargye/semver",
            base_files=base, entry_file="main.cpp", probe_entry_src=probe,
            mut_file="semver.hpp",
            mut_old="  if (lhs.size() != rhs.size())\n    return lhs.size() < rhs.size() ? -1 : 1;",
            mut_new="  if (lhs.size() != rhs.size())\n    return lhs.size() < rhs.size() ? 1 : -1;",
            probe_argv=["1.2.3-alpha.2", "1.2.3-alpha.10"], probe_stdin="",
            edge_argv=["2.0.0-rc.1", "2.0.0"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {"MIN_VER": "1.5.0"}, "fs": {"/app/VERSION": "1.5.2"}, "kv": {}},
            world_b={"env": {"MIN_VER": "1.5.0"}, "fs": {"/app/VERSION": "1.5.0-rc.1"}, "kv": {}},
        )

    # 6. d-bahr/CRCpp
    def _crcpp() -> None:
        d = cpproot / "CRCpp"
        base = {"CRC.h": _read_text(d / "inc/CRC.h")}
        probe = r'''#include <cstdint>
#include <iomanip>
#include <iostream>
#include <string>
#include "CRC.h"

int main(int argc, char **argv) {
    std::string s = (argc > 1) ? argv[1] : "123456789";
    std::uint32_t c32 = CRC::Calculate(s.data(), s.size(), CRC::CRC_32());
    std::uint16_t c16 = CRC::Calculate(s.data(), s.size(), CRC::CRC_16_CCITTFALSE());
    std::cout << std::hex << c32 << ":" << c16 << "\n";
    return 0;
}
'''
        io_src = r'''#include <cstdint>
#include <iomanip>
#include <iostream>
#include <sstream>
#include <string>
#include "CRC.h"
#include "host.hpp"

int main() {
    auto data = host::fs_read_text("/pkt/frame.dat").value_or("");
    auto algo = host::env_get("CRC_ALGO").value_or("crc32");
    std::ostringstream oss;
    if (algo == "crc16") {
        oss << std::hex << CRC::Calculate(data.data(), data.size(), CRC::CRC_16_CCITTFALSE());
    } else {
        oss << std::hex << CRC::Calculate(data.data(), data.size(), CRC::CRC_32());
    }
    std::string out = algo + "=" + oss.str();
    host::fs_write_text("/out/crc.txt", out);
    host::kv_set("last_crc", oss.str());
    std::cout << out << "\n";
    return 0;
}
'''
        _add_repo_bundle(
            tasks, lang="cpp", short="crcpp", repo_slug="d-bahr/CRCpp",
            base_files=base, entry_file="main.cpp", probe_entry_src=probe,
            mut_file="CRC.h",
            mut_old="                remainder = static_cast<CRCType>((remainder & CRC_HIGHEST_BIT_MASK) ? ((remainder << 1) ^ parameters.polynomial) : (remainder << 1));",
            mut_new="                remainder = static_cast<CRCType>((remainder & CRC_HIGHEST_BIT_MASK) ? ((remainder << 1) ^ (parameters.polynomial ^ 1)) : (remainder << 1));",
            probe_argv=["123456789"], probe_stdin="",
            edge_argv=["wave12a-frame"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {"CRC_ALGO": "crc32"}, "fs": {"/pkt/frame.dat": "PACKET-01"}, "kv": {}},
            world_b={"env": {"CRC_ALGO": "crc16"}, "fs": {"/pkt/frame.dat": "PACKET-01"}, "kv": {}},
        )

    # 7. chmike/CxxUrl
    def _cxxurl() -> None:
        d = cpproot / "CxxUrl"
        base = {
            "string.hpp": _read_text(d / "string.hpp"),
            "url.hpp": _read_text(d / "url.hpp"),
            "url.cpp": _read_text(d / "url.cpp"),
        }
        probe = r'''#include <iostream>
#include <string>
#include "url.hpp"

int main(int argc, char **argv) {
    std::string raw = (argc > 1) ? argv[1] : "git+https://user@host.io:8443/a/b?k=1#frag";
    try {
        Url u(raw);
        std::cout << "scheme=" << u.scheme() << " host=" << u.host()
                  << " port=" << u.port() << " path=" << u.path()
                  << " q=" << u.query().size() << "\n";
    } catch (const std::exception &e) {
        std::cout << "ERR:" << e.what() << "\n";
    }
    return 0;
}
'''
        io_src = r'''#include <iostream>
#include <string>
#include "url.hpp"
#include "host.hpp"

int main() {
    auto raw = host::fs_read_text("/cfg/endpoint.url").value_or("https://localhost/");
    auto fallback_port = host::env_get("DEFAULT_PORT").value_or("443");
    Url u(raw);
    std::string port = u.port().empty() ? fallback_port : u.port();
    std::string out = u.scheme() + "|" + u.host() + ":" + port + u.path();
    host::fs_write_text("/out/endpoint.txt", out);
    host::kv_set("endpoint_host", u.host());
    std::cout << out << "\n";
    return 0;
}
'''
        _add_repo_bundle(
            tasks, lang="cpp", short="cxxurl", repo_slug="chmike/CxxUrl",
            base_files=base, entry_file="main.cpp", probe_entry_src=probe,
            mut_file="url.cpp",
            mut_old="        if (!is_alnum(c=*s)&&c!='+'&&c!='-'&&c!='.')",
            mut_new="        if (!is_alnum(c=*s)&&c!='-'&&c!='.')",
            probe_argv=["git+https://host.io:8443/repo?ref=main"], probe_stdin="",
            edge_argv=["http://example.com/p/q?x=1&y=2#top"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {"DEFAULT_PORT": "443"}, "fs": {"/cfg/endpoint.url": "https://api.acme.dev/v2/jobs"}, "kv": {}},
            world_b={"env": {"DEFAULT_PORT": "8080"}, "fs": {"/cfg/endpoint.url": "http://svc.internal:9000/metrics"}, "kv": {}},
            extra_load_files=["url.hpp"],
        )

    # 8. p-ranav/argparse
    def _argparse() -> None:
        d = cpproot / "tabulate"
        base = {"argparse/argparse.hpp": _read_text(d / "include/argparse/argparse.hpp")}
        probe = r'''#include <iostream>
#include <string>
#include "argparse/argparse.hpp"

int main(int argc, char **argv) {
    argparse::ArgumentParser prog("tool");
    prog.add_argument("-n", "--count").default_value(1).scan<'i', int>();
    prog.add_argument("--scale").default_value(1.5).scan<'g', double>();
    prog.add_argument("--dry-run").default_value(false).implicit_value(true);
    try {
        prog.parse_args(argc, argv);
        std::cout << "count=" << prog.get<int>("--count")
                  << " scale=" << prog.get<double>("--scale")
                  << " dry=" << prog.get<bool>("--dry-run") << "\n";
    } catch (const std::exception &e) {
        std::cout << "ERR:" << e.what() << "\n";
    }
    return 0;
}
'''
        io_src = r'''#include <iostream>
#include <sstream>
#include <string>
#include <vector>
#include "argparse/argparse.hpp"
#include "host.hpp"

int main() {
    auto flags = host::fs_read_text("/cfg/cli.args").value_or("");
    auto def_n = host::env_get("DEF_COUNT").value_or("2");
    std::vector<std::string> av{"runner"};
    std::istringstream iss(flags);
    std::string tok;
    while (iss >> tok) av.push_back(tok);
    argparse::ArgumentParser prog("runner");
    prog.add_argument("-n", "--count").default_value(std::stoi(def_n)).scan<'i', int>();
    prog.add_argument("--verbose").default_value(false).implicit_value(true);
    prog.parse_args(av);
    std::string out = "n=" + std::to_string(prog.get<int>("--count")) + ",v=" + (prog.get<bool>("--verbose") ? "1" : "0");
    host::fs_write_text("/out/parsed.txt", out);
    host::kv_set("cli_parsed", out);
    std::cout << out << "\n";
    return 0;
}
'''
        _add_repo_bundle(
            tasks, lang="cpp", short="argparse", repo_slug="p-ranav/argparse",
            base_files=base, entry_file="main.cpp", probe_entry_src=probe,
            mut_file="argparse/argparse.hpp",
            mut_old="      case '8':\n      case '9':\n        return true;",
            mut_new="      case '8':\n        return true;",
            probe_argv=["-n", "-9", "--dry-run"], probe_stdin="",
            edge_argv=["--count", "4", "--scale", "2.25"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {"DEF_COUNT": "3"}, "fs": {"/cfg/cli.args": "--count 7 --verbose"}, "kv": {}},
            world_b={"env": {"DEF_COUNT": "3"}, "fs": {"/cfg/cli.args": "--verbose"}, "kv": {}},
        )

    for name, fn in [
        ("dropbox/json11", _json11),
        ("ReneNyffenegger/cpp-base64", _cpp_base64),
        ("okdshin/PicoSHA2", _picosha2),
        ("metayeti/mINI", _mini),
        ("Neargye/semver", _cpp_semver),
        ("d-bahr/CRCpp", _crcpp),
        ("chmike/CxxUrl", _cxxurl),
        ("p-ranav/argparse", _argparse),
    ]:
        try_add(name, fn)

    return tasks


# ===========================================================================
# Rust Real-World OSS Repositories (8 repos -> 40 tasks, 16 causal pairs)
# ===========================================================================

def _clean_rust_crate_file(src: str, mod_prefix: str) -> str:
    """Adapt an OSS crate file to live cleanly inside `mod <mod_prefix>` by stripping
    multi-line inner crate attributes (`#![...]`) and rewriting `crate::` paths."""
    out: list[str] = []
    i = 0
    n = len(src)
    while i < n:
        if src[i : i + 3] == "#![":
            depth = 0
            j = i + 2
            in_str = False
            while j < n:
                ch = src[j]
                if in_str:
                    if ch == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if ch == '"':
                        in_str = False
                else:
                    if ch == '"':
                        in_str = True
                    elif ch == "[":
                        depth += 1
                    elif ch == "]":
                        depth -= 1
                        if depth == 0:
                            j += 1
                            break
                j += 1
            i = j
            continue
        out.append(src[i])
        i += 1
    text = "".join(out)
    text = text.replace("crate::", f"crate::{mod_prefix}::")
    return text


def build_rust_oss_tasks(oss_root: Path, skipped: list[dict[str, str]]) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    rroot = oss_root / "rust"

    def try_add(name: str, fn: Any) -> None:
        try:
            fn()
        except Exception as exc:
            skipped.append({"language": "rust", "repo": name, "error": str(exc)})

    # 1. rhysd/tinyjson
    def _tinyjson() -> None:
        d = rroot / "tinyjson/src"
        base = {
            f"tinyjson/{'mod.rs' if p.name == 'lib.rs' else p.name}": _clean_rust_crate_file(_read_text(p), "tinyjson")
            for p in sorted(d.glob("*.rs"))
        }
        probe = r'''mod tinyjson;
use std::io::Read;
use tinyjson::JsonValue;

fn main() {
    let mut input = String::new();
    std::io::stdin().read_to_string(&mut input).unwrap();
    match input.parse::<JsonValue>() {
        Ok(v) => println!("OK:{}", v.stringify().unwrap()),
        Err(e) => println!("ERR:{}", e),
    }
}
'''
        io_src = r'''mod tinyjson;
use tinyjson::JsonValue;

fn main() {
    let raw = host::fs_read_text("/in/config.json").unwrap_or_else(|_| "{}".to_string());
    let key = host::env_get("PICK_KEY").unwrap_or_else(|| "mode".to_string());
    let v: JsonValue = raw.parse().unwrap();
    let val = v.get::<std::collections::HashMap<String, JsonValue>>()
        .and_then(|m| m.get(&key))
        .map(|x| x.stringify().unwrap())
        .unwrap_or_else(|| "null".to_string());
    let out = format!("{}={}", key, val);
    host::fs_write_text("/out/picked.txt", &out);
    host::kv_set("picked", &val);
    println!("{}", out);
}
'''
        _add_repo_bundle(
            tasks, lang="rust", short="tinyjson", repo_slug="rhysd/tinyjson",
            base_files=base, entry_file="main.rs", probe_entry_src=probe,
            mut_file="tinyjson/parser.rs",
            mut_old="            '0' => s.push('0'),",
            mut_new="            '0' => { s.push('0'); while let Some('0'..='9') = self.chars.peek() { s.push(self.consume_no_skip().unwrap()); } },",
            probe_argv=[], probe_stdin='{"code":007}',
            edge_argv=[], edge_stdin='{"arr":[1,-2.5,true,null]}',
            io_entry_src=io_src,
            world_a={"env": {"PICK_KEY": "port"}, "fs": {"/in/config.json": '{"port":8080,"mode":"fast"}'}, "kv": {}},
            world_b={"env": {"PICK_KEY": "mode"}, "fs": {"/in/config.json": '{"port":8080,"mode":"safe"}'}, "kv": {}},
            extra_load_files=["tinyjson/mod.rs"],
        )

    # 2. dtolnay/semver
    def _rust_semver() -> None:
        d = rroot / "semver/src"
        base: dict[str, str] = {}
        for p in sorted(d.glob("*.rs")):
            if p.name == "serde.rs":
                continue
            rel = "semver/mod.rs" if p.name == "lib.rs" else f"semver/{p.name}"
            txt = _clean_rust_crate_file(_read_text(p), "semver")
            txt = re.sub(r"extern crate alloc;\s*", "", txt)
            txt = txt.replace("crate::semver::alloc::", "std::")
            txt = re.sub(r"(?<![A-Za-z0-9_:])alloc::", "std::", txt)
            base[rel] = txt
        probe = r'''mod semver;
use semver::{Version, VersionReq};

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let req_s = args.get(1).map(|s| s.as_str()).unwrap_or("^1.2.3");
    let ver_s = args.get(2).map(|s| s.as_str()).unwrap_or("1.4.0-alpha.1");
    let req = VersionReq::parse(req_s).unwrap();
    let ver = Version::parse(ver_s).unwrap();
    println!("matches={} ver={}", req.matches(&ver), ver);
}
'''
        io_src = r'''mod semver;
use semver::{Version, VersionReq};

fn main() {
    let req_s = host::fs_read_text("/pkg/req.txt").unwrap_or_else(|_| "^1.0".to_string());
    let ver_s = host::env_get("CANDIDATE_VER").unwrap_or_else(|| "1.0.0".to_string());
    let req = VersionReq::parse(req_s.trim()).unwrap();
    let ver = Version::parse(ver_s.trim()).unwrap();
    let ok = req.matches(&ver);
    let out = format!("{}:{}", ver, if ok { "OK" } else { "DENY" });
    host::fs_write_text("/out/decision.txt", &out);
    host::kv_set("semver_ok", if ok { "1" } else { "0" });
    println!("{}", out);
}
'''
        _add_repo_bundle(
            tasks, lang="rust", short="semver", repo_slug="dtolnay/semver",
            base_files=base, entry_file="main.rs", probe_entry_src=probe,
            mut_file="semver/eval.rs",
            mut_old="    if ver.pre.is_empty() {\n        return true;\n    }",
            mut_new="    if ver.pre.is_empty() || !ver.pre.is_empty() {\n        return true;\n    }",
            probe_argv=["^1.2.0", "1.3.0-alpha.1"], probe_stdin="",
            edge_argv=["~1.2.3", "1.3.0"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {"CANDIDATE_VER": "1.8.2"}, "fs": {"/pkg/req.txt": "^1.4.0"}, "kv": {}},
            world_b={"env": {"CANDIDATE_VER": "2.0.0"}, "fs": {"/pkg/req.txt": "^1.4.0"}, "kv": {}},
            extra_load_files=["semver/mod.rs"],
        )

    # 3. RazrFalcon/xmlparser
    def _xmlparser() -> None:
        d = rroot / "xmlparser/src"
        base = {
            f"xmlparser/{'mod.rs' if p.name == 'lib.rs' else p.name}": (
                _clean_rust_crate_file(_read_text(p), "xmlparser").replace("...", "..=")
                if p.name == "xmlchar.rs"
                else _clean_rust_crate_file(_read_text(p), "xmlparser")
            )
            for p in sorted(d.glob("*.rs"))
        }
        probe = r'''mod xmlparser;
use std::io::Read;
use xmlparser::{Token, Tokenizer};

fn main() {
    let mut xml = String::new();
    std::io::stdin().read_to_string(&mut xml).unwrap();
    let mut elems = 0usize;
    let mut attrs = 0usize;
    let mut texts = 0usize;
    for tok in Tokenizer::from(xml.as_str()) {
        match tok {
            Ok(Token::ElementStart { .. }) => elems += 1,
            Ok(Token::Attribute { .. }) => attrs += 1,
            Ok(Token::Text { text }) if !text.trim().is_empty() => texts += 1,
            Ok(_) => {}
            Err(e) => { println!("ERR:{}", e); return; }
        }
    }
    println!("elems={} attrs={} texts={}", elems, attrs, texts);
}
'''
        io_src = r'''mod xmlparser;
use xmlparser::{Token, Tokenizer};

fn main() {
    let xml = host::fs_read_text("/in/feed.xml").unwrap_or_default();
    let target_attr = host::env_get("ATTR_NAME").unwrap_or_else(|| "id".to_string());
    let mut found = String::from("NONE");
    let mut elem_cnt = 0usize;
    for tok in Tokenizer::from(xml.as_str()) {
        match tok {
            Ok(Token::ElementStart { .. }) => elem_cnt += 1,
            Ok(Token::Attribute { local, value, .. }) if local.as_str() == target_attr => {
                found = value.as_str().to_string();
            }
            _ => {}
        }
    }
    let out = format!("elems={} {}={}", elem_cnt, target_attr, found);
    host::fs_write_text("/out/xml.txt", &out);
    host::kv_set("xml_attr", &found);
    println!("{}", out);
}
'''
        _add_repo_bundle(
            tasks, lang="rust", short="xmlparser", repo_slug="RazrFalcon/xmlparser",
            base_files=base, entry_file="main.rs", probe_entry_src=probe,
            mut_file="xmlparser/xmlchar.rs",
            mut_old="        matches!(*self, b' ' | b'\\t' | b'\\n' | b'\\r')",
            mut_new="        matches!(*self, b' ' | b'\\n' | b'\\r')",
            probe_argv=[], probe_stdin="<root\tid=\"42\"><item>ok</item></root>",
            edge_argv=[], edge_stdin="<doc a='1' b=\"2\"><!-- c --><x/></doc>",
            io_entry_src=io_src,
            world_a={"env": {"ATTR_NAME": "ver"}, "fs": {"/in/feed.xml": "<pkg ver=\"3.1\"><bin/></pkg>"}, "kv": {}},
            world_b={"env": {"ATTR_NAME": "env"}, "fs": {"/in/feed.xml": "<pkg env=\"prod\"><bin/><lib/></pkg>"}, "kv": {}},
            extra_load_files=["xmlparser/mod.rs"],
        )

    # 4. KokaKiwi/rust-hex
    def _rust_hex() -> None:
        d = rroot / "rust-hex/src"
        base: dict[str, str] = {}
        for name in ("lib.rs", "error.rs"):
            rel = "hex/mod.rs" if name == "lib.rs" else f"hex/{name}"
            txt = _clean_rust_crate_file(_read_text(d / name), "hex")
            txt = re.sub(r"extern crate alloc;\s*", "", txt)
            txt = txt.replace('#[cfg(feature = "alloc")]', "")
            txt = txt.replace('#[cfg(feature = "std")]', "")
            txt = txt.replace("alloc::", "std::")
            base[rel] = txt
        probe = r'''mod hex;

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let msg = args.get(1).map(|s| s.as_str()).unwrap_or("Wave12A");
    let enc = hex::encode(msg.as_bytes());
    let dec = String::from_utf8(hex::decode(&enc).unwrap()).unwrap();
    println!("{}|{}", enc, dec);
}
'''
        io_src = r'''mod hex;

fn main() {
    let raw = host::fs_read_text("/in/bytes.txt").unwrap_or_default();
    let upper = host::env_get("HEX_UPPER").unwrap_or_else(|| "0".to_string()) == "1";
    let out = if upper { hex::encode_upper(raw.as_bytes()) } else { hex::encode(raw.as_bytes()) };
    host::fs_write_text("/out/encoded.hex", &out);
    host::kv_set("hex_out", &out);
    println!("{}", out);
}
'''
        _add_repo_bundle(
            tasks, lang="rust", short="rust-hex", repo_slug="KokaKiwi/rust-hex",
            base_files=base, entry_file="main.rs", probe_entry_src=probe,
            mut_file="hex/mod.rs",
            mut_old="const HEX_CHARS_LOWER: &[u8; 16] = b\"0123456789abcdef\";",
            mut_new="const HEX_CHARS_LOWER: &[u8; 16] = b\"0123456789ABCDEF\";",
            probe_argv=["jazz~"], probe_stdin="",
            edge_argv=["deadbeef"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {"HEX_UPPER": "0"}, "fs": {"/in/bytes.txt": "z~{}"}, "kv": {}},
            world_b={"env": {"HEX_UPPER": "1"}, "fs": {"/in/bytes.txt": "z~{}"}, "kv": {}},
            extra_load_files=["hex/error.rs"],
        )

    # 5. rust-lang/glob
    def _rust_glob() -> None:
        d = rroot / "glob/src"
        lib_txt = _clean_rust_crate_file(_read_text(d / "lib.rs"), "glob_lib")
        base = {"glob_lib.rs": lib_txt}
        probe = r'''mod glob_lib;
use glob_lib::{MatchOptions, Pattern};

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let pat = Pattern::new(args.get(1).map(|s| s.as_str()).unwrap_or("src/**/*.rs")).unwrap();
    let opts = MatchOptions {
        case_sensitive: true,
        require_literal_separator: true,
        require_literal_leading_dot: false,
    };
    let mut hits = 0usize;
    for path in args.iter().skip(2) {
        let m = pat.matches_with(path, opts);
        if m { hits += 1; }
        println!("{}={}", path, m);
    }
    println!("hits={}", hits);
}
'''
        io_src = r'''mod glob_lib;
use glob_lib::Pattern;

fn main() {
    let pat_s = host::env_get("GLOB_PAT").unwrap_or_else(|| "*.rs".to_string());
    let listing = host::fs_read_text("/in/files.txt").unwrap_or_default();
    let pat = Pattern::new(pat_s.trim()).unwrap();
    let matched: Vec<&str> = listing.lines().filter(|l| pat.matches(l.trim())).collect();
    let out = matched.join(",");
    host::fs_write_text("/out/matched.txt", &out);
    host::kv_set("glob_count", &matched.len().to_string());
    println!("n={} [{}]", matched.len(), out);
}
'''
        _add_repo_bundle(
            tasks, lang="rust", short="glob", repo_slug="rust-lang/glob",
            base_files=base, entry_file="main.rs", probe_entry_src=probe,
            mut_file="glob_lib.rs",
            mut_old="        self.matches_from(true, str.chars(), 0, options) == Match",
            mut_new="        { let mut o = options; o.case_sensitive = false; self.matches_from(true, str.chars(), 0, o) == Match }",
            probe_argv=["src/*.rs", "src/Main.rs", "src/lib.rs", "src/a/b.rs"], probe_stdin="",
            edge_argv=["**/test_[0-9].rs", "a/b/test_4.rs", "a/test_x.rs"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {"GLOB_PAT": "src/*.rs"}, "fs": {"/in/files.txt": "src/a.rs\nsrc/b.txt\nbin/c.rs\n"}, "kv": {}},
            world_b={"env": {"GLOB_PAT": "**/*.rs"}, "fs": {"/in/files.txt": "src/a.rs\nsrc/b.txt\nbin/c.rs\n"}, "kv": {}},
        )

    # 6. srijs/rust-crc32fast (pure stdlib baseline + combine + table)
    def _rust_crc32fast() -> None:
        d = rroot / "rust-crc32fast/src"
        mod_rs = (
            "pub mod table;\n"
            "pub mod baseline;\n"
            "pub mod combine;\n"
            "pub struct Hasher { state: u32, amount: u64 }\n"
            "impl Hasher {\n"
            "    pub fn new() -> Self { Self { state: 0, amount: 0 } }\n"
            "    pub fn update(&mut self, buf: &[u8]) { self.state = baseline::update_fast_16(self.state, buf); self.amount += buf.len() as u64; }\n"
            "    pub fn finalize(self) -> u32 { self.state }\n"
            "    pub fn combine(&mut self, other: &Self) { self.state = combine::combine(self.state, other.state, other.amount); self.amount += other.amount; }\n"
            "}\n"
        )
        base = {
            "crc32/mod.rs": mod_rs,
            "crc32/table.rs": _clean_rust_crate_file(_read_text(d / "table.rs"), "crc32"),
            "crc32/baseline.rs": _clean_rust_crate_file(_read_text(d / "baseline.rs"), "crc32"),
            "crc32/combine.rs": _clean_rust_crate_file(_read_text(d / "combine.rs"), "crc32"),
        }
        probe = r'''mod crc32;
use crc32::Hasher;

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let p1 = args.get(1).map(|s| s.as_str()).unwrap_or("12345");
    let p2 = args.get(2).map(|s| s.as_str()).unwrap_or("6789");
    let mut h1 = Hasher::new();
    h1.update(p1.as_bytes());
    let mut h2 = Hasher::new();
    h2.update(p2.as_bytes());
    h1.combine(&h2);
    println!("{:08x}", h1.finalize());
}
'''
        io_src = r'''mod crc32;
use crc32::Hasher;

fn main() {
    let part_a = host::fs_read_text("/chunks/a.bin").unwrap_or_default();
    let part_b = host::fs_read_text("/chunks/b.bin").unwrap_or_default();
    let mut ha = Hasher::new();
    ha.update(part_a.as_bytes());
    let mut hb = Hasher::new();
    hb.update(part_b.as_bytes());
    ha.combine(&hb);
    let out = format!("{:08x}", ha.finalize());
    host::fs_write_text("/out/crc32.hex", &out);
    host::kv_set("combined_crc32", &out);
    println!("{}", out);
}
'''
        _add_repo_bundle(
            tasks, lang="rust", short="crc32fast", repo_slug="srijs/rust-crc32fast",
            base_files=base, entry_file="main.rs", probe_entry_src=probe,
            mut_file="crc32/baseline.rs",
            mut_old="    !crc\n}",
            mut_new="    crc\n}",
            probe_argv=["12345", "6789"], probe_stdin="",
            edge_argv=["hello-", "world-2026"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {}, "fs": {"/chunks/a.bin": "alpha-", "/chunks/b.bin": "omega"}, "kv": {}},
            world_b={"env": {}, "fs": {"/chunks/a.bin": "alpha-", "/chunks/b.bin": "delta"}, "kv": {}},
            extra_load_files=["crc32/mod.rs", "crc32/combine.rs"],
        )

    # 7. maciejhirsz/json-rust
    def _json_rust() -> None:
        d = rroot / "json-rust/src"
        base: dict[str, str] = {}
        for p in sorted(d.rglob("*.rs")):
            rel_sub = p.relative_to(d).as_posix()
            rel = "json_rs/mod.rs" if rel_sub == "lib.rs" else f"json_rs/{rel_sub}"
            txt = _clean_rust_crate_file(_read_text(p), "json_rs")
            base[rel] = txt
        probe = r'''mod json_rs;

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let src = args.get(1).map(|s| s.as_str()).unwrap_or("{\"a\":10,\"b\":[1,2,3]}");
    match json_rs::parse(src) {
        Ok(v) => println!("OK:a={} len={} dump={}", v["a"], v["b"].len(), v.dump()),
        Err(e) => println!("ERR:{}", e),
    }
}
'''
        io_src = r'''mod json_rs;

fn main() {
    let doc = host::fs_read_text("/in/order.json").unwrap_or_else(|_| "{}".to_string());
    let field = host::env_get("ORDER_FIELD").unwrap_or_else(|| "total".to_string());
    let parsed = json_rs::parse(&doc).unwrap();
    let val = parsed[field.as_str()].dump();
    host::fs_write_text("/out/field.txt", &val);
    host::kv_set(&field, &val);
    println!("{}={}", field, val);
}
'''
        _add_repo_bundle(
            tasks, lang="rust", short="json-rust", repo_slug="maciejhirsz/json-rust",
            base_files=base, entry_file="main.rs", probe_entry_src=probe,
            mut_file="json_rs/codegen.rs",
            mut_old="            JsonValue::Boolean(true)      => self.write(b\"true\"),",
            mut_new="            JsonValue::Boolean(true)      => self.write(b\"TRUE\"),",
            probe_argv=['{"a":10,"ok":true,"b":[1,2]}'], probe_stdin="",
            edge_argv=['{"a":-5,"b":[true,false,null]}'], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {"ORDER_FIELD": "total"}, "fs": {"/in/order.json": '{"total":149,"paid":true}'}, "kv": {}},
            world_b={"env": {"ORDER_FIELD": "paid"}, "fs": {"/in/order.json": '{"total":149,"paid":false}'}, "kv": {}},
            extra_load_files=["json_rs/mod.rs"],
        )

    # 8. marshallpierce/rust-base64 (alphabet + encode/decode general_purpose)
    def _rust_base64() -> None:
        d = rroot / "rust-base64/src"
        base: dict[str, str] = {}
        for p in sorted(d.rglob("*.rs")):
            rel_sub = p.relative_to(d).as_posix()
            if "test" in rel_sub or rel_sub.startswith("read/") or rel_sub.startswith("write/"):
                continue
            rel = "b64/mod.rs" if rel_sub == "lib.rs" else f"b64/{rel_sub}"
            txt = _clean_rust_crate_file(_read_text(p), "b64")
            txt = re.sub(r"extern crate alloc;\s*", "", txt)
            txt = txt.replace('#[cfg(feature = "alloc")]', "")
            txt = txt.replace('#[cfg(feature = "std")]', "")
            txt = txt.replace('#[cfg(any(feature = "alloc", test))]', "")
            txt = txt.replace('#[cfg(any(feature = "std", test))]', "")
            txt = txt.replace("alloc::", "std::")
            if rel_sub == "lib.rs":
                txt = re.sub(r"(?:pub\s+)?mod\s+(read|write);", "", txt)
            if rel_sub == "engine/mod.rs":
                txt = re.sub(r"#\[cfg\(test\)\]\s*mod tests;", "", txt)
            base[rel] = txt
        probe = r'''mod b64;
use b64::engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD};
use b64::Engine;

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let msg = args.get(1).map(|s| s.as_str()).unwrap_or("wave12a-b64");
    let e1 = STANDARD.encode(msg.as_bytes());
    let e2 = URL_SAFE_NO_PAD.encode(msg.as_bytes());
    let dec = String::from_utf8(STANDARD.decode(&e1).unwrap()).unwrap();
    println!("{}|{}|{}", e1, e2, dec);
}
'''
        io_src = r'''mod b64;
use b64::engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD};
use b64::Engine;

fn main() {
    let data = host::fs_read_text("/in/tok.txt").unwrap_or_default();
    let mode = host::env_get("B64_MODE").unwrap_or_else(|| "std".to_string());
    let out = if mode == "url" { URL_SAFE_NO_PAD.encode(data.as_bytes()) } else { STANDARD.encode(data.as_bytes()) };
    host::fs_write_text("/out/tok.b64", &out);
    host::kv_set("b64_val", &out);
    println!("{}", out);
}
'''
        _add_repo_bundle(
            tasks, lang="rust", short="rust-base64", repo_slug="marshallpierce/rust-base64",
            base_files=base, entry_file="main.rs", probe_entry_src=probe,
            mut_file="b64/alphabet.rs",
            mut_old="pub(crate) const PADDING_SYMBOL: Symbol = Symbol(b'=');",
            mut_new="pub(crate) const PADDING_SYMBOL: Symbol = Symbol(b'_');",
            probe_argv=["ab"], probe_stdin="",
            edge_argv=[">>>???"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {"B64_MODE": "std"}, "fs": {"/in/tok.txt": ">>>???"}, "kv": {}},
            world_b={"env": {"B64_MODE": "url"}, "fs": {"/in/tok.txt": ">>>???"}, "kv": {}},
            extra_load_files=["b64/mod.rs"],
        )

    for name, fn in [
        ("rhysd/tinyjson", _tinyjson),
        ("dtolnay/semver", _rust_semver),
        ("RazrFalcon/xmlparser", _xmlparser),
        ("KokaKiwi/rust-hex", _rust_hex),
        ("rust-lang/glob", _rust_glob),
        ("srijs/rust-crc32fast", _rust_crc32fast),
        ("maciejhirsz/json-rust", _json_rust),
        ("marshallpierce/rust-base64", _rust_base64),
    ]:
        try_add(name, fn)

    return tasks


# ===========================================================================
# Java Real-World OSS Repositories (8 repos -> 40 tasks, 16 causal pairs)
# ===========================================================================

def build_java_oss_tasks(oss_root: Path, skipped: list[dict[str, str]]) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    jroot = oss_root / "java"

    def try_add(name: str, fn: Any) -> None:
        try:
            fn()
        except Exception as exc:
            skipped.append({"language": "java", "repo": name, "error": str(exc)})

    # 1. ralfstx/minimal-json
    def _minimal_json() -> None:
        d = jroot / "minimal-json/com.eclipsesource.json/src/main/java"
        base = {p.relative_to(d).as_posix(): _read_text(p) for p in sorted(d.rglob("*.java"))}
        probe = r'''import com.eclipsesource.json.*;
public class Main {
    public static void main(String[] args) {
        String raw = args.length > 0 ? args[0] : "{\"n\":007}";
        try {
            JsonObject obj = Json.parse(raw).asObject();
            System.out.println("OK:" + obj.toString());
        } catch (ParseException e) {
            System.out.println("PARSE_ERR:" + e.getMessage());
        }
    }
}
'''
        io_src = r'''import com.eclipsesource.json.*;
public class Main {
    public static void main(String[] args) {
        String raw = Host.fsReadText("/cfg/app.json");
        String env = Host.envGet("DEPLOY_ENV");
        JsonObject obj = Json.parse(raw).asObject();
        int replicas = obj.getInt("replicas", 1) + ("prod".equals(env) ? 2 : 0);
        obj.set("replicas", replicas).set("env", env);
        String out = obj.toString();
        Host.fsWriteText("/out/merged.json", out);
        Host.kvSet("replicas", String.valueOf(replicas));
        System.out.println(out);
    }
}
'''
        _add_repo_bundle(
            tasks, lang="java", short="minimal-json", repo_slug="ralfstx/minimal-json",
            base_files=base, entry_file="Main.java", probe_entry_src=probe,
            mut_file="com/eclipsesource/json/JsonParser.java",
            mut_old="    if (firstDigit != '0') {",
            mut_new="    if (firstDigit >= '0') {",
            probe_argv=['{"n":007}'], probe_stdin="",
            edge_argv=['{"a":[1,2,3],"ok":true,"s":"hi"}'], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {"DEPLOY_ENV": "prod"}, "fs": {"/cfg/app.json": '{"replicas":3}'}, "kv": {}},
            world_b={"env": {"DEPLOY_ENV": "dev"}, "fs": {"/cfg/app.json": '{"replicas":3}'}, "kv": {}},
            extra_load_files=["com/eclipsesource/json/Json.java"],
        )

    # 2. vdurmont/semver4j
    def _semver4j() -> None:
        d = jroot / "semver4j/src/main/java"
        base = {p.relative_to(d).as_posix(): _read_text(p) for p in sorted(d.rglob("*.java"))}
        probe = r'''import com.vdurmont.semver4j.Semver;
public class Main {
    public static void main(String[] args) {
        String ver = args.length > 0 ? args[0] : "1.4.7-alpha.1";
        String req = args.length > 1 ? args[1] : ">=1.4.0 <2.0.0";
        Semver v = new Semver(ver, Semver.SemverType.NPM);
        System.out.println("next=" + v.nextMinor().getValue() + "|sat=" + v.satisfies(req));
    }
}
'''
        io_src = r'''import com.vdurmont.semver4j.Semver;
public class Main {
    public static void main(String[] args) {
        String cur = Host.fsReadText("/pkg/ver.txt").trim();
        String req = Host.envGet("SEMVER_REQ");
        Semver v = new Semver(cur, Semver.SemverType.NPM);
        boolean ok = v.satisfies(req);
        String out = v.getValue() + "|" + ok + "|" + v.nextPatch().getValue();
        Host.fsWriteText("/out/semver.txt", out);
        Host.kvSet("semver_sat", String.valueOf(ok));
        System.out.println(out);
    }
}
'''
        _add_repo_bundle(
            tasks, lang="java", short="semver4j", repo_slug="vdurmont/semver4j",
            base_files=base, entry_file="Main.java", probe_entry_src=probe,
            mut_file="com/vdurmont/semver4j/Semver.java",
            mut_old="        return with(this.major, this.minor + 1, 0, false, false);",
            mut_new="        return with(this.major, this.minor + 1, this.patch, false, false);",
            probe_argv=["1.4.7", ">=1.4.0 <2.0.0"], probe_stdin="",
            edge_argv=["2.1.0-beta.2", "^2.0.0"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {"SEMVER_REQ": ">=1.2.0 <2.0.0"}, "fs": {"/pkg/ver.txt": "1.6.3\n"}, "kv": {}},
            world_b={"env": {"SEMVER_REQ": ">=2.0.0"}, "fs": {"/pkg/ver.txt": "1.6.3\n"}, "kv": {}},
            extra_load_files=["com/vdurmont/semver4j/Range.java"],
        )

    # 3. stleary/JSON-java
    def _json_java() -> None:
        d = jroot / "JSON-java/src/main/java"
        base = {p.relative_to(d).as_posix(): _read_text(p) for p in sorted(d.rglob("*.java"))}
        probe = r'''import org.json.*;
public class Main {
    public static void main(String[] args) {
        String csv = args.length > 0 ? args[0] : "id,name,val\n1,a,10\n2,b,25\n";
        JSONArray arr = CDL.toJSONArray(csv);
        int sum = 0;
        for (int i = 0; i < arr.length(); i++) sum += Integer.parseInt(arr.getJSONObject(i).getString("val"));
        System.out.println("rows=" + arr.length() + " sum=" + sum + " ptr=" + arr.query("/1/name"));
    }
}
'''
        io_src = r'''import org.json.*;
public class Main {
    public static void main(String[] args) {
        String csv = Host.fsReadText("/in/table.csv");
        String ptr = Host.envGet("JSON_PTR");
        JSONArray arr = CDL.toJSONArray(csv);
        String picked = String.valueOf(arr.query(ptr));
        String out = "rows=" + arr.length() + ",val=" + picked;
        Host.fsWriteText("/out/query.txt", out);
        Host.kvSet("ptr_val", picked);
        System.out.println(out);
    }
}
'''
        _add_repo_bundle(
            tasks, lang="java", short="json-java", repo_slug="stleary/JSON-java",
            base_files=base, entry_file="Main.java", probe_entry_src=probe,
            mut_file="org/json/CDL.java",
            mut_old="        return toJSONArray(string, ',');",
            mut_new="        return toJSONArray(string, ';');",
            probe_argv=["id,name,val\n1,a,10\n2,b,25\n"], probe_stdin="",
            edge_argv=["k,v,val\nx,\"q,1\",7\ny,z,3\n"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {"JSON_PTR": "/0/city"}, "fs": {"/in/table.csv": "id,city\n1,Zurich\n2,Oslo\n"}, "kv": {}},
            world_b={"env": {"JSON_PTR": "/1/city"}, "fs": {"/in/table.csv": "id,city\n1,Zurich\n2,Oslo\n"}, "kv": {}},
            extra_load_files=["org/json/JSONPointer.java"],
        )

    # 4. zafarkhaja/jsemver
    def _jsemver() -> None:
        d = jroot / "jsemver/src/main/java"
        base = {p.relative_to(d).as_posix(): _read_text(p) for p in sorted(d.rglob("*.java"))}
        probe = r'''import com.github.zafarkhaja.semver.Version;
public class Main {
    public static void main(String[] args) {
        Version a = Version.parse(args.length > 0 ? args[0] : "1.2.3+build.1");
        Version b = Version.parse(args.length > 1 ? args[1] : "1.2.3");
        int cmp = a.compareTo(b);
        boolean sat = a.satisfies(">=1.0.0 & <2.0.0");
        System.out.println("cmp=" + Integer.signum(cmp) + " sat=" + sat + " next=" + a.nextMinorVersion());
    }
}
'''
        io_src = r'''import com.github.zafarkhaja.semver.Version;
public class Main {
    public static void main(String[] args) {
        String ver = Host.fsReadText("/app/ver.txt").trim();
        String expr = Host.envGet("POLICY_EXPR");
        Version v = Version.parse(ver);
        boolean ok = v.satisfies(expr);
        String out = v.toString() + "=>" + ok;
        Host.fsWriteText("/out/policy.txt", out);
        Host.kvSet("policy_ok", String.valueOf(ok));
        System.out.println(out);
    }
}
'''
        _add_repo_bundle(
            tasks, lang="java", short="jsemver", repo_slug="zafarkhaja/jsemver",
            base_files=base, entry_file="Main.java", probe_entry_src=probe,
            mut_file="com/github/zafarkhaja/semver/Version.java",
            mut_old="        if (this.buildIds.length == 0 || other.buildIds.length == 0) {\n            result = -1 * result;",
            mut_new="        if (this.buildIds.length == 0 || other.buildIds.length == 0) {\n            result = 1 * result;",
            probe_argv=["1.2.3+build.1", "1.2.3"], probe_stdin="",
            edge_argv=["2.0.0-alpha.1", "2.0.0-alpha.2"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {"POLICY_EXPR": ">=1.0.0 & <2.0.0"}, "fs": {"/app/ver.txt": "1.9.1\n"}, "kv": {}},
            world_b={"env": {"POLICY_EXPR": ">=2.0.0 & <3.0.0"}, "fs": {"/app/ver.txt": "1.9.1\n"}, "kv": {}},
            extra_load_files=["com/github/zafarkhaja/semver/VersionParser.java"],
        )

    # 5. google/diff-match-patch
    def _diff_match_patch() -> None:
        p = jroot / "diff-match-patch/java/src/name/fraser/neil/plaintext/diff_match_patch.java"
        base = {"name/fraser/neil/plaintext/diff_match_patch.java": _read_text(p)}
        probe = r'''import java.util.*;
import name.fraser.neil.plaintext.diff_match_patch;
public class Main {
    public static void main(String[] args) {
        String a = args.length > 0 ? args[0] : "kitten";
        String b = args.length > 1 ? args[1] : "sitting";
        diff_match_patch dmp = new diff_match_patch();
        LinkedList<diff_match_patch.Diff> diffs = dmp.diff_main(a, b);
        dmp.diff_cleanupSemantic(diffs);
        int lev = dmp.diff_levenshtein(diffs);
        System.out.println("lev=" + lev + " ops=" + diffs.size());
    }
}
'''
        io_src = r'''import java.util.*;
import name.fraser.neil.plaintext.diff_match_patch;
public class Main {
    public static void main(String[] args) {
        String oldTxt = Host.fsReadText("/doc/v1.txt");
        String newTxt = Host.fsReadText("/doc/v2.txt");
        diff_match_patch dmp = new diff_match_patch();
        LinkedList<diff_match_patch.Diff> diffs = dmp.diff_main(oldTxt, newTxt);
        int lev = dmp.diff_levenshtein(diffs);
        LinkedList<diff_match_patch.Patch> patches = dmp.patch_make(oldTxt, diffs);
        Object[] res = dmp.patch_apply(patches, oldTxt);
        String patched = (String) res[0];
        Host.fsWriteText("/out/patched.txt", patched);
        Host.kvSet("levenshtein", String.valueOf(lev));
        System.out.println("lev=" + lev + " eq=" + patched.equals(newTxt));
    }
}
'''
        _add_repo_bundle(
            tasks, lang="java", short="diff-match-patch", repo_slug="google/diff-match-patch",
            base_files=base, entry_file="Main.java", probe_entry_src=probe,
            mut_file="name/fraser/neil/plaintext/diff_match_patch.java",
            mut_old="        levenshtein += Math.max(insertions, deletions);",
            mut_new="        levenshtein += insertions + deletions;",
            probe_argv=["kitten", "sitting"], probe_stdin="",
            edge_argv=["abcdef", "azced"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {}, "fs": {"/doc/v1.txt": "alpha beta", "/doc/v2.txt": "alpha gamma"}, "kv": {}},
            world_b={"env": {}, "fs": {"/doc/v1.txt": "alpha beta", "/doc/v2.txt": "omega beta"}, "kv": {}},
        )

    # 6. apache/commons-codec (standalone Soundex + Hex + Base32 subset)
    def _commons_codec() -> None:
        d = jroot / "commons-codec/src/main/java"
        keep = [
            "org/apache/commons/codec/Encoder.java",
            "org/apache/commons/codec/Decoder.java",
            "org/apache/commons/codec/StringEncoder.java",
            "org/apache/commons/codec/EncoderException.java",
            "org/apache/commons/codec/DecoderException.java",
            "org/apache/commons/codec/language/Soundex.java",
            "org/apache/commons/codec/language/SoundexUtils.java",
        ]
        base = {rel: _read_text(d / rel) for rel in keep}
        probe = r'''import org.apache.commons.codec.language.Soundex;
public class Main {
    public static void main(String[] args) {
        Soundex sx = new Soundex();
        StringBuilder sb = new StringBuilder();
        String[] words = args.length > 0 ? args : new String[]{"Ashcraft", "Robert", "Rupert"};
        for (int i = 0; i < words.length; i++) {
            if (i > 0) sb.append(",");
            sb.append(words[i]).append("=").append(sx.soundex(words[i]));
        }
        System.out.println(sb.toString());
    }
}
'''
        io_src = r'''import org.apache.commons.codec.language.Soundex;
public class Main {
    public static void main(String[] args) {
        String nameA = Host.fsReadText("/in/name_a.txt").trim();
        String nameB = Host.fsReadText("/in/name_b.txt").trim();
        Soundex sx = new Soundex();
        String ca = sx.soundex(nameA);
        String cb = sx.soundex(nameB);
        String out = ca + "|" + cb + "|same=" + ca.equals(cb);
        Host.fsWriteText("/out/soundex.txt", out);
        Host.kvSet("soundex_match", String.valueOf(ca.equals(cb)));
        System.out.println(out);
    }
}
'''
        _add_repo_bundle(
            tasks, lang="java", short="commons-codec", repo_slug="apache/commons-codec",
            base_files=base, entry_file="Main.java", probe_entry_src=probe,
            mut_file="org/apache/commons/codec/language/Soundex.java",
            mut_old="        final char[] out = { '0', '0', '0', '0' };",
            mut_new="        final char[] out = { '9', '9', '9', '9' };",
            probe_argv=["Tymczak", "Lee", "Pfister"], probe_stdin="",
            edge_argv=["Ashcraft", "Ashcroft", "Robert"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {}, "fs": {"/in/name_a.txt": "Robert\n", "/in/name_b.txt": "Rupert\n"}, "kv": {}},
            world_b={"env": {}, "fs": {"/in/name_a.txt": "Robert\n", "/in/name_b.txt": "Rubin\n"}, "kv": {}},
            extra_load_files=["org/apache/commons/codec/language/SoundexUtils.java"],
        )

    # 7. osiegmar/FastCSV
    def _fastcsv() -> None:
        d = jroot / "FastCSV/lib/src/main/java"
        base = {
            p.relative_to(d).as_posix(): _read_text(p)
            for p in sorted(d.rglob("*.java"))
            if not p.name.endswith("module-info.java")
        }
        probe = r'''import de.siegmar.fastcsv.reader.*;
public class Main {
    public static void main(String[] args) {
        String csv = args.length > 0 ? args[0] : "a,b\n1,\"x,y\"\n\n2,z\n";
        int rows = 0, fields = 0;
        try (CsvReader<CsvRecord> r = CsvReader.builder().ofCsvRecord(csv)) {
            for (CsvRecord rec : r) {
                rows++;
                fields += rec.getFieldCount();
            }
        } catch (Exception e) {
            System.out.println("ERR:" + e.getMessage());
            return;
        }
        System.out.println("rows=" + rows + " fields=" + fields);
    }
}
'''
        io_src = r'''import de.siegmar.fastcsv.reader.*;
public class Main {
    public static void main(String[] args) throws Exception {
        String csv = Host.fsReadText("/in/sales.csv");
        String col = Host.envGet("SUM_COL");
        int total = 0, rows = 0;
        try (CsvReader<NamedCsvRecord> r = CsvReader.builder().ofNamedCsvRecord(csv)) {
            for (NamedCsvRecord rec : r) {
                rows++;
                total += Integer.parseInt(rec.getField(col));
            }
        }
        String out = "rows=" + rows + " " + col + "=" + total;
        Host.fsWriteText("/out/agg.txt", out);
        Host.kvSet("csv_total", String.valueOf(total));
        System.out.println(out);
    }
}
'''
        _add_repo_bundle(
            tasks, lang="java", short="fastcsv", repo_slug="osiegmar/FastCSV",
            base_files=base, entry_file="Main.java", probe_entry_src=probe,
            mut_file="de/siegmar/fastcsv/reader/CsvReader.java",
            mut_old="        private boolean skipEmptyLines = true;",
            mut_new="        private boolean skipEmptyLines = false;",
            probe_argv=["a,b\n1,\"x,y\"\n\n2,z\n"], probe_stdin="",
            edge_argv=["k,v\n\"a\"\"b\",10\nc,20\n"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {"SUM_COL": "qty"}, "fs": {"/in/sales.csv": "sku,qty,price\nA,3,10\nB,5,20\n"}, "kv": {}},
            world_b={"env": {"SUM_COL": "price"}, "fs": {"/in/sales.csv": "sku,qty,price\nA,3,10\nB,5,20\n"}, "kv": {}},
            extra_load_files=["de/siegmar/fastcsv/reader/CsvRecord.java"],
        )

    # 8. commonmark/commonmark-java
    def _commonmark() -> None:
        d = jroot / "commonmark-java/commonmark/src/main/java"
        base = {
            p.relative_to(d).as_posix(): _read_text(p)
            for p in sorted(d.rglob("*.java"))
            if not p.name.endswith("module-info.java")
        }
        probe = r'''import org.commonmark.node.Node;
import org.commonmark.parser.Parser;
import org.commonmark.renderer.html.HtmlRenderer;
public class Main {
    public static void main(String[] args) {
        String md = args.length > 0 ? args[0] : "###### Deep *Heading*\n";
        Parser parser = Parser.builder().build();
        Node doc = parser.parse(md);
        String html = HtmlRenderer.builder().build().render(doc).trim();
        System.out.println(html);
    }
}
'''
        io_src = r'''import org.commonmark.node.Node;
import org.commonmark.parser.Parser;
import org.commonmark.renderer.html.HtmlRenderer;
public class Main {
    public static void main(String[] args) {
        String md = Host.fsReadText("/docs/readme.md");
        String escape = Host.envGet("ESCAPE_HTML");
        Parser parser = Parser.builder().build();
        Node doc = parser.parse(md);
        HtmlRenderer renderer = HtmlRenderer.builder().escapeHtml("1".equals(escape)).build();
        String html = renderer.render(doc).trim();
        Host.fsWriteText("/out/readme.html", html);
        Host.kvSet("html_len", String.valueOf(html.length()));
        System.out.println(html);
    }
}
'''
        _add_repo_bundle(
            tasks, lang="java", short="commonmark", repo_slug="commonmark/commonmark-java",
            base_files=base, entry_file="Main.java", probe_entry_src=probe,
            mut_file="org/commonmark/internal/HeadingParser.java",
            mut_old="        if (level == 0 || level > 6) {",
            mut_new="        if (level == 0 || level > 5) {",
            probe_argv=["###### Deep *Heading*\n"], probe_stdin="",
            edge_argv=["# Title\n\n- item **one**\n- `code`\n"], edge_stdin="",
            io_entry_src=io_src,
            world_a={"env": {"ESCAPE_HTML": "1"}, "fs": {"/docs/readme.md": "# Hi\n\n<b>raw</b>\n"}, "kv": {}},
            world_b={"env": {"ESCAPE_HTML": "0"}, "fs": {"/docs/readme.md": "# Hi\n\n<b>raw</b>\n"}, "kv": {}},
            extra_load_files=["org/commonmark/parser/Parser.java"],
        )

    for name, fn in [
        ("ralfstx/minimal-json", _minimal_json),
        ("vdurmont/semver4j", _semver4j),
        ("stleary/JSON-java", _json_java),
        ("zafarkhaja/jsemver", _jsemver),
        ("google/diff-match-patch", _diff_match_patch),
        ("apache/commons-codec", _commons_codec),
        ("osiegmar/FastCSV", _fastcsv),
        ("commonmark/commonmark-java", _commonmark),
    ]:
        try_add(name, fn)

    return tasks


# ===========================================================================
# Export, 2x Live Python Bridge Replay, and Pair Verification
# ===========================================================================

def _export_one_task(task: dict[str, Any]) -> dict[str, Any]:
    exported = export_multilang_example(task, trace_format="compact", reasoning_channel="thinking")
    toks = _measure_row_tokens(exported["messages"])
    exported["metadata"].update(toks)
    exported["split_component"] = _sha256(f"wave12a:{exported['family']}")
    if (exported.get("metadata") or {}).get("pairId"):
        exported["pair_id"] = exported["metadata"]["pairId"]
    return exported


def _verify_rows_via_live_bridge(rows: list[dict[str, Any]], hash_seed: str) -> dict[str, str]:
    env = {**os.environ, "PYTHONHASHSEED": hash_seed}
    proc = subprocess.Popen(
        [sys.executable, str(_REPO_ROOT / "tools" / "tinker-execution-py.py")],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None
    seq = 0

    def req(op: str, **payload: Any) -> dict[str, Any]:
        nonlocal seq
        seq += 1
        proc.stdin.write(_json_compact({"id": seq, "op": op, **payload}) + "\n")
        proc.stdin.flush()
        raw = proc.stdout.readline()
        if not raw:
            err = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"Bridge closed unexpectedly during {op}: {err}")
        resp = json.loads(raw)
        if not resp.get("ok"):
            raise RuntimeError(f"Bridge op {op} failed: {resp}")
        return resp["result"]

    digests: dict[str, str] = {}
    try:
        for row in rows:
            st = req("start", task=row["task"])
            sid = st["sessionId"]
            init_msgs = st["messages"]
            if row["messages"][: len(init_msgs)] != init_msgs:
                raise RuntimeError(f"Initial messages mismatch on {row['id']} (seed={hash_seed})")
            idx = len(init_msgs)
            obs_acc: list[dict[str, Any]] = []
            while idx < len(row["messages"]):
                msg = row["messages"][idx]
                idx += 1
                if msg.get("role") != "assistant":
                    raise RuntimeError(f"Expected assistant message at {idx - 1} in {row['id']}")
                step_res = req("step", sessionId=sid, action=msg)
                for obs in step_res.get("messages") or []:
                    if idx >= len(row["messages"]) or row["messages"][idx] != obs:
                        raise RuntimeError(f"Observation mismatch on {row['id']} (seed={hash_seed})")
                    obs_acc.append(obs)
                    idx += 1
                if step_res.get("done"):
                    if not step_res["grade"]["success"]:
                        raise RuntimeError(f"Replay grade failed on {row['id']}: {step_res['grade']}")
                    break
            gr = req("grade", sessionId=sid)
            if not gr.get("success"):
                raise RuntimeError(f"Final grade failed on {row['id']}: {gr}")
            req("close", sessionId=sid)
            digests[row["id"]] = _sha256([row["sourceHash"], init_msgs, obs_acc, gr["success"]])
    finally:
        if proc.stdin:
            proc.stdin.close()
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()
        proc.wait(timeout=10)
    return digests


def main() -> int:
    parser = argparse.ArgumentParser(description="Build & verify Wave 12A Track B Real-OSS Polyglot dataset")
    parser.add_argument("--oss-root", type=Path, default=DEFAULT_OSS_ROOT)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--workers", type=int, default=3, help="Max compilation/exec workers (<= 3 for RAM safety)")
    args = parser.parse_args()

    workers = max(1, min(3, int(args.workers)))
    started = datetime.now(timezone.utc).isoformat()
    args.output_dir.mkdir(parents=True, exist_ok=True)

    clone_errors = ensure_oss_repos(args.oss_root)
    skipped_repos: list[dict[str, str]] = []
    candidates = (
        build_c_oss_tasks(args.oss_root, skipped_repos)
        + build_cpp_oss_tasks(args.oss_root, skipped_repos)
        + build_rust_oss_tasks(args.oss_root, skipped_repos)
        + build_java_oss_tasks(args.oss_root, skipped_repos)
    )
    print(
        f"[wave12a-oss] Built {len(candidates)} candidate OSS tasks "
        f"({len(clone_errors)} clone errs, {len(skipped_repos)} skipped repos); "
        f"compiling & verifying with workers={workers}...",
        flush=True,
    )

    rows: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        fmap = {pool.submit(_export_one_task, t): t for t in candidates}
        for idx, fut in enumerate(concurrent.futures.as_completed(fmap), 1):
            t = fmap[fut]
            try:
                row = fut.result()
                m = row["metadata"]
                if (
                    m["initialPromptTokens"] > MAX_INITIAL_PROMPT_TOKENS
                    or m["totalContextTokens"] > MAX_TOTAL_CONTEXT_TOKENS
                    or m["maxTurnTokens"] > MAX_TURN_TOKENS
                ):
                    raise RuntimeError(
                        f"Token budget exceeded: init={m['initialPromptTokens']} "
                        f"ctx={m['totalContextTokens']} turn={m['maxTurnTokens']}"
                    )
                rows.append(row)
            except Exception as exc:
                errors.append({
                    "id": t["id"],
                    "language": t["language"],
                    "repo": t["metadata"]["repo"],
                    "error": str(exc)[:600],
                })
                print(f"[wave12a-oss] SKIP {t['id']} ({t['metadata']['repo']}): {str(exc)[:220]}", file=sys.stderr, flush=True)
            if idx % 20 == 0 or idx == len(candidates):
                print(f"[wave12a-oss] Progress: {idx}/{len(candidates)} ({len(rows)} ok, {len(errors)} skipped)", flush=True)

    # Fault-tolerant pair cleanup: drop orphan half-pairs or non-diverging pairs cleanly
    by_pair: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        pid = (r.get("metadata") or {}).get("pairId")
        if pid:
            by_pair.setdefault(pid, []).append(r)

    drop_ids: set[str] = set()
    verified_pairs = 0
    identical_prompt_pairs = 0
    pairs_by_lang: Counter[str] = Counter()
    pairs_by_kind: Counter[str] = Counter()

    for pid, members in sorted(by_pair.items()):
        if len(members) != 2:
            for m in members:
                drop_ids.add(m["id"])
            errors.append({"id": pid, "language": members[0]["task"]["language"], "repo": members[0]["metadata"]["repo"], "error": "orphan half-pair dropped"})
            continue
        members.sort(key=lambda x: str((x.get("metadata") or {}).get("pairSide", "")))
        a, b = members[0], members[1]
        a_out = a["task"].get("expectedOutcome") or a["task"].get("expectedCli")
        b_out = b["task"].get("expectedOutcome") or b["task"].get("expectedCli")
        a_w = a["task"].get("expectedFinalWorld")
        b_w = b["task"].get("expectedFinalWorld")
        if a_out == b_out and a_w == b_w:
            drop_ids.add(a["id"])
            drop_ids.add(b["id"])
            errors.append({"id": pid, "language": a["task"]["language"], "repo": a["metadata"]["repo"], "error": "pair failed to diverge; dropped"})
            continue
        if "identical-prompt-pair" in (a.get("metadata") or {}).get("features", []):
            res = _audit_causal_prefix_pair(a["messages"], b["messages"])
            if not res.get("passed") or not res.get("testedDivergence"):
                drop_ids.add(a["id"])
                drop_ids.add(b["id"])
                errors.append({"id": pid, "language": a["task"]["language"], "repo": a["metadata"]["repo"], "error": f"causal prefix failed: {res}"})
                continue
            identical_prompt_pairs += 1
        verified_pairs += 1
        pairs_by_lang[a["task"]["language"]] += 1
        pairs_by_kind[str(a["metadata"].get("pairKind", "unknown"))] += 1

    rows = [r for r in rows if r["id"] not in drop_ids]
    rows.sort(key=lambda r: r["id"])

    # 2x Live Python Bridge Replay (PYTHONHASHSEED=101 and 202)
    print(f"[wave12a-oss] Running 2x live Python bridge replay on {len(rows)} rows (PYTHONHASHSEED=101 & 202)...", flush=True)
    d1 = _verify_rows_via_live_bridge(rows, HASH_SEED_1)
    d2 = _verify_rows_via_live_bridge(rows, HASH_SEED_2)
    if d1 != d2:
        raise RuntimeError("2x live Python bridge replay digest mismatch across PYTHONHASHSEED=101 vs 202!")
    for r in rows:
        r["metadata"]["liveBridge2xVerified"] = True
        r["metadata"]["liveBridgeReplayDigest"] = d1[r["id"]]

    by_lang = dict(sorted(Counter(r["task"]["language"] for r in rows).items()))
    by_cat = dict(sorted(Counter(r["metadata"]["category"] for r in rows).items()))
    repos = sorted({r["metadata"]["repo"] for r in rows})
    repos_by_lang = {
        lang: sorted({r["metadata"]["repo"] for r in rows if r["task"]["language"] == lang})
        for lang in sorted(by_lang.keys())
    }

    out_path = args.output_dir / "track_b_oss_polyglot.jsonl"
    with out_path.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(_json_compact(r) + "\n")

    if errors or skipped_repos or clone_errors:
        err_path = args.output_dir / "track_b_errors.jsonl"
        with err_path.open("w", encoding="utf-8") as fh:
            for e in [*clone_errors, *skipped_repos, *errors]:
                fh.write(_json_compact(e) + "\n")

    summary = {
        "started": started,
        "finished": datetime.now(timezone.utc).isoformat(),
        "tasks": len(rows),
        "skipped_errors": len(errors),
        "by_language": by_lang,
        "by_category": by_cat,
        "distinct_repos": len(repos),
        "repos": repos,
        "repos_by_language": {k: len(v) for k, v in repos_by_lang.items()},
        "distinct_families": len({r["family"] for r in rows}),
        "verified_pairs": verified_pairs,
        "identical_prompt_pairs": identical_prompt_pairs,
        "pairs_by_language": dict(sorted(pairs_by_lang.items())),
        "pairs_by_kind": dict(sorted(pairs_by_kind.items())),
        "native_2x_all_passed": all(r["metadata"].get("native2xVerified") for r in rows),
        "trace_parity_all_passed": all(r["metadata"].get("traceParityVerified") for r in rows),
        "live_bridge_2x_all_passed": all(r["metadata"].get("liveBridge2xVerified") for r in rows),
        "output_path": str(out_path),
    }
    (args.output_dir / "track_b_oss_summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
