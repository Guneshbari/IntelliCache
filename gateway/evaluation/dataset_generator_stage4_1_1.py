#!/usr/bin/env python3
"""
IntelliCache Stage 4.1.1 — Expanded Versioned Retrieval & Calibration Dataset Generator.

Constructs `stage4.1.1-v1.0.0` while preserving `stage4.1-v1.0.0` byte-for-byte unchanged.
Splits:
  - calibration: 180 scenarios (66 positive, 102 independent hard negatives, 12 bypass)
  - locked_test: 436 scenarios (110 positive, 306 independent hard negatives, 20 bypass)

Outputs:
  - gateway/evaluation/datasets/stage4_1_1_retrieval_eval.json
  - gateway/evaluation/datasets/stage4_1_1_dataset_manifest.json
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

try:
    from evaluation.dataset_generator_stage4_1 import REQUIRED_CATEGORIES
    from evaluation.stage4_1_1_negatives import build_negative_scenarios
    from evaluation.stage4_1_1_positives import build_positive_and_bypass_scenarios
except ImportError:
    from dataset_generator_stage4_1 import REQUIRED_CATEGORIES  # type: ignore
    from stage4_1_1_negatives import build_negative_scenarios  # type: ignore
    from stage4_1_1_positives import build_positive_and_bypass_scenarios  # type: ignore

DATASET_VERSION = "stage4.1.1-v1.0.0"
DEFAULT_STAGE4_1_PATH = Path(__file__).resolve().parent / "datasets" / "stage4_1_retrieval_eval.json"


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

    s_ns = raw.get("seed_namespace", "eval_s411_default")
    p_ns = raw.get("probe_namespace", "eval_s411_default")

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
                "principal_id": raw.get("seed_principal_id", "principal_seed_s411"),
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
            "principal_id": raw.get("probe_principal_id", "principal_probe_s411"),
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
        "provenance": raw.get("provenance", "human_authored_stage4_1_1"),
        "human_reviewed": bool(raw.get("human_reviewed", True)),
        "notes": raw.get("notes", ""),
    }


def build_stage4_1_1_scenarios() -> List[Dict[str, Any]]:
    raw_items = build_positive_and_bypass_scenarios() + build_negative_scenarios()
    return [_materialize_scenario(item) for item in raw_items]


def validate_stage4_1_1_integrity(
    scenarios: Sequence[Dict[str, Any]],
    *,
    historical_stage4_1_path: Optional[Path] = DEFAULT_STAGE4_1_PATH,
) -> Dict[str, Any]:
    """
    Verifies split separation, zero leakage (intent_group, intent_family, source_id,
    prompt_text, response_text), independence from Stage 4.1 v1.0.0, and category coverage.
    """
    seen_ids: Set[str] = set()
    by_split: Dict[str, List[Dict[str, Any]]] = {"calibration": [], "locked_test": []}
    for sc in scenarios:
        sid = sc["scenario_id"]
        if sid in seen_ids:
            raise ValueError(f"Duplicate scenario_id '{sid}'.")
        seen_ids.add(sid)
        sp = sc["split"]
        if sp not in by_split:
            raise ValueError(f"Unexpected split '{sp}' for '{sid}'.")
        by_split[sp].append(sc)

    for sp, items in by_split.items():
        present = {x["category"] for x in items}
        missing = sorted(set(REQUIRED_CATEGORIES) - present)
        if missing:
            raise ValueError(f"Split '{sp}' missing categories: {missing}")

    def _split_sets(items: Sequence[Dict[str, Any]]) -> Dict[str, Set[str]]:
        return {
            "intent_groups": {s["intent_group_id"] for s in items},
            "intent_families": {s["intent_family"] for s in items},
            "sources": {s["source_id"] for s in items},
            "prompts": {
                s["probe"]["effective_query"].strip().lower()
                for s in items
                if s["probe"]["effective_query"]
            }
            | {
                e["effective_query"].strip().lower()
                for s in items
                for e in s["seed_entries"]
            },
            "responses": {
                e["response_text"].strip().lower()
                for s in items
                for e in s["seed_entries"]
            },
        }

    cal_sets = _split_sets(by_split["calibration"])
    lck_sets = _split_sets(by_split["locked_test"])

    for key in ("intent_groups", "intent_families", "sources", "prompts"):
        overlap = sorted(cal_sets[key] & lck_sets[key])
        if overlap:
            raise ValueError(f"Cross-split leakage in '{key}': {overlap[:5]}")

    resp_overlap = sorted(cal_sets["responses"] & lck_sets["responses"])
    if resp_overlap:
        raise ValueError(f"Cross-split response leakage: {resp_overlap[:5]}")

    # Verify positive scenarios do not duplicate prompts across scenarios within same split
    for sp, items in by_split.items():
        seen_pos_probes: Set[str] = set()
        for s in items:
            if s["query_label"] == "positive":
                pq = s["probe"]["effective_query"].strip().lower()
                if pq in seen_pos_probes:
                    raise ValueError(f"Duplicate positive probe in split '{sp}': {pq}")
                seen_pos_probes.add(pq)

    # Verify independence from Stage 4.1 v1.0.0
    hist_prompt_overlap_count = 0
    if historical_stage4_1_path and historical_stage4_1_path.exists():
        hist_ds = json.loads(historical_stage4_1_path.read_text(encoding="utf-8"))
        hist_prompts = {
            s["probe"]["effective_query"].strip().lower()
            for s in hist_ds["scenarios"]
            if s["probe"]["effective_query"]
        } | {
            e["effective_query"].strip().lower()
            for s in hist_ds["scenarios"]
            for e in s["seed_entries"]
        }
        all_new_prompts = cal_sets["prompts"] | lck_sets["prompts"]
        hist_overlap = sorted(hist_prompts & all_new_prompts)
        hist_prompt_overlap_count = len(hist_overlap)
        if hist_overlap:
            raise ValueError(f"Prompt overlap with historical Stage 4.1 v1.0.0: {hist_overlap[:5]}")

    split_summary: Dict[str, Dict[str, int]] = {}
    category_counts: Dict[str, Dict[str, int]] = {}
    for sp, items in by_split.items():
        split_summary[sp] = {
            "total": len(items),
            "positive": sum(1 for x in items if x["query_label"] == "positive"),
            "negative": sum(1 for x in items if x["query_label"] == "negative"),
            "bypass": sum(1 for x in items if x["query_label"] == "bypass"),
        }
        category_counts[sp] = {
            cat: sum(1 for x in items if x["category"] == cat)
            for cat in REQUIRED_CATEGORIES
        }

    return {
        "total_scenarios": len(scenarios),
        "split_summary": split_summary,
        "category_counts": category_counts,
        "leakage_checks": {
            "intent_group_overlap_count": 0,
            "intent_family_overlap_count": 0,
            "source_id_overlap_count": 0,
            "prompt_text_overlap_count": 0,
            "response_text_overlap_count": 0,
            "stage4_1_historical_prompt_overlap_count": hist_prompt_overlap_count,
            "passed": True,
        },
    }


def generate_dataset_files(output_dir: Path) -> Tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    scenarios = build_stage4_1_1_scenarios()
    validation = validate_stage4_1_1_integrity(scenarios)

    payload = {
        "dataset_version": DATASET_VERSION,
        "required_categories": list(REQUIRED_CATEGORIES),
        "methodology": {
            "authoring": "human_authored_stage4_1_1",
            "split_isolation": "Disjoint by intent_group_id, intent_family, source_id, prompt_text, and response_text; zero overlap with stage4.1-v1.0.0.",
            "limitations": "Synthetic curated technical benchmark; does not measure real production query traffic distribution.",
        },
        "summary": validation,
        "scenarios": scenarios,
    }

    dataset_path = output_dir / "stage4_1_1_retrieval_eval.json"
    dataset_path.write_text(json.dumps(payload, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    dataset_sha256 = hashlib.sha256(dataset_path.read_bytes()).hexdigest()

    cal_items = [s for s in scenarios if s["split"] == "calibration"]
    lck_items = [s for s in scenarios if s["split"] == "locked_test"]
    manifest = {
        "dataset_name": "IntelliCache Stage 4.1.1 Expanded Semantic Hit-Rate & Confidence Calibration Dataset",
        "dataset_version": DATASET_VERSION,
        "dataset_file": dataset_path.name,
        "dataset_file_sha256": dataset_sha256,
        "canonical_scenarios_sha256": _sha256_json(scenarios),
        "calibration_split_sha256": _sha256_json(cal_items),
        "locked_test_split_sha256": _sha256_json(lck_items),
        "required_categories": list(REQUIRED_CATEGORIES),
        "validation_summary": validation,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    manifest_path = output_dir / "stage4_1_1_dataset_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
    return dataset_path, manifest_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Stage 4.1.1 expanded retrieval dataset")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "datasets",
    )
    args = parser.parse_args()
    ds_path, mf_path = generate_dataset_files(args.output_dir)
    mf = json.loads(mf_path.read_text(encoding="utf-8"))
    print(f"Generated {ds_path} (sha256={mf['dataset_file_sha256']})")
    print(f"Manifest {mf_path}: {json.dumps(mf['validation_summary']['split_summary'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
