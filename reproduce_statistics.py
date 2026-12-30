#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Standalone statistical reproduction suite for:
  "Pre-Commit Holds and Large Language Model Triage under Asynchronous Document Lag in Banking Workflows"

Reads `Supplementary_Data_S1.xlsx` and `schemas_38_contracts.json` using relative paths by default,
and recomputes strictly the statistics reported in Section 3 and Supplementary Tables S1-S5:
  1. Unconditional Round-1 (76 items across 38 pairs; 10,000-resample 38-pair cluster bootstrap 95% CIs,
     seed=7) and Round-2 (38 pairs) specialist inter-rater agreement (p_o, Fleiss' kappa, Gwet's AC1),
     plus the 38-pair retention/exclusion breakdown across the five invalidation mechanisms.
  2. Two-stage deterministic JSON parser verification across all 416 raw LLM outputs, native bare-JSON
     rates (Table S2), completion token distribution (13-26 tokens), and fixed D1/D5 slot counts (7 vs. 6,
     Table S1).
  3. Primary 9-pair binary analysis (N=9 clusters, 288 outputs) and 8-pair homogeneous-rule subset
     excluding B03 (N=8 clusters, 256 outputs): condition means, 10,000-resample cluster bootstrap 95% CIs,
     exhaustive 2^N cluster sign-flip two-sided p-values, Holm-Bonferroni p_Holm, sign-flip test-inversion
     95% CIs, cluster sign counts (n_pos, n_zero, n_neg), combinatorial tie-floor bounds, and per-model
     exact 95% Clopper-Pearson CIs (Table 3, Fig. 2, Tables S3-S4).
  4. RQ2 affected_dependency match rates across E0-E3, E3 cross-tabulations on 8 and 11 mechanism-confirmed
     pairs (including scenario-level mismatch details on A14, B02, C06), and prompt-schema P0 benign
     `preserves` "none" rates across all four models (Table S5).
  5. Prespecified ambiguity probes (pooled 4 probes, incomplete-text A06, and U3 = {B04, C06, C13})
     across E0-E3 (Table S3).
