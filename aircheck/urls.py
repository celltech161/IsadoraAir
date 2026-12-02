from django.urls import path

from .manual import views as manual

app_name = "aircheck"

urlpatterns = [
    path("api/aircheck/manual/status/", manual.status, name="manual-status"),
    path("api/aircheck/manual/command/", manual.command, name="manual-command"),
]
