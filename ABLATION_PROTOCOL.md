# Pre-Inference Frozen Robustness Ablation Protocol (Post-Baseline Follow-Up)

- **Protocol Identifier (frozen record string):** `banking-rag-ablation-r03`
- **Relabelling:** the protocol identifier and the names of the protocol and manifest files were relabelled for public release; the timestamps and SHA-256 digests are unchanged and refer to the original files.
- **Frozen At (UTC):** `2026-11-29T15:02:00Z`
- **Job Manifest (`ablation_manifest.jsonl`) SHA-256:** `337caad7eb745145a80a9e7db6f6e82c1f6037f16d70ed9957f824c2bab775f6` (`494` unique prompt jobs)
- **Baseline Output Archive (`r02_baseline_416.jsonl`) SHA-256:** `3616c12836ac3e1c2b0033b837eb99fc454a8c108c3a5315d480154ea5c8bc56` (`416` locked baseline outputs)

## 1. Transparent Experiment × Model Run Accounting (`416` Baseline + `2,132` New = `2,548` Unique Runs)

All 2,132 runs below were designed and executed as **post-baseline follow-up evaluations** (`10_Robustness_Ablations_2132`) and compared against the locked 416-run baseline archive (`06_Model_Outputs_416`):

| Experimental Arm | 4 Baseline Models (4 × N) | Qwen3-32B No-Think | Qwen3-32B Think | New Runs | Reused Baseline Ref. | Paired Obs. |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `BASE_LADDER_104` ($E_0$–$E_3$, 26 scen.) | `416` *(baseline archive)* | `104` | `104` | `208` | `416` (4-mod base) | `624` |
| `EXP1_NEUTRAL_CW` (`CW1–CW3`, $E_1, E_3$) | `624` (`156 × 4`) | `156` | `52` (`CW1` only) | `832` | `312` ($E_1/E_3$ base, incl. Q3) | `1,144` |
| `EXP2_SLOT_SWAP` ($D_1 \leftrightarrow D_5$, $E_0$–$E_3$) | `416` (`104 × 4`) | `104` | `0` | `520` | `520` (orig. slots, incl. Q3-NT) | `1,040` |
| `EXP3_SCHEMA_COUPLING` (`P1`, $E_1, E_3$) | `208` (`52 × 4`) | `52` | `0` | `260` | `260` ($E_1/E_3$ `P0`, incl. Q3-NT) | `520` |
| `EXP4_STEP_REASONING` (`P4`, $E_0, E_1, E_3$) | `312` (`78 × 4`) | `0` | `0` | `312` | `312` ($E_0/E_1/E_3$ 4-mod `P0`) | `624` |
| **Total Unique Evaluations** | **`416` base + `1,560` new** | **`416` new** | **`156` new** | **`2,132` new** | **`416` baseline** | **`2,548` total** |

### Experimental Configurations
1. **`EXP1_NEUTRAL_CW` (`156` jobs = `3` lexically neutral closed-world paraphrases `CW1`, `CW2`, `CW3` × `{E1, E3}` × `26` scenarios):**
   - Keeps `P0_baseline` system prompt identical to the baseline run and removes validity-affirming wording (*"giữ nguyên"*, *"còn hiệu lực"*, *"hợp lệ"*).
   - Executed on all four baseline configurations (`624` new runs) plus `Qwen3-32B` BF16 (`No-Think` all `156` jobs; `Think` `52` jobs on `CW1`), giving `832` new ablation runs total.
2. **`EXP2_SLOT_SWAP` (`104` jobs = $D_1 \leftrightarrow D_5$ swapped across `E0..E3` × `26` scenarios under `P0_baseline`):**
   - Executed on all four baseline configurations (`416` new runs) plus `Qwen3-32B` BF16 (`No-Think`, `104` new runs) = `520` new swapped runs paired against `520` original-slot baseline runs (`1,040` paired observations; `832` across the four baseline models).
