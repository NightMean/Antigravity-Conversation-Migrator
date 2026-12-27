import os
import tempfile
import unittest
from pathlib import Path
from antigravity_conversation_migrator.paths import (
    AntigravityPaths,
    canonicalize_workspace_uri,
    uri_to_path,
    normalize_workspace_uri,
)

class TestPaths(unittest.TestCase):
    def test_uri_to_path(self):
        for uri, path in (
            ("file:///Q:/Work/My%20App", "q:\\Work\\My App"),
            ("file:///q%3A/Work", "q:\\Work"),
            ("file://server/share/App", "\\\\server\\share\\App"),
            ("file:///srv/app", "/srv/app"),
            ("vscode-remote://ssh/srv/app", ""),
        ):
            with self.subTest(uri=uri):
                self.assertEqual(uri_to_path(uri), path)

    def test_missing_folder_has_one_canonical_uri(self):
        for uri, expected in (
            ("file:///Q:/missing-dir/App", "file:///q:/missing-dir/App"),
            ("file:///q%3A/missing-dir/App/.", "file:///q:/missing-dir/App"),
            ("file:///q:/missing-dir/C# App", "file:///q:/missing-dir/C%23%20App"),
            ("file:///q:/missing-dir/C%23%20App/", "file:///q:/missing-dir/C%23%20App"),
            ("file:///q:/", "file:///q:/"),
            ("file:///missing-dir/app", "file:///missing-dir/app"),
            ("vscode-remote://ssh/srv/a%20b", "vscode-remote://ssh/srv/a%20b"),
        ):
            with self.subTest(uri=uri):
                self.assertEqual(canonicalize_workspace_uri(uri), expected)
                self.assertEqual(canonicalize_workspace_uri(expected), expected)

    def test_existing_folder_resolves_to_itself(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name in ("C", "C# App", "100%25 done", "My-App"):
                (root / name).mkdir()
            for name in ("C", "C# App", "100%25 done", "My-App"):
                with self.subTest(name=name):
                    canonical = canonicalize_workspace_uri((root / name).as_uri())
                    self.assertEqual(canonicalize_workspace_uri(canonical), canonical)
                    self.assertEqual(os.path.normcase(uri_to_path(canonical)), os.path.normcase(root / name))

            variant = canonicalize_workspace_uri((root / "my_app").as_uri())
            self.assertTrue(variant.endswith("/My-App"), variant)

    def test_normalize_workspace_uri(self):
        for uri in ("file:///q%3A/missing-dir/My-App", "file:///Q:/missing-dir/My-App/"):
            self.assertEqual(normalize_workspace_uri(uri), "file:///q:/missing-dir/my-app")

    def test_paths_detection_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = AntigravityPaths(tmp, tmp, tmp).get_detection_summary()
        self.assertFalse(summary["ide"]["detected"])
        self.assertFalse(summary["ag2"]["detected"])

if __name__ == "__main__":
    unittest.main()
