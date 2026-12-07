from django.urls import path, reverse

from wagtail import hooks
from wagtail.admin.menu import MenuItem

from .planning_analytics import (
    planning_analytics_data,
    planning_analytics_view,
)
from .planning_views import (
    _has_planning_access,
    planning_calendar_data,
    planning_calendar_view,
)


class PlanningCalendarMenuItem(MenuItem):

    def is_shown(self, request):
        return _has_planning_access(request.user)


class PlanningAnalyticsMenuItem(MenuItem):

    def is_shown(self, request):
        return _has_planning_access(request.user)


@hooks.register("register_admin_urls")
def register_planning_urls():
    return [
        path(
            "planning-calendar/",
            planning_calendar_view,
            name="planning_calendar",
        ),
        path(
            "planning-calendar/data/",
            planning_calendar_data,
            name="planning_calendar_data",
        ),
        path(
            "planning-analytics/",
            planning_analytics_view,
            name="planning_analytics",
        ),
        path(
            "planning-analytics/data/",
            planning_analytics_data,
            name="planning_analytics_data",
        ),
    ]


@hooks.register("register_admin_menu_item")
def register_planning_calendar_menu_item():
    return PlanningCalendarMenuItem(
        "\u041aалендарь",
        reverse("planning_calendar"),
        icon_name="calendar",
        order=2500,
    )


@hooks.register("register_admin_menu_item")
def register_planning_analytics_menu_item():
    return PlanningAnalyticsMenuItem(
        "\u0410налитика",
        reverse("planning_analytics"),
        icon_name="chart-bar",
        order=2510,
    )