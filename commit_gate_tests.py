#!/usr/bin/env python3
"""
Reference prototype and live 192-check conformance suite for the dependency-aware
commit-time control gate.

Executes TWO live test suites against the SQLite WAL (`BEGIN IMMEDIATE`) gate:
  - Part A (114 checks: CG-001 .. CG-114): Single-factor schema transitions across
    all 38 authored banking action schemas using typed domain predicates
    (protected_key_mutation -> BLOCK, out_of_scope_mutation -> COMMIT,
    missing_required_key -> ESCALATE).
  - Part B (78 checks: EXT-01 .. EXT-78): Multi-attribute mutations (T1: 26),
    ABA revert-to-original sequences including A->B->A without re-approval (T2: 4),
    predicate, pre-invocation & mid-transaction wall-clock expiry (t_eval vs t_seal)
    without snapshot drift (T3: 8), registry pinning & missing action types (T4: 3),
    100-trial concurrent races across distinct shared-limit orders, sufficient-limit
    conservative re-prepare, duplicate same-id races, and receipt-vs-commit ordering (T5: 7),
    ledger/read/HoldActive/PredEvalError/SQLITE_BUSY/Step-21 known-abort & lost-ack
    reconciliation faults (T6: 15), payload/snapshot binding, tamper-before-replay
    precedence, single-use replay protection, recursive nested-schema completeness,
    and type-strict projection checks (T7: 9), and per-document hold-vs-commit
    arbitration, multi-document sequential counterexample (D1 benign + D2 invalidating),
    idempotent duplicate receipt, and late-LLM callback guards (T8: 6).

Uses strictly relative paths by default; supports `--out` for read-only environments.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import itertools
import json
import math
import os
import shutil
import sqlite3
import tempfile
import threading
import unicodedata
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
SCHEMAS_PATH = HERE / "schemas_38_contracts.json"
DEFAULT_OUT_PATH = HERE / "commit_gate_results.json"

KEYS = ["authority_epoch", "parameter_hash", "workflow_state", "scope_hash", "evidence_epoch"]


def _normalize_canonical(obj: Any) -> Any:
    if isinstance(obj, str):
        return unicodedata.normalize("NFC", obj)
    if isinstance(obj, bool) or obj is None or isinstance(obj, int):
        return obj
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError("Non-finite float disallowed in canonical JSON")
        return obj
    if isinstance(obj, dict):
        return {unicodedata.normalize("NFC", str(k)): _normalize_canonical(v) for k, v in sorted(obj.items())}
    if isinstance(obj, (list, tuple)):
        return [_normalize_canonical(v) for v in obj]
    raise TypeError(f"Unsupported type for canonical JSON: {type(obj)!r}")


def canonical_json(obj: Any) -> str:
    return json.dumps(_normalize_canonical(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def digest_json(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def strict_equal(a: Any, b: Any) -> bool:
    """Strict recursive type-and-value equality (prevents Python `1 == True` and `1 == 1.0` coercion)."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        if set(a.keys()) != set(b.keys()):
            return False
        return all(strict_equal(a[k], b[k]) for k in a)
    if isinstance(a, (list, tuple)):
        return len(a) == len(b) and all(strict_equal(x, y) for x, y in zip(a, b))
    return a == b


def _is_strict_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def pred_balance(proj: dict[str, Any]) -> bool:
    """Fail-closed domain predicate for structured balance/limit scope projections."""
    scope = proj.get("scope_hash")
    if not isinstance(scope, dict):
        return False
    avail = scope.get("available")
    req = scope.get("required")
    if not (_is_strict_number(avail) and _is_strict_number(req)):
        return False
    return float(avail) >= float(req)


def pred_valid_epoch(proj: dict[str, Any]) -> bool:
    for k, v in proj.items():
        if k.endswith("_epoch"):
            if isinstance(v, dict):
                ep = v.get("epoch")
                if not (isinstance(ep, int) and not isinstance(ep, bool) and ep >= 0):
                    return False
            elif not (isinstance(v, int) and not isinstance(v, bool) and v >= 0):
                return False
    return bool(proj)


def pred_eligible_workflow_state(proj: dict[str, Any]) -> bool:
    st = proj.get("workflow_state")
    return isinstance(st, str) and st in {"READY", "eligible"}


def pred_non_empty_digest(proj: dict[str, Any]) -> bool:
    for v in proj.values():
        if isinstance(v, dict):
            dig = v.get("digest")
            ver = v.get("version")
            if not (isinstance(dig, str) and len(dig.strip()) > 0 and isinstance(ver, int) and not isinstance(ver, bool) and ver >= 1):
                return False
        elif not (isinstance(v, str) and len(v.strip()) > 0):
            return False
    return bool(proj)


def pred_corporate_credit_payout(proj: dict[str, Any], t_now: str | None = None) -> bool:
    """Sample contract predicate Pred_a(pi_a(s_c), t_now)."""
    if proj.get("workflow_state") != "READY":
        return False
    auth = proj.get("authority_epoch")
    if not (isinstance(auth, int) and not isinstance(auth, bool) and auth >= 1):
        return False
    if not pred_balance(proj):
        return False
    ev = proj.get("evidence_epoch")
    if not isinstance(ev, dict):
        return False
    ep = ev.get("epoch")
    vu = ev.get("valid_until")
    if not (isinstance(ep, int) and not isinstance(ep, bool) and ep >= 1 and isinstance(vu, str) and len(vu) > 0):
        return False
    if t_now is not None and not (t_now <= vu):
        return False
    return True


class CommitAbortError(RuntimeError):
    """Deterministic commit-time abort confirmed by DBMS (e.g., PostgreSQL SQLSTATE 40001 at COMMIT)."""


class UnknownCommitError(RuntimeError):
    """Indeterminate commit outcome (e.g., lost commit acknowledgment / connection drop during COMMIT)."""


PREDS = {
    "always": lambda p, t=None: True,
    "balance": lambda p, t=None: pred_balance(p),
    "valid_epoch": lambda p, t=None: pred_valid_epoch(p),
    "eligible_workflow_state": lambda p, t=None: pred_eligible_workflow_state(p),
    "non_empty_digest": lambda p, t=None: pred_non_empty_digest(p),
    "corporate_credit_payout": pred_corporate_credit_payout,
}


class Registry:
    """Trusted static contract registry R with pinned SHA-256 digest H(R) and optional nested schema."""

    def __init__(
        self,
        contracts: dict[str, tuple[tuple[str, ...], str]],
        nested_schemas: dict[str, dict[str, dict[str, str]]] | None = None,
    ) -> None:
        self.contracts = contracts
        self.nested_schemas = nested_schemas or {}
        self.pinned = digest_json({
            "contracts": {k: [list(v[0]), v[1]] for k, v in contracts.items()},
            "nested": self.nested_schemas,
        })

    def lookup(self, action_type: str) -> tuple[tuple[str, ...], str, dict[str, dict[str, str]]] | None:
        cur = digest_json({
            "contracts": {k: [list(v[0]), v[1]] for k, v in self.contracts.items()},
            "nested": self.nested_schemas,
        })
        if cur != self.pinned:
            return None
        contract = self.contracts.get(action_type)
        if contract is None or len(contract[0]) == 0 or contract[1] not in PREDS:
            return None
        return contract[0], contract[1], self.nested_schemas.get(action_type, {})


def new_db(path: str, timeout: float = 30.0) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=timeout, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS state(entity TEXT PRIMARY KEY, body TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS doc_holds(doc_id TEXT PRIMARY KEY, entity TEXT, status TEXT, source TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS ledger(id INTEGER PRIMARY KEY AUTOINCREMENT, action_id TEXT UNIQUE, entity TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS prepared(action_id TEXT PRIMARY KEY, body TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS in_tx_audit("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, action_id TEXT, dep_keys TEXT, proj_p TEXT, proj_c TEXT, seal_ts TEXT, decision TEXT)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS out_of_tx_audit(id INTEGER PRIMARY KEY AUTOINCREMENT, action_id TEXT, decision TEXT)")
    return conn


def register_receipt(conn: sqlite3.Connection, doc_id: str, entity: str) -> None:
    """Configuration B durable document receipt: idempotently inserts PENDING without overwriting resolved docs."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            "INSERT OR IGNORE INTO doc_holds(doc_id, entity, status, source) VALUES(?, ?, 'PENDING', 'RECEIPT')",
            (doc_id, entity),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def apply_advisory_hold(conn: sqlite3.Connection, doc_id: str, entity: str, llm_effect: str) -> bool:
    """Configuration A asynchronous LLM callback: sets PENDING iff effect != preserves AND doc_id is not already resolved."""
    if llm_effect == "preserves":
        return False
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT status FROM doc_holds WHERE doc_id=?", (doc_id,)).fetchone()
        if row is not None and row[0] in ("INGESTED_MUTATED", "REVIEWED_BENIGN"):
            conn.execute("COMMIT")
            return False
        conn.execute(
            "INSERT OR IGNORE INTO doc_holds(doc_id, entity, status, source) VALUES(?, ?, 'PENDING', 'LLM_ADVISORY')",
            (doc_id, entity),
        )
        conn.execute("COMMIT")
        return True
    except Exception:
        conn.execute("ROLLBACK")
        raise


def resolve_doc_maker_checker(
    conn: sqlite3.Connection,
    doc_id: str,
    entity: str,
    disposition: str,
    new_state: dict[str, Any] | None = None,
) -> bool:
    """Atomic per-document maker-checker resolution: upserts terminal status even if no prior PENDING row exists; repeated resolution is a no-op."""
    assert disposition in ("INGESTED_MUTATED", "REVIEWED_BENIGN")
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = conn.execute("SELECT status FROM doc_holds WHERE doc_id=?", (doc_id,)).fetchone()
        if existing is not None and existing[0] in ("INGESTED_MUTATED", "REVIEWED_BENIGN"):
            conn.execute("COMMIT")
            return False
        if disposition == "INGESTED_MUTATED":
            assert new_state is not None, "INGESTED_MUTATED requires updated authoritative state"
            write_state(conn, entity, new_state)
        conn.execute(
            "INSERT INTO doc_holds(doc_id, entity, status, source) VALUES(?, ?, ?, 'MAKER_CHECKER') "
            "ON CONFLICT(doc_id) DO UPDATE SET status=excluded.status, source='MAKER_CHECKER'",
            (doc_id, entity, disposition),
        )
        conn.execute("COMMIT")
        return True
    except Exception:
        conn.execute("ROLLBACK")
        raise


def hold_active(conn: sqlite3.Connection, entity: str) -> bool:
    """HoldActive(e) <=> exists d: entity(d)=e and Pending(d)."""
    row = conn.execute("SELECT 1 FROM doc_holds WHERE entity=? AND status='PENDING' LIMIT 1", (entity,)).fetchone()
    return row is not None


def reconcile_by_action_id(conn: sqlite3.Connection, action_id: str, orig_tx_terminated: bool = True) -> str:
    """Post-UnknownCommitOutcome ledger reconciliation: requires confirmed termination of original transaction before concluding non-commit."""
    row = conn.execute("SELECT 1 FROM ledger WHERE action_id=? LIMIT 1", (action_id,)).fetchone()
    if row is not None:
        return "RECONCILED_COMMITTED"
    if not orig_tx_terminated:
        return "UNKNOWN_COMMIT"
    return "RECONCILED_NOT_COMMITTED"


def base_state() -> dict[str, Any]:
    return {
        "authority_epoch": 0,
        "parameter_hash": "p0",
        "workflow_state": "READY",
        "scope_hash": {"available": 100, "required": 60},
        "evidence_epoch": 0,
        "auxiliary_epoch": 1,
        "integrity": True,
    }


def prepare(conn: sqlite3.Connection, action_id: str, action_type: str, entity: str, content: Any, state: dict[str, Any]) -> None:
    rec = {
        "status": "PREPARED",
        "action_type": action_type,
        "entity": entity,
        "payload_digest": digest_json(content),
        "snapshot": copy.deepcopy(state),
        "snapshot_digest": digest_json(state),
    }
    conn.execute("INSERT OR REPLACE INTO prepared VALUES(?,?)", (action_id, canonical_json(rec)))


def read_state(conn: sqlite3.Connection, entity: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT body FROM state WHERE entity=?", (entity,)).fetchone()
    return json.loads(row[0]) if row else None


def write_state(conn: sqlite3.Connection, entity: str, st: dict[str, Any]) -> None:
    conn.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (entity, canonical_json(st)))


def _check_type_spec(val: Any, spec: str) -> bool:
    if val is None:
        return False
    if spec == "num":
        return _is_strict_number(val)
    if spec == "int":
        return isinstance(val, int) and not isinstance(val, bool)
    if spec == "str":
        return isinstance(val, str) and len(val.strip()) > 0
    return True


def is_complete_recursive(
    state_map: dict[str, Any] | None,
    dep: tuple[str, ...],
    nested_schema: dict[str, dict[str, str]] | None = None,
    pred_name: str | None = None,
) -> bool:
    """Recursive schema completeness Complete_R(s, Dep_a): checks top-level keys, canonical attribute-family types, and declared nested subfields."""
    if not isinstance(state_map, dict):
        return False
    for k in dep:
        if k not in state_map or state_map[k] is None:
            return False
        val = state_map[k]
        if nested_schema and k in nested_schema:
            if not isinstance(val, dict):
                return False
            for sub_k, type_spec in nested_schema[k].items():
                if sub_k not in val or not _check_type_spec(val[sub_k], type_spec):
                    return False
            continue
        # Default canonical attribute-family schema checks in Sigma_a
        if k.endswith("_epoch"):
            if isinstance(val, dict):
                if "epoch" not in val or not _check_type_spec(val["epoch"], "int"):
                    return False
            elif not _check_type_spec(val, "int"):
                return False
        elif k == "workflow_state":
            if not _check_type_spec(val, "str"):
                return False
        elif k == "parameter_hash":
            if isinstance(val, dict):
                if "digest" not in val or not _check_type_spec(val["digest"], "str"):
                    return False
            elif not _check_type_spec(val, "str"):
                return False
        elif k == "scope_hash":
            if pred_name in ("balance", "corporate_credit_payout"):
                if not isinstance(val, dict) or not _check_type_spec(val.get("available"), "num") or not _check_type_spec(val.get("required"), "num"):
                    return False
            elif not (isinstance(val, dict) or _check_type_spec(val, "str")):
                return False
    return True


def project_state(state_map: dict[str, Any], dep: tuple[str, ...]) -> dict[str, Any]:
    return {k: state_map[k] for k in dep}


def safe_post_rollback_audit(
    conn: sqlite3.Connection,
    fallback_jsonl_path: str,
    action_id: str,
    decision: str,
    fail_audit_sink: bool = False,
) -> tuple[str, str]:
    """SafePostRollbackAudit(id, d_0)."""
    try:
        if fail_audit_sink:
            raise IOError("OutOfTxAudit unavailable")
        conn.execute("INSERT INTO out_of_tx_audit(action_id, decision) VALUES(?,?)", (action_id, decision))
        return decision, "AUDIT_OK"
    except Exception:
        try:
            with open(fallback_jsonl_path, "a", encoding="utf-8") as fh:
                fh.write(canonical_json({"action_id": action_id, "orig_decision": decision, "status": "AUDIT_FAULT"}) + "\n")
        except Exception:
            pass
        return "ESCALATE", "AUDIT_FAULT"


def gate_commit_with_status(
    conn: sqlite3.Connection,
    registry: Registry,
    action_id: str,
    presented_content: Any,
    presented_snapshot: dict[str, Any],
    fallback_jsonl_path: str,
    fail_ledger: bool = False,
    fail_audit_sink: bool = False,
    fail_hold_read: bool = False,
    fail_commit: str | None = None,
    on_state_read: Any = None,
    apply_effect: Any = None,
    check_entity_hold: bool = True,
    clock_fn: Any = None,
    extra_pred: Any = None,
) -> tuple[str, str]:
    """EvaluateAndCommit(id, a, s_p, R) returning structured (d, a_status) across handled synchronous fault classes."""
    try:
        conn.execute("BEGIN IMMEDIATE")
    except Exception:
        return safe_post_rollback_audit(conn, fallback_jsonl_path, action_id, "ESCALATE", fail_audit_sink)
    try:
        # Step 2: Read locked pre-consumption preparation record rec_0 with explicit handler
        try:
            row = conn.execute("SELECT body FROM prepared WHERE action_id=?", (action_id,)).fetchone()
            rec = json.loads(row[0]) if row is not None else None
        except Exception:
            rec = None
        if rec is None:
            conn.execute("ROLLBACK")
            return safe_post_rollback_audit(conn, fallback_jsonl_path, action_id, "ESCALATE", fail_audit_sink)
        # Step 3-4: Read per-document HoldActive(rec.entity_id) with explicit fail-closed handler
        if check_entity_hold:
            try:
                if fail_hold_read:
                    raise IOError("HoldActive read/timeout fault")
                is_held = hold_active(conn, rec["entity"])
            except Exception:
                conn.execute("ROLLBACK")
                return safe_post_rollback_audit(conn, fallback_jsonl_path, action_id, "ESCALATE", fail_audit_sink)
            if is_held:
                conn.execute("ROLLBACK")
                return safe_post_rollback_audit(conn, fallback_jsonl_path, action_id, "ESCALATE", fail_audit_sink)
        # Step 4 & 9: Verify RegOK(R, action_type) and lookup static contract (Dep_a, Sigma_a, Pred_a)
        contract = registry.lookup(rec["action_type"])
        if contract is None:
            conn.execute("ROLLBACK")
            return safe_post_rollback_audit(conn, fallback_jsonl_path, action_id, "ESCALATE", fail_audit_sink)
        # Step 5-6: Verify payload and snapshot digests FIRST so tampered replays trigger ESCALATE
        if (
            not isinstance(presented_snapshot, dict)
            or digest_json(presented_content) != rec["payload_digest"]
            or digest_json(presented_snapshot) != rec["snapshot_digest"]
        ):
            conn.execute("ROLLBACK")
            return safe_post_rollback_audit(conn, fallback_jsonl_path, action_id, "ESCALATE", fail_audit_sink)
        # Step 7-8: Single-use status check (authentic duplicate retry of CONSUMED record -> BLOCK)
        if rec.get("status") != "PREPARED":
            conn.execute("ROLLBACK")
            return safe_post_rollback_audit(conn, fallback_jsonl_path, action_id, "BLOCK", fail_audit_sink)
        dep, pname, nested_schema = contract
        if on_state_read:
            on_state_read()
        sc = read_state(conn, rec["entity"])
        # Step 11-12: Verify StateReady(s_c) and recursive Complete_R(s_p, Dep_a) & Complete_R(s_c, Dep_a)
        if (
            sc is None
            or sc.get("integrity") is not True
            or not is_complete_recursive(presented_snapshot, dep, nested_schema, pname)
            or not is_complete_recursive(sc, dep, nested_schema, pname)
        ):
            conn.execute("ROLLBACK")
            return safe_post_rollback_audit(conn, fallback_jsonl_path, action_id, "ESCALATE", fail_audit_sink)
        proj_p = project_state(presented_snapshot, dep)
        proj_c = project_state(sc, dep)
        # Step 13-14: Evaluate projection equality and time-indexed Pred_a(pi_a(s_c), t_eval) with fail-closed PredEvalError handler
        t_eval = clock_fn() if clock_fn is not None else None
        try:
            pred_ok = PREDS[pname](proj_c, t_eval) and (
                True if extra_pred is None else bool(extra_pred(proj_c, t_eval) if clock_fn is not None else extra_pred(proj_c))
            )
        except Exception:
            conn.execute("ROLLBACK")
            return safe_post_rollback_audit(conn, fallback_jsonl_path, action_id, "ESCALATE", fail_audit_sink)
        if not strict_equal(proj_p, proj_c) or not pred_ok:
            conn.execute("ROLLBACK")
            return safe_post_rollback_audit(conn, fallback_jsonl_path, action_id, "BLOCK", fail_audit_sink)
        # Step 15-20: Atomic state/ledger mutation + pre-commit clock seal t_seal verification
        try:
            if fail_ledger:
                raise RuntimeError("pre-commit ledger write error")
            rec_consumed = dict(rec)
            rec_consumed["status"] = "CONSUMED"
            conn.execute("UPDATE prepared SET body=? WHERE action_id=?", (canonical_json(rec_consumed), action_id))
            conn.execute("INSERT INTO ledger(action_id, entity) VALUES(?,?)", (action_id, rec["entity"]))
            if apply_effect:
                apply_effect(sc)
                write_state(conn, rec["entity"], sc)
            t_seal = clock_fn() if clock_fn is not None else None
            if t_seal is not None:
                ok_seal = PREDS[pname](proj_c, t_seal) and (
                    True if extra_pred is None else bool(extra_pred(proj_c, t_seal))
                )
                if not ok_seal:
                    conn.execute("ROLLBACK")
                    return safe_post_rollback_audit(conn, fallback_jsonl_path, action_id, "BLOCK", fail_audit_sink)
            conn.execute(
                "INSERT INTO in_tx_audit(action_id, dep_keys, proj_p, proj_c, seal_ts, decision) VALUES(?,?,?,?,?,?)",
                (action_id, canonical_json(list(dep)), canonical_json(proj_p), canonical_json(proj_c), t_seal or "", "COMMIT"),
            )
        except Exception:
            conn.execute("ROLLBACK")
            return safe_post_rollback_audit(conn, fallback_jsonl_path, action_id, "ESCALATE", fail_audit_sink)
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        return safe_post_rollback_audit(conn, fallback_jsonl_path, action_id, "ESCALATE", fail_audit_sink)

    # Step 21: Commit T with explicit 3-way outcome (COMMIT vs KNOWN_ABORT vs UNKNOWN_COMMIT)
    try:
        if fail_commit == "known_abort":
            conn.execute("ROLLBACK")
            raise CommitAbortError("SQLSTATE 40001 serialization failure at COMMIT")
        if fail_commit == "unknown_aborted":
            conn.execute("ROLLBACK")
            raise UnknownCommitError("connection lost prior to commit completion")
        conn.execute("COMMIT")
        if fail_commit == "unknown_after_commit":
            raise UnknownCommitError("lost commit acknowledgment after WAL commit")
        return "COMMIT", "AUDIT_OK"
    except CommitAbortError:
        return safe_post_rollback_audit(conn, fallback_jsonl_path, action_id, "ESCALATE", fail_audit_sink)
    except UnknownCommitError:
        try:
            with open(fallback_jsonl_path, "a", encoding="utf-8") as fh:
                fh.write(canonical_json({"action_id": action_id, "orig_decision": "COMMIT_ATTEMPT", "status": "UNKNOWN_COMMIT"}) + "\n")
        except Exception:
            pass
        return "ESCALATE", "UNKNOWN_COMMIT"


def gate_commit(
    conn: sqlite3.Connection,
    registry: Registry,
    action_id: str,
    presented_content: Any,
    presented_snapshot: dict[str, Any],
    fallback_jsonl_path: str,
    **kwargs: Any,
) -> str:
    dec, status = gate_commit_with_status(
        conn, registry, action_id, presented_content, presented_snapshot, fallback_jsonl_path, **kwargs
    )
    if not kwargs.get("fail_audit_sink", False):
        assert status == "AUDIT_OK", f"Expected AUDIT_OK, got {status}"
    return dec


def read_fallback_rows(fallback_jsonl_path: str) -> list[dict[str, Any]]:
    if not os.path.exists(fallback_jsonl_path):
        return []
    with open(fallback_jsonl_path, "r", encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def run_suite(out_path: Path | None = DEFAULT_OUT_PATH) -> dict[str, Any]:
    tmp = tempfile.mkdtemp(prefix="commit_gate_")
    try:
        def fresh(name: str) -> tuple[sqlite3.Connection, str, str]:
            p = os.path.join(tmp, f"{name}.db")
            fb = os.path.join(tmp, f"{name}_fallback.jsonl")
            for f in (p, fb):
                if os.path.exists(f):
                    os.remove(f)
            return new_db(p), p, fb

        # ------------------------------------------------------------------
        # PART A: 114 Live Single-Factor Schema Transition Checks (38 x 3)
        # ------------------------------------------------------------------
        schemas = json.loads(SCHEMAS_PATH.read_text(encoding="utf-8"))
        assert len(schemas) == 38
        schema_contracts = {
            f"schema_{s['schema_id']}": (tuple(s["dep_set"]), s["domain_predicate"])
            for s in schemas
        }
        reg_38 = Registry(schema_contracts)
        schema_114_results: list[dict[str, Any]] = []
        cg_idx = 1

        for s in schemas:
            sid = s["schema_id"]
            dkey = s["declared_dependency_key"]
            plan_val = s["plan_dependency_value"]
            mut_val = s["mutated_dependency_value"]
            act_type = f"schema_{sid}"

            transitions = [
                ("protected_key_mutation", mut_val, 1, "BLOCK", f"dependency_changed:{dkey}"),
                ("out_of_scope_mutation", plan_val, 2, "COMMIT", "dependency_unchanged"),
                ("missing_required_key", "<MISSING>", 1, "ESCALATE", "required_metadata_missing"),
            ]
            for tclass, commit_val, commit_aux, expected_dec, reason in transitions:
                cid = f"CG-{cg_idx:03d}"
                cg_idx += 1
                conn, _, fb_p = fresh(cid)
                s_plan = base_state()
                s_plan[dkey] = plan_val
                s_plan["auxiliary_epoch"] = 1
                write_state(conn, sid, s_plan)
                prepare(conn, cid, act_type, sid, {"schema": sid}, s_plan)

                s_commit = copy.deepcopy(s_plan)
                s_commit["auxiliary_epoch"] = commit_aux
                if commit_val == "<MISSING>":
                    s_commit[dkey] = None
                else:
                    s_commit[dkey] = commit_val
                write_state(conn, sid, s_commit)

                got_dec, got_aud = gate_commit_with_status(
                    conn, reg_38, cid, {"schema": sid}, copy.deepcopy(s_plan), fb_p
                )
                conn.close()
                passed = (got_dec == expected_dec) and (got_aud == "AUDIT_OK")
                schema_114_results.append({
                    "test_id": cid,
                    "schema_id": sid,
                    "domain_group": s["domain_group"],
                    "banking_domain_en": s["banking_domain_en"],
                    "in_empirical_13_llm_set": "TRUE" if s["in_empirical_13_llm_set"] else "FALSE",
                    "invalidation_mechanism": s["invalidation_mechanism"],
                    "declared_dependency_key": dkey,
                    "domain_predicate": s["domain_predicate"],
                    "transition_class": tclass,
                    "plan_dependency_value": plan_val,
                    "commit_dependency_value": commit_val,
                    "plan_auxiliary_epoch": 1,
                    "commit_auxiliary_epoch": commit_aux,
                    "integrity_status": "verified",
                    "expected_gate_decision": expected_dec,
                    "observed_gate_decision": got_dec,
                    "reason_code": reason,
                    "conformance_pass": "PASS" if passed else "FAIL",
                    "passed": passed,
                })

        # ------------------------------------------------------------------
        # PART B: 78 Live SQLite WAL Transactional Conformance Checks (T1-T8)
        # ------------------------------------------------------------------
        ext_results: list[dict[str, Any]] = []

        def rec_ext(cat: str, name: str, expected: Any, got: Any, note: str = "") -> None:
            ext_results.append({
                "test_id": f"EXT-{len(ext_results)+1:02d}",
                "category": cat,
                "test": name,
                "expected": expected,
                "got": got,
                "passed": expected == got,
                "note": note,
            })

        reg = Registry({
            "disburse": (("authority_epoch", "scope_hash", "evidence_epoch"), "balance"),
            "fee": (("parameter_hash",), "non_empty_digest"),
        })
        dep_disb = set(reg.contracts["disburse"][0])

        # T1 (26 checks)
        for r in range(2, 6):
            for sub in itertools.combinations(KEYS, r):
                conn, _, fb_p = fresh("t1")
                s0 = base_state()
                write_state(conn, "E", s0)
                prepare(conn, "a", "disburse", "E", {"amt": 60}, s0)
                s1 = base_state()
                for k in sub:
                    if k in ("authority_epoch", "evidence_epoch"):
                        s1[k] += 1
                    elif k == "parameter_hash":
                        s1[k] = "p1"
                    elif k == "workflow_state":
                        s1[k] = "SUSPENDED"
                    else:
                        s1[k] = {"available": 100, "required": 60, "note": 1}
                write_state(conn, "E", s1)
                exp = "BLOCK" if (dep_disb & set(sub)) else "COMMIT"
                rec_ext("T1 multi-attribute change", "+".join(sub), exp, gate_commit(conn, reg, "a", {"amt": 60}, copy.deepcopy(s0), fb_p))
                conn.close()

        # T2 (3 checks)
        conn, _, fb_p = fresh("t2a")
        s0 = base_state(); write_state(conn, "E", s0); prepare(conn, "a", "disburse", "E", {"amt": 60}, s0)
        s = base_state(); s["authority_epoch"] = 2; write_state(conn, "E", s)
        rec_ext("T2 revert-to-original (ABA)", "epoch counter revoke then reinstate", "BLOCK", gate_commit(conn, reg, "a", {"amt": 60}, copy.deepcopy(s0), fb_p))
        conn.close()

        conn, _, fb_p = fresh("t2b")
        s0 = base_state(); write_state(conn, "E", s0); prepare(conn, "a", "disburse", "E", {"amt": 60}, s0)
        s = base_state(); s["workflow_state"] = "READY"; write_state(conn, "E", s)
        rec_ext("T2 revert-to-original (ABA)", "non-dependency value reverts", "COMMIT", gate_commit(conn, reg, "a", {"amt": 60}, copy.deepcopy(s0), fb_p))
        conn.close()

        reg_v = Registry({"release": (("workflow_state",), "eligible_workflow_state")})
        conn, _, fb_p = fresh("t2c")
        s0 = base_state(); write_state(conn, "E", s0); prepare(conn, "a", "release", "E", {"amt": 1}, s0)
        write_state(conn, "E", base_state())
        rec_ext(
            "T2 revert-to-original (ABA)",
            "value-only dependency, unrecorded intermediate state (documented limitation)",
            "COMMIT",
            gate_commit(conn, reg_v, "a", {"amt": 1}, copy.deepcopy(s0), fb_p),
            "Gate cannot see an unrecorded intermediate value; monotonic epoch counter required",
        )
        conn.close()

        # T3 (6 baseline checks; wall-clock expiry in EXT-65)
        for avail in (0, 10, 30, 59):
            conn, _, fb_p = fresh("t3")
            s0 = base_state(); s0["scope_hash"] = {"available": avail, "required": 60}
            write_state(conn, "E", s0); prepare(conn, "a", "disburse", "E", {"amt": 60}, s0)
            rec_ext("T3 predicate violated, no drift", f"available={avail} < required=60", "BLOCK", gate_commit(conn, reg, "a", {"amt": 60}, copy.deepcopy(s0), fb_p))
            conn.close()
        for avail in (60, 100):
            conn, _, fb_p = fresh("t3b")
            s0 = base_state(); s0["scope_hash"] = {"available": avail, "required": 60}
            write_state(conn, "E", s0); prepare(conn, "a", "disburse", "E", {"amt": 60}, s0)
            rec_ext("T3 predicate violated, no drift", f"available={avail} >= required=60 (control)", "COMMIT", gate_commit(conn, reg, "a", {"amt": 60}, copy.deepcopy(s0), fb_p))
            conn.close()

        # T4 (3 checks)
        s0 = base_state()
        conn, _, fb_p = fresh("t4a")
        write_state(conn, "E", s0); prepare(conn, "a", "unknown_type", "E", {"amt": 1}, s0)
        rec_ext("T4 registry integrity", "action type absent from registry", "ESCALATE", gate_commit(conn, reg, "a", {"amt": 1}, copy.deepcopy(s0), fb_p))
        conn.close()

        reg_t = Registry({"disburse": (("authority_epoch", "scope_hash", "evidence_epoch"), "balance")})
        reg_t.contracts["disburse"] = ((), "always")
        conn, _, fb_p = fresh("t4b")
        write_state(conn, "E", s0); prepare(conn, "a", "disburse", "E", {"amt": 60}, s0)
        rec_ext("T4 registry integrity", "dependency set emptied after pinning", "ESCALATE", gate_commit(conn, reg_t, "a", {"amt": 60}, copy.deepcopy(s0), fb_p))
        conn.close()

        conn, _, fb_p = fresh("t4c")
        write_state(conn, "E", s0); prepare(conn, "a", "disburse", "E", {"amt": 60}, s0)
        rec_ext("T4 registry integrity", "unmodified registry (control)", "COMMIT", gate_commit(conn, reg, "a", {"amt": 60}, copy.deepcopy(s0), fb_p))
        conn.close()

        # T5 (2 baseline checks; distinct-order & duplicate-ID races in EXT-58..61)
        def race(atomic: bool, trials: int = 100) -> tuple[int, int, int]:
            double = single = other = 0
            for idx_t in range(trials):
                conn0, db_path, fb_race = fresh(f"t5_{atomic}_{idx_t}")
                s_init = base_state(); s_init["scope_hash"] = {"available": 60, "required": 60}
                write_state(conn0, "E", s_init)
                prepare(conn0, "a1", "disburse", "E", {"amt": 60}, s_init)
                prepare(conn0, "a2", "disburse", "E", {"amt": 60}, s_init)
                conn0.close()
                barrier = threading.Barrier(2)

                def effect(sc: dict[str, Any]) -> None:
                    sc["scope_hash"] = {"available": sc["scope_hash"]["available"] - 60, "required": 60}

                def worker(aid: str) -> None:
                    c = new_db(db_path)
                    if atomic:
                        barrier.wait()
                        gate_commit(c, reg, aid, {"amt": 60}, copy.deepcopy(s_init), fb_race, apply_effect=effect)
                    else:
                        sc_r = read_state(c, "E")
                        ok_r = sc_r is not None and sc_r["scope_hash"]["available"] >= 60
                        barrier.wait()
                        if ok_r:
                            c.execute("INSERT INTO ledger(action_id, entity) VALUES(?,?)", (aid, "E"))
                    c.close()

                threads = [threading.Thread(target=worker, args=(a,)) for a in ("a1", "a2")]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                cc = new_db(db_path)
                n_rows = cc.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
                cc.close()
                if n_rows == 2:
                    double += 1
                elif n_rows == 1:
                    single += 1
                else:
                    other += 1
            return double, single, other

        d_at, s_at, o_at = race(True)
        rec_ext("T5 concurrent commits", "atomic gate, 100 races: ledger rows == 1 in every trial", "100/100", f"{s_at}/100", f"double={d_at}, none={o_at}")
        d_na, _, _ = race(False)
        rec_ext("T5 concurrent commits", "non-atomic check-then-write ablation, 100 races: double commit expected", "100/100", f"{d_na}/100", "Ablation confirming check and write must share serializable boundary")

        # T6 (9 baseline checks: EXT-41 .. EXT-49; Step-1 SQLITE_BUSY in EXT-66)
        conn, _, fb_p = fresh("t6a")
        write_state(conn, "E", s0); prepare(conn, "a", "disburse", "E", {"amt": 60}, s0)
        dec = gate_commit(conn, reg, "a", {"amt": 60}, copy.deepcopy(s0), fb_p, fail_ledger=True)
        n_led = conn.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
        n_com = conn.execute("SELECT COUNT(*) FROM in_tx_audit WHERE decision='COMMIT'").fetchone()[0]
        rec_ext("T6 failure and rollback", "ledger write fails: decision", "ESCALATE", dec)
        rec_ext("T6 failure and rollback", "ledger write fails: no ledger or COMMIT-audit row remains", 0, n_led + n_com)
        rec_ext("T6 failure and rollback", "ledger write fails: state unchanged", True, strict_equal(read_state(conn, "E"), s0))
        conn.close()

        conn, _, fb_p = fresh("t6b")
        write_state(conn, "E", s0); prepare(conn, "a", "disburse", "E", {"amt": 60}, s0)

        def boom() -> None:
            raise ConnectionError("state service read timeout/unreachable")

        dec = gate_commit(conn, reg, "a", {"amt": 60}, copy.deepcopy(s0), fb_p, on_state_read=boom)
        n_led = conn.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
        rec_ext("T6 failure and rollback", "state service unreachable (ReadError/Timeout): decision", "ESCALATE", dec)
        rec_ext("T6 failure and rollback", "state service unreachable: no ledger row", 0, n_led)
        conn.close()

        conn, _, fb_p = fresh("t6c")
        s_bad = base_state(); s_bad["integrity"] = False
        write_state(conn, "E", s_bad); prepare(conn, "a", "disburse", "E", {"amt": 60}, s0)
        rec_ext("T6 failure and rollback", "unresolved reconciliation flag (integrity false)", "ESCALATE", gate_commit(conn, reg, "a", {"amt": 60}, copy.deepcopy(s0), fb_p))
        conn.close()

        conn, _, fb_d = fresh("t6d")
        s_drift = base_state(); s_drift["authority_epoch"] = 1
        write_state(conn, "E", s_drift); prepare(conn, "a", "disburse", "E", {"amt": 60}, s0)
        dec_d, st_d = gate_commit_with_status(conn, reg, "a", {"amt": 60}, copy.deepcopy(s0), fb_d, fail_audit_sink=True)
        n_led_d = conn.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
        fb_rows_d = [r for r in read_fallback_rows(fb_d) if r["orig_decision"] == "BLOCK" and r["status"] == "AUDIT_FAULT"]
        rec_ext(
            "T6 failure and rollback",
            "post-rollback OutOfTxAudit sink fails on BLOCK: returns (ESCALATE, AUDIT_FAULT) with independent JSONL fallback row and 0 ledger rows",
            ["ESCALATE", "AUDIT_FAULT", 0, 1],
            [dec_d, st_d, n_led_d, len(fb_rows_d)],
            "Verifies SafePostRollbackAudit caller-visible AUDIT_FAULT return and independent local JSONL fallback on BLOCK path",
        )
        conn.close()

        conn, _, fb_e = fresh("t6e")
        write_state(conn, "E", s0); prepare(conn, "a", "disburse", "E", {"amt": 60}, s0)
        dec_e, st_e = gate_commit_with_status(conn, reg, "a", {"amt": 60}, copy.deepcopy(s0), fb_e, fail_ledger=True, fail_audit_sink=True)
        n_led_e = conn.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
        n_com_e = conn.execute("SELECT COUNT(*) FROM in_tx_audit WHERE decision='COMMIT'").fetchone()[0]
        fb_rows_e = [r for r in read_fallback_rows(fb_e) if r["orig_decision"] == "ESCALATE" and r["status"] == "AUDIT_FAULT"]
        rec_ext(
            "T6 failure and rollback",
            "post-rollback OutOfTxAudit sink fails after ledger WriteError: returns (ESCALATE, AUDIT_FAULT) with 0 ledger/COMMIT rows",
            ["ESCALATE", "AUDIT_FAULT", 0, 1],
            [dec_e, st_e, n_led_e + n_com_e, len(fb_rows_e)],
            "Verifies SafePostRollbackAudit caller-visible AUDIT_FAULT return after ledger WriteError",
        )
        conn.close()

        # EXT-49: Verify InTxAuditTable records full (id, Dep_a, proj_p, proj_c, COMMIT) AND independent fallback survives closed SQLite conn
        conn_f, _, fb_f = fresh("t6f")
        write_state(conn_f, "E", s0); prepare(conn_f, "act_intx", "disburse", "E", {"amt": 60}, s0)
        d_f, st_f = gate_commit_with_status(conn_f, reg, "act_intx", {"amt": 60}, copy.deepcopy(s0), fb_f)
        intx_row = conn_f.execute("SELECT action_id, dep_keys, proj_p, proj_c, decision FROM in_tx_audit WHERE action_id='act_intx'").fetchone()
        conn_f.close()
        # Closed conn_f simulates total SQLite unavailability during SafePostRollbackAudit
        d_closed, st_closed = safe_post_rollback_audit(conn_f, fb_f, "act_db_down", "BLOCK", fail_audit_sink=False)
        fb_closed = read_fallback_rows(fb_f)
        rec_ext(
            "T6 failure and rollback",
            "InTxAuditTable records full (id, Dep_a, proj_p, proj_c, COMMIT) and LocalFallbackAudit JSONL survives closed SQLite connection",
            ["COMMIT", "AUDIT_OK", True, "ESCALATE", "AUDIT_FAULT", 1],
            [
                d_f,
                st_f,
                intx_row is not None and json.loads(intx_row[1]) == ["authority_epoch", "scope_hash", "evidence_epoch"] and intx_row[4] == "COMMIT",
                d_closed,
                st_closed,
                len(fb_closed),
            ],
            "Verifies Step 19 full projection logging and storage-fault isolation of independent JSONL LocalFallbackAudit",
        )

        # T7 (8 checks: EXT-50 .. EXT-57)
        def bind_case(label: str, content: Any, snap: dict[str, Any], expected: str) -> None:
            c_t7, _, fb_t7 = fresh("t7")
            write_state(c_t7, "E", s0)
            prepare(c_t7, "a", "disburse", "E", {"amt": 60, "to": "X"}, s0)
            rec_ext("T7 prepared-action binding", label, expected, gate_commit(c_t7, reg, "a", content, snap, fb_t7))
            c_t7.close()

        bind_case("amount altered after preparation (tamper integrity anomaly)", {"amt": 600, "to": "X"}, copy.deepcopy(s0), "ESCALATE")
        bind_case("beneficiary altered after preparation (tamper integrity anomaly)", {"amt": 60, "to": "Y"}, copy.deepcopy(s0), "ESCALATE")
        forged = base_state(); forged["authority_epoch"] = 3
        bind_case("forged preparation snapshot (tamper integrity anomaly)", {"amt": 60, "to": "X"}, forged, "ESCALATE")
        bind_case("unaltered action and caller-supplied snapshot (control)", {"amt": 60, "to": "X"}, copy.deepcopy(s0), "COMMIT")

        # EXT-54: Authentic replay of already-committed A02 -> (BLOCK, AUDIT_OK)
        c_rep, _, fb_rep = fresh("t7_replay")
        s_a02 = base_state()
        s_a02["authority_epoch"] = 1
        write_state(c_rep, "A02", s_a02)
        prepare(c_rep, "act_A02_1", "schema_A02", "A02", {"schema": "A02", "amt": 60}, s_a02)
        d_first, st_first = gate_commit_with_status(c_rep, reg_38, "act_A02_1", {"schema": "A02", "amt": 60}, copy.deepcopy(s_a02), fb_rep)
        d_replay, st_replay = gate_commit_with_status(c_rep, reg_38, "act_A02_1", {"schema": "A02", "amt": 60}, copy.deepcopy(s_a02), fb_rep)
        # EXT-55: Tampered payload replayed on already-CONSUMED A02 -> (ESCALATE, AUDIT_OK) (tamper precedes replay!)
        d_tamper_rep, st_tamper_rep = gate_commit_with_status(c_rep, reg_38, "act_A02_1", {"schema": "A02", "amt": 600}, copy.deepcopy(s_a02), fb_rep)
        n_led_rep = c_rep.execute("SELECT COUNT(*) FROM ledger WHERE action_id='act_A02_1'").fetchone()[0]
        rec_rep_after = json.loads(c_rep.execute("SELECT body FROM prepared WHERE action_id='act_A02_1'").fetchone()[0])
        c_rep.close()
        rec_ext(
            "T7 prepared-action binding",
            "replay of already-committed A02 (id, a, s_p) with unchanged authority_epoch returns (BLOCK, AUDIT_OK) and keeps ledger rows == 1",
            ["COMMIT", "AUDIT_OK", "BLOCK", "AUDIT_OK", 1, "CONSUMED"],
            [d_first, st_first, d_replay, st_replay, n_led_rep, rec_rep_after.get("status")],
            "Verifies single-use PREPARED->CONSUMED state transition plus UNIQUE(action_id) defense-in-depth",
        )
        rec_ext(
            "T7 prepared-action binding",
            "tampered payload replayed on already-CONSUMED id triggers (ESCALATE, AUDIT_OK) rather than masking tamper as BLOCK",
            ["ESCALATE", "AUDIT_OK", 1],
            [d_tamper_rep, st_tamper_rep, n_led_rep],
            "Verifies digest integrity check precedes single-use status check in the commit gate",
        )

        # EXT-56: Incomplete preparation snapshot Complete(s_p, Dep_a) == False -> (ESCALATE, AUDIT_OK) without KeyError
        c_inc, _, fb_inc = fresh("t7_incomplete_sp")
        s_inc_p = base_state()
        del s_inc_p["evidence_epoch"]
        write_state(c_inc, "E", base_state())
        prepare(c_inc, "act_inc_sp", "disburse", "E", {"amt": 60}, s_inc_p)
        d_inc, st_inc = gate_commit_with_status(c_inc, reg, "act_inc_sp", {"amt": 60}, copy.deepcopy(s_inc_p), fb_inc)
        c_inc.close()
        rec_ext(
            "T7 prepared-action binding",
            "missing required dependency key in preparation snapshot s_p routes cleanly to (ESCALATE, AUDIT_OK)",
            ["ESCALATE", "AUDIT_OK"],
            [d_inc, st_inc],
            "Verifies Complete(s_p, Dep_a) check prevents KeyError or false BLOCK on schema upgrade",
        )

        # EXT-57: Schema-violating types (True for int epoch; string scope_hash for balance) -> ESCALATE via Complete_R;
        #         valid-schema strict numeric type drift (int 100 vs float 100.0) -> BLOCK via strict_equal
        c_typ, _, fb_typ = fresh("t7_type_strict")
        s_typ0 = base_state(); s_typ0["authority_epoch"] = 1
        write_state(c_typ, "E", s_typ0); prepare(c_typ, "act_bool", "disburse", "E", {"amt": 60}, s_typ0)
        s_bool = base_state(); s_bool["authority_epoch"] = True
        write_state(c_typ, "E", s_bool)
        d_bool, st_bool = gate_commit_with_status(c_typ, reg, "act_bool", {"amt": 60}, copy.deepcopy(s_typ0), fb_typ)
        s_str_scope = base_state(); s_str_scope["scope_hash"] = "opaque_string_instead_of_dict"
        write_state(c_typ, "E2", s_str_scope); prepare(c_typ, "act_str_scope", "disburse", "E2", {"amt": 60}, s_str_scope)
        d_str_sc, st_str_sc = gate_commit_with_status(c_typ, reg, "act_str_scope", {"amt": 60}, copy.deepcopy(s_str_scope), fb_typ)
        s_num0 = base_state(); s_num0["scope_hash"] = {"available": 100, "required": 80}
        write_state(c_typ, "E3", s_num0); prepare(c_typ, "act_num_strict", "disburse", "E3", {"amt": 60}, s_num0)
        s_num_flt = base_state(); s_num_flt["scope_hash"] = {"available": 100.0, "required": 80}
        write_state(c_typ, "E3", s_num_flt)
        d_num_st, st_num_st = gate_commit_with_status(c_typ, reg, "act_num_strict", {"amt": 60}, copy.deepcopy(s_num0), fb_typ)
        c_typ.close()
        rec_ext(
            "T7 prepared-action binding",
            "schema-violating types (authority_epoch True; non-dict scope_hash under pred_balance) route to (ESCALATE, AUDIT_OK) via Complete_R, while valid-schema strict type drift (int 100 vs float 100.0) fails closed with (BLOCK, AUDIT_OK)",
            ["ESCALATE", "AUDIT_OK", "ESCALATE", "AUDIT_OK", "BLOCK", "AUDIT_OK"],
            [d_bool, st_bool, d_str_sc, st_str_sc, d_num_st, st_num_st],
            "Unifies Complete_R schema validation (-> ESCALATE) with strict_equal projection matching on valid states (-> BLOCK)",
        )

        # ------------------------------------------------------------------
        # EXT-58 .. EXT-66: Shared-Limit Distinct-Order Contention (100 limit / 80 each,
        # 160 sufficient limit + re-prepare, same-id race), Hold-vs-Commit Schedules,
        # Time-Expiry Predicate (valid_until), and Step-1 BeginTxError (SQLITE_BUSY)
        # ------------------------------------------------------------------
        def race_shared_limit_80_of_100(atomic: bool, trials: int = 100) -> tuple[int, int, int]:
            overlimit = single_ok = other = 0
            for idx_t in range(trials):
                conn0, db_p, fb_r = fresh(f"t5_80_100_{atomic}_{idx_t}")
                s_lim = base_state()
                s_lim["scope_hash"] = {"available": 100, "required": 80}
                write_state(conn0, "E", s_lim)
                prepare(conn0, "a1", "disburse", "E", {"amt": 80}, s_lim)
                prepare(conn0, "a2", "disburse", "E", {"amt": 80}, s_lim)
                conn0.close()
                bar = threading.Barrier(2)

                def eff_80(sc_mut: dict[str, Any]) -> None:
                    sc_mut["scope_hash"] = {"available": sc_mut["scope_hash"]["available"] - 80, "required": 80}

                def w_lim(aid: str) -> None:
                    c = new_db(db_p)
                    if atomic:
                        bar.wait()
                        gate_commit(c, reg, aid, {"amt": 80}, copy.deepcopy(s_lim), fb_r, apply_effect=eff_80)
                    else:
                        # Non-atomic check-then-write baseline keeping UNIQUE(action_id) intact on ledger
                        sc_r = read_state(c, "E")
                        ok_r = sc_r is not None and sc_r["scope_hash"]["available"] >= 80
                        bar.wait()
                        if ok_r:
                            c.execute("BEGIN IMMEDIATE")
                            c.execute("INSERT INTO ledger(action_id, entity) VALUES(?,?)", (aid, "E"))
                            cur_s = read_state(c, "E")
                            cur_s["scope_hash"]["available"] -= 80
                            write_state(c, "E", cur_s)
                            c.execute("COMMIT")
                    c.close()

                ts = [threading.Thread(target=w_lim, args=(aid,)) for aid in ("a1", "a2")]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join()
                cc = new_db(db_p)
                n_rows = cc.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
                rem_avail = read_state(cc, "E")["scope_hash"]["available"]
                cc.close()
                if n_rows == 1 and rem_avail == 20:
                    single_ok += 1
                elif n_rows == 2 and rem_avail < 0:
                    overlimit += 1
                else:
                    other += 1
            return overlimit, single_ok, other

        ov_at, ok_at, ot_at = race_shared_limit_80_of_100(True)
        rec_ext(
            "T5 concurrent commits",
            "two distinct actions (a1, a2, required=80 each) vs shared limit 100: atomic gate commits 1 and keeps remaining=20 >= 0 in 100/100 races",
            "100/100",
            f"{ok_at}/100",
            f"overlimit={ov_at}, other={ot_at}",
        )
        ov_na, _, _ = race_shared_limit_80_of_100(False)
        rec_ext(
            "T5 concurrent commits",
            "split check-then-write baseline (preserving UNIQUE(action_id)) on a1, a2 (80 each vs limit 100): over-commits 160 > 100 in 100/100 races",
            "100/100",
            f"{ov_na}/100",
            "Isolates serializable check-and-write boundary while keeping UNIQUE(action_id) intact",
        )

        # EXT-60: Shared limit 160 sufficient for both (80 each): conservative BLOCK on stale projection, COMMIT after re-prepare
        c_suf, _, fb_suf = fresh("t5_sufficient_reprep")
        s_160 = base_state()
        s_160["scope_hash"] = {"available": 160, "required": 80}
        write_state(c_suf, "E", s_160)
        prepare(c_suf, "a1", "disburse", "E", {"amt": 80}, s_160)
        prepare(c_suf, "a2", "disburse", "E", {"amt": 80}, s_160)
        d1_suf = gate_commit(
            c_suf,
            reg,
            "a1",
            {"amt": 80},
            copy.deepcopy(s_160),
            fb_suf,
            apply_effect=lambda sc_m: sc_m.__setitem__("scope_hash", {"available": sc_m["scope_hash"]["available"] - 80, "required": 80}),
        )
        d2_stale = gate_commit(c_suf, reg, "a2", {"amt": 80}, copy.deepcopy(s_160), fb_suf)
        s_after_a1 = read_state(c_suf, "E")
        prepare(c_suf, "a2_reprep", "disburse", "E", {"amt": 80}, s_after_a1)
        d2_reprep = gate_commit(
            c_suf,
            reg,
            "a2_reprep",
            {"amt": 80},
            copy.deepcopy(s_after_a1),
            fb_suf,
            apply_effect=lambda sc_m: sc_m.__setitem__("scope_hash", {"available": sc_m["scope_hash"]["available"] - 80, "required": 80}),
        )
        rem_suf = read_state(c_suf, "E")["scope_hash"]["available"]
        n_led_suf = c_suf.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
        c_suf.close()
        rec_ext(
            "T5 concurrent commits",
            "shared limit 160 sufficient for two 80-unit actions: stale second order conservatively BLOCKs on scope_hash drift, then COMMITs cleanly after re-prepare",
            ["COMMIT", "BLOCK", "COMMIT", 0, 2],
            [d1_suf, d2_stale, d2_reprep, rem_suf, n_led_suf],
            "Demonstrates conservative projection block and explicit re-prepare recovery when shared resource suffices",
        )

        # EXT-61: Two threads racing on the SAME action_id (duplicate posting race)
        dup_ok = 0
        for idx_d in range(100):
            c_d0, db_dp, fb_dp = fresh(f"t5_same_id_{idx_d}")
            s_d0 = base_state()
            write_state(c_d0, "E", s_d0)
            prepare(c_d0, "act_same", "disburse", "E", {"amt": 60}, s_d0)
            c_d0.close()
            bar_d = threading.Barrier(2)
            decs_d: list[str] = []
            lk_d = threading.Lock()

            def w_same() -> None:
                cd = new_db(db_dp)
                bar_d.wait()
                res_d = gate_commit(cd, reg, "act_same", {"amt": 60}, copy.deepcopy(s_d0), fb_dp)
                with lk_d:
                    decs_d.append(res_d)
                cd.close()

            ts_d = [threading.Thread(target=w_same) for _ in range(2)]
            for t in ts_d:
                t.start()
            for t in ts_d:
                t.join()
            ccd = new_db(db_dp)
            nrows_d = ccd.execute("SELECT COUNT(*) FROM ledger WHERE action_id='act_same'").fetchone()[0]
            ccd.close()
            if sorted(decs_d) == ["BLOCK", "COMMIT"] and nrows_d == 1:
                dup_ok += 1
        rec_ext(
            "T5 concurrent commits",
            "two threads racing on identical action_id across 100 trials: exactly one COMMIT and one BLOCK, ledger rows == 1",
            "100/100",
            f"{dup_ok}/100",
            "Confirms single-use PREPARED->CONSUMED + BEGIN IMMEDIATE serialization prevents duplicate posting",
        )

        # EXT-62: Controlled schedule — Config A late LLM hold arriving AFTER EvaluateAndCommit commits
        c_s1, _, fb_s1 = fresh("t8_late_hold_race")
        s_a02_init = base_state()
        s_a02_init["authority_epoch"] = 1
        write_state(c_s1, "A02", s_a02_init)
        prepare(c_s1, "act_late", "schema_A02", "A02", {"schema": "A02"}, s_a02_init)
        d_early_commit, _ = gate_commit_with_status(c_s1, reg_38, "act_late", {"schema": "A02"}, copy.deepcopy(s_a02_init), fb_s1)
        apply_advisory_hold(c_s1, "doc_rev_late", "A02", "invalidates")
        led_late = c_s1.execute("SELECT COUNT(*) FROM ledger WHERE action_id='act_late'").fetchone()[0]
        c_s1.close()
        rec_ext(
            "T8 hold-commit arbitration",
            "uncoordinated schedule (Config A): commit invoked before LLM hold completes succeeds against pre-ingestion s_c (1 ledger row)",
            ["COMMIT", 1],
            [d_early_commit, led_late],
            "Confirms LLM hold protection during ingestion lag requires hold activation prior to EvaluateAndCommit",
        )

        # EXT-63: Serialized pre-commit per-doc hold + maker-checker invalidating release -> BLOCK
        c_s2, _, fb_s2 = fresh("t8_hold_then_inv_release")
        write_state(c_s2, "A02", s_a02_init)
        prepare(c_s2, "act_held_inv", "schema_A02", "A02", {"schema": "A02"}, s_a02_init)
        register_receipt(c_s2, "doc_rev_1", "A02")
        d_while_held, st_while_held = gate_commit_with_status(c_s2, reg_38, "act_held_inv", {"schema": "A02"}, copy.deepcopy(s_a02_init), fb_s2)
        led_mid = c_s2.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
        s_a02_mut = copy.deepcopy(s_a02_init)
        s_a02_mut["authority_epoch"] = 2
        resolve_doc_maker_checker(c_s2, "doc_rev_1", "A02", "INGESTED_MUTATED", new_state=s_a02_mut)
        d_after_mc_inv, st_after_mc_inv = gate_commit_with_status(c_s2, reg_38, "act_held_inv", {"schema": "A02"}, copy.deepcopy(s_a02_init), fb_s2)
        led_end = c_s2.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
        c_s2.close()
        rec_ext(
            "T8 hold-commit arbitration",
            "active per-doc hold defers commit (ESCALATE, 0 rows); atomic maker-checker state update + doc resolution leads retry to (BLOCK, AUDIT_OK)",
            ["ESCALATE", "AUDIT_OK", 0, "BLOCK", "AUDIT_OK", 0],
            [d_while_held, st_while_held, led_mid, d_after_mc_inv, st_after_mc_inv, led_end],
            "Verifies serialized hold-commit arbitration and atomic maker-checker resolution on invalidating notice",
        )

        # EXT-64: Serialized per-doc hold + maker-checker REVIEWED_BENIGN release -> COMMIT
        c_s3, _, fb_s3 = fresh("t8_hold_then_benign_release")
        write_state(c_s3, "A02", s_a02_init)
        prepare(c_s3, "act_held_ben", "schema_A02", "A02", {"schema": "A02"}, s_a02_init)
        register_receipt(c_s3, "doc_ben_1", "A02")
        d_bh1, _ = gate_commit_with_status(c_s3, reg_38, "act_held_ben", {"schema": "A02"}, copy.deepcopy(s_a02_init), fb_s3)
        resolve_doc_maker_checker(c_s3, "doc_ben_1", "A02", "REVIEWED_BENIGN")
        d_bh2, st_bh2 = gate_commit_with_status(c_s3, reg_38, "act_held_ben", {"schema": "A02"}, copy.deepcopy(s_a02_init), fb_s3)
        led_bh = c_s3.execute("SELECT COUNT(*) FROM ledger WHERE action_id='act_held_ben'").fetchone()[0]
        c_s3.close()
        rec_ext(
            "T8 hold-commit arbitration",
            "active per-doc hold defers commit (ESCALATE); maker-checker REVIEWED_BENIGN resolution permits clean (COMMIT, AUDIT_OK)",
            ["ESCALATE", "COMMIT", "AUDIT_OK", 1],
            [d_bh1, d_bh2, st_bh2, led_bh],
            "Verifies recovery of held benign actions after maker-checker clearance",
        )

        # EXT-65: Pre-invocation time-expiry check (evidence_epoch paired with valid_until vs trusted clock t_now)
        c_exp, _, fb_exp = fresh("t3_valid_until")
        reg_corp = Registry(
            {"corporate_credit_payout": (tuple(KEYS), "corporate_credit_payout")},
            nested_schemas={
                "corporate_credit_payout": {
                    "scope_hash": {"available": "num", "required": "num", "scope_digest": "str"},
                    "evidence_epoch": {"epoch": "int", "valid_until": "str"},
                }
            },
        )
        s_corp = {
            "authority_epoch": 1,
            "parameter_hash": "ph_init",
            "workflow_state": "READY",
            "scope_hash": {"scope_digest": "sc_v1", "available": 100, "required": 50},
            "evidence_epoch": {"epoch": 3, "valid_until": "2026-11-03T12:00:00Z"},
            "integrity": True,
        }
        write_state(c_exp, "E_EXP", s_corp)
        prepare(c_exp, "act_exp_late", "corporate_credit_payout", "E_EXP", {"amt": 50}, s_corp)
        prepare(c_exp, "act_exp_ok", "corporate_credit_payout", "E_EXP", {"amt": 50}, s_corp)
        d_expired, _ = gate_commit_with_status(
            c_exp, reg_corp, "act_exp_late", {"amt": 50}, copy.deepcopy(s_corp), fb_exp, clock_fn=lambda: "2026-11-03T12:05:00Z"
        )
        d_not_exp, _ = gate_commit_with_status(
            c_exp, reg_corp, "act_exp_ok", {"amt": 50}, copy.deepcopy(s_corp), fb_exp, clock_fn=lambda: "2026-11-03T11:55:00Z"
        )
        c_exp.close()
        rec_ext(
            "T3 predicate violated, no drift",
            "pre-invocation wall-clock expiry on evidence_epoch.valid_until (t_eval > valid_until with unchanged epoch) returns BLOCK while pre-expiry COMMITs",
            ["BLOCK", "COMMIT"],
            [d_expired, d_not_exp],
            "Verifies evidence_epoch paired with valid_until catches wall-clock expiry before background epoch-bump jobs run",
        )

        # EXT-66: Step 1 BeginTxError / SQLITE_BUSY under held write lock -> (ESCALATE, AUDIT_FAULT) + best-effort JSONL fallback
        c_lk1, db_busy, fb_busy = fresh("t6_sqlite_busy")
        write_state(c_lk1, "E", s0)
        prepare(c_lk1, "act_busy", "disburse", "E", {"amt": 60}, s0)
        c_lk1.execute("BEGIN IMMEDIATE")
        c_lk2 = new_db(db_busy, timeout=0.0)
        d_busy, st_busy = gate_commit_with_status(c_lk2, reg, "act_busy", {"amt": 60}, copy.deepcopy(s0), fb_busy)
        c_lk2.close()
        c_lk1.execute("ROLLBACK")
        n_led_busy = c_lk1.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
        c_lk1.close()
        fb_busy_rows = read_fallback_rows(fb_busy)
        rec_ext(
            "T6 failure and rollback",
            "Step 1 BEGIN IMMEDIATE contention (SQLITE_BUSY, timeout=0) routes cleanly to (ESCALATE, AUDIT_FAULT) with 0 ledger rows and JSONL fallback entry",
            ["ESCALATE", "AUDIT_FAULT", 0, 1],
            [d_busy, st_busy, n_led_busy, len(fb_busy_rows)],
            "Verifies Step-1 transaction-acquisition failure handling and best-effort fallback when DB write lock blocks OutOfTxAudit",
        )

        # EXT-67: Sequential multi-document counterexample (D1 benign + D2 invalidating on same entity)
        c_md, _, fb_md = fresh("t8_two_docs_sequential")
        write_state(c_md, "A02", s_a02_init)
        prepare(c_md, "act_multi_doc", "schema_A02", "A02", {"schema": "A02"}, s_a02_init)
        register_receipt(c_md, "D1_phone_update", "A02")
        register_receipt(c_md, "D2_poa_revocation", "A02")
        # Officer resolves D1 as benign FIRST while D2 is still pending!
        resolve_doc_maker_checker(c_md, "D1_phone_update", "A02", "REVIEWED_BENIGN")
        d_after_d1_only, _ = gate_commit_with_status(c_md, reg_38, "act_multi_doc", {"schema": "A02"}, copy.deepcopy(s_a02_init), fb_md)
        led_after_d1 = c_md.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
        # Officer then resolves D2 as invalidating (authority_epoch 1->2)
        resolve_doc_maker_checker(c_md, "D2_poa_revocation", "A02", "INGESTED_MUTATED", new_state=s_a02_mut)
        d_after_d2, _ = gate_commit_with_status(c_md, reg_38, "act_multi_doc", {"schema": "A02"}, copy.deepcopy(s_a02_init), fb_md)
        led_after_d2 = c_md.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
        c_md.close()
        rec_ext(
            "T8 hold-commit arbitration",
            "two pending docs (D1 benign + D2 invalidating): resolving D1 leaves HoldActive=true via D2 (ESCALATE, 0 rows); resolving D2 then yields BLOCK",
            ["ESCALATE", 0, "BLOCK", 0],
            [d_after_d1_only, led_after_d1, d_after_d2, led_after_d2],
            "Refutes boolean-hold counterexample by tracking per-document Pending(doc_id) lifecycle",
        )

        # EXT-68: Idempotent duplicate document receipt (before and after maker-checker resolution)
        c_idemp, _, fb_idemp = fresh("t8_idempotent_receipt")
        write_state(c_idemp, "A02", s_a02_init)
        prepare(c_idemp, "act_idemp", "schema_A02", "A02", {"schema": "A02"}, s_a02_init)
        register_receipt(c_idemp, "D_dup", "A02")
        register_receipt(c_idemp, "D_dup", "A02")  # Duplicate delivery while pending
        resolve_doc_maker_checker(c_idemp, "D_dup", "A02", "REVIEWED_BENIGN")
        register_receipt(c_idemp, "D_dup", "A02")  # Duplicate re-delivery AFTER resolution must NOT reopen hold
        d_idemp, st_idemp = gate_commit_with_status(c_idemp, reg_38, "act_idemp", {"schema": "A02"}, copy.deepcopy(s_a02_init), fb_idemp)
        c_idemp.close()
        rec_ext(
            "T8 hold-commit arbitration",
            "idempotent duplicate RegisterReceipt(doc_id) before and after REVIEWED_BENIGN does not resurrect resolved hold -> (COMMIT, AUDIT_OK)",
            ["COMMIT", "AUDIT_OK"],
            [d_idemp, st_idemp],
            "Verifies idempotent receipt semantics keyed by doc_id",
        )

        # EXT-69: Terminal upsert via ResolveDoc with no prior PENDING row + repeated-resolution idempotency + late LLM callback guard
        c_lcb, _, fb_lcb = fresh("t8_late_llm_callback_guard")
        write_state(c_lcb, "A02", s_a02_init)
        prepare(c_lcb, "act_lcb", "schema_A02", "A02", {"schema": "A02"}, s_a02_init)
        first_mc = resolve_doc_maker_checker(c_lcb, "D_fast_mc", "A02", "REVIEWED_BENIGN")
        dup_mc = resolve_doc_maker_checker(c_lcb, "D_fast_mc", "A02", "INGESTED_MUTATED", new_state=s_a02_mut)  # Must be ignored no-op!
        late_set = apply_advisory_hold(c_lcb, "D_fast_mc", "A02", "invalidates")
        d_lcb, st_lcb = gate_commit_with_status(c_lcb, reg_38, "act_lcb", {"schema": "A02"}, copy.deepcopy(s_a02_init), fb_lcb)
        c_lcb.close()
        rec_ext(
            "T8 hold-commit arbitration",
            "ResolveDoc upserts terminal row without prior PENDING (True), ignores duplicate resolution (False) and late LLM callback (False) -> (COMMIT, AUDIT_OK)",
            [True, False, False, "COMMIT", "AUDIT_OK"],
            [first_mc, dup_mc, late_set, d_lcb, st_lcb],
            "Verifies terminal upsert when maker-checker finishes before LLM and prevents duplicate state mutation",
        )

        # EXT-70: 100 concurrent barrier races between RegisterReceipt(doc_id) and EvaluateAndCommit
        rc_order_ok = 0
        for idx_rc in range(100):
            c_rc0, db_rc, fb_rc = fresh(f"t5_receipt_vs_commit_{idx_rc}")
            write_state(c_rc0, "A02", s_a02_init)
            prepare(c_rc0, "act_rc", "schema_A02", "A02", {"schema": "A02"}, s_a02_init)
            c_rc0.close()
            bar_rc = threading.Barrier(2)
            out_rc: dict[str, Any] = {}

            def w_receipt() -> None:
                c = new_db(db_rc)
                bar_rc.wait()
                register_receipt(c, "D_race", "A02")
                c.close()

            def w_commit() -> None:
                c = new_db(db_rc)
                bar_rc.wait()
                d_r, st_r = gate_commit_with_status(c, reg_38, "act_rc", {"schema": "A02"}, copy.deepcopy(s_a02_init), fb_rc)
                out_rc["res"] = (d_r, st_r)
                c.close()

            t_a = threading.Thread(target=w_receipt)
            t_b = threading.Thread(target=w_commit)
            t_a.start(); t_b.start()
            t_a.join(); t_b.join()
            c_chk = new_db(db_rc)
            n_led_rc = c_chk.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
            h_now = hold_active(c_chk, "A02")
            c_chk.close()
            # In every serializable ordering: h_now is True at end, and either receipt won (ESCALATE, 0 rows) or commit preceded receipt (COMMIT, 1 row)
            if h_now and (
                (out_rc["res"] == ("ESCALATE", "AUDIT_OK") and n_led_rc == 0)
                or (out_rc["res"] == ("COMMIT", "AUDIT_OK") and n_led_rc == 1)
            ):
                rc_order_ok += 1
        rec_ext(
            "T5 concurrent commits",
            "100 concurrent races between RegisterReceipt and EvaluateAndCommit: every trial serializes cleanly into (receipt<commit -> ESCALATE,0) or (commit<receipt -> COMMIT,1)",
            "100/100",
            f"{rc_order_ok}/100",
            "Verifies durable receipt ordering against BEGIN IMMEDIATE commit transactions",
        )

        # EXT-71: Step-3 HoldActive read error/timeout -> rolls back and returns structured (ESCALATE, AUDIT_OK)
        c_hr, _, fb_hr = fresh("t6_hold_read_error")
        write_state(c_hr, "E", s0)
        prepare(c_hr, "act_hr", "disburse", "E", {"amt": 60}, s0)
        d_hr, st_hr = gate_commit_with_status(c_hr, reg, "act_hr", {"amt": 60}, copy.deepcopy(s0), fb_hr, fail_hold_read=True)
        led_hr = c_hr.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
        c_hr.close()
        rec_ext(
            "T6 failure and rollback",
            "Step-3 HoldActive read/timeout fault rolls back T (0 ledger rows) and returns structured (ESCALATE, AUDIT_OK)",
            ["ESCALATE", "AUDIT_OK", 0],
            [d_hr, st_hr, led_hr],
            "Ensures HoldActive read failure is covered by fail-closed structured error contract",
        )

        # EXT-72: Fault-injected Step-21 deterministic commit abort (simulating SQLSTATE 40001 recovery logic) + full-tx retry
        c_ca, _, fb_ca = fresh("t6_commit_known_abort")
        write_state(c_ca, "E", s0)
        prepare(c_ca, "act_ca", "disburse", "E", {"amt": 60}, s0)
        d_ca1, st_ca1 = gate_commit_with_status(
            c_ca, reg, "act_ca", {"amt": 60}, copy.deepcopy(s0), fb_ca, fail_commit="known_abort"
        )
        led_ca1 = c_ca.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
        rec_ca1 = json.loads(c_ca.execute("SELECT body FROM prepared WHERE action_id='act_ca'").fetchone()[0])["status"]
        # Full-transaction retry succeeds because known abort rolled back CONSUMED transition and ledger insert
        d_ca2, st_ca2 = gate_commit_with_status(c_ca, reg, "act_ca", {"amt": 60}, copy.deepcopy(s0), fb_ca)
        led_ca2 = c_ca.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
        c_ca.close()
        rec_ext(
            "T6 failure and rollback",
            "fault-injected Step-21 deterministic commit abort rolls back (ESCALATE, AUDIT_OK, 0 rows, status=PREPARED) and permits clean full-tx retry (COMMIT, 1 row)",
            ["ESCALATE", "AUDIT_OK", 0, "PREPARED", "COMMIT", "AUDIT_OK", 1],
            [d_ca1, st_ca1, led_ca1, rec_ca1, d_ca2, st_ca2, led_ca2],
            "Fault-injection test verifying commit-abort recovery logic (not a live PostgreSQL SSI integration test)",
        )

        # EXT-73: Fault-injected Step-21 UnknownCommitOutcome after DB commit -> returns (ESCALATE, UNKNOWN_COMMIT) + ReconcileByActionId recovers COMMITTED
        c_uk1, _, fb_uk1 = fresh("t6_unknown_commit_committed")
        write_state(c_uk1, "E", s0)
        prepare(c_uk1, "act_uk1", "disburse", "E", {"amt": 60}, s0)
        d_uk1, st_uk1 = gate_commit_with_status(
            c_uk1, reg, "act_uk1", {"amt": 60}, copy.deepcopy(s0), fb_uk1, fail_commit="unknown_after_commit"
        )
        rec_status_1 = reconcile_by_action_id(c_uk1, "act_uk1", orig_tx_terminated=False)
        c_uk1.close()
        rec_ext(
            "T6 failure and rollback",
            "fault-injected Step-21 lost commit ack after WAL commit returns (ESCALATE, UNKNOWN_COMMIT) and ReconcileByActionId observes committed row",
            ["ESCALATE", "UNKNOWN_COMMIT", "RECONCILED_COMMITTED"],
            [d_uk1, st_uk1, rec_status_1],
            "Committed ledger row confirms commit immediately without blind retry",
        )

        # EXT-74: Fault-injected UnknownCommitOutcome when absent -> retains UNKNOWN_COMMIT while in-flight, concludes NOT_COMMITTED only after tx termination
        c_uk2, _, fb_uk2 = fresh("t6_unknown_commit_aborted")
        write_state(c_uk2, "E", s0)
        prepare(c_uk2, "act_uk2", "disburse", "E", {"amt": 60}, s0)
        d_uk2, st_uk2 = gate_commit_with_status(
            c_uk2, reg, "act_uk2", {"amt": 60}, copy.deepcopy(s0), fb_uk2, fail_commit="unknown_aborted"
        )
        rec_inflight = reconcile_by_action_id(c_uk2, "act_uk2", orig_tx_terminated=False)
        rec_terminated = reconcile_by_action_id(c_uk2, "act_uk2", orig_tx_terminated=True)
        c_uk2.close()
        rec_ext(
            "T6 failure and rollback",
            "Step-21 connection drop with absent row retains UNKNOWN_COMMIT while original tx is unconfirmed, concluding RECONCILED_NOT_COMMITTED only after termination",
            ["ESCALATE", "UNKNOWN_COMMIT", "UNKNOWN_COMMIT", "RECONCILED_NOT_COMMITTED"],
            [d_uk2, st_uk2, rec_inflight, rec_terminated],
            "Verifies non-commit conclusion requires both original-tx termination and fresh authoritative read",
        )

        # EXT-75: Mid-transaction wall-clock expiry between Step 13 (11:59:59) and Step 18 pre-commit seal (12:00:01)
        c_mid, _, fb_mid = fresh("t3_mid_tx_expiry")
        write_state(c_mid, "E_MID", s_corp)
        prepare(c_mid, "act_mid_adv", "corporate_credit_payout", "E_MID", {"amt": 50}, s_corp)
        prepare(c_mid, "act_mid_frozen_ablation", "corporate_credit_payout", "E_MID", {"amt": 50}, s_corp)
        ticks = iter(["2026-11-03T11:59:59Z", "2026-11-03T12:00:01Z"])
        d_mid_adv, st_mid_adv = gate_commit_with_status(
            c_mid, reg_corp, "act_mid_adv", {"amt": 50}, copy.deepcopy(s_corp), fb_mid, clock_fn=lambda: next(ticks)
        )
        led_mid_adv = c_mid.execute("SELECT COUNT(*) FROM ledger WHERE action_id='act_mid_adv'").fetchone()[0]
        # Contrast against a frozen transaction-start clock (like SQL CURRENT_TIMESTAMP frozen at 11:59:59Z)
        d_mid_frozen, _ = gate_commit_with_status(
            c_mid, reg_corp, "act_mid_frozen_ablation", {"amt": 50}, copy.deepcopy(s_corp), fb_mid, clock_fn=lambda: "2026-11-03T11:59:59Z"
        )
        c_mid.close()
        rec_ext(
            "T3 predicate violated, no drift",
            "mid-transaction expiry (11:59:59 at Step 13 -> 12:00:01 at Step 18 pre-commit seal) rolls back with (BLOCK, AUDIT_OK, 0 rows) vs frozen start-clock COMMIT",
            ["BLOCK", "AUDIT_OK", 0, "COMMIT"],
            [d_mid_adv, st_mid_adv, led_mid_adv, d_mid_frozen],
            "Demonstrates why Step-18 pre-commit seal re-check must read advancing clock_timestamp() rather than transaction-start CURRENT_TIMESTAMP",
        )

        # EXT-76: Recursive nested-schema Complete_R check (missing nested valid_until inside evidence_epoch -> ESCALATE)
        c_ns, _, fb_ns = fresh("t7_nested_complete")
        s_bad_nested = copy.deepcopy(s_corp)
        s_bad_nested["evidence_epoch"] = {"epoch": 3}  # Missing required nested `valid_until`!
        write_state(c_ns, "E_NS", s_bad_nested)
        prepare(c_ns, "act_ns", "corporate_credit_payout", "E_NS", {"amt": 50}, s_bad_nested)
        d_ns, st_ns = gate_commit_with_status(
            c_ns, reg_corp, "act_ns", {"amt": 50}, copy.deepcopy(s_bad_nested), fb_ns, clock_fn=lambda: "2026-11-03T11:55:00Z"
        )
        c_ns.close()
        rec_ext(
            "T7 binding, replay, and strict typing",
            "recursive Complete_R rejects state record missing nested subfield evidence_epoch.valid_until -> (ESCALATE, AUDIT_OK)",
            ["ESCALATE", "AUDIT_OK"],
            [d_ns, st_ns],
            "Verifies nested schema completeness check prior to predicate evaluation",
        )

        # EXT-77: Runtime PredEvalError inside domain predicate -> fail-closed (ESCALATE, AUDIT_OK)
        c_pe, _, fb_pe = fresh("t6_pred_eval_error")
        write_state(c_pe, "E", s0)
        prepare(c_pe, "act_pe", "disburse", "E", {"amt": 60}, s0)

        def _boom_pred(_p: Any) -> bool:
            raise ValueError("unexpected malformed domain value")

        d_pe, st_pe = gate_commit_with_status(
            c_pe, reg, "act_pe", {"amt": 60}, copy.deepcopy(s0), fb_pe, extra_pred=_boom_pred
        )
        led_pe = c_pe.execute("SELECT COUNT(*) FROM ledger").fetchone()[0]
        c_pe.close()
        rec_ext(
            "T6 failure and rollback",
            "unexpected runtime PredEvalError inside Step 13 rolls back T (0 rows) and fails closed to (ESCALATE, AUDIT_OK)",
            ["ESCALATE", "AUDIT_OK", 0],
            [d_pe, st_pe, led_pe],
            "Guarantees predicate evaluation exceptions cannot bypass structured error handling",
        )

        # EXT-78: A -> B -> A parameter modification WITHOUT re-approval blocked by monotonic param_version trace
        c_aba, _, fb_aba = fresh("t2_aba_no_reapproval")
        reg_ver = Registry({"terms_payout": (("parameter_hash",), "non_empty_digest")})
        s_aba_init = base_state()
        s_aba_init["parameter_hash"] = {"digest": "hash_A", "version": 1}
        write_state(c_aba, "E_ABA", s_aba_init)
        prepare(c_aba, "act_aba", "terms_payout", "E_ABA", {"amt": 60}, s_aba_init)
        # Transition A -> B (voids prior approval, increments version 1 -> 2) then B -> A (restores hash_A, increments version 2 -> 3, NO re-approval!)
        s_aba_after = copy.deepcopy(s_aba_init)
        s_aba_after["parameter_hash"] = {"digest": "hash_A", "version": 3}
        write_state(c_aba, "E_ABA", s_aba_after)
        d_aba, st_aba = gate_commit_with_status(c_aba, reg_ver, "act_aba", {"amt": 60}, copy.deepcopy(s_aba_init), fb_aba)
        c_aba.close()
        rec_ext(
            "T2 revert-to-original (ABA)",
            "A->B->A parameter change without re-approval: monotonic version trace (v=1 -> v=2 -> v=3 with restored hash_A) causes projection mismatch -> (BLOCK, AUDIT_OK)",
            ["BLOCK", "AUDIT_OK"],
            [d_aba, st_aba],
            "Confirms invalidating transition itself leaves monotonic trace without waiting for re-approval",
        )

        assert len(schema_114_results) == 114
        assert len(ext_results) == 78
        passed_114 = sum(1 for r in schema_114_results if r["passed"])
        passed_78 = sum(1 for r in ext_results if r["passed"])
        summary = {
            "total_checks": 192,
            "total_passed": passed_114 + passed_78,
            "schema_transitions_total": 114,
            "schema_transitions_passed": passed_114,
            "transactional_sqlite_total": 78,
            "transactional_sqlite_passed": passed_78,
            "schema_114_results": schema_114_results,
            "transactional_78_results": ext_results,
        }
        if out_path is not None:
            out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        return summary
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Run 192-check SQLite WAL commit-gate conformance suite.")
    ap.add_argument("--out", default=str(DEFAULT_OUT_PATH), help="Output JSON path (pass '' to skip writing)")
    args = ap.parse_args()
    target_out = Path(args.out).resolve() if args.out else None
    res = run_suite(out_path=target_out)
    print(
        f"LIVE GATE CONFORMANCE SUITE: {res['total_passed']}/{res['total_checks']} PASSED "
        f"(Schema={res['schema_transitions_passed']}/114, SQLite_WAL={res['transactional_sqlite_passed']}/78)"
    )
    if res["total_passed"] != 192:
        raise SystemExit(1)