3. **`EXP3_SCHEMA_COUPLING` (`52` jobs = `P1_explicit_schema` across `{E1, E3}` × `26` scenarios):**
   - Keeps user prompts identical to the baseline run; enforces `"none"` iff `preserves` and `"unknown"` iff `insufficient_to_determine`.
   - Executed on all four baseline configurations (`208` new) plus `Qwen3-32B` BF16 (`No-Think`, `52` new) = `260` new runs.
4. **`EXP4_STEP_REASONING` (`78` jobs = `P4_step_reasoning` across `{E0, E1, E3}` × `26` scenarios, `max_tokens=512, temperature=0`):**
   - Keeps user prompts identical to the baseline run; prepends a 1–2 sentence precondition-vs-update `reasoning` field before `event_effect`.
   - Executed on all four baseline configurations (`312` new runs; 1 `OLMo 2` trace on `C13 E3` failed JSON parsing).
5. **`BASE_LADDER_104` + Inference Configuration Comparison on `Qwen/Qwen3-32B` (BF16):**
   - Evaluates `Qwen/Qwen3-32B` across `BASE_LADDER_104` (`104` jobs × 2 configs = `208` new runs) in `enable_thinking=False` (`temperature=0, max_tokens=256`, matching greedy baseline except higher cap) and `enable_thinking=True` (`temperature=0.6, top_p=0.95, top_k=20, max_tokens=4096, seed=20261129`, following the official Qwen3 model-card sampling setting rather than greedy decoding). Because both thinking mode and decoding parameters differ, this contrasts two inference configurations rather than a single parameter in isolation.

## 2. Illustrative Non-LLM Vietnamese Lexical Triage Baselines (Post-Baseline Taxonomy-Derived)

Both lexical rules below were authored **post-baseline** directly from the five general invalidation-mechanism definitions in Section 2.2 (`authority revocation`, `parameter mutation`, `workflow-state transition`, `partial scope reduction`, `conditional evidence`) as illustrative non-LLM reference rules—they were **not** fitted or tuned to the 13 curated pairs—and evaluated deterministically (`reproduce_ablations.py`) over `04_Validated_13_Pairs`:

- **`Lexicon-Broad` (`27` single-word / short cue terms; `h = 6/13` [46.2 %], `f = 4/13` [30.8 %], projected $W_{\text{inv}}$ cut `12.5 %` at $u=70\,\%, q=10\,\%$):**
  `thu hồi`, `hủy`, `chấm dứt`, `vô hiệu`, `đình chỉ`, `rút`, `không còn`, `điều chỉnh`, `thay đổi`, `sửa đổi`, `phong tỏa`, `tất toán`, `thanh toán`, `đóng tài khoản`, `tạm khóa`, `tạm dừng`, `giảm`, `vượt`, `hết hạn`, `hết hiệu lực`, `từ chối`, `cảnh báo`, `vi phạm`, `hạn mức`, `ủy quyền`, `tài sản bảo đảm`, `lãi suất`.
- **`Lexicon-Strict` (`39` explicit revocation / mutation / termination compound phrases; `h = 1/13` [7.7 %], `f = 0/13` [0.0 %], projected $W_{\text{inv}}$ cut `4.9 %` at $u=70\,\%, q=10\,\%$):**
  `thu hồi`, `hủy bỏ`, `hủy ủy quyền`, `chấm dứt`, `vô hiệu`, `đình chỉ`, `rút lại`, `không còn hiệu lực`, `thay đổi số tiền`, `điều chỉnh số tiền`, `đổi tài khoản`, `thay đổi tài khoản`, `thay đổi lãi suất`, `điều chỉnh lãi suất`, `thay đổi kỳ hạn`, `thay đổi hạn mức`, `sửa đổi điều khoản`, `thay đổi thụ hưởng`, `phong tỏa`, `đã tất toán`, `đã thanh toán`, `đóng tài khoản`, `đã hủy`, `tạm khóa`, `ngừng giải ngân`, `tạm dừng`, `giảm hạn mức`, `vượt hạn mức`, `không đủ số dư`, `giảm số dư`, `giảm giá trị`, `rút bớt`, `hết hạn`, `hết hiệu lực`, `không đạt`, `từ chối`, `cảnh báo`, `vi phạm`, `chưa hoàn tất`.
