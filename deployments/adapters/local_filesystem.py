
import hashlib
import json
import os
import shutil
import subprocess
import sys
import stat
import tempfile
import uuid
import zipfile

from datetime import datetime, timezone as datetime_timezone
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from django.conf import settings
from django.core.files import File as DjangoFile
from django.core.files.storage import default_storage
from django.utils import timezone

from backups.models import Backup
from backups.services import create_backup as create_backup_record
from backups.services import verify_backup

from deployments.models import DeploymentAdapterType

from .base import (
    BaseDeploymentAdapter,
    DeploymentActionResult,
    DeploymentAdapterError,
    DeploymentConfigurationError,
    DeploymentInspection,
    HealthCheckResult,
    PackagePreflight,
)


class LocalFilesystemAdapter(BaseDeploymentAdapter):
    """
    Адаптер развёртывания программного обеспечения
    в локальной файловой песочнице.

    Структура каталога целевого окружения:

        target/
            current.json
            releases/
                rel-<uuid>/
                    manifest.json
                    .deployment-release.json
                    application/
                        ...

    current.json указывает на активную версию.

    Резервные копии хранятся отдельно через существующую
    модель Backup и backups.services.create_backup().
    """

    POINTER_SCHEMA_VERSION = 1
    RELEASE_SCHEMA_VERSION = 1
    BACKUP_SCHEMA_VERSION = 1

    RELEASE_ID_PREFIX = "rel-"

    CURRENT_POINTER_NAME = "current.json"
    RELEASES_DIR_NAME = "releases"
    RELEASE_METADATA_NAME = ".deployment-release.json"
    BACKUP_METADATA_NAME = "__deployment_backup__.json"
    MANIFEST_NAME = "manifest.json"

    CHUNK_SIZE = 1024 * 1024

    def __init__(self, target):
        super().__init__(target)

        if target.adapter_type != DeploymentAdapterType.LOCAL_FILESYSTEM:
            raise DeploymentConfigurationError(
                "Для этого адаптера целевой объект должен иметь "
                "тип LOCAL_FILESYSTEM."
            )

        if not target.is_configured:
            raise DeploymentConfigurationError(
                "Целевое окружение не настроено."
            )

        self.config = self._load_target_config()
        self.root = self._resolve_target_root()

        self.releases_root = self.root / self.RELEASES_DIR_NAME
        self.current_pointer = self.root / self.CURRENT_POINTER_NAME

        self.healthcheck_file = self._load_healthcheck_file()
        self.healthcheck_timeout_seconds = self._load_healthcheck_timeout()
        self.archive_limits = self._load_archive_limits()

        self._check_backup_storage_location()

    # ==========================================================
    # Конфигурация и проверка путей
    # ==========================================================

    def _load_target_config(self) -> dict[str, Any]:
        targets = getattr(settings, "DEPLOYMENT_TARGETS", {})

        if not isinstance(targets, dict):
            raise DeploymentConfigurationError(
                "DEPLOYMENT_TARGETS должен быть словарём."
            )

        config = targets.get(self.target.config_key)

        if not isinstance(config, dict):
            raise DeploymentConfigurationError(
                f"В настройках Django отсутствует конфигурация "
                f"целевого окружения '{self.target.config_key}'."
            )

        if "root" not in config:
            raise DeploymentConfigurationError(
                "В конфигурации целевого окружения не указан root."
            )

        return config

    def _resolve_target_root(self) -> Path:
        sandbox_value = getattr(
            settings,
            "DEPLOYMENT_SANDBOX_ROOT",
            None,
        )

        if sandbox_value is None:
            raise DeploymentConfigurationError(
                "В настройках не задан DEPLOYMENT_SANDBOX_ROOT."
            )

        try:
            sandbox_root = Path(sandbox_value).resolve()
            target_root = Path(self.config["root"]).resolve()
        except (TypeError, ValueError, OSError) as exc:
            raise DeploymentConfigurationError(
                "Некорректный путь к песочнице или целевому окружению."
            ) from exc

        # Запрещаем использовать сам корень песочницы
        # в качестве корня отдельного целевого окружения.
        if target_root == sandbox_root:
            raise DeploymentConfigurationError(
                "Корень целевого окружения не может совпадать "
                "с корнем всей песочницы."
            )

        # Целевой каталог обязан находиться внутри песочницы.
        if sandbox_root not in target_root.parents:
            raise DeploymentConfigurationError(
                "Целевой каталог находится за пределами "
                "DEPLOYMENT_SANDBOX_ROOT."
            )

        return target_root

    @staticmethod
    def _paths_overlap(first: Path, second: Path) -> bool:
        first = first.resolve()
        second = second.resolve()

        return (
            first == second
            or first in second.parents
            or second in first.parents
        )

    def _check_backup_storage_location(self) -> None:
        """
        Проверяет, что резервные копии не будут храниться
        внутри каталога устанавливаемого приложения.
        """

        try:
            backup_storage_root = Path(
                default_storage.path("backups")
            ).resolve()
        except (NotImplementedError, AttributeError):
            # Для удалённого хранилища локальный путь неизвестен.
            return

        if self._paths_overlap(self.root, backup_storage_root):
            raise DeploymentConfigurationError(
                "Хранилище резервных копий пересекается "
                "с каталогом целевого окружения. "
                "Разместите MEDIA_ROOT отдельно от песочницы."
            )

    def _load_healthcheck_file(self) -> str | None:
        value = self.config.get("healthcheck_file")

        if not value:
            return None

        try:
            return self._validate_relative_path(str(value))
        except ValueError as exc:
            raise DeploymentConfigurationError(
                "Некорректный healthcheck_file в конфигурации."
            ) from exc

    def _load_healthcheck_timeout(self) -> float:
        value = self.config.get("healthcheck_timeout_seconds", 10)

        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise DeploymentConfigurationError(
                "healthcheck_timeout_seconds ?????? ???? ??????."
            )

        if not 0.1 <= value <= 60:
            raise DeploymentConfigurationError(
                "????-??? Health Check ?????? ???? ?? 0.1 ?? 60 ??????."
            )

        return float(value)

    def _load_archive_limits(self) -> dict[str, int]:
        defaults = {
            "max_entries": 5000,
            "max_total_size": 1024 * 1024 * 1024,
            "max_file_size": 256 * 1024 * 1024,
            "max_compression_ratio": 200,
            "max_manifest_size": 65536,
        }

        configured = getattr(
            settings,
            "DEPLOYMENT_ARCHIVE_LIMITS",
            {},
        )

        if not isinstance(configured, dict):
            raise DeploymentConfigurationError(
                "DEPLOYMENT_ARCHIVE_LIMITS должен быть словарём."
            )

        result = defaults.copy()

        for key in defaults:
            if key in configured:
                value = configured[key]

                if isinstance(value, bool) or not isinstance(value, int):
                    raise DeploymentConfigurationError(
                        f"Некорректное значение ограничения архива: {key}."
                    )

                if value <= 0:
                    raise DeploymentConfigurationError(
                        f"Ограничение архива {key} должно быть больше нуля."
                    )

                result[key] = value

        return result

    # ==========================================================
    # Безопасная работа с именами файлов из ZIP
    # ==========================================================

    @staticmethod
    def _validate_relative_path(value: str) -> str:
        """
        Проверяет относительный путь.

        Не допускает абсолютные пути, .., Windows-диски,
        обратные слеши и недопустимые для Windows имена.
        """

        if not value or "\x00" in value:
            raise ValueError("Пустой путь или NUL-символ.")

        if "\\" in value:
            raise ValueError("Обратные слеши запрещены.")

        if value.startswith("/"):
            raise ValueError("Абсолютный путь запрещён.")

        windows_path = PureWindowsPath(value)

        if windows_path.drive or windows_path.root:
            raise ValueError("Windows-диски и корневые пути запрещены.")

        parts = value.split("/")

        if any(part in ("", ".", "..") for part in parts):
            raise ValueError("Недопустимый компонент пути.")

        forbidden_chars = set('<>:"|?*')

        reserved_names = {
            "CON",
            "PRN",
            "AUX",
            "NUL",
            *{f"COM{i}" for i in range(1, 10)},
            *{f"LPT{i}" for i in range(1, 10)},
        }

        for part in parts:
            if part.endswith((" ", ".")):
                raise ValueError(
                    "Имя файла не может заканчиваться пробелом или точкой."
                )

            if any(ord(char) < 32 for char in part):
                raise ValueError("Управляющие символы запрещены.")

            if any(char in forbidden_chars for char in part):
                raise ValueError("Имя содержит недопустимые символы.")

            device_name = part.split(".")[0].upper()

            if device_name in reserved_names:
                raise ValueError("Недопустимое системное имя файла.")

        return "/".join(parts)

    def _validate_archive(
        self,
        archive: zipfile.ZipFile,
        *,
        expected_version: str | None = None,
        require_backup_metadata: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """
        Проверяет структуру ZIP до распаковки.

        Проверяются:
        - количество записей;
        - размер распакованных данных;
        - размер отдельных файлов;
        - коэффициент сжатия;
        - CRC;
        - дубли имён;
        - traversal и абсолютные пути;
        - символические ссылки и специальные файлы;
        - manifest.json;
        - metadata резервной копии, если она требуется.
        """

        infos = archive.infolist()

        if not infos:
            raise DeploymentAdapterError(
                "ZIP-архив пуст."
            )

        if len(infos) > self.archive_limits["max_entries"]:
            raise DeploymentAdapterError(
                "В архиве слишком много файлов и каталогов."
            )

        seen_names: set[str] = set()
        file_names: set[str] = set()

        total_size = 0
        regular_file_count = 0

        manifest_info = None
        backup_metadata_info = None

        for info in infos:
            raw_name = info.filename

            is_directory = info.is_dir()
            normalized_raw = raw_name[:-1] if is_directory else raw_name

            try:
                safe_name = self._validate_relative_path(normalized_raw)
            except ValueError as exc:
                raise DeploymentAdapterError(
                    f"В архиве обнаружен небезопасный путь: {raw_name!r}."
                ) from exc

            name_key = safe_name.casefold()

            if name_key in seen_names:
                raise DeploymentAdapterError(
                    f"В архиве есть повторяющиеся имена: {raw_name!r}."
                )

            seen_names.add(name_key)

            # Проверка Unix-атрибутов ZIP.
            unix_mode = (info.external_attr >> 16) & 0xFFFF
            file_type = stat.S_IFMT(unix_mode)

            if file_type == stat.S_IFLNK:
                raise DeploymentAdapterError(
                    f"Символические ссылки запрещены: {raw_name!r}."
                )

            if file_type not in (
                0,
                stat.S_IFREG,
                stat.S_IFDIR,
            ):
                raise DeploymentAdapterError(
                    f"Специальные типы файлов запрещены: {raw_name!r}."
                )

            if file_type == stat.S_IFDIR and not is_directory:
                raise DeploymentAdapterError(
                    f"Некорректный тип каталога: {raw_name!r}."
                )

            if file_type == stat.S_IFREG and is_directory:
                raise DeploymentAdapterError(
                    f"Некорректный тип файла: {raw_name!r}."
                )

            if info.flag_bits & 0x1:
                raise DeploymentAdapterError(
                    "Зашифрованные ZIP-файлы не поддерживаются."
                )

            if is_directory:
                continue

            regular_file_count += 1

            if info.file_size > self.archive_limits["max_file_size"]:
                raise DeploymentAdapterError(
                    f"Файл слишком большой: {raw_name!r}."
                )

            total_size += info.file_size

            if total_size > self.archive_limits["max_total_size"]:
                raise DeploymentAdapterError(
                    "Общий распакованный размер архива превышает лимит."
                )

            if info.file_size > 0:
                if info.compress_size <= 0:
                    raise DeploymentAdapterError(
                        f"Некорректное сжатие файла: {raw_name!r}."
                    )

                ratio = info.file_size / info.compress_size

                if ratio > self.archive_limits["max_compression_ratio"]:
                    raise DeploymentAdapterError(
                        f"Слишком высокий коэффициент сжатия: {raw_name!r}."
                    )

            file_names.add(name_key)

            if safe_name == self.MANIFEST_NAME:
                manifest_info = info

            if safe_name == self.BACKUP_METADATA_NAME:
                backup_metadata_info = info

            if safe_name == self.RELEASE_METADATA_NAME:
                raise DeploymentAdapterError(
                    "Архив не может содержать служебный файл "
                    ".deployment-release.json."
                )

        if regular_file_count == 0:
            raise DeploymentAdapterError(
                "В архиве нет файлов."
            )

        # Проверяем конфликт вида:
        # файл "application" и одновременно "application/main.py".
        for file_name in file_names:
            parts = file_name.split("/")

            for index in range(1, len(parts)):
                parent = "/".join(parts[:index])

                if parent in file_names:
                    raise DeploymentAdapterError(
                        "В архиве обнаружен конфликт файлов и каталогов."
                    )

        if manifest_info is None:
            raise DeploymentAdapterError(
                "В корне ZIP-архива отсутствует manifest.json."
            )

        if manifest_info.file_size > self.archive_limits["max_manifest_size"]:
            raise DeploymentAdapterError(
                "Файл manifest.json превышает допустимый размер."
            )

        if manifest_info.file_size == 0:
            raise DeploymentAdapterError(
                "Файл manifest.json пуст."
            )

        if require_backup_metadata and backup_metadata_info is None:
            raise DeploymentAdapterError(
                "В архиве отсутствует метадата резервной копии."
            )

        try:
            broken_file = archive.testzip()
        except (
            zipfile.BadZipFile,
            RuntimeError,
            OSError,
            EOFError,
        ) as exc:
            raise DeploymentAdapterError(
                "Не удалось проверить целостность ZIP-архива."
            ) from exc

        if broken_file is not None:
            raise DeploymentAdapterError(
                f"Ошибка CRC при проверке файла {broken_file!r}."
            )

        try:
            manifest_raw = archive.read(manifest_info)
            manifest = json.loads(manifest_raw.decode("utf-8"))
        except (
            UnicodeDecodeError,
            json.JSONDecodeError,
            OSError,
            RuntimeError,
        ) as exc:
            raise DeploymentAdapterError(
                "Не удалось прочитать manifest.json."
            ) from exc

        if not isinstance(manifest, dict):
            raise DeploymentAdapterError(
                "manifest.json должен содержать JSON-объект."
            )

        version = manifest.get("version")

        if not isinstance(version, str) or not version.strip():
            raise DeploymentAdapterError(
                "В manifest.json отсутствует корректное поле version."
            )

        if expected_version is not None and version != str(expected_version):
            raise DeploymentAdapterError(
                f"Версия в архиве ({version}) не совпадает "
                f"с целевой версией ({expected_version})."
            )

        backup_metadata = None

        if backup_metadata_info is not None:
            try:
                metadata_raw = archive.read(backup_metadata_info)

                if len(metadata_raw) > self.archive_limits["max_manifest_size"]:
                    raise DeploymentAdapterError(
                        "Метадата резервной копии слишком большая."
                    )

                backup_metadata = json.loads(
                    metadata_raw.decode("utf-8")
                )
            except (
                UnicodeDecodeError,
                json.JSONDecodeError,
                OSError,
                RuntimeError,
            ) as exc:
                raise DeploymentAdapterError(
                    "Не удалось прочитать метадату резервной копии."
                ) from exc

            if not isinstance(backup_metadata, dict):
                raise DeploymentAdapterError(
                    "Некорректный формат метадаты резервной копии."
                )

        payload_count = sum(
            1
            for info in infos
            if not info.is_dir()
            and info.filename not in (
                self.MANIFEST_NAME,
                self.BACKUP_METADATA_NAME,
            )
        )

        if payload_count == 0:
            raise DeploymentAdapterError(
                "В архиве нет файлов приложения."
            )

        return manifest, backup_metadata

    # ==========================================================
    # Распаковка и служебные файлы
    # ==========================================================

    def _extract_archive(
        self,
        archive: zipfile.ZipFile,
        destination: Path,
        *,
        skip_root_names: set[str] | None = None,
    ) -> None:
        """
        Распаковывает архив вручную.

        zipfile.extract() и extractall() намеренно не используются.
        """

        skip_root_names = {
            name.casefold()
            for name in (skip_root_names or set())
        }

        destination.mkdir(parents=True, exist_ok=True)
        destination_resolved = destination.resolve()

        for info in archive.infolist():
            is_directory = info.is_dir()
            raw_name = info.filename
            normalized_name = raw_name[:-1] if is_directory else raw_name

            safe_name = self._validate_relative_path(normalized_name)

            if "/" not in safe_name and safe_name.casefold() in skip_root_names:
                continue

            parts = PurePosixPath(safe_name).parts
            target_path = destination.joinpath(*parts)

            if not target_path.resolve().is_relative_to(destination_resolved):
                raise DeploymentAdapterError(
                    "Путь распаковки выходит за пределы временного каталога."
                )

            if is_directory:
                target_path.mkdir(parents=True, exist_ok=True)
                continue

            target_path.parent.mkdir(parents=True, exist_ok=True)

            written = 0

            try:
                with archive.open(info, "r") as source:
                    with target_path.open("xb") as destination_file:
                        while True:
                            chunk = source.read(self.CHUNK_SIZE)

                            if not chunk:
                                break

                            written += len(chunk)

                            if written > self.archive_limits["max_file_size"]:
                                raise DeploymentAdapterError(
                                    "Размер распакованного файла превысил лимит."
                                )

                            destination_file.write(chunk)

            except FileExistsError as exc:
                raise DeploymentAdapterError(
                    f"Файл уже существует при распаковке: {safe_name}."
                ) from exc
            except (
                zipfile.BadZipFile,
                RuntimeError,
                OSError,
            ) as exc:
                raise DeploymentAdapterError(
                    f"Ошибка распаковки файла {safe_name}."
                ) from exc

            if written != info.file_size:
                raise DeploymentAdapterError(
                    f"Размер распакованного файла не совпадает "
                    f"с размером в архиве: {safe_name}."
                )

    def _write_json_file(
        self,
        path: Path,
        data: dict[str, Any],
    ) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)

        with path.open("x", encoding="utf-8") as destination:
            json.dump(
                data,
                destination,
                ensure_ascii=False,
                indent=2,
            )
            destination.write("\n")
            destination.flush()
            os.fsync(destination.fileno())

    def _write_current_pointer(
        self,
        *,
        release_id: str,
        version: str,
    ) -> None:
        """
        Атомарно переключает активную версию.

        Сначала создаётся временный JSON, затем os.replace()
        заменяет current.json.
        """

        self.root.mkdir(parents=True, exist_ok=True)

        if self.current_pointer.is_symlink():
            raise DeploymentAdapterError(
                "current.json не должен быть символической ссылкой."
            )

        pointer_data = {
            "schema_version": self.POINTER_SCHEMA_VERSION,
            "release_id": release_id,
            "version": version,
            "updated_at": timezone.now().isoformat(),
        }

        temporary_path = self.root / f".current-{uuid.uuid4().hex}.tmp"

        try:
            with temporary_path.open("x", encoding="utf-8") as destination:
                json.dump(
                    pointer_data,
                    destination,
                    ensure_ascii=False,
                    indent=2,
                )
                destination.write("\n")
                destination.flush()
                os.fsync(destination.fileno())

            os.replace(temporary_path, self.current_pointer)

        except OSError as exc:
            raise DeploymentAdapterError(
                "Не удалось переключить активную версию приложения."
            ) from exc

        finally:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _write_release_metadata(
        self,
        release_path: Path,
        *,
        release_id: str,
        version: str,
    ) -> None:
        metadata = {
            "schema_version": self.RELEASE_SCHEMA_VERSION,
            "target_id": str(self.target.pk),
            "release_id": release_id,
            "version": version,
            "created_at": timezone.now().isoformat(),
        }

        self._write_json_file(
            release_path / self.RELEASE_METADATA_NAME,
            metadata,
        )

    # ==========================================================
    # Чтение активной версии
    # ==========================================================

    @staticmethod
    def _read_json_file(path: Path) -> dict[str, Any]:
        if path.is_symlink() or not path.is_file():
            raise DeploymentAdapterError(
                f"Ожидаемый служебный файл отсутствует: {path.name}."
            )

        try:
            with path.open("r", encoding="utf-8") as source:
                data = json.load(source)
        except (
            OSError,
            UnicodeDecodeError,
            json.JSONDecodeError,
        ) as exc:
            raise DeploymentAdapterError(
                f"Не удалось прочитать служебный файл {path.name}."
            ) from exc

        if not isinstance(data, dict):
            raise DeploymentAdapterError(
                f"Некорректный формат файла {path.name}."
            )

        return data

    def _get_current_release(self) -> tuple[dict[str, Any], Path] | None:
        if not self.current_pointer.exists():
            return None

        if self.current_pointer.is_symlink():
            raise DeploymentAdapterError(
                "current.json не должен быть символической ссылкой."
            )

        pointer = self._read_json_file(self.current_pointer)

        if pointer.get("schema_version") != self.POINTER_SCHEMA_VERSION:
            raise DeploymentAdapterError(
                "Неподдерживаемая версия формата current.json."
            )

        release_id = pointer.get("release_id")

        if (
            not isinstance(release_id, str)
            or not release_id.startswith(self.RELEASE_ID_PREFIX)
            or len(release_id) != len(self.RELEASE_ID_PREFIX) + 32
        ):
            raise DeploymentAdapterError(
                "В current.json указан некорректный release_id."
            )

        release_suffix = release_id[len(self.RELEASE_ID_PREFIX):]

        if any(char not in "0123456789abcdef" for char in release_suffix):
            raise DeploymentAdapterError(
                "В current.json указан некорректный release_id."
            )

        release_path = self.releases_root / release_id

        if release_path.is_symlink() or not release_path.is_dir():
            raise DeploymentAdapterError(
                "Каталог активной версии отсутствует или недоступен."
            )

        if release_path.resolve().parent != self.releases_root.resolve():
            raise DeploymentAdapterError(
                "Каталог активной версии находится вне releases."
            )

        release_metadata = self._read_json_file(
            release_path / self.RELEASE_METADATA_NAME
        )

        if release_metadata.get("target_id") != str(self.target.pk):
            raise DeploymentAdapterError(
                "Активная версия относится к другому целевому окружению."
            )

        if release_metadata.get("release_id") != release_id:
            raise DeploymentAdapterError(
                "Идентификатор активной версии не совпадает с метаданными."
            )

        manifest = self._read_json_file(
            release_path / self.MANIFEST_NAME
        )

        version = manifest.get("version")

        if not isinstance(version, str) or not version.strip():
            raise DeploymentAdapterError(
                "В manifest.json активной версии отсутствует version."
            )

        if (
            release_metadata.get("version") != version
            or pointer.get("version") != version
        ):
            raise DeploymentAdapterError(
                "Версия приложения не совпадает в служебных файлах."
            )

        return pointer, release_path

    # ==========================================================
    # Контракт BaseDeploymentAdapter: inspect
    # ==========================================================

    def inspect(self) -> DeploymentInspection:
        current = self._get_current_release()

        if current is None:
            return DeploymentInspection(
                target_id=str(self.target.pk),
                installed=False,
                current_version=None,
                release_id=None,
                release_path=None,
                message="В целевом окружении пока нет установленной версии.",
                details={
                    "root": str(self.root),
                    "adapter": "LOCAL_FILESYSTEM",
                },
            )

        pointer, release_path = current

        return DeploymentInspection(
            target_id=str(self.target.pk),
            installed=True,
            current_version=pointer["version"],
            release_id=pointer["release_id"],
            release_path=str(release_path),
            message="Активная версия найдена и прошла проверку метаданных.",
            details={
                "root": str(self.root),
                "release_id": pointer["release_id"],
                "adapter": "LOCAL_FILESYSTEM",
            },
        )

    # ==========================================================
    # Контракт BaseDeploymentAdapter: preflight_package
    # ==========================================================

    def preflight_package(self, ticket) -> PackagePreflight:
        if ticket.deployment_target_id != self.target.pk:
            raise DeploymentAdapterError(
                "Пакет заявки относится к другому целевому окружению."
            )

        package = ticket.package_file

        if not package or not package.name:
            raise DeploymentAdapterError(
                "В заявке отсутствует файл установочного пакета."
            )

        digest = hashlib.sha256()
        package_size = 0

        try:
            with package.open("rb") as source:
                while True:
                    chunk = source.read(self.CHUNK_SIZE)

                    if not chunk:
                        break

                    digest.update(chunk)
                    package_size += len(chunk)

                source.seek(0)

                with zipfile.ZipFile(source, "r") as archive:
                    self._validate_archive(
                        archive,
                        expected_version=str(ticket.target_version),
                    )

                    file_count = sum(
                        1
                        for info in archive.infolist()
                        if not info.is_dir()
                        and info.filename != self.MANIFEST_NAME
                    )

                    uncompressed_size = sum(
                        info.file_size
                        for info in archive.infolist()
                        if not info.is_dir()
                    )

        except DeploymentAdapterError:
            raise
        except (
            zipfile.BadZipFile,
            OSError,
            RuntimeError,
            ValueError,
        ) as exc:
            raise DeploymentAdapterError(
                "Не удалось прочитать установочный ZIP-пакет."
            ) from exc

        actual_sha256 = digest.hexdigest()
        expected_sha256 = (ticket.expected_sha256 or "").strip().lower()

        if expected_sha256 and actual_sha256 != expected_sha256:
            raise DeploymentAdapterError(
                "SHA-256 установочного пакета не совпадает "
                "с ожидаемым значением."
            )

        if package_size <= 0:
            raise DeploymentAdapterError(
                "Установочный пакет пуст."
            )

        return PackagePreflight(
            version=str(ticket.target_version),
            sha256=actual_sha256,
            size_bytes=package_size,
            file_count=file_count,
            uncompressed_size_bytes=uncompressed_size,
        )

    # ==========================================================
    # Контракт BaseDeploymentAdapter: deploy
    # ==========================================================

    def _restore_pointer_after_failed_deploy(
        self,
        *,
        failed_release_id: str,
        previous_pointer: bytes | None,
    ) -> None:
        """
        озвращает предыдущий current.json после неудачного развёртывания.

        зменяет указатель только в том случае, если он всё ещё
        указывает на релиз, созданный неудачной попыткой.
        """

        if self.current_pointer.is_symlink():
            raise DeploymentAdapterError(
                "ельзя безопасно восстановить указатель: "
                "current.json является символической ссылкой."
            )

        if self.current_pointer.exists():
            current_data = self._read_json_file(
                self.current_pointer
            )
            current_release_id = current_data.get("release_id")
        else:
            current_release_id = None

        # ругой релиз уже стал активным. е перезаписываем его указатель.
        if current_release_id not in (None, failed_release_id):
            return

        if previous_pointer is None:
            if current_release_id == failed_release_id:
                # овторно проверяем указатель перед удалением.
                latest_data = self._read_json_file(
                    self.current_pointer
                )

                if latest_data.get("release_id") == failed_release_id:
                    self.current_pointer.unlink()

            return

        temporary_path = (
            self.root
            / f".current-restore-{uuid.uuid4().hex}.tmp"
        )

        try:
            with temporary_path.open(
                "xb"
            ) as destination:
                destination.write(previous_pointer)
                destination.flush()
                os.fsync(destination.fileno())

            # овторная проверка перед атомарным восстановлением.
            if self.current_pointer.is_symlink():
                raise DeploymentAdapterError(
                    "current.json стал символической ссылкой."
                )

            if self.current_pointer.exists():
                latest_data = self._read_json_file(
                    self.current_pointer
                )
                latest_release_id = latest_data.get("release_id")
            else:
                latest_release_id = None

            if latest_release_id not in (
                None,
                failed_release_id,
            ):
                return

            os.replace(
                temporary_path,
                self.current_pointer,
            )

        except DeploymentAdapterError:
            raise
        except OSError as exc:
            raise DeploymentAdapterError(
                "е удалось атомарно восстановить предыдущий current.json."
            ) from exc
        finally:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass

    def deploy(self, ticket) -> DeploymentActionResult:
        """
        станавливает пакет в новый каталог releases.

        Существующая версия не перезаписывается.
        ри ошибке после публикации нового релиза
        предыдущий current.json восстанавливается.
        """

        preflight = self.preflight_package(ticket)

        self.root.mkdir(parents=True, exist_ok=True)
        self.releases_root.mkdir(parents=True, exist_ok=True)

        # Сохраняем точное содержимое предыдущего указателя.
        previous_pointer = None

        if self.current_pointer.is_symlink():
            raise DeploymentAdapterError(
                "current.json не должен быть символической ссылкой."
            )

        if self.current_pointer.exists():
            try:
                if not self.current_pointer.is_file():
                    raise DeploymentAdapterError(
                        "current.json не является обычным файлом."
                    )

                previous_pointer = self.current_pointer.read_bytes()

                # роверяем, что предыдущий указатель корректен.
                self._read_json_file(self.current_pointer)

            except DeploymentAdapterError:
                raise
            except OSError as exc:
                raise DeploymentAdapterError(
                    "е удалось сохранить предыдущий current.json."
                ) from exc

        release_id = f"{self.RELEASE_ID_PREFIX}{uuid.uuid4().hex}"

        staging_path = (
            self.releases_root / f".staging-{uuid.uuid4().hex}"
        )
        final_release_path = self.releases_root / release_id

        try:
            staging_path.mkdir(
                parents=False,
                exist_ok=False,
            )

            with ticket.package_file.open("rb") as source:
                with zipfile.ZipFile(source, "r") as archive:
                    self._validate_archive(
                        archive,
                        expected_version=preflight.version,
                    )

                    self._extract_archive(
                        archive,
                        staging_path,
                    )

            self._write_release_metadata(
                staging_path,
                release_id=release_id,
                version=preflight.version,
            )

            # убликуем новый каталог, не меняя старый релиз.
            os.replace(staging_path, final_release_path)

            # томарно переключаем активную версию.
            self._write_current_pointer(
                release_id=release_id,
                version=preflight.version,
            )

            inspection = self.inspect()

            if (
                not inspection.installed
                or inspection.release_id != release_id
                or inspection.current_version != preflight.version
            ):
                raise DeploymentAdapterError(
                    "осле установки проверка активной версии не пройдена."
                )

        except Exception as exc:
            # Сначала восстанавливаем указатель.
            # о успешного восстановления новый релиз не удаляем.
            try:
                self._restore_pointer_after_failed_deploy(
                    failed_release_id=release_id,
                    previous_pointer=previous_pointer,
                )

            except Exception as rollback_error:
                raise DeploymentAdapterError(
                    "азвёртывание завершилось ошибкой. "
                    "е удалось безопасно восстановить предыдущий "
                    "current.json. овый каталог оставлен "
                    "для сохранения целостности установки."
                ) from rollback_error

            # казатель уже восстановлен или больше не указывает
            # на наш релиз. Теперь можно удалить неиспользуемый каталог.
            if final_release_path.exists():
                try:
                    shutil.rmtree(final_release_path)
                except OSError as cleanup_error:
                    raise DeploymentAdapterError(
                        "редыдущая версия восстановлена, но не удалось "
                        "удалить неиспользуемый каталог нового релиза."
                    ) from cleanup_error

            if isinstance(exc, DeploymentAdapterError):
                raise

            if isinstance(
                exc,
                (
                    OSError,
                    zipfile.BadZipFile,
                    RuntimeError,
                    ValueError,
                ),
            ):
                raise DeploymentAdapterError(
                    "е удалось выполнить развёртывание пакета."
                ) from exc

            raise

        finally:
            if staging_path.exists():
                shutil.rmtree(
                    staging_path,
                    ignore_errors=True,
                )

        return DeploymentActionResult(
            target_id=str(self.target.pk),
            version=preflight.version,
            release_id=release_id,
            message="овая версия успешно развёрнута в локальной песочнице.",
        )

    def initialize_from_package(
        self,
        package_path: str | Path,
        *,
        expected_version: str | None = None,
    ) -> DeploymentActionResult:
        """
        Первоначально устанавливает пакет в пустое окружение.

        Используется только для подготовки лабораторной среды.
        Не заменяет обычный процесс обновления.
        """

        raw_path = Path(package_path).expanduser()

        if raw_path.is_symlink():
            raise DeploymentAdapterError(
                "ZIP-пакет не должен быть символической ссылкой."
            )

        try:
            source_path = raw_path.resolve(strict=True)
        except OSError as exc:
            raise DeploymentAdapterError(
                "ZIP-пакет не найден."
            ) from exc

        if not source_path.is_file():
            raise DeploymentAdapterError(
                "Указанный путь не является файлом."
            )

        # Не допускаем повторную первоначальную установку
        # поверх уже установленной версии.
        if (
            self.current_pointer.exists()
            or self.current_pointer.is_symlink()
        ):
            raise DeploymentAdapterError(
                "В целевом окружении уже существует current.json. "
                "Первоначальная установка отменена."
            )

        # Не используем каталог с остатками предыдущей установки.
        if (
            self.releases_root.exists()
            and any(self.releases_root.iterdir())
        ):
            raise DeploymentAdapterError(
                "Каталог releases уже содержит файлы. "
                "Проверьте целевое окружение перед установкой."
            )

        self.root.mkdir(parents=True, exist_ok=True)
        self.releases_root.mkdir(parents=True, exist_ok=True)

        release_id = f"{self.RELEASE_ID_PREFIX}{uuid.uuid4().hex}"

        staging_path = (
            self.releases_root / f".bootstrap-{uuid.uuid4().hex}"
        )
        final_release_path = self.releases_root / release_id

        published = False

        try:
            staging_path.mkdir(parents=False, exist_ok=False)

            with source_path.open("rb") as source:
                with zipfile.ZipFile(source, "r") as archive:
                    manifest, _ = self._validate_archive(
                        archive,
                        expected_version=expected_version,
                    )

                    version = manifest["version"]

                    self._extract_archive(
                        archive,
                        staging_path,
                    )

            self._write_release_metadata(
                staging_path,
                release_id=release_id,
                version=version,
            )

            os.replace(staging_path, final_release_path)

            self._write_current_pointer(
                release_id=release_id,
                version=version,
            )

            published = True

            inspection = self.inspect()

            if (
                not inspection.installed
                or inspection.release_id != release_id
                or inspection.current_version != version
            ):
                raise DeploymentAdapterError(
                    "Первоначальная установка завершилась, "
                    "но проверка активной версии не пройдена."
                )

        except DeploymentAdapterError:
            raise
        except (
            OSError,
            zipfile.BadZipFile,
            RuntimeError,
            ValueError,
        ) as exc:
            raise DeploymentAdapterError(
                "Не удалось выполнить первоначальную установку."
            ) from exc
        finally:
            if staging_path.exists():
                shutil.rmtree(staging_path, ignore_errors=True)

            # Удаляем незавершённый релиз, если указатель
            # активной версии ещё не был опубликован.
            if not published and final_release_path.exists():
                shutil.rmtree(final_release_path, ignore_errors=True)

        return DeploymentActionResult(
            target_id=str(self.target.pk),
            version=version,
            release_id=release_id,
            message=(
                "Первоначальная версия успешно установлена "
                "в лабораторное окружение."
            ),
        )


    # ==========================================================
    # Контракт BaseDeploymentAdapter: health_check
    # ==========================================================

    def _run_application_health_check(
        self,
        release_path: Path,
        installed_version: str,
    ) -> HealthCheckResult:
        """апускает приложение и проверяет его JSON-ответ."""

        def failed(message):
            return HealthCheckResult(
                ok=False,
                version=installed_version,
                message=message,
            )

        try:
            manifest = self._read_json_file(
                release_path / self.MANIFEST_NAME
            )
        except DeploymentAdapterError as exc:
            return failed(
                f"е удалось прочитать манифест приложения: {exc}"
            )

        entrypoint = manifest.get("entrypoint")

        if not isinstance(entrypoint, str) or not entrypoint.strip():
            return failed(
                " manifest.json не указана Python-точка входа приложения."
            )

        try:
            relative_entrypoint = self._validate_relative_path(entrypoint)
            candidate = release_path

            for part in relative_entrypoint.split("/"):
                candidate = candidate / part

                if candidate.is_symlink():
                    return failed(
                        "Точка входа приложения содержит символическую ссылку."
                    )

            release_root = release_path.resolve(strict=True)
            entrypoint_path = candidate.resolve(strict=True)

        except (ValueError, OSError, RuntimeError):
            return failed(
                "Точка входа приложения отсутствует "
                "или содержит небезопасный путь."
            )

        if (
            not entrypoint_path.is_relative_to(release_root)
            or not entrypoint_path.is_file()
            or entrypoint_path.suffix.lower() != ".py"
        ):
            return failed(
                "Точка входа должна быть существующим Python-файлом "
                "внутри активного релиза."
            )

        child_environment = {
            name: os.environ[name]
            for name in (
                "PATH",
                "SYSTEMROOT",
                "WINDIR",
                "TEMP",
                "TMP",
            )
            if os.environ.get(name)
        }

        child_environment["PYTHONIOENCODING"] = "utf-8"
        child_environment["PYTHONUTF8"] = "1"

        try:
            process = subprocess.run(
                [sys.executable, str(entrypoint_path)],
                cwd=str(release_root),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.healthcheck_timeout_seconds,
                check=False,
                shell=False,
                env=child_environment,
            )

        except subprocess.TimeoutExpired:
            return failed(
                "риложение не завершило проверочный запуск "
                f"за {self.healthcheck_timeout_seconds:g} секунд."
            )

        except (OSError, subprocess.SubprocessError):
            return failed(
                "е удалось запустить проверочный процесс приложения."
            )

        if process.returncode != 0:
            return failed(
                "роверочный процесс приложения завершился "
                f"с кодом {process.returncode}."
            )

        output = process.stdout or ""

        if len(output.encode("utf-8")) > 256 * 1024:
            return failed(
                "ывод приложения превышает допустимый размер 256 ."
            )

        try:
            payload = json.loads(output)
        except (json.JSONDecodeError, TypeError):
            return failed(
                "риложение завершилось успешно, "
                "но вернуло некорректный JSON."
            )

        if not isinstance(payload, dict):
            return failed(
                "твет приложения должен быть JSON-объектом."
            )

        if payload.get("status") != "ok":
            return failed(
                "риложение запустилось, но не подтвердило "
                "успешное состояние status=ok."
            )

        reported_version = payload.get("version")

        if reported_version != installed_version:
            return failed(
                "ерсия в ответе приложения не совпадает "
                "с установленной версией. "
                f"жидается: {installed_version}; "
                f"получена: {reported_version}."
            )

        return HealthCheckResult(
            ok=True,
            version=installed_version,
            message=(
                "роверочный запуск приложения успешен. "
                "JSON, статус и версия подтверждены."
            ),
        )

    def health_check(
        self,
        expected_version: str | None = None,
    ) -> HealthCheckResult:
        """роверяет активный релиз и запускает приложение."""

        try:
            inspection = self.inspect()
        except DeploymentAdapterError as exc:
            return HealthCheckResult(
                ok=False,
                version=None,
                message=f"шибка проверки окружения: {exc}",
            )

        if not inspection.installed:
            return HealthCheckResult(
                ok=False,
                version=None,
                message=" целевом окружении нет установленной версии.",
            )

        if (
            expected_version is not None
            and inspection.current_version != expected_version
        ):
            return HealthCheckResult(
                ok=False,
                version=inspection.current_version,
                message=(
                    "становленная версия не совпадает с ожидаемой."
                ),
            )

        release_path = Path(inspection.release_path)

        if self.healthcheck_file:
            check_path = (
                release_path
                / PurePosixPath(self.healthcheck_file)
            )

            if (
                not check_path.resolve().is_relative_to(
                    release_path.resolve()
                )
                or check_path.is_symlink()
                or not check_path.is_file()
            ):
                return HealthCheckResult(
                    ok=False,
                    version=inspection.current_version,
                    message=(
                        "айл, указанный в healthcheck_file, "
                        "не найден или недоступен."
                    ),
                )

        return self._run_application_health_check(
            release_path=release_path,
            installed_version=inspection.current_version,
        )
    def _get_backup_temp_root(self) -> Path:
        configured = getattr(
            settings,
            "DEPLOYMENT_BACKUP_TEMP_ROOT",
            None,
        )

        if configured:
            temp_root = Path(configured).resolve()
        else:
            temp_root = (
                Path(tempfile.gettempdir())
                / "regulations_app_deployment_backups"
            ).resolve()

        if self._paths_overlap(self.root, temp_root):
            raise DeploymentConfigurationError(
                "Временный каталог резервной копии не должен "
                "пересекаться с каталогом целевого окружения."
            )

        temp_root.mkdir(parents=True, exist_ok=True)

        return temp_root

    def _add_release_files_to_backup(
        self,
        archive: zipfile.ZipFile,
        release_path: Path,
    ) -> None:
        file_count = 0
        total_size = 0

        for current_root, directory_names, file_names in os.walk(
            release_path,
            followlinks=False,
        ):
            current_path = Path(current_root)

            for directory_name in list(directory_names):
                directory_path = current_path / directory_name

                if directory_path.is_symlink():
                    raise DeploymentAdapterError(
                        "В активной версии обнаружена символическая ссылка."
                    )

            directory_names.sort()
            file_names.sort()

            for file_name in file_names:
                file_path = current_path / file_name

                if file_path.is_symlink() or not file_path.is_file():
                    raise DeploymentAdapterError(
                        "В активной версии обнаружен небезопасный файл."
                    )

                relative_path = file_path.relative_to(release_path)
                archive_name = relative_path.as_posix()

                if archive_name == self.RELEASE_METADATA_NAME:
                    continue

                try:
                    self._validate_relative_path(archive_name)
                except ValueError as exc:
                    raise DeploymentAdapterError(
                        "В активной версии обнаружено небезопасное имя файла."
                    ) from exc

                file_size = file_path.stat().st_size

                if file_size > self.archive_limits["max_file_size"]:
                    raise DeploymentAdapterError(
                        f"Файл слишком большой для резервной копии: "
                        f"{archive_name}."
                    )

                file_count += 1
                total_size += file_size

                if file_count > self.archive_limits["max_entries"]:
                    raise DeploymentAdapterError(
                        "В активной версии слишком много файлов."
                    )

                if total_size > self.archive_limits["max_total_size"]:
                    raise DeploymentAdapterError(
                        "Общий размер активной версии превышает лимит."
                    )

                archive.write(
                    file_path,
                    arcname=archive_name,
                )

    # ==========================================================
    # Контракт BaseDeploymentAdapter: create_backup
    # ==========================================================

    def create_backup(
        self,
        operation_id,
        actor,
    ) -> Backup:
        """
        Создаёт ZIP резервной копии активной версии.

        Сохранение записи Backup и аудит выполняются уже существующим
        backups.services.create_backup().

        Важно: этот метод вызывается при выполнении первого шага
        BACKUP операции UPDATE, когда StepExecution уже IN_PROGRESS.
        """

        current = self._get_current_release()

        if current is None:
            raise DeploymentAdapterError(
                "Нельзя создать резервную копию: "
                "в целевом окружении ещё нет установленной версии."
            )

        pointer, release_path = current

        temp_root = self._get_backup_temp_root()

        file_descriptor, temp_file_name = tempfile.mkstemp(
            prefix="deployment-backup-",
            suffix=".zip",
            dir=temp_root,
        )

        os.close(file_descriptor)

        temp_file_path = Path(temp_file_name)

        try:
            with zipfile.ZipFile(
                temp_file_path,
                mode="w",
                compression=zipfile.ZIP_DEFLATED,
                compresslevel=6,
            ) as archive:
                self._add_release_files_to_backup(
                    archive,
                    release_path,
                )

                backup_metadata = {
                    "schema_version": self.BACKUP_SCHEMA_VERSION,
                    "target_id": str(self.target.pk),
                    "version": pointer["version"],
                    "release_id": pointer["release_id"],
                    "created_at": timezone.now().isoformat(),
                }

                archive.writestr(
                    self.BACKUP_METADATA_NAME,
                    json.dumps(
                        backup_metadata,
                        ensure_ascii=False,
                        indent=2,
                    ),
                )

            with temp_file_path.open("rb") as source:
                backup_file = DjangoFile(
                    source,
                    name=f"deployment-{uuid.uuid4().hex}.zip",
                )

                backup = create_backup_record(
                    operation_id=operation_id,
                    actor=actor,
                    file=backup_file,
                )

            return backup

        except DeploymentAdapterError:
            raise
        except Exception as exc:
            raise DeploymentAdapterError(
                "Не удалось создать резервную копию активной версии."
            ) from exc
        finally:
            temp_file_path.unlink(missing_ok=True)

    # ==========================================================
    # Контракт BaseDeploymentAdapter: restore
    # ==========================================================

    def restore(
        self,
        backup_id,
        actor,
    ) -> DeploymentActionResult:
        """
        Восстанавливает версию из резервной копии.

        При ошибке после публикации нового релиза:
        - восстанавливает предыдущий current.json;
        - удаляет неиспользуемый новый релиз;
        - сохраняет исходную резервную копию.
        """

        try:
            backup = verify_backup(
                backup_id=backup_id,
                actor=actor,
            )
        except Exception as exc:
            raise DeploymentAdapterError(
                "Не удалось выполнить проверку резервной копии."
            ) from exc

        if not backup.is_usable:
            raise DeploymentAdapterError(
                "Резервная копия не прошла проверку целостности."
            )

        backup_target_id = (
            backup.operation.change_ticket.deployment_target_id
        )

        if backup_target_id != self.target.pk:
            raise DeploymentAdapterError(
                "Резервная копия относится к другому целевому окружению."
            )

        # Сохраняем предыдущий указатель.
        if self.current_pointer.is_symlink():
            raise DeploymentAdapterError(
                "current.json не должен быть символической ссылкой."
            )

        previous_pointer = None

        if self.current_pointer.exists():
            if not self.current_pointer.is_file():
                raise DeploymentAdapterError(
                    "current.json не является обычным файлом."
                )

            try:
                previous_pointer = self.current_pointer.read_bytes()
                self._read_json_file(self.current_pointer)
            except DeploymentAdapterError:
                raise
            except OSError as exc:
                raise DeploymentAdapterError(
                    "Не удалось сохранить предыдущий current.json."
                ) from exc

        release_id = f"{self.RELEASE_ID_PREFIX}{uuid.uuid4().hex}"

        staging_path = (
            self.releases_root / f".restore-{uuid.uuid4().hex}"
        )
        final_release_path = self.releases_root / release_id

        version = None

        try:
            self.root.mkdir(parents=True, exist_ok=True)
            self.releases_root.mkdir(parents=True, exist_ok=True)
            staging_path.mkdir(parents=False, exist_ok=False)

            with backup.file.open("rb") as source:
                with zipfile.ZipFile(source, "r") as archive:
                    manifest, backup_metadata = self._validate_archive(
                        archive,
                        require_backup_metadata=True,
                    )

                    if backup_metadata is None:
                        raise DeploymentAdapterError(
                            "Отсутствует метадата резервной копии."
                        )

                    if (
                        backup_metadata.get("schema_version")
                        != self.BACKUP_SCHEMA_VERSION
                    ):
                        raise DeploymentAdapterError(
                            "Неподдерживаемая версия формата резервной копии."
                        )

                    if (
                        backup_metadata.get("target_id")
                        != str(self.target.pk)
                    ):
                        raise DeploymentAdapterError(
                            "Резервная копия создана для другого окружения."
                        )

                    version = manifest["version"]

                    if backup_metadata.get("version") != version:
                        raise DeploymentAdapterError(
                            "Версия в метадате резервной копии "
                            "не совпадает с manifest.json."
                        )

                    self._extract_archive(
                        archive,
                        staging_path,
                        skip_root_names={
                            self.BACKUP_METADATA_NAME,
                        },
                    )

            self._write_release_metadata(
                staging_path,
                release_id=release_id,
                version=version,
            )

            os.replace(staging_path, final_release_path)

            self._write_current_pointer(
                release_id=release_id,
                version=version,
            )

            inspection = self.inspect()

            if (
                not inspection.installed
                or inspection.release_id != release_id
                or inspection.current_version != version
            ):
                raise DeploymentAdapterError(
                    "После восстановления проверка активной версии не пройдена."
                )

        except Exception as exc:
            # Сначала восстанавливаем старый указатель.
            try:
                self._restore_pointer_after_failed_deploy(
                    failed_release_id=release_id,
                    previous_pointer=previous_pointer,
                )
            except Exception as rollback_error:
                raise DeploymentAdapterError(
                    "Восстановление завершилось ошибкой. "
                    "Не удалось безопасно вернуть предыдущий current.json. "
                    "Новый каталог сохранён для защиты целостности установки."
                ) from rollback_error

            # Только после обработки указателя удаляем новый релиз.
            if final_release_path.exists():
                try:
                    shutil.rmtree(final_release_path)
                except OSError as cleanup_error:
                    raise DeploymentAdapterError(
                        "Предыдущая версия восстановлена, но не удалось "
                        "удалить неиспользуемый каталог нового релиза."
                    ) from cleanup_error

            if isinstance(exc, DeploymentAdapterError):
                raise

            if isinstance(
                exc,
                (
                    OSError,
                    zipfile.BadZipFile,
                    RuntimeError,
                    ValueError,
                ),
            ):
                raise DeploymentAdapterError(
                    "Не удалось восстановить версию из резервной копии."
                ) from exc

            raise

        finally:
            if staging_path.exists():
                shutil.rmtree(staging_path, ignore_errors=True)

        return DeploymentActionResult(
            target_id=str(self.target.pk),
            version=version,
            release_id=release_id,
            message=(
                "Версия успешно восстановлена из резервной копии "
                "в локальной песочнице."
            ),
        )
