from __future__ import annotations

import json
import os
from pathlib import Path
import pwd
import grp
import subprocess
import sys


PROJECT_ROOT = Path(__file__).resolve().parents[2]
RUNTIME_ROOT = PROJECT_ROOT / "deploy" / "updater_runtime"
if str(RUNTIME_ROOT) not in sys.path:
    sys.path.insert(0, str(RUNTIME_ROOT))

# The immutable-supervisor source tree (Phase D2) -- deliberately a
# SEPARATE sys.path entry from RUNTIME_ROOT above, mirroring production
# reality: the supervisor and the replaceable worker are two different
# installations on a real station (see docs/UPDATE_CENTER_PHASE_D.md's
# "supervisor independence" section) and never share an import root
# there either. Adding both to sys.path here is purely a test-process
# convenience for exercising both trees in the same pytest/Django test
# run -- it does not make production import across that boundary, and
# Correction 1's independence requirement is enforced by test_phase_d2_
# parity.py never importing one package from the other's code, not by
# this sys.path arrangement.
BOOTSTRAP_ROOT = PROJECT_ROOT / "deploy" / "updater_bootstrap"
if str(BOOTSTRAP_ROOT) not in sys.path:
    sys.path.insert(0, str(BOOTSTRAP_ROOT))


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env={**os.environ, "GIT_AUTHOR_NAME": "Phase B Test", "GIT_AUTHOR_EMAIL": "phase-b@example.invalid",
             "GIT_COMMITTER_NAME": "Phase B Test", "GIT_COMMITTER_EMAIL": "phase-b@example.invalid"},
    )
    return result.stdout.strip()


def manifest(release_id: str, previous: str | None, *, bootstrap: str | None = None, **changes) -> dict:
    data = {
        "schema_version": 1,
        "release_id": release_id,
        "previous_release_id": previous,
        "minimum_updater_protocol_version": 1,
        "summary": "test release",
        "migrations_required": [],
        "migration_compatibility": None,
        "python_requirements_changed": False,
        "requirements_sha256": None,
        "apt_packages_new": [],
        "systemd_units_changed": [],
        "systemd_units_new_required": [],
        "systemd_units_new_optional": [],
        "systemd_units_removed_or_renamed": [],
        "collectstatic_required": False,
        "services_requiring_restart": [],
        "nginx_changed": False,
        "runtime_components_changed": False,
        "minimum_supported_release_id": None,
    }
    if bootstrap is not None:
        data["bootstrap_commit"] = bootstrap
    data.update(changes)
    return data


