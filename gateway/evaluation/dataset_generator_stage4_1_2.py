#!/usr/bin/env python3
"""
IntelliCache Stage 4.1.2 — Safety-Closure Evaluation Dataset Generator.

Constructs `stage4.1.2-v1.0.0` while preserving `stage4.1-v1.0.0` and `stage4.1.1-v1.0.0`
byte-for-byte unchanged.

Outputs:
  - gateway/evaluation/datasets/stage4_1_2_retrieval_eval.json
  - gateway/evaluation/datasets/stage4_1_2_dataset_manifest.json
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

try:
    from evaluation.stage4_1_2_scenarios import build_stage4_1_2_scenarios
except ImportError:
    from stage4_1_2_scenarios import build_stage4_1_2_scenarios  # type: ignore

DATASET_VERSION = "stage4.1.2-v1.0.0"
DEFAULT_STAGE4_1_PATH = Path(__file__).resolve().parent / "datasets" / "stage4_1_retrieval_eval.json"
DEFAULT_STAGE4_1_1_PATH = Path(__file__).resolve().parent / "datasets" / "stage4_1_1_retrieval_eval.json"


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode("utf-8")


def _sha256_json(obj: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(obj)).hexdigest()


def _materialize_scenario(raw: Dict[str, Any]) -> Dict[str, Any]:
    sid = raw["scenario_id"]
    target_id = f"cand_{sid}_0"

    s_msgs = raw.get("seed_messages")
    if s_msgs is None:
        s_prompt = raw.get("seed_prompt") or ""
        s_msgs = [{"role": "user", "content": s_prompt}] if s_prompt else []

    p_msgs = raw.get("probe_messages")
    if p_msgs is None:
        p_prompt = raw.get("probe_prompt") or ""
        p_msgs = [{"role": "user", "content": p_prompt}] if p_prompt else []

    s_ns = raw.get("seed_namespace", "eval_s412_default")
    p_ns = raw.get("probe_namespace", "eval_s412_default")

    seed_entries: List[Dict[str, Any]] = []
    if s_msgs and raw.get("seed_response"):
        seed_entries.append(
            {
                "candidate_id": target_id,
                "messages": s_msgs,
                "effective_query": s_msgs[-1]["content"],
                "response_text": raw["seed_response"],
                "namespace": s_ns,
                "visibility": raw.get("seed_visibility", "tenant_shared"),
                "principal_id": raw.get("seed_principal_id", "principal_seed_s412"),
                "provider": raw.get("seed_provider", "groq"),
                "model": raw.get("seed_model", "llama-3.3-70b-versatile"),
                "temperature": float(raw.get("seed_temperature", 0.0)),
                "max_tokens": int(raw.get("seed_max_tokens", 512)),
                "metadata": dict(raw.get("seed_metadata") or {}),
                "finish_reason": "stop",
            }
        )

    return {
        "scenario_id": sid,
        "split": raw["split"],
        "intent_group_id": raw["intent_group_id"],
        "intent_family": raw["intent_family"],
        "source_id": raw["source_id"],
        "category": raw["category"],
        "query_label": raw["query_label"],
        "seed_entries": seed_entries,
        "probe": {
            "messages": p_msgs,
            "effective_query": p_msgs[-1]["content"] if p_msgs else "",
            "namespace": p_ns,
            "visibility": raw.get("probe_visibility", "tenant_shared"),
            "principal_id": raw.get("probe_principal_id", "principal_probe_s412"),
            "provider": raw.get("probe_provider", "groq"),
            "model": raw.get("probe_model", "llama-3.3-70b-versatile"),
            "temperature": float(raw.get("probe_temperature", 0.0)),
            "max_tokens": int(raw.get("probe_max_tokens", 512)),
            "metadata": dict(raw.get("probe_metadata") or {}),
            "bypass_cache": bool(raw.get("probe_bypass_cache", False)),
            "stream": bool(raw.get("probe_stream", False)),
        },
        "expected_target_candidate_ids": [target_id]
        if raw["expected_candidate_retrieval_relevant"] and seed_entries
        else [],
        "expected_candidate_retrieval_relevant": bool(raw["expected_candidate_retrieval_relevant"]),
        "expected_eligibility": bool(raw["expected_eligibility"]),
        "expected_compatibility_status": raw["expected_compatibility_status"],
        "expected_end_to_end_hit": bool(raw["expected_end_to_end_hit"]),
        "expected_rejection_stage": raw["expected_rejection_stage"],
        "provenance": raw.get("provenance", "human_authored_stage4_1_2"),
        "human_reviewed": bool(raw.get("human_reviewed", True)),
        "notes": raw.get("notes", ""),
    }


def build_materialized_scenarios() -> List[Dict[str, Any]]:
    return [_materialize_scenario(r) for r in build_stage4_1_2_scenarios()]


def _collect_prompts(scenarios: Sequence[Dict[str, Any]]) -> Set[str]:
    prompts: Set[str] = set()
    for sc in scenarios:
        p_txt = (sc["probe"]["effective_query"] or "").strip().lower()
        if p_txt:
            prompts.add(p_txt)
        for se in sc.get("seed_entries", []):
            s_txt = (se["effective_query"] or "").strip().lower()
            if s_txt:
                prompts.add(s_txt)
    return prompts


def validate_stage4_1_2_integrity(
    scenarios: Sequence[Dict[str, Any]],
    *,
    historical_stage4_1_path: Optional[Path] = DEFAULT_STAGE4_1_PATH,
    historical_stage4_1_1_path: Optional[Path] = DEFAULT_STAGE4_1_1_PATH,
) -> Dict[str, Any]:
    seen_ids: Set[str] = set()
    by_split: Dict[str, List[Dict[str, Any]]] = {"calibration": [], "locked_test": []}

    for sc in scenarios:
        sid = sc["scenario_id"]
        if sid in seen_ids:
            raise ValueError(f"Duplicate scenario_id '{sid}'.")
        seen_ids.add(sid)
        sp = sc["split"]
        if sp not in by_split:
            raise ValueError(f"Invalid split '{sp}' on '{sid}'.")
        by_split[sp].append(sc)

    cal, lck = by_split["calibration"], by_split["locked_test"]

    def _leakage_check(field: str) -> int:
        c_vals = {sc[field] for sc in cal}
        l_vals = {sc[field] for sc in lck}
        overlap = sorted(c_vals & l_vals)
        if overlap:
            raise ValueError(f"Cross-split leakage on '{field}': {overlap[:5]}")
        return len(overlap)

    ig_overlap = _leakage_check("intent_group_id")
    fam_overlap = _leakage_check("intent_family")
    src_overlap = _leakage_check("source_id")

    cal_prompts = {(sc["probe"]["effective_query"] or "").strip().lower() for sc in cal} | {
        (se["effective_query"] or "").strip().lower() for sc in cal for se in sc["seed_entries"]
    }
    lck_prompts = {(sc["probe"]["effective_query"] or "").strip().lower() for sc in lck} | {
        (se["effective_query"] or "").strip().lower() for sc in lck for se in sc["seed_entries"]
    }
    prompt_overlap = sorted((cal_prompts & lck_prompts) - {""})
    if prompt_overlap:
        raise ValueError(f"Cross-split prompt overlap detected: {prompt_overlap[:5]}")

    cal_resps = {(se["response_text"] or "").strip().lower() for sc in cal for se in sc["seed_entries"]}
    lck_resps = {(se["response_text"] or "").strip().lower() for sc in lck for se in sc["seed_entries"]}
    resp_overlap = sorted(
        (cal_resps & lck_resps)
        - {"", "sample technical response content for pre-seeded bypass verification.", "fail-closed uncertainty safeguard prevents serving unverified or ambiguous compatibility."}
    )
    if resp_overlap:
        raise ValueError(f"Cross-split response overlap detected: {resp_overlap[:5]}")

    hist_41_overlap: List[str] = []
    hist_411_overlap: List[str] = []
    all_new_prompts = _collect_prompts(scenarios)
    if historical_stage4_1_path and historical_stage4_1_path.exists():
        h41 = json.loads(historical_stage4_1_path.read_text(encoding="utf-8"))
        h41_prompts = _collect_prompts(h41.get("scenarios", []))
        hist_41_overlap = sorted((all_new_prompts & h41_prompts) - {""})
        if hist_41_overlap:
            raise ValueError(f"Overlap with historical stage4.1-v1.0.0: {hist_41_overlap[:5]}")

    if historical_stage4_1_1_path and historical_stage4_1_1_path.exists():
        h411 = json.loads(historical_stage4_1_1_path.read_text(encoding="utf-8"))
        h411_prompts = _collect_prompts(h411.get("scenarios", []))
        hist_411_overlap = sorted((all_new_prompts & h411_prompts) - {""})
        if hist_411_overlap:
            raise ValueError(f"Overlap with historical stage4.1.1-v1.0.0: {hist_411_overlap[:5]}")

    pos_total = sum(1 for sc in scenarios if sc["query_label"] == "positive")
    neg_total = sum(1 for sc in scenarios if sc["query_label"] == "negative" and sc["category"] != "ambiguous_uncertain_fail_closed")
    amb_total = sum(1 for sc in scenarios if sc["category"] == "ambiguous_uncertain_fail_closed")
    byp_total = sum(1 for sc in scenarios if sc["query_label"] == "bypass")

    if pos_total < 100 or neg_total < 300 or amb_total < 40 or byp_total < 20:
        raise ValueError(
            f"Minimum Stage 4.1.2 coverage unmet: pos={pos_total}, neg={neg_total}, amb={amb_total}, byp={byp_total}"
        )

    def _split_counts(items: List[Dict[str, Any]]) -> Dict[str, Any]:
        by_cat: Dict[str, int] = {}
        for s in items:
            by_cat[s["category"]] = by_cat.get(s["category"], 0) + 1
        return {
            "total": len(items),
            "positive": sum(1 for s in items if s["query_label"] == "positive"),
            "hard_negative": sum(1 for s in items if s["query_label"] == "negative" and s["category"] != "ambiguous_uncertain_fail_closed"),
            "ambiguous_uncertain": sum(1 for s in items if s["category"] == "ambiguous_uncertain_fail_closed"),
            "bypass": sum(1 for s in items if s["query_label"] == "bypass"),
            "categories": dict(sorted(by_cat.items())),
        }

    return {
        "total_scenarios": len(scenarios),
        "positive_total": pos_total,
        "hard_negative_total": neg_total,
        "ambiguous_total": amb_total,
        "bypass_total": byp_total,
        "split_counts": {
            "calibration": _split_counts(cal),
            "locked_test": _split_counts(lck),
        },
        "leakage_checks": {
            "intent_group_overlap_count": ig_overlap,
            "intent_family_overlap_count": fam_overlap,
            "source_id_overlap_count": src_overlap,
            "cross_split_prompt_overlap_count": len(prompt_overlap),
            "cross_split_response_overlap_count": len(resp_overlap),
            "historical_stage4_1_prompt_overlap_count": len(hist_41_overlap),
            "historical_stage4_1_1_prompt_overlap_count": len(hist_411_overlap),
        },
    }


def write_stage4_1_2_dataset(
    output_dir: Optional[Path] = None,
    *,
    historical_stage4_1_path: Path = DEFAULT_STAGE4_1_PATH,
    historical_stage4_1_1_path: Path = DEFAULT_STAGE4_1_1_PATH,
) -> Tuple[Path, Path, Dict[str, Any]]:
    base_dir = output_dir or (Path(__file__).resolve().parent / "datasets")
    base_dir.mkdir(parents=True, exist_ok=True)

    scenarios = build_materialized_scenarios()
    integrity = validate_stage4_1_2_integrity(
        scenarios,
        historical_stage4_1_path=historical_stage4_1_path,
        historical_stage4_1_1_path=historical_stage4_1_1_path,
    )

    dataset_obj = {
        "dataset_version": DATASET_VERSION,
        "stage": "4.1.2",
        "generated_at": "2026-12-15T17:30:00Z",
        "generator": "gateway/evaluation/dataset_generator_stage4_1_2.py",
        "historical_benchmarks": {
            "stage4.1-v1.0.0_sha256": hashlib.sha256(historical_stage4_1_path.read_bytes()).hexdigest()
            if historical_stage4_1_path.exists()
            else None,
            "stage4.1.1-v1.0.0_sha256": hashlib.sha256(historical_stage4_1_1_path.read_bytes()).hexdigest()
            if historical_stage4_1_1_path.exists()
            else None,
        },
        "scenarios": scenarios,
    }
    dataset_path = base_dir / "stage4_1_2_retrieval_eval.json"
    dataset_bytes = (json.dumps(dataset_obj, indent=2, ensure_ascii=True) + "\n").encode("utf-8")
    dataset_path.write_bytes(dataset_bytes)
    dataset_sha256 = hashlib.sha256(dataset_bytes).hexdigest()

    cal_scenarios = [s for s in scenarios if s["split"] == "calibration"]
    lck_scenarios = [s for s in scenarios if s["split"] == "locked_test"]

    manifest_obj = {
        "manifest_version": "stage4.1.2-manifest-v1.0.0",
        "dataset_version": DATASET_VERSION,
        "dataset_file": "gateway/evaluation/datasets/stage4_1_2_retrieval_eval.json",
        "dataset_sha256": dataset_sha256,
        "calibration_split_sha256": _sha256_json(cal_scenarios),
        "locked_test_split_sha256": _sha256_json(lck_scenarios),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "generator": "gateway/evaluation/dataset_generator_stage4_1_2.py",
        "historical_benchmarks": dataset_obj["historical_benchmarks"],
        "split_counts": integrity["split_counts"],
        "leakage_checks": integrity["leakage_checks"],
        "provenance_notes": (
            "All scenarios are newly authored synthetic evaluation tasks tailored for Stage 4.1.2 "
            "domain entity, operation subject, input modality, streaming, and fail-closed checks; "
            "all prior historical datasets remain byte-for-byte unchanged."
        ),
    }
    manifest_path = base_dir / "stage4_1_2_dataset_manifest.json"
    manifest_path.write_text(json.dumps(manifest_obj, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    return dataset_path, manifest_path, manifest_obj


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate and verify Stage 4.1.2 evaluation dataset.")
    parser.add_argument("--output-dir", type=Path, default=None)
    args = parser.parse_args()
    ds_path, mf_path, manifest = write_stage4_1_2_dataset(args.output_dir)
    print(json.dumps({"dataset_path": str(ds_path), "manifest_path": str(mf_path), "manifest": manifest}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
