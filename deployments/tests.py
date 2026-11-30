import json
import tempfile
import uuid

from pathlib import Path
from types import SimpleNamespace

from django.test import SimpleTestCase

from deployments.adapters.base import DeploymentConfigurationError
from deployments.adapters.local_filesystem import LocalFilesystemAdapter


class LocalFilesystemHealthCheckTests(SimpleTestCase):
    """роверка реального запуска приложения в активном релизе."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory(
            prefix="deployment-healthcheck-"
        )
        self.addCleanup(self.temp_dir.cleanup)

        self.root = Path(self.temp_dir.name)
        self.releases_root = self.root / "releases"
        self.releases_root.mkdir()

        self.target_id = uuid.uuid4()

    def write_json(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(data, ensure_ascii=False),
            encoding="utf-8",
        )

    def build_adapter(
        self,
        *,
        version="1.0.0",
        entrypoint="application/main.py",
        script=None,
        timeout=10,
    ):
        release_id = "rel-" + uuid.uuid4().hex
        release_path = self.releases_root / release_id
        application_dir = release_path / "application"
        application_dir.mkdir(parents=True)

        self.write_json(
            self.root / "current.json",
            {
                "schema_version": 1,
                "release_id": release_id,
                "version": version,
            },
        )

        self.write_json(
            release_path / ".deployment-release.json",
            {
                "target_id": str(self.target_id),
                "release_id": release_id,
                "version": version,
            },
        )

        self.write_json(
            release_path / "manifest.json",
            {
                "name": "Health Check Test Application",
                "version": version,
                "entrypoint": entrypoint,
            },
        )

        # Создаём обычную точку входа.
        main_file = application_dir / "main.py"

        if script is None:
            payload = repr({
                "status": "ok",
                "version": version,
            })
            script = (
                "import json\n"
                f"print(json.dumps({payload}))\n"
            )

        main_file.write_text(script, encoding="utf-8")

        adapter = object.__new__(LocalFilesystemAdapter)
        adapter.target = SimpleNamespace(pk=self.target_id)
        adapter.root = self.root
        adapter.releases_root = self.releases_root
        adapter.current_pointer = self.root / "current.json"
        adapter.healthcheck_file = None
        adapter.healthcheck_timeout_seconds = timeout

        return adapter

    def test_application_starts_successfully(self):
        adapter = self.build_adapter()

        result = adapter.health_check(
            expected_version="1.0.0",
        )

        self.assertTrue(result.ok)
        self.assertEqual(result.version, "1.0.0")
        self.assertIn("запуск приложения успешен", result.message)

    def test_application_wrong_version_is_rejected(self):
        adapter = self.build_adapter(
            script=(
                "import json\n"
                "print(json.dumps({"
                "'status': 'ok', "
                "'version': '9.9.9'"
                "}))\n"
            ),
        )

        result = adapter.health_check(
            expected_version="1.0.0",
        )

        self.assertFalse(result.ok)
        self.assertIn("не совпадает", result.message)

    def test_invalid_json_is_rejected(self):
        adapter = self.build_adapter(
            script="print('this is not JSON')\n",
        )

        result = adapter.health_check()

        self.assertFalse(result.ok)
        self.assertIn("некорректный JSON", result.message)

    def test_application_status_not_ok_is_rejected(self):
        adapter = self.build_adapter(
            script=(
                "import json\n"
                "print(json.dumps({"
                "'status': 'error', "
                "'version': '1.0.0'"
                "}))\n"
            ),
        )

        result = adapter.health_check()

        self.assertFalse(result.ok)
        self.assertIn("status=ok", result.message)

    def test_nonzero_exit_code_is_rejected(self):
        adapter = self.build_adapter(
            script=(
                "import sys\n"
                "print('Application failed')\n"
                "sys.exit(7)\n"
            ),
        )

        result = adapter.health_check()

        self.assertFalse(result.ok)
        self.assertIn("кодом 7", result.message)

    def test_application_timeout_is_handled(self):
        adapter = self.build_adapter(
            script=(
                "import time\n"
                "time.sleep(2)\n"
                "print('{}')\n"
            ),
            timeout=0.2,
        )

        result = adapter.health_check()

        self.assertFalse(result.ok)
        self.assertIn("не завершило", result.message)

    def test_unsafe_entrypoint_is_rejected(self):
        adapter = self.build_adapter(
            entrypoint="../outside.py",
        )

        result = adapter.health_check()

        self.assertFalse(result.ok)
        self.assertIn("небезопасный путь", result.message)

    def test_default_timeout_is_ten_seconds(self):
        adapter = object.__new__(LocalFilesystemAdapter)
        adapter.config = {}

        self.assertEqual(
            adapter._load_healthcheck_timeout(),
            10.0,
        )

    def test_invalid_timeout_configuration_is_rejected(self):
        adapter = object.__new__(LocalFilesystemAdapter)

        invalid_values = [
            0,
            -1,
            61,
            True,
            "10",
        ]

        for value in invalid_values:
            with self.subTest(value=value):
                adapter.config = {
                    "healthcheck_timeout_seconds": value,
                }

                with self.assertRaises(
                    DeploymentConfigurationError
                ):
                    adapter._load_healthcheck_timeout()
from io import BytesIO
from unittest.mock import patch
import zipfile

from deployments.adapters.base import (
    DeploymentAdapterError,
    PackagePreflight,
)


class LocalFilesystemDeployFailureTests(SimpleTestCase):
    """спытания отказов локального развёртывания."""

    def setUp(self):
        import json
        import tempfile
        import uuid

        self.temp_dir = tempfile.TemporaryDirectory(
            prefix="deploy-failure-"
        )
        self.addCleanup(self.temp_dir.cleanup)

        self.root = Path(self.temp_dir.name)
        self.releases_root = self.root / "releases"
        self.releases_root.mkdir()

        self.target_id = uuid.uuid4()

        self.old_release_id = "rel-" + uuid.uuid4().hex
        self.old_release_path = (
            self.releases_root / self.old_release_id
        )
        self.old_release_path.mkdir()

        self.old_version = "1.0.0"
        self.new_version = "2.0.0"

        (self.old_release_path / "manifest.json").write_text(
            json.dumps({"version": self.old_version}),
            encoding="utf-8",
        )

        (self.old_release_path / ".deployment-release.json").write_text(
            json.dumps({
                "schema_version": 1,
                "target_id": str(self.target_id),
                "release_id": self.old_release_id,
                "version": self.old_version,
            }),
            encoding="utf-8",
        )

        self.current_pointer = self.root / "current.json"
        self.write_pointer(
            self.old_release_id,
            self.old_version,
        )

        self.adapter = object.__new__(LocalFilesystemAdapter)
        self.adapter.target = SimpleNamespace(pk=self.target_id)
        self.adapter.root = self.root
        self.adapter.releases_root = self.releases_root
        self.adapter.current_pointer = self.current_pointer
        self.adapter.healthcheck_file = None
        self.adapter.healthcheck_timeout_seconds = 10.0
        self.adapter.archive_limits = {
            "max_entries": 5000,
            "max_total_size": 1024 * 1024 * 1024,
            "max_file_size": 256 * 1024 * 1024,
            "max_compression_ratio": 200,
            "max_manifest_size": 65536,
        }

        self.package_bytes = self.make_package()

        self.adapter.preflight_package = lambda ticket: PackagePreflight(
            version=self.new_version,
            sha256="0" * 64,
            size_bytes=len(self.package_bytes),
            file_count=1,
            uncompressed_size_bytes=100,
        )

        self.ticket = SimpleNamespace(
            deployment_target_id=self.target_id,
            target_version=self.new_version,
            expected_sha256="",
            package_file=SimpleNamespace(
                open=lambda mode="rb": BytesIO(self.package_bytes)
            ),
        )

    def write_pointer(self, release_id, version):
        import json

        self.current_pointer.write_text(
            json.dumps({
                "schema_version": 1,
                "release_id": release_id,
                "version": version,
            }),
            encoding="utf-8",
        )

    @staticmethod
    def make_package():
        import json

        buffer = BytesIO()

        with zipfile.ZipFile(
            buffer,
            "w",
            compression=zipfile.ZIP_DEFLATED,
        ) as archive:
            archive.writestr(
                "manifest.json",
                json.dumps({"version": "2.0.0"}),
            )
            archive.writestr(
                "application/main.py",
                "print('deployment test')",
            )

        return buffer.getvalue()

    def read_current_pointer(self):
        import json

        return json.loads(
            self.current_pointer.read_text(encoding="utf-8")
        )

    def release_directories(self):
        return [
            path
            for path in self.releases_root.iterdir()
            if path.is_dir() and not path.name.startswith(".")
        ]

    def test_successful_deployment_switches_active_version(self):
        result = self.adapter.deploy(self.ticket)

        current = self.read_current_pointer()

        self.assertEqual(result.version, self.new_version)
        self.assertEqual(
            current["version"],
            self.new_version,
        )
        self.assertEqual(
            current["release_id"],
            result.release_id,
        )
        self.assertEqual(len(self.release_directories()), 2)

    def test_extraction_failure_preserves_previous_version(self):
        with patch.object(
            self.adapter,
            "_extract_archive",
            side_effect=DeploymentAdapterError(
                "Injected extraction failure"
            ),
        ):
            with self.assertRaises(DeploymentAdapterError):
                self.adapter.deploy(self.ticket)

        current = self.read_current_pointer()

        self.assertEqual(
            current["release_id"],
            self.old_release_id,
        )
        self.assertEqual(
            current["version"],
            self.old_version,
        )
        self.assertEqual(len(self.release_directories()), 1)

        staging = list(
            self.releases_root.glob(".staging-*")
        )
        self.assertEqual(staging, [])

    def test_pointer_failure_cleans_unpublished_release(self):
        with patch.object(
            self.adapter,
            "_write_current_pointer",
            side_effect=DeploymentAdapterError(
                "Injected pointer failure"
            ),
        ):
            with self.assertRaises(DeploymentAdapterError):
                self.adapter.deploy(self.ticket)

        current = self.read_current_pointer()

        self.assertEqual(
            current["release_id"],
            self.old_release_id,
        )
        self.assertEqual(
            current["version"],
            self.old_version,
        )

        # еопубликованный релиз не должен оставаться на диске.
        self.assertEqual(len(self.release_directories()), 1)

    def test_inspection_failure_restores_previous_pointer(self):
        wrong_inspection = SimpleNamespace(
            installed=True,
            release_id="rel-" + uuid.uuid4().hex,
            current_version=self.new_version,
        )

        with patch.object(
            self.adapter,
            "inspect",
            return_value=wrong_inspection,
        ):
            with self.assertRaises(DeploymentAdapterError):
                self.adapter.deploy(self.ticket)

        current = self.read_current_pointer()

        # ри ошибке внутренней проверки возвращаем исходный релиз.
        self.assertEqual(
            current["release_id"],
            self.old_release_id,
        )
        self.assertEqual(
            current["version"],
            self.old_version,
        )

        self.assertEqual(len(self.release_directories()), 1)
from django.core.files.base import ContentFile


class LocalFilesystemRestoreFailureTests(SimpleTestCase):
    """Испытания отказов восстановления из резервной копии."""

    def setUp(self):
        import json
        import tempfile
        import uuid

        self.temp_dir = tempfile.TemporaryDirectory(
            prefix="restore-failure-"
        )
        self.addCleanup(self.temp_dir.cleanup)

        self.root = Path(self.temp_dir.name)
        self.releases_root = self.root / "releases"
        self.releases_root.mkdir()

        self.target_id = uuid.uuid4()

        self.active_version = "2.0.0"
        self.backup_version = "1.0.0"

        self.active_release_id = "rel-" + uuid.uuid4().hex
        active_release = self.releases_root / self.active_release_id
        active_release.mkdir()

        (active_release / "manifest.json").write_text(
            json.dumps({"version": self.active_version}),
            encoding="utf-8",
        )

        (active_release / ".deployment-release.json").write_text(
            json.dumps({
                "schema_version": 1,
                "target_id": str(self.target_id),
                "release_id": self.active_release_id,
                "version": self.active_version,
            }),
            encoding="utf-8",
        )

        self.current_pointer = self.root / "current.json"
        self.write_pointer(
            self.active_release_id,
            self.active_version,
        )

        self.adapter = object.__new__(LocalFilesystemAdapter)
        self.adapter.target = SimpleNamespace(pk=self.target_id)
        self.adapter.root = self.root
        self.adapter.releases_root = self.releases_root
        self.adapter.current_pointer = self.current_pointer
        self.adapter.healthcheck_file = None
        self.adapter.healthcheck_timeout_seconds = 10.0
        self.adapter.archive_limits = {
            "max_entries": 5000,
            "max_total_size": 1024 * 1024 * 1024,
            "max_file_size": 256 * 1024 * 1024,
            "max_compression_ratio": 200,
            "max_manifest_size": 65536,
        }

        backup_buffer = BytesIO()

        backup_metadata = {
            "schema_version": self.adapter.BACKUP_SCHEMA_VERSION,
            "target_id": str(self.target_id),
            "version": self.backup_version,
        }

        with zipfile.ZipFile(
            backup_buffer,
            "w",
            compression=zipfile.ZIP_DEFLATED,
        ) as archive:
            archive.writestr(
                "manifest.json",
                json.dumps({
                    "name": "Restore Test Application",
                    "version": self.backup_version,
                }),
            )
            archive.writestr(
                "application/main.py",
                "print('restored application')",
            )
            archive.writestr(
                self.adapter.BACKUP_METADATA_NAME,
                json.dumps(backup_metadata),
            )

        self.backup = SimpleNamespace(
            is_usable=True,
            operation=SimpleNamespace(
                change_ticket=SimpleNamespace(
                    deployment_target_id=self.target_id,
                ),
            ),
            file=ContentFile(
                backup_buffer.getvalue(),
                name="test-backup.zip",
            ),
        )

        self.actor = SimpleNamespace(
            pk=uuid.uuid4(),
        )

    def write_pointer(self, release_id, version):
        import json

        self.current_pointer.write_text(
            json.dumps({
                "schema_version": 1,
                "release_id": release_id,
                "version": version,
            }),
            encoding="utf-8",
        )

    def read_current_pointer(self):
        import json

        return json.loads(
            self.current_pointer.read_text(encoding="utf-8")
        )

    def release_directories(self):
        return [
            path
            for path in self.releases_root.iterdir()
            if path.is_dir() and not path.name.startswith(".")
        ]

    def run_restore(self):
        from unittest.mock import patch

        with patch(
            "deployments.adapters.local_filesystem.verify_backup",
            return_value=self.backup,
        ):
            return self.adapter.restore(
                backup_id="test-backup-id",
                actor=self.actor,
            )

    def test_successful_restore_switches_active_version(self):
        result = self.run_restore()

        current = self.read_current_pointer()

        self.assertEqual(result.version, self.backup_version)
        self.assertEqual(
            current["version"],
            self.backup_version,
        )
        self.assertEqual(
            current["release_id"],
            result.release_id,
        )
        self.assertEqual(len(self.release_directories()), 2)

        inspection = self.adapter.inspect()

        self.assertTrue(inspection.installed)
        self.assertEqual(
            inspection.current_version,
            self.backup_version,
        )

    def test_extraction_failure_preserves_active_version(self):
        from unittest.mock import patch

        with patch.object(
            self.adapter,
            "_extract_archive",
            side_effect=DeploymentAdapterError(
                "Injected restore extraction failure"
            ),
        ):
            with self.assertRaises(DeploymentAdapterError):
                self.run_restore()

        current = self.read_current_pointer()

        self.assertEqual(
            current["release_id"],
            self.active_release_id,
        )
        self.assertEqual(
            current["version"],
            self.active_version,
        )
        self.assertEqual(len(self.release_directories()), 1)

        staging = list(
            self.releases_root.glob(".restore-*")
        )
        self.assertEqual(staging, [])

    def test_pointer_failure_cleans_unpublished_release(self):
        from unittest.mock import patch

        with patch.object(
            self.adapter,
            "_write_current_pointer",
            side_effect=DeploymentAdapterError(
                "Injected restore pointer failure"
            ),
        ):
            with self.assertRaises(DeploymentAdapterError):
                self.run_restore()

        current = self.read_current_pointer()

        self.assertEqual(
            current["release_id"],
            self.active_release_id,
        )
        self.assertEqual(
            current["version"],
            self.active_version,
        )

        self.assertEqual(len(self.release_directories()), 1)

    def test_inspection_failure_restores_previous_pointer(self):
        wrong_inspection = SimpleNamespace(
            installed=True,
            release_id="rel-" + uuid.uuid4().hex,
            current_version=self.backup_version,
        )

        with patch.object(
            self.adapter,
            "inspect",
            return_value=wrong_inspection,
        ):
            with self.assertRaises(DeploymentAdapterError):
                self.run_restore()

        current = self.read_current_pointer()

        self.assertEqual(
            current["release_id"],
            self.active_release_id,
        )
        self.assertEqual(
            current["version"],
            self.active_version,
        )

        self.assertEqual(len(self.release_directories()), 1)