from django.urls import path

from .manual import views as manual
from .scheduling import views as scheduling

app_name = "aircheck"

urlpatterns = [
    path("api/aircheck/manual/status/", manual.status, name="manual-status"),
    path("api/aircheck/manual/command/", manual.command, name="manual-command"),
    path("api/aircheck/manual/acknowledge/", manual.acknowledge_issue, name="manual-acknowledge"),
    # 2.1-B Release B: scheduled recording.
    path("recording/", scheduling.workspace, name="recording"),
    path("recording/file/<uuid:pk>/", scheduling.recording_file, name="recording-file"),
    path("api/recording/file/<uuid:pk>/library/", scheduling.file_library, name="recording-file-library"),
    path("api/recording/file/<uuid:pk>/delete/", scheduling.file_delete, name="recording-file-delete"),
    path("api/recording/overview/", scheduling.overview, name="recording-overview"),
    path("api/recording/rules/", scheduling.rules, name="recording-rules"),
    path("api/recording/rules/<int:pk>/", scheduling.rule_detail, name="recording-rule"),
    path("api/recording/cancel/", scheduling.cancel, name="recording-cancel"),
    path("api/recording/schedule-marks/", scheduling.schedule_marks, name="recording-schedule-marks"),
]
