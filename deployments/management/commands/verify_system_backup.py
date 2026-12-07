
import hashlib
import shutil
import subprocess
import tempfile
import zipfile

from pathlib import Path, PurePosixPath

from django.core.management.base import BaseCommand, CommandError


CHUNK_SIZE = 1024 * 1024

EXPECTED_COMPONENTS = {
    "database",
    "media",
    "tests_packages",
}


def hash_stream(stream):
    digest = hashlib.sha256()
    size = 0

    while True:
        chunk = stream.read(CHUNK_SIZE)

        if not chunk:
            break

        digest.update(chunk)
        size += len(chunk)

    return digest.hexdigest(), size


def validate_archive_path(name):
    if not isinstance(name, str) or not name:
        return False

    if "\\" in name:
        return False

    path = PurePosixPath(name)

    if path.is_absolute():
        return False

    if any(part in ("", ".", "..") for part in path.parts):
        return False

    return path.as_posix() == name


class Command(BaseCommand):
    help = "Проверяет целостность полной резервной копии системы."

    def add_arguments(self, parser):
        parser.add_argument(
            "archive",
            type=Path,
            help="Путь к ZIP-файлу резервной копии.",
        )

        parser.add_argument(
            "--pg-bin",
            type=Path,
            default=None,
            help="Каталог с pg_restore.",
        )

    def handle(self, *args, **options):
        backup_path = options["archive"].expanduser().resolve()

        if not backup_path.is_file():
            raise CommandError(
                f"Файл резервной копии не найден: {backup_path}"
            )

        pg_bin = Path(
            options["pg_bin"] or r"D:\Postgre\bin"
        )

        pg_restore = pg_bin / (
            "pg_restore.exe"
            if __import__("os").name == "nt"
            else "pg_restore"
        )

        if not pg_restore.is_file():
            found = shutil.which("pg_restore")

            if not found:
                raise CommandError(
                    f"Не найден pg_restore: {pg_restore}"
                )

            pg_restore = Path(found)

        self.stdout.write(
            f"Проверяем: {backup_path.name}"
        )

        try:
            with zipfile.ZipFile(
                backup_path,
                mode="r",
            ) as archive:

                names = archive.namelist()

                if len(names) != len(set(names)):
                    raise CommandError(
                        "В архиве обнаружены повторяющиеся имена файлов."
                    )

                corrupted = archive.testzip()

                if corrupted:
                    raise CommandError(
                        f"Ошибка CRC внутри ZIP: {corrupted}"
                    )

                if "manifest.json" not in names:
                    raise CommandError(
                        "Отсутствует manifest.json."
                    )

                import json

                try:
                    manifest = json.loads(
                        archive.read("manifest.json").decode("utf-8")
                    )
                except (ValueError, UnicodeDecodeError):
                    raise CommandError(
                        "Манифест повреждён или имеет неверный формат."
                    )

                if manifest.get("format") != "regulations-system-backup":
                    raise CommandError(
                        "Неизвестный формат резервной копии."
                    )

                if manifest.get("format_version") != 1:
                    raise CommandError(
                        "Неподдерживаемая версия манифеста."
                    )

                records = manifest.get("files")

                if not isinstance(records, list) or not records:
                    raise CommandError(
                        "В манифесте отсутствует список файлов."
                    )

                seen_paths = set()
                statistics = {
                    component: {
                        "count": 0,
                        "size": 0,
                    }
                    for component in EXPECTED_COMPONENTS
                }

                database_records = []

                self.stdout.write(
                    "Проверяем контрольные суммы..."
                )

                for record in records:
                    if not isinstance(record, dict):
                        raise CommandError(
                            "Некорректная запись в манифесте."
                        )

                    name = record.get("path")
                    component = record.get("component")
                    expected_hash = record.get("sha256")
                    expected_size = record.get("size_bytes")

                    if not validate_archive_path(name):
                        raise CommandError(
                            f"Небезопасный путь в манифесте: {name}"
                        )

                    if name in seen_paths:
                        raise CommandError(
                            f"Повторный файл в манифесте: {name}"
                        )

                    seen_paths.add(name)

                    if component not in EXPECTED_COMPONENTS:
                        raise CommandError(
                            f"Неизвестный компонент: {component}"
                        )

                    if (
                        not isinstance(expected_hash, str)
                        or len(expected_hash) != 64
                        or any(
                            char not in "0123456789abcdef"
                            for char in expected_hash.lower()
                        )
                    ):
                        raise CommandError(
                            f"Некорректный SHA-256: {name}"
                        )

                    if (
                        not isinstance(expected_size, int)
                        or expected_size < 0
                    ):
                        raise CommandError(
                            f"Некорректный размер файла: {name}"
                        )

                    if name not in names:
                        raise CommandError(
                            f"Файл отсутствует в архиве: {name}"
                        )

                    with archive.open(name) as file_obj:
                        actual_hash, actual_size = hash_stream(file_obj)

                    if actual_size != expected_size:
                        raise CommandError(
                            f"Не совпадает размер файла: {name}"
                        )

                    if actual_hash != expected_hash:
                        raise CommandError(
                            f"Не совпадает SHA-256: {name}"
                        )

                    statistics[component]["count"] += 1
                    statistics[component]["size"] += actual_size

                    if component == "database":
                        database_records.append(record)

                expected_names = seen_paths | {"manifest.json"}

                if set(names) != expected_names:
                    raise CommandError(
                        "Содержимое ZIP не совпадает с манифестом."
                    )

                components = manifest.get("components", {})

                for component in EXPECTED_COMPONENTS:
                    declared = components.get(component)

                    if not isinstance(declared, dict):
                        raise CommandError(
                            f"Нет сведений о компоненте {component}."
                        )

                    if (
                        declared.get("file_count")
                        != statistics[component]["count"]
                    ):
                        raise CommandError(
                            f"Не совпадает число файлов: {component}"
                        )

                    if (
                        declared.get("total_size_bytes")
                        != statistics[component]["size"]
                    ):
                        raise CommandError(
                            f"Не совпадает общий размер: {component}"
                        )

                if len(database_records) != 1:
                    raise CommandError(
                        "В архиве должен быть ровно один дамп БД."
                    )

                dump_record = database_records[0]

                if not dump_record["path"].startswith("database/"):
                    raise CommandError(
                        "Дамп БД находится в неожиданном каталоге."
                    )

                self.stdout.write(
                    "Контрольные суммы совпадают."
                )

                # Извлекаем только дамп базы во временный каталог.
                with tempfile.TemporaryDirectory(
                    prefix="backup_verify_"
                ) as temp_directory:

                    dump_path = (
                        Path(temp_directory)
                        / "database.dump"
                    )

                    with archive.open(
                        dump_record["path"]
                    ) as source:
                        with dump_path.open("wb") as target:
                            shutil.copyfileobj(
                                source,
                                target,
                                length=CHUNK_SIZE,
                            )

                    self.stdout.write(
                        "Проверяем структуру дампа PostgreSQL..."
                    )

                    result = subprocess.run(
                        [
                            str(pg_restore),
                            "--list",
                            str(dump_path),
                        ],
                        capture_output=True,
                        text=True,
                    )

                    if result.returncode != 0:
                        raise CommandError(
                            "Дамп PostgreSQL не прошёл проверку:\n"
                            + result.stderr.strip()
                        )

        except zipfile.BadZipFile:
            raise CommandError(
                "Файл не является корректным ZIP-архивом."
            )

        except OSError as error:
            raise CommandError(
                f"Ошибка чтения резервной копии: {error}"
            )

        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS(
                "Резервная копия прошла все проверки!"
            )
        )

        for component, values in statistics.items():
            self.stdout.write(
                f"{component}: "
                f"{values['count']} файлов, "
                f"{values['size']:,} байт"
            )
