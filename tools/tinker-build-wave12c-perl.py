#!/usr/bin/env python3
"""Wave 12C Track A — Native Perl (`perl` + Built-In `DB::DB` Semantic Tracer) Dataset Builder.

Builds >= 100 verified native Perl execution tasks across >= 20 distinct families and
>= 42 complete causal counterfactual pairs covering:
  - Scalar vs list context (`@arr`, `wantarray`, comma operator, `reverse`, slices)
  - References, nested AoH/HoA aliasing vs deep copy, autovivification traps vs guards
  - `my` lexical scoping vs `local` dynamic scoping, closures, loop-var capture
  - Regex engine (greedy vs non-greedy, lookahead/lookbehind, `$1/$2/$3`, `s///g`, `/m`/`/s`, `split`)
  - `eval { ... }; if ($@)` exception handling & `$@` clobber traps, uncaught `die`
  - `tie` (tied scalar/hash/array) & `use overload` operator overloading
  - `map` / `grep` (in-place `$_` alias mutation vs copy) & `sort` (`<=>` vs `cmp`, Schwartzian transform)
  - Multi-file `.pm` packages (`code.load` with `mode="imports"|"outline"|"symbol"`, OOP `bless` + `@ISA`)
  - CLI tasks (`@ARGV` / `STDIN` / `STDOUT` / `STDERR` / exit codes)
  - Stateful Host I/O (`Host::env_get`, `Host::fs_*`, `Host::kv_*`, `Host::http_request` with batched parallel reads)

Verification:
  - 2x uninstrumented native `perl` (with distinct `PERL_HASH_SEED`s) + 1x `Devel::TinkerTrace` (`DB::DB`) parity
  - 2x live bridge replay through `tools/tinker-execution-py.py` (`PYTHONHASHSEED=101` & `202`)
  - 100% causal pair divergence verification
  - Exact `cl100k_base` token budget verification
"""

from __future__ import annotations

import argparse
from collections import Counter
import concurrent.futures
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_VENV_SITE = Path("/home/werg/tracing-js-self/.venv-tinker/lib")
if _VENV_SITE.exists():
    for _sp in sorted(_VENV_SITE.glob("python*/site-packages")):
        if str(_sp) not in sys.path:
            sys.path.append(str(_sp))

import tiktoken  # type: ignore[import-not-found]  # noqa: E402

_TRAINING_DIR = str(_REPO_ROOT / "training")
if _TRAINING_DIR not in sys.path:
    sys.path.insert(0, _TRAINING_DIR)

from tinker_multilang import export_multilang_example  # noqa: E402
from tinker_py.execution import _audit_causal_prefix_pair  # noqa: E402

_ENC = tiktoken.get_encoding("cl100k_base")
BRIDGE_SCRIPT = _REPO_ROOT / "tools/tinker-execution-py.py"
DEFAULT_OUT = _REPO_ROOT / "runs/wave12c-perl-hairy-oss/track_a_perl.jsonl"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _json_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _msg_tokens(msg: dict[str, Any]) -> int:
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
    return len(_ENC.encode("\n".join(parts), disallowed_special=()))


def _measure_tokens(messages: list[dict[str, Any]]) -> dict[str, int]:
    init_end = 0
    for i, m in enumerate(messages):
        if m.get("role") == "user":
            init_end = i + 1
            break
    init_t = sum(_msg_tokens(m) for m in messages[:init_end])
    turn_t = [_msg_tokens(m) for m in messages[init_end:]]
    return {
        "initialPromptTokens": init_t,
        "totalContextTokens": init_t + sum(turn_t),
        "maxTurnTokens": max(turn_t) if turn_t else 0,
    }


def _task(
    *,
    task_id: str,
    family: str,
    source: str | None = None,
    files: dict[str, str] | None = None,
    entry_file: str | None = None,
    code_load_plan: list[dict[str, Any]] | None = None,
    entry: str = "run",
    args: list[Any] | None = None,
    execution_kind: str = "function",
    argv: list[str] | None = None,
    stdin: str = "",
    world_mode: str = "scripted",
    initial_world: dict[str, Any] | None = None,
    fixture_calls: list[dict[str, Any]] | None = None,
    batch_reads: bool = False,
    pair_id: str | None = None,
    pair_kind: str | None = None,
    features: list[str] | None = None,
    tier: int = 2,
) -> dict[str, Any]:
    feats = sorted(set(["perl", *(features or [])]))
    if files:
        feats = sorted(set([*feats, "multifile", "code-load"]))
    if execution_kind == "cli":
        feats = sorted(set([*feats, "cli"]))
    if world_mode == "stateful":
        feats = sorted(set([*feats, "stateful-world"]))
    if batch_reads:
        feats = sorted(set([*feats, "parallel-reads"]))
    meta: dict[str, Any] = {
        "track": "track-a-perl",
        "wave": "wave12c",
        "language": "perl",
        "features": feats,
    }
    if pair_id:
        meta["pairId"] = pair_id
    if pair_kind:
        meta["pairKind"] = pair_kind
    t: dict[str, Any] = {
        "id": task_id,
        "family": family,
        "language": "perl",
        "entry": entry,
        "args": args if args is not None else [],
        "executionKind": execution_kind,
        "worldMode": world_mode,
        "features": feats,
        "tier": tier,
        "metadata": meta,
    }
    if files is not None:
        t["files"] = files
        t["entryFile"] = entry_file or "main.pl"
        if code_load_plan is not None:
            t["codeLoadPlan"] = code_load_plan
    else:
        assert source is not None
        t["source"] = source
    if execution_kind == "cli":
        t["argv"] = argv or []
        t["stdin"] = stdin
    if initial_world is not None:
        t["initialWorld"] = initial_world
    if fixture_calls is not None:
        t["fixture"] = {"calls": fixture_calls}
    if batch_reads:
        t["batchCommutativeReads"] = True
    return t


