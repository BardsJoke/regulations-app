from django.urls import path, reverse

from wagtail import hooks
from wagtail.admin.menu import MenuItem

from .planning_views import (
    _has_planning_access,
    planning_calendar_data,
    planning_calendar_view,
)


class PlanningCalendarMenuItem(MenuItem):

    def is_shown(self, request):
        return _has_planning_access(request.user)


@hooks.register("register_admin_urls")
def register_planning_calendar_urls():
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
    ]


@hooks.register("register_admin_menu_item")
def register_planning_calendar_menu_item():
    return PlanningCalendarMenuItem(
        "\u041aалендарь",
        reverse("planning_calendar"),
        icon_name="calendar",
        order=2500,
    )