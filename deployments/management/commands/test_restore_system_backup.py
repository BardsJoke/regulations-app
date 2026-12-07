
import json
import os
import re
import shutil
import subprocess
import tempfile
import zipfile

from pathlib import Path, PurePosixPath
from uuid import uuid4

from django.conf import settings
from django.core.management import BaseCommand, CommandError, call_command


CHUNK_SIZE = 1024 * 1024


def quote_identifier(value):
    """Безопасное экранирование идентификатора PostgreSQL."""
    return '"' + str(value).replace('"', '""') + '"'


class Command(BaseCommand):
    help = "Проверяет восстановление резервной копии в отдельную БД."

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
            help="Каталог с PostgreSQL Utilities.",
        )
        parser.add_argument(
            "--keep-test-db",
            action="store_true",
            help="Не удалять временную БД после успешной проверки.",
        )

    def handle(self, *args, **options):
        backup_path = options["archive"].expanduser().resolve()

        if not backup_path.is_file():
            raise CommandError(
                f"Архив не найден: {backup_path}"
            )

        database = settings.DATABASES["default"]

        if "postgresql" not in database.get("ENGINE", ""):
            raise CommandError(
                "Для теста восстановления требуется PostgreSQL."
            )

        pg_bin = Path(
            options["pg_bin"] or r"D:\Postgre\bin"
        )

        pg_restore = pg_bin / (
            "pg_restore.exe" if os.name == "nt" else "pg_restore"
        )
        psql = pg_bin / (
            "psql.exe" if os.name == "nt" else "psql"
        )

        for executable in (pg_restore, psql):
            if not executable.is_file():
                raise CommandError(
                    f"Не найдена утилита: {executable}"
                )

        # Получаем пароль из настроек Django.
        env = os.environ.copy()
        password = database.get("PASSWORD")

        if password:
            env["PGPASSWORD"] = str(password)
        else:
            env.pop("PGPASSWORD", None)

        # Создаём уникальное имя временной базы.
        original_name = str(database["NAME"])
        safe_name = re.sub(
            r"[^a-zA-Z0-9_]+",
            "_",
            original_name,
        ).strip("_").lower()

        test_database = (
            f"{safe_name[:20]}_restore_{uuid4().hex[:8]}"
        )

        source_database = original_name
        database_user = database.get("USER")

        def run_psql(db_name, sql):
            command = [
                str(psql),
                "--no-psqlrc",
                "--no-password",
                "--set=ON_ERROR_STOP=1",
                "--tuples-only",
                "--no-align",
            ]

            if database.get("HOST"):
                command.extend([
                    "--host",
                    str(database["HOST"]),
                ])

            if database.get("PORT"):
                command.extend([
                    "--port",
                    str(database["PORT"]),
                ])

            if database_user:
                command.extend([
                    "--username",
                    str(database_user),
                ])

            command.extend([
                "--dbname",
                db_name,
                "--command",
                sql,
            ])

            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                env=env,
            )

            if result.returncode != 0:
                raise CommandError(
                    "Ошибка PostgreSQL:\n"
                    + (
                        result.stderr.strip()
                        or result.stdout.strip()
                        or "Неизвестная ошибка."
                    )
                )

            return result.stdout.strip()

        def database_statistics(db_name):
            sql = """
                SELECT
                    (
                        SELECT COUNT(*)
                        FROM pg_catalog.pg_tables
                        WHERE schemaname = 'public'
                    )::text
                    || '|'
                    ||
                    (
                        SELECT COUNT(*)
                        FROM public.django_migrations
                    )::text;
            """

            result = run_psql(db_name, sql)

            try:
                table_count, migration_count = map(
                    int,
                    result.split("|"),
                )
            except (ValueError, TypeError):
                raise CommandError(
                    f"Не удалось проверить таблицы базы {db_name}."
                )

            return table_count, migration_count

        database_created = False
        success = False
        keep_database = options["keep_test_db"]

        self.stdout.write(
            self.style.NOTICE(
                "Начинаем тестовое восстановление."
            )
        )

        # Сначала выполняем независимую проверку самого архива.
        self.stdout.write(
            "\n1. Проверяем архив перед восстановлением..."
        )

        call_command(
            "verify_system_backup",
            str(backup_path),
            pg_bin=pg_bin,
        )

        # --------------------------------------------------
        # Подготовка временных файлов
        # --------------------------------------------------

        try:
            with tempfile.TemporaryDirectory(
                prefix="regulations_restore_test_"
            ) as temporary_directory:

                temp_root = Path(temporary_directory)

                dump_path = temp_root / "database.dump"
                staging_root = temp_root / "restored_files"

                self.stdout.write(
                    "\n2. Подготавливаем файлы из архива..."
                )

                with zipfile.ZipFile(
                    backup_path,
                    mode="r",
                ) as archive:

                    manifest = json.loads(
                        archive.read("manifest.json").decode("utf-8")
                    )

                    database_records = [
                        item
                        for item in manifest["files"]
                        if item["component"] == "database"
                    ]

                    if len(database_records) != 1:
                        raise CommandError(
                            "В архиве должен быть ровно один дамп БД."
                        )

                    dump_record = database_records[0]

                    with archive.open(
                        dump_record["path"]
                    ) as source:
                        with dump_path.open("wb") as target:
                            shutil.copyfileobj(
                                source,
                                target,
                                length=CHUNK_SIZE,
                            )

                    extracted_statistics = {
                        "media": {"count": 0, "size": 0},
                        "tests_packages": {"count": 0, "size": 0},
                    }

                    for record in manifest["files"]:
                        component = record["component"]

                        if component not in extracted_statistics:
                            continue

                        archive_name = record["path"]
                        prefix = component + "/"

                        if not archive_name.startswith(prefix):
                            raise CommandError(
                                f"Некорректный путь: {archive_name}"
                            )

                        relative = PurePosixPath(
                            archive_name
                        ).relative_to(component)

                        if (
                            not relative.parts
                            or any(
                                part in ("", ".", "..")
                                for part in relative.parts
                            )
                        ):
                            raise CommandError(
                                f"Небезопасный путь: {archive_name}"
                            )

                        component_root = (
                            staging_root / component
                        ).resolve()

                        target_path = (
                            component_root
                            / Path(*relative.parts)
                        )

                        target_path.parent.mkdir(
                            parents=True,
                            exist_ok=True,
                        )

                        if not target_path.resolve().is_relative_to(
                            component_root
                        ):
                            raise CommandError(
                                f"Файл выходит за пределы каталога: {archive_name}"
                            )

                        with archive.open(archive_name) as source:
                            with target_path.open("wb") as target:
                                shutil.copyfileobj(
                                    source,
                                    target,
                                    length=CHUNK_SIZE,
                                )

                        if (
                            target_path.stat().st_size
                            != record["size_bytes"]
                        ):
                            raise CommandError(
                                f"Ошибка извлечения: {archive_name}"
                            )

                        extracted_statistics[component]["count"] += 1
                        extracted_statistics[component]["size"] += (
                            target_path.stat().st_size
                        )

                if not dump_path.exists() or dump_path.stat().st_size == 0:
                    raise CommandError(
                        "Дамп PostgreSQL отсутствует или пуст."
                    )

                # --------------------------------------------------
                # Создание изолированной базы
                # --------------------------------------------------

                self.stdout.write(
                    "\n3. Создаём временную базу PostgreSQL..."
                )

                encoding = run_psql(
                    source_database,
                    """
                    SELECT pg_encoding_to_char(encoding)
                    FROM pg_database
                    WHERE datname = current_database();
                    """,
                )

                if not re.fullmatch(r"[A-Za-z0-9_-]+", encoding):
                    raise CommandError(
                        "Не удалось определить кодировку базы."
                    )

                owner_clause = ""

                if database_user:
                    owner_clause = (
                        f" OWNER {quote_identifier(database_user)}"
                    )

                create_sql = (
                    f"CREATE DATABASE {quote_identifier(test_database)}"
                    f"{owner_clause}"
                    f" TEMPLATE template0"
                    f" ENCODING '{encoding}';"
                )

                run_psql(source_database, create_sql)
                database_created = True

                self.stdout.write(
                    self.style.SUCCESS(
                        f"Временная база создана: {test_database}"
                    )
                )

                # --------------------------------------------------
                # Восстановление дампа
                # --------------------------------------------------

                self.stdout.write(
                    "\n4. Восстанавливаем PostgreSQL..."
                )

                restore_command = [
                    str(pg_restore),

                    # Подключение к тому же серверу и под тем же пользователем,
                    # которые используются в настройках Django.
                    "--host",
                    str(database.get("HOST") or "127.0.0.1"),

                    "--port",
                    str(database.get("PORT") or "5432"),

                    "--username",
                    str(database["USER"]),

                    # Не запрашивать пароль интерактивно.
                    # Он уже передаётся через переменную окружения PGPASSWORD.
                    "--no-password",

                    # Параметры безопасного восстановления.
                    "--exit-on-error",
                    "--single-transaction",
                    "--no-owner",
                    "--no-acl",

                    "--dbname",
                    test_database,
                    str(dump_path),
                ]

                result = subprocess.run(
                    restore_command,
                    capture_output=True,
                    text=True,
                    env=env,
                )

                if result.returncode != 0:
                    raise CommandError(
                        "Ошибка восстановления PostgreSQL:\n"
                        + (
                            result.stderr.strip()
                            or result.stdout.strip()
                            or "Неизвестная ошибка."
                        )
                    )

                self.stdout.write(
                    self.style.SUCCESS(
                        "Дамп успешно восстановлен."
                    )
                )

                # --------------------------------------------------
                # Проверка восстановленной базы
                # --------------------------------------------------

                self.stdout.write(
                    "\n5. Проверяем восстановленные данные..."
                )

                source_stats = database_statistics(
                    source_database
                )

                restored_stats = database_statistics(
                    test_database
                )

                if source_stats != restored_stats:
                    raise CommandError(
                        "Показатели таблиц и миграций не совпадают.\n"
                        f"Исходная БД: {source_stats}\n"
                        f"Тестовая БД: {restored_stats}\n"
                        "Возможно, исходная база изменилась после создания архива."
                    )

                self.stdout.write(
                    self.style.SUCCESS(
                        f"Количество таблиц: {restored_stats[0]}"
                    )
                )

                self.stdout.write(
                    self.style.SUCCESS(
                        f"Записей в django_migrations: {restored_stats[1]}"
                    )
                )

                self.stdout.write(
                    "\n6. Проверяем восстановленные файлы..."
                )

                for component, values in extracted_statistics.items():
                    self.stdout.write(
                        f"{component}: "
                        f"{values['count']} файлов, "
                        f"{values['size']:,} байт"
                    )

                success = True

        finally:
            # При обычном тесте удаляем временную базу.
            # При ошибке удаляем её всегда.
            if database_created and (
                not keep_database or not success
            ):
                try:
                    run_psql(
                        source_database,
                        (
                            f"DROP DATABASE IF EXISTS "
                            f"{quote_identifier(test_database)} "
                            f"WITH (FORCE);"
                        ),
                    )

                    self.stdout.write(
                        "\nВременная база удалена."
                    )

                except CommandError as error:
                    self.stderr.write(
                        self.style.WARNING(
                            "Не удалось удалить тестовую базу. "
                            f"Проверь её вручную: {test_database}\n"
                            f"{error}"
                        )
                    )

        # --------------------------------------------------
        # Итог
        # --------------------------------------------------

        if not success:
            raise CommandError(
                "Тестовое восстановление не завершилось успешно."
            )

        self.stdout.write("")

        self.stdout.write(
            self.style.SUCCESS(
                "ТЕСТОВОЕ ВОССТАНОВЛЕНИЕ УСПЕШНО!"
            )
        )

        if keep_database:
            self.stdout.write(
                f"Тестовая база сохранена: {test_database}"
            )
        else:
            self.stdout.write(
                "Рабочая база не изменялась. "
                "Временная база удалена."
            )
