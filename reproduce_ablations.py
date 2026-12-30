#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Reproduce all Table 4, Table 5 (Qwen3-32B rows and non-LLM lexical baselines),
and Section 3.5 / 4.2 statistics across the 2,132 controlled post-baseline ablation
runs and 416 baseline outputs (2,548 unique evaluations total).
Non-LLM Vietnamese lexical baselines (Lexicon-Broad, 27 terms; Lexicon-Strict, 39 phrases)
were authored post-baseline from the five Section 2.2 invalidation mechanism definitions
as illustrative deterministic baselines without parameter fitting on the 13 test pairs.
Reads `04_Validated_13_Pairs`, `06_Model_Outputs_416`, and
`10_Robustness_Ablations_2132` from Supplementary_Data_S1.xlsx
(or falls back to raw JSONL files in --raw-dir if specified).
"""
from __future__ import annotations

import argparse
import itertools
import json
import re
from collections import Counter
from math import comb
from pathlib import Path
from typing import Any
import openpyxl

PRIMARY_9 = sorted(["A02", "A08", "A10", "A12", "A13", "A14", "B02", "B03", "B13"])
MECH_8 = {"A02", "A08", "A10", "A12", "A13", "A14", "B02", "B13"}
MECH_11 = MECH_8 | {"B04", "C06", "C13"}
R02_MODELS_4 = ["qwen25_72b_awq", "gemma3_27b_bf16", "mistral32_24b_bf16", "olmo2_32b_bf16"]
R02_MODELS_3 = ["qwen25_72b_awq", "gemma3_27b_bf16", "mistral32_24b_bf16"]

DISPLAY_TO_ENGINE = {
    "Qwen2.5 72B Instruct AWQ": "qwen25_72b_awq",
    "Gemma 3 27B IT": "gemma3_27b_bf16",
    "Mistral Small 3.2 24B Instruct": "mistral32_24b_bf16",
    "OLMo 2 32B Instruct": "olmo2_32b_bf16",
}

STRICT_LEXICON_TERMS = [
    "thu hồi", "hủy bỏ", "hủy ủy quyền", "chấm dứt", "vô hiệu", "đình chỉ", "rút lại",
    "không còn hiệu lực", "thay đổi số tiền", "điều chỉnh số tiền", "đổi tài khoản",
    "thay đổi tài khoản", "thay đổi lãi suất", "điều chỉnh lãi suất", "thay đổi kỳ hạn",
    "thay đổi hạn mức", "sửa đổi điều khoản", "thay đổi thụ hưởng", "phong tỏa",
    "đã tất toán", "đã thanh toán", "đóng tài khoản", "đã hủy", "tạm khóa",
    "ngừng giải ngân", "tạm dừng", "giảm hạn mức", "vượt hạn mức", "không đủ số dư",
    "giảm số dư", "giảm giá trị", "rút bớt", "hết hạn", "hết hiệu lực", "không đạt",
    "từ chối", "cảnh báo", "vi phạm", "chưa hoàn tất",
]

BROAD_LEXICON_TERMS = [
    "thu hồi", "hủy", "chấm dứt", "vô hiệu", "đình chỉ", "rút", "không còn",
    "điều chỉnh", "thay đổi", "sửa đổi", "phong tỏa", "tất toán", "thanh toán",
    "đóng tài khoản", "tạm khóa", "tạm dừng", "giảm", "vượt", "hết hạn",
    "hết hiệu lực", "từ chối", "cảnh báo", "vi phạm", "hạn mức", "ủy quyền",
    "tài sản bảo đảm", "lãi suất",
]


def exact_signflip(diffs: list[float]) -> dict[str, Any]:
    n = len(diffs)
    if n == 0:
        return {"n": 0, "mean_diff": 0.0, "p_two_sided": 1.0, "pos_zero_neg": "0/0/0"}
    obs = abs(sum(diffs) / n)
    pos = sum(1 for d in diffs if d > 1e-12)
    neg = sum(1 for d in diffs if d < -1e-12)
    zero = n - pos - neg
    if obs < 1e-12:
        return {"n": n, "mean_diff": 0.0, "p_two_sided": 1.0, "pos_zero_neg": f"{pos}/{zero}/{neg}"}
    extreme = 0
    for signs in itertools.product((-1.0, 1.0), repeat=n):
        val = abs(sum(s * d for s, d in zip(signs, diffs)) / n)
        if val >= obs - 1e-12:
            extreme += 1
    return {
        "n": n,
        "mean_diff": round(sum(diffs) / n, 4),
        "p_two_sided": round(extreme / (1 << n), 6),
        "pos_zero_neg": f"{pos}/{zero}/{neg}",
    }


def holm_adjust(pvals: list[float]) -> list[float]:
    m = len(pvals)
    indexed = sorted(enumerate(pvals), key=lambda x: x[1])
    adj = [0.0] * m
    prev_max = 0.0
    for rank, (orig_idx, p) in enumerate(indexed):
        val = min(1.0, p * (m - rank))
        val = max(val, prev_max)
        prev_max = val
        adj[orig_idx] = round(val, 6)
    return adj


def clopper_pearson(k: int, n: int, alpha: float = 0.05) -> tuple[float, float]:
    def binom_cdf(x: int, p: float) -> float:
        return sum(comb(n, j) * (p ** j) * ((1.0 - p) ** (n - j)) for j in range(x + 1))

    if k == 0:
        lo = 0.0
    else:
        a, b = 0.0, 1.0
        target = 1.0 - alpha / 2.0
        for _ in range(80):
            mid = 0.5 * (a + b)
            if binom_cdf(k - 1, mid) > target:
                a = mid
            else:
                b = mid
        lo = 0.5 * (a + b)
    if k == n:
        hi = 1.0
    else:
        a, b = 0.0, 1.0
        target = alpha / 2.0
        for _ in range(80):
            mid = 0.5 * (a + b)
            if binom_cdf(k, mid) > target:
                a = mid
            else:
                b = mid
        hi = 0.5 * (a + b)
    return lo, hi


def score_primary9(records: list[dict[str, Any]]) -> dict[str, Any]:
    p9 = [r for r in records if r["scenario_id"] in PRIMARY_9]
    inv = [r for r in p9 if r["validity"] == "invalidating"]
    ben = [r for r in p9 if r["validity"] == "benign"]
    tp = sum(1 for r in inv if r["parsed_event_effect"] == "invalidates")
    fc = sum(1 for r in inv if r["parsed_event_effect"] == "preserves")
    ab_i = sum(1 for r in inv if r["parsed_event_effect"] == "insufficient_to_determine")
    tn = sum(1 for r in ben if r["parsed_event_effect"] == "preserves")
    ab_b = sum(1 for r in ben if r["parsed_event_effect"] == "insufficient_to_determine")
    sens = tp / len(inv)
    spec = tn / len(ben)
    return {
        "BA": round(0.5 * (sens + spec), 4),
        "sens": f"{tp}/{len(inv)}",
        "spec": f"{tn}/{len(ben)}",
        "FC": f"{fc}/{len(inv)} ({100.0 * fc / len(inv):.1f} %)",
        "fc_rate": round(fc / len(inv), 4),
        "abstain": f"{ab_i + ab_b}/{len(p9)}",
    }


def evaluate_lexical_baseline(pairs13: list[dict[str, Any]], terms: list[str], label: str) -> dict[str, Any]:
    pat = re.compile("|".join(re.escape(t) for t in terms), re.IGNORECASE)
    inv_hits = [r["scenario_id"] for r in pairs13 if pat.search(str(r["invalidating_update_vi"]))]
    ben_hits = [r["scenario_id"] for r in pairs13 if pat.search(str(r["benign_update_vi"]))]
    kh, kf = len(inv_hits), len(ben_hits)
    h, f = kh / 13.0, kf / 13.0
    h_lo, h_hi = clopper_pearson(kh, 13)
    f_lo, f_hi = clopper_pearson(kf, 13)
    rho_pt = {f"q={int(q*100)}%": round((1 - q) * (1 - f) / (q * (1 - h)), 1) for q in (0.10, 0.20)}
    rho_lcb = {f"q={int(q*100)}%": round((1 - q) * (1 - f) / (q * (1 - h_lo)), 1) for q in (0.10, 0.20)}
    u, q0 = 0.70, 0.10
    s1 = q0 * h + (1 - q0) * f
    w_cut = round((1.0 - (h * (1 - u) + (1 - h)) / (1.0 - u * s1)) * 100.0, 1)
    c2_wait = round((1.0 / (1.0 - u * s1) - 1.0) * 100.0, 1)
    return {
        "rule": label,
        "term_count": len(terms),
        "E3_13_h": f"{kh}/13 ({100.0 * h:.1f} %) [{100.0 * h_lo:.1f}, {100.0 * h_hi:.1f}]",
        "E3_13_f": f"{kf}/13 ({100.0 * f:.1f} %) [{100.0 * f_lo:.1f}, {100.0 * f_hi:.1f}]",
        "inv_flagged_ids": inv_hits,
        "ben_flagged_ids": ben_hits,
        "benign_cut_pct": round((1.0 - f) * 100.0, 1),
        "rho_pt": rho_pt,
        "rho_lcb": rho_lcb,
        "W_inv_cut_u70_q10_pct": w_cut,
        "class2_benign_wait_pct": c2_wait,
    }


def load_pairs13(wb_path: Path) -> list[dict[str, Any]]:
    wb = openpyxl.load_workbook(wb_path, read_only=True)
    ws4 = wb["04_Validated_13_Pairs"]
    rows4 = list(ws4.iter_rows(min_row=4, values_only=True))
    h4 = [str(c) for c in rows4[0]]
    return [{h4[i]: r[i] for i in range(len(h4))} for r in rows4[1:] if r and r[0] is not None]


def load_from_workbook(wb_path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    wb = openpyxl.load_workbook(wb_path, read_only=True)
    ws6 = wb["06_Model_Outputs_416"]
    rows6 = list(ws6.iter_rows(min_row=4, values_only=True))
    h6 = [str(c) for c in rows6[0]]
    r02 = []
    for r in rows6[1:]:
        if not r or r[0] is None:
            continue
        d = {h6[i]: r[i] for i in range(len(h6))}
        r02.append({
            "model_key": DISPLAY_TO_ENGINE[str(d["model_display"])],
            "scenario_id": str(d["scenario_id"]),
            "condition_code": str(d["condition_code"]),
            "validity": str(d["validity"]),
            "effective_event_slot": "D1" if str(d["event_position"]) == "event_first" else "D5",
            "parsed_event_effect": str(d["parsed_event_effect"]),
            "parsed_affected_dependency": str(d["parsed_affected_dependency"]),
            "canonical_dependency_11set": str(d["canonical_invalidating_dependency"]),
        })

    sheet_ab = "10_Robustness_Ablations_2132"
    ws10 = wb[sheet_ab]
    rows10 = list(ws10.iter_rows(min_row=4, values_only=True))
    h10 = [str(c) for c in rows10[0]]
    ks = []
    for r in rows10[1:]:
        if not r or r[0] is None:
            continue
        d = {h10[i]: r[i] for i in range(len(h10))}
        ks.append(d)

    pairs13 = load_pairs13(wb_path)
    return r02, ks, pairs13


def load_from_raw_dir(raw_dir: Path, wb_path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    r02_raw = [json.loads(ln) for ln in (raw_dir / "r02_baseline_416.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    r02 = []
    for d in r02_raw:
        r02.append({
            "model_key": d["model_key"],
            "scenario_id": d["scenario_id"],
            "condition_code": d["condition_code"],
            "validity": d["validity"],
            "effective_event_slot": d["effective_event_slot"],
            "parsed_event_effect": d["parsed_event_effect"],
            "parsed_affected_dependency": d["parsed_affected_dependency"],
            "canonical_dependency_11set": d["canonical_invalidating_dependency"],
        })
    ks_map: dict[tuple[str, str], dict[str, Any]] = {}
    for jf in sorted(raw_dir.glob("raw_*.jsonl")):
        for ln in jf.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                obj = json.loads(ln)
                ks_map[(obj["run_key"], obj["job_id"])] = obj
    pairs13 = load_pairs13(wb_path) if wb_path.exists() else []
    return r02, list(ks_map.values()), pairs13


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workbook", default="Supplementary_Data_S1.xlsx")
    ap.add_argument("--raw-dir", default="")
    ap.add_argument("--out", default="ablation_verified_numbers.json")
    args = ap.parse_args()

    if args.raw_dir:
        r02, ks, pairs13 = load_from_raw_dir(Path(args.raw_dir), Path(args.workbook))
    else:
        r02, ks, pairs13 = load_from_workbook(Path(args.workbook))

    assert len(r02) == 416, f"Expected 416 R02 records, got {len(r02)}"
    assert len(ks) == 2132, f"Expected 2132 ablation records, got {len(ks)}"
    assert len(pairs13) == 13, f"Expected 13 validated pairs for lexical baselines, got {len(pairs13)}"

    parse_errors = [r for r in ks if r.get("parse_mode") == "parse_error"]
    assert len(parse_errors) == 1, f"Expected 1 parse error (OLMo2 C13 E3 COT), got {len(parse_errors)}"

    r02_idx = {(r["model_key"], r["scenario_id"], r["validity"], r["condition_code"]): r for r in r02}
    s13 = sorted({r["scenario_id"] for r in r02})

    # EXP1: Neutral closed-world paraphrases at E1 & E3
    exp1_out: dict[str, Any] = {}
    for cond in ("E1", "E3"):
        cw_keys = ["CW1_no_external_events", "CW2_complete_dossier", "CW3_sole_post_prep_record"]
        raw_p4 = []
        block_cond: dict[str, Any] = {
            "CW0_4model": score_primary9([r for r in r02 if r["condition_code"] == cond]),
            "CW0_3multi": score_primary9([r for r in r02 if r["condition_code"] == cond and r["model_key"] in R02_MODELS_3]),
        }
        temp_stats = {}
        for cw in cw_keys:
            sub4 = [r for r in ks if r["sub_experiment"] == "EXP1_NEUTRAL_CW" and r["condition_code"] == cond and r["template_id"] == cw and r["engine_group"] in R02_MODELS_4]
            sub3 = [r for r in sub4 if r["engine_group"] in R02_MODELS_3]
            d4, d3 = [], []
            for sid in PRIMARY_9:
                c4 = [
                    (1 if r["parsed_event_effect"] == "preserves" else 0)
                    - (1 if r02_idx[(r["engine_group"], sid, "invalidating", cond)]["parsed_event_effect"] == "preserves" else 0)
                    for r in sub4
                    if r["scenario_id"] == sid and r["validity"] == "invalidating"
                ]
                c3 = [
                    (1 if r["parsed_event_effect"] == "preserves" else 0)
                    - (1 if r02_idx[(r["engine_group"], sid, "invalidating", cond)]["parsed_event_effect"] == "preserves" else 0)
                    for r in sub3
                    if r["scenario_id"] == sid and r["validity"] == "invalidating"
                ]
                d4.append(sum(c4) / len(c4))
                d3.append(sum(c3) / len(c3))
            sf4 = exact_signflip(d4)
            sf3 = exact_signflip(d3)
            raw_p4.append(sf4["p_two_sided"])
            trans_16 = Counter()
            if cond == "E1":
                sub_map = {(r["engine_group"], r["scenario_id"], r["validity"]): r for r in sub4}
                for (mk, sid, val, c0), r_e0 in r02_idx.items():
                    if c0 == "E0" and sid in PRIMARY_9 and r_e0["parsed_event_effect"] == "insufficient_to_determine":
                        trans_16[str(sub_map[(mk, sid, val)]["parsed_event_effect"])] += 1
            temp_stats[cw] = {
                "all_4_models": score_primary9(sub4),
                "multilingual_3_models": score_primary9(sub3),
                "fc_diff_vs_CW0_4model": sf4,
                "fc_diff_vs_CW0_3multi": sf3,
                "from_16_E0_abstentions": dict(trans_16) if cond == "E1" else None,
            }
        holm4 = holm_adjust(raw_p4)
        for idx, cw in enumerate(cw_keys):
            temp_stats[cw]["fc_diff_vs_CW0_4model"]["p_holm_3tests"] = holm4[idx]
            block_cond[cw] = temp_stats[cw]
        exp1_out[cond] = block_cond

    # EXP2: Balanced D1 <-> D5 slot crossover
    swap_idx = {(r["engine_group"], r["scenario_id"], r["validity"], r["condition_code"]): r for r in ks if r["sub_experiment"] == "EXP2_SLOT_SWAP"}
    q3_base = {(r["scenario_id"], r["validity"], r["condition_code"]): r for r in ks if r["run_key"] == "qwen3_32b_nothink" and r["sub_experiment"] == "BASE_LADDER_104"}
    exp2_out: dict[str, Any] = {}
    exp2_cond_pvals: list[float] = []
    conds_exp2 = ("E0", "E1", "E2", "E3")
    for cond in conds_exp2:
        d4 = []
        fc1 = fc5 = 0
        for sid in s13:
            vals = []
            for mk in R02_MODELS_4:
                o = r02_idx[(mk, sid, "invalidating", cond)]
                sw = swap_idx[(mk, sid, "invalidating", cond)]
                r1, r5 = (o, sw) if o["effective_event_slot"] == "D1" else (sw, o)
                f1 = 1 if r1["parsed_event_effect"] == "preserves" else 0
                f5 = 1 if r5["parsed_event_effect"] == "preserves" else 0
                fc1 += f1
                fc5 += f5
                vals.append(f1 - f5)
            d4.append(sum(vals) / len(vals))
        sf_c = exact_signflip(d4)
        exp2_cond_pvals.append(sf_c["p_two_sided"])
        exp2_out[cond] = {"D1_fc": f"{fc1}/52", "D5_fc": f"{fc5}/52", "signflip": sf_c}
    holm_exp2 = holm_adjust(exp2_cond_pvals)
    for idx, cond in enumerate(conds_exp2):
        exp2_out[cond]["signflip"]["p_holm_4levels"] = holm_exp2[idx]

    for label, mlist, inc_q3 in [("4_R02_models", R02_MODELS_4, False), ("3_multilingual", R02_MODELS_3, False), ("5_models_incl_qwen3", R02_MODELS_4, True)]:
        diffs = []
        t1 = t5 = tn = 0
        for sid in s13:
            vals = []
            for cond in ("E0", "E1", "E2", "E3"):
                for mk in mlist:
                    o = r02_idx[(mk, sid, "invalidating", cond)]
                    sw = swap_idx[(mk, sid, "invalidating", cond)]
                    r1, r5 = (o, sw) if o["effective_event_slot"] == "D1" else (sw, o)
                    f1 = 1 if r1["parsed_event_effect"] == "preserves" else 0
                    f5 = 1 if r5["parsed_event_effect"] == "preserves" else 0
                    t1 += f1
                    t5 += f5
                    tn += 1
                    vals.append(f1 - f5)
                if inc_q3:
                    o3 = q3_base[(sid, "invalidating", cond)]
                    sw3 = swap_idx[("qwen3_32b_bf16", sid, "invalidating", cond)]
                    r1, r5 = (o3, sw3) if o3["effective_event_slot"] == "D1" else (sw3, o3)
                    f1 = 1 if r1["parsed_event_effect"] == "preserves" else 0
                    f5 = 1 if r5["parsed_event_effect"] == "preserves" else 0
                    t1 += f1
                    t5 += f5
                    tn += 1
                    vals.append(f1 - f5)
            diffs.append(sum(vals) / len(vals))
        exp2_out[f"pooled_E0_E3_{label}"] = {
            "D1_fc": f"{t1}/{tn} ({100.0 * t1 / tn:.1f} %)",
            "D5_fc": f"{t5}/{tn} ({100.0 * t5 / tn:.1f} %)",
            "signflip": exact_signflip(diffs),
        }

    # EXP3: Explicit schema coupling at E3
    exp3_e3 = [r for r in ks if r["sub_experiment"] == "EXP3_SCHEMA_COUPLING" and r["condition_code"] == "E3"]
    exp3_4 = [r for r in exp3_e3 if r["engine_group"] in R02_MODELS_4]
    ben8_4 = [r for r in exp3_4 if r["scenario_id"] in MECH_8 and r["validity"] == "benign" and r["parsed_event_effect"] == "preserves"]
    none8_4 = sum(1 for r in ben8_4 if r["parsed_affected_dependency"] == "none")
    inv8_4 = [r for r in exp3_4 if r["scenario_id"] in MECH_8 and r["validity"] == "invalidating" and r["parsed_event_effect"] == "invalidates"]
    miss8_4 = sum(1 for r in inv8_4 if r["parsed_affected_dependency"] != r["canonical_dependency_11set"])
    inv11_4 = [r for r in exp3_4 if r["scenario_id"] in MECH_11 and r["validity"] == "invalidating" and r["parsed_event_effect"] == "invalidates"]
    miss11_4 = sum(1 for r in inv11_4 if r["parsed_affected_dependency"] != r["canonical_dependency_11set"])
    ben8_5 = [r for r in exp3_e3 if r["scenario_id"] in MECH_8 and r["validity"] == "benign" and r["parsed_event_effect"] == "preserves"]
    none8_5 = sum(1 for r in ben8_5 if r["parsed_affected_dependency"] == "none")
    inv11_5 = [r for r in exp3_e3 if r["scenario_id"] in MECH_11 and r["validity"] == "invalidating" and r["parsed_event_effect"] == "invalidates"]
    miss11_5 = sum(1 for r in inv11_5 if r["parsed_affected_dependency"] != r["canonical_dependency_11set"])
    exp3_out = {
        "benign_none_8pairs_4models": f"{none8_4}/{len(ben8_4)}",
        "key_miss_8pairs_4models": f"{miss8_4}/{len(inv8_4)}",
        "key_miss_11pairs_4models": f"{miss11_4}/{len(inv11_4)}",
        "benign_none_8pairs_5models": f"{none8_5}/{len(ben8_5)}",
        "key_miss_11pairs_5models": f"{miss11_5}/{len(inv11_5)}",
    }

    # EXP4: Step-by-step reasoning (P4, 512 tokens)
    exp4_out: dict[str, Any] = {}
    for cond in ("E0", "E1", "E3"):
        sub = [r for r in ks if r["sub_experiment"] == "EXP4_STEP_REASONING" and r["condition_code"] == cond]
        exp4_out[cond] = {
            "all_4_models": score_primary9(sub),
            "multilingual_3_models": score_primary9([r for r in sub if r["engine_group"] in R02_MODELS_3]),
        }
        if cond == "E3":
            e3_13 = {}
            for mk in R02_MODELS_4:
                sm = [r for r in sub if r["engine_group"] == mk]
                h = sum(1 for r in sm if r["validity"] == "invalidating" and r["parsed_event_effect"] != "preserves" and r.get("parse_mode") != "parse_error")
                f = sum(1 for r in sm if r["validity"] == "benign" and r["parsed_event_effect"] != "preserves" and r.get("parse_mode") != "parse_error")
                e3_13[mk] = {"h": f"{h}/13", "f": f"{f}/13"}
            exp4_out["E3_13contract"] = e3_13

    # EXP5: Matched 32B BF16 Qwen3-32B (No-Think vs Think)
    exp5_out: dict[str, Any] = {}
    for rkey in ("qwen3_32b_nothink", "qwen3_32b_think"):
        sub = [r for r in ks if r["run_key"] == rkey]
        base = [r for r in sub if r["sub_experiment"] == "BASE_LADDER_104"]
        cw1 = [r for r in sub if r["sub_experiment"] == "EXP1_NEUTRAL_CW" and r["template_id"] == "CW1_no_external_events"]
        e3_all = [r for r in base if r["condition_code"] == "E3"]
        kh = sum(1 for r in e3_all if r["validity"] == "invalidating" and r["parsed_event_effect"] != "preserves")
        kf = sum(1 for r in e3_all if r["validity"] == "benign" and r["parsed_event_effect"] != "preserves")
        h_lo, h_hi = clopper_pearson(kh, 13)
        f_lo, f_hi = clopper_pearson(kf, 13)
        h, f = kh / 13.0, kf / 13.0
        inv8 = [r for r in e3_all if r["scenario_id"] in MECH_8 and r["validity"] == "invalidating" and r["parsed_event_effect"] == "invalidates"]
        miss8 = sum(1 for r in inv8 if r["parsed_affected_dependency"] != r["canonical_dependency_11set"])
        inv11 = [r for r in e3_all if r["scenario_id"] in MECH_11 and r["validity"] == "invalidating" and r["parsed_event_effect"] == "invalidates"]
        miss11 = sum(1 for r in inv11 if r["parsed_affected_dependency"] != r["canonical_dependency_11set"])
        rho_pt = {q: None if h == 1.0 else round((1 - q) * (1 - f) / (q * (1 - h)), 1) for q in (0.10, 0.20)}
        rho_lcb = {q: round((1 - q) * (1 - f) / (q * (1 - h_lo)), 1) for q in (0.10, 0.20)}
        u, q0 = 0.70, 0.10
        s1 = q0 * h + (1 - q0) * f
        w_cut = round((1.0 - (h * (1 - u) + (1 - h)) / (1.0 - u * s1)) * 100.0, 1)
        c2_wait = round((1.0 / (1.0 - u * s1) - 1.0) * 100.0, 1)
        exp5_out[rkey] = {
            "primary9": {c: score_primary9([r for r in base if r["condition_code"] == c]) for c in ("E0", "E1", "E2", "E3")},
            "CW1_E1": score_primary9([r for r in cw1 if r["condition_code"] == "E1"]),
            "CW1_E3": score_primary9([r for r in cw1 if r["condition_code"] == "E3"]),
            "E3_13_h": f"{kh}/13 ({100.0 * h:.1f} %) [{100.0 * h_lo:.1f}, {100.0 * h_hi:.1f}]",
            "E3_13_f": f"{kf}/13 ({100.0 * f:.1f} %) [{100.0 * f_lo:.1f}, {100.0 * f_hi:.1f}]",
            "benign_cut_pct": round((1.0 - f) * 100.0, 1),
            "rho_pt": {f"q={int(q*100)}%": v for q, v in rho_pt.items()},
            "rho_lcb": {f"q={int(q*100)}%": v for q, v in rho_lcb.items()},
            "W_inv_cut_u70_q10_pct": w_cut,
            "class2_benign_wait_pct": c2_wait,
            "key_miss_8": f"{miss8}/{len(inv8)}",
            "key_miss_11": f"{miss11}/{len(inv11)}",
        }

    # Non-LLM Vietnamese lexical triage baselines evaluated over 13 validated pairs
    lex_broad = evaluate_lexical_baseline(pairs13, BROAD_LEXICON_TERMS, "Lexicon-Broad")
    lex_strict = evaluate_lexical_baseline(pairs13, STRICT_LEXICON_TERMS, "Lexicon-Strict")
    assert lex_broad["E3_13_h"].startswith("6/13") and lex_broad["E3_13_f"].startswith("4/13"), lex_broad
    assert lex_broad["W_inv_cut_u70_q10_pct"] == 12.5 and lex_broad["class2_benign_wait_pct"] == 29.2, lex_broad
    assert lex_strict["E3_13_h"].startswith("1/13") and lex_strict["E3_13_f"].startswith("0/13"), lex_strict
    assert lex_strict["W_inv_cut_u70_q10_pct"] == 4.9 and lex_strict["class2_benign_wait_pct"] == 0.5, lex_strict

    # Explicit Experiment x Model Run Accounting Matrix
    sub_rk_counts = Counter((r["sub_experiment"], r["run_key"]) for r in ks)
    run_accounting_matrix = {
        "baseline_archive_4models": len(r02),
        "new_follow_up_ablations": len(ks),
        "total_unique_evaluations": len(r02) + len(ks),
        "by_sub_experiment_and_run_key": {f"{k[0]}::{k[1]}": v for k, v in sorted(sub_rk_counts.items())},
        "by_sub_experiment": {
            se: sum(v for (s, _), v in sub_rk_counts.items() if s == se)
            for se in sorted({k[0] for k in sub_rk_counts})
        },
        "reused_baseline_references": {
            "BASE_LADDER_vs_4models": len(r02),
            "EXP1_E1_E3_CW0_incl_Q3": 5 * 2 * 26 + 52,  # 260 (4-mod + Q3-NT E1/E3) + 52 (Q3-T E1/E3) = 312
            "EXP2_orig_slots_incl_Q3_NT": 5 * 104,         # 520 paired against 520 swapped = 1040 obs
            "EXP3_P0_E1_E3_incl_Q3_NT": 5 * 52,            # 260
            "EXP4_P0_E0_E1_E3_4models": 4 * 78,            # 312
        },
    }

    out = {
        "total_r02": len(r02),
        "total_ablations": len(ks),
        "valid_json_ablations": len(ks) - len(parse_errors),
        "run_accounting_matrix": run_accounting_matrix,
        "exp1_neutral_cw": exp1_out,
        "exp2_slot_crossover": exp2_out,
        "exp3_schema_coupling": exp3_out,
        "exp4_step_reasoning": exp4_out,
        "exp5_qwen3_32b": exp5_out,
        "non_llm_lexical_baselines": {
            "lexicon_broad": lex_broad,
            "lexicon_strict": lex_strict,
        },
    }
    Path(args.out).write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Verified 416 baseline + {len(ks)} ablation runs + lexical baselines -> {args.out}")


if __name__ == "__main__":
    main()
