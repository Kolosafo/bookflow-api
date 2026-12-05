"""Advertised capabilities must match the actual book-feature allowances."""
import ast
import json
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class PricingContractTests(unittest.TestCase):
    def test_four_reachable_capabilities_match_server_allowances(self):
        source = ast.parse((ROOT / "account/subscription_utils.py").read_text())
        function = next(node for node in source.body
                        if isinstance(node, ast.FunctionDef) and node.name == "allowedUsage")
        namespace = {}
        exec(compile(ast.Module(body=[function], type_ignores=[]), "allowedUsage", "exec"), namespace)
        plans = json.loads((ROOT / "static/pricing.json").read_text())
        self.assertEqual([plan["id"] for plan in plans], ["free", "basic", "premium", "scholar"])
        for plan in plans:
            with self.subTest(plan=plan["id"]):
                limits = namespace["allowedUsage"](plan["id"])
                summaries = limits["summaries"]
                self.assertEqual(plan["features"], [
                    f"{summaries} Book {'Summary' if summaries == 1 else 'Summaries'}",
                    f"{limits['smart_search']} Smart Searches",
                    f"{limits['notes']} Saved Notes",
                    f"{limits['reminders']} Reminders",
                ])


if __name__ == "__main__":
    unittest.main()
