"""Regression coverage for module boundaries, HTTP inputs and release delivery."""

import ast
import io
import json
import re
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

import test_quota as fixtures
from build_release import build_release
from http_support import STATIC_ASSETS, read_json_object
from release_manifest import load_manifest
from storage import Store

ROOT = Path(__file__).resolve().parent


class StorageBoundaryTests(unittest.TestCase):
    def test_batch_read_uses_one_connection_and_sees_subsequent_writes(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = Store(Path(temporary) / "quota.sqlite3")
            store.set("paused", True)
            store.set("current", {"account": "test"})
            defaults = {"paused": False, "current": None, "missing' OR 1=1 --": 7}
            with patch.object(store, "connect", wraps=store.connect) as connect:
                snapshot = store.get_many(defaults)
                self.assertEqual(connect.call_count, 1)
            self.assertEqual(snapshot, {**defaults, "paused": True, "current": {"account": "test"}})
            self.assertEqual(defaults["current"], None)
            snapshot["current"]["account"] = "changed outside storage"
            store.set("paused", False)
            self.assertFalse(store.get_many(defaults)["paused"])
            self.assertEqual(store.get_many(defaults)["current"], {"account": "test"})

    def test_legacy_imports_resolve_to_the_same_public_objects(self):
        import core
        import quota_policy
        import task_runtime
        import tasks

        self.assertIs(core.Store, Store)
        for name in ("normalize", "candidate", "evidence"):
            self.assertIs(getattr(core, name), getattr(quota_policy, name))
        for name in ("TaskRunner", "QuotaNotFull", "read_markdown", "choose_path"):
            self.assertIs(getattr(tasks, name), getattr(task_runtime, name))


class RequestBodyTests(unittest.TestCase):
    def test_invalid_lengths_are_rejected_before_reading(self):
        for header in (None, "", "zero", "-1", "0", "1025"):
            with self.subTest(header=header):
                stream = Mock()
                with self.assertRaises(ValueError):
                    read_json_object(stream, header, 1024, "invalid")
                stream.read.assert_not_called()

    def test_truncated_invalid_encoding_and_nonobject_json_are_rejected(self):
        for body, length in ((b"{}", 3), (b"[1]", 3), (b"null", 4), (b"{", 1), (b"\xff", 1)):
            with self.subTest(body=body):
                with self.assertRaises(ValueError):
                    read_json_object(io.BytesIO(body), str(length), 1024, "invalid")

    def test_valid_unicode_object_at_limit_is_preserved(self):
        body = json.dumps({"text": "中文", "enabled": False}, ensure_ascii=False).encode()
        self.assertEqual(
            read_json_object(io.BytesIO(body), str(len(body)), len(body), "invalid"),
            {"text": "中文", "enabled": False},
        )


class AssetHTTPTests(unittest.TestCase):
    setUpClass = classmethod(fixtures.HTTPTests.setUpClass.__func__)
    tearDownClass = classmethod(fixtures.HTTPTests.tearDownClass.__func__)
    setUp = fixtures.HTTPTests.setUp
    request = fixtures.HTTPTests.request

    def test_external_assets_are_complete_and_source_paths_are_not_exposed(self):
        code, page = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertTrue(fixtures.csrf_token(page))
        self.assertNotRegex(page, r"\son(?:click|change)=")
        self.assertNotIn("<script>", page)
        for route, (filename, _) in STATIC_ASSETS.items():
            with self.subTest(route=route):
                code, content = self.request("GET", route)
                self.assertEqual(code, 200)
                self.assertEqual(content, (ROOT / filename).read_text(encoding="utf-8"))
                self.assertEqual(self.request("GET", route, {"Host": "external.example"})[0], 403)
        for route in ("/storage.py", "/../version.py", "/data/quota.sqlite3"):
            self.assertEqual(self.request("GET", route)[0], 404)

    def test_settings_reject_bad_lengths_and_keep_values(self):
        _, page = self.request("GET", "/")
        headers = {
            "Origin": "http://127.0.0.1:18769",
            "X-Quota-Token": fixtures.csrf_token(page),
            "Content-Type": "application/json",
        }
        self.engine.store.set("delayErrorBanner", True)
        for length in ("invalid", "-3", "1025"):
            self.assertEqual(
                self.request(
                    "POST",
                    "/api/settings/delay-error-banner",
                    {**headers, "Content-Length": length},
                    "{}",
                )[0],
                400,
            )
        self.assertTrue(self.engine.store.get("delayErrorBanner"))


class ManifestTests(unittest.TestCase):
    def test_installed_python_imports_and_browser_assets_are_in_the_manifest(self):
        manifest = load_manifest(ROOT)
        install = set(manifest.install)
        for filename in install:
            if not filename.endswith(".py"):
                continue
            for node in ast.walk(ast.parse((ROOT / filename).read_text(encoding="utf-8"))):
                modules = []
                if isinstance(node, ast.Import):
                    modules = [name.name for name in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    modules = [node.module]
                for module in modules:
                    dependency = module.split(".")[0] + ".py"
                    if (ROOT / dependency).is_file():
                        self.assertIn(dependency, install, f"{filename} imports {dependency}")
        for filename, _ in STATIC_ASSETS.values():
            self.assertIn(filename, install)
        page = (ROOT / "ui.html").read_text(encoding="utf-8")
        for route in re.findall(r'(?:src|href)="(/[^"#]+)"', page):
            self.assertIn(route, STATIC_ASSETS)

    def test_unsafe_and_case_duplicate_paths_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for bad in ("../file", "/file", "C:/file", "a\\b", "data/private", ".", "x/../file"):
                (root / "release_manifest.json").write_text(
                    json.dumps(
                        {
                            "schemaVersion": 1,
                            "install": [bad],
                            "development": ["test.py"],
                        }
                    )
                )
                with self.subTest(path=bad), self.assertRaises(ValueError):
                    load_manifest(root)
            (root / "release_manifest.json").write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "install": ["file.py"],
                        "development": ["FILE.py"],
                    }
                )
            )
            with self.assertRaises(ValueError):
                load_manifest(root)


class ReleaseBuildTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "release_manifest.json").write_text(
            json.dumps(
                {
                    "schemaVersion": 1,
                    "install": ["app.py"],
                    "development": ["test.py"],
                }
            )
        )
        (self.root / "app.py").write_text("print('hello')\n")
        (self.root / "test.py").write_text("# test\n")
        (self.root / "data").mkdir()
        (self.root / "data" / "private.txt").write_text("excluded")

    def test_archive_is_reproducible_and_contains_only_allowlisted_files(self):
        target, digest = build_release(self.root)
        before = target.read_bytes()
        second_target, second_digest = build_release(self.root)
        self.assertEqual(digest, second_digest)
        self.assertEqual(before, second_target.read_bytes())
        with zipfile.ZipFile(target) as archive:
            self.assertEqual(archive.namelist(), ["quota-starter/app.py", "quota-starter/test.py"])
            self.assertIsNone(archive.testzip())

    def test_missing_source_keeps_existing_archive_and_checksum(self):
        target, _ = build_release(self.root)
        sums = target.parent / "SHA256SUMS.txt"
        saved = target.read_bytes(), sums.read_bytes()
        (self.root / "test.py").unlink()
        with self.assertRaises(FileNotFoundError):
            build_release(self.root)
        self.assertEqual(saved, (target.read_bytes(), sums.read_bytes()))

    def test_checksum_replacement_failure_restores_previous_archive(self):
        target, _ = build_release(self.root)
        sums = target.parent / "SHA256SUMS.txt"
        saved = target.read_bytes(), sums.read_bytes()
        (self.root / "app.py").write_text("print('changed')\n")
        replace = Path.replace

        def fail_checksum(source, destination):
            if source.name == "SHA256SUMS.txt":
                raise PermissionError("checksum occupied")
            return replace(source, destination)

        with patch.object(Path, "replace", fail_checksum), self.assertRaises(PermissionError):
            build_release(self.root)
        self.assertEqual(saved, (target.read_bytes(), sums.read_bytes()))
        self.assertEqual(set(target.parent.iterdir()), {target, sums})


if __name__ == "__main__":
    unittest.main()