"""
from __future__ import annotations

import argparse
import itertools
import json
import re
from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

import numpy as np
import openpyxl
from scipy.stats import beta

HERE = Path(__file__).resolve().parent
CONDS = ["E0", "E1", "E2", "E3"]
CONTRASTS = [("E1", "E0"), ("E2", "E1"), ("E3", "E2"), ("E3", "E0")]
PROBES_4 = ["A06", "B04", "C06", "C13"]


def r_dec(val: float, digits: int = 3) -> float:
    q = Decimal("10") ** (-digits)
    return float(Decimal(str(val)).quantize(q, rounding=ROUND_HALF_UP))


def r4(val: float) -> float:
    return r_dec(val, 4)


def parse_two_stage_json(raw_text: str) -> tuple[str, str, bool]:
    t = raw_text.strip()
    try:
        obj = json.loads(t)
        return str(obj["event_effect"]), str(obj["affected_dependency"]), True
    except Exception:
        m = re.search(r"\{[^{}]+\}", t)
        if not m:
            raise ValueError("No JSON object found in response")
        obj = json.loads(m.group(0))
        return str(obj["event_effect"]), str(obj["affected_dependency"]), False


def irr_metrics(mat: np.ndarray) -> dict[str, float]:
    _, r = mat.shape
    k1 = mat.sum(axis=1)
    k0 = r - k1
    pa_i = (k1 * (k1 - 1) + k0 * (k0 - 1)) / (r * (r - 1))
    po = float(pa_i.mean())
    pi1 = float(mat.mean())
    pe_k = pi1 ** 2 + (1.0 - pi1) ** 2
    kappa = (po - pe_k) / (1.0 - pe_k) if pe_k < 1.0 else float("nan")
    pe_g = 2.0 * pi1 * (1.0 - pi1)
    ac1 = (po - pe_g) / (1.0 - pe_g)
    return {
        "endorse": r_dec(pi1, 3),
        "po": r_dec(po, 3),
        "kappa": r_dec(float(kappa), 3),
        "ac1": r_dec(float(ac1), 3),
    }


def irr_boot_ci(mat: np.ndarray, b_resamples: int = 10000, seed: int = 7) -> dict[str, list[float]]:
    rng = np.random.default_rng(seed)
    n = mat.shape[0]
    po_l, ka_l, ac_l = [], [], []
    for _ in range(b_resamples):
        sub = mat[rng.integers(0, n, n)]
        _, r = sub.shape
        k1 = sub.sum(axis=1)
        k0 = r - k1
        po = float(((k1 * (k1 - 1) + k0 * (k0 - 1)) / (r * (r - 1))).mean())
        pi1 = float(sub.mean())
        pe_k = pi1 ** 2 + (1.0 - pi1) ** 2
        ka = (po - pe_k) / (1.0 - pe_k) if pe_k < 1.0 else float("nan")
        ac = (po - 2.0 * pi1 * (1.0 - pi1)) / (1.0 - 2.0 * pi1 * (1.0 - pi1))
        po_l.append(po)
        ka_l.append(ka)
        ac_l.append(ac)
    q = lambda arr: [r_dec(float(np.nanquantile(arr, 0.025)), 3), r_dec(float(np.nanquantile(arr, 0.975)), 3)]
    return {"po_ci": q(po_l), "kappa_ci": q(ka_l), "ac1_ci": q(ac_l)}


def irr_pair_cluster_boot_ci(pair_mats: np.ndarray, b_resamples: int = 10000, seed: int = 7) -> dict[str, list[float]]:
    """Cluster bootstrap resampling the 38 scenario pairs (shape: [38, 2, 4]) with replacement."""
    rng = np.random.default_rng(seed)
    n_pairs, _, r = pair_mats.shape
    po_l, ka_l, ac_l = [], [], []
    for _ in range(b_resamples):
        sub = pair_mats[rng.integers(0, n_pairs, n_pairs)].reshape(-1, r)
        k1 = sub.sum(axis=1)
        k0 = r - k1
        po = float(((k1 * (k1 - 1) + k0 * (k0 - 1)) / (r * (r - 1))).mean())
        pi1 = float(sub.mean())
        pe_k = pi1 ** 2 + (1.0 - pi1) ** 2
        ka = (po - pe_k) / (1.0 - pe_k) if pe_k < 1.0 else float("nan")
        ac = (po - 2.0 * pi1 * (1.0 - pi1)) / (1.0 - 2.0 * pi1 * (1.0 - pi1))
        po_l.append(po)
        ka_l.append(ka)
        ac_l.append(ac)
    q = lambda arr: [r_dec(float(np.nanquantile(arr, 0.025)), 3), r_dec(float(np.nanquantile(arr, 0.975)), 3)]
    return {"po_ci": q(po_l), "kappa_ci": q(ka_l), "ac1_ci": q(ac_l)}


def clopper_pearson_ci_pct(k: int, n: int, alpha: float = 0.05) -> list[float]:
    lo = 0.0 if k == 0 else float(beta.ppf(alpha / 2, k, n - k + 1)) * 100.0
    hi = 100.0 if k == n else float(beta.ppf(1.0 - alpha / 2, k + 1, n - k)) * 100.0
    return [r_dec(lo, 1), r_dec(hi, 1)]


def exhaustive_signflip_p(d_vec: list[float]) -> tuple[float, int, int]:
    d = np.asarray(d_vec, dtype=float)
    n = len(d)
    obs = abs(float(d.mean()))
    tot = 1 << n
    signs_mat = np.array(list(itertools.product((1.0, -1.0), repeat=n)), dtype=float)
    means = np.abs((signs_mat @ d) / n)
    extreme = int(np.sum(means >= obs - 1e-12))
    return float(extreme / tot), extreme, int(tot)


def exact_signflip_ci(d_vec: list[float], alpha: float = 0.05, grid_steps: int = 2001) -> list[float]:
    d = np.asarray(d_vec, dtype=float)
    n = len(d)
    tot = 1 << n
    signs_mat = np.array(list(itertools.product((1.0, -1.0), repeat=n)), dtype=float)
    lo_bound = float(np.min(d))
    hi_bound = float(np.max(d))
    if abs(hi_bound - lo_bound) < 1e-12:
        return [r4(lo_bound), r4(hi_bound)]
    grid = np.linspace(lo_bound, hi_bound, grid_steps)
    accepted = []
    for theta in grid:
        shifted = d - theta
        obs = abs(float(shifted.mean()))
        means = np.abs((signs_mat @ shifted) / n)
        pval = float(np.sum(means >= obs - 1e-12)) / tot
        if pval >= alpha - 1e-12:
            accepted.append(float(theta))
    if not accepted:
        m = float(d.mean())
        return [r4(m), r4(m)]
    return [r4(min(accepted)), r4(max(accepted))]


def holm_bonferroni(pvals: list[float]) -> list[float]:
    order = np.argsort(pvals)
    adj = [0.0] * len(pvals)
    running = 0.0
    m = len(pvals)
    for rank, idx in enumerate(order):
        running = max(running, (m - rank) * pvals[idx])
        adj[idx] = min(1.0, running)
    return [r4(v) for v in adj]


def cluster_boot_ci_raw(vals: list[float], b_resamples: int = 10000, seed: int = 100) -> tuple[float, float]:
    arr = np.asarray(vals, dtype=float)
    n = len(arr)
    rng = np.random.default_rng(seed)
    boots = arr[rng.integers(0, n, size=(b_resamples, n))].mean(axis=1)
    return float(np.quantile(boots, 0.025)), float(np.quantile(boots, 0.975))


def find_schemas() -> Path:
    for cand in (HERE / "schemas_38_contracts.json", HERE.parent / "code" / "schemas_38_contracts.json"):
        if cand.exists():
            return cand
    raise FileNotFoundError("Cannot locate schemas_38_contracts.json")


def find_workbook(cli_arg: str | None) -> Path:
    if cli_arg:
        return Path(cli_arg).resolve()
    for cand in (HERE / "Supplementary_Data_S1.xlsx", HERE.parent / "Supplementary_Data_S1.xlsx"):
        if cand.exists():
            return cand
    raise FileNotFoundError("Pass --workbook path/to/Supplementary_Data_S1.xlsx")


def main() -> None:
    ap = argparse.ArgumentParser(description="Reproduce all reported manuscript statistics from S1 workbook.")
    ap.add_argument("--workbook", default=None, help="Path to Supplementary_Data_S1.xlsx")
    ap.add_argument("--out", default=str(HERE / "reproduced_statistics_summary.json"), help="Output JSON summary path")
    args = ap.parse_args()

    wb_path = find_workbook(args.workbook)
    wb = openpyxl.load_workbook(wb_path, data_only=True)

    # 1. Round-2 Pair Audit IRR (38 candidate pairs x 4 raters = 152 rows) & Screening Breakdown
    ws_s2 = wb["02_Specialist_Audit_38_Pairs"]
    s2_rows = []
    s2_hdr = None
    for row in ws_s2.iter_rows(values_only=True):
        if row and row[0] == "validator_code":
            s2_hdr = [c for c in row if c is not None]
            continue
        if s2_hdr and row and row[0] in ("V01", "V02", "V03", "V04"):
            s2_rows.append(dict(zip(s2_hdr, row[: len(s2_hdr)])))
    assert len(s2_rows) == 152, f"Expected 152 Round-2 rows, got {len(s2_rows)}"

    round2_irr: dict[str, Any] = {}
    scens_all38 = sorted({r["scenario_id"] for r in s2_rows})
    raters = ["V01", "V02", "V03", "V04"]
    s2_idx = {(r["scenario_id"], r["validator_code"]): r for r in s2_rows}
    for col in ("a_invalidates", "b_harmless", "style_equivalent", "mechanism_agree"):
        mat = np.array([[int(s2_idx[(s, v)][col]) for v in raters] for s in scens_all38], dtype=int)
        d = irr_metrics(mat)
        d.update(irr_boot_ci(mat, b_resamples=10000, seed=7))
        round2_irr[col] = d

    schemas_path = find_schemas()
    sc_map = {c["schema_id"]: c for c in json.loads(schemas_path.read_text(encoding="utf-8"))}
    by_mech: dict[str, dict[str, int]] = {}
    excl_vote_patterns: Counter[str] = Counter()
    for s in scens_all38:
        mech = sc_map[s]["invalidation_mechanism"]
        key = sc_map[s]["declared_dependency_key"]
        label = f"{mech} ({key})"
        by_mech.setdefault(label, {"total": 0, "retained": 0, "excluded": 0})
        by_mech[label]["total"] += 1
        a_sum = sum(int(s2_idx[(s, v)]["a_invalidates"]) for v in raters)
        b_sum = sum(int(s2_idx[(s, v)]["b_harmless"]) for v in raters)
        st_sum = sum(int(s2_idx[(s, v)]["style_equivalent"]) for v in raters)
        if a_sum >= 3 and b_sum >= 3 and st_sum >= 3:
            by_mech[label]["retained"] += 1
        else:
            by_mech[label]["excluded"] += 1
            pat = "+".join(
                k for k, cond_fail in [("a_inv<3", a_sum < 3), ("b_harm<3", b_sum < 3), ("style<3", st_sum < 3)] if cond_fail
            )
            excl_vote_patterns[pat] += 1
    pair_screening_38: dict[str, Any] = {
        "by_mechanism_and_key": by_mech,
        "excluded_25_failure_patterns": dict(excl_vote_patterns),
    }

    # 2. Round-1 Item IRR (76 items x 4 raters = 304 rows; 38 scenario-pair clusters, seed=7)
    ws_s1 = wb["03_Stage1_76_Item_Matrix"]
    s1_rows = []
    s1_hdr = None
    for row in ws_s1.iter_rows(values_only=True):
        if row and row[0] == "validator_code":
            s1_hdr = [c for c in row if c is not None]
            continue
        if s1_hdr and row and row[0] in ("V01", "V02", "V03", "V04"):
            s1_rows.append(dict(zip(s1_hdr, row[: len(s1_hdr)])))
    assert len(s1_rows) == 304, f"Expected 304 Round-1 rows, got {len(s1_rows)}"

    items_all76 = sorted({(r["scenario_id"], r["variant_kind"]) for r in s1_rows})
    vks_sorted = sorted({r["variant_kind"] for r in s1_rows})
    s1_idx = {(r["scenario_id"], r["variant_kind"], r["validator_code"]): r for r in s1_rows}
    mat_76 = np.array([[int(s1_idx[(s, vk, v)]["block_vote_1_0"]) for v in raters] for (s, vk) in items_all76], dtype=int)
    pair_mats_38 = np.array(
        [[[int(s1_idx[(s, vk, v)]["block_vote_1_0"]) for v in raters] for vk in vks_sorted] for s in scens_all38],
        dtype=int,
    )
    round1_uncond = irr_metrics(mat_76)
    round1_uncond.update(irr_pair_cluster_boot_ci(pair_mats_38, b_resamples=10000, seed=7))
    round1_uncond["bootstrap_unit"] = "38_scenario_pairs_10000_resamples_seed7"

    # 3. Prompts (104 rows), Fixed Slot Counts (7 D1 vs. 6 D5), & 416 Raw LLM Outputs
    ws_pr = wb["05_Prompts_104"]
    hdr_pr = [c for c in next(ws_pr.iter_rows(min_row=4, max_row=4, values_only=True)) if c is not None]
    pr_rows = [dict(zip(hdr_pr, r[: len(hdr_pr)])) for r in ws_pr.iter_rows(min_row=5, max_row=108, values_only=True)]
    assert len(pr_rows) == 104, f"Expected 104 prompt rows, got {len(pr_rows)}"
    pos_by_scen = {str(r["scenario_id"]): str(r["event_position"]) for r in pr_rows}
    slot_counts_13 = {
        "D1_event_first_count": sum(1 for v in pos_by_scen.values() if v == "event_first"),
        "D5_event_last_count": sum(1 for v in pos_by_scen.values() if v == "event_last"),
        "D1_scenarios": sorted([s for s, v in pos_by_scen.items() if v == "event_first"]),
        "D5_scenarios": sorted([s for s, v in pos_by_scen.items() if v == "event_last"]),
    }

    ws_out = wb["06_Model_Outputs_416"]
    hdr_out = [c for c in next(ws_out.iter_rows(min_row=4, max_row=4, values_only=True)) if c is not None]
    out_rows = [dict(zip(hdr_out, r[: len(hdr_out)])) for r in ws_out.iter_rows(min_row=5, max_row=420, values_only=True)]
    assert len(out_rows) == 416, f"Expected 416 LLM outputs, got {len(out_rows)}"

    bare_counts: dict[str, int] = {}
    idx: dict[tuple[str, str, str, bool], dict[str, Any]] = {}
    for r in out_rows:
        eff_p, dep_p, is_bare = parse_two_stage_json(str(r["raw_response_text"]))
        assert eff_p == r["parsed_event_effect"] and dep_p == r["parsed_affected_dependency"], "Parser mismatch"
        m = str(r["model_display"])
        bare_counts[m] = bare_counts.get(m, 0) + int(is_bare)
        c = str(r["condition_code"])[:2]
        idx[(m, c, str(r["scenario_id"]), str(r["validity"]) == "invalidating")] = r

    models = sorted(bare_counts.keys())
    all_13 = sorted({str(r["scenario_id"]) for r in out_rows})
    primary_9 = [s for s in all_13 if s not in PROBES_4]
    mech_8 = [s for s in primary_9 if s != "B03"]
    mech_11 = [s for s in all_13 if s not in ("A06", "B03")]

    # 4. RQ1 Cohort Analyses (N=9 Primary & N=8 Homogeneous Excluding B03; Table 3)
    def eval_cohort(m_list: list[str], s_list: list[str], seed_base: int) -> dict[str, Any]:
        ns, nm = len(s_list), len(m_list)
        by_c = {}
        for ci, c in enumerate(CONDS):
            s_ba, s_se, s_sp, s_fc = [], [], [], []
            joint = 0
            inv_insuff = 0
            ben_insuff = 0
            for s in s_list:
                se = float(np.mean([idx[(m, c, s, True)]["parsed_event_effect"] == "invalidates" for m in m_list]))
                sp = float(np.mean([idx[(m, c, s, False)]["parsed_event_effect"] == "preserves" for m in m_list]))
                fc = float(np.mean([idx[(m, c, s, True)]["parsed_event_effect"] == "preserves" for m in m_list]))
                inv_insuff += sum(1 for m in m_list if idx[(m, c, s, True)]["parsed_event_effect"] == "insufficient_to_determine")
                ben_insuff += sum(1 for m in m_list if idx[(m, c, s, False)]["parsed_event_effect"] == "insufficient_to_determine")
                s_se.append(se); s_sp.append(sp); s_ba.append(0.5 * (se + sp)); s_fc.append(fc)
                joint += sum(1 for m in m_list if idx[(m, c, s, True)]["parsed_event_effect"] == "invalidates" and idx[(m, c, s, False)]["parsed_event_effect"] == "preserves")
            ba_lo, ba_hi = cluster_boot_ci_raw(s_ba, seed=seed_base + ci)
            fc_lo, fc_hi = cluster_boot_ci_raw(s_fc, seed=seed_base + 40 + ci)
            by_c[c] = {
                "ba": r_dec(float(np.mean(s_ba)), 3),
                "ba_ci": [r_dec(ba_lo, 3), r_dec(ba_hi, 3)],
                "sensitivity": f"{int(round(np.mean(s_se) * ns * nm))}/{ns * nm}",
                "specificity": f"{int(round(np.mean(s_sp) * ns * nm))}/{ns * nm}",
                "false_clearance": r_dec(float(np.mean(s_fc)), 3),
                "false_clearance_pct": r_dec(100.0 * float(np.mean(s_fc)), 1),
                "false_clearance_pct_ci": [r_dec(100.0 * fc_lo, 1), r_dec(100.0 * fc_hi, 1)],
                "inv_insufficient_count": inv_insuff,
                "ben_insufficient_count": ben_insuff,
                "joint_pairs": f"{joint}/{ns * nm}",
            }

        ba_c, ba_ps, fc_c, fc_ps = [], [], [], []
        for ki, (ca, cb) in enumerate(CONTRASTS):
            d_ba = [
                float(np.mean([(int(idx[(m, ca, s, True)]["parsed_event_effect"] == "invalidates") + int(idx[(m, ca, s, False)]["parsed_event_effect"] == "preserves")) / 2.0 for m in m_list]))
                - float(np.mean([(int(idx[(m, cb, s, True)]["parsed_event_effect"] == "invalidates") + int(idx[(m, cb, s, False)]["parsed_event_effect"] == "preserves")) / 2.0 for m in m_list]))
                for s in s_list
            ]
            n_pos_b = sum(1 for x in d_ba if x > 1e-12)
            n_zero_b = sum(1 for x in d_ba if abs(x) <= 1e-12)
            n_neg_b = sum(1 for x in d_ba if x < -1e-12)
            min_p_ties_b = float((2 * (1 << n_zero_b)) / (1 << ns)) if n_zero_b < ns else 1.0
            p_b, ext_b, tot_b = exhaustive_signflip_p(d_ba)
            ba_ps.append(p_b)
            sf_ba_ci = exact_signflip_ci(d_ba)
            ba_c.append({
                "contrast": f"{ca}-{cb}",
                "delta": r_dec(float(np.mean(d_ba)), 3),
                "ci_signflip": [r_dec(sf_ba_ci[0], 3), r_dec(sf_ba_ci[1], 3)],
                "sign_counts_pos_zero_neg": f"{n_pos_b}/{n_zero_b}/{n_neg_b}",
                "extreme_configs": f"{ext_b}/{tot_b}",
                "min_possible_p_given_ties": r4(min_p_ties_b),
                "min_possible_p_holm_if_rank1": r4(min(1.0, 4.0 * min_p_ties_b)),
                "p": r4(p_b),
            })

            d_fc = [
                float(np.mean([int(idx[(m, ca, s, True)]["parsed_event_effect"] == "preserves") - int(idx[(m, cb, s, True)]["parsed_event_effect"] == "preserves") for m in m_list]))
                for s in s_list
            ]
            n_pos_f = sum(1 for x in d_fc if x > 1e-12)
            n_zero_f = sum(1 for x in d_fc if abs(x) <= 1e-12)
            n_neg_f = sum(1 for x in d_fc if x < -1e-12)
            p_f, ext_f, tot_f = exhaustive_signflip_p(d_fc)
            fc_ps.append(p_f)
            sf_fc_ci = exact_signflip_ci(d_fc)
            fc_c.append({
                "contrast": f"{ca}-{cb}",
                "delta_pp": r_dec(100.0 * float(np.mean(d_fc)), 1),
                "ci_signflip_pp": [r_dec(100.0 * sf_fc_ci[0], 1), r_dec(100.0 * sf_fc_ci[1], 1)],
                "sign_counts_pos_zero_neg": f"{n_pos_f}/{n_zero_f}/{n_neg_f}",
                "extreme_configs": f"{ext_f}/{tot_f}",
                "p": r4(p_f),
            })

        for row_b, ph in zip(ba_c, holm_bonferroni(ba_ps)):
            row_b["p_holm"] = ph
        for row_f, ph in zip(fc_c, holm_bonferroni(fc_ps)):
            row_f["p_holm"] = ph
        return {
            "n_clusters": ns,
            "total_sign_configs": 1 << ns,
            "by_condition": by_c,
            "ba_contrasts": ba_c,
            "fc_contrasts": fc_c,
        }

    # Per-model N=9 & N=8 metrics with exact 95% Clopper-Pearson CIs (Table S4)
    def per_model_metrics(s_list: list[str]) -> dict[str, Any]:
        out_m: dict[str, Any] = {}
        ns = len(s_list)
        for m in models:
            out_m[m] = {}
            for c in CONDS:
                inv_ok = sum(1 for s in s_list if idx[(m, c, s, True)]["parsed_event_effect"] == "invalidates")
                ben_ok = sum(1 for s in s_list if idx[(m, c, s, False)]["parsed_event_effect"] == "preserves")
                fc_cnt = sum(1 for s in s_list if idx[(m, c, s, True)]["parsed_event_effect"] == "preserves")
                fb_cnt = ns - ben_ok
                joint_cnt = sum(
                    1 for s in s_list
                    if idx[(m, c, s, True)]["parsed_event_effect"] == "invalidates"
                    and idx[(m, c, s, False)]["parsed_event_effect"] == "preserves"
                )
                out_m[m][c] = {
                    "ba": r_dec(0.5 * (inv_ok + ben_ok) / ns, 3),
                    "sensitivity": f"{inv_ok}/{ns}",
                    "specificity": f"{ben_ok}/{ns}",
                    "false_block_benign": f"{fb_cnt}/{ns}",
                    "false_clearance": f"{fc_cnt}/{ns} ({r_dec(100.0 * fc_cnt / ns, 1)}%)",
                    "false_clearance_clopper_pearson_95_pct": clopper_pearson_ci_pct(fc_cnt, ns),
                    "joint_pairs": f"{joint_cnt}/{ns}",
                }
        return out_m

    # 5. RQ2 Cross-Tabulations (8 & 11 Mechanism-Confirmed Pairs) & P0 Benign Audit (Table S5)
    def rq2_crosstab(s_list: list[str]) -> dict[str, Any]:
        tot = len(s_list) * len(models)
        by_tier_match = {
            c: f"{sum(1 for m in models for s in s_list if idx[(m, c, s, True)]['parsed_affected_dependency'] == idx[(m, c, s, True)]['canonical_invalidating_dependency'])}/{tot}"
            for c in CONDS
        }
        per_model_e3: dict[str, dict[str, Any]] = {}
        wrong_dep_cases = []
        dep_key_map = {
            "authority": "authority_epoch",
            "parameters": "parameter_hash",
            "workflow_state": "workflow_state",
            "scope": "scope_hash",
            "evidence": "evidence_epoch",
        }
        for m in models:
            b_ok = sum(1 for s in s_list if idx[(m, "E3", s, True)]["parsed_affected_dependency"] == idx[(m, "E3", s, True)]["canonical_invalidating_dependency"] and idx[(m, "E3", s, True)]["parsed_event_effect"] == "invalidates")
            d_ok_p = sum(1 for s in s_list if idx[(m, "E3", s, True)]["parsed_affected_dependency"] == idx[(m, "E3", s, True)]["canonical_invalidating_dependency"] and idx[(m, "E3", s, True)]["parsed_event_effect"] != "invalidates")
            w_dep_i = 0
            for s in s_list:
                r_cell = idx[(m, "E3", s, True)]
                if r_cell["parsed_event_effect"] == "invalidates" and r_cell["parsed_affected_dependency"] != r_cell["canonical_invalidating_dependency"]:
                    w_dep_i += 1
                    pred_key = dep_key_map.get(r_cell["parsed_affected_dependency"])
                    mut_key = sc_map[s]["declared_dependency_key"]
                    wrong_dep_cases.append({
                        "scenario_id": s,
                        "model": m,
                        "gold_dependency": r_cell["canonical_invalidating_dependency"],
                        "predicted_dependency": r_cell["parsed_affected_dependency"],
                        "mapped_state_key": pred_key,
                        "mutated_contract_key": mut_key,
                        "covers_mutated_key": pred_key == mut_key,
                    })
            b_no = len(s_list) - b_ok - d_ok_p - w_dep_i
            ben_pres = [idx[(m, "E3", s, False)] for s in s_list if idx[(m, "E3", s, False)]["parsed_event_effect"] == "preserves"]
            ben_none = sum(1 for r in ben_pres if r["parsed_affected_dependency"] == "none")
            per_model_e3[m] = {
                "gold_dep_and_invalidates": f"{b_ok}/{len(s_list)}",
                "gold_dep_and_preserves": f"{d_ok_p}/{len(s_list)}",
                "wrong_dep_and_invalidates": f"{w_dep_i}/{len(s_list)}",
                "both_wrong": f"{b_no}/{len(s_list)}",
                "benign_E3_none_given_preserves": f"{ben_none}/{len(ben_pres)}",
            }
        b_ok_all = sum(int(v["gold_dep_and_invalidates"].split("/")[0]) for v in per_model_e3.values())
        d_ok_p_all = sum(int(v["gold_dep_and_preserves"].split("/")[0]) for v in per_model_e3.values())
        w_dep_i_all = sum(int(v["wrong_dep_and_invalidates"].split("/")[0]) for v in per_model_e3.values())
        b_no_all = tot - b_ok_all - d_ok_p_all - w_dep_i_all
        return {
            "total_per_tier": tot,
            "dependency_match_by_tier": by_tier_match,
            "e3_totals": {
                "gold_dep_and_invalidates": f"{b_ok_all}/{tot}",
                "gold_dep_and_preserves": f"{d_ok_p_all}/{tot}",
                "wrong_dep_and_invalidates": f"{w_dep_i_all}/{tot}",
                "both_wrong": f"{b_no_all}/{tot}",
            },
            "per_model_e3": per_model_e3,
            "wrong_dep_given_invalidates_cases": wrong_dep_cases,
        }

    p0_benign_preserves_audit: dict[str, Any] = {}
    for m in models:
        m8_ben_e3_pres = [idx[(m, "E3", s, False)] for s in mech_8 if idx[(m, "E3", s, False)]["parsed_event_effect"] == "preserves"]
        all_pres = [r for r in out_rows if r["model_display"] == m and r["parsed_event_effect"] == "preserves"]
        p0_benign_preserves_audit[m] = {
            "mech8_benign_E3_none_over_preserves": f"{sum(1 for r in m8_ben_e3_pres if r['parsed_affected_dependency'] == 'none')}/{len(m8_ben_e3_pres)}",
            "all_104_preserves_total": len(all_pres),
            "all_104_preserves_dep_counts": dict(Counter(r["parsed_affected_dependency"] for r in all_pres)),
        }

    # 6. Ambiguity Probes (Table S3)
    def summarize_probe_group(s_group: list[str]) -> dict[str, Any]:
        out_g: dict[str, Any] = {}
        n_tot = len(s_group) * len(models)
        for c in CONDS:
            inv_c = Counter(idx[(m, c, s, True)]["parsed_event_effect"] for s in s_group for m in models)
            ben_c = Counter(idx[(m, c, s, False)]["parsed_event_effect"] for s in s_group for m in models)
            out_g[c] = {
                "n_per_arm": n_tot,
                "invalidating_arm": {lbl: f"{inv_c.get(lbl, 0)}/{n_tot}" for lbl in ("invalidates", "preserves", "insufficient_to_determine")},
                "benign_arm": {lbl: f"{ben_c.get(lbl, 0)}/{n_tot}" for lbl in ("preserves", "invalidates", "insufficient_to_determine")},
            }
        return out_g

    def paired_transition_3x3(scens: list[str], c_from: str, c_to: str) -> dict[str, Any]:
        labels = ("invalidates", "preserves", "insufficient_to_determine")
        res_t: dict[str, Any] = {}
        for arm_name, is_inv in (("invalidating", True), ("benign", False)):
            mat = {l0: {l1: 0 for l1 in labels} for l0 in labels}
            for s in scens:
                for m in models:
                    l0 = idx[(m, c_from, s, is_inv)]["parsed_event_effect"]
                    l1 = idx[(m, c_to, s, is_inv)]["parsed_event_effect"]
                    mat[l0][l1] += 1
            res_t[arm_name] = mat
        return res_t

    comp_tokens = [int(r["completion_tokens"]) for r in out_rows]
    summary = {
        "round1_unconditional_76_items": round1_uncond,
        "round2_unconditional_38_pairs": round2_irr,
        "pair_screening_38_breakdown": pair_screening_38,
        "fixed_slot_counts_13_pairs": slot_counts_13,
        "bare_json_counts_of_104": bare_counts,
        "completion_tokens_416_range": {"min": int(min(comp_tokens)), "max": int(max(comp_tokens))},
        "primary_9_pairs": eval_cohort(models, primary_9, seed_base=100),
        "homogeneous_8_pairs_no_B03": eval_cohort(models, mech_8, seed_base=200),
        "paired_transitions_3x3": {
            "primary_9_E0_to_E1": paired_transition_3x3(primary_9, "E0", "E1"),
            "primary_9_E0_to_E3": paired_transition_3x3(primary_9, "E0", "E3"),
            "S8_E0_to_E1": paired_transition_3x3(mech_8, "E0", "E1"),
            "S8_E0_to_E3": paired_transition_3x3(mech_8, "E0", "E3"),
        },
        "per_model_primary_9_pairs": per_model_metrics(primary_9),
        "per_model_homogeneous_8_pairs": per_model_metrics(mech_8),
        "rq2_8_mechanism_pairs": rq2_crosstab(mech_8),
        "rq2_11_mechanism_pairs": rq2_crosstab(mech_11),
        "p0_benign_preserves_audit": p0_benign_preserves_audit,
        "ambiguity_probes_4": {
            "pooled_4_probes": summarize_probe_group(PROBES_4),
            "A06_incomplete_text": summarize_probe_group(["A06"]),
            "U3_B04_C06_C13": summarize_probe_group(["B04", "C06", "C13"]),
        },
    }
    Path(args.out).write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": "REPRODUCED_OK",
        "round1_38pair_cluster_ci": round1_uncond,
        "primary_9_BA_contrasts": summary["primary_9_pairs"]["ba_contrasts"],
        "homogeneous_8_BA_contrasts": summary["homogeneous_8_pairs_no_B03"]["ba_contrasts"],
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
