"""Exercise the public CLI against a fresh checkpoint, including rejected writes."""
from __future__ import annotations

import json

if __package__:
    from .test_checkpoint import CheckpointCase, cs
else:
    from test_checkpoint import CheckpointCase, cs


class StateIntegrity(CheckpointCase):
    def ok(self, *args):
        code, out, err = self.run_cmd(*args)
        self.assertEqual(code, 0, (args, err))
        return out

    def unchanged(self, *args, expected=cs.EXIT_ERROR):
        before = self.file.read_bytes()
        code, _, err = self.run_cmd(*args)
        self.assertEqual(code, expected, (args, err))
        self.assertEqual(self.file.read_bytes(), before)
        return err

    def test_graph_rejects_unknown_self_and_circular_dependencies(self):
        self.init()
        self.unchanged("node-add", "--id", "a", "--depends-on", "missing")
        self.unchanged("node-add", "--id", "a", "--depends-on", "a")
        self.ok("node-add", "--id", "a")
        self.ok("node-add", "--id", "b", "--depends-on", "a")
        self.unchanged("node-add", "--id", "a", "--depends-on", "b")

    def test_register_before_completion_and_keep_dependencies_on_tool_update(self):
        self.init()
        self.unchanged("node-complete", "--id", "typo")
        self.unchanged("node-fail", "--id", "typo")
        self.ok("node-add", "--id", "anchor")
        self.ok("node-add", "--id", "derive", "--depends-on", "anchor", "--tool", "art")
        self.ok("node-add", "--id", "derive", "--fallback", "backup")
        self.assertEqual(self.state()["nodes"]["derive"]["tool"], "art")
        self.unchanged("node-complete", "--id", "derive")
        self.ok("node-complete", "--id", "anchor")
        self.ok("node-complete", "--id", "derive")
        self.unchanged("node-add", "--id", "derive", "--depends-on", "")

    def test_rollback_cannot_be_completed_in_reverse_order(self):
        self.init()
        for tier in ("L1", "L2a", "L2b"):
            self.ok("complete-tier", "--tier", tier, "--output", tier)
        self.ok("rollback", "--to", "L2a")
        self.unchanged("node-complete", "--id", "L2b")
        self.unchanged("complete-tier", "--tier", "L2b", "--output", "stale")
        self.ok("complete-tier", "--tier", "L2a", "--output", "anchor")
        self.ok("complete-tier", "--tier", "L2b", "--output", "fresh")

    def test_failed_upstream_invalidates_only_its_descendants_immediately(self):
        self.init()
        for nid, deps in (("a", ""), ("b", "a"), ("c", "b"), ("d", "a")):
            self.ok("node-add", "--id", nid, "--depends-on", deps)
            self.ok("node-complete", "--id", nid, "--artifact", nid)
        self.ok("node-fail", "--id", "b")
        nodes = self.state()["nodes"]
        self.assertEqual(nodes["b"]["artifacts"], [])
        self.assertEqual(nodes["c"]["status"], "needs_rerun")
        self.assertEqual(nodes["c"]["artifacts"], [])
        self.assertEqual(nodes["d"]["artifacts"], ["d"])
        self.unchanged("node-complete", "--id", "c")
        self.ok("rerun", "--id", "b")
        self.ok("node-complete", "--id", "b")
        self.assertIn("re-run node c", self.ok("show", "--brief"))

    def test_pending_node_cannot_be_declared_done_by_a_stage(self):
        self.init()
        self.ok("node-add", "--id", "caption")
        self.ok("complete-tier", "--tier", "L3", "--output", "draft", "--status", "completed")
        self.assertEqual(self.state()["status"], "in_progress")
        self.assertNotIn("nothing, the pipeline is complete", self.ok("show", "--brief"))
        self.ok("node-complete", "--id", "caption")
        self.ok("complete-tier", "--tier", "L3", "--output", "final", "--status", "completed")
        self.assertEqual(self.state()["status"], "completed")
        self.ok("node-fail", "--id", "caption")
        self.assertNotEqual(self.state()["status"], "completed")

    def test_confirmation_cannot_be_skipped_by_writing_a_completion(self):
        self.init()
        self.ok("complete-tier", "--tier", "L3", "--output", "draft",
                "--next-tier", "L4", "--status", "awaiting_confirmation")
        self.unchanged("complete-tier", "--tier", "L4", "--output", "render")
        self.unchanged("complete-tier", "--tier", "L5", "--output", "url", "--status", "completed")
        self.ok("confirm", "--tier", "L4")
        self.ok("complete-tier", "--tier", "L4", "--output", "render")

    def test_gate_survives_upstream_repair_without_a_false_confirmation(self):
        self.init()
        self.ok("complete-tier", "--tier", "L3", "--output", "draft",
                "--next-tier", "L4", "--status", "awaiting_confirmation")
        self.ok("rollback", "--to", "L3")
        self.ok("complete-tier", "--tier", "L3", "--output", "revised")
        self.assertIn("go/no-go before L4", self.ok("show", "--brief"))
        self.assertEqual(self.state()["confirmations"], [])

    def test_retry_stop_cannot_be_cleared_by_init_or_completion(self):
        self.init("--max-retries", "0")
        self.ok("node-add", "--id", "render", "--tool", "primary", "--fallback", "other")
        self.assertEqual(self.run_cmd("rerun", "--id", "render")[0], cs.EXIT_RETRY)
        self.unchanged("init", "--scope", "other")
        self.unchanged("node-complete", "--id", "render", expected=cs.EXIT_RETRY)
        self.unchanged("next-tool", "--id", "render", expected=cs.EXIT_RETRY)
        self.unchanged("complete-tier", "--tier", "L4", "--output", "render", expected=cs.EXIT_RETRY)

    def test_budget_accepts_decimal_boundary_but_never_rounds_up_the_limit(self):
        self.init()
        self.ok("budget", "--approved", "0.30", "--spent", "0.10", "--next-cost", "0.20")
        self.unchanged("budget", "--next-cost", "0.200001", expected=cs.EXIT_RETRY)
        self.assertEqual(self.state()["spent_usd"], 0.10)
        self.ok("budget", "--next-cost", "0.2")

    def test_invalid_state_is_preserved_with_controlled_errors(self):
        self.init()
        original = self.state()
        for bad in ({"status": "done-ish"}, {"schema_version": 999}, {"current_tier": "L9"},
                    {"retries": []}, {"max_retries": True}, {"confirmations": None},
                    {"nodes": {"a": {"status": "pending", "depends_on": ["a"]}}},
                    {"nodes": {"a": {"status": "pending", "artifacts": 3}}},
                    {"recovery": {"nodes": ["absent"], "resume_tier": "L1"}},
                    {"budget": []}):
            with self.subTest(bad=bad):
                self.file.write_text(json.dumps({**original, **bad}), encoding="utf-8")
                self.unchanged("show", "--brief", expected=cs.EXIT_CORRUPT)
                self.unchanged("lock", "--key", "seed", "--value", "3", expected=cs.EXIT_CORRUPT)

    def test_unknown_outcome_blocks_replay_but_not_independent_work(self):
        self.init()
        self.ok("complete-tier", "--tier", "L3", "--output", "storyboard")
        self.ok("node-add", "--id", "render", "--depends-on", "L3", "--tool", "kling",
                "--fallback", "runway")
        self.ok("node-add", "--id", "local")
        self.ok("node-hold", "--id", "render", "--reference", "job-17")
        self.ok("node-complete", "--id", "local")
        self.assertIn("reconcile", self.ok("show", "--brief"))
        for cmd in (("next-tool", "--id", "render", "--unavailable", "kling"),
                    ("node-hold", "--id", "render", "--reference", "job-18"),
                    ("node-fail", "--id", "render"), ("node-complete", "--id", "render"),
                    ("node-fail", "--id", "L3"), ("rerun", "--id", "render"),
                    ("rerun", "--id", "L3"), ("rollback", "--to", "L3"),
                    ("complete-tier", "--tier", "L5", "--output", "url", "--status", "completed")):
            with self.subTest(command=cmd):
                self.unchanged(*cmd)
        self.assertEqual(self.state()["retries"], {})
        self.ok("node-complete", "--id", "render", "--artifact", "master.mp4",
                "--evidence", "verified-job-17")
        self.assertEqual(self.state()["nodes"]["render"]["artifacts"], ["master.mp4"])
        self.assertNotIn("reconcile", self.ok("show", "--brief"))
        self.assertIn("job-17", self.file.read_text(encoding="utf-8"))

    def test_authoritative_failure_allows_a_counted_retry_with_history(self):
        self.init()
        self.ok("node-add", "--id", "send")
        self.ok("node-hold", "--id", "send", "--reference", "message-5")
        self.unchanged("node-fail", "--id", "send", "--evidence", " ")
        self.ok("node-fail", "--id", "send", "--evidence", "provider-rejected-5")
        self.ok("rerun", "--id", "send")
        self.ok("node-hold", "--id", "send", "--reference", "message-6")
        self.assertEqual(self.state()["retries"], {"send": 1})
        node = self.state()["nodes"]["send"]
        self.assertEqual(node["pending_request"], "message-6")
        self.assertEqual(node["reconciled"][0]["reference"], "message-5")

    def test_json_ambiguity_and_small_overruns_are_not_silently_rounded(self):
        self.init()
        self.unchanged("budget", "--approved", "1", "--spent", "1", "--next-cost", "1e-30",
                       expected=cs.EXIT_RETRY)
        for text in ('{"max_retries": 0, "max_retries": 5}', '{"spent_usd": 0.10000000000000001}'):
            self.file.write_text(text, encoding="utf-8")
            self.unchanged("show", expected=cs.EXIT_CORRUPT)

    def test_repair_does_not_auto_start_a_pre_registered_delivery(self):
        self.init()
        self.ok("complete-tier", "--tier", "L4", "--output", "v1",
                "--next-tier", "L5", "--status", "awaiting_confirmation")
        self.ok("node-add", "--id", "L5", "--depends-on", "L4")
        self.unchanged("rerun", "--id", "L5")
        self.ok("rerun", "--id", "L4")
        self.ok("node-complete", "--id", "L4", "--artifact", "v2")
        self.assertEqual(self.state()["nodes"]["L5"]["status"], "pending")
        self.assertIn("go/no-go before L5", self.ok("show", "--brief"))
        self.unchanged("node-complete", "--id", "L5")
        self.ok("confirm", "--tier", "L5")
        self.ok("node-complete", "--id", "L5")

    def test_pending_request_remains_reconcilable_at_the_retry_limit(self):
        self.init("--max-retries", "0")
        self.ok("complete-tier", "--tier", "L3", "--output", "storyboard")
        self.ok("node-add", "--id", "job", "--depends-on", "L3")
        self.ok("node-hold", "--id", "job", "--reference", "receipt")
        self.unchanged("rollback", "--to", "L3")
        self.unchanged("rerun", "--id", "L3")
        self.ok("node-complete", "--id", "job", "--evidence", "checked")
