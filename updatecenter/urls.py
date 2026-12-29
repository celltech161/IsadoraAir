from django.urls import path

from . import views

app_name = "updatecenter"

urlpatterns = [
    path("", views.updates_dashboard, name="dashboard"),
    path("check-for-updates/", views.check_for_updates, name="check-for-updates"),
    path("start/", views.start_update, name="start-update"),
    path("backup/status/", views.backup_status, name="backup-status"),
    path("backup/start/", views.start_backup, name="start-backup"),
    path("analyzer/recheck/", views.recheck_analyzer_hold, name="recheck-analyzer-hold"),
    path("jobs/<uuid:job_id>/cancel/", views.cancel_update, name="cancel-update"),
    path("jobs/<uuid:job_id>/status/", views.job_status, name="job-status"),
    path(
        "jobs/<uuid:job_id>/migration-review/",
        views.migration_plan_review, name="migration-plan-review",
    ),
    path(
        "jobs/<uuid:job_id>/migration-review/approve/",
        views.approve_migration_plan, name="approve-migration-plan",
    ),
]