def create_release_repository(root: Path, *, third_release_changes: dict | None = None,
                              third_release_files: dict[str, str] | None = None,
                              third_release_id: str = "r0003"):
    root.mkdir(parents=True, exist_ok=True)
    author = root / "author"
    upstream = root / "upstream.git"
    author.mkdir()
    git(author, "init", "-b", "main")
    (author / "README").write_text("baseline\n", encoding="utf-8")
    git(author, "add", "README")
    git(author, "commit", "-m", "baseline")
    bootstrap = git(author, "rev-parse", "HEAD")
    releases = author / "deploy" / "releases"
    releases.mkdir(parents=True)
    (releases / "r0001.json").write_text(json.dumps(manifest("r0001", None, bootstrap=bootstrap)), encoding="utf-8")
    git(author, "add", "deploy/releases/r0001.json")
    git(author, "commit", "-m", "introduce bootstrap manifest")
    (releases / "r0002.json").write_text(json.dumps(manifest("r0002", "r0001", minimum_supported_release_id="r0001")), encoding="utf-8")
    git(author, "add", "deploy/releases/r0002.json")
    git(author, "commit", "-m", "release r0002")
    r0002 = git(author, "rev-parse", "HEAD")
    changes = dict(third_release_changes or {})
    for relative, content in (third_release_files or {}).items():
        destination = author / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8")
    migrations = changes.get("migrations_required", [])
    for ref in migrations:
        app, name = ref.split(".", 1)
        migration_root = author / app / "migrations"
        migration_root.mkdir(parents=True, exist_ok=True)
        (migration_root / "__init__.py").touch()
        (migration_root / f"{name}.py").write_text("# test migration\n", encoding="utf-8")
    for unit in (*changes.get("systemd_units_changed", []), *changes.get("systemd_units_new_required", []), *changes.get("systemd_units_new_optional", [])):
        deploy = author / "deploy"
        deploy.mkdir(exist_ok=True)
        (deploy / unit).write_text("[Service]\nExecStart=/bin/true\n", encoding="utf-8")
    (releases / f"{third_release_id}.json").write_text(json.dumps(manifest(third_release_id, "r0002", minimum_supported_release_id="r0002", **changes)), encoding="utf-8")
    git(author, "add", ".")
    git(author, "commit", "-m", "release r0003")
    third_release = git(author, "rev-parse", "HEAD")
    subprocess.run(["git", "init", "--bare", str(upstream)], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    git(author, "remote", "add", "origin", str(upstream))
    git(author, "push", "-u", "origin", "main")
    return author, upstream, bootstrap, r0002, third_release


def config_dict(root: Path, upstream: str) -> dict:
    app = root / "app"
    app.mkdir(exist_ok=True)
    env = app / ".env"
    env.write_text("SECRET_KEY=test-secret\nDB_NAME=test\nDB_USER=test\nDB_PASSWORD=test-password\n", encoding="utf-8")
    account = pwd.getpwuid(os.getuid())
    group = grp.getgrgid(os.getgid())
    return {
        "schema_version": 1,
        "trusted_repository_url": upstream,
        "trusted_branch": "main",
        "application_root": str(app),
        "application_user": account.pw_name,
        "application_group": group.gr_name,
        "application_environment_file": str(env),
        "trusted_repository": str(root / "protected" / "repository.git"),
        "jobs_root": str(root / "protected" / "jobs"),
        "logs_root": str(root / "protected" / "logs"),
        "staging_root": str(root / "protected" / "staging"),
        "checkpoint_root": str(root / "protected" / "checkpoints"),
        "socket_path": str(root / "run" / "updater.sock"),
        "systemd_unit_root": str(root / "protected" / "systemd"),
        "render_values": {
            "isa_user": account.pw_name,
            "isa_root": str(app),
            "isa_home": str(root / "home"),
            "syndicated_root": str(root / "home" / "syndicated"),
            "weather_root": str(root / "home" / "weather"),
            "ogremote_root": str(root / "home" / "ogremote"),
        },
        "database": {"name": "test", "user": "test", "host": "localhost", "port": 5432, "pgpass_file": None},
        "gunicorn_health_url": "http://127.0.0.1:8000/login/",
    }


def orm_migration_records(refs) -> dict:
    """django_migrations row identity for `refs`, read through Django's own
    connection -- for in-process executor shims that apply REAL migrations
    to the test database. Same shape and UTC formatting as the protected
    runtime's psql observation (Executor._observe_migration_records)."""
    from datetime import timezone as _timezone

    from django.db import connection as _connection

    wanted = set(refs)
    records = {}
    with _connection.cursor() as cursor:
        cursor.execute("SELECT id, app, name, applied FROM django_migrations ORDER BY id")
        for row_id, app, name, applied in cursor.fetchall():
            ref = f"{app}.{name}"
            if ref in wanted:
                records[ref] = {
                    "id": row_id,
                    "applied": applied.astimezone(_timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                }
    return records


def orm_guarded_receipts(nonce: str) -> list[dict]:
    """Guarded-migration receipts for `nonce`, read through Django's own
    connection -- same shape as Executor._observe_guarded_receipt. A missing
    receipt table means no receipt."""
    from django.db import connection as _connection

    from updatecenter.management.commands.updatecenter_apply_migration_guarded import RECEIPT_TABLE

    with _connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s) IS NOT NULL", [RECEIPT_TABLE])
        if not cursor.fetchone()[0]:
            return []
        cursor.execute(
            f"SELECT nonce::text, job_id::text, migration, django_migration_id, applied_utc "
            f"FROM {RECEIPT_TABLE} WHERE nonce = %s",
            [nonce],
        )
        return [
            {"nonce": n, "job_id": j, "migration": m, "django_migration_id": i, "applied_utc": a}
            for n, j, m, i, a in cursor.fetchall()
        ]


def drop_guarded_receipt_table() -> None:
    """TEST-ONLY cleanup of the on-demand receipt table in the test database."""
    from django.db import connection as _connection

    from updatecenter.management.commands.updatecenter_apply_migration_guarded import RECEIPT_TABLE

    with _connection.cursor() as cursor:
        cursor.execute(f"DROP TABLE IF EXISTS {RECEIPT_TABLE}")


class HeldUnits:
    """systemd as analyzer.Lifecycle sees it: the state of each held unit, and what was asked, in order."""

    def __init__(self, **states):
        from isadoraair_updater.analyzer import HELD_WORK
        self.states = {unit: {"LoadState": "loaded", "ActiveState": "active" if unit in work.starters else "inactive",
                              "UnitFileState": "enabled" if unit in work.starters else "static", "NeedDaemonReload": "no",
                              "ActiveEnterTimestampMonotonic": "1" if unit in work.starters else "0"}
                       for work in HELD_WORK for unit in work.units}
        self.asked, self.now, self.ignored = [], 1, set()

    def unit_state(self, unit):
        return dict(self.states[unit])

    def starts_only_without(self, unit, path):
        return unit not in self.ignored

    def stop_held_unit(self, unit):
        self.asked.append(f"stop {unit}")
        self.states[unit]["ActiveState"] = "inactive"

    def start_held_unit(self, unit):
        self.asked.append(f"start {unit}")
        self.runs(unit)

    def runs(self, unit):
        self.now += 1
        self.states[unit].update(ActiveState="active", ActiveEnterTimestampMonotonic=str(self.now))

    def daemon_reload(self):
        self.asked.append("daemon-reload")

    def start_backup(self):
        self.asked.append("start-backup")
        self.states["isadoraair-backup.service"]["ActiveState"] = "activating"


def idle_analyzer(executor):
    """For tests about something else: an analyzer that is installed, idle, and held in the test's own folders."""
    from isadoraair_updater.analyzer import Lifecycle
    units = HeldUnits()
    executor.lifecycle = Lifecycle(executor.config.jobs_root.parent / "held", executor.config.systemd_unit_root.parent / "held-units", units)
    executor.lifecycle.state_root.mkdir(parents=True, exist_ok=True)
    executor.lifecycle.unit_root.mkdir(parents=True, exist_ok=True)
    executor._work_lock_held = lambda work: False
    executor._sleep = lambda seconds: None
    return units
