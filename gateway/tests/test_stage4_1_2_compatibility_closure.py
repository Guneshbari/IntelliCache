"""
Stage 4.1.2 (WP4.1.2.B & WP4.1.2.C): Domain Entity, Input Modality, Operation Subject,
False-Positive Root Cause Closure, and Legacy v3 Fail-Closed Tests.
"""

from __future__ import annotations

import copy
import unittest

from app.core.contracts import ChatMessage, GenerationRequest
from app.semantic_cache.compatibility import (
    CompatibilityExtractor,
    CompatibilityValidator,
)
from app.semantic_cache.contracts import (
    CURRENT_SCHEMA_VERSION,
    CompatibilityReasonCode,
    CompatibilityStatus,
    MetadataStatus,
    TRUSTED_REQUEST_EXTRACTOR_ID,
    V3_REQUIRED_DIMENSIONS,
)
from app.semantic_cache.legacy import (
    build_migrated_record_metadata,
    classify_legacy_record_metadata,
)


def _req(prompt: str, *, metadata=None) -> GenerationRequest:
    return GenerationRequest(
        model="llama-3.3-70b-versatile",
        messages=[ChatMessage(role="user", content=prompt)],
        metadata=metadata or {},
    )


class TestStage412DomainEntityAndOperationCompatibility(unittest.TestCase):
    def setUp(self) -> None:
        self.ext = CompatibilityExtractor()
        self.val = CompatibilityValidator()

    def _validate(self, req_prompt: str, cand_prompt: str):
        rm = self.ext.extract(_req(req_prompt), "BAAI/bge-small-en-v1.5")
        cm = self.ext.extract(_req(cand_prompt), "BAAI/bge-small-en-v1.5")
        return self.val.validate(rm, cm)

    def test_required_positive_and_negative_sql_entity_scenarios(self) -> None:
        # 1. Positive: same tables + LEFT JOIN
        dec_pos = self._validate(
            "Explain how to join employees and departments using SQL LEFT JOIN.",
            "Show a SQL LEFT JOIN between employees and departments with the same intended result.",
        )
        self.assertEqual(dec_pos.status, CompatibilityStatus.COMPATIBLE)

        # 2. Negative: different SQL tables (employees+departments vs customers+invoices)
        dec_neg_tbl = self._validate(
            "Join employees and departments using SQL LEFT JOIN.",
            "Join customers and invoices using SQL LEFT JOIN.",
        )
        self.assertEqual(dec_neg_tbl.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(dec_neg_tbl.reason_code, CompatibilityReasonCode.DOMAIN_ENTITY_MISMATCH)

        # 3. Negative: different SQL columns and tables
        dec_neg_col = self._validate(
            "Select employee_id from employees.",
            "Select customer_id from customers.",
        )
        self.assertEqual(dec_neg_col.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(dec_neg_col.reason_code, CompatibilityReasonCode.DOMAIN_ENTITY_MISMATCH)

        # 4. Negative: same SQL table, different projected column
        dec_same_tbl_diff_col = self._validate(
            "Select email from employees.",
            "Select salary from employees.",
        )
        self.assertEqual(dec_same_tbl_diff_col.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(dec_same_tbl_diff_col.reason_code, CompatibilityReasonCode.DOMAIN_ENTITY_MISMATCH)

        # 5. Negative: different SQL schemas on same table name
        dec_diff_schema = self._validate(
            "Select order_id from sales.orders.",
            "Select order_id from archive.orders.",
        )
        self.assertEqual(dec_diff_schema.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(dec_diff_schema.reason_code, CompatibilityReasonCode.DOMAIN_ENTITY_MISMATCH)

        # 6. Positive: same entities & columns with different incidental table aliases (e vs emp)
        dec_alias = self._validate(
            "SELECT e.employee_id, d.name FROM employees e JOIN departments d ON e.dept_id = d.id",
            "SELECT emp.employee_id, dept.name FROM employees emp JOIN departments dept ON emp.dept_id = dept.id",
        )
        self.assertEqual(dec_alias.status, CompatibilityStatus.COMPATIBLE)

        # 7. Positive: generic LEFT JOIN semantics without material tables
        dec_generic = self._validate(
            "Explain SQL LEFT JOIN semantics.",
            "Describe how LEFT OUTER JOIN preserves unmatched left-side rows.",
        )
        self.assertEqual(dec_generic.status, CompatibilityStatus.COMPATIBLE)

    def test_matching_entities_do_not_imply_matching_operations(self) -> None:
        dec_sql_op = self._validate(
            "Select employee_id from employees.",
            "Delete from employees.",
        )
        self.assertEqual(dec_sql_op.status, CompatibilityStatus.INCOMPATIBLE)

        dec_ser = self._validate(
            "Serialize a user dataclass to JSON in Python.",
            "Deserialize JSON into a user dataclass in Python.",
        )
        self.assertEqual(dec_ser.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(dec_ser.reason_code, CompatibilityReasonCode.CONSTRAINT_MISMATCH)

        dec_sig = self._validate(
            "Sign a JWT payload in Python.",
            "Verify a JWT signature in Python.",
        )
        self.assertEqual(dec_sig.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(dec_sig.reason_code, CompatibilityReasonCode.CONSTRAINT_MISMATCH)

    def test_input_modality_and_operation_subject_scenarios(self) -> None:
        # Bytes vs Unicode text strings
        dec_mod = self._validate(
            "Read a binary payload as bytes.",
            "Read a text stream as Unicode strings.",
        )
        self.assertEqual(dec_mod.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(dec_mod.reason_code, CompatibilityReasonCode.INPUT_MODALITY_MISMATCH)

        # PostgreSQL connection pool modes vs index scan modes
        dec_pool_idx = self._validate(
            "Explain PostgreSQL connection pool modes.",
            "Explain PostgreSQL index scan modes.",
        )
        self.assertEqual(dec_pool_idx.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(dec_pool_idx.reason_code, CompatibilityReasonCode.OPERATION_SUBJECT_MISMATCH)

        # HMAC key rotation vs Idempotency-Key handling
        dec_hmac_idemp = self._validate(
            "Explain HMAC key rotation.",
            "Explain Idempotency-Key request handling.",
        )
        self.assertEqual(dec_hmac_idemp.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(dec_hmac_idemp.reason_code, CompatibilityReasonCode.OPERATION_SUBJECT_MISMATCH)

    def test_incidental_variable_identifiers_remain_compatible(self) -> None:
        dec_inc = self._validate(
            "Explain the same technical concept using different incidental variable names.",
            "Explain the same concept using different example identifiers.",
        )
        self.assertEqual(dec_inc.status, CompatibilityStatus.COMPATIBLE)

    def test_ambiguous_materiality_fails_closed_as_uncertain(self) -> None:
        dec_unk_tbl = self._validate(
            "Query that table in PostgreSQL SQL.",
            "Query employees in PostgreSQL SQL.",
        )
        self.assertEqual(dec_unk_tbl.status, CompatibilityStatus.UNCERTAIN)
        self.assertEqual(dec_unk_tbl.reason_code, CompatibilityReasonCode.UNKNOWN_DOMAIN_ENTITY)

        dec_unk_subj = self._validate(
            "Explain the specified pooling mode behavior in PostgreSQL SQL.",
            "Explain PostgreSQL connection pool modes.",
        )
        self.assertEqual(dec_unk_subj.status, CompatibilityStatus.UNCERTAIN)
        self.assertEqual(dec_unk_subj.reason_code, CompatibilityReasonCode.UNKNOWN_OPERATION_SUBJECT)

    def test_stage4_1_1_false_positive_root_causes_closed(self) -> None:
        # 1. S411_LCK_NEGCST_18 vs S411_LCK_NEGCST_20 (SQL table blindness)
        dec_fp1 = self._validate(
            "Query employees and departments with a LEFT JOIN in PostgreSQL SQL.",
            "Query customers and invoices with a LEFT JOIN in PostgreSQL SQL.",
        )
        self.assertEqual(dec_fp1.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(dec_fp1.reason_code, CompatibilityReasonCode.DOMAIN_ENTITY_MISMATCH)

        # 2. S411_LCK_NEGFMT_37 vs S411_LCK_FMT_02 (PgBouncer pool modes vs pool settings YAML)
        dec_fp2 = self._validate(
            "Contrast PgBouncer session, transaction, and statement pooling modes and format as YAML.",
            "Describe recommended PgBouncer pool settings and format as YAML.",
        )
        self.assertEqual(dec_fp2.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(dec_fp2.reason_code, CompatibilityReasonCode.OPERATION_SUBJECT_MISMATCH)

        # 3. S411_LCK_NEGFMT_22 vs S411_LCK_NEGFMT_44 (Idempotency-Key vs HMAC key rotation YAML)
        dec_fp3 = self._validate(
            "Explain Idempotency-Key replay storage and payload hash verification and format as YAML.",
            "Explain dual-key primary and previous secret verification during HMAC rotation and format as YAML.",
        )
        self.assertEqual(dec_fp3.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(dec_fp3.reason_code, CompatibilityReasonCode.OPERATION_SUBJECT_MISMATCH)

        # 4. S411_LCK_NEGLANG_10 vs S411_LCK_NEGCST_31 (gzip bytes vs text streams)
        dec_fp4 = self._validate(
            "Compress byte slices with gzip in Python.",
            "Compress text streams using gzip in Python.",
        )
        self.assertEqual(dec_fp4.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(dec_fp4.reason_code, CompatibilityReasonCode.INPUT_MODALITY_MISMATCH)

    def test_legacy_v3_record_fails_closed_and_migrates_safely(self) -> None:
        # Build an explicit legacy v3 record dictionary missing v4 dimensions
        v4_req = self.ext.extract(_req("Sort a list in Python"), "BAAI/bge-small-en-v1.5")
        v4_dict = v4_req.to_dict()
        v3_cand_dict = copy.deepcopy(v4_dict)
        v3_cand_dict["schema_version"] = 3
        v3_cand_dict["extractor_version"] = "compat-extractor-v3"
        for k in list(v3_cand_dict["dimensions"].keys()):
            if k not in V3_REQUIRED_DIMENSIONS:
                del v3_cand_dict["dimensions"][k]

        self.assertEqual(classify_legacy_record_metadata(v3_cand_dict), "v3")
        from app.semantic_cache.contracts import SemanticCompatibilityMetadata

        v3_cand = SemanticCompatibilityMetadata.from_dict(v3_cand_dict)
        dec_legacy = self.val.validate(v4_req, v3_cand)
        self.assertEqual(dec_legacy.status, CompatibilityStatus.UNCERTAIN)
        self.assertEqual(dec_legacy.reason_code, CompatibilityReasonCode.MISSING_REQUIRED_METADATA)

        # Hard incompatibility on v3 record must still return INCOMPATIBLE, not UNCERTAIN
        v3_java_dict = copy.deepcopy(v3_cand_dict)
        v3_java_dict["dimensions"]["language"] = {"status": MetadataStatus.KNOWN, "value": "java"}
        v3_java = SemanticCompatibilityMetadata.from_dict(v3_java_dict)
        dec_incompat = self.val.validate(v4_req, v3_java)
        self.assertEqual(dec_incompat.status, CompatibilityStatus.INCOMPATIBLE)
        self.assertEqual(dec_incompat.reason_code, CompatibilityReasonCode.LANGUAGE_MISMATCH)

        # Verified migration promotes valid v3 record -> v4 cleanly
        action, promoted, _ = build_migrated_record_metadata(
            raw_meta=v3_cand_dict,
            cache_namespace="default",
            fingerprint="fp_v3_test",
            query_text="Sort a list in Python",
            model="BAAI/bge-small-en-v1.5",
            exact_response="Use `sorted(items)` or `items.sort()` in Python to order elements cleanly.",
            exact_provider="groq",
            exact_model="llama-3.3-70b-versatile",
        )
        self.assertEqual(action, "upgrade_v4")
        self.assertEqual(promoted["schema_version"], CURRENT_SCHEMA_VERSION)
        self.assertEqual(promoted["extractor_version"], TRUSTED_REQUEST_EXTRACTOR_ID)
        self.assertEqual(classify_legacy_record_metadata(promoted), "v4")

        # Orphaned v3 record without exact response is quarantined cleanly
        action_orph, excl_meta, _ = build_migrated_record_metadata(
            raw_meta=v3_cand_dict,
            cache_namespace="default",
            fingerprint="fp_v3_orphan",
            query_text="Sort a list in Python",
            model="BAAI/bge-small-en-v1.5",
            exact_response=None,
        )
        self.assertEqual(action_orph, "exclude")
        self.assertTrue(excl_meta["legacy_excluded"])
        self.assertEqual(classify_legacy_record_metadata(excl_meta), "legacy_excluded")


if __name__ == "__main__":
    unittest.main()
