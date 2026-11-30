
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.test import TestCase
from django.utils import timezone

from access.models import ModuleRole, RoleAssignment
from audit.models import AuditEvent
from audit.services import AuditAction
from catalogs.models import (
    CardStatus,
    CardStatusCode,
    MuseumSoftware,
    SoftwareType,
)
from deployments.models import (
    DeploymentAdapterType,
    DeploymentEnvironment,
    DeploymentTarget,
)

from .models import (
    ApprovalDecision,
    ApprovalRecord,
    ChangeTicket,
    PlanStep,
    StepKind,
)

from .permissions import ChangeTicketPermissionPolicy

from .services import (
    ChangeWorkflowError,
    add_plan_step,
    update_plan_step,
    delete_plan_step,
    approve_ticket,
    cancel_ticket,
    create_draft,
    reject_ticket,
    reschedule_ticket,
    submit_for_approval,
    update_draft,
)


User = get_user_model()


class ChangeWorkflowTests(TestCase):
    """
    Проверка основных правил бизнес-процесса карточек изменений.
    """

    def setUp(self):
        # Создаём тестовых пользователей.
        self.executor = User.objects.create_user(
            username="test_executor",
            email="executor@example.test",
            password="test-password",
        )

        self.approver = User.objects.create_user(
            username="test_approver",
            email="approver@example.test",
            password="test-password",
        )

        # Назначаем роли внутри модуля.
        RoleAssignment.objects.create(
            user=self.executor,
            role=ModuleRole.EXECUTOR,
        )

        RoleAssignment.objects.create(
            user=self.approver,
            role=ModuleRole.APPROVER,
        )

        # Создаём тестовое программное обеспечение.
        software_type = SoftwareType.objects.create(
            name="Тестовый тип ПО",
        )

        self.software = MuseumSoftware.objects.create(
            software_type=software_type,
            name="Тестовая музейная система",
            current_version="1.0",
        )

        # Создаём настроенную тестовую целевую установку.
        self.deployment_target = DeploymentTarget.objects.create(
            software=self.software,
            name="Тестовая установка",
            environment=DeploymentEnvironment.TEST,
            adapter_type=DeploymentAdapterType.LOCAL_FILESYSTEM,
            config_key="tests.museum_system",
            is_active=True,
        )

        # Плановое окно для тестов.
        self.window_start = timezone.now() + timedelta(days=2)
        self.window_end = self.window_start + timedelta(hours=2)

    def create_test_draft(self, *, add_backup_step=True):
        """
        Создаёт черновик и при необходимости
        добавляет обязательный шаг резервного копирования.
        """

        ticket = create_draft(
            actor=self.executor,
            deployment_target=self.deployment_target,
            source_version="1.0",
            target_version="1.1",
            risks="Тестовое описание рисков",
            window_start_at=self.window_start,
            window_end_at=self.window_end,
        )

        if add_backup_step:
            PlanStep.objects.create(
                ticket=ticket,
                step_order=1,
                step_kind=StepKind.BACKUP,
                name="Создать резервную копию",
                planned_duration_min=15,
            )

        return ticket

    def submit_test_draft(self):
        """Создаёт черновик и отправляет его на согласование."""

        ticket = self.create_test_draft()

        return submit_for_approval(
            ticket_id=ticket.pk,
            actor=self.executor,
        )

    def _assert_audit_event(self, *, ticket, actor, action):
        """Проверяет наличие события аудита для карточки."""

        event = AuditEvent.objects.get(
            action=action,
            object_type="changes.changeticket",
            object_id=ticket.pk,
        )

        self.assertEqual(event.user, actor)

        return event

    # -----------------------------------------------------
    # СОЗДАНИЕ КАРТОЧКИ
    # -----------------------------------------------------

    def test_executor_can_create_draft(self):
        ticket = self.create_test_draft()

        self.assertEqual(
            ticket.status.code,
            CardStatusCode.DRAFT,
        )

        self.assertEqual(
            ticket.created_by,
            self.executor,
        )

        self.assertEqual(
            ticket.deployment_target,
            self.deployment_target,
        )

        # ПО автоматически определяется через установку.
        self.assertEqual(
            ticket.software,
            self.software,
        )

        self._assert_audit_event(
            ticket=ticket,
            actor=self.executor,
            action=AuditAction.CHANGE_CREATED,
        )

    def test_approver_cannot_create_draft(self):
        with self.assertRaises(PermissionDenied):
            create_draft(
                actor=self.approver,
                deployment_target=self.deployment_target,
            )

    def test_executor_cannot_create_draft_for_inactive_target(self):
        DeploymentTarget.objects.filter(
            pk=self.deployment_target.pk,
        ).update(is_active=False)

        with self.assertRaises(ChangeWorkflowError):
            create_draft(
                actor=self.executor,
                deployment_target=self.deployment_target,
            )

        self.assertEqual(
            ChangeTicket.objects.count(),
            0,
        )

        self.assertFalse(
            AuditEvent.objects.filter(
                action=AuditAction.CHANGE_CREATED,
            ).exists()
        )

    # -----------------------------------------------------
    # РЕДАКТИРОВАНИЕ ЧЕРНОВИКА
    # -----------------------------------------------------

    def test_executor_can_update_draft(self):
        ticket = self.create_test_draft()

        result = update_draft(
            ticket_id=ticket.pk,
            actor=self.executor,
            deployment_target=self.deployment_target,
            source_version="1.0",
            target_version="1.2",
            risks="Обновлённое описание рисков",
            window_start_at=self.window_start,
            window_end_at=self.window_end,
        )

        self.assertEqual(
            result.target_version,
            "1.2",
        )

        self.assertEqual(
            result.risks,
            "Обновлённое описание рисков",
        )

        self.assertEqual(
            result.deployment_target,
            self.deployment_target,
        )

        event = self._assert_audit_event(
            ticket=ticket,
            actor=self.executor,
            action=AuditAction.CHANGE_UPDATED,
        )

        self.assertEqual(
            set(event.details["changed_fields"]),
            {"target_version", "risks"},
        )

    # -----------------------------------------------------
    # ОТПРАВКА НА СОГЛАСОВАНИЕ
    # -----------------------------------------------------

    def test_executor_can_submit_draft(self):
        ticket = self.submit_test_draft()

        self.assertEqual(
            ticket.status.code,
            CardStatusCode.PENDING,
        )

        self._assert_audit_event(
            ticket=ticket,
            actor=self.executor,
            action=AuditAction.CHANGE_SUBMITTED,
        )

    def test_submission_requires_backup_step(self):
        ticket = self.create_test_draft(
            add_backup_step=False,
        )

        with self.assertRaises(ChangeWorkflowError):
            submit_for_approval(
                ticket_id=ticket.pk,
                actor=self.executor,
            )

        ticket.refresh_from_db()

        self.assertEqual(
            ticket.status.code,
            CardStatusCode.DRAFT,
        )

        # Неуспешная отправка не должна создавать событие.
        self.assertFalse(
            AuditEvent.objects.filter(
                action=AuditAction.CHANGE_SUBMITTED,
                object_type="changes.changeticket",
                object_id=ticket.pk,
            ).exists()
        )

    def test_executor_cannot_submit_another_users_ticket(self):
        another_executor = User.objects.create_user(
            username="another_executor",
            email="another@example.test",
            password="test-password",
        )

        RoleAssignment.objects.create(
            user=another_executor,
            role=ModuleRole.EXECUTOR,
        )

        ticket = self.create_test_draft()

        with self.assertRaises(PermissionDenied):
            submit_for_approval(
                ticket_id=ticket.pk,
                actor=another_executor,
            )

    def test_legacy_ticket_without_target_cannot_be_submitted(self):
        """
        Историческая карточка без целевой установки
        должна сохраниться, но не может перейти к согласованию.
        """

        ticket = ChangeTicket.objects.create(
            software=self.software,
            created_by=self.executor,
            status=CardStatus.objects.get(
                code=CardStatusCode.DRAFT,
            ),
            source_version="1.0",
            target_version="1.1",
            window_start_at=self.window_start,
            window_end_at=self.window_end,
        )

        PlanStep.objects.create(
            ticket=ticket,
            step_order=1,
            step_kind=StepKind.BACKUP,
            name="Создать резервную копию",
            planned_duration_min=15,
        )

        self.assertIsNone(ticket.deployment_target_id)

        with self.assertRaises(ChangeWorkflowError):
            submit_for_approval(
                ticket_id=ticket.pk,
                actor=self.executor,
            )

        ticket.refresh_from_db()

        self.assertEqual(
            ticket.status.code,
            CardStatusCode.DRAFT,
        )

        self.assertFalse(
            AuditEvent.objects.filter(
                action=AuditAction.CHANGE_SUBMITTED,
                object_type="changes.changeticket",
                object_id=ticket.pk,
            ).exists()
        )

    # -----------------------------------------------------
    # СОГЛАСОВАНИЕ
    # -----------------------------------------------------

    def test_approver_can_approve_ticket(self):
        ticket = self.submit_test_draft()

        result = approve_ticket(
            ticket_id=ticket.pk,
            actor=self.approver,
            comment="План согласован.",
        )

        self.assertEqual(
            result.status.code,
            CardStatusCode.APPROVED,
        )

        self.assertEqual(
            result.approved_by,
            self.approver,
        )

        self.assertEqual(
            ApprovalRecord.objects.filter(
                ticket=ticket,
                decision=ApprovalDecision.APPROVED,
            ).count(),
            1,
        )

        self._assert_audit_event(
            ticket=ticket,
            actor=self.approver,
            action=AuditAction.CHANGE_APPROVED,
        )

    def test_approver_cannot_approve_own_ticket(self):
        ticket = ChangeTicket.objects.create(
            software=self.software,
            created_by=self.approver,
            status=CardStatus.objects.get(
                code=CardStatusCode.PENDING,
            ),
        )

        with self.assertRaises(PermissionDenied):
            approve_ticket(
                ticket_id=ticket.pk,
                actor=self.approver,
            )

        self.assertFalse(
            AuditEvent.objects.filter(
                action=AuditAction.CHANGE_APPROVED,
                object_id=ticket.pk,
            ).exists()
        )

    def test_approver_cannot_approve_when_target_becomes_inactive(self):
        ticket = self.submit_test_draft()

        DeploymentTarget.objects.filter(
            pk=self.deployment_target.pk,
        ).update(is_active=False)

        with self.assertRaises(ChangeWorkflowError):
            approve_ticket(
                ticket_id=ticket.pk,
                actor=self.approver,
            )

        ticket.refresh_from_db()

        self.assertEqual(
            ticket.status.code,
            CardStatusCode.PENDING,
        )

        self.assertFalse(
            ApprovalRecord.objects.filter(
                ticket=ticket,
                decision=ApprovalDecision.APPROVED,
            ).exists()
        )

        self.assertFalse(
            AuditEvent.objects.filter(
                action=AuditAction.CHANGE_APPROVED,
                object_id=ticket.pk,
            ).exists()
        )

    # -----------------------------------------------------
    # ОТКЛОНЕНИЕ
    # -----------------------------------------------------

    def test_rejection_returns_ticket_to_draft(self):
        ticket = self.submit_test_draft()

        result = reject_ticket(
            ticket_id=ticket.pk,
            actor=self.approver,
            comment="Необходимо уточнить план резервного копирования.",
        )

        self.assertEqual(
            result.status.code,
            CardStatusCode.DRAFT,
        )

        self.assertEqual(
            result.rejection_comment,
            "Необходимо уточнить план резервного копирования.",
        )

        self.assertEqual(
            ApprovalRecord.objects.filter(
                ticket=ticket,
                decision=ApprovalDecision.REJECTED,
            ).count(),
            1,
        )

        self._assert_audit_event(
            ticket=ticket,
            actor=self.approver,
            action=AuditAction.CHANGE_REJECTED,
        )

    def test_rejection_requires_comment(self):
        ticket = self.submit_test_draft()

        with self.assertRaises(ChangeWorkflowError):
            reject_ticket(
                ticket_id=ticket.pk,
                actor=self.approver,
                comment="   ",
            )

        ticket.refresh_from_db()

        self.assertEqual(
            ticket.status.code,
            CardStatusCode.PENDING,
        )

        self.assertEqual(
            ApprovalRecord.objects.filter(ticket=ticket).count(),
            0,
        )

        # Неуспешное отклонение не должно попадать
        # в журнал как завершённое действие.
        self.assertFalse(
            AuditEvent.objects.filter(
                action=AuditAction.CHANGE_REJECTED,
                object_type="changes.changeticket",
                object_id=ticket.pk,
            ).exists()
        )

    # -----------------------------------------------------
    # ПЕРЕНОС ПЛАНОВОГО ОКНА
    # -----------------------------------------------------

    def test_reschedule_from_pending_approves_ticket(self):
        ticket = self.submit_test_draft()

        new_start = self.window_start + timedelta(days=3)
        new_end = new_start + timedelta(hours=3)

        result = reschedule_ticket(
            ticket_id=ticket.pk,
            actor=self.approver,
            new_start_at=new_start,
            new_end_at=new_end,
            comment="Согласовано с новым временем.",
        )

        self.assertEqual(
            result.status.code,
            CardStatusCode.APPROVED,
        )

        self.assertEqual(
            result.window_start_at,
            new_start,
        )

        self.assertEqual(
            result.window_end_at,
            new_end,
        )

        record = ApprovalRecord.objects.get(
            ticket=ticket,
            decision=ApprovalDecision.RESCHEDULED,
        )

        self.assertEqual(
            record.old_start_at,
            self.window_start,
        )

        self.assertEqual(
            record.new_start_at,
            new_start,
        )

        event = self._assert_audit_event(
            ticket=ticket,
            actor=self.approver,
            action=AuditAction.CHANGE_RESCHEDULED,
        )

        self.assertEqual(
            event.details["approval_record_id"],
            str(record.pk),
        )

    def test_reschedule_approved_ticket_keeps_approved_status(self):
        ticket = self.submit_test_draft()

        approve_ticket(
            ticket_id=ticket.pk,
            actor=self.approver,
        )

        new_start = self.window_start + timedelta(days=5)
        new_end = new_start + timedelta(hours=2)

        result = reschedule_ticket(
            ticket_id=ticket.pk,
            actor=self.approver,
            new_start_at=new_start,
            new_end_at=new_end,
        )

        self.assertEqual(
            result.status.code,
            CardStatusCode.APPROVED,
        )

        self.assertEqual(
            ApprovalRecord.objects.filter(
                ticket=ticket,
                decision=ApprovalDecision.RESCHEDULED,
            ).count(),
            1,
        )

        self._assert_audit_event(
            ticket=ticket,
            actor=self.approver,
            action=AuditAction.CHANGE_RESCHEDULED,
        )

    # -----------------------------------------------------
    # ОТМЕНА
    # -----------------------------------------------------

    def test_approver_can_cancel_pending_ticket(self):
        ticket = self.submit_test_draft()

        result = cancel_ticket(
            ticket_id=ticket.pk,
            actor=self.approver,
            comment="Изменение больше не требуется.",
        )

        self.assertEqual(
            result.status.code,
            CardStatusCode.CANCELLED,
        )

        self.assertTrue(
            ApprovalRecord.objects.filter(
                ticket=ticket,
                decision=ApprovalDecision.CANCELLED,
            ).exists()
        )

        self._assert_audit_event(
            ticket=ticket,
            actor=self.approver,
            action=AuditAction.CHANGE_CANCELLED,
        )

    # -----------------------------------------------------
    # ИСТОРИЯ СОГЛАСОВАНИЙ
    # -----------------------------------------------------

    def test_approval_history_is_not_overwritten(self):
        ticket = self.submit_test_draft()

        reject_ticket(
            ticket_id=ticket.pk,
            actor=self.approver,
            comment="Нужно уточнить риски.",
        )

        # Исполнитель повторно отправляет карточку.
        submit_for_approval(
            ticket_id=ticket.pk,
            actor=self.executor,
        )

        approve_ticket(
            ticket_id=ticket.pk,
            actor=self.approver,
            comment="Теперь всё корректно.",
        )

        decisions = list(
            ApprovalRecord.objects
            .filter(ticket=ticket)
            .order_by("decided_at")
            .values_list("decision", flat=True)
        )

        self.assertEqual(
            decisions,
            [
                ApprovalDecision.REJECTED,
                ApprovalDecision.APPROVED,
            ],
        )

        # История аудита также сохраняет оба решения.
        self.assertEqual(
            AuditEvent.objects.filter(
                action=AuditAction.CHANGE_REJECTED,
                object_type="changes.changeticket",
                object_id=ticket.pk,
            ).count(),
            1,
        )

        self.assertEqual(
            AuditEvent.objects.filter(
                action=AuditAction.CHANGE_APPROVED,
                object_type="changes.changeticket",
                object_id=ticket.pk,
            ).count(),
            1,
        )

        self.assertEqual(
            AuditEvent.objects.filter(
                action=AuditAction.CHANGE_SUBMITTED,
                object_type="changes.changeticket",
                object_id=ticket.pk,
            ).count(),
            2,
        )
    
    # -----------------------------------------------------
    # УПРАВЛЕНИЕ ПЛАНОВЫМИ ШАГАМИ
    # -----------------------------------------------------

    def test_executor_can_add_plan_step(self):
        ticket = self.create_test_draft()

        step = add_plan_step(
            ticket_id=ticket.pk,
            actor=self.executor,
            step_kind=StepKind.UPDATE,
            name="Установить обновление",
            description="Установка новой версии ПО.",
            planned_duration_min=30,
        )

        self.assertEqual(step.step_order, 2)
        self.assertEqual(step.ticket, ticket)

        self.assertTrue(
            PlanStep.objects.filter(
                pk=step.pk,
                ticket=ticket,
            ).exists()
        )

        events = AuditEvent.objects.filter(
            action=AuditAction.CHANGE_UPDATED,
            object_type="changes.changeticket",
            object_id=ticket.pk,
        )

        self.assertTrue(
            any(
                event.details.get("operation") == "plan_step_added"
                for event in events
            )
        )

    def test_executor_can_update_plan_step(self):
        ticket = self.create_test_draft()
        step = ticket.plan_steps.get(step_order=1)

        result = update_plan_step(
            ticket_id=ticket.pk,
            step_id=step.pk,
            actor=self.executor,
            step_kind=StepKind.BACKUP,
            name="Создать полную резервную копию",
            description="Копирование файлов и данных.",
            planned_duration_min=25,
        )

        self.assertEqual(
            result.name,
            "Создать полную резервную копию",
        )

        self.assertEqual(result.planned_duration_min, 25)

        self.assertTrue(
            AuditEvent.objects.filter(
                action=AuditAction.CHANGE_UPDATED,
                object_type="changes.changeticket",
                object_id=ticket.pk,
            ).exists()
        )

    def test_executor_can_delete_last_plan_step(self):
        ticket = self.create_test_draft()

        step = add_plan_step(
            ticket_id=ticket.pk,
            actor=self.executor,
            step_kind=StepKind.UPDATE,
            name="Установить обновление",
            planned_duration_min=30,
        )

        delete_plan_step(
            ticket_id=ticket.pk,
            step_id=step.pk,
            actor=self.executor,
        )

        self.assertFalse(
            PlanStep.objects.filter(pk=step.pk).exists()
        )

        self.assertEqual(
            ticket.plan_steps.count(),
            1,
        )

    def test_cannot_delete_middle_plan_step(self):
        ticket = self.create_test_draft()

        second_step = add_plan_step(
            ticket_id=ticket.pk,
            actor=self.executor,
            step_kind=StepKind.UPDATE,
            name="Установить обновление",
            planned_duration_min=30,
        )

        add_plan_step(
            ticket_id=ticket.pk,
            actor=self.executor,
            step_kind=StepKind.VERIFICATION,
            name="Проверить результат",
            planned_duration_min=15,
        )

        with self.assertRaises(ChangeWorkflowError):
            delete_plan_step(
                ticket_id=ticket.pk,
                step_id=second_step.pk,
                actor=self.executor,
            )

        self.assertTrue(
            PlanStep.objects.filter(pk=second_step.pk).exists()
        )

    def test_plan_cannot_be_changed_after_submission(self):
        ticket = self.submit_test_draft()

        with self.assertRaises(ChangeWorkflowError):
            add_plan_step(
                ticket_id=ticket.pk,
                actor=self.executor,
                step_kind=StepKind.UPDATE,
                name="Запрещённый шаг",
                planned_duration_min=20,
            )

        step = ticket.plan_steps.get(step_order=1)

        with self.assertRaises(ChangeWorkflowError):
            update_plan_step(
                ticket_id=ticket.pk,
                step_id=step.pk,
                actor=self.executor,
                step_kind=StepKind.BACKUP,
                name="Попытка изменить утверждаемый план",
                planned_duration_min=30,
            )

        with self.assertRaises(ChangeWorkflowError):
            delete_plan_step(
                ticket_id=ticket.pk,
                step_id=step.pk,
                actor=self.executor,
            )

        self.assertEqual(ticket.plan_steps.count(), 1)



class ChangeTicketMultiRolePermissionTests(TestCase):
    """
    Проверка объединения прав пользователя с несколькими ролями.
    """

    def setUp(self):
        self.executor = User.objects.create_user(
            username="multi_role_executor",
            email="multi_role_executor@example.test",
            password="test-password",
        )

        self.other_user = User.objects.create_user(
            username="other_executor",
            email="other_executor@example.test",
            password="test-password",
        )

        # Один пользователь имеет две роли.
        RoleAssignment.objects.create(
            user=self.executor,
            role=ModuleRole.EXECUTOR,
        )

        RoleAssignment.objects.create(
            user=self.executor,
            role=ModuleRole.APPROVER,
        )

        software_type = SoftwareType.objects.create(
            name="Категория нескольких ролей",
        )

        self.software = MuseumSoftware.objects.create(
            software_type=software_type,
            name="Тестовое музейное ПО",
            current_version="1.0",
        )

        # Собственная историческая карточка исполнителя.
        self.own_ticket = ChangeTicket.objects.create(
            software=self.software,
            created_by=self.executor,
            status=CardStatus.objects.get(
                code=CardStatusCode.DRAFT,
            ),
            source_version="1.0",
            target_version="2.0",
        )

        # Чужая историческая карточка на согласовании.
        self.other_ticket = ChangeTicket.objects.create(
            software=self.software,
            created_by=self.other_user,
            status=CardStatus.objects.get(
                code=CardStatusCode.PENDING,
            ),
            source_version="1.0",
            target_version="2.0",
        )

        self.policy = ChangeTicketPermissionPolicy(ChangeTicket)

    def test_user_receives_permissions_from_both_roles(self):

        # Глобальные права объединяются.
        self.assertTrue(
            self.policy.user_has_permission(
                self.executor,
                "view",
            )
        )

        self.assertTrue(
            self.policy.user_has_permission(
                self.executor,
                "change",
            )
        )

        # Исполнитель может редактировать собственный черновик.
        self.assertTrue(
            self.policy.user_has_permission_for_instance(
                self.executor,
                "change",
                self.own_ticket,
            )
        )

        # Руководитель может просматривать чужую карточку
        # на согласовании.
        self.assertTrue(
            self.policy.user_has_permission_for_instance(
                self.executor,
                "view",
                self.other_ticket,
            )
        )

        # Но не может редактировать чужую карточку.
        self.assertFalse(
            self.policy.user_has_permission_for_instance(
                self.executor,
                "change",
                self.other_ticket,
            )
        )

        # Проверяем объединение карточек в queryset.
        visible_tickets = (
            self.policy.instances_user_has_any_permission_for(
                self.executor,
                {"view"},
            )
        )

        visible_ids = set(
            visible_tickets.values_list("pk", flat=True)
        )

        self.assertSetEqual(
            visible_ids,
            {
                self.own_ticket.pk,
                self.other_ticket.pk,
            },
        )


class PreflightTests(TestCase):
    """Тесты предварительной проверки карточки изменения."""

    def setUp(self):
        import tempfile
        import uuid
        from pathlib import Path

        from django.test import override_settings

        from access.models import ModuleRole, RoleAssignment
        from catalogs.models import (
            CardStatus,
            CardStatusCode,
            MuseumSoftware,
            SoftwareType,
        )
        from deployments.models import (
            DeploymentAdapterType,
            DeploymentEnvironment,
            DeploymentTarget,
        )

        # золированное временное хранилище файлов.
        self.media_tmp = tempfile.TemporaryDirectory(
            prefix="preflight-media-"
        )
        self.media_settings = override_settings(
            MEDIA_ROOT=self.media_tmp.name
        )
        self.media_settings.enable()
        self.addCleanup(self.media_settings.disable)
        self.addCleanup(self.media_tmp.cleanup)

        self.work_tmp = tempfile.TemporaryDirectory(
            prefix="preflight-work-"
        )
        self.addCleanup(self.work_tmp.cleanup)

        self.release_dir = Path(self.work_tmp.name) / "installed"
        self.release_dir.mkdir()
        (self.release_dir / "application.txt").write_text(
            "installed version 1.0",
            encoding="utf-8",
        )

        self.executor = User.objects.create_user(
            username="preflight_executor",
            email="preflight_executor@example.test",
            password="test-password",
        )
        self.approver = User.objects.create_user(
            username="preflight_approver",
            email="preflight_approver@example.test",
            password="test-password",
        )

        RoleAssignment.objects.create(
            user=self.executor,
            role=ModuleRole.EXECUTOR,
        )

        software_type = SoftwareType.objects.create(
            name=f"Preflight test type {uuid.uuid4().hex[:8]}",
        )

        self.software = MuseumSoftware.objects.create(
            software_type=software_type,
            name=f"Preflight test software {uuid.uuid4().hex[:8]}",
            current_version="1.0",
        )

        self.target = DeploymentTarget.objects.create(
            software=self.software,
            name="Preflight test target",
            environment=DeploymentEnvironment.TEST,
            adapter_type=DeploymentAdapterType.LOCAL_FILESYSTEM,
            config_key=f"tests.preflight_{uuid.uuid4().hex}",
            is_active=True,
        )

        self.approved_status = CardStatus.objects.get(
            code=CardStatusCode.APPROVED,
        )

    @staticmethod
    def make_zip(version="2.0"):
        import io
        import json
        import zipfile

        buffer = io.BytesIO()

        with zipfile.ZipFile(
            buffer,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
        ) as archive:
            archive.writestr(
                "manifest.json",
                json.dumps({"version": version}),
            )
            archive.writestr(
                "application.txt",
                "test application payload",
            )

        return buffer.getvalue()

    def create_ticket(self, payload=None, zip_version="2.0"):
        import hashlib

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.utils import timezone

        from catalogs.models import (
            SoftwarePackage,
            SoftwarePackageStatus,
        )
        from changes.models import ChangeTicket

        if payload is None:
            payload = self.make_zip(zip_version)

        digest = hashlib.sha256(payload).hexdigest()

        package = SoftwarePackage.objects.create(
            software=self.software,
            version="2.0",
            package_file=SimpleUploadedFile(
                "preflight-package.zip",
                payload,
                content_type="application/zip",
            ),
            original_filename="preflight-package.zip",
            sha256=digest,
            size_bytes=len(payload),
            manifest={"version": "2.0"},
            status=SoftwarePackageStatus.VALID,
            uploaded_by=self.executor,
            verified_at=timezone.now(),
        )

        ticket = ChangeTicket.objects.create(
            software=self.software,
            deployment_target=self.target,
            software_package=package,
            created_by=self.executor,
            approved_by=self.approver,
            status=self.approved_status,
            source_version="1.0",
            target_version="2.0",
            risks="Тест предварительной проверки",
            package_file=package.package_file.name,
            expected_sha256=digest,
        )

        return ticket

    def build_adapter(self):
        from pathlib import Path
        from types import SimpleNamespace

        from deployments.adapters.local_filesystem import (
            LocalFilesystemAdapter,
        )

        # Создаём экземпляр адаптера без загрузки реальной конфигурации
        # и без подключения к настоящей целевой установке.
        adapter = object.__new__(LocalFilesystemAdapter)
        adapter.target = self.target
        adapter.root = Path(self.work_tmp.name)

        adapter.archive_limits = {
            "max_entries": 1000,
            "max_file_size": 100 * 1024 * 1024,
            "max_total_size": 500 * 1024 * 1024,
            "max_compression_ratio": 200,
            "max_manifest_size": 1024 * 1024,
        }

        adapter.inspect = lambda: SimpleNamespace(
            installed=True,
            current_version="1.0",
            release_path=str(self.release_dir),
        )

        return adapter

    def run_preflight_for_test(self, ticket, *, enough_space=True):
        from unittest.mock import patch

        from changes.preflight import run_preflight

        adapter = self.build_adapter()

        disk_result = (
            enough_space,
            [
                "Тестовая проверка свободного места: "
                + ("достаточно" if enough_space else "недостаточно")
            ],
        )

        with (
            patch(
                "changes.preflight.get_deployment_adapter",
                return_value=adapter,
            ),
            patch(
                "changes.preflight._check_disk_space",
                return_value=disk_result,
            ),
        ):
            return run_preflight(
                ticket_id=ticket.pk,
                actor=self.executor,
            )

    def test_preflight_success(self):
        from changes.models import (
            CompatibilityStatus,
            ResourcesCheckStatus,
        )

        ticket = self.create_ticket()

        report = self.run_preflight_for_test(ticket)

        self.assertTrue(report.can_start)
        self.assertEqual(
            report.compatibility_status,
            CompatibilityStatus.COMPATIBLE,
        )
        self.assertEqual(
            report.resources_status,
            ResourcesCheckStatus.SUFFICIENT,
        )

        ticket.refresh_from_db()

        self.assertEqual(
            ticket.compatibility_status,
            CompatibilityStatus.COMPATIBLE,
        )
        self.assertEqual(
            ticket.resources_check_status,
            ResourcesCheckStatus.SUFFICIENT,
        )

    def test_preflight_rejects_damaged_zip(self):
        from changes.models import (
            CompatibilityStatus,
            ResourcesCheckStatus,
        )

        ticket = self.create_ticket(
            payload=b"This is not a valid ZIP archive",
        )

        report = self.run_preflight_for_test(ticket)

        self.assertFalse(report.can_start)
        self.assertEqual(
            report.compatibility_status,
            CompatibilityStatus.INCOMPATIBLE,
        )
        self.assertEqual(
            report.resources_status,
            ResourcesCheckStatus.NOT_CHECKED,
        )
        self.assertIn(
            "е удалось прочитать установочный ZIP-пакет",
            " ".join(report.messages),
        )

        ticket.refresh_from_db()

        self.assertEqual(
            ticket.compatibility_status,
            CompatibilityStatus.INCOMPATIBLE,
        )

    def test_preflight_rejects_zip_version_mismatch(self):
        from changes.models import CompatibilityStatus

        ticket = self.create_ticket(zip_version="9.9")

        report = self.run_preflight_for_test(ticket)

        self.assertFalse(report.can_start)
        self.assertEqual(
            report.compatibility_status,
            CompatibilityStatus.INCOMPATIBLE,
        )
        self.assertIn("9.9", " ".join(report.messages))

        ticket.refresh_from_db()

        self.assertEqual(
            ticket.compatibility_status,
            CompatibilityStatus.INCOMPATIBLE,
        )

    def test_preflight_rejects_insufficient_disk_space(self):
        from changes.models import (
            CompatibilityStatus,
            ResourcesCheckStatus,
        )

        ticket = self.create_ticket()

        report = self.run_preflight_for_test(
            ticket,
            enough_space=False,
        )

        # акет совместим, но запуск запрещён из-за недостатка места.
        self.assertEqual(
            report.compatibility_status,
            CompatibilityStatus.COMPATIBLE,
        )
        self.assertEqual(
            report.resources_status,
            ResourcesCheckStatus.INSUFFICIENT,
        )
        self.assertFalse(report.can_start)

        ticket.refresh_from_db()

        self.assertEqual(
            ticket.compatibility_status,
            CompatibilityStatus.COMPATIBLE,
        )
        self.assertEqual(
            ticket.resources_check_status,
            ResourcesCheckStatus.INSUFFICIENT,
        )