def build_perl_task_specs() -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []

    def add_pair(
        base_id: str,
        family: str,
        pair_kind: str,
        spec_a: dict[str, Any],
        spec_b: dict[str, Any],
    ) -> None:
        pid = f"pair-{base_id}"
        tasks.append(_task(task_id=f"{base_id}-a", family=family, pair_id=pid, pair_kind=pair_kind, **spec_a))
        tasks.append(_task(task_id=f"{base_id}-b", family=family, pair_id=pid, pair_kind=pair_kind, **spec_b))

    # =========================================================================
    # Family 1: Scalar vs List Context (`@arr`, `wantarray`, comma, `reverse`)
    # =========================================================================
    for idx, (inp, mult) in enumerate([
        (["perl", "ruby", "awk", "sed"], 2),
        (["alpha", "beta", "gamma"], 3),
        (["x", "yy", "zzz", "wwww", "v"], 1),
    ], 1):
        src_list = f"""use strict;
use warnings;
sub transform {{
    my ($arr) = @_;
    my @rev = reverse @$arr;
    return wantarray ? @rev : join("-", @rev);
}}
sub run {{
    my ($items) = @_;
    my @got = transform($items);
    my $first = (transform($items), scalar(@got));
    my $rev_word = scalar(reverse($got[0]));
    return {{ count => scalar(@got), items => \\@got, comma => $first * {mult}, rev0 => $rev_word }};
}}
1;
"""
        src_scalar = f"""use strict;
use warnings;
sub transform {{
    my ($arr) = @_;
    my @rev = reverse @$arr;
    return wantarray ? @rev : join("-", @rev);
}}
sub run {{
    my ($items) = @_;
    my $got = transform($items);
    my @split_got = split(/-/, $got);
    my $first = (scalar(@split_got), length($got));
    my $rev_word = scalar(reverse($got));
    return {{ count => scalar(@split_got), joined => $got, comma => $first * {mult}, rev0 => $rev_word }};
}}
1;
"""
        add_pair(
            f"perl-ctx-wantarray-{idx}",
            "perl-scalar-list-context",
            "context-flip",
            dict(source=src_list, args=[inp], features=["context", "wantarray", "comma-operator"], tier=2),
            dict(source=src_scalar, args=[inp], features=["context", "wantarray", "comma-operator"], tier=2),
        )

    # Family 2: Array/Hash Slices vs Single Element & Scalar Assignment Counting
    for idx, (nums, keys_sel) in enumerate([
        ([10, 20, 30, 40, 50], ["b", "d"]),
        ([5, 15, 25, 35], ["a", "c"]),
    ], 1):
        src_a = """use strict;
use warnings;
sub run {
    my ($nums, $sel) = @_;
    my %map = (a => $nums->[0], b => $nums->[1], c => $nums->[2], d => $nums->[3]);
    my @slice = @map{@$sel};
    my $count = () = @slice;
    my $sum = 0;
    $sum += $_ for @slice;
    return { mode => "list-slice", count => $count, sum => $sum, vals => \\@slice };
}
1;
"""
        src_b = """use strict;
use warnings;
sub run {
    my ($nums, $sel) = @_;
    my %map = (a => $nums->[0], b => $nums->[1], c => $nums->[2], d => $nums->[3]);
    my $last_val = @map{@$sel};
    my $first_key = $sel->[0];
    my $single = $map{$first_key};
    return { mode => "scalar-slice", last => $last_val, single => $single, diff => $last_val - $single };
}
1;
"""
        add_pair(
            f"perl-slice-ctx-{idx}",
            "perl-slice-context",
            "slice-context-flip",
            dict(source=src_a, args=[nums, keys_sel], features=["slices", "context"], tier=2),
            dict(source=src_b, args=[nums, keys_sel], features=["slices", "context"], tier=2),
        )

    # =========================================================================
    # Family 3: Autovivification Trap vs Guard (`exists $h->{a}{b}`)
    # =========================================================================
    for idx, (tree, probes) in enumerate([
        ({"alpha": {"x": 1}}, [["alpha", "x"], ["beta", "y"], ["gamma", "z"]]),
        ({"svc": {"port": 8080}}, [["db", "host"], ["svc", "port"], ["cache", "ttl"]]),
        ({"root": {}}, [["leaf", "k"], ["root", "missing"], ["extra", "v"]]),
    ], 1):
        src_viv = """use strict;
use warnings;
sub run {
    my ($cfg, $probes) = @_;
    my @hits;
    for my $p (@$probes) {
        my ($ns, $key) = @$p;
        # Autovivification trap: accessing $cfg->{$ns}{$key} creates $cfg->{$ns} = {}!
        push @hits, (exists $cfg->{$ns}{$key} ? 1 : 0);
    }
    my @top_keys = sort keys %$cfg;
    return { hits => \\@hits, top_keys => \\@top_keys, top_count => scalar(@top_keys) };
}
1;
"""
        src_guard = """use strict;
use warnings;
sub run {
    my ($cfg, $probes) = @_;
    my @hits;
    for my $p (@$probes) {
        my ($ns, $key) = @$p;
        # Guarded check avoids autovivifying intermediate hashrefs
        my $found = (exists $cfg->{$ns} && ref($cfg->{$ns}) eq "HASH" && exists $cfg->{$ns}{$key}) ? 1 : 0;
        push @hits, $found;
    }
    my @top_keys = sort keys %$cfg;
    return { hits => \\@hits, top_keys => \\@top_keys, top_count => scalar(@top_keys) };
}
1;
"""
        add_pair(
            f"perl-autoviv-{idx}",
            "perl-autovivification",
            "autovivification-vs-guard",
            dict(source=src_viv, args=[copy.deepcopy(tree), probes], features=["autovivification", "references", "mutation"], tier=3),
            dict(source=src_guard, args=[copy.deepcopy(tree), probes], features=["autovivification", "references", "mutation"], tier=3),
        )

    # =========================================================================
    # Family 4: AoH/HoA Reference Aliasing vs Deep Copy Mutation
    # =========================================================================
    for idx, (records, delta) in enumerate([
        ([{"name": "a", "scores": [1, 2]}, {"name": "b", "scores": [3, 4]}], 10),
        ([{"name": "p", "scores": [5, 0]}, {"name": "q", "scores": [2, 8]}], 7),
        ([{"name": "m", "scores": [10]}, {"name": "n", "scores": [20, 30]}], 4),
    ], 1):
        src_alias = f"""use strict;
use warnings;
sub run {{
    my ($rows) = @_;
    my $shadow = [ map {{ {{ %$_ }} }} @$rows ];
    # Shallow hash copy still shares the inner `scores` arrayref!
    push @{{ $shadow->[0]{{scores}} }}, {delta};
    $shadow->[1]{{scores}}[0] += {delta};
    my $orig_sum = 0;
    for my $r (@$rows) {{
        $orig_sum += $_ for @{{ $r->{{scores}} }};
    }}
    return {{ orig_sum => $orig_sum, shadow0 => $shadow->[0]{{scores}}, orig0 => $rows->[0]{{scores}} }};
}}
1;
"""
        src_deep = f"""use strict;
use warnings;
sub run {{
    my ($rows) = @_;
    my $shadow = [ map {{ {{ name => $_->{{name}}, scores => [ @{{ $_->{{scores}} }} ] }} }} @$rows ];
    # Deep arrayref copy isolates mutations from @$rows
    push @{{ $shadow->[0]{{scores}} }}, {delta};
    $shadow->[1]{{scores}}[0] += {delta};
    my $orig_sum = 0;
    for my $r (@$rows) {{
        $orig_sum += $_ for @{{ $r->{{scores}} }};
    }}
    return {{ orig_sum => $orig_sum, shadow0 => $shadow->[0]{{scores}}, orig0 => $rows->[0]{{scores}} }};
}}
1;
"""
        add_pair(
            f"perl-ref-alias-{idx}",
            "perl-ref-aliasing",
            "shallow-alias-vs-deep-copy",
            dict(source=src_alias, args=[copy.deepcopy(records)], features=["references", "aliasing", "mutation"], tier=3),
            dict(source=src_deep, args=[copy.deepcopy(records)], features=["references", "aliasing", "mutation"], tier=3),
        )

    # =========================================================================
    # Family 5: `local` Dynamic Scoping vs `my` Lexical Scoping
    # =========================================================================
    for idx, (base_rate, override_rate, amounts) in enumerate([
        (10, 25, [100, 200]),
        (5, 18, [80, 120, 40]),
        (12, 30, [50, 150]),
    ], 1):
        src_local = f"""use strict;
use warnings;
our $TAX_PCT = {base_rate};
sub compute_fee {{
    my ($amt) = @_;
    return int(($amt * $TAX_PCT) / 100);
}}
sub run {{
    my ($amounts) = @_;
    my $before = compute_fee($amounts->[0]);
    my $during = 0;
    {{
        local $TAX_PCT = {override_rate};
        $during += compute_fee($_) for @$amounts;
    }}
    my $after = compute_fee($amounts->[0]);
    return {{ before => $before, during => $during, after => $after, final_tax => $TAX_PCT }};
}}
1;
"""
        src_my = f"""use strict;
use warnings;
our $TAX_PCT = {base_rate};
sub compute_fee {{
    my ($amt) = @_;
    return int(($amt * $TAX_PCT) / 100);
}}
sub run {{
    my ($amounts) = @_;
    my $before = compute_fee($amounts->[0]);
    my $during = 0;
    {{
        my $TAX_PCT = {override_rate};
        $during += compute_fee($_) for @$amounts;
    }}
    my $after = compute_fee($amounts->[0]);
    return {{ before => $before, during => $during, after => $after, final_tax => $TAX_PCT }};
}}
1;
"""
        add_pair(
            f"perl-scope-local-my-{idx}",
            "perl-dynamic-vs-lexical-scope",
            "local-vs-my-flip",
            dict(source=src_local, args=[amounts], features=["dynamic-scope", "local-vs-my"], tier=3),
            dict(source=src_my, args=[amounts], features=["dynamic-scope", "local-vs-my"], tier=3),
        )

    # =========================================================================
    # Family 6: Closures & Loop-Variable Capture Semantics
    # =========================================================================
    for idx, (weights, x_val) in enumerate([
        ([2, 5, 8], 3),
        ([1, 4, 7, 10], 2),
    ], 1):
        src_per_iter = """use strict;
use warnings;
sub run {
    my ($weights, $x) = @_;
    my @fns;
    for my $w (@$weights) {
        my $captured = $w;
        push @fns, sub { my ($v) = @_; return $v * $captured + $captured; };
    }
    my @out = map { $_->($x) } @fns;
    return \\@out;
}
1;
"""
        src_shared = """use strict;
use warnings;
sub run {
    my ($weights, $x) = @_;
    my @fns;
    my $shared = 0;
    for my $w (@$weights) {
        $shared = $w;
        push @fns, sub { my ($v) = @_; return $v * $shared + $shared; };
    }
    my @out = map { $_->($x) } @fns;
    return \\@out;
}
1;
"""
        add_pair(
            f"perl-closure-capture-{idx}",
            "perl-closure-capture",
            "lexical-capture-vs-shared",
            dict(source=src_per_iter, args=[weights, x_val], features=["closures", "lexical-scope"], tier=2),
            dict(source=src_shared, args=[weights, x_val], features=["closures", "lexical-scope"], tier=2),
        )

    # =========================================================================
    # Family 7: Regex Greedy vs Non-Greedy Quantifiers (`.*` vs `.*?`)
    # =========================================================================
    for idx, (text,) in enumerate([
        ("<b>one</b> and <b>two</b> and <b>three</b>",),
        ("[k1=10][k2=20][k3=30]",),
        ("start(a)mid(b)end(c)",),
    ], 1):
        pat_g = r"<b>(.*)</b>" if idx == 1 else (r"\[(.*)\]" if idx == 2 else r"\((.*)\)")
        pat_ng = r"<b>(.*?)</b>" if idx == 1 else (r"\[(.*?)\]" if idx == 2 else r"\((.*?)\)")
        src_g = f"""use strict;
use warnings;
sub run {{
    my ($text) = @_;
    my @matches;
    while ($text =~ m{{{pat_g}}}g) {{
        push @matches, $1;
    }}
    return {{ count => scalar(@matches), matches => \\@matches }};
}}
1;
"""
        src_ng = f"""use strict;
use warnings;
sub run {{
    my ($text) = @_;
    my @matches;
    while ($text =~ m{{{pat_ng}}}g) {{
        push @matches, $1;
    }}
    return {{ count => scalar(@matches), matches => \\@matches }};
}}
1;
"""
        add_pair(
            f"perl-regex-greedy-{idx}",
            "perl-regex-quantifiers",
            "greedy-vs-nongreedy",
            dict(source=src_g, args=[text], features=["regex", "quantifiers"], tier=2),
            dict(source=src_ng, args=[text], features=["regex", "quantifiers"], tier=2),
        )

    # =========================================================================
    # Family 8: Regex Lookahead / Lookbehind & Capture Backreferences
    # =========================================================================
    for idx, (line,) in enumerate([
        ("foo=12px bar=30em baz=7px qux=9rem",),
        ("id:101! id:202? id:303! id:404.",),
        ("AA-11 BB-22 CC-33 DD-44",),
    ], 1):
        src_pos = """use strict;
use warnings;
sub run {
    my ($text) = @_;
    my @vals;
    if ($text =~ /px/) {
        @vals = ($text =~ /(?<==)(\\d+)(?=px)/g);
    } elsif ($text =~ /id:/) {
        @vals = ($text =~ /(?<=id:)(\\d+)(?=!)/g);
    } else {
        @vals = ($text =~ /(?<=[A-Z]{2}-)(\\d+)(?=\\s|$)/g);
    }
    my $sum = 0;
    $sum += $_ for @vals;
    return { matched => \\@vals, sum => $sum };
}
1;
"""
        src_neg = """use strict;
use warnings;
sub run {
    my ($text) = @_;
    my @vals;
    if ($text =~ /px/) {
        @vals = ($text =~ /(?<==)(\\d+)(?!px)(?=[a-z]+)/g);
    } elsif ($text =~ /id:/) {
        @vals = ($text =~ /(?<=id:)(\\d+)(?!!)(?=[?.!])/g);
    } else {
        @vals = ($text =~ /(?<=[A-Z]{2}-)(\\d+)(?!\\s*$)\\b/g);
    }
    my $sum = 0;
    $sum += $_ for @vals;
    return { matched => \\@vals, sum => $sum };
}
1;
"""
        add_pair(
            f"perl-regex-lookaround-{idx}",
            "perl-regex-lookaround",
            "positive-vs-negative-lookaround",
            dict(source=src_pos, args=[line], features=["regex", "lookahead", "lookbehind"], tier=3),
            dict(source=src_neg, args=[line], features=["regex", "lookahead", "lookbehind"], tier=3),
        )

    # =========================================================================
    # Family 9: Regex `/m` vs `/s` Flags & `s///ge` Substitution Semantics
    # =========================================================================
    for idx, (doc,) in enumerate([
        ("head: 1\nitem: 4\nitem: 9\ntail: 2",),
        ("key=3\nval=10\nval=20\nend=1",),
    ], 1):
        src_m = """use strict;
use warnings;
sub run {
    my ($doc) = @_;
    my @starts = ($doc =~ /^([a-z]+)[:=]\\s*(\\d+)/gm);
    my $copy = $doc;
    my $subs = ($copy =~ s/(\\d+)/$1 * 2/ge);
    return { flag => "m", captures => \\@starts, subs => $subs, out => $copy };
}
1;
"""
        src_s = """use strict;
use warnings;
sub run {
    my ($doc) = @_;
    my @starts = ($doc =~ /^([a-z]+)[:=]\\s*(.+)/s);
    my $copy = $doc;
    my $subs = ($copy =~ s/(\\d+)/$1 * 2/e);
    return { flag => "s", captures => \\@starts, subs => $subs, out => $copy };
}
1;
"""
        add_pair(
            f"perl-regex-flags-{idx}",
            "perl-regex-flags-subst",
            "multiline-vs-singleline-flag",
            dict(source=src_m, args=[doc], features=["regex", "subst-eval"], tier=3),
            dict(source=src_s, args=[doc], features=["regex", "subst-eval"], tier=3),
        )

    # =========================================================================
    # Family 10: `split` Edge Cases (`split ' '` vs `split / /`, limit `-1` vs `0`)
    # =========================================================================
    for idx, (raw,) in enumerate([
        ("  alpha   beta  gamma  ",),
        ("a,,b,c,,",),
    ], 1):
        if idx == 1:
            src_a = """use strict;
use warnings;
sub run {
    my ($s) = @_;
    my @parts = split ' ', $s;
    return { kind => "awk-space", count => scalar(@parts), parts => \\@parts };
}
1;
"""
            src_b = """use strict;
use warnings;
sub run {
    my ($s) = @_;
    my @parts = split / /, $s;
    return { kind => "literal-space", count => scalar(@parts), parts => \\@parts };
}
1;
"""
        else:
            src_a = """use strict;
use warnings;
sub run {
    my ($s) = @_;
    my @parts = split /,/, $s, -1;
    return { kind => "keep-trailing", count => scalar(@parts), parts => \\@parts };
}
1;
"""
            src_b = """use strict;
use warnings;
sub run {
    my ($s) = @_;
    my @parts = split /,/, $s, 0;
    return { kind => "strip-trailing", count => scalar(@parts), parts => \\@parts };
}
1;
"""
        add_pair(
            f"perl-split-edge-{idx}",
            "perl-split-semantics",
            "split-mode-flip",
            dict(source=src_a, args=[raw], features=["regex", "split"], tier=2),
            dict(source=src_b, args=[raw], features=["regex", "split"], tier=2),
        )

    # =========================================================================
    # Family 11: `sort` Numeric `<=>` vs Lexicographic `cmp` + Schwartzian Transform
    # =========================================================================
    for idx, (vals,) in enumerate([
        (["10", "2", "30", "4", "100", "21"],),
        (["9", "19", "2", "101", "20", "3"],),
        (["-5", "12", "-20", "3", "100", "2"],),
    ], 1):
        src_num = """use strict;
use warnings;
sub run {
    my ($vals) = @_;
    my @sorted = sort { $a <=> $b } @$vals;
    return { op => "<=>", sorted => \\@sorted, first => $sorted[0], last => $sorted[-1] };
}
1;
"""
        src_cmp = """use strict;
use warnings;
sub run {
    my ($vals) = @_;
    my @sorted = sort { $a cmp $b } @$vals;
    return { op => "cmp", sorted => \\@sorted, first => $sorted[0], last => $sorted[-1] };
}
1;
"""
        add_pair(
            f"perl-sort-op-{idx}",
            "perl-sort-comparator",
            "numeric-vs-lex-sort",
            dict(source=src_num, args=[vals], features=["sort", "numeric-vs-string"], tier=2),
            dict(source=src_cmp, args=[vals], features=["sort", "numeric-vs-string"], tier=2),
        )

    # Family 12: `map` / `grep` In-Place `$_` Aliasing vs Copy
    for idx, (nums,) in enumerate([
        ([1, 2, 3, 4, 5],),
        ([10, 15, 20, 25],),
    ], 1):
        src_mutate = """use strict;
use warnings;
sub run {
    my ($nums) = @_;
    # Mutating $_ inside map modifies @$nums in place!
    my @doubled = map { $_ *= 2; $_ + 1 } @$nums;
    my @evens = grep { $_ % 4 == 0 } @$nums;
    return { doubled => \\@doubled, evens => \\@evens, mutated_input => $nums };
}
1;
"""
        src_pure = """use strict;
use warnings;
sub run {
    my ($nums) = @_;
    # Copying $_ into lexical $x preserves @$nums
    my @doubled = map { my $x = $_ * 2; $x + 1 } @$nums;
    my @evens = grep { $_ % 4 == 0 } @$nums;
    return { doubled => \\@doubled, evens => \\@evens, original_input => $nums };
}
1;
"""
        add_pair(
            f"perl-map-alias-{idx}",
            "perl-map-grep-aliasing",
            "inplace-alias-vs-copy",
            dict(source=src_mutate, args=[copy.deepcopy(nums)], features=["map-grep", "aliasing", "mutation"], tier=3),
            dict(source=src_pure, args=[copy.deepcopy(nums)], features=["map-grep", "aliasing", "mutation"], tier=3),
        )

    # =========================================================================
    # Family 13: `eval { ... }; if ($@)` Exception Handling & `$@` Clobbering Trap
    # =========================================================================
    for idx, (ops,) in enumerate([
        ([["div", 20, 4], ["div", 10, 0], ["div", 18, 3]],),
        ([["div", 9, 0], ["div", 15, 5], ["div", 4, 0]],),
    ], 1):
        src_safe = """use strict;
use warnings;
sub cleanup {
    local $@;
    eval { my $tmp = 1 + 1; };
    return 1;
}
sub run {
    my ($ops) = @_;
    my @results;
    for my $op (@$ops) {
        my ($kind, $a, $b) = @$op;
        my $val = eval {
            die "div_by_zero" if $b == 0;
            int($a / $b);
        };
        my $err = $@;
        cleanup();
        if ($err) {
            $err =~ s/\\s+at\\s+.*$//s;
            push @results, "ERR:$err";
        } else {
            push @results, "OK:$val";
        }
    }
    return \\@results;
}
1;
"""
        src_clobber = """use strict;
use warnings;
sub cleanup {
    # Unlocalized eval clobbers global $@!
    eval { my $tmp = 1 + 1; };
    return 1;
}
sub run {
    my ($ops) = @_;
    my @results;
    for my $op (@$ops) {
        my ($kind, $a, $b) = @$op;
        my $val = eval {
            die "div_by_zero" if $b == 0;
            int($a / $b);
        };
        cleanup();
        if ($@) {
            my $err = $@;
            $err =~ s/\\s+at\\s+.*$//s;
            push @results, "ERR:$err";
        } else {
            push @results, defined($val) ? "OK:$val" : "UNDEF";
        }
    }
    return \\@results;
}
1;
"""
        add_pair(
            f"perl-eval-clobber-{idx}",
            "perl-eval-exception-semantics",
            "eval-clobber-guard-vs-trap",
            dict(source=src_safe, args=[ops], features=["eval", "exceptions", "local-vs-my"], tier=3),
            dict(source=src_clobber, args=[ops], features=["eval", "exceptions", "local-vs-my"], tier=3),
        )

    # Family 14: Uncaught `die` vs Caught `eval` Exception Outcome
    for idx, (vals, limit) in enumerate([
        ([3, 7, 12, 4], 10),
        ([1, 5, 20], 15),
    ], 1):
        src_throw = f"""use strict;
use warnings;
sub run {{
    my ($vals) = @_;
    my $sum = 0;
    for my $v (@$vals) {{
        die "limit_exceeded:$v" if $v > {limit};
        $sum += $v;
    }}
    return $sum;
}}
1;
"""
        src_catch = f"""use strict;
use warnings;
sub run {{
    my ($vals) = @_;
    my $sum = 0;
    my $skipped = 0;
    for my $v (@$vals) {{
        eval {{
            die "limit_exceeded:$v" if $v > {limit};
            $sum += $v;
        }};
        if ($@) {{
            $skipped++;
        }}
    }}
    return {{ sum => $sum, skipped => $skipped }};
}}
1;
"""
        add_pair(
            f"perl-die-vs-eval-{idx}",
            "perl-uncaught-die",
            "uncaught-die-vs-caught-eval",
            dict(source=src_throw, args=[vals], features=["eval", "exceptions", "throw"], tier=2),
            dict(source=src_catch, args=[vals], features=["eval", "exceptions"], tier=2),
        )

    # =========================================================================
    # Family 15: `tie` (Tied Scalar & Tied Hash) Semantics
    # =========================================================================
    for idx, (ops,) in enumerate([
        ([["set", "a", 5], ["set", "a", 12], ["set", "b", -3], ["get", "a"], ["get", "b"]],),
        ([["set", "k", 10], ["set", "k", 4], ["set", "m", 7], ["get", "k"], ["get", "m"]],),
    ], 1):
        src_clamp = """use strict;
use warnings;
{
    package ClampedHash;
    sub TIEHASH {
        my ($class, $min, $max) = @_;
        return bless { min => $min, max => $max, data => {}, writes => 0 }, $class;
    }
    sub STORE {
        my ($self, $k, $v) = @_;
        $v = $self->{min} if $v < $self->{min};
        $v = $self->{max} if $v > $self->{max};
        $self->{data}{$k} = $v;
        $self->{writes}++;
    }
    sub FETCH {
        my ($self, $k) = @_;
        return $self->{data}{$k} // 0;
    }
    sub writes { $_[0]->{writes} }
}
sub run {
    my ($ops) = @_;
    my %h;
    my $obj = tie %h, "ClampedHash", 0, 10;
    my @reads;
    for my $op (@$ops) {
        if ($op->[0] eq "set") {
            $h{$op->[1]} = $op->[2];
        } else {
            push @reads, $h{$op->[1]};
        }
    }
    return { reads => \\@reads, writes => $obj->writes() };
}
1;
"""
        src_accum = """use strict;
use warnings;
{
    package AccumHash;
    sub TIEHASH {
        my ($class) = @_;
        return bless { data => {}, writes => 0 }, $class;
    }
    sub STORE {
        my ($self, $k, $v) = @_;
        $self->{data}{$k} = ($self->{data}{$k} // 0) + $v;
        $self->{writes}++;
    }
    sub FETCH {
        my ($self, $k) = @_;
        return $self->{data}{$k} // 0;
    }
    sub writes { $_[0]->{writes} }
}
sub run {
    my ($ops) = @_;
    my %h;
    my $obj = tie %h, "AccumHash";
    my @reads;
    for my $op (@$ops) {
        if ($op->[0] eq "set") {
            $h{$op->[1]} = $op->[2];
        } else {
            push @reads, $h{$op->[1]};
        }
    }
    return { reads => \\@reads, writes => $obj->writes() };
}
1;
"""
        add_pair(
            f"perl-tie-hash-{idx}",
            "perl-tie-semantics",
            "tied-hash-policy-flip",
            dict(source=src_clamp, args=[ops], features=["tie", "oop"], tier=3),
            dict(source=src_accum, args=[ops], features=["tie", "oop"], tier=3),
        )

    # =========================================================================
    # Family 16: `use overload` Operator Overloading (Rational / Money Arithmetic)
    # =========================================================================
    for idx, (pairs,) in enumerate([
        ([[1, 2], [1, 3], [1, 6]],),
        ([[2, 3], [3, 4], [1, 12]],),
    ], 1):
        src_add = """use strict;
use warnings;
{
    package Rat;
    use overload
        "+" => \\&_add,
        '""' => \\&_str,
        fallback => 1;
    sub _gcd {
        my ($a, $b) = (abs($_[0]), abs($_[1]));
        while ($b) { ($a, $b) = ($b, $a % $b); }
        return $a || 1;
    }
    sub new {
        my ($cls, $n, $d) = @_;
        die "zero_denom" if $d == 0;
        my $g = _gcd($n, $d);
        return bless { n => int($n / $g), d => int($d / $g) }, $cls;
    }
    sub _add {
        my ($x, $y) = @_;
        return Rat->new($x->{n} * $y->{d} + $y->{n} * $x->{d}, $x->{d} * $y->{d});
    }
    sub _str { "$_[0]->{n}/$_[0]->{d}" }
}
sub run {
    my ($fracs) = @_;
    my $acc = Rat->new(0, 1);
    for my $f (@$fracs) {
        $acc = $acc + Rat->new($f->[0], $f->[1]);
    }
    return { str => "$acc", n => $acc->{n}, d => $acc->{d} };
}
1;
"""
        src_mul = """use strict;
use warnings;
{
    package Rat;
    use overload
        "*" => \\&_mul,
        '""' => \\&_str,
        fallback => 1;
    sub _gcd {
        my ($a, $b) = (abs($_[0]), abs($_[1]));
        while ($b) { ($a, $b) = ($b, $a % $b); }
        return $a || 1;
    }
    sub new {
        my ($cls, $n, $d) = @_;
        die "zero_denom" if $d == 0;
        my $g = _gcd($n, $d);
        return bless { n => int($n / $g), d => int($d / $g) }, $cls;
    }
    sub _mul {
        my ($x, $y) = @_;
        return Rat->new($x->{n} * $y->{n}, $x->{d} * $y->{d});
    }
    sub _str { "$_[0]->{n}/$_[0]->{d}" }
}
sub run {
    my ($fracs) = @_;
    my $acc = Rat->new(1, 1);
    for my $f (@$fracs) {
        $acc = $acc * Rat->new($f->[0], $f->[1]);
    }
    return { str => "$acc", n => $acc->{n}, d => $acc->{d} };
}
1;
"""
        add_pair(
            f"perl-overload-rat-{idx}",
            "perl-operator-overload",
            "overload-add-vs-mul",
            dict(source=src_add, args=[pairs], features=["overload", "oop"], tier=3),
            dict(source=src_mul, args=[pairs], features=["overload", "oop"], tier=3),
        )

    # =========================================================================
    # Family 17: Multi-File `.pm` Packages + `code.load(mode="imports"|"outline"|"symbol")`
    #            (Pricing / Billing Engine with `@ISA` OOP Inheritance)
    # =========================================================================
    for idx, (items, tier_name) in enumerate([
        ([{"sku": "A1", "price": 40, "qty": 2}, {"sku": "B2", "price": 15, "qty": 3}], "gold"),
        ([{"sku": "C3", "price": 60, "qty": 1}, {"sku": "D4", "price": 25, "qty": 4}], "silver"),
        ([{"sku": "E5", "price": 30, "qty": 5}], "gold"),
    ], 1):
        pm_base = """package Shop::Policy;
use strict;
use warnings;

sub new {
    my ($class, %opts) = @_;
    return bless { base_pct => $opts{base_pct} // 0 }, $class;
}

sub discount_pct {
    my ($self, $subtotal) = @_;
    return $self->{base_pct};
}

sub apply_total {
    my ($self, $subtotal) = @_;
    my $pct = $self->discount_pct($subtotal);
    my $disc = int(($subtotal * $pct) / 100);
    return $subtotal - $disc;
}

1;
"""
        pm_gold_a = """package Shop::GoldPolicy;
use strict;
use warnings;
use Shop::Policy;
our @ISA = qw(Shop::Policy);

sub discount_pct {
    my ($self, $subtotal) = @_;
    my $base = $self->SUPER::discount_pct($subtotal);
    return $subtotal >= 100 ? $base + 10 : $base;
}

1;
"""
        pm_gold_b = """package Shop::GoldPolicy;
use strict;
use warnings;
use Shop::Policy;
our @ISA = qw(Shop::Policy);

sub discount_pct {
    my ($self, $subtotal) = @_;
    my $base = $self->SUPER::discount_pct($subtotal);
    return $subtotal >= 200 ? $base + 15 : $base + 5;
}

1;
"""
        pm_calc = """package Shop::Cart;
use strict;
use warnings;

sub subtotal {
    my ($items) = @_;
    my $s = 0;
    for my $it (@$items) {
        $s += $it->{price} * $it->{qty};
    }
    return $s;
}

sub sku_summary {
    my ($items) = @_;
    my @names = map { $_->{sku} . "x" . $_->{qty} } sort { $a->{sku} cmp $b->{sku} } @$items;
    return join(",", @names);
}

1;
"""
        main_pl = """use strict;
use warnings;
use Shop::Cart;
use Shop::Policy;
use Shop::GoldPolicy;

sub run {
    my ($items, $tier) = @_;
    my $sub = Shop::Cart::subtotal($items);
    my $pol = ($tier eq "gold")
        ? Shop::GoldPolicy->new(base_pct => 5)
        : Shop::Policy->new(base_pct => 5);
    my $final = $pol->apply_total($sub);
    return {
        subtotal => $sub,
        final => $final,
        tier => $tier,
        skus => Shop::Cart::sku_summary($items),
    };
}
1;
"""
        plan = [
            {"path": "main.pl", "mode": "imports"},
            {"path": "lib/Shop/Cart.pm", "mode": "outline"},
            {"path": "lib/Shop/Policy.pm"},
            {"path": "lib/Shop/GoldPolicy.pm"},
            {"path": "lib/Shop/Cart.pm"},
        ]
        add_pair(
            f"perl-multifile-shop-{idx}",
            "perl-multifile-oop-isa",
            "pm-policy-mutation",
            dict(
                files={
                    "main.pl": main_pl,
                    "lib/Shop/Cart.pm": pm_calc,
                    "lib/Shop/Policy.pm": pm_base,
                    "lib/Shop/GoldPolicy.pm": pm_gold_a,
                },
                entry_file="main.pl",
                code_load_plan=plan,
                args=[items, tier_name if idx != 2 else "gold"],
                features=["oop", "isa-inheritance", "code-load-outline", "code-load-imports"],
                tier=3,
            ),
            dict(
                files={
                    "main.pl": main_pl,
                    "lib/Shop/Cart.pm": pm_calc,
                    "lib/Shop/Policy.pm": pm_base,
                    "lib/Shop/GoldPolicy.pm": pm_gold_b,
                },
                entry_file="main.pl",
                code_load_plan=plan,
                args=[items, tier_name if idx != 2 else "gold"],
                features=["oop", "isa-inheritance", "code-load-outline", "code-load-imports"],
                tier=3,
            ),
        )

    # =========================================================================
    # Family 18: Multi-File `.pm` Tokenizer / Expression Evaluator (4 files)
    # =========================================================================
    for idx, (expr,) in enumerate([
        ("12 + 3 * 4 - 5",),
        ("20 - 6 * 2 + 8",),
        ("7 * 3 + 2 * 5 - 1",),
    ], 1):
        lexer_pm = """package Calc::Lexer;
use strict;
use warnings;

sub tokenize {
    my ($expr) = @_;
    my @toks;
    while ($expr =~ /(\\d+|[+\\-*])/g) {
        push @toks, $1;
    }
    return \\@toks;
}
1;
"""
        eval_prec_pm = """package Calc::Eval;
use strict;
use warnings;

sub evaluate {
    my ($toks) = @_;
    # Standard precedence: evaluate * first, then + and -
    my @pass1 = ($toks->[0] + 0);
    my $i = 1;
    while ($i < scalar(@$toks)) {
        my $op = $toks->[$i];
        my $rhs = $toks->[$i + 1] + 0;
        if ($op eq "*") {
            $pass1[-1] *= $rhs;
        } else {
            push @pass1, $op, $rhs;
        }
        $i += 2;
    }
    my $acc = $pass1[0];
    $i = 1;
    while ($i < scalar(@pass1)) {
        my $op = $pass1[$i];
        my $rhs = $pass1[$i + 1];
        $acc = ($op eq "+") ? ($acc + $rhs) : ($acc - $rhs);
        $i += 2;
    }
    return $acc;
}
1;
"""
        eval_ltr_pm = """package Calc::Eval;
use strict;
use warnings;

sub evaluate {
    my ($toks) = @_;
    # Strictly left-to-right evaluation without operator precedence
    my $acc = $toks->[0] + 0;
    my $i = 1;
    while ($i < scalar(@$toks)) {
        my $op = $toks->[$i];
        my $rhs = $toks->[$i + 1] + 0;
        if ($op eq "*") { $acc *= $rhs; }
        elsif ($op eq "+") { $acc += $rhs; }
        else { $acc -= $rhs; }
        $i += 2;
    }
    return $acc;
}
1;
"""
        fmt_pm = """package Calc::Format;
use strict;
use warnings;
sub report {
    my ($toks, $val) = @_;
    return { token_count => scalar(@$toks), value => $val, expr => join(" ", @$toks) };
}
1;
"""
        main_calc = """use strict;
use warnings;
use Calc::Lexer;
use Calc::Eval;
use Calc::Format;

sub run {
    my ($expr) = @_;
    my $toks = Calc::Lexer::tokenize($expr);
    my $val = Calc::Eval::evaluate($toks);
    return Calc::Format::report($toks, $val);
}
1;
"""
        plan = [
            {"path": "main.pl", "mode": "imports"},
            {"path": "lib/Calc/Lexer.pm"},
            {"path": "lib/Calc/Eval.pm"},
            {"path": "lib/Calc/Format.pm", "symbol": "report"},
        ]
        add_pair(
            f"perl-multifile-expr-{idx}",
            "perl-multifile-expr-eval",
            "precedence-vs-ltr-eval",
            dict(
                files={
                    "main.pl": main_calc,
                    "lib/Calc/Lexer.pm": lexer_pm,
                    "lib/Calc/Eval.pm": eval_prec_pm,
                    "lib/Calc/Format.pm": fmt_pm,
                },
                entry_file="main.pl",
                code_load_plan=plan,
                args=[expr],
                features=["parser", "regex", "code-load-imports", "code-load-symbol"],
                tier=3,
            ),
            dict(
                files={
                    "main.pl": main_calc,
                    "lib/Calc/Lexer.pm": lexer_pm,
                    "lib/Calc/Eval.pm": eval_ltr_pm,
                    "lib/Calc/Format.pm": fmt_pm,
                },
                entry_file="main.pl",
                code_load_plan=plan,
                args=[expr],
                features=["parser", "regex", "code-load-imports", "code-load-symbol"],
                tier=3,
            ),
        )

    # =========================================================================
    # Family 19: CLI Tasks (`@ARGV` / `STDIN` / `STDOUT` / `STDERR` / exitCode)
    # =========================================================================
    cli_log_src = """use strict;
use warnings;
my $min_lvl = (@ARGV && $ARGV[0] =~ /^--level=(INFO|WARN|ERROR)$/) ? $1 : "INFO";
my %rank = (INFO => 1, WARN => 2, ERROR => 3);
my $min_r = $rank{$min_lvl};
my %counts = (INFO => 0, WARN => 0, ERROR => 0);
my $bad = 0;

while (my $line = <STDIN>) {
    chomp $line;
    next if $line =~ /^\\s*$/;
    if ($line =~ /^\\[(INFO|WARN|ERROR)\\]\\s+([a-z0-9_-]+):\\s*(.+)$/) {
        my ($lvl, $svc, $msg) = ($1, $2, $3);
        $counts{$lvl}++;
        if ($rank{$lvl} >= $min_r) {
            print "$lvl|$svc|$msg\\n";
        }
    } else {
        $bad++;
        warn "malformed: $line\\n";
    }
}
print "SUMMARY INFO=$counts{INFO} WARN=$counts{WARN} ERROR=$counts{ERROR} BAD=$bad\\n";
exit($counts{ERROR} > 0 ? 2 : 0);
"""
    for idx, (stdin_txt, arg_a, arg_b) in enumerate([
        ("[INFO] auth: login ok\n[WARN] db: slow query\n[ERROR] api: timeout\nbad line\n", ["--level=WARN"], ["--level=INFO"]),
        ("[INFO] web: ready\n[WARN] cache: miss\n[INFO] web: ok\n", ["--level=ERROR"], ["--level=INFO"]),
    ], 1):
        add_pair(
            f"perl-cli-logfilter-{idx}",
            "perl-cli-log-filter",
            "cli-flag-flip",
            dict(source=cli_log_src, execution_kind="cli", argv=arg_a, stdin=stdin_txt, features=["regex", "stderr", "exit-code"], tier=2),
            dict(source=cli_log_src, execution_kind="cli", argv=arg_b, stdin=stdin_txt, features=["regex", "stderr", "exit-code"], tier=2),
        )

    # Family 20: Multi-file Perl CLI CSV/TSV Aggregator
    cli_csv_main = """use strict;
use warnings;
use Report::Csv;

my $mode = (@ARGV && $ARGV[0] eq "--avg") ? "avg" : "sum";
my @rows;
while (my $line = <STDIN>) {
    chomp $line;
    next unless length($line);
    push @rows, Report::Csv::parse_row($line);
}
my $agg = Report::Csv::aggregate(\\@rows, $mode);
for my $k (sort keys %$agg) {
    print "$k=$agg->{$k}\\n";
}
"""
    cli_csv_pm = """package Report::Csv;
use strict;
use warnings;

sub parse_row {
    my ($line) = @_;
    my ($dept, $val) = split(/,/, $line, 2);
    return { dept => $dept, val => ($val + 0) };
}

sub aggregate {
    my ($rows, $mode) = @_;
    my (%sum, %cnt);
    for my $r (@$rows) {
        $sum{$r->{dept}} += $r->{val};
        $cnt{$r->{dept}}++;
    }
    my %out;
    for my $k (sort keys %sum) {
        $out{$k} = ($mode eq "avg") ? int($sum{$k} / $cnt{$k}) : $sum{$k};
    }
    return \\%out;
}
1;
"""
    for idx, csv_in in enumerate([
        "eng,100\nsales,60\neng,140\nsales,90\n",
        "ops,40\nops,80\nhr,50\nhr,70\n",
    ], 1):
        add_pair(
            f"perl-cli-csv-{idx}",
            "perl-cli-multifile-csv",
            "cli-mode-flip",
            dict(
                files={"bin/agg.pl": cli_csv_main, "lib/Report/Csv.pm": cli_csv_pm},
                entry_file="bin/agg.pl",
                code_load_plan=[{"path": "bin/agg.pl", "mode": "imports"}, {"path": "lib/Report/Csv.pm"}],
                execution_kind="cli",
                argv=["--sum"],
                stdin=csv_in,
                features=["regex", "code-load-imports"],
                tier=2,
            ),
            dict(
                files={"bin/agg.pl": cli_csv_main, "lib/Report/Csv.pm": cli_csv_pm},
                entry_file="bin/agg.pl",
                code_load_plan=[{"path": "bin/agg.pl", "mode": "imports"}, {"path": "lib/Report/Csv.pm"}],
                execution_kind="cli",
                argv=["--avg"],
                stdin=csv_in,
                features=["regex", "code-load-imports"],
                tier=2,
            ),
        )

    # =========================================================================
    # Family 21: Identical-Prompt Stateful Host I/O Counterfactuals
    #            (Batched Parallel Commutative Reads: env.get + fs.readText + kv.get)
    # =========================================================================
    io_deploy_src = """use strict;
use warnings;

sub run {
    my ($service) = @_;
    my $env_name = Host::env_get("DEPLOY_ENV") // "dev";
    my $policy_txt = Host::fs_read_text("policy.ini");
    my $quota = Host::kv_get("quota:$service") // 0;

    my %cfg;
    for my $line (split /\\n/, $policy_txt) {
        if ($line =~ /^\\s*([a-z_]+)\\s*=\\s*(\\S+)\\s*$/) {
            $cfg{$1} = $2;
        }
    }
    my $min_quota = ($cfg{min_quota} // 10) + 0;
    my $frozen = ($cfg{freeze} // "no") eq "yes" ? 1 : 0;

    my $status;
    if ($frozen && $env_name eq "prod") {
        $status = "blocked_freeze";
    } elsif ($quota < $min_quota) {
        $status = "blocked_quota";
    } else {
        $status = "deployed";
        Host::kv_set("quota:$service", $quota - $min_quota);
    }
    Host::fs_write_text("deploy.log", "$service:$env_name:$status\\n");
    return { service => $service, env => $env_name, status => $status, remaining => ($status eq "deployed" ? $quota - $min_quota : $quota) };
}
1;
"""
    for idx, (svc, w_a, w_b) in enumerate([
        (
            "payments",
            {"env": {"DEPLOY_ENV": "prod"}, "fs": {"policy.ini": "min_quota=15\nfreeze=no\n"}, "kv": {"quota:payments": 40}},
            {"env": {"DEPLOY_ENV": "prod"}, "fs": {"policy.ini": "min_quota=15\nfreeze=yes\n"}, "kv": {"quota:payments": 40}},
        ),
        (
            "search",
            {"env": {"DEPLOY_ENV": "staging"}, "fs": {"policy.ini": "min_quota=20\nfreeze=yes\n"}, "kv": {"quota:search": 25}},
            {"env": {"DEPLOY_ENV": "staging"}, "fs": {"policy.ini": "min_quota=20\nfreeze=yes\n"}, "kv": {"quota:search": 12}},
        ),
        (
            "billing",
            {"env": {"DEPLOY_ENV": "prod"}, "fs": {"policy.ini": "min_quota=10\nfreeze=no\n"}, "kv": {"quota:billing": 30}},
            {"env": {"DEPLOY_ENV": "dev"}, "fs": {"policy.ini": "min_quota=50\nfreeze=no\n"}, "kv": {"quota:billing": 30}},
        ),
    ], 1):
        add_pair(
            f"perl-io-deploy-{idx}",
            "perl-stateful-io-deploy",
            "identical-prompt-io-flip",
            dict(
                source=io_deploy_src,
                args=[svc],
                world_mode="stateful",
                initial_world=w_a,
                batch_reads=True,
                features=["host-io", "regex", "causal-io-pair"],
                tier=3,
            ),
            dict(
                source=io_deploy_src,
                args=[svc],
                world_mode="stateful",
                initial_world=w_b,
                batch_reads=True,
                features=["host-io", "regex", "causal-io-pair"],
                tier=3,
            ),
        )

    # =========================================================================
    # Family 22: Multi-File Perl + Stateful Host I/O + HTTP Request + Batched Reads
    #            (Identical-Prompt HTTP + World Counterfactual Pairs)
    # =========================================================================
    sync_main = """use strict;
use warnings;
use Sync::Rules;

sub run {
    my ($tenant) = @_;
    my $region = Host::env_get("REGION") // "us";
    my $local_ver = Host::kv_get("ver:$tenant") // 0;
    my $resp = Host::http_get("https://api.internal/tenants/$tenant");
    my $remote_ver = ($resp->{body} =~ /version=(\\d+)/) ? ($1 + 0) : 0;
    my $action = Sync::Rules::decide($region, $local_ver, $remote_ver);
    if ($action eq "upgrade") {
        Host::kv_set("ver:$tenant", $remote_ver);
        Host::fs_write_text("state/$tenant.txt", "upgraded:$region:$local_ver->$remote_ver\\n");
    } else {
        Host::fs_write_text("state/$tenant.txt", "noop:$region:$local_ver\\n");
    }
    return { tenant => $tenant, region => $region, action => $action, ver => ($action eq "upgrade" ? $remote_ver : $local_ver) };
}
1;
"""
    sync_pm = """package Sync::Rules;
use strict;
use warnings;

sub decide {
    my ($region, $local_v, $remote_v) = @_;
    return "blocked_eu" if $region =~ /^eu/ && ($remote_v - $local_v) > 5;
    return $remote_v > $local_v ? "upgrade" : "up_to_date";
}
1;
"""
    for idx, (tenant, env_a, kv_a, body_a, env_b, kv_b, body_b) in enumerate([
        ("acme", "us-east", 2, "version=5\nstatus=ok", "us-east", 5, "version=5\nstatus=ok"),
        ("globex", "eu-west", 1, "version=4\nstatus=ok", "eu-west", 1, "version=9\nstatus=ok"),
        ("initech", "us-west", 3, "version=7\nstatus=ok", "eu-west", 3, "version=10\nstatus=ok"),
    ], 1):
        plan = [{"path": "main.pl", "mode": "imports"}, {"path": "lib/Sync/Rules.pm"}]
        url = f"https://api.internal/tenants/{tenant}"
        add_pair(
            f"perl-io-http-sync-{idx}",
            "perl-multifile-http-sync",
            "identical-prompt-http-flip",
            dict(
                files={"main.pl": sync_main, "lib/Sync/Rules.pm": sync_pm},
                entry_file="main.pl",
                code_load_plan=plan,
                args=[tenant],
                world_mode="stateful",
                initial_world={"env": {"REGION": env_a}, "fs": {}, "kv": {f"ver:{tenant}": kv_a}},
                fixture_calls=[{"operation": "http.request", "arguments": [{"method": "GET", "url": url}], "status": "fulfilled", "result": {"status": 200, "body": body_a}}],
                batch_reads=True,
                features=["host-io", "http", "code-load-imports", "causal-io-pair"],
                tier=3,
            ),
            dict(
                files={"main.pl": sync_main, "lib/Sync/Rules.pm": sync_pm},
                entry_file="main.pl",
                code_load_plan=plan,
                args=[tenant],
                world_mode="stateful",
                initial_world={"env": {"REGION": env_b}, "fs": {}, "kv": {f"ver:{tenant}": kv_b}},
                fixture_calls=[{"operation": "http.request", "arguments": [{"method": "GET", "url": url}], "status": "fulfilled", "result": {"status": 200, "body": body_b}}],
                batch_reads=True,
                features=["host-io", "http", "code-load-imports", "causal-io-pair"],
                tier=3,
            ),
        )

    # =========================================================================
    # Family 23: Stateful Host I/O Error Recovery (`eval { Host::fs_read_text(...) }`)
    # =========================================================================
    io_err_src = """use strict;
use warnings;

sub run {
    my ($path) = @_;
    my $exists = Host::fs_exists($path);
    my $fallback = Host::env_get("FALLBACK_VAL") // "default";
    my $content;
    if ($exists) {
        $content = Host::fs_read_text($path);
    } else {
        eval { $content = Host::fs_read_text($path); };
        if ($@) {
            $content = "recovered:$fallback";
            Host::fs_write_text($path, $content);
        }
    }
    return { existed => $exists ? 1 : 0, content => $content };
}
1;
"""
    for idx, (fname, fb) in enumerate([
        ("cache.dat", "seed-A"),
        ("token.dat", "seed-B"),
    ], 1):
        add_pair(
            f"perl-io-recover-{idx}",
            "perl-stateful-io-recovery",
            "identical-prompt-io-error-flip",
            dict(
                source=io_err_src,
                args=[fname],
                world_mode="stateful",
                initial_world={"env": {"FALLBACK_VAL": fb}, "fs": {fname: "existing-val"}},
                batch_reads=True,
                features=["host-io", "eval", "exceptions", "causal-io-pair"],
                tier=3,
            ),
            dict(
                source=io_err_src,
                args=[fname],
                world_mode="stateful",
                initial_world={"env": {"FALLBACK_VAL": fb}, "fs": {}},
                batch_reads=True,
                features=["host-io", "eval", "exceptions", "causal-io-pair"],
                tier=3,
            ),
        )

    # =========================================================================
    # Family 24: Schwartzian Transform & Multi-Key Sorting Counterfactuals
    # =========================================================================
    for idx, (rows,) in enumerate([
        ([["ann", "10", "b"], ["bob", "2", "a"], ["cat", "2", "c"], ["dan", "10", "a"]],),
        ([["x", "100", "z"], ["y", "20", "a"], ["z", "20", "b"], ["w", "3", "m"]],),
    ], 1):
        src_num_first = """use strict;
use warnings;
sub run {
    my ($rows) = @_;
    my @sorted =
        map  { $_->[0] }
        sort { $a->[1] <=> $b->[1] || $a->[2] cmp $b->[2] }
        map  { [ $_->[0], $_->[1] + 0, $_->[2] ] }
        @$rows;
    return \\@sorted;
}
1;
"""
        src_desc_num = """use strict;
use warnings;
sub run {
    my ($rows) = @_;
    my @sorted =
        map  { $_->[0] }
        sort { $b->[1] <=> $a->[1] || $a->[2] cmp $b->[2] }
        map  { [ $_->[0], $_->[1] + 0, $_->[2] ] }
        @$rows;
    return \\@sorted;
}
1;
"""
        add_pair(
            f"perl-schwartzian-{idx}",
            "perl-schwartzian-transform",
            "sort-order-flip",
            dict(source=src_num_first, args=[rows], features=["sort", "map-grep", "schwartzian"], tier=2),
            dict(source=src_desc_num, args=[rows], features=["sort", "map-grep", "schwartzian"], tier=2),
        )

    # =========================================================================
    # Family 25: Regex Backreference & Word-Boundary Deduplication
    # =========================================================================
    for idx, (sentence,) in enumerate([
        ("the the quick brown fox fox jumped over over the lazy dog",),
        ("alpha beta beta gamma gamma gamma delta",),
    ], 1):
        src_dedup = """use strict;
use warnings;
sub run {
    my ($s) = @_;
    my @dups;
    while ($s =~ /\\b(\\w+)\\s+\\1\\b/gi) {
        push @dups, lc($1);
    }
    my $clean = $s;
    1 while $clean =~ s/\\b(\\w+)\\s+\\1\\b/$1/gi;
    return { dups => \\@dups, clean => $clean };
}
1;
"""
        src_once = """use strict;
use warnings;
sub run {
    my ($s) = @_;
    my @dups;
    while ($s =~ /\\b(\\w+)\\s+\\1\\b/gi) {
        push @dups, lc($1);
    }
    my $clean = $s;
    # Single pass leaves triple repeats partially deduplicated
    $clean =~ s/\\b(\\w+)\\s+\\1\\b/$1/i;
    return { dups => \\@dups, clean => $clean };
}
1;
"""
        add_pair(
            f"perl-regex-backref-{idx}",
            "perl-regex-backref",
            "global-loop-vs-single-subst",
            dict(source=src_dedup, args=[sentence], features=["regex", "backref"], tier=2),
            dict(source=src_once, args=[sentence], features=["regex", "backref"], tier=2),
        )

    # =========================================================================
    # Family 26: `splice` & In-Place Array Mutation + Negative Indexing
    # =========================================================================
    for idx, (arr, off, length, repl) in enumerate([
        ([10, 20, 30, 40, 50], -3, 2, [99, 100, 101]),
        (["a", "b", "c", "d", "e"], 1, 3, ["X"]),
    ], 1):
        src_list = """use strict;
use warnings;
sub run {
    my ($arr, $off, $len, $repl) = @_;
    my @removed = splice(@$arr, $off, $len, @$repl);
    return { removed => \\@removed, remaining => $arr };
}
1;
"""
        src_scalar = """use strict;
use warnings;
sub run {
    my ($arr, $off, $len, $repl) = @_;
    # Scalar-context splice returns only the LAST removed element!
    my $last_removed = splice(@$arr, $off, $len, @$repl);
    return { last_removed => $last_removed, remaining => $arr };
}
1;
"""
        add_pair(
            f"perl-splice-ctx-{idx}",
            "perl-splice-context",
            "splice-list-vs-scalar",
            dict(source=src_list, args=[copy.deepcopy(arr), off, length, repl], features=["context", "mutation", "splice"], tier=2),
            dict(source=src_scalar, args=[copy.deepcopy(arr), off, length, repl], features=["context", "mutation", "splice"], tier=2),
        )

    # =========================================================================
    # Standalone Rich Multi-File & CLI Perl Tasks (to round out >= 106 tasks)
    # =========================================================================
    # Multi-file INI/Config Parser with section inheritance (4 files)
    ini_files = {
        "main.pl": """use strict;
use warnings;
use Ini::Parser;
use Ini::Resolver;
use Ini::Validate;

sub run {
    my ($raw_ini, $target_sec) = @_;
    my $tree = Ini::Parser::parse($raw_ini);
    my $flat = Ini::Resolver::resolve_section($tree, $target_sec);
    my $errs = Ini::Validate::check_required($flat, ["host", "port"]);
    return { section => $target_sec, config => $flat, errors => $errs };
}
1;
""",
        "lib/Ini/Parser.pm": """package Ini::Parser;
use strict;
use warnings;

sub parse {
    my ($text) = @_;
    my %sections;
    my $cur = "default";
    for my $line (split /\\r?\\n/, $text) {
        $line =~ s/\\s*[#;].*$//;
        next if $line =~ /^\\s*$/;
        if ($line =~ /^\\s*\\[([a-z0-9_]+)(?:\\s*:\\s*([a-z0-9_]+))?\\]\\s*$/i) {
            $cur = $1;
            $sections{$cur} ||= {};
            $sections{$cur}{_parent} = $2 if defined $2;
        } elsif ($line =~ /^\\s*([a-z0-9_]+)\\s*=\\s*(.*?)\\s*$/i) {
            $sections{$cur}{$1} = $2;
        }
    }
    return \\%sections;
}
1;
""",
        "lib/Ini/Resolver.pm": """package Ini::Resolver;
use strict;
use warnings;

sub resolve_section {
    my ($tree, $sec, $seen) = @_;
    $seen ||= {};
    die "cycle:$sec" if $seen->{$sec}++;
    my $node = $tree->{$sec} or die "missing_section:$sec";
    my %merged;
    if (defined $node->{_parent}) {
        my $parent = resolve_section($tree, $node->{_parent}, $seen);
        %merged = %$parent;
    }
    for my $k (sort keys %$node) {
        next if $k eq "_parent";
        $merged{$k} = $node->{$k};
    }
    return \\%merged;
}
1;
""",
        "lib/Ini/Validate.pm": """package Ini::Validate;
use strict;
use warnings;

sub check_required {
    my ($cfg, $req) = @_;
    my @missing = grep { !exists $cfg->{$_} || $cfg->{$_} eq "" } @$req;
    return \\@missing;
}
1;
""",
    }
    ini_doc = "[base]\nhost = db.local\nport = 5432\npool = 4\n[prod : base]\nhost = db.prod\npool = 16\n[dev : base]\nport = 5433\n"
    for idx, sec in enumerate(["prod", "dev"], 1):
        tasks.append(_task(
            task_id=f"perl-multifile-ini-{idx}",
            family="perl-multifile-ini-resolver",
            files=ini_files,
            entry_file="main.pl",
            code_load_plan=[
                {"path": "main.pl", "mode": "imports"},
                {"path": "lib/Ini/Parser.pm", "mode": "outline"},
                {"path": "lib/Ini/Parser.pm"},
                {"path": "lib/Ini/Resolver.pm"},
                {"path": "lib/Ini/Validate.pm"},
            ],
            args=[ini_doc, sec],
            features=["regex", "recursion", "code-load-imports", "code-load-outline"],
            tier=3,
        ))

    # Multi-file Perl CLI with Host I/O (stateful audit report generator)
    cli_io_src = """use strict;
use warnings;
my $tag = $ARGV[0] // "nightly";
my $prefix = Host::env_get("REPORT_PREFIX") // "rpt";
my $prev = Host::kv_get("run_count") // 0;
my $total = 0;
my $lines = 0;
while (my $line = <STDIN>) {
    chomp $line;
    if ($line =~ /^([a-z]+):(\\d+)$/) {
        $lines++;
        $total += $2;
    }
}
my $next_cnt = $prev + 1;
Host::kv_set("run_count", $next_cnt);
Host::fs_write_text("$prefix-$tag.txt", "run=$next_cnt lines=$lines total=$total\\n");
print "$prefix/$tag run=$next_cnt total=$total\\n";
"""
    for idx, (tag, pref, prev_c, stdin_s) in enumerate([
        ("alpha", "ops", 4, "cpu:12\nmem:38\ndisk:50\n"),
        ("beta", "sec", 9, "ok:5\nfail:2\n"),
    ], 1):
        tasks.append(_task(
            task_id=f"perl-cli-stateful-report-{idx}",
            family="perl-cli-stateful-report",
            source=cli_io_src,
            execution_kind="cli",
            argv=[tag],
            stdin=stdin_s,
            world_mode="stateful",
            initial_world={"env": {"REPORT_PREFIX": pref}, "fs": {}, "kv": {"run_count": prev_c}},
            batch_reads=True,
            features=["host-io", "regex", "cli-stateful"],
            tier=3,
        ))

    # String vs numeric equality (`==` vs `eq`) & truthiness (`"0"` vs `"0E0"` vs `""`)
    truth_a = """use strict;
use warnings;
sub run {
    my ($vals) = @_;
    my @truthy = map { $_ ? 1 : 0 } @$vals;
    my @defined_flags = map { defined($_) ? 1 : 0 } @$vals;
    my $eq_zero = scalar(grep { defined($_) && $_ eq "0" } @$vals);
    return { truthy => \\@truthy, defined => \\@defined_flags, eq_zero => $eq_zero };
}
1;
"""
    truth_b = """use strict;
use warnings;
sub run {
    my ($vals) = @_;
    my @truthy = map { $_ ? 1 : 0 } @$vals;
    my @defined_flags = map { defined($_) ? 1 : 0 } @$vals;
    no warnings "numeric";
    my $num_zero = scalar(grep { defined($_) && $_ == 0 } @$vals);
    return { truthy => \\@truthy, defined => \\@defined_flags, num_zero => $num_zero };
}
1;
"""
    add_pair(
        "perl-truthy-eq-1",
        "perl-truthiness-coercion",
        "eq-vs-num-equality",
        dict(source=truth_a, args=[["0", "0.0", "0E0", "", " ", None, "abc"]], features=["truthiness", "numeric-vs-string"], tier=3),
        dict(source=truth_b, args=[["0", "0.0", "0E0", "", " ", None, "abc"]], features=["truthiness", "numeric-vs-string"], tier=3),
    )

    return tasks


