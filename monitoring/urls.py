from django.urls import path

from . import gap_capture_views, views
from aircheck.manual.views import monitoring_status as manual_aircheck_status

app_name = "monitoring"

urlpatterns = [
    path("api/manual-aircheck/", manual_aircheck_status, name="manual-aircheck-status"),
    path("", views.monitoring_dashboard, name="dashboard"),
    path("api/status/", views.api_monitoring_status, name="api-status"),
    path("api/restart/<int:check_id>/", views.api_restart_check, name="api-restart-check"),
    path("api/recent-logins/", views.api_recent_logins, name="api-recent-logins"),
    path("api/recent-events/", views.api_recent_events, name="api-recent-events"),
    path("api/listeners/", views.api_listener_status, name="api-listener-status"),
    path("api/listeners/reset-peak/", views.api_listener_peak_reset, name="api-listener-peak-reset"),
    path("api/listeners/reset-tlh/", views.api_listener_tlh_reset, name="api-listener-tlh-reset"),
    path("api/audio-gaps/", gap_capture_views.status, name="gap-status"),
    path("api/audio-gaps/capture/", gap_capture_views.capture, name="gap-capture"),
    path("api/audio-gaps/delete/", gap_capture_views.delete, name="gap-delete"),
    path("api/audio-gaps/<slug:capture_id>/", gap_capture_views.detail, name="gap-detail"),
    path("api/audio-gaps/<slug:capture_id>/notes/", gap_capture_views.annotate, name="gap-notes"),
    path("api/audio-gaps/<slug:capture_id>/download/", gap_capture_views.download, name="gap-download"),
]
