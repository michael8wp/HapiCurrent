from pathlib import Path
import unittest


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class LegacyArchiveTests(unittest.TestCase):
    def test_disconnected_legacy_files_are_under_root_archive(self):
        archived_paths = [
            "ARCHITECTURE.md",
            "HapiCurrent Design shift.txt",
            "main.py",
            "SDK_Interfaces.py",
            "__init__.py",
            "Adapters/CoinbaseAdapter.py",
            "Data/DataAbstractionLayer.py",
            "Risk/RiskManager.py",
            "State/BookState.py",
            "Strategy/StrategyEngine.py",
            "Skills/run_cycle.md",
        ]

        for relative_path in archived_paths:
            with self.subTest(path=relative_path):
                self.assertTrue((PROJECT_ROOT / "Archived" / relative_path).is_file())
                self.assertFalse((PROJECT_ROOT / relative_path).exists())

    def test_active_api_is_read_only_and_has_no_account_or_execution_routes(self):
        from fastapi.routing import APIRoute
        from run import app

        api_routes = [route for route in app.routes if isinstance(route, APIRoute)]
        self.assertTrue(api_routes)
        evaluation_routes = {"/api/v1/risk/evaluate", "/api/v1/strategy/evaluate",
                             "/api/v1/inventory/paper/preview"}
        for route in api_routes:
            with self.subTest(path=route.path):
                allowed_methods = {"POST"} if route.path in evaluation_routes else {"GET", "HEAD", "OPTIONS"}
                self.assertLessEqual(route.methods, allowed_methods)
                self.assertNotRegex(route.path.lower(), r"order|transfer|account|execution")

    def test_active_python_sources_do_not_import_archived_scaffolding(self):
        forbidden_imports = (
            "Adapters.CoinbaseAdapter",
            "Data.DataAbstractionLayer",
            "Risk.RiskManager",
            "State.BookState",
            "Strategy.StrategyEngine",
            "SDK_Interfaces",
        )
        active_files = list(PROJECT_ROOT.glob("*.py"))
        for root_name in ("backend",):
            active_files.extend((PROJECT_ROOT / root_name).rglob("*.py"))

        for source_path in active_files:
            source = source_path.read_text(encoding="utf-8")
            for import_name in forbidden_imports:
                with self.subTest(file=source_path.relative_to(PROJECT_ROOT), import_name=import_name):
                    self.assertNotIn(import_name, source)


if __name__ == "__main__":
    unittest.main()
