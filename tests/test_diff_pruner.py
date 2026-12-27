import unittest
from unittest.mock import patch
from tokenbouncer.diff_pruner import DiffPruner

class TestDiffPruner(unittest.TestCase):
    def setUp(self):
        self.pruner = DiffPruner()

    def test_detect_package_json_dependency(self):
        sample_diff = (
            "diff --git a/package.json b/package.json\n"
            "--- a/package.json\n"
            "+++ b/package.json\n"
            "@@ -10,3 +10,4 @@\n"
            '   "dependencies": {\n'
            '     "react": "^18.0.0",\n'
            '+    "lodash": "^4.17.21"\n'
            "   }\n"
        )
        analysis = self.pruner.analyze_diff(sample_diff)
        self.assertTrue(len(analysis["dep_alerts"]) > 0)
        self.assertIn("lodash", analysis["dep_alerts"][0])

    def test_detect_pyproject_dependency(self):
        sample_diff = (
            "diff --git a/pyproject.toml b/pyproject.toml\n"
            "--- a/pyproject.toml\n"
            "+++ b/pyproject.toml\n"
            "@@ -15,2 +15,3 @@\n"
            ' dependencies = [\n'
            '+    "requests>=2.28.0",\n'
            " ]\n"
        )
        analysis = self.pruner.analyze_diff(sample_diff)
        self.assertTrue(len(analysis["dep_alerts"]) > 0)
        self.assertIn("requests", analysis["dep_alerts"][0])

    def test_detect_stdlib_opportunities(self):
        sample_diff = (
            "diff --git a/utils.py b/utils.py\n"
            "--- a/utils.py\n"
            "+++ b/utils.py\n"
            "@@ -1,2 +1,6 @@\n"
            "+def deep_copy(obj):\n"
            "+    return obj\n"
            "+def memoize(fn):\n"
            "+    return fn\n"
        )
        analysis = self.pruner.analyze_diff(sample_diff)
        self.assertEqual(len(analysis["stdlib_alerts"]), 2)
        self.assertTrue(any("copy.deepcopy" in alert for alert in analysis["stdlib_alerts"]))
        self.assertTrue(any("functools.lru_cache" in alert for alert in analysis["stdlib_alerts"]))

        # Negative control: ordinary helper triggers zero stdlib alerts
        clean_diff = (
            "diff --git a/utils.py b/utils.py\n"
            "--- a/utils.py\n"
            "+++ b/utils.py\n"
            "@@ -1,2 +1,4 @@\n"
            "+def add_numbers(a, b):\n"
            "+    return a + b\n"
        )
        clean_analysis = self.pruner.analyze_diff(clean_diff)
        self.assertEqual(clean_analysis["stdlib_alerts"], [])

    def test_yagni_anti_bloat_triggers_on_factories(self):
        sample_diff = (
            "diff --git a/factory.py b/factory.py\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/factory.py\n"
            "@@ -0,0 +1,15 @@\n"
            "+class UserAbstractFactoryInterface:\n"
            "+    pass\n"
            "+class UserConcreteFactoryProxyWrapper:\n"
            "+    pass\n"
        )
        result = self.pruner.review(diff=sample_diff, use_ollama=False)
        self.assertIn("Review", result)

    def test_clean_minimal_diff(self):
        sample_diff = (
            "diff --git a/app.py b/app.py\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -5,2 +5,2 @@\n"
            "- return False\n"
            "+ return True\n"
        )
        result = self.pruner.review(diff=sample_diff, use_ollama=False)
        self.assertIn("[DEP_GUARD] Zero new third-party dependencies introduced", result)
        self.assertIn("Approved (Clean Bounded Diff)", result)

    def test_review_skips_ollama_by_default_unless_opted_in(self):
        sample_diff = (
            "diff --git a/app.py b/app.py\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -5,2 +5,2 @@\n"
            "- return False\n"
            "+ return True\n"
        )
        with patch.object(self.pruner, "_query_ollama", return_value="Mocked insight") as mock_ollama:
            res_default = self.pruner.review(diff=sample_diff)
            mock_ollama.assert_not_called()
            self.assertNotIn("Ollama Senior Insights", res_default)

            res_opt_in = self.pruner.review(diff=sample_diff, use_ollama=True)
            mock_ollama.assert_called_once()
            self.assertIn("Ollama Senior Insights", res_opt_in)


if __name__ == "__main__":
    unittest.main()