def _verify_live_bridge_2x(rows: list[dict[str, Any]]) -> None:
    """Replay 100% of exported Perl rows through live tools/tinker-execution-py.py with 2 hash seeds."""
    for seed in ("101", "202"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        proc = subprocess.Popen(
            [sys.executable, str(BRIDGE_SCRIPT)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        assert proc.stdin is not None and proc.stdout is not None
        try:
            def rpc(payload: dict[str, Any]) -> dict[str, Any]:
                proc.stdin.write(_json_compact(payload) + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
                if not line:
                    err = proc.stderr.read() if proc.stderr else ""
                    raise RuntimeError(f"Bridge EOF (seed={seed}): {err}")
                resp = json.loads(line)
                if not resp.get("ok"):
                    raise RuntimeError(f"Bridge error (seed={seed}): {resp}")
                return resp["result"]

            health = rpc({"op": "health", "language": "perl"})
            if "perl" not in (health.get("languages") or []):
                raise RuntimeError(f"Bridge health missing perl: {health}")

            for row in rows:
                start = rpc({"op": "start", "task": row["task"]})
                sid = start["sessionId"]
                msgs = row["messages"]
                # Verify initial prompt prefix matches live environment verbatim
                if start["messages"] != msgs[: len(start["messages"])]:
                    raise RuntimeError(f"Initial messages mismatch for {row['id']} (seed={seed})")
                idx = len(start["messages"])
                done = False
                final_grade: dict[str, Any] | None = None
                while idx < len(msgs):
                    m = msgs[idx]
                    idx += 1
                    if m.get("role") != "assistant":
                        raise RuntimeError(f"Expected assistant turn in {row['id']} at {idx - 1}")
                    step = rpc({"op": "step", "sessionId": sid, "action": m, "generatedTokens": idx * 10})
                    for obs in step["messages"]:
                        if idx >= len(msgs) or msgs[idx] != obs:
                            raise RuntimeError(f"Observation mismatch for {row['id']} (seed={seed})")
                        idx += 1
                    done = bool(step["done"])
                    if step.get("grade") is not None:
                        final_grade = step["grade"]
                if final_grade is None:
                    final_grade = rpc({"op": "grade", "sessionId": sid})
                if not done or not final_grade or not final_grade.get("success"):
                    raise RuntimeError(f"Live bridge replay failed for {row['id']} (seed={seed}): {final_grade}")
                rpc({"op": "close", "sessionId": sid})
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
            proc.wait(timeout=10)


def _export_one(spec: dict[str, Any]) -> dict[str, Any]:
    exported = export_multilang_example(spec, trace_format="compact", reasoning_channel="thinking")
    toks = _measure_tokens(exported["messages"])
    exported.setdefault("metadata", {}).update(toks)
    exported["metadata"]["liveBridge2xVerified"] = False
    exported["split_component"] = _sha256(f"wave12c-perl:{exported['family']}")
    pid = (exported.get("metadata") or {}).get("pairId")
    if pid:
        exported["pair_id"] = pid
    return exported


def main() -> int:
    parser = argparse.ArgumentParser(description="Build & verify Wave 12C Track A native Perl dataset.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args()

    workers = max(1, min(3, args.workers))
    specs = build_perl_task_specs()
    print(f"[wave12c-perl] Exporting {len(specs)} native Perl tasks with {workers} workers...", flush=True)

    rows: list[dict[str, Any]] = []
    errors: list[tuple[str, str]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        fut_to_id = {ex.submit(_export_one, s): s["id"] for s in specs}
        for fut in concurrent.futures.as_completed(fut_to_id):
            tid = fut_to_id[fut]
            try:
                rows.append(fut.result())
            except Exception as exc:
                errors.append((tid, f"{type(exc).__name__}: {exc}"))
                print(f"[wave12c-perl] ERROR on {tid}: {exc}", file=sys.stderr, flush=True)

    if errors:
        raise RuntimeError(f"{len(errors)} Perl tasks failed export: {errors[:5]}")

    # Deterministic sort by spec order
    order = {s["id"]: i for i, s in enumerate(specs)}
    rows.sort(key=lambda r: order[r["id"]])

    # Verify 100% causal pair divergence (and causal prefix check for identical-prompt pairs)
    by_pair: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        pid = r.get("pair_id")
        if pid:
            by_pair.setdefault(pid, []).append(r)

    complete_pairs = 0
    for pid, grp in sorted(by_pair.items()):
        if len(grp) != 2:
            raise RuntimeError(f"Incomplete pair {pid}: {len(grp)} rows")
        a, b = grp
        t_a, t_b = a["task"], b["task"]
        if t_a.get("executionKind") == "cli":
            diverged = t_a.get("expectedCli") != t_b.get("expectedCli") or t_a.get("expectedFinalWorld") != t_b.get("expectedFinalWorld")
        else:
            diverged = t_a.get("expectedOutcome") != t_b.get("expectedOutcome") or t_a.get("expectedFinalWorld") != t_b.get("expectedFinalWorld")
        if not diverged:
            raise RuntimeError(f"Causal pair {pid} did NOT diverge! ({a['id']} vs {b['id']})")
        # If identical initial prompt, enforce strict zero-future-leakage causal prefix audit
        if a["messages"][:3] == b["messages"][:3]:
            ca = _audit_causal_prefix_pair(a["messages"], b["messages"])
            if not ca.get("testedDivergence"):
                raise RuntimeError(f"Identical-prompt pair {pid} failed causal divergence check: {ca}")
        complete_pairs += 1

    print(f"[wave12c-perl] Verified {complete_pairs} complete diverging causal pairs.", flush=True)

    # Verify 2x live bridge replay with PYTHONHASHSEED=101 and 202
    print(f"[wave12c-perl] Running 2x live bridge replay across {len(rows)} tasks...", flush=True)
    _verify_live_bridge_2x(rows)
    for r in rows:
        r["metadata"]["liveBridge2xVerified"] = True

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(_json_compact(r) + "\n")

    fams = sorted({r["family"] for r in rows})
    max_init = max(r["metadata"]["initialPromptTokens"] for r in rows)
    max_ctx = max(r["metadata"]["totalContextTokens"] for r in rows)
    max_turn = max(r["metadata"]["maxTurnTokens"] for r in rows)
    print(
        f"[wave12c-perl] DONE: {len(rows)} tasks, {len(fams)} families, {complete_pairs} causal pairs | "
        f"max tokens init={max_init}, ctx={max_ctx}, turn={max_turn} -> {args.out}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
