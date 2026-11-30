from datetime import date, datetime, time

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET

from access.models import ModuleRole, RoleAssignment
from catalogs.models import CardStatusCode
from changes.models import ChangeTicket


PLANNING_ROLES = (
    ModuleRole.ADMINISTRATOR,
    ModuleRole.APPROVER,
    ModuleRole.EXECUTOR,
)


def _has_planning_access(user):
    """Проверяет право просмотра календаря."""

    if (
        not user
        or not user.is_authenticated
        or not user.is_active
    ):
        return False

    return RoleAssignment.objects.filter(
        user_id=user.pk,
        role__in=PLANNING_ROLES,
    ).exists()


def _require_planning_access(request):
    """Запрещает доступ пользователям без одной из трёх ролей."""

    if not _has_planning_access(request.user):
        raise PermissionDenied(
            "У вас нет доступа к календарю плановых окон."
        )


def _get_month_range(year, month):
    """Возвращает начало и конец месяца в текущем часовом поясе."""

    first_day = date(year, month, 1)

    if month == 12:
        next_month = date(year + 1, 1, 1)
    else:
        next_month = date(year, month + 1, 1)

    current_tz = timezone.get_current_timezone()

    start_at = timezone.make_aware(
        datetime.combine(first_day, time.min),
        current_tz,
    )

    end_at = timezone.make_aware(
        datetime.combine(next_month, time.min),
        current_tz,
    )

    return start_at, end_at


def _serialize_ticket(ticket):
    """Преобразует карточку изменения в событие календаря."""

    start = timezone.localtime(ticket.window_start_at)
    end = timezone.localtime(ticket.window_end_at)

    version_label = (
        f"{ticket.source_version or '—'} → "
        f"{ticket.target_version or '—'}"
    )

    return {
        "id": str(ticket.pk),
        "title": ticket.software.name,
        "version_label": version_label,
        "status_code": ticket.status.code,
        "status_label": ticket.status.name,
        "start_date": start.date().isoformat(),
        "end_date": end.date().isoformat(),
        "start_time": start.strftime("%H:%M"),
        "end_time": end.strftime("%H:%M"),
        "start_at": start.isoformat(),
        "end_at": end.isoformat(),
    }


@login_required
@require_GET
def planning_calendar_view(request):
    """Основная страница календаря в Wagtail Admin."""

    _require_planning_access(request)

    today = timezone.localdate()

    return render(
        request,
        "home/planning_calendar.html",
        {
            "today": today,
            "events_url": reverse("planning_calendar_data"),
        },
    )


@login_required
@require_GET
def planning_calendar_data(request):
    """Возвращает события выбранного месяца в формате JSON."""

    _require_planning_access(request)

    today = timezone.localdate()

    try:
        year = int(request.GET.get("year", today.year))
        month = int(request.GET.get("month", today.month))

        if not 1900 <= year <= 9998:
            raise ValueError

        start_at, end_at = _get_month_range(year, month)

    except (TypeError, ValueError, OverflowError):
        return JsonResponse(
            {"error": "Указан некорректный год или месяц."},
            status=400,
        )

    tickets = (
        ChangeTicket.objects
        .filter(
            window_start_at__isnull=False,
            window_end_at__isnull=False,
            window_start_at__lt=end_at,
            window_end_at__gt=start_at,
        )
        .exclude(
            status__code__in=(
                CardStatusCode.DRAFT,
                CardStatusCode.CANCELLED,
            )
        )
        .select_related(
            "software",
            "status",
        )
        .order_by(
            "window_start_at",
            "software__name",
        )
    )

    events = [
        _serialize_ticket(ticket)
        for ticket in tickets
    ]

    return JsonResponse(
        {
            "year": year,
            "month": month,
            "events": events,
            "count": len(events),
        }
    )