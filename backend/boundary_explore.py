# -*- coding: utf-8 -*-
"""Mode-2 Boundary Exploration Engine & Learned Topology Promotion.

Explores novel 2-port lumped RF circuit topologies beyond the curated library
using a grammar-driven block generator, executable RF signal-path invariants
(``rf_invariants``) for structure/sample pruning, band-scaled vectorized MNA
batch evaluation (``linsolve``), local box + resonant-coupled refinement, and
atomic learned-topology promotion into ``data_root()/learned_topologies/``.

Honesty Red Line
----------------
Every exploration result explicitly carries ``analytic_prescreen_only: True``
and ``ads_verified: False``. Promoted learned topologies are ALWAYS written
with ``status: "draft"`` into the user's writable ``data_root()`` (NEVER into
read-only ``app_root()/backend/topologies/``).

Dependencies: stdlib + ``numpy`` (via ``linsolve``). No sklearn/scipy/pandas.
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import secrets
import threading
import time
import uuid
from collections import deque
from datetime import datetime

import circuit_ir
import design_search
import linsolve
import paths
import rf_invariants
import topology_lib

__all__ = [
    "generate_candidate_topologies",
    "run_boundary_exploration_handler",
    "save_learned_topology_handler",
    "learned_topologies_dir",
]

_TWO_PI = 2.0 * math.pi
_EXPLORE_SCHEMA = "ads-agent-design-search"
_EXPLORE_SCHEMA_VERSION = "0.1"
_IO_LOCK = threading.Lock()

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.]+")
_SAFE_TAG_RE = re.compile(r"[^a-z0-9_-]+")

# ---------------------------------------------------------------------------
# 1. Grammar Block Definitions
# ---------------------------------------------------------------------------

_BLOCKS: dict[str, dict] = {
    "series_L": {
        "placement": "series", "n_el": 1, "resonant": False, "lossy": False,
        "code": "sL", "zh": "串L",
    },
    "series_C": {
        "placement": "series", "n_el": 1, "resonant": False, "lossy": False,
        "code": "sC", "zh": "串C",
    },
    "series_R": {
        "placement": "series", "n_el": 1, "resonant": False, "lossy": True,
        "code": "sR", "zh": "串R",
    },
    "shunt_L": {
        "placement": "shunt", "n_el": 1, "resonant": False, "lossy": False,
        "code": "pL", "zh": "并L",
    },
    "shunt_C": {
        "placement": "shunt", "n_el": 1, "resonant": False, "lossy": False,
        "code": "pC", "zh": "并C",
    },
    "shunt_R": {
        "placement": "shunt", "n_el": 1, "resonant": False, "lossy": True,
        "code": "pR", "zh": "并R",
    },
    "shunt_lc_series": {
        "placement": "shunt", "n_el": 2, "resonant": True, "lossy": False,
        "code": "pLCs", "zh": "并串LC陷波",
    },
    "shunt_lc_parallel": {
        "placement": "shunt", "n_el": 2, "resonant": True, "lossy": False,
        "code": "pLCp", "zh": "并并LC槽路",
    },
    "series_lc_series": {
        "placement": "series", "n_el": 2, "resonant": True, "lossy": False,
        "code": "sLCs", "zh": "串串LC带通",
    },
    "series_lc_parallel": {
        "placement": "series", "n_el": 2, "resonant": True, "lossy": False,
        "code": "sLCp", "zh": "串并LC陷波",
    },
    "shunt_lr": {
        "placement": "shunt", "n_el": 2, "resonant": False, "lossy": True,
        "code": "pLR", "zh": "并LR阻尼",
    },
}

# Preferred block order for deterministic enumeration
_BLOCK_ORDER = (
    "shunt_C",
    "series_L",
    "shunt_L",
    "series_C",
    "shunt_lc_series",
    "series_lc_parallel",
    "shunt_lc_parallel",
    "series_lc_series",
    "series_R",
    "shunt_R",
    "shunt_lr",
)

# Bridged archetypes: (base_blocks, bridge_kind, code_suffix, zh_desc)
_BRIDGED_ARCHETYPES = (
    (("series_L", "shunt_C", "series_L"), "C", "brC", "桥接T型低通(并桥C零点)"),
    (("series_C", "shunt_L", "series_C"), "L", "brL", "桥接T型高通(并桥L零点)"),
    (("shunt_C", "series_L", "shunt_C", "series_L"), "C", "brC", "4节梯形+桥接C零点"),
    (("series_L", "shunt_C", "series_L", "shunt_C"), "C", "brC", "4节梯形+桥接C零点"),
    (("shunt_L", "series_C", "shunt_L", "series_C"), "L", "brL", "4节高通梯形+桥接L零点"),
)

_NON_REPEAT_SHUNT = frozenset({"shunt_L", "shunt_C", "shunt_R", "shunt_lc_parallel", "shunt_lr"})
_NON_REPEAT_SERIES = frozenset({"series_L", "series_C", "series_R", "series_lc_series"})


def _utc_now() -> str:
    return datetime.now().replace(microsecond=0).isoformat()


def _new_explore_id() -> str:
    return "expl_" + uuid.uuid4().hex[:12]


def _parse_skeleton_s2p(skeleton_s2p) -> dict | None:
    if skeleton_s2p is None:
        return None
    if isinstance(skeleton_s2p, str):
        path = skeleton_s2p.strip()
        if not path:
            return None
        return {"file": path, "z0": None, "interp": "magphase"}
    if isinstance(skeleton_s2p, dict):
        params = skeleton_s2p.get("params") if isinstance(skeleton_s2p.get("params"), dict) else skeleton_s2p
        path = str(params.get("file") or "").strip()
        if not path:
            raise ValueError("skeleton_s2p dict must contain a non-empty 'file' path")
        out = {
            "file": path,
            "z0": params.get("z0"),
            "interp": params.get("interp", "magphase"),
        }
        return out
    raise ValueError(f"skeleton_s2p must be a file path string or dict, got {type(skeleton_s2p).__name__}")


# ---------------------------------------------------------------------------
# 2. Grammar Validation, Canonical Signature & Template Construction
# ---------------------------------------------------------------------------

def _can_append_block(seq: list[str], nxt: str, allow_resonant: bool) -> bool:
    """Prune trivially redundant or non-canonical adjacent block pairs."""
    if not seq:
        return True
    prev = seq[-1]
    prev_p = _BLOCKS[prev]["placement"]
    nxt_p = _BLOCKS[nxt]["placement"]

    if prev_p == "series" and nxt_p == "series":
        # Cap consecutive series blocks at 2 (without an intervening shunt)
        if len(seq) >= 2 and _BLOCKS[seq[-2]]["placement"] == "series":
            return False
        if prev == nxt and prev in _NON_REPEAT_SERIES:
            return False
        # series_L + series_C with no shunt between is identical to series_lc_series
        if {prev, nxt} == {"series_L", "series_C"}:
            if allow_resonant:
                return False
            if prev == "series_C":
                return False
        if (prev == "series_lc_series" and nxt in ("series_L", "series_C")) or (
            nxt == "series_lc_series" and prev in ("series_L", "series_C")
        ):
            return False
        # Canonical ordering for series_R paired with series L/C/LC
        if prev == "series_R" or nxt == "series_R":
            if prev > nxt:
                return False
        # Canonical ordering for distinct consecutive series blocks (commutative in series!)
        if prev > nxt:
            return False
        return True

    if prev_p == "shunt" and nxt_p == "shunt":
        # Cap consecutive shunts on the same node at 2
        if len(seq) >= 2 and _BLOCKS[seq[-2]]["placement"] == "shunt":
            return False
        # Canonical alphabetical order for parallel shunts on the same node
        if prev > nxt:
            return False
        if prev == nxt and prev in _NON_REPEAT_SHUNT:
            return False
        # shunt_L || shunt_C at the same node IS shunt_lc_parallel
        if allow_resonant and {prev, nxt} == {"shunt_L", "shunt_C"}:
            return False
        if "shunt_lc_parallel" in (prev, nxt) and ({"shunt_L", "shunt_C"} & {prev, nxt}):
            return False
        return True

    return True


def _chain_signature(blocks: tuple[str, ...], bridge_kind: str | None = None) -> tuple:
    """Canonical structural signature for deduplication of chain/bridged topologies."""
    segments: list[tuple] = []
    curr_shunts: list[str] = []
    curr_series: list[str] = []

    def flush_shunts():
        nonlocal curr_shunts
        if curr_shunts:
            segments.append(("shunt", tuple(sorted(curr_shunts))))
            curr_shunts = []

    def flush_series():
        nonlocal curr_series
        if curr_series:
            segments.append(("series", tuple(sorted(curr_series))))
            curr_series = []

    for blk in blocks:
        if blk == "s2p_device":
            flush_shunts()
            flush_series()
            segments.append(("device", ("S2P",)))
            continue
        if _BLOCKS[blk]["placement"] == "shunt":
            flush_series()
            curr_shunts.append(blk)
        else:
            flush_shunts()
            curr_series.append(blk)
    flush_shunts()
    flush_series()
    return (tuple(segments), bridge_kind or "")


def _structure_priority(blocks: tuple[str, ...], bridge_kind: str | None = None) -> tuple:
    """Priority key (smaller = higher RF engineering priority) for diverse sampling."""
    if bridge_kind:
        return (1, 0, len(blocks))

    n_series_blk = sum(1 for b in blocks if b != "s2p_device" and _BLOCKS[b]["placement"] == "series")
    n_shunt_blk = sum(1 for b in blocks if b != "s2p_device" and _BLOCKS[b]["placement"] == "shunt")
    n_notch = sum(1 for b in blocks if b in ("shunt_lc_series", "series_lc_parallel"))
    n_bp = sum(1 for b in blocks if b in ("shunt_lc_parallel", "series_lc_series"))
    n_lossy = sum(1 for b in blocks if b != "s2p_device" and _BLOCKS[b]["lossy"])

    # Check if strictly alternating series/shunt
    real_blocks = [b for b in blocks if b != "s2p_device"]
    alternating = all(
        _BLOCKS[a]["placement"] != _BLOCKS[b]["placement"]
        for a, b in zip(real_blocks, real_blocks[1:])
    )

    # Pure LPF/HPF ladders (classic archetypes)
    is_pure_lpf = all(b in ("series_L", "shunt_C") for b in real_blocks) and alternating
    is_pure_hpf = all(b in ("series_C", "shunt_L") for b in real_blocks) and alternating
    # Elliptic / passband+notch composites (e.g. pC-sLCp-pC, sL-pLCs-sL, pC-sL-pC-pLCs)
    is_filter_notch = (
        n_notch >= 1
        and n_lossy == 0
        and n_bp == 0
        and any(b in ("series_L", "shunt_C", "series_C", "shunt_L") for b in real_blocks)
    )
    # Single-block 2-element resonators
    is_single_res = len(real_blocks) == 1 and (n_notch == 1 or n_bp == 1)
    # Bandpass resonant ladders
    is_bandpass_ladder = n_bp >= 1 and n_lossy == 0 and alternating

    if is_pure_lpf or is_pure_hpf or is_single_res:
        tier = 0
    elif is_filter_notch and (alternating or n_notch == 1):
        tier = 0
    elif is_bandpass_ladder:
        tier = 1
    elif alternating and n_lossy == 0:
        tier = 1
    elif is_filter_notch:
        tier = 1
    elif n_lossy > 0 and alternating:
        tier = 2
    elif n_series_blk >= 1 and n_shunt_blk >= 1:
        tier = 2
    else:
        tier = 3

    # Prefer balanced series/shunt and fewer stacked consecutive same-placement blocks
    imbalance = abs(n_series_blk - n_shunt_blk)
    return (tier, n_lossy, imbalance, -n_notch, len(blocks))


def _build_template_from_blocks(
    blocks: tuple[str, ...],
    *,
    bridge_kind: str | None = None,
    s2p_spec: dict | None = None,
    z0_default: float = 50.0,
) -> dict:
    """Compile a canonical block sequence into a topology template dict."""
    elements: list[dict] = []
    variables: dict[str, dict] = {}
    resonant_pairs: list[dict] = []
    element_roles: dict[str, str] = {}

    counters = {"L": 0, "C": 0, "R": 0, "n": 0, "m": 0}

    def next_id(prefix: str) -> str:
        counters[prefix] += 1
        return f"{prefix}{counters[prefix]}"

    def add_var_elem(kind: str, nodes: list[str], role: str, var_role: str) -> str:
        eid = next_id(kind)
        if kind == "L":
            variables[eid] = {
                "unit": "nH", "min": 0.1, "max": 1000.0, "default": 10.0,
                "log": True, "snap": "E12", "role": var_role,
            }
            params = {"L": {"var": eid}}
        elif kind == "C":
            variables[eid] = {
                "unit": "pF", "min": 0.05, "max": 1000.0, "default": 3.0,
                "log": True, "snap": "E12", "role": var_role,
            }
            params = {"C": {"var": eid}}
        else:  # R
            variables[eid] = {
                "unit": "Ohm", "min": 1.0, "max": 10000.0, "default": 50.0,
                "log": True, "snap": "E12", "role": var_role,
            }
            params = {"R": {"var": eid}}
        elements.append({
            "id": eid,
            "kind": kind,
            "role": role,
            "nodes": list(nodes),
            "params": params,
        })
        element_roles[eid] = var_role
        return eid

    # Count series-advancing steps (including embedded S2P device)
    series_positions = [
        idx for idx, blk in enumerate(blocks)
        if blk == "s2p_device" or _BLOCKS[blk]["placement"] == "series"
    ]
    n_series_steps = len(series_positions)

    if n_series_steps == 0:
        # Purely shunt chain: connect P1 -> P2 via 1 mOhm through wire, attach shunts to P2
        elements.append({
            "id": "W1",
            "kind": "R",
            "role": topology_lib.THROUGH_ROLE,
            "nodes": ["P1", "P2"],
            "params": {"R": "1 mOhm"},
        })
        curr_node = "P2"
    else:
        curr_node = "P1"

    series_done = 0
    for blk in blocks:
        if blk == "s2p_device":
            series_done += 1
            next_node = "P2" if series_done == n_series_steps else next_id("n")
            s2p_params = {"file": s2p_spec["file"], "interp": s2p_spec.get("interp", "magphase")}
            if s2p_spec.get("z0") is not None:
                s2p_params["z0"] = float(s2p_spec["z0"])
            elements.append({
                "id": "DEV1",
                "kind": "S2P",
                "role": "device",
                "nodes": [curr_node, next_node],
                "params": s2p_params,
            })
            curr_node = next_node
            continue

        binfo = _BLOCKS[blk]
        if binfo["placement"] == "series":
            series_done += 1
            next_node = "P2" if series_done == n_series_steps else next_id("n")
            if blk == "series_L":
                add_var_elem("L", [curr_node, next_node], "series", "series_L")
            elif blk == "series_C":
                add_var_elem("C", [curr_node, next_node], "series", "series_C")
            elif blk == "series_R":
                add_var_elem("R", [curr_node, next_node], "series", "series_R")
            elif blk == "series_lc_series":
                mid = next_id("m")
                lid = add_var_elem("L", [curr_node, mid], "resonator", "res_series_L")
                cid = add_var_elem("C", [mid, next_node], "resonator", "res_series_C")
                resonant_pairs.append({"type": "series_lc_series", "L": lid, "C": cid})
            elif blk == "series_lc_parallel":
                lid = add_var_elem("L", [curr_node, next_node], "resonator", "res_notch_series_L")
                cid = add_var_elem("C", [curr_node, next_node], "resonator", "res_notch_series_C")
                resonant_pairs.append({"type": "series_lc_parallel", "L": lid, "C": cid})
            curr_node = next_node
        else:
            if blk == "shunt_L":
                add_var_elem("L", [curr_node, "0"], "shunt", "shunt_L")
            elif blk == "shunt_C":
                add_var_elem("C", [curr_node, "0"], "shunt", "shunt_C")
            elif blk == "shunt_R":
                add_var_elem("R", [curr_node, "0"], "shunt", "shunt_R")
            elif blk == "shunt_lc_series":
                mid = next_id("m")
                lid = add_var_elem("L", [curr_node, mid], "resonator", "res_notch_shunt_L")
                cid = add_var_elem("C", [mid, "0"], "resonator", "res_notch_shunt_C")
                resonant_pairs.append({"type": "shunt_lc_series", "L": lid, "C": cid})
            elif blk == "shunt_lc_parallel":
                lid = add_var_elem("L", [curr_node, "0"], "resonator", "res_tank_shunt_L")
                cid = add_var_elem("C", [curr_node, "0"], "resonator", "res_tank_shunt_C")
                resonant_pairs.append({"type": "shunt_lc_parallel", "L": lid, "C": cid})
            elif blk == "shunt_lr":
                mid = next_id("m")
                add_var_elem("L", [curr_node, mid], "shunt", "shunt_lr_L")
                add_var_elem("R", [mid, "0"], "shunt", "shunt_lr_R")

    if bridge_kind in ("C", "L"):
        add_var_elem(bridge_kind, ["P1", "P2"], "bridge", f"bridge_{bridge_kind}")

    n_elements = len(variables)
    codes = [
        "DEV" if b == "s2p_device" else _BLOCKS[b]["code"]
        for b in blocks
    ]
    if bridge_kind:
        codes.append(f"br{bridge_kind}")
    structure_id = f"m2_n{n_elements}_{'_'.join(codes)}"
    # Ensure <= 56 chars to leave headroom for "learned." prefix (<= 64)
    if len(structure_id) > 54:
        import hashlib
        digest = hashlib.md5(structure_id.encode("utf-8")).hexdigest()[:8]
        structure_id = f"m2_n{n_elements}_{'_'.join(codes[:4])}_{digest}"

    zh_parts = [
        "S2P器件" if b == "s2p_device" else _BLOCKS[b]["zh"]
        for b in blocks
    ]
    if bridge_kind:
        zh_parts.append(f"桥接{bridge_kind}")
    description = f"{n_elements}元件探索拓扑：{' -> '.join(zh_parts)}"

    ir_template = {
        "schema": circuit_ir.SCHEMA,
        "schema_version": circuit_ir.SCHEMA_VERSION,
        "ports": [
            {"num": 1, "node": "P1", "z0": float(z0_default)},
            {"num": 2, "node": "P2", "z0": float(z0_default)},
        ],
        "elements": elements,
    }

    blocks_list = list(blocks) + ([f"bridged_{bridge_kind}"] if bridge_kind else [])

    return {
        "structure_id": structure_id,
        "description": description,
        "blocks": blocks_list,
        "n_elements": n_elements,
        "ir_template": ir_template,
        "variables": variables,
        "_resonant_pairs": resonant_pairs,
        "_element_roles": element_roles,
    }


def _enumerate_for_size(
    target_n: int,
    allowed_blocks: list[str],
    allow_resonant: bool,
    *,
    cap_per_size: int = 240,
) -> list[tuple[str, ...]]:
    """Bounded DFS enumerating canonical block sequences with exact element count ``target_n``."""
    results: list[tuple[str, ...]] = []
    seen_sigs: set[tuple] = set()
    seq: list[str] = []

    def dfs(rem: int):
        if len(results) >= cap_per_size:
            return
        if rem == 0:
            tup = tuple(seq)
            sig = _chain_signature(tup)
            if sig not in seen_sigs:
                seen_sigs.add(sig)
                results.append(tup)
            return
        for blk in allowed_blocks:
            cost = _BLOCKS[blk]["n_el"]
            if cost > rem:
                continue
            if not _can_append_block(seq, blk, allow_resonant):
                continue
            seq.append(blk)
            dfs(rem - cost)
            seq.pop()
            if len(results) >= cap_per_size:
                return

    dfs(target_n)
    return results


def generate_candidate_topologies(
    max_elements: int = 5,
    min_elements: int = 2,
    max_structures: int = 40,
    allow_resonant: bool = True,
    allow_lossy: bool = False,
    skeleton_s2p=None,
    seed: int | None = None,
) -> list[dict]:
    """Generate diverse, deduplicated 2-port RF topology templates by grammar.

    Returns a list of candidate template dicts, each containing:
    ``structure_id``, ``description``, ``blocks``, ``n_elements``,
    ``ir_template``, ``variables``.
    """
    min_el = max(1, min(8, int(min_elements)))
    max_el = max(min_el, min(8, int(max_elements)))
    # 500：模式二的验收口径（重放 DAB 时枚举不少于 500 种结构）；实测
    # 8 元件 200 结构全流程约 5 秒，500 的瓶颈在采样与精修而不是枚举。
    max_str = max(1, min(500, int(max_structures)))
    s2p_spec = _parse_skeleton_s2p(skeleton_s2p)

    allowed_blocks = [
        b for b in _BLOCK_ORDER
        if (allow_resonant or not _BLOCKS[b]["resonant"])
        and (allow_lossy or not _BLOCKS[b]["lossy"])
    ]
    if not allowed_blocks:
        return []

    # Collect candidates bucketed by exact element count n in [min_el, max_el]
    by_n: dict[int, list[tuple[tuple, tuple[str, ...], str | None]]] = {
        n: [] for n in range(min_el, max_el + 1)
    }
    global_sigs: set[tuple] = set()

    if s2p_spec is None:
        for n in range(min_el, max_el + 1):
            # Include bridged-T archetypes if element count matches
            for base_blocks, br_kind, _suffix, _desc in _BRIDGED_ARCHETYPES:
                el_cnt = sum(_BLOCKS[b]["n_el"] for b in base_blocks) + 1
                if el_cnt == n:
                    sig = _chain_signature(base_blocks, br_kind)
                    if sig not in global_sigs:
                        global_sigs.add(sig)
                        by_n[n].append((_structure_priority(base_blocks, br_kind), base_blocks, br_kind))

            seqs = _enumerate_for_size(n, allowed_blocks, allow_resonant, cap_per_size=260)
            for tup in seqs:
                sig = _chain_signature(tup)
                if sig in global_sigs:
                    continue
                global_sigs.add(sig)
                by_n[n].append((_structure_priority(tup), tup, None))
    else:
        # Embed S2P device between input (left) and output (right) matching networks
        small_cache: dict[int, list[tuple[str, ...]]] = {0: [()]}
        for k in range(1, max_el + 1):
            small_cache[k] = _enumerate_for_size(k, allowed_blocks, allow_resonant, cap_per_size=40)
        for n in range(min_el, max_el + 1):
            for n_left in range(0, n + 1):
                n_right = n - n_left
                lefts = small_cache[n_left][:12]
                rights = small_cache[n_right][:12]
                for lb in lefts:
                    for rb in rights:
                        full = lb + ("s2p_device",) + rb
                        sig = _chain_signature(full)
                        if sig in global_sigs:
                            continue
                        global_sigs.add(sig)
                        by_n[n].append((_structure_priority(full), full, None))

    # Deterministic tie-breaking (with optional seed jitter within same priority tier)
    import random
    py_rng = random.Random(seed) if seed is not None else None
    for n in by_n:
        if py_rng is not None:
            by_n[n].sort(key=lambda item: (item[0], py_rng.random()))
        else:
            by_n[n].sort(key=lambda item: (item[0], item[1], item[2] or ""))

    # Round-robin across element counts so every n gets balanced representation
    selected: list[tuple[tuple[str, ...], str | None]] = []
    cursors = {n: 0 for n in range(min_el, max_el + 1)}
    while len(selected) < max_str:
        progressed = False
        for n in range(min_el, max_el + 1):
            idx = cursors[n]
            bucket = by_n[n]
            if idx < len(bucket):
                _prio, blocks_t, br_k = bucket[idx]
                selected.append((blocks_t, br_k))
                cursors[n] = idx + 1
                progressed = True
                if len(selected) >= max_str:
                    break
        if not progressed:
            break

    # Compile templates & ensure unique structure_ids
    templates: list[dict] = []
    used_ids: set[str] = set()
    for blocks_t, br_k in selected:
        tpl = _build_template_from_blocks(blocks_t, bridge_kind=br_k, s2p_spec=s2p_spec)
        sid = tpl["structure_id"]
        if sid in used_ids:
            k = 2
            while f"{sid}_{k}" in used_ids:
                k += 1
            tpl["structure_id"] = f"{sid}_{k}"
        used_ids.add(tpl["structure_id"])
        templates.append(tpl)
    return templates


# ---------------------------------------------------------------------------
# 3. Passband / Notch Inference & Band-Scaled Parameterization
# ---------------------------------------------------------------------------

def _infer_passband_and_notches(
    global_band: dict, obj_items: list[dict], con_items: list[dict]
) -> tuple[dict, list[float]]:
    """Infer working passband (for signal-path invariants) & stopband/notch frequencies."""
    pb_bands: list[dict] = []
    notch_freqs: list[float] = []

    for item in con_items:
        expr = item["expr"].replace(" ", "").lower()
        op = item["op"]
        val = float(item["value"])
        if "s(2,1)" in expr or "s(1,2)" in expr:
            if op in (">=", ">") and val >= -12.0:
                if item.get("_band"):
                    pb_bands.append(item["_band"])
            elif op in ("<=", "<") and val <= -10.0:
                if item.get("_at_hz") is not None:
                    notch_freqs.append(float(item["_at_hz"]))
                elif item.get("_band"):
                    b = item["_band"]
                    notch_freqs.append(math.sqrt(b["start_hz"] * b["stop_hz"]))
        elif "s(1,1)" in expr or "s(2,2)" in expr:
            if op in ("<=", "<") and val <= -4.0 and item.get("_band"):
                pb_bands.append(item["_band"])

    if not pb_bands:
        for item in obj_items:
            expr = item["expr"].replace(" ", "").lower()
            if (
                (("s(2,1)" in expr or "s(1,2)" in expr) and item["direction"] == "maximize")
                or (("s(1,1)" in expr or "s(2,2)" in expr) and item["direction"] == "minimize")
            ) and item.get("_band"):
                pb_bands.append(item["_band"])

    if pb_bands:
        start_hz = min(b["start_hz"] for b in pb_bands)
        stop_hz = max(b["stop_hz"] for b in pb_bands)
        passband = {
            "start_hz": float(start_hz),
            "stop_hz": float(stop_hz),
            "unit": global_band.get("unit", "Hz"),
            "label": f"{start_hz:.4g}–{stop_hz:.4g} Hz",
        }
    else:
        passband = dict(global_band)

    # Deduplicate notch frequencies (preserving order)
    uniq_notches: list[float] = []
    for f in notch_freqs:
        if all(abs(f - u) > 1e-4 * max(1.0, u) for u in uniq_notches):
            uniq_notches.append(f)
    return passband, uniq_notches


def _scale_template_variables(
    tpl: dict,
    global_band: dict,
    passband: dict,
    notch_freqs: list[float],
    z_ref: float,
) -> dict[str, dict]:
    """Build band-scaled physical ranges centered around Z0/(2*pi*f0) and 1/(2*pi*f0*Z0)."""
    f_pb_lo, f_pb_hi = passband["start_hz"], passband["stop_hz"]
    f_pb_geo = math.sqrt(f_pb_lo * f_pb_hi)
    f_all_lo = min([global_band["start_hz"], f_pb_lo] + notch_freqs)
    f_all_hi = max([global_band["stop_hz"], f_pb_hi] + notch_freqs)

    l_nom = (z_ref / (_TWO_PI * f_pb_geo)) * 1e9  # nH
    l_lo = max(0.05, 0.03 * (z_ref / (_TWO_PI * f_all_hi)) * 1e9)
    l_hi = min(50000.0, 30.0 * (z_ref / (_TWO_PI * f_all_lo)) * 1e9)
    if l_lo >= l_hi:
        l_lo, l_hi = max(0.05, l_nom * 0.05), min(50000.0, l_nom * 20.0)
    l_def = min(max(l_nom, l_lo * 1.1), l_hi / 1.1)

    c_nom = (1.0 / (_TWO_PI * f_pb_geo * z_ref)) * 1e12  # pF
    c_lo = max(0.02, 0.03 * (1.0 / (_TWO_PI * f_all_hi * z_ref)) * 1e12)
    c_hi = min(100000.0, 30.0 * (1.0 / (_TWO_PI * f_all_lo * z_ref)) * 1e12)
    if c_lo >= c_hi:
        c_lo, c_hi = max(0.02, c_nom * 0.05), min(100000.0, c_nom * 20.0)
    c_def = min(max(c_nom, c_lo * 1.1), c_hi / 1.1)

    scaled: dict[str, dict] = {}
    roles = tpl.get("_element_roles") or {}
    for vname, spec in tpl["variables"].items():
        s = dict(spec)
        unit = s["unit"]
        role = roles.get(vname, s.get("role", ""))
        if unit == "nH":
            s["min"] = round(l_lo, 6)
            s["max"] = round(l_hi, 6)
            s["default"] = round(l_def, 6)
        elif unit == "pF":
            s["min"] = round(c_lo, 6)
            s["max"] = round(c_hi, 6)
            s["default"] = round(c_def, 6)
        elif unit == "Ohm":
            if role.startswith("shunt"):
                r_lo = max(1.0, 0.25 * z_ref)
                r_hi = min(50000.0, 100.0 * z_ref)
                r_def = min(max(2.0 * z_ref, r_lo), r_hi)
            else:
                r_lo = 0.5
                r_hi = min(5000.0, 9.5 * z_ref)
                r_def = min(max(0.5 * z_ref, r_lo), r_hi)
            s["min"] = round(r_lo, 6)
            s["max"] = round(r_hi, 6)
            s["default"] = round(r_def, 6)
        scaled[vname] = s

    # Tune notch resonant pairs' defaults outside passband (at target notch or 2.5*f_pb_hi)
    # so structural screening does not falsely prune valid notch topologies on narrow passbands.
    default_notch_f = notch_freqs[0] if notch_freqs else (2.5 * f_pb_hi)
    for rp in tpl.get("_resonant_pairs") or []:
        if rp["type"] in ("shunt_lc_series", "series_lc_parallel"):
            vL, vC = rp["L"], rp["C"]
            if vL in scaled and vC in scaled:
                l_n = (1.5 * z_ref / (_TWO_PI * default_notch_f)) * 1e9
                c_n = (1.0 / (_TWO_PI * default_notch_f * 1.5 * z_ref)) * 1e12
                scaled[vL]["default"] = round(min(max(l_n, scaled[vL]["min"]), scaled[vL]["max"]), 6)
                scaled[vC]["default"] = round(min(max(c_n, scaled[vC]["min"]), scaled[vC]["max"]), 6)
    return scaled


def _instantiate_template(
    tpl: dict, var_specs: dict[str, dict], values: dict[str, float] | None = None,
    *, source_z0: float = 50.0, load_z0: float = 50.0
) -> dict:
    """Instantiate a Mode-2 template directly to a normalized SI circuit IR."""
    vals = values or {}
    unit_scale = {"nH": 1e-9, "pF": 1e-12, "Ohm": 1.0}
    elements = []
    for el in tpl["ir_template"]["elements"]:
        params = {}
        for pkey, raw in (el.get("params") or {}).items():
            if isinstance(raw, dict) and "var" in raw:
                vname = raw["var"]
                vspec = var_specs[vname]
                val_nat = float(vals.get(vname, vspec["default"]))
                params[pkey] = val_nat * unit_scale[vspec["unit"]]
            elif isinstance(raw, str) and pkey == "R":
                params[pkey] = circuit_ir.parse_quantity(raw, "resistance")
            else:
                params[pkey] = raw
        elements.append({
            "id": el["id"],
            "kind": el["kind"],
            "nodes": list(el["nodes"]),
            "params": params,
        })
    ir = {
        "schema": circuit_ir.SCHEMA,
        "schema_version": circuit_ir.SCHEMA_VERSION,
        "name": tpl["structure_id"],
        "ports": [
            {"num": 1, "node": "P1", "z0": float(source_z0)},
            {"num": 2, "node": "P2", "z0": float(load_z0)},
        ],
        "elements": elements,
    }
    return circuit_ir.normalize_ir(ir)


def _template_var_bindings(tpl: dict, var_specs: dict[str, dict]) -> dict[str, list[tuple[str, str, float]]]:
    unit_scale = {"nH": 1e-9, "pF": 1e-12, "Ohm": 1.0}
    bindings: dict[str, list[tuple[str, str, float]]] = {}
    for el in tpl["ir_template"]["elements"]:
        eid = el["id"]
        for pkey, raw in (el.get("params") or {}).items():
            if isinstance(raw, dict) and "var" in raw:
                vname = raw["var"]
                factor = unit_scale[var_specs[vname]["unit"]]
                bindings.setdefault(vname, []).append((eid, pkey, factor))
    return bindings


def _signal_path_var_limits(
    tpl: dict, var_names: list[str], var_specs: dict[str, dict], passband: dict, z_ref: float
) -> tuple[list[float], list[float]]:
    """Compute per-variable [hard_lo, hard_hi] avoiding single-element signal-path blocks."""
    f_pb_lo, f_pb_hi = passband["start_hz"], passband["stop_hz"]
    roles = tpl.get("_element_roles") or {}
    hard_lo = []
    hard_hi = []
    for name in var_names:
        spec = var_specs[name]
        lo, hi = float(spec["min"]), float(spec["max"])
        role = roles.get(name, "")
        if role == "shunt_L":
            # 2*pi*f_pb_lo*L >= 0.2*z_ref
            min_l = (0.205 * z_ref / (_TWO_PI * f_pb_lo)) * 1e9
            lo = max(lo, min_l)
        elif role == "shunt_C":
            # 1/(2*pi*f_pb_hi*C) >= 0.2*z_ref
            max_c = (1.0 / (_TWO_PI * f_pb_hi * 0.205 * z_ref)) * 1e12
            hi = min(hi, max_c)
        elif role == "shunt_R":
            lo = max(lo, 0.205 * z_ref)
        elif role == "series_L":
            # 串联电感的感抗在带内最高频处最大：上限按 f_high 算，保证全带
            # |X| <= 20*z_ref（此前按 f_low，会放行"低端直通、高端阻断"的取值，
            # 2026-11-30 复审与 rf_invariants 的规则 3 同源同修）。
            max_l = (19.5 * z_ref / (_TWO_PI * f_pb_hi)) * 1e9
            hi = min(hi, max_l)
        elif role == "series_C":
            # 串联电容的容抗在带内最低频处最大：下限按 f_low 算。
            min_c = (1.0 / (_TWO_PI * f_pb_lo * 19.5 * z_ref)) * 1e12
            lo = max(lo, min_c)
        elif role == "series_R":
            hi = min(hi, 9.9 * z_ref)
        if lo > hi:
            # Degenerate wide band: revert to spec bounds
            lo, hi = float(spec["min"]), float(spec["max"])
        hard_lo.append(lo)
        hard_hi.append(hi)
    return hard_lo, hard_hi


def _build_physics_seeds(
    tpl: dict,
    var_names: list[str],
    var_specs: dict[str, dict],
    hard_lo: list[float],
    hard_hi: list[float],
    passband: dict,
    notch_freqs: list[float],
    z_ref: float,
) -> list[list[float]]:
    """Construct physics-guided seed vectors (passband scaled + notch/bandpass tuned)."""
    f_pb_lo, f_pb_hi = passband["start_hz"], passband["stop_hz"]
    f_pb_geo = math.sqrt(f_pb_lo * f_pb_hi)
    roles = tpl.get("_element_roles") or {}
    res_pairs = tpl.get("_resonant_pairs") or []

    # Candidate cutoff / scaling frequencies
    scale_freqs = [f_pb_geo, f_pb_hi]
    if notch_freqs:
        above = [f for f in notch_freqs if f > f_pb_hi]
        below = [f for f in notch_freqs if f < f_pb_lo]
        if above:
            scale_freqs.append(math.sqrt(f_pb_hi * min(above)))
        if below:
            scale_freqs.append(math.sqrt(max(below) * f_pb_lo))

    points: list[list[float]] = []
    seen: set[tuple] = set()

    def add_point(val_map: dict[str, float]):
        vec = []
        for idx, name in enumerate(var_names):
            v = float(val_map.get(name, var_specs[name]["default"]))
            if not math.isfinite(v):
                return
            v = min(max(v, hard_lo[idx]), hard_hi[idx])
            vec.append(v)
        key = tuple(round(x, 6) for x in vec)
        if key not in seen:
            seen.add(key)
            points.append(vec)

    def base_map_at(f_ref: float, z_mult: float = 1.0) -> dict[str, float]:
        mp: dict[str, float] = {}
        for name in var_names:
            unit = var_specs[name]["unit"]
            role = roles.get(name, "")
            if unit == "nH":
                mp[name] = (z_mult * z_ref / (_TWO_PI * f_ref)) * 1e9
            elif unit == "pF":
                mp[name] = (1.0 / (_TWO_PI * f_ref * z_mult * z_ref)) * 1e12
            elif unit == "Ohm":
                mp[name] = 2.0 * z_ref if role.startswith("shunt") else 0.5 * z_ref
        return mp

    # 1. Pure scaled seeds
    for f_ref in scale_freqs:
        add_point(base_map_at(f_ref, 1.0))
        add_point(base_map_at(f_ref, 1.4))

    # 2. Resonant pair tuning seeds
    if res_pairs:
        base_f = scale_freqs[-1] if len(scale_freqs) > 2 else f_pb_hi
        target_notches = notch_freqs[:2] if notch_freqs else [f_pb_hi * 2.0]
        for z_mult in (0.6, 1.5, 3.5):
            for k_notch, f_n in enumerate(target_notches):
                mp = base_map_at(base_f, 1.0)
                for p_idx, rp in enumerate(res_pairs):
                    btype = rp["type"]
                    vL, vC = rp["L"], rp["C"]
                    if btype in ("shunt_lc_series", "series_lc_parallel"):
                        fn_use = target_notches[(k_notch + p_idx) % len(target_notches)]
                        mp[vL] = (z_mult * z_ref / (_TWO_PI * fn_use)) * 1e9
                        mp[vC] = (1.0 / (_TWO_PI * fn_use * z_mult * z_ref)) * 1e12
                    else:
                        # Bandpass resonator tuned to passband center
                        mp[vL] = (z_mult * z_ref / (_TWO_PI * f_pb_geo)) * 1e9
                        mp[vC] = (1.0 / (_TWO_PI * f_pb_geo * z_mult * z_ref)) * 1e12
                add_point(mp)

    return points


def _infer_topology_class(tpl: dict) -> str:
    blocks = tpl.get("blocks") or []
    has_r = any("R" in b or "lr" in b for b in blocks)
    has_notch = any(b in ("shunt_lc_series", "series_lc_parallel") for b in blocks)
    has_bp = any(b in ("shunt_lc_parallel", "series_lc_series") for b in blocks)
    if has_notch and len(blocks) == 1:
        return "notch"
    if has_r and all("R" in b for b in blocks):
        return "attenuator"
    if len(blocks) == 2 and not has_notch and not has_bp and not has_r:
        return "matching"
    if has_notch or has_bp or tpl["n_elements"] >= 3:
        return "filter"
    return "section"


def _build_ads_build(ir_template: dict, var_specs: dict[str, dict]) -> dict:
    """Construct valid ``topology_lib`` ``ads_build`` block for a template."""
    master_map = {
        "R": "ads_rflib:R",
        "L": "ads_rflib:L",
        "C": "ads_rflib:C",
        "TLIN": "ads_tlines:TLIN",
        "S2P": "ads_datacmps:S2P",
    }
    instances = []
    has_through = False
    for el in ir_template["elements"]:
        if el.get("role") == topology_lib.THROUGH_ROLE:
            has_through = True
            continue
        kind = el["kind"]
        master = master_map.get(kind, f"ads_rflib:{kind}")
        ads_params = {}
        for pkey, raw in (el.get("params") or {}).items():
            if isinstance(raw, dict) and "var" in raw:
                vname = raw["var"]
                unit = var_specs[vname]["unit"]
                ads_params[pkey] = f"{vname} {unit}"
            elif isinstance(raw, (str, int, float)) and not isinstance(raw, bool):
                ads_params[pkey] = raw
        instances.append({"name": el["id"], "master": master, "params": ads_params})
    out: dict = {"instances": instances, "ports": "TermG"}
    if has_through:
        out["note"] = "W1 为 IR 直通连线（1 mOhm 电阻），ADS 原理图建图时直接连线即可。"
    return out


# ---------------------------------------------------------------------------
# 4. Single-Structure Exploration Loop
# ---------------------------------------------------------------------------

def _explore_single_structure(
    tpl: dict,
    freqs_hz,
    global_band: dict,
    passband: dict,
    notch_freqs: list[float],
    obj_items: list[dict],
    con_items: list[dict],
    *,
    source_z0: float,
    load_z0: float,
    n_samples: int,
    refine_rounds: int,
    tolerance_pct: float,
    require_dc_path: bool,
    snap_series: str | None,
    has_s2p: bool,
    rng,
) -> tuple[dict | None, int, dict | None, int]:
    """Screen, optimize, and verify one candidate topology structure.

    Returns ``(candidate_or_none, eval_count, prune_info_or_none, filtered_samples)``.
    """
    np = linsolve._np()
    z_ref = math.sqrt(source_z0 * load_z0)
    var_specs = _scale_template_variables(tpl, global_band, passband, notch_freqs, z_ref)
    var_names = sorted(var_specs.keys())
    bindings = _template_var_bindings(tpl, var_specs)

    # Step 1: Structure-level invariant screening at band-scaled defaults
    default_ir = _instantiate_template(tpl, var_specs, source_z0=source_z0, load_z0=load_z0)
    struct_inv = rf_invariants.check_invariants(
        default_ir,
        passband,
        z0=z_ref,
        require_dc_path=require_dc_path,
        check_srf=False,
        active_stability=False,
    )
    if not struct_inv["ok"]:
        first = struct_inv["violations"][0]
        prune_info = {
            "structure_id": tpl["structure_id"],
            "n_elements": tpl["n_elements"],
            "rule": first["rule"],
            "message": first["message"],
            "rules": [v["rule"] for v in struct_inv["violations"]],
        }
        return None, 0, prune_info, 0

    # Step 2: Band-scaled sampling + vectorized signal-path invariant filter
    is_log = [bool(var_specs[n].get("log", True)) for n in var_names]
    hard_lo, hard_hi = _signal_path_var_limits(tpl, var_names, var_specs, passband, z_ref)
    hard_lo_arr = np.asarray(hard_lo, dtype=float)
    hard_hi_arr = np.asarray(hard_hi, dtype=float)

    bounds = []
    for name, log_flag in zip(var_names, is_log):
        lo, hi = float(var_specs[name]["min"]), float(var_specs[name]["max"])
        bounds.append((math.log10(lo), math.log10(hi)) if log_flag else (lo, hi))
    lo_arr = np.array([b[0] for b in bounds], dtype=float)
    hi_arr = np.array([b[1] for b in bounds], dtype=float)
    span_arr = hi_arr - lo_arr

    # Build index pairs for resonant-coupled refinement
    name_to_idx = {n: i for i, n in enumerate(var_names)}
    res_idx_pairs = [
        (name_to_idx[rp["L"]], name_to_idx[rp["C"]])
        for rp in (tpl.get("_resonant_pairs") or [])
        if rp["L"] in name_to_idx and rp["C"] in name_to_idx
    ]

    seed_nat = _build_physics_seeds(
        tpl, var_names, var_specs, hard_lo, hard_hi, passband, notch_freqs, z_ref
    )
    seed_strat = (
        design_search._to_strategy_matrix(seed_nat, is_log)
        if seed_nat
        else np.empty((0, len(var_names)), dtype=float)
    )
    n_lhs = max(8, n_samples - len(seed_strat))
    lhs_strat = design_search._lhs_samples(n_lhs, bounds, rng)
    raw_strat = np.vstack([seed_strat, lhs_strat]) if len(seed_strat) else lhs_strat
    raw_nat = design_search._from_strategy_matrix(raw_strat, is_log)

    # Filter out sample points violating single-element signal-path bounds
    valid_mask = np.all((raw_nat >= hard_lo_arr[None, :]) & (raw_nat <= hard_hi_arr[None, :]), axis=1)
    filtered_samples = int(np.count_nonzero(~valid_mask))
    if np.any(valid_mask):
        pool_nat = raw_nat[valid_mask]
        pool_strat = raw_strat[valid_mask]
    else:
        pool_nat = np.clip(raw_nat, hard_lo_arr[None, :], hard_hi_arr[None, :])
        pool_strat = design_search._to_strategy_matrix(pool_nat.tolist(), is_log)

    overrides = design_search._matrix_to_overrides(pool_nat, var_names, bindings)
    S_batch = linsolve.solve_batch(default_ir, freqs_hz, overrides)
    total_evals = len(overrides)
    pool_obj, pool_feas, pool_maxv, pool_totv = design_search._score_batch(
        S_batch, freqs_hz, obj_items, con_items
    )

    # Step 3: Local refinement rounds (box + resonant-coupled perturbation)
    hard_lo_strat = np.array(
        [math.log10(v) if lg else v for v, lg in zip(hard_lo, is_log)], dtype=float
    )
    hard_hi_strat = np.array(
        [math.log10(v) if lg else v for v, lg in zip(hard_hi, is_log)], dtype=float
    )

    n_refine = max(24, min(n_samples, max(48, n_samples // 2)))
    for r in range(1, refine_rounds + 1):
        order = design_search._rank_indices_in_batch(pool_obj, pool_feas, pool_maxv, pool_totv)
        elites = pool_strat[order[: min(8, len(order))]]
        half_w = 0.5 * (0.35 ** r) * span_arr
        n_elites = len(elites)
        centers = elites[np.arange(n_refine) % n_elites]
        noise = rng.uniform(-1.0, 1.0, size=(n_refine, len(var_names))) * half_w
        cand_strat = centers + noise

        # For half of refinement samples, couple resonant (L, C) pairs along
        # frequency (log L + log C) & impedance (log L - log C) axes so sharp
        # notches converge rapidly.
        if res_idx_pairs:
            half_n = n_refine // 2
            for idx_l, idx_c in res_idx_pairs:
                du = rng.uniform(-1.0, 1.0, size=half_n) * (0.12 * (0.4 ** r))
                dv = rng.uniform(-1.0, 1.0, size=half_n) * (0.5 * half_w[idx_l])
                cand_strat[:half_n, idx_l] = centers[:half_n, idx_l] + 0.5 * (du + dv)
                cand_strat[:half_n, idx_c] = centers[:half_n, idx_c] + 0.5 * (du - dv)

        cand_strat = np.clip(cand_strat, hard_lo_strat, hard_hi_strat)
        cand_nat = design_search._from_strategy_matrix(cand_strat, is_log)
        ov_r = design_search._matrix_to_overrides(cand_nat, var_names, bindings)
        S_r = linsolve.solve_batch(default_ir, freqs_hz, ov_r)
        total_evals += len(ov_r)
        obj_r, feas_r, maxv_r, totv_r = design_search._score_batch(
            S_r, freqs_hz, obj_items, con_items
        )

        pool_strat = np.vstack([pool_strat, cand_strat])
        pool_nat = np.vstack([pool_nat, cand_nat])
        pool_obj = np.concatenate([pool_obj, obj_r])
        pool_feas = np.concatenate([pool_feas, feas_r])
        pool_maxv = np.concatenate([pool_maxv, maxv_r])
        pool_totv = np.concatenate([pool_totv, totv_r])

    best_idx = design_search._rank_indices_in_batch(pool_obj, pool_feas, pool_maxv, pool_totv)[0]
    best_values = {name: float(pool_nat[best_idx, d]) for d, name in enumerate(var_names)}

    snapped = False
    used_series = None
    if snap_series:
        for name in var_names:
            val = best_values[name]
            if val != 0:
                sv = topology_lib.snap_value(val, snap_series)
                best_values[name] = min(max(sv, float(var_specs[name]["min"])), float(var_specs[name]["max"]))
        snapped = True
        used_series = snap_series.upper()

    best_ir = _instantiate_template(tpl, var_specs, best_values, source_z0=source_z0, load_z0=load_z0)
    exact = design_search._exact_verify_candidate(best_ir, freqs_hz, obj_items, con_items)
    total_evals += 1

    best_inv = rf_invariants.check_invariants(
        best_ir,
        passband,
        z0=z_ref,
        require_dc_path=require_dc_path,
        check_srf=True,
        active_stability=has_s2p,
        freqs_hz=freqs_hz.tolist() if has_s2p else None,
    )

    # Sensitivity check (+/- tolerance_pct%)
    sensitivity = None
    if tolerance_pct > 0:
        tol = tolerance_pct / 100.0
        base_vec = np.array([best_values[n] for n in var_names], dtype=float)
        nat_lo = np.array([float(var_specs[n]["min"]) for n in var_names], dtype=float)
        nat_hi = np.array([float(var_specs[n]["max"]) for n in var_names], dtype=float)
        factors = 1.0 + rng.uniform(-tol, tol, size=(design_search._SENSITIVITY_TRIALS, len(var_names)))
        pert_nat = np.clip(base_vec[None, :] * factors, nat_lo[None, :], nat_hi[None, :])
        pert_ov = design_search._matrix_to_overrides(pert_nat, var_names, bindings)
        S_pert = linsolve.solve_batch(default_ir, freqs_hz, pert_ov)
        total_evals += len(pert_ov)
        p_obj, p_feas, p_maxv, _p_totv = design_search._score_batch(
            S_pert, freqs_hz, obj_items, con_items
        )
        finite_obj = p_obj[np.isfinite(p_obj)]
        sensitivity = {
            "tolerance_pct": float(tolerance_pct),
            "n_trials": design_search._SENSITIVITY_TRIALS,
            "robust_pass_rate": round(float(np.mean(p_feas)), 4),
            "worst_objective": round(float(np.max(finite_obj)), 6) if finite_obj.size else None,
            "worst_max_violation": round(float(np.max(p_maxv)), 6),
        }

    # Update variable defaults to the optimized values for promotion readiness
    persisted_vars = {}
    for name in var_names:
        vs = dict(var_specs[name])
        v = float(best_values[name])
        vs["min"] = min(float(vs["min"]), v * 0.5)
        vs["max"] = max(float(vs["max"]), v * 2.0)
        vs["default"] = round(v, 6)
        persisted_vars[name] = vs

    # Compute series_count using topology_lib on a lightweight wrapper
    n_series = topology_lib.series_count({"circuit": tpl["ir_template"]})
    units = {name: var_specs[name]["unit"] for name in var_names}
    clean_values = {name: round(float(best_values[name]), 6) for name in var_names}

    cand = {
        "topology_id": tpl["structure_id"],
        "structure_id": tpl["structure_id"],
        "name": tpl["description"],
        "description": tpl["description"],
        "class": _infer_topology_class(tpl),
        "blocks": list(tpl["blocks"]),
        "n_elements": tpl["n_elements"],
        "n_series": n_series,
        "feasible": bool(exact["feasible"] and best_inv["ok"]),
        "metrics_feasible": bool(exact["feasible"]),
        "invariants_ok": bool(best_inv["ok"]),
        "invariants": {
            "ok": best_inv["ok"],
            "severity": best_inv["severity"],
            "violations": best_inv["violations"],
            "warnings": best_inv["warnings"],
            "checked_rules": best_inv["checked_rules"],
        },
        "objective": exact["objective"],
        "max_violation": exact["max_violation"],
        "total_violation": exact["total_violation"],
        "metrics": exact["metrics"],
        "values": clean_values,
        "units": units,
        "variables": persisted_vars,
        "sensitivity": sensitivity,
        "snapped": snapped,
        "snap_series": used_series,
        "ir": best_ir,
        "ir_template": copy.deepcopy(tpl["ir_template"]),
        "ads_build": _build_ads_build(tpl["ir_template"], persisted_vars),
    }
    return cand, total_evals, None, filtered_samples


def _explore_rank_key(cand: dict):
    inv_pen = 0 if cand.get("invariants_ok", True) else 1
    if cand["feasible"]:
        rpr = (cand.get("sensitivity") or {}).get("robust_pass_rate")
        rpr_key = -float(rpr) if rpr is not None else 0.0
        obj = float(cand["objective"]) if cand["objective"] is not None else math.inf
        return (0, inv_pen, rpr_key, obj, cand["n_elements"], cand["structure_id"])
    mv = float(cand["max_violation"]) if cand["max_violation"] is not None else math.inf
    tv = float(cand["total_violation"]) if cand["total_violation"] is not None else math.inf
    obj = float(cand["objective"]) if cand["objective"] is not None else math.inf
    return (1, inv_pen, mv, tv, obj, cand["n_elements"], cand["structure_id"])


def _compact_explore_candidate(cand: dict) -> dict:
    return {
        "rank": cand["rank"],
        "topology_id": cand["topology_id"],
        "structure_id": cand["structure_id"],
        "name": cand["name"],
        "description": cand["description"],
        "class": cand["class"],
        "blocks": cand["blocks"],
        "n_elements": cand["n_elements"],
        "n_series": cand["n_series"],
        "feasible": cand["feasible"],
        "objective": cand["objective"],
        "max_violation": cand["max_violation"],
        "metrics": cand["metrics"],
        "values": cand["values"],
        "units": cand["units"],
        "sensitivity": cand["sensitivity"],
        "invariants": {
            "ok": cand["invariants"]["ok"],
            "severity": cand["invariants"]["severity"],
            "n_violations": len(cand["invariants"]["violations"]),
            "n_warnings": len(cand["invariants"]["warnings"]),
        },
        "snapped": cand["snapped"],
        "snap_series": cand["snap_series"],
        "ads_verified": bool(cand.get("ads_verified", False)),
        "ads_mismatch": bool(cand.get("ads_mismatch", False)),
    }


# ---------------------------------------------------------------------------
# 5. Main Mode-2 Exploration Orchestrator Handler
# ---------------------------------------------------------------------------

def run_boundary_exploration_handler(args: dict | None = None) -> dict:
    """Mode-2 grammar-driven boundary exploration orchestrator."""
    t0 = time.perf_counter()
    args = dict(args or {})
    np = linsolve._np()

    try:
        global_band = design_search._normalize_band_strict(args.get("band"), "band")
        obj_items, con_items = design_search._prepare_spec_items(
            args.get("objectives"), args.get("constraints"), global_band
        )

        source_z0 = float(args.get("source_z0", 50.0))
        load_z0 = float(args.get("load_z0", 50.0))
        if not (
            design_search._is_number(source_z0) and source_z0 > 0
            and design_search._is_number(load_z0) and load_z0 > 0
        ):
            raise ValueError("source_z0 and load_z0 must be positive finite numbers")

        min_elements = design_search._clamp_int(args.get("min_elements"), 2, 1, 8)
        max_elements = design_search._clamp_int(args.get("max_elements"), 5, 1, 8)
        if min_elements > max_elements:
            raise ValueError(f"min_elements ({min_elements}) cannot exceed max_elements ({max_elements})")

        max_structures = design_search._clamp_int(args.get("max_structures"), 36, 1, 500)
        n_samples = design_search._clamp_int(args.get("n_samples"), 96, 16, 1000)
        refine_rounds = design_search._clamp_int(args.get("refine_rounds"), 2, 0, 5)
        top_k = design_search._clamp_int(args.get("top_k"), 5, 1, 20)
        n_points = design_search._clamp_int(args.get("n_points"), 101, 25, 1001)

        tol_raw = args.get("tolerance_pct", 5.0)
        if not design_search._is_number(tol_raw) or float(tol_raw) < 0:
            raise ValueError(f"tolerance_pct must be >= 0, got {tol_raw!r}")
        tolerance_pct = float(tol_raw)

        allow_lossy = bool(args.get("allow_lossy", False))
        allow_resonant = bool(args.get("allow_resonant", True))
        require_dc_path = bool(args.get("require_dc_path", False))
        skeleton_s2p = args.get("skeleton_s2p")
        s2p_spec = _parse_skeleton_s2p(skeleton_s2p)

        snap_series = args.get("snap_series")
        if snap_series is not None:
            if not isinstance(snap_series, str) or snap_series.upper() not in topology_lib.SERIES:
                raise ValueError(
                    f"snap_series must be one of {topology_lib.SERIES} or None, got {snap_series!r}"
                )
            snap_series = snap_series.upper()

        seed_raw = args.get("seed")
        if seed_raw is None:
            seed = 1 + secrets.randbelow(2 ** 31 - 2)
        elif isinstance(seed_raw, bool) or not isinstance(seed_raw, int):
            raise ValueError(f"seed must be an integer, got {seed_raw!r}")
        else:
            seed = int(seed_raw)

        # ADS 批量复核（迭代 4，与 run_design_search 同款）：>0 时对前 N 名候选
        # 跑真实 ADS 网表仿真并逐指标对拍；默认 0 关闭。
        ads_verify_top_k = design_search._clamp_int(args.get("ads_verify_top_k"), 0, 0, 10)
        ads_verify_timeout_s = float(args.get("ads_verify_timeout_s") or 120.0)
        if not (design_search._is_number(ads_verify_timeout_s) and ads_verify_timeout_s > 0):
            ads_verify_timeout_s = 120.0

        freqs_hz = design_search._build_search_freq_grid(
            global_band, obj_items + con_items, n_points=n_points
        )
        passband, notch_freqs = _infer_passband_and_notches(global_band, obj_items, con_items)

        templates = generate_candidate_topologies(
            max_elements=max_elements,
            min_elements=min_elements,
            max_structures=max_structures,
            allow_resonant=allow_resonant,
            allow_lossy=allow_lossy,
            skeleton_s2p=s2p_spec,
            seed=seed,
        )
        if not templates:
            return {"error": "No candidate topologies generated for the given element budget"}
    except (
        topology_lib.TopologyError,
        circuit_ir.CircuitIRError,
        linsolve.LinsolveError,
        ValueError,
    ) as exc:
        return {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}

    rng = np.random.default_rng(seed)
    candidates: list[dict] = []
    pruned_records: list[dict] = []
    structure_failures: list[dict] = []
    pruned_by_rule: dict[str, int] = {}
    samples_filtered_total = 0
    total_evals = 0

    for tpl in templates:
        try:
            cand, n_ev, prune_info, n_filt = _explore_single_structure(
                tpl,
                freqs_hz,
                global_band,
                passband,
                notch_freqs,
                obj_items,
                con_items,
                source_z0=source_z0,
                load_z0=load_z0,
                n_samples=n_samples,
                refine_rounds=refine_rounds,
                tolerance_pct=tolerance_pct,
                require_dc_path=require_dc_path,
                snap_series=snap_series,
                has_s2p=s2p_spec is not None,
                rng=rng,
            )
            total_evals += n_ev
            samples_filtered_total += n_filt
            if prune_info is not None:
                pruned_records.append(prune_info)
                for rname in prune_info.get("rules") or [prune_info["rule"]]:
                    pruned_by_rule[rname] = pruned_by_rule.get(rname, 0) + 1
            elif cand is not None:
                candidates.append(cand)
        except Exception as exc:  # noqa: BLE001 — 单结构失败不拖垮整轮，但必须留痕
            structure_failures.append({
                "structure_id": tpl.get("structure_id"),
                "error": f"{type(exc).__name__}: {exc}",
            })
            continue

    if len(structure_failures) > len(candidates) and not candidates:
        # 全部结构都失败时不能再只回一句概括性错误：把前几条原始原因带回去。
        return {
            "error": f"全部 {len(templates)} 个结构的评估都失败（前 3 条原因："
                     + "；".join(f["error"] for f in structure_failures[:3]) + "）",
            "structure_failures": structure_failures[:50],
        }

    candidates.sort(key=_explore_rank_key)
    for idx, cand in enumerate(candidates, start=1):
        cand["rank"] = idx

    # Build envelope_by_n_elements across every element count present in templates
    present_ns = sorted({tpl["n_elements"] for tpl in templates})
    envelope_by_n_elements: dict[str, dict] = {}
    for n in present_ns:
        group = [c for c in candidates if c["n_elements"] == n]
        n_pruned_here = sum(1 for p in pruned_records if p["n_elements"] == n)
        if not group:
            envelope_by_n_elements[str(n)] = {
                "structures_tried": 0,
                "structures_pruned": n_pruned_here,
                "any_feasible": False,
                "best_objective": None,
                "best_max_violation": None,
                "best_structure_id": None,
                "best_metrics": [],
            }
            continue
        best_n = group[0]  # Already sorted by _explore_rank_key
        envelope_by_n_elements[str(n)] = {
            "structures_tried": len(group),
            "structures_pruned": n_pruned_here,
            "any_feasible": any(c["feasible"] for c in group),
            "best_objective": best_n["objective"],
            "best_max_violation": best_n["max_violation"],
            "best_structure_id": best_n["structure_id"],
            "best_metrics": best_n["metrics"],
        }

    if candidates:
        best = candidates[0]
        if best["feasible"]:
            verdict = "reachable"
            verdict_note = (
                f"Mode-2 边界探索在 {min_elements}–{max_elements} 元件预算内找到 "
                f"{sum(1 for c in candidates if c['feasible'])} 个可行结构"
                f"（最优：{best['structure_id']}，{best['n_elements']} 元件）。请进入 ADS 建图仿真确认。"
            )
        elif (
            best["max_violation"] is not None
            and best["max_violation"] <= design_search._MARGINAL_VIOLATION_THRESHOLD
        ):
            verdict = "marginal"
            verdict_note = (
                f"未找到严格可行结构，但 {best['structure_id']} 已非常接近目标"
                f"（最大归一化违约 {best['max_violation']:.3f} <= {design_search._MARGINAL_VIOLATION_THRESHOLD}）。"
                "可增大采样数/元件数上限或微调约束。"
            )
        else:
            verdict = "unreachable_within_budget"
            verdict_note = (
                f"在 {min_elements}–{max_elements} 元件预算及 {len(templates)} 个探索结构内未满足约束"
                f"（最优最大归一化违约：{best['max_violation']}）。"
                "建议提高 max_elements / max_structures，或检查物理可行性边界。"
            )
    else:
        verdict = "unreachable_within_budget"
        verdict_note = (
            f"生成的 {len(templates)} 个结构全部被物理不变量剪枝（如直流直通或信号通路约束），"
            "未能找到满足条件的结构。"
        )

    pruning_summary = {
        "pruned_count": len(pruned_records),
        "by_rule": pruned_by_rule,
        "pruning_reasons": [
            {
                "structure_id": p["structure_id"],
                "rule": p["rule"],
                "message": p["message"],
            }
            for p in pruned_records[:10]
        ],
        "samples_filtered_by_invariants": samples_filtered_total,
    }

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    explore_id = _new_explore_id()

    # ADS 批量复核（迭代 4）：与 run_design_search 同一条通道；失败不拖垮整轮。
    ads_verify_summary = None
    if ads_verify_top_k > 0 and candidates:
        try:
            ads_verify_summary = design_search._ads_verify_top_candidates(
                candidates, freqs_hz, obj_items, con_items, global_band,
                ads_verify_top_k, timeout_s=ads_verify_timeout_s)
        except Exception as exc:  # noqa: BLE001 — 复核失败如实记录，不影响解析结果
            ads_verify_summary = {"requested": ads_verify_top_k,
                                  "error": f"{type(exc).__name__}: {exc}"}
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    ads_all_agreed = bool(
        ads_verify_summary and ads_verify_summary.get("requested")
        and ads_verify_summary.get("succeeded") == ads_verify_summary.get("requested")
        and ads_verify_summary.get("agreed") == ads_verify_summary.get("requested"))

    frozen_spec = {
        "mode": "explore",
        "band": global_band,
        "passband_inferred": passband,
        "notch_freqs_inferred_hz": notch_freqs,
        "objectives": [
            {k: v for k, v in it.items() if not k.startswith("_")} for it in obj_items
        ],
        "constraints": [
            {k: v for k, v in it.items() if not k.startswith("_")} for it in con_items
        ],
        "min_elements": min_elements,
        "max_elements": max_elements,
        "max_structures": max_structures,
        "n_samples": n_samples,
        "refine_rounds": refine_rounds,
        "tolerance_pct": tolerance_pct,
        "allow_lossy": allow_lossy,
        "allow_resonant": allow_resonant,
        "require_dc_path": require_dc_path,
        "source_z0": source_z0,
        "load_z0": load_z0,
        "snap_series": snap_series,
        "seed": seed,
        "top_k": top_k,
        "ads_verify_top_k": ads_verify_top_k,
    }

    record = {
        "schema": _EXPLORE_SCHEMA,
        "schema_version": _EXPLORE_SCHEMA_VERSION,
        "search_id": explore_id,
        "mode": "explore",
        "created_at": _utc_now(),
        "analytic_prescreen_only": True,
        "ads_verified": ads_all_agreed,
        "note": design_search.ANALYTIC_PRESCREEN_NOTE,
        "spec": frozen_spec,
        "verdict": verdict,
        "verdict_note": verdict_note,
        "ads_verify": ads_verify_summary,
        "envelope_by_n_elements": envelope_by_n_elements,
        "structures_generated": len(templates),
        "structures_evaluated": len(candidates),
        "structures_pruned": len(pruned_records),
        "structures_failed": len(structure_failures),
        "structure_failures": structure_failures[:50],
        "pruning_summary": pruning_summary,
        "total_evals": total_evals,
        "elapsed_ms": elapsed_ms,
        "candidates": candidates,
    }
    design_search._save_search_record(record)

    return {
        "ok": True,
        "search_id": explore_id,
        "mode": "explore",
        "analytic_prescreen_only": True,
        "ads_verified": ads_all_agreed,
        "note": design_search.ANALYTIC_PRESCREEN_NOTE,
        "verdict": verdict,
        "verdict_note": verdict_note,
        "ads_verify": ads_verify_summary,
        "envelope_by_n_elements": envelope_by_n_elements,
        "top_candidates": [_compact_explore_candidate(c) for c in candidates[:top_k]],
        "structures_generated": len(templates),
        "structures_evaluated": len(candidates),
        "structures_pruned": len(pruned_records),
        "structures_failed": len(structure_failures),
        "structure_failures": structure_failures[:20],
        "pruning_summary": pruning_summary,
        "total_evals": total_evals,
        "elapsed_ms": elapsed_ms,
    }


# ---------------------------------------------------------------------------
# 6. Learned Topology Promotion (data_root()/learned_topologies/<id>.json)
# ---------------------------------------------------------------------------

def learned_topologies_dir(root: str | None = None, create: bool = False) -> str:
    """Return writable learned topologies directory inside ``data_root()``."""
    base = root if root is not None else paths.data_root(create=create)
    target = os.path.join(base, "learned_topologies")
    if create:
        os.makedirs(target, exist_ok=True)
    return target


def _sanitize_topology_id(raw_id: str) -> str:
    cleaned = _SAFE_ID_RE.sub("_", str(raw_id or "").strip())
    # Split on dots, ensure each segment starts with a letter
    parts = [p for p in cleaned.split(".") if p]
    fixed = []
    for p in parts:
        p = p.strip("_")
        if not p:
            continue
        if not p[0].isalpha():
            p = "t_" + p
        fixed.append(p)
    if not fixed:
        fixed = ["learned", "topo_" + uuid.uuid4().hex[:8]]
    out = ".".join(fixed)
    if len(out) > 64:
        out = out[:64].rstrip(".")
    return out


def _sanitize_tag(raw: str) -> str | None:
    s = _SAFE_TAG_RE.sub("-", str(raw or "").strip().lower()).strip("-_")
    s = re.sub(r"[-_]{2,}", "-", s)
    if not s or not topology_lib._TAG_RE.match(s):
        return None
    return s


def _classify_asymptotic_paths(ir: dict) -> tuple[str, str, bool]:
    """Compute ``(dc_path, hf_path, is_lossless)`` strictly matching ``topology_lib``."""
    norm = circuit_ir.normalize_ir(ir)
    ports = norm["ports"]
    elements = norm["elements"]
    n_ports = len(ports)

    # Identify real resistive elements (excluding 1 mOhm through wires)
    real_resistors = [
        el for el in elements
        if el["kind"] == "R" and float(el["params"]["R"]) > 0.05
    ]
    is_lossless = len(real_resistors) == 0

    if n_ports == 1:
        # Single-port entries cannot use "through" per topology_lib._validate_behavior
        p1 = ports[0]["node"]
        dc_short = _can_reach_via_kinds(elements, p1, circuit_ir.GROUND, {"L", "TLIN", "R"})
        hf_short = _can_reach_via_kinds(elements, p1, circuit_ir.GROUND, {"C", "R"})
        return (
            "shunt_short" if dc_short else "blocked",
            "shunt_short" if hf_short else "blocked",
            is_lossless,
        )

    p1, p2 = ports[0]["node"], ports[1]["node"]

    def graph_path(short_kinds: set[str]) -> str:
        # Zero-impedance edges (for lossless analysis)
        if _can_reach_via_kinds(elements, p1, circuit_ir.GROUND, short_kinds):
            return "shunt_short"
        if _can_reach_via_kinds(elements, p1, p2, short_kinds, allow_ground=False):
            return "through"
        return "blocked"

    if is_lossless:
        # At DC: L, TLIN, through-R are shorts; C is open
        dc_p = graph_path({"L", "TLIN", "R"})
        # At HF: C, through-R are shorts; L is open
        hf_p = graph_path({"C", "R"})
        return dc_p, hf_p, True

    # Lossy network: verify with linsolve at extreme DC/HF frequencies
    try:
        res = linsolve.solve(norm, [1.0, 1e14], on_singular="nan")
        S = res["S"]

        def classify_s(s_mat) -> str:
            s21 = abs(complex(s_mat[1, 0]))
            s11 = complex(s_mat[0, 0])
            if math.isfinite(s21) and s21 > 0.05:
                return "through"
            if math.isfinite(s11.real) and s11.real < 0.0:
                return "shunt_short"
            return "blocked"

        return classify_s(S[0]), classify_s(S[1]), False
    except Exception:  # noqa: BLE001
        dc_p = graph_path({"L", "TLIN", "R"})
        hf_p = graph_path({"C", "R"})
        return dc_p, hf_p, False


def _can_reach_via_kinds(
    elements: list[dict],
    start: str,
    target: str,
    kinds: set[str],
    *,
    allow_ground: bool = True,
) -> bool:
    adj: dict[str, set[str]] = {}
    for el in elements:
        if el["kind"] not in kinds:
            continue
        a, b = el["nodes"][0], el["nodes"][1]
        if not allow_ground and (a == circuit_ir.GROUND or b == circuit_ir.GROUND):
            continue
        adj.setdefault(a, set()).add(b)
        adj.setdefault(b, set()).add(a)
    if start == target:
        return True
    seen = {start}
    q = deque([start])
    while q:
        u = q.popleft()
        for v in adj.get(u, ()):
            if v == target:
                return True
            if v not in seen:
                seen.add(v)
                q.append(v)
    return False


def _parameterize_raw_ir(raw_ir: dict) -> tuple[dict, dict[str, dict]]:
    """Convert a concrete SI circuit IR into a ``topology_lib`` parameterized circuit + variables."""
    norm = circuit_ir.normalize_ir(raw_ir)
    elements_out = []
    variables: dict[str, dict] = {}

    for el in norm["elements"]:
        kind = el["kind"]
        if kind not in topology_lib.SUPPORTED_KINDS:
            raise ValueError(
                f"Element {el['id']} has kind {kind!r}, which is not supported in topology_lib "
                f"(supported: {topology_lib.SUPPORTED_KINDS})"
            )
        eid = el["id"]
        nodes = list(el["nodes"])
        params = dict(el["params"])
        is_shunt = circuit_ir.GROUND in nodes

        # Preserve 1 mOhm through wire as constant
        if kind == "R" and float(params["R"]) <= 0.01 and not is_shunt:
            elements_out.append({
                "id": eid, "kind": "R", "role": topology_lib.THROUGH_ROLE,
                "nodes": nodes, "params": {"R": "1 mOhm"},
            })
            continue

        if kind == "L":
            l_si = float(params["L"])
            val_nh = l_si * 1e9
            unit, val = ("nH", val_nh) if 1e-3 <= val_nh <= 1e6 else ("uH", l_si * 1e6)
            vname = eid
            variables[vname] = {
                "unit": unit,
                "min": round(max(val / 50.0, 1e-6), 6),
                "max": round(val * 50.0, 6),
                "default": round(val, 6),
                "log": True,
                "snap": "E12",
                "role": "shunt_reactance" if is_shunt else "series_reactance",
            }
            p_out: dict = {"L": {"var": vname}}
            if float(params.get("R", 0.0)) > 0:
                p_out["R"] = float(params["R"])
            elements_out.append({
                "id": eid, "kind": "L", "role": "shunt" if is_shunt else "series",
                "nodes": nodes, "params": p_out,
            })
        elif kind == "C":
            c_si = float(params["C"])
            val_pf = c_si * 1e12
            unit, val = ("pF", val_pf) if 1e-3 <= val_pf <= 1e6 else ("nF", c_si * 1e9)
            vname = eid
            variables[vname] = {
                "unit": unit,
                "min": round(max(val / 50.0, 1e-6), 6),
                "max": round(val * 50.0, 6),
                "default": round(val, 6),
                "log": True,
                "snap": "E12",
                "role": "shunt_reactance" if is_shunt else "series_reactance",
            }
            p_out = {"C": {"var": vname}}
            if float(params.get("R", 0.0)) > 0:
                p_out["R"] = float(params["R"])
            elements_out.append({
                "id": eid, "kind": "C", "role": "shunt" if is_shunt else "series",
                "nodes": nodes, "params": p_out,
            })
        elif kind == "R":
            r_val = float(params["R"])
            vname = eid
            variables[vname] = {
                "unit": "Ohm",
                "min": round(max(r_val / 50.0, 1e-3), 6),
                "max": round(r_val * 50.0, 6),
                "default": round(r_val, 6),
                "log": True,
                "snap": "E12",
                "role": "shunt_resistor" if is_shunt else "series_resistor",
            }
            elements_out.append({
                "id": eid, "kind": "R", "role": "shunt" if is_shunt else "series",
                "nodes": nodes, "params": {"R": {"var": vname}},
            })
        else:
            elements_out.append({
                "id": eid, "kind": kind, "nodes": nodes, "params": params,
            })

    circuit_tpl = {
        "schema": circuit_ir.SCHEMA,
        "schema_version": circuit_ir.SCHEMA_VERSION,
        "ports": [
            {"num": int(p["num"]), "node": str(p["node"]), "z0": float(p["z0"])}
            for p in norm["ports"]
        ],
        "elements": elements_out,
    }
    return circuit_tpl, variables


def _build_guards_for_circuit(circuit_tpl: dict) -> list[dict]:
    guards = []
    shunt_ids = []
    srf_ids = []
    for el in circuit_tpl["elements"]:
        if el.get("role") == topology_lib.THROUGH_ROLE:
            continue
        if el["kind"] in ("L", "C"):
            srf_ids.append(el["id"])
        if circuit_ir.GROUND in el["nodes"]:
            shunt_ids.append(el["id"])
    if shunt_ids:
        guards.append({
            "rule": "shunt_high_impedance_in_band",
            "elements": shunt_ids,
            "unless": "filter_intended",
        })
    if srf_ids:
        guards.append({
            "rule": "self_resonance_above_band",
            "elements": srf_ids,
        })
    return guards


def save_learned_topology_handler(args: dict | None = None) -> dict:
    """Promote a Mode-2/Mode-1 search candidate or explicit IR into ``learned_topologies/``.

    Saves strictly validated ``ads-agent-topology`` 0.1 JSON atomically into
    ``paths.data_root(create=True)/learned_topologies/<id>.json`` with
    ``status: "draft"`` and tag ``"learned"``. Never writes into ``app_root()``.
    """
    args = dict(args or {})
    search_id = args.get("search_id")
    raw_circuit = args.get("circuit")

    if not search_id and not raw_circuit:
        return {"error": "Provide either 'search_id' (+ optional 'rank') or explicit 'circuit' + 'id' + 'name'"}

    try:
        source_note = ""
        inferred_class = "section"
        default_name = ""
        default_summary = ""
        default_id = ""
        extra_tags: list[str] = []

        if search_id:
            rank = int(args.get("rank", 1))
            cand = design_search.get_search_candidate(str(search_id).strip(), rank=rank)
            if cand is None:
                return {"error": f"Search candidate not found for search_id={search_id!r}, rank={rank}"}
            inferred_class = cand.get("class") if cand.get("class") in topology_lib.CLASSES else "filter"
            base_sid = cand.get("structure_id") or cand.get("topology_id") or f"rank_{rank}"
            default_id = f"learned.{base_sid}"
            default_name = str(cand.get("name") or cand.get("description") or base_sid)[:80]
            default_summary = (
                f"从搜索 {search_id}（第 {rank} 名）沉淀的学习拓扑：{default_name}。"
                f"解析预筛状态：feasible={cand.get('feasible')}，待 ADS 仿真验证。"
            )[:300]
            source_note = (
                f"Mode-2/Mode-1 探索沉淀（search_id={search_id}, rank={rank}，"
                f"仅解析预筛，待 ADS 仿真签核）"
            )
            if cand.get("ir_template") and cand.get("variables"):
                # Ensure no unsupported kinds (e.g. S2P) before proceeding
                for el in cand["ir_template"]["elements"]:
                    if el["kind"] not in topology_lib.SUPPORTED_KINDS:
                        return {
                            "error": (
                                f"Candidate contains element kind {el['kind']!r} not supported "
                                f"by topology_lib (supported: {topology_lib.SUPPORTED_KINDS})"
                            )
                        }
                circuit_tpl = copy.deepcopy(cand["ir_template"])
                variables = copy.deepcopy(cand["variables"])
                concrete_ir = cand["ir"]
            else:
                concrete_ir = cand["ir"]
                circuit_tpl, variables = _parameterize_raw_ir(concrete_ir)
            for blk in cand.get("blocks") or []:
                t = _sanitize_tag(blk)
                if t:
                    extra_tags.append(t)
        else:
            if not args.get("id") or not args.get("name"):
                return {"error": "Explicit 'circuit' promotion requires 'id' and 'name'"}
            concrete_ir = circuit_ir.normalize_ir(raw_circuit)
            circuit_tpl, variables = _parameterize_raw_ir(concrete_ir)
            inferred_class = "filter" if len(variables) >= 3 else "section"
            source_note = "用户/Agent 显式沉淀的自定义拓扑（仅解析预筛，待 ADS 仿真签核）"

        # Clean element keys to strict topology_lib schema
        clean_elements = []
        for el in circuit_tpl["elements"]:
            clean_el = {
                "id": el["id"],
                "kind": el["kind"],
                "nodes": list(el["nodes"]),
                "params": copy.deepcopy(el["params"]),
            }
            if el.get("role") and topology_lib._LABEL_RE.match(str(el["role"])):
                clean_el["role"] = str(el["role"])
            clean_elements.append(clean_el)
        circuit_tpl = {
            "schema": circuit_ir.SCHEMA,
            "schema_version": circuit_ir.SCHEMA_VERSION,
            "ports": [
                {"num": int(p["num"]), "node": str(p["node"]), "z0": float(p.get("z0", 50.0))}
                for p in circuit_tpl["ports"]
            ],
            "elements": clean_elements,
        }

        # Clean variables keys to strict topology_lib schema
        clean_vars: dict[str, dict] = {}
        allowed_var_keys = ("unit", "min", "max", "log", "default", "snap", "role")
        for vname, vspec in variables.items():
            clean_v = {k: vspec[k] for k in allowed_var_keys if k in vspec and vspec[k] is not None}
            lo = float(clean_v["min"])
            hi = float(clean_v["max"])
            dv = float(clean_v["default"])
            if lo <= 0:
                lo = 1e-6
            if dv <= 0:
                dv = max(lo, 1e-6)
            if hi < lo:
                hi = lo * 10.0
            if not (lo <= dv <= hi):
                lo = min(lo, dv * 0.5)
                hi = max(hi, dv * 2.0)
            lo_r = round(lo, 6) if lo >= 1e-5 else lo
            hi_r = round(hi, 6) if hi >= 1e-5 else hi
            dv_r = round(dv, 6) if dv >= 1e-5 else dv
            if lo_r > dv_r:
                lo_r = dv_r
            if hi_r < dv_r:
                hi_r = dv_r
            clean_v["min"] = lo_r
            clean_v["max"] = hi_r
            clean_v["default"] = dv_r
            clean_vars[vname] = clean_v

        entry_id = _sanitize_topology_id(args.get("id") or default_id)
        t_class = str(args.get("class") or args.get("topology_class") or inferred_class).strip()
        if t_class not in topology_lib.CLASSES:
            return {"error": f"Invalid topology class {t_class!r}; allowed: {topology_lib.CLASSES}"}

        name = str(args.get("name") or default_name or entry_id).strip()[:80]
        summary = str(args.get("summary") or default_summary or f"学习沉淀拓扑：{name}").strip()[:300]

        dc_path, hf_path, is_lossless = _classify_asymptotic_paths(concrete_ir)
        n_ports = len(circuit_tpl["ports"])
        n_el = sum(1 for el in circuit_tpl["elements"] if el.get("role") != topology_lib.THROUGH_ROLE)

        checks = []
        if n_ports == 2 and is_lossless:
            checks = [
                {"type": "dc_path", "value": dc_path},
                {"type": "hf_path", "value": hf_path},
            ]

        tags: list[str] = []
        for candidate_tag in (
            list(args.get("tags") or [])
            + ["learned", "lumped", "lossless" if is_lossless else "lossy", f"{n_el}-element", t_class]
            + extra_tags
        ):
            st = _sanitize_tag(candidate_tag)
            if st and st not in tags:
                tags.append(st)
        if "learned" not in tags:
            tags.append("learned")

        ads_build = _build_ads_build(circuit_tpl, clean_vars)
        guards = _build_guards_for_circuit(circuit_tpl)
        notes = (
            f"自动计算端点特性：dc_path={dc_path}，hf_path={hf_path}，"
            f"元件数={n_el}（{'无耗' if is_lossless else '含电阻损耗'}）。"
            f"来源：{source_note}。"
        )

        entry = {
            "schema": topology_lib.SCHEMA,
            "schema_version": topology_lib.SCHEMA_VERSION,
            "id": entry_id,
            "class": t_class,
            "name": name,
            "summary": summary,
            "ports": n_ports,
            "tags": tags,
            "circuit": circuit_tpl,
            "variables": clean_vars,
            "seeds": [],
            "behavior": {
                "dc_path": dc_path,
                "hf_path": hf_path,
                "checks": checks,
                "notes": notes,
            },
            "guards": guards,
            "ads_build": ads_build,
            "sources": [source_note],
            "status": "draft",
        }

        fname = f"{entry_id}.json"
        # Strict validation via topology_lib BEFORE touching disk
        topology_lib._validate_entry(copy.deepcopy(entry), fname)
        topology_lib.instantiate(entry)

        target_dir = learned_topologies_dir(create=True)
        # Safety assertion: NEVER write into app_root/backend/topologies
        app_topologies = os.path.normcase(os.path.normpath(topology_lib.LIBRARY_DIR))
        if os.path.normcase(os.path.normpath(target_dir)) == app_topologies:
            return {"error": "Refusing to write learned topology into read-only app_root/backend/topologies"}

        target_path = os.path.join(target_dir, fname)
        # 入库保护（2026-12-01，默认不覆盖）：同 id 二次入库必须显式
        # overwrite=True 才允许替换，防止探索作业重复运行时静默冲掉既有沉淀；
        # 已验证（verified）的条目是经 ADS 仿真确认过的结论，状态只能升级
        # 不能降级 —— 即使显式 overwrite=True 也拒绝（换 id 重新沉淀）。
        if os.path.exists(target_path):
            existing_status = None
            try:
                with open(target_path, encoding="utf-8") as fh:
                    existing_status = (json.load(fh) or {}).get("status")
            except (OSError, ValueError):
                existing_status = None  # 既有文件损坏/不可读：按普通已存在处理
            if existing_status == "verified":
                return {"error": (
                    f"Learned topology {entry_id!r} is verified on disk; "
                    "refusing to overwrite it with a draft (status can only be "
                    "upgraded, never downgraded). Save under a different id.")}
            if not bool(args.get("overwrite", False)):
                return {"error": (
                    f"Learned topology {entry_id!r} already exists at {target_path}; "
                    "pass a different id, or set overwrite=true explicitly to replace it.")}

        with _IO_LOCK:
            design_search._atomic_write_json(target_path, entry)

        return {
            "ok": True,
            "id": entry_id,
            "path": target_path,
            "status": "draft",
            "class": t_class,
            "n_elements": topology_lib.element_count(entry),
            "n_series": topology_lib.series_count(entry),
            "behavior": {
                "dc_path": dc_path,
                "hf_path": hf_path,
            },
            "tags": tags,
            "analytic_prescreen_only": True,
            "ads_verified": False,
            "note": design_search.ANALYTIC_PRESCREEN_NOTE,
            "topology": entry,
        }
    except (
        topology_lib.TopologyError,
        circuit_ir.CircuitIRError,
        linsolve.LinsolveError,
        ValueError,
    ) as exc:
        return {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}
