import tempfile
import unittest
from pathlib import Path

from backend.services import docker_deploy_service, local_mcp_service, quality_analyst_service


class _FakeDirEntry:
    def __init__(self, path: Path) -> None:
        stat_result = path.stat()
        self.filename = path.name
        self.st_mode = stat_result.st_mode


class _FakeSFTP:
    def stat(self, path: str):
        return Path(path).stat()

    def listdir_attr(self, path: str):
        return [_FakeDirEntry(child) for child in Path(path).iterdir()]

    def open(self, path: str, mode: str = "rb"):
        return open(path, mode)


class ScaffoldNormalizationTests(unittest.TestCase):
    def test_preserves_backend_paths_and_frontend_src(self) -> None:
        root, directories, files = local_mcp_service._normalize_scaffold_input(
            {
                "root": "demo",
                "files": [
                    {"path": "backend/routes/auth.py", "content": "pass\n"},
                    {"path": "src/App.jsx", "content": "export default function App() {}\n"},
                    {"path": "package.json", "content": "{}\n"},
                ],
            }
        )

        self.assertEqual(root, "demo")
        normalized_paths = {entry["path"] for entry in files}
        self.assertIn("backend/routes/auth.py", normalized_paths)
        self.assertIn("frontend/src/App.jsx", normalized_paths)
        self.assertIn("frontend/package.json", normalized_paths)
        self.assertIn("backend", directories)
        self.assertIn("frontend", directories)

    def test_adds_missing_frontend_placeholder(self) -> None:
        _, directories, files = local_mcp_service._normalize_scaffold_input(
            {
                "files": [
                    {"path": "main.py", "content": "from fastapi import FastAPI\napp = FastAPI()\n"},
                ]
            }
        )

        normalized_paths = {entry["path"] for entry in files}
        self.assertIn("backend/main.py", normalized_paths)
        self.assertIn("frontend/.gitkeep", normalized_paths)
        self.assertIn("backend", directories)
        self.assertIn("frontend", directories)

    def test_strips_redundant_project_wrapper_directory(self) -> None:
        _, directories, files = local_mcp_service._normalize_scaffold_input(
            {
                "root": "demo-app",
                "files": [
                    {"path": "demo-app/backend/main.py", "content": "from fastapi import FastAPI\napp = FastAPI()\n"},
                    {"path": "demo-app/frontend/src/App.jsx", "content": "export default function App() { return null; }\n"},
                    {"path": "demo-app/frontend/package.json", "content": "{}\n"},
                ],
                "directories": ["demo-app/backend/routes", "demo-app/frontend/src"],
            }
        )

        normalized_paths = {entry["path"] for entry in files}
        self.assertIn("backend/main.py", normalized_paths)
        self.assertIn("frontend/src/App.jsx", normalized_paths)
        self.assertIn("frontend/package.json", normalized_paths)
        self.assertNotIn("demo-app/backend/main.py", normalized_paths)
        self.assertIn("backend/routes", directories)
        self.assertIn("frontend/src", directories)


