
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Count
from django.db.models.functions import TruncMonth
from django.http import JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET

from catalogs.models import CardStatusCode
from changes.models import ChangeTicket

from .planning_views import (
    _get_month_range,
    _has_planning_access,
)


@login_required
@require_GET
def planning_analytics_view(request):
    """
    Отображает страницу аналитики плановых окон.
    Доступна администраторам, согласующим и исполнителям.
    """
    if not _has_planning_access(request.user):
        raise PermissionDenied(
            "У вас нет доступа к аналитике плановых окон."
        )

    return render(
        request,
        "home/planning_analytics.html",
        {
            "analytics_url": reverse("planning_analytics_data"),
        },
    )


@login_required
@require_GET
def planning_analytics_data(request):
    """
    Возвращает статистику плановых окон за 12 месяцев.

    Параметр year_offset:
        -1 — предыдущий год;
         0 — текущий период;
         1 — следующий год.
    """
    if not _has_planning_access(request.user):
        raise PermissionDenied(
            "У вас нет доступа к аналитике плановых окон."
        )

    # Получаем смещение периода относительно текущего года.
    try:
        year_offset = int(
            request.GET.get("year_offset", "0")
        )
    except (TypeError, ValueError):
        return JsonResponse(
            {"error": "Некорректное значение года."},
            status=400,
        )

    # Ограничиваем допустимое смещение.
    if not -100 <= year_offset <= 100:
        return JsonResponse(
            {
                "error": (
                    "Допустимый диапазон смещения — "
                    "от -100 до 100 лет."
                )
            },
            status=400,
        )

    # Получаем текущую дату.
    today = timezone.localdate()

    # Формируем 12-месячный период с учётом смещения.
    shift = year_offset * 12

    current_index = today.year * 12 + today.month - 1
    first_index = current_index - 11 + shift
    end_index = current_index + 1 + shift

    # Определяем начало и конец анализируемого периода.
    first_year, first_month_zero = divmod(first_index, 12)
    end_year, end_month_zero = divmod(end_index, 12)

    start_at, _ = _get_month_range(
        first_year,
        first_month_zero + 1,
    )

    end_at, _ = _get_month_range(
        end_year,
        end_month_zero + 1,
    )

    # Получаем карточки изменений за выбранный период.
    # Учитываем дату начала планового окна.
    # Черновики и отменённые карточки исключаем.
    queryset = (
        ChangeTicket.objects
        .filter(
            window_start_at__isnull=False,
            window_end_at__isnull=False,
            window_start_at__gte=start_at,
            window_start_at__lt=end_at,
        )
        .exclude(
            status__code__in=[
                CardStatusCode.DRAFT,
                CardStatusCode.CANCELLED,
            ]
        )
    )

    # Группируем карточки по месяцам.
    rows = (
        queryset
        .annotate(
            month=TruncMonth(
                "window_start_at",
                tzinfo=timezone.get_current_timezone(),
            )
        )
        .values("month")
        .annotate(total=Count("pk"))
        .order_by("month")
    )

    # Формируем словарь с количеством окон по месяцам.
    counts = {
        row["month"].strftime("%Y-%m"): row["total"]
        for row in rows
    }

    # Создаём список всех 12 месяцев,
    # в том числе тех, в которых нет плановых окон.
    months = []

    for month_index in range(first_index, end_index):
        year, month_zero = divmod(month_index, 12)

        month_key = f"{year}-{month_zero + 1:02d}"

        months.append({
            "month": month_key,
            "count": counts.get(month_key, 0),
        })

    # Рассчитываем общие показатели.
    total_windows = sum(
        item["count"] for item in months
    )

    average_per_month = round(
        total_windows / len(months),
        1,
    )

    # Определяем месяц с максимальным количеством окон.
    peak = max(
        months,
        key=lambda item: item["count"],
    )

    peak_month = (
        peak["month"]
        if peak["count"] > 0
        else None
    )

    # Возвращаем данные для страницы аналитики.
    return JsonResponse({
        "months": months,
        "total_windows": total_windows,
        "average_per_month": average_per_month,
        "peak_month": peak_month,
        "peak_count": peak["count"],
        "period_start": months[0]["month"],
        "period_end": months[-1]["month"],
    })
