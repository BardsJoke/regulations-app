
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import zipfile

from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone


CHUNK_SIZE = 1024 * 1024


def _hash_stream(stream):
    """Потоковое вычисление SHA-256 и размера файла."""

    digest = hashlib.sha256()
    total_size = 0

    while True:
        chunk = stream.read(CHUNK_SIZE)
        if not chunk:
            break

        digest.update(chunk)
        total_size += len(chunk)

    return digest.hexdigest(), total_size


def _hash_file(path):
    with path.open("rb") as file_obj:
        return _hash_stream(file_obj)


def _collect_files(directory, archive_prefix):
    """Собирает файлы каталога, не переходя по символическим ссылкам."""

    if not directory.exists():
        return []

    if not directory.is_dir():
        raise CommandError(
            f"Ожидался каталог: {directory}"
        )

    result = []

    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise CommandError(
                f"Обнаружена символическая ссылка: {path}"
            )

        if path.is_file():
            relative_path = path.relative_to(directory).as_posix()
            archive_name = f"{archive_prefix}/{relative_path}"
            result.append((path, archive_name))

    return result


class Command(BaseCommand):
    help = "Создаёт полную резервную копию системы."

    def add_arguments(self, parser):
        parser.add_argument(
            "--backup-dir",
            type=Path,
            default=None,
            help="Каталог хранения резервных копий.",
        )

        parser.add_argument(
            "--pg-bin",
            type=Path,
            default=None,
            help="Каталог с pg_dump.exe и pg_restore.exe.",
        )

    def handle(self, *args, **options):
        self.stdout.write(
            self.style.NOTICE(
                "Начинаем создание резервной копии..."
            )
        )

        # --------------------------------------------------
        # 1. Получение настроек проекта
        # --------------------------------------------------

        database = settings.DATABASES["default"]
        engine = database.get("ENGINE", "")

        if "postgresql" not in engine:
            raise CommandError(
                "Для этой команды требуется PostgreSQL."
            )

        base_dir = Path(settings.BASE_DIR).resolve()

        default_backup_dir = (
            base_dir.parent / f"{base_dir.name}_Backups"
        )

        backup_root = Path(
            options["backup_dir"]
            or getattr(
                settings,
                "SYSTEM_BACKUP_ROOT",
                default_backup_dir,
            )
        ).expanduser().resolve()

        # Резервные копии не должны попадать внутрь
        # исходного каталога проекта.
        if backup_root == base_dir or base_dir in backup_root.parents:
            raise CommandError(
                "Каталог резервных копий должен находиться "
                "вне каталога проекта."
            )

        backup_root.mkdir(parents=True, exist_ok=True)

        media_root = Path(settings.MEDIA_ROOT).resolve()
        packages_root = base_dir / "tests_packages"

        if not packages_root.is_dir():
            raise CommandError(
                f"Не найден каталог тестовых пакетов: {packages_root}"
            )

        pg_bin = Path(
            options["pg_bin"] or r"D:\Postgre\bin"
        )

        pg_dump = pg_bin / (
            "pg_dump.exe" if os.name == "nt" else "pg_dump"
        )

        pg_restore = pg_bin / (
            "pg_restore.exe" if os.name == "nt" else "pg_restore"
        )

        if not pg_dump.is_file():
            found = shutil.which("pg_dump")
            if found:
                pg_dump = Path(found)
            else:
                raise CommandError(
                    f"Не найден pg_dump: {pg_dump}"
                )

        if not pg_restore.is_file():
            found = shutil.which("pg_restore")
            if found:
                pg_restore = Path(found)
            else:
                raise CommandError(
                    f"Не найден pg_restore: {pg_restore}"
                )

        # --------------------------------------------------
        # 2. Подготовка подключения PostgreSQL
        # --------------------------------------------------

        env = os.environ.copy()

        password = database.get("PASSWORD")

        if password:
            env["PGPASSWORD"] = str(password)
        else:
            env.pop("PGPASSWORD", None)

        db_name = str(database["NAME"])

        safe_db_name = "".join(
            char if char.isalnum() or char in "_-" else "_"
            for char in db_name
        )

        timestamp = timezone.localtime().strftime(
            "%Y%m%d_%H%M%S_%f"
        )

        backup_filename = (
            f"regulations_system_backup_{timestamp}.zip"
        )

        final_archive = backup_root / backup_filename

        # --------------------------------------------------
        # 3. Создание дампа PostgreSQL
        # --------------------------------------------------

        with tempfile.TemporaryDirectory(
            prefix=".system_backup_",
            dir=backup_root,
        ) as temp_directory:

            temp_root = Path(temp_directory)

            dump_path = (
                temp_root
                / f"{safe_db_name}.dump"
            )

            dump_command = [
                str(pg_dump),
                "--format=custom",
                "--no-password",
                "--file",
                str(dump_path),
                "--dbname",
                db_name,
            ]

            if database.get("HOST"):
                dump_command.extend([
                    "--host",
                    str(database["HOST"]),
                ])

            if database.get("PORT"):
                dump_command.extend([
                    "--port",
                    str(database["PORT"]),
                ])

            if database.get("USER"):
                dump_command.extend([
                    "--username",
                    str(database["USER"]),
                ])

            self.stdout.write(
                "Создаём дамп PostgreSQL..."
            )

            result = subprocess.run(
                dump_command,
                capture_output=True,
                text=True,
                env=env,
            )

            if result.returncode != 0:
                raise CommandError(
                    "Ошибка pg_dump:\n"
                    + (result.stderr.strip() or "Нет подробностей.")
                )

            if not dump_path.exists() or dump_path.stat().st_size == 0:
                raise CommandError(
                    "pg_dump завершился без создания дампа."
                )

            # Проверяем, что PostgreSQL способен прочитать дамп.
            restore_result = subprocess.run(
                [
                    str(pg_restore),
                    "--list",
                    str(dump_path),
                ],
                capture_output=True,
                text=True,
                env=env,
            )

            if restore_result.returncode != 0:
                raise CommandError(
                    "Созданный дамп не прошёл проверку pg_restore:\n"
                    + restore_result.stderr.strip()
                )

            self.stdout.write(
                self.style.SUCCESS(
                    f"Дамп создан: {dump_path.stat().st_size:,} байт"
                )
            )

            # --------------------------------------------------
            # 4. Подготовка файлов для архива
            # --------------------------------------------------

            archive_sources = [
                (
                    dump_path,
                    f"database/{safe_db_name}.dump",
                    "database",
                )
            ]

            for source, prefix, component in [
                (media_root, "media", "media"),
                (packages_root, "tests_packages", "tests_packages"),
            ]:
                for file_path, archive_name in _collect_files(
                    source,
                    prefix,
                ):
                    archive_sources.append(
                        (file_path, archive_name, component)
                    )

            # --------------------------------------------------
            # 5. Манифест и контрольные суммы
            # --------------------------------------------------

            file_records = []

            for source, archive_name, component in archive_sources:
                sha256, size_bytes = _hash_file(source)

                file_records.append({
                    "path": archive_name,
                    "component": component,
                    "size_bytes": size_bytes,
                    "sha256": sha256,
                })

            components = {}

            for component in (
                "database",
                "media",
                "tests_packages",
            ):
                component_files = [
                    item
                    for item in file_records
                    if item["component"] == component
                ]

                components[component] = {
                    "file_count": len(component_files),
                    "total_size_bytes": sum(
                        item["size_bytes"]
                        for item in component_files
                    ),
                }

            version_result = subprocess.run(
                [str(pg_dump), "--version"],
                capture_output=True,
                text=True,
                env=env,
            )

            manifest = {
                "format": "regulations-system-backup",
                "format_version": 1,
                "created_at": timezone.now().isoformat(),
                "database": {
                    "engine": engine,
                    "name": db_name,
                    "dump_format": "postgresql-custom",
                    "pg_dump_version": version_result.stdout.strip(),
                },
                "components": components,
                "files": file_records,
            }

            # --------------------------------------------------
            # 6. Создание ZIP-архива
            # --------------------------------------------------

            temp_archive = (
                backup_root
                / f".{uuid4().hex}.tmp"
            )

            try:
                self.stdout.write(
                    "Упаковываем файлы и создаём ZIP..."
                )

                with zipfile.ZipFile(
                    temp_archive,
                    mode="w",
                    compression=zipfile.ZIP_DEFLATED,
                    compresslevel=6,
                    allowZip64=True,
                ) as archive:

                    for source, archive_name, component in archive_sources:
                        archive.write(
                            source,
                            arcname=archive_name,
                        )

                    archive.writestr(
                        "manifest.json",
                        json.dumps(
                            manifest,
                            ensure_ascii=False,
                            indent=4,
                        ).encode("utf-8"),
                    )

                # --------------------------------------------------
                # 7. Проверка готового архива
                # --------------------------------------------------

                self.stdout.write(
                    "Проверяем целостность ZIP-архива..."
                )

                with zipfile.ZipFile(
                    temp_archive,
                    mode="r",
                ) as archive:

                    corrupted_file = archive.testzip()

                    if corrupted_file:
                        raise CommandError(
                            f"Повреждён файл внутри ZIP: {corrupted_file}"
                        )

                    for record in file_records:
                        with archive.open(record["path"]) as archived_file:
                            actual_hash, actual_size = _hash_stream(
                                archived_file
                            )

                        if (
                            actual_hash != record["sha256"]
                            or actual_size != record["size_bytes"]
                        ):
                            raise CommandError(
                                "Не совпала контрольная сумма: "
                                f"{record['path']}"
                            )

                    # Проверяем читаемость манифеста.
                    loaded_manifest = json.loads(
                        archive.read("manifest.json").decode("utf-8")
                    )

                    if loaded_manifest.get("format_version") != 1:
                        raise CommandError(
                            "Неизвестная версия формата резервной копии."
                        )

                # Публикуем архив только после всех проверок.
                temp_archive.replace(final_archive)

            finally:
                if temp_archive.exists():
                    temp_archive.unlink()

        # --------------------------------------------------
        # 8. Результат
        # --------------------------------------------------

        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS(
                "Резервная копия успешно создана!"
            )
        )

        self.stdout.write(f"Файл: {final_archive}")
        self.stdout.write(
            f"Размер: {final_archive.stat().st_size:,} байт"
        )

        for name, info in components.items():
            self.stdout.write(
                f"{name}: {info['file_count']} файлов"
            )
