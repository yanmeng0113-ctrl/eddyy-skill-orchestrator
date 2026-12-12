"""Regression tests for route-card validation, including nested and fallback actions."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import validate_pipeline as vp  # noqa: E402


def tier(name="L1", **overrides):
    return dict({"tier_id": name, "role": "draft", "tools": ["writer"], "gate": "auto",
                 "execution_mode": "sequential", "expected_output": "draft.md"}, **overrides)


def plan(*tiers, **overrides):
    return dict({"scope": "campaign", "entry_tier": "L1", "tiers": list(tiers)}, **overrides)


class GateTests(unittest.TestCase):
    def test_external_fallback_under_cost_gate_is_rejected_even_when_nested(self):
        inner = tier("L3", fallback=["send_email"], estimated_cost_usd=5, gate="cost_confirm")
        outer = tier(sub_pipeline={"tiers": [inner]}, gate="cost_confirm", estimated_cost_usd=5)
        issues = vp.validate_pipeline(plan(outer))
        self.assertTrue(any("sub-pipeline" in issue and "send_email" in issue for issue in issues))
        outer["gate"] = inner["gate"] = "high_risk_confirm"
        self.assertEqual(vp.validate_pipeline(plan(outer)), [])

    def test_paid_fallback_needs_its_own_tier_estimate_and_approved_budget(self):
        item = tier(fallback=["kling.generate_video"], sub_pipeline={
            "tiers": [tier("L4", estimated_cost_usd=2)]})
        p = plan(item, approved_budget_usd=3)
        self.assertTrue(vp.validate_pipeline(p))
        item["estimated_cost_usd"] = 3
        self.assertEqual(vp.validate_pipeline(p), [])
        p["approved_budget_usd"] = 2
        self.assertTrue(vp.validate_pipeline(p))

    def test_paid_auto_cannot_use_zero_to_skip_confirmation(self):
        self.assertTrue(vp.validate_pipeline(plan(tier(tools=["kling"], estimated_cost_usd=0))))
        self.assertEqual(vp.validate_pipeline(plan(tier(estimated_cost_usd=0))), [])

    def test_decimal_budget_boundary_and_nested_rollup(self):
        inner = {"tiers": [tier(estimated_cost_usd=0.1), tier("L3", estimated_cost_usd=0.2)]}
        outer = tier(sub_pipeline=inner, estimated_cost_usd=0.3)
        p = plan(outer, tier("L4", estimated_cost_usd=0.1), approved_budget_usd=0.4)
        self.assertEqual(vp.validate_pipeline(p), [])
        outer["estimated_cost_usd"] = 0.2999999999
        self.assertTrue(any("costs must bubble up" in s for s in vp.validate_pipeline(p)))
        outer["estimated_cost_usd"] = 0.3
        p["approved_budget_usd"] = 0.3999999999
        self.assertTrue(any("exceeds approved_budget_usd" in s for s in vp.validate_pipeline(p)))


class GraphTests(unittest.TestCase):
    def test_anchor_node_alias_is_a_valid_explicit_lock(self):
        p = plan(tier("L2a", node_id="character"), tier("L2b", depends_on=["character"]),
                 entry_tier="L2a")
        self.assertEqual(vp.validate_pipeline(p), [])
        p["tiers"][0]["tier_id"] = "L3"
        self.assertTrue(vp.validate_pipeline(p))

    def test_node_cannot_shadow_a_different_tier(self):
        p = plan(tier(), tier("L2a"), tier("L2b", node_id="L2a", depends_on=["L2a"]))
        self.assertTrue(vp.validate_pipeline(p))
        p["tiers"][2]["node_id"] = "L2b"
        self.assertEqual(vp.validate_pipeline(p), [])

    def test_entry_is_first_planned_tier_and_implicit_nested_entry_is_inferred(self):
        nested = {"satisfied_tiers": ["L2a"], "tiers": [tier("L2b", depends_on=["L2a"])]}
        self.assertEqual(vp.validate_pipeline(plan(tier(sub_pipeline=nested))), [])
        nested["entry_tier"] = "L1"
        self.assertTrue(vp.validate_pipeline(plan(tier(sub_pipeline=nested))))
        self.assertTrue(vp.validate_pipeline(plan(tier("L3"))))


class InputTests(unittest.TestCase):
    def test_wrong_field_types_return_diagnostics_instead_of_raising(self):
        for key, bad in (("entry_tier", []), ("entry_tier", None), ("satisfied_tiers", None),
                         ("satisfied_tiers", [{}]), ("scope", []), ("scope", "  "),
                         ("approved_budget_usd", 10**400)):
            with self.subTest(key=key, value=bad):
                self.assertTrue(vp.validate_pipeline(plan(tier(), **{key: bad})))
        for key, bad in (("tier_id", []), ("gate", {}), ("execution_mode", []),
                         ("depends_on", [{}]), ("rollback_target", []), ("rollback_target", None),
                         ("estimated_cost_usd", 10**400), ("sub_pipeline", {"scope": 5, "tiers": [tier()]})):
            with self.subTest(key=key, value=bad):
                self.assertTrue(vp.validate_pipeline(plan(tier(**{key: bad}))))

    def test_cli_distinguishes_bad_plans_from_bad_or_ambiguous_json(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pipeline.json"
            valid = json.dumps(plan(tier()))
            for content, expected in [
                (json.dumps(plan(tier(depends_on=[[]]))), 1),
                (valid.replace('"gate": "auto"', '"gate": "auto", "gate": "auto"'), 2),
                (valid.replace('"scope":', '"extra": NaN, "scope":'), 2),
                ("[" * 10000 + "]" * 10000, 2),
            ]:
                with self.subTest(content=content[:80]):
                    path.write_text(content, encoding="utf-8")
                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                        self.assertEqual(vp.main([str(path)]), expected)


if __name__ == "__main__":
    unittest.main()