class DeployModuleValidationTests(unittest.TestCase):
    def test_namespace_package_directory_counts_as_importable(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            backend_dir = root / "backend"
            routers_dir = backend_dir / "routers"
            routers_dir.mkdir(parents=True)
            (backend_dir / "main.py").write_text(
                "from .routers.auth import router\nfrom fastapi import FastAPI\napp = FastAPI()\n",
                encoding="utf-8",
            )
            (routers_dir / "auth.py").write_text("router = object()\n", encoding="utf-8")

            sftp = _FakeSFTP()
            issues = docker_deploy_service._module_structure_issues(sftp, temp_dir, "backend.main")
            resolved_module, autocorrected, error = docker_deploy_service._resolve_fastapi_module(
                sftp,
                temp_dir,
                "backend.main:app",
            )

            self.assertEqual(issues, [])
            self.assertEqual(resolved_module, "backend.main:app")
            self.assertFalse(autocorrected)
            self.assertIsNone(error)

    def test_runtime_hints_ignore_repository_dockerfile(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "Dockerfile").write_text(
                'CMD ["uvicorn", "backend.entrypoint:app", "--host", "0.0.0.0", "--port", "8000"]\n',
                encoding="utf-8",
            )
            (root / "docker-compose.yml").write_text(
                "services:\n  app:\n    command: uvicorn backend.main:app --host 0.0.0.0 --port 8000\n",
                encoding="utf-8",
            )

            sftp = _FakeSFTP()
            hints = docker_deploy_service._extract_runtime_module_hints(sftp, temp_dir)

            self.assertIn("backend.main:app", hints)
            self.assertNotIn("backend.entrypoint:app", hints)

    def test_collect_candidates_prefers_richer_module_over_stub_main(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            backend_dir = root / "backend"
            backend_dir.mkdir(parents=True)

            (backend_dir / "main.py").write_text(
                "from fastapi import FastAPI\napp = FastAPI()\n# stub\n",
                encoding="utf-8",
            )
            (backend_dir / "app.py").write_text(
                "from fastapi import FastAPI\n"
                "app = FastAPI()\n"
                "@app.get('/health')\n"
                "def health():\n"
                "    return {'ok': True}\n",
                encoding="utf-8",
            )

            sftp = _FakeSFTP()
            candidates = docker_deploy_service._collect_fastapi_module_candidates(sftp, temp_dir)

            self.assertTrue(candidates)
            self.assertEqual(candidates[0], "backend.app:app")

    def test_detect_pythonpath_entries_includes_backend_for_backend_module(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            backend_dir = root / "backend"
            backend_dir.mkdir(parents=True)
            (backend_dir / "main.py").write_text("import models\n", encoding="utf-8")
            (backend_dir / "models.py").write_text("VALUE = 1\n", encoding="utf-8")

            sftp = _FakeSFTP()
            entries = docker_deploy_service._detect_pythonpath_entries(
                sftp,
                temp_dir,
                "backend.main:app",
            )

            self.assertIn("/app", entries)
            self.assertIn("/app/backend", entries)

    def test_render_dockerfile_sets_pythonpath(self) -> None:
        dockerfile = docker_deploy_service._render_dockerfile(
            fastapi_module="backend.main:app",
            requirements_file="backend/requirements.txt",
            pythonpath_entries=["/app", "/app/backend"],
        )

        self.assertIn('ENV PYTHONPATH="/app:/app/backend"', dockerfile)

    def test_resolve_effective_project_dir_unwraps_single_nested_repo_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            nested_root = root / "demo-app"
            backend_dir = nested_root / "backend"
            backend_dir.mkdir(parents=True)
            (root / "README.md").write_text("# Demo\n", encoding="utf-8")
            (nested_root / "project-config.json").write_text(
                '{"deployment": {"fastapi_module": "backend.main:app"}}',
                encoding="utf-8",
            )
            (backend_dir / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")

            sftp = _FakeSFTP()
            effective_dir = docker_deploy_service._resolve_effective_project_dir(sftp, temp_dir)

            self.assertEqual(Path(effective_dir), nested_root)


class QualityAnalystHeuristicTests(unittest.TestCase):
    def test_black_screen_shell_is_flagged(self) -> None:
        looks_broken, reason = quality_analyst_service._looks_like_black_screen_html(
            """
            <html>
                <head><title>Super Mario - Anervea</title></head>
                <body style=\"margin:0;background:#000\">
                    <canvas id=\"game\"></canvas>
                    <script type=\"module\" src=\"/assets/index.js\"></script>
                </body>
            </html>
            """
        )

        self.assertTrue(looks_broken)
        self.assertIn("black", reason.lower())

    def test_non_empty_frontend_html_is_not_flagged(self) -> None:
        looks_broken, reason = quality_analyst_service._looks_like_black_screen_html(
            """
            <html>
                <head><title>Dashboard</title></head>
                <body>
                    <main>
                        <h1>Dashboard</h1>
                        <p>Welcome back</p>
                    </main>
                </body>
            </html>
            """
        )

        self.assertFalse(looks_broken)
        self.assertEqual(reason, "")


if __name__ == "__main__":
    unittest.main()