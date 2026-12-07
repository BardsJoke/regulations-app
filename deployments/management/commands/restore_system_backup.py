import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import zipfile

from io import StringIO
from pathlib import Path, PurePosixPath, PureWindowsPath
from uuid import uuid4

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import connections
from django.utils import timezone


CHUNK_SIZE = 1024 * 1024


def quote_identifier(value):
    """Безопасное экранирование идентификатора PostgreSQL."""
    return '"' + str(value).replace('"', '""') + '"'


def quote_literal(value):
    """Безопасное экранирование строкового литерала PostgreSQL."""
    return "'" + str(value).replace("'", "''") + "'"


def validate_component_path(value, component):
    """Проверяет относительный путь файла внутри компонента ZIP."""
    if not isinstance(value, str) or not value or "\x00" in value:
        raise CommandError("В манифесте обнаружен пустой или некорректный путь.")

    if "\\" in value:
        raise CommandError(f"Обратный слеш запрещён в пути архива: {value!r}")

    posix_path = PurePosixPath(value)
    windows_path = PureWindowsPath(value)

    if posix_path.is_absolute() or windows_path.drive or windows_path.root:
        raise CommandError(f"Абсолютный путь запрещён: {value!r}")

    if not posix_path.parts or posix_path.parts[0] != component:
        raise CommandError(
            f"Путь {value!r} не находится внутри компонента {component!r}."
        )

    if any(part in ("", ".", "..") for part in posix_path.parts):
        raise CommandError(f"Небезопасный путь в архиве: {value!r}")

    return Path(*posix_path.parts[1:])


class Command(BaseCommand):
    help = "Безопасно восстанавливает полную резервную копию системы."

    def add_arguments(self, parser):
        parser.add_argument(
            "archive",
            type=Path,
            help="ZIP-файл резервной копии.",
        )
        parser.add_argument(
            "--confirm-database",
            required=True,
            help="Точное имя рабочей базы для подтверждения замены.",
        )
        parser.add_argument(
            "--pg-bin",
            type=Path,
            default=None,
            help="Каталог с PostgreSQL Utilities.",
        )

    def handle(self, *args, **options):
        backup_path = options["archive"].expanduser().resolve()

        if not backup_path.is_file():
            raise CommandError(f"Архив не найден: {backup_path}")

        database = settings.DATABASES["default"]
        if "postgresql" not in database.get("ENGINE", ""):
            raise CommandError(
                "Восстановление поддерживается только для PostgreSQL."
            )

        database_name = str(database["NAME"])
        database_user = str(database["USER"])

        # 1. Обязательное подтверждение рабочей базы.
        if options["confirm_database"] != database_name:
            raise CommandError(
                "Подтверждение не совпадает с именем рабочей базы. "
                f"Для продолжения укажи: {database_name}"
            )

        self.stdout.write(
            self.style.WARNING(
                f"ВНИМАНИЕ: будет заменена база {database_name}, "
                "каталоги MEDIA и tests_packages."
            )
        )
        self.stdout.write(
            self.style.WARNING(
                "Перед запуском останови Django-сервер и процессы, "
                "которые могут изменять базу или файлы."
            )
        )

        # 2. PostgreSQL Utilities.
        pg_bin = Path(options["pg_bin"] or r"D:\Postgre\bin")
        pg_restore = pg_bin / ("pg_restore.exe" if os.name == "nt" else "pg_restore")
        psql = pg_bin / ("psql.exe" if os.name == "nt" else "psql")

        for executable in (pg_restore, psql):
            if not executable.is_file():
                raise CommandError(f"Не найдена утилита: {executable}")

        # 3. Подключение к PostgreSQL. Пароль не передаётся в аргументах процесса.
        env = os.environ.copy()
        password = database.get("PASSWORD")
        if password:
            env["PGPASSWORD"] = str(password)
        else:
            env.pop("PGPASSWORD", None)

        host = str(database.get("HOST") or "127.0.0.1")
        port = str(database.get("PORT") or "5432")

        def run_psql(db_name, sql):
            command = [
                str(psql),
                "--no-psqlrc",
                "--no-password",
                "--set=ON_ERROR_STOP=1",
                "--tuples-only",
                "--no-align",
                "--field-separator=|",
                "--host", host,
                "--port", port,
                "--username", database_user,
                "--dbname", db_name,
                "--command", sql,
            ]
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                env=env,
            )
            if result.returncode != 0:
                raise CommandError(
                    "Ошибка PostgreSQL:\n"
                    + (result.stderr.strip() or result.stdout.strip() or "Неизвестная ошибка.")
                )
            return result.stdout.strip()

        def database_exists(name):
            result = run_psql(
                "template1",
                "SELECT EXISTS ("
                "SELECT 1 FROM pg_database "
                f"WHERE datname = {quote_literal(name)}"
                ");",
            )
            return result.lower() == "t"

        # 4. Каталоги проекта. Проверяем symlink до resolve().
        base_dir = Path(settings.BASE_DIR).expanduser().resolve()

        media_setting = Path(settings.MEDIA_ROOT).expanduser()
        packages_setting = base_dir / "tests_packages"

        if media_setting.is_symlink() or packages_setting.is_symlink():
            raise CommandError(
                "Восстановление в символическую ссылку запрещено."
            )

        media_root = media_setting.resolve()
        packages_root = packages_setting.resolve()

        if (
            media_root == packages_root
            or media_root in packages_root.parents
            or packages_root in media_root.parents
        ):
            raise CommandError(
                "Каталоги MEDIA и tests_packages не должны пересекаться."
            )

        targets = {
            "media": media_root,
            "tests_packages": packages_root,
        }

        for target in targets.values():
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() and not target.is_dir():
                raise CommandError(f"Ожидался каталог: {target}")

        # 5. Независимая проверка архива и его манифеста.
        self.stdout.write("\n1. Проверяем архив...")
        call_command(
            "verify_system_backup",
            str(backup_path),
            pg_bin=pg_bin,
        )

        try:
            with zipfile.ZipFile(backup_path, mode="r") as archive:
                manifest = json.loads(
                    archive.read("manifest.json").decode("utf-8")
                )
        except (OSError, zipfile.BadZipFile, KeyError, ValueError, UnicodeDecodeError) as error:
            raise CommandError(
                f"Не удалось прочитать manifest.json: {error}"
            ) from error

        if manifest.get("format") != "regulations-system-backup":
            raise CommandError("Неизвестный формат резервной копии.")
        if manifest.get("format_version") != 1:
            raise CommandError("Неподдерживаемая версия резервной копии.")

        archive_database = manifest.get("database", {}).get("name")
        if archive_database != database_name:
            raise CommandError(
                "Архив создан для другой базы данных: "
                f"{archive_database!r}. Текущая база: {database_name!r}."
            )

        records = manifest.get("files")
        if not isinstance(records, list):
            raise CommandError("В манифесте отсутствует список файлов.")

        database_records = [
            record for record in records
            if isinstance(record, dict) and record.get("component") == "database"
        ]
        if len(database_records) != 1:
            raise CommandError("Архив должен содержать ровно один дамп БД.")

        for required_component in targets:
            if not any(
                isinstance(record, dict)
                and record.get("component") == required_component
                for record in records
            ):
                # Пустые MEDIA допустимы, но компонент должен быть объявлен.
                components = manifest.get("components", {})
                if required_component not in components:
                    raise CommandError(
                        f"В архиве отсутствует компонент {required_component}."
                    )

        # 6. Получаем кодировку, локаль и владельца текущей БД.
        metadata = run_psql(
            database_name,
            "SELECT pg_encoding_to_char(encoding), datcollate, datctype, "
            "pg_get_userbyid(datdba) "
            "FROM pg_database WHERE datname = current_database();",
        )
        parts = metadata.split("|")
        if len(parts) != 4:
            raise CommandError("Не удалось получить параметры рабочей базы.")

        encoding, collate, ctype, owner = parts
        if owner != database_user:
            raise CommandError(
                "Пользователь приложения не является владельцем базы. "
                "Автоматическая замена небезопасна."
            )

        # 7. Уникальные имена временной и старой баз.
        safe_name = re.sub(r"[^a-zA-Z0-9_]+", "_", database_name).strip("_").lower()
        unique_id = uuid4().hex[:8]
        staging_database = f"{safe_name[:20]}_restore_{unique_id}"
        old_database = f"{safe_name[:20]}_old_{unique_id}"
        timestamp = timezone.localtime().strftime("%Y%m%d_%H%M%S")

        # 8. Состояние переключения. Каждая операция регистрируется ДО rename.
        staging_directories = {}
        directory_swap_states = []
        old_directory_paths = {}
        staging_database_created = False
        staging_database_promoted = False
        database_swapped = False
        original_database_blocked = False
        original_database_renamed = False
        safety_archive = None
        restore_succeeded = False
        manual_recovery_required = False

        for component, target in targets.items():
            try:
                staging_directories[component] = Path(
                    tempfile.mkdtemp(
                        prefix=f".{target.name}.restore_",
                        dir=target.parent,
                    )
                )
            except OSError as error:
                raise CommandError(
                    f"Не удалось создать временный каталог рядом с {target}: {error}"
                ) from error

        def rename_with_retries(source, destination, description, attempts=5):
            """Переименовывает каталог с повторами при кратковременной блокировке Windows."""
            last_error = None
            for attempt in range(1, attempts + 1):
                if not source.exists():
                    raise CommandError(f"Не найден исходный каталог: {source}")
                if destination.exists():
                    raise CommandError(f"Целевой каталог уже существует: {destination}")
                try:
                    source.rename(destination)
                    return
                except PermissionError as error:
                    last_error = error
                    if os.name != "nt" or attempt == attempts:
                        break
                    self.stdout.write(
                        f"Каталог временно занят ({description}). "
                        f"Повторная попытка {attempt + 1}/{attempts}..."
                    )
                    time.sleep(0.5 * attempt)
                except OSError as error:
                    raise CommandError(
                        f"Не удалось выполнить операцию «{description}»: {error}"
                    ) from error

            raise CommandError(
                f"Windows не разрешает выполнить операцию «{description}».\n"
                f"Источник: {source}\nНазначение: {destination}\n"
                "Закрой Django-сервер, Проводник и другие процессы, "
                "которые могут использовать эти каталоги."
            ) from last_error

        def rollback_directories():
            """Возвращает старые каталоги в обратном порядке; ничего не удаляет."""
            errors = []
            for state in reversed(directory_swap_states):
                component = state["component"]
                target = state["target"]
                old_path = state["old_path"]
                try:
                    if state["new_moved"] and target.exists():
                        failed_path = target.with_name(
                            f"{target.name}.failed_restore_{uuid4().hex[:8]}"
                        )
                        rename_with_retries(
                            target,
                            failed_path,
                            f"сохранение неудачного {component}",
                        )
                        state["new_moved"] = False
                        state["failed_path"] = failed_path

                    if state["old_moved"] and old_path.exists():
                        if target.exists():
                            raise CommandError(
                                f"Невозможно вернуть {component}: путь занят: {target}"
                            )
                        rename_with_retries(
                            old_path,
                            target,
                            f"возврат исходного {component}",
                        )
                        state["old_moved"] = False
                        old_directory_paths.pop(component, None)
                except Exception as error:
                    errors.append(f"{component}: {error}")
            return errors

        try:
            # 9. Подготавливаем файлы в соседних временных каталогах.
            self.stdout.write("\n2. Подготавливаем MEDIA и тестовые пакеты...")
            extracted_counts = {component: 0 for component in targets}

            with zipfile.ZipFile(backup_path, mode="r") as archive:
                zip_infos = {info.filename: info for info in archive.infolist()}

                for record in records:
                    if not isinstance(record, dict):
                        raise CommandError("Некорректная запись в манифесте.")

                    component = record.get("component")
                    if component not in targets:
                        continue

                    archive_name = record.get("path")
                    relative_path = validate_component_path(archive_name, component)
                    info = zip_infos.get(archive_name)
                    if info is None or info.is_dir():
                        raise CommandError(
                            f"Файл отсутствует в ZIP или является каталогом: {archive_name}"
                        )

                    unix_mode = (info.external_attr >> 16) & 0xFFFF
                    if stat.S_ISLNK(unix_mode):
                        raise CommandError(
                            f"Символические ссылки в резервной копии запрещены: {archive_name}"
                        )

                    staging_root = staging_directories[component].resolve()
                    destination = staging_root / relative_path
                    destination.parent.mkdir(parents=True, exist_ok=True)

                    if not destination.resolve().is_relative_to(staging_root):
                        raise CommandError(f"Небезопасный путь: {archive_name}")

                    with archive.open(archive_name, "r") as source:
                        with destination.open("wb") as target_file:
                            shutil.copyfileobj(source, target_file, length=CHUNK_SIZE)

                    if destination.stat().st_size != record.get("size_bytes"):
                        raise CommandError(
                            f"Размер извлечённого файла не совпадает: {archive_name}"
                        )
                    extracted_counts[component] += 1

            # 10. Извлекаем PostgreSQL dump во временный файл.
            with tempfile.TemporaryDirectory(prefix="regulations_restore_") as temp_directory:
                dump_path = Path(temp_directory) / "database.dump"
                dump_record = database_records[0]

                with zipfile.ZipFile(backup_path, mode="r") as archive:
                    with archive.open(dump_record["path"], "r") as source:
                        with dump_path.open("wb") as target_file:
                            shutil.copyfileobj(source, target_file, length=CHUNK_SIZE)

                if not dump_path.is_file() or dump_path.stat().st_size == 0:
                    raise CommandError("Дамп PostgreSQL пуст или отсутствует.")

                # 11. Создаём временную БД с локалью исходной БД.
                self.stdout.write("\n3. Создаём временную базу PostgreSQL...")
                create_database_sql = (
                    f"CREATE DATABASE {quote_identifier(staging_database)} "
                    f"WITH OWNER = {quote_identifier(database_user)} "
                    "TEMPLATE = template0 "
                    f"ENCODING = {quote_literal(encoding)} "
                    f"LC_COLLATE = {quote_literal(collate)} "
                    f"LC_CTYPE = {quote_literal(ctype)};"
                )
                run_psql("template1", create_database_sql)
                staging_database_created = True

                # 12. Восстанавливаем PostgreSQL.
                self.stdout.write("\n4. Восстанавливаем PostgreSQL...")
                restore_command = [
                    str(pg_restore),
                    "--host", host,
                    "--port", port,
                    "--username", database_user,
                    "--no-password",
                    "--exit-on-error",
                    "--single-transaction",
                    "--no-owner",
                    "--no-acl",
                    "--dbname", staging_database,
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
                        "Не удалось восстановить PostgreSQL:\n"
                        + (result.stderr.strip() or result.stdout.strip() or "Неизвестная ошибка.")
                    )
                self.stdout.write(self.style.SUCCESS("Дамп PostgreSQL восстановлен."))

                # 13. Проверяем структуру восстановленной базы.
                self.stdout.write("\n5. Проверяем восстановленную базу...")
                statistics = run_psql(
                    staging_database,
                    "SELECT (SELECT COUNT(*) FROM pg_catalog.pg_tables "
                    "WHERE schemaname = 'public')::text || '|' || "
                    "(SELECT COUNT(*) FROM public.django_migrations)::text;",
                )
                try:
                    table_count, migration_count = map(int, statistics.split("|"))
                except (ValueError, TypeError) as error:
                    raise CommandError(
                        "Не удалось проверить восстановленную базу."
                    ) from error

                if table_count <= 0 or migration_count <= 0:
                    raise CommandError(
                        "Восстановленная база не прошла проверку структуры."
                    )

                self.stdout.write(
                    self.style.SUCCESS(
                        f"Таблиц: {table_count}; "
                        f"записей django_migrations: {migration_count}"
                    )
                )

            # 14. Создаём защитную копию ещё до изменения рабочих путей.
            self.stdout.write("\n6. Создаём защитную копию текущей системы...")
            backup_root = Path(
                getattr(
                    settings,
                    "SYSTEM_BACKUP_ROOT",
                    base_dir.parent / f"{base_dir.name}_Backups",
                )
            ).expanduser().resolve()
            backup_root.mkdir(parents=True, exist_ok=True)

            previous_archives = {
                path.resolve()
                for path in backup_root.glob("regulations_system_backup_*.zip")
            }
            backup_output = StringIO()
            call_command(
                "create_system_backup",
                backup_dir=backup_root,
                pg_bin=pg_bin,
                stdout=backup_output,
            )
            new_archives = [
                path.resolve()
                for path in backup_root.glob("regulations_system_backup_*.zip")
                if path.resolve() not in previous_archives
            ]
            if len(new_archives) != 1:
                raise CommandError(
                    "Не удалось однозначно определить созданную защитную копию."
                )

            safety_archive = new_archives[0]
            self.stdout.write(backup_output.getvalue())
            self.stdout.write(
                self.style.SUCCESS(f"Защитная копия сохранена: {safety_archive}")
            )

            # 15. Переключаем каталоги. Состояние регистрируется ДО rename.
            self.stdout.write("\n7. Переключаем файловые каталоги...")
            for component, target in targets.items():
                staging = staging_directories[component]
                old_path = target.with_name(
                    f"{target.name}.before_restore_{timestamp}_{unique_id}"
                )

                state = {
                    "component": component,
                    "target": target,
                    "staging": staging,
                    "old_path": old_path,
                    "old_moved": False,
                    "new_moved": False,
                    "failed_path": None,
                }
                directory_swap_states.append(state)

                if old_path.exists():
                    raise CommandError(
                        f"Каталог для сохранения старых данных уже существует: {old_path}"
                    )

                if target.exists():
                    rename_with_retries(
                        target,
                        old_path,
                        f"сохранение прежнего {component}",
                    )
                    state["old_moved"] = True
                    old_directory_paths[component] = old_path

                rename_with_retries(
                    staging,
                    target,
                    f"установка восстановленного {component}",
                )
                state["new_moved"] = True

                self.stdout.write(
                    self.style.SUCCESS(f"Каталог {component} успешно переключён.")
                )

            # 16. Переключаем БД. До этого момента рабочая БД не менялась.
            self.stdout.write("\n8. Переключаем рабочую базу данных...")
            connections.close_all()

            try:
                run_psql(
                    "template1",
                    f"ALTER DATABASE {quote_identifier(database_name)} "
                    "WITH ALLOW_CONNECTIONS false;",
                )
                original_database_blocked = True

                run_psql(
                    "template1",
                    "SELECT pg_terminate_backend(pid) "
                    "FROM pg_stat_activity "
                    f"WHERE datname = {quote_literal(database_name)} "
                    "AND pid <> pg_backend_pid();",
                )

                run_psql(
                    "template1",
                    f"ALTER DATABASE {quote_identifier(database_name)} "
                    f"RENAME TO {quote_identifier(old_database)};",
                )
                original_database_renamed = True

                run_psql(
                    "template1",
                    f"ALTER DATABASE {quote_identifier(staging_database)} "
                    f"RENAME TO {quote_identifier(database_name)};",
                )
                staging_database_promoted = True
                database_swapped = True

            except CommandError:
                # Если переключение не завершилось, пытаемся вернуть прежнюю БД.
                rollback_database_errors = []

                if original_database_renamed:
                    try:
                        if not database_exists(database_name):
                            run_psql(
                                "template1",
                                f"ALTER DATABASE {quote_identifier(old_database)} "
                                f"RENAME TO {quote_identifier(database_name)};",
                            )
                            original_database_renamed = False
                    except CommandError as error:
                        rollback_database_errors.append(str(error))

                if original_database_blocked and database_exists(database_name):
                    try:
                        run_psql(
                            "template1",
                            f"ALTER DATABASE {quote_identifier(database_name)} "
                            "WITH ALLOW_CONNECTIONS true;",
                        )
                        original_database_blocked = False
                    except CommandError as error:
                        rollback_database_errors.append(str(error))

                if rollback_database_errors:
                    manual_recovery_required = True
                    self.stderr.write(
                        self.style.ERROR(
                            "Не удалось полностью вернуть исходное состояние БД. "
                            "Не удаляй старую и временную базы.\n"
                            + "\n".join(rollback_database_errors)
                        )
                    )
                raise

            restore_succeeded = True

        except Exception:
            # Если БД ещё не переключена, возвращаем старые каталоги.
            if not database_swapped and directory_swap_states:
                rollback_errors = rollback_directories()
                if rollback_errors:
                    manual_recovery_required = True
                    self.stderr.write(
                        self.style.ERROR(
                            "Не удалось полностью вернуть исходные каталоги:\n"
                            + "\n".join(rollback_errors)
                        )
                    )
                else:
                    self.stdout.write(
                        self.style.SUCCESS(
                            "Исходное состояние файловых каталогов восстановлено."
                        )
                    )
            raise

        finally:
            # Удаляем временную БД только если рабочее имя исходной БД доступно.
            # Если исходную БД не удалось вернуть, оставляем все базы для ручной проверки.
            if staging_database_created and not staging_database_promoted:
                try:
                    if database_exists(database_name):
                        run_psql(
                            "template1",
                            f"DROP DATABASE IF EXISTS {quote_identifier(staging_database)} "
                            "WITH (FORCE);",
                        )
                    else:
                        manual_recovery_required = True
                        self.stderr.write(
                            self.style.ERROR(
                                "Рабочее имя исходной БД отсутствует. "
                                f"Временная БД {staging_database} сохранена для ручной проверки."
                            )
                        )
                except CommandError as error:
                    manual_recovery_required = True
                    self.stderr.write(
                        self.style.WARNING(
                            f"Не удалось удалить временную базу {staging_database}: {error}"
                        )
                    )

            # Не удаляем остатки staging-каталогов автоматически.
            # Они могут понадобиться для ручного восстановления после сбоя.
            for component, staging in staging_directories.items():
                if staging.exists():
                    self.stderr.write(
                        self.style.WARNING(
                            f"Временный каталог сохранён для проверки: {component}: {staging}"
                        )
                    )

        if not restore_succeeded:
            raise CommandError("Восстановление не завершилось успешно.")

        # 17. Итог.
        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS("ВОССТАНОВЛЕНИЕ СИСТЕМЫ УСПЕШНО ЗАВЕРШЕНО!")
        )
        self.stdout.write(f"Рабочая база: {database_name}")
        self.stdout.write(f"Предыдущая база сохранена: {old_database}")
        self.stdout.write(f"Защитная копия: {safety_archive}")

        for component, old_path in old_directory_paths.items():
            self.stdout.write(
                f"Предыдущий каталог {component}: {old_path}"
            )

        self.stdout.write(
            self.style.WARNING(
                "Старые база и каталоги не удалены. "
                "Проверь работу приложения перед их удалением."
            )
        )

        if manual_recovery_required:
            self.stdout.write(
                self.style.ERROR(
                    "Обнаружено состояние, требующее ручной проверки."
                )
            )
