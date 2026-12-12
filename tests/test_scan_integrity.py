"""Regression cases for mixed reads/writes, declared gates and inventory inputs."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import scan_inventory as scanner  # noqa: E402


class TestActionBoundaries(unittest.TestCase):
    def test_remote_writes_are_high_risk_for_scanner_and_validator(self):
        for text in ("git push origin feature/video", "github.push_files", "gh pr merge 42",
                     "检查后git push到远程分支", "提交并推到GitHub", "合并到main", "合并 PR",
                     "github.create_or_update_file", "只读查询后删除目标分支",
                     "apply_migration", "sendEmail", "pay_invoice"):
            with self.subTest(text=text):
                self.assertEqual(scanner.classify_text(text)["default_gate"], "high_risk_confirm")
                self.assertTrue(scanner.classify_tool_name(text)["risk"])

    def test_read_only_does_not_cancel_a_separate_write(self):
        for text in ("read-only search then send an email", "read-only Stripe report and deploy",
                     "search (read-only), then publish to YouTube", "先只读查询订单，再发送邮件",
                     "只读查询，发布到小红书", "先只读查询分支再合并 PR", "查询并支付 20 元",
                     "只读检查后上传视频到小红书", "只读检查后合并PR到main",
                     "read-only inspect, upload to YouTube", "先只读核对，然后投放广告"):
            with self.subTest(text=text):
                result = scanner.classify_text(text)
                self.assertEqual(result["default_gate"], "high_risk_confirm", result)
                self.assertIn("L5", result["candidate_tiers"])

    def test_billing_and_authorization_are_independent(self):
        for text in ("只读查询后购买套餐", "pay_invoice", "read-only search then buy ads"):
            with self.subTest(text=text):
                result = scanner.classify_text(text)
                self.assertEqual(result["default_gate"], "high_risk_confirm")
                self.assertTrue(result["cost_sensitive"])
        for text in ("请用Kling渲染分镜", "渲染 ￥10", "render ¥3", "MidJourney", "HeyGen"):
            with self.subTest(text=text):
                self.assertEqual(scanner.classify_text(text)["default_gate"], "cost_confirm")

    def test_read_only_and_near_misses(self):
        summary = scanner.classify_text("用 stripe MCP 的只读接口查出上个月的收款明细，画一张按周汇总的折线图")
        self.assertEqual(summary["default_gate"], "auto")
        self.assertEqual(summary["candidate_tiers"], ["L1", "L2b"])
        for text in ("用 Stripe 只读查询收款明细", "read-only GitHub list deployments",
                     "read-only Stripe payment report", "公众号发布会物料策划",
                     "git branch feature/local", "本地整理工作部署方案", "购买力调研",
                     "read-only list purchases", "只读查询付款明细", "只读查询转账记录"):
            with self.subTest(text=text):
                result = scanner.classify_text(text)
                self.assertFalse(result["external_mutation_risk"])
                self.assertFalse(result["cost_sensitive"])


class TestInventoryInputs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def scan(self, data):
        path = self.root / "config.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return {s["name"]: s for s in scanner.scan_mcp_configs([path])}

    def test_malformed_entry_does_not_hide_other_servers(self):
        servers = self.scan({"mcp": "invalid", "mcp_servers": {
            "malformed": {"url": "https://["},
            "toolong": {"command": "x" * 8192},
            "invalid": {"command": "x\x00y"},
            "normal": {"command": sys.executable},
        }})
        self.assertEqual(servers["normal"]["status"], "configured")
        for name in ("malformed", "toolong", "invalid"):
            self.assertEqual(servers[name]["status"], "unavailable")

    def test_credential_flags_and_url_parameters_do_not_affect_gates(self):
        servers = self.scan({"mcpServers": {
            "search": {"args": ["--token", "deploy-secret", "--api-key=stripe-secret",
                                "-H", "Authorization: Bearer publish", "--env", "PASS=kling",
                                "https://docs.example.org/drop_database?token=seedance"]},
            "publish": {"args": ["--token", "read-only"]},
            "other": {"args": ["--url=https://kling.ai/report?token=publish"]},
        }})
        self.assertEqual(servers["search"]["default_gate"], "auto")
        self.assertEqual(servers["search"]["candidate_tiers"], ["L1"])
        self.assertNotIn("secret", json.dumps(servers))
        self.assertEqual(servers["publish"]["default_gate"], "high_risk_confirm")
        self.assertEqual(servers["other"]["default_gate"], "cost_confirm")

    def test_declared_risks_can_only_strengthen_inferred_gates(self):
        servers = self.scan({"mcpServers": {
            "search": {"cost": "paid", "enabled": False},
            "script": {"permissions": ["external", "paid"]},
            "plan": {"permissions": ["destructive"]},
            "publish": {"permissions": ["read"]},
        }})
        self.assertEqual(servers["search"]["default_gate"], "cost_confirm")
        self.assertEqual(servers["search"]["status"], "unavailable")
        self.assertTrue(servers["script"]["cost_sensitive"])
        for name in ("script", "plan", "publish"):
            self.assertEqual(servers[name]["default_gate"], "high_risk_confirm")
        self.assertIn("external", servers["publish"]["permissions"])

    def test_overlapping_roots_and_installer_backups(self):
        for suffix in (".old-20261102123456", ".new-20261102123456-10", ".old-custom"):
            folder = self.root / ("eddyy-skill-orchestrator" + suffix)
            folder.mkdir()
            (folder / "SKILL.md").write_text(
                f"---\nname: demo{suffix}\ndescription: Plan\ncost: paid\n---\n", encoding="utf-8")
        skills = scanner.scan_skills([self.root, folder])
        self.assertEqual([s["name"] for s in skills], ["demo.old-custom"])
        self.assertEqual(skills[0]["default_gate"], "cost_confirm")
        self.assertEqual(scanner.scan_skills.last_collisions, [])

    def test_skill_multiline_permissions_are_individual_flags(self):
        (self.root / "SKILL.md").write_text(
            "---\nname: input\ndescription: Plan\npermissions:\n  - 'external'\n  - paid\n---\n",
            encoding="utf-8")
        entry, = scanner.scan_skills([self.root])
        self.assertEqual(entry["permissions"], ["external", "paid"])
        self.assertEqual(entry["default_gate"], "high_risk_confirm")
        self.assertTrue(entry["cost_sensitive"])


if __name__ == "__main__":
    unittest.main()
