from django.urls import path

from . import views
from .manual import views as manual

app_name = "aircheck"

urlpatterns = [
    path("api/aircheck/manual/status/", manual.status, name="manual-status"),
    path("api/aircheck/manual/command/", manual.command, name="manual-command"),
    path("api/aircheck/status/", views.api_aircheck_status, name="api-status"),
    path("api/aircheck/start/", views.api_aircheck_start, name="api-start"),
    path("api/aircheck/stop/", views.api_aircheck_stop, name="api-stop"),
]
