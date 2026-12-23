"""Management command for rock-solid overnight autonomous novel generation."""

from django.core.management.base import BaseCommand, CommandError

from taletomo.generation.studio_agents import AutonomousNovelRunner
from taletomo.planning.models import Project


class Command(BaseCommand):
    help = "Run the autonomous Architect -> Writer -> Editor -> Reader loop decoupled from the web server."

    def add_arguments(self, parser):
        parser.add_argument("project_id", type=str, help="UUID of the target Project")
        parser.add_argument("--target", type=int, default=None, help="Override target chapter (1-4000)")
        parser.add_argument("--gate", type=int, default=None, help="Override Reader score gate (1-10)")
        parser.add_argument("--max-revisions", type=int, default=None, help="Override max revisions (0 = unlimited)")
        parser.add_argument("--pause-every", type=int, default=None, help="Pause every N chapters (0 = continuous)")

    def handle(self, *args, **options):
        pid = options["project_id"]
        try:
            project = Project.objects.select_related("owner").get(id=pid)
        except Project.DoesNotExist as exc:
            raise CommandError(f"Project '{pid}' not found.") from exc

        update_fields = []
        if options["target"] is not None:
            project.auto_run_target_chapter = max(1, min(4000, options["target"]))
            update_fields.append("auto_run_target_chapter")
        if options["gate"] is not None:
            project.auto_run_quality_threshold = max(1, min(10, options["gate"]))
            update_fields.append("auto_run_quality_threshold")
        if options["max_revisions"] is not None:
            project.auto_run_max_revisions = max(0, min(10, options["max_revisions"]))
            update_fields.append("auto_run_max_revisions")
        if options["pause_every"] is not None:
            project.auto_run_pause_every = max(0, min(100, options["pause_every"]))
            update_fields.append("auto_run_pause_every")

        project.auto_run_status = Project.AutoRunStatus.RUNNING
        project.auto_run_stop_requested = False
        project.auto_run_error = ""
        update_fields.extend(["auto_run_status", "auto_run_stop_requested", "auto_run_error", "updated_at"])
        project.save(update_fields=update_fields)

        ok, reason = AutonomousNovelRunner.preflight_check(project, project.owner)
        if not ok:
            project.auto_run_status = Project.AutoRunStatus.ERROR
            project.auto_run_error = reason
            project.save(update_fields=["auto_run_status", "auto_run_error", "updated_at"])
            raise CommandError(f"Pre-flight check failed: {reason}")

        self.stdout.write(
            self.style.SUCCESS(
                f"Starting standalone Auto-Run for '{project.title}' "
                f"(target: Ch {project.auto_run_target_chapter}, gate: {project.auto_run_quality_threshold}/10, "
                f"max_rev: {'∞' if project.auto_run_max_revisions == 0 else project.auto_run_max_revisions}). "
                "Press Ctrl+C to stop cleanly."
            )
        )
        try:
            AutonomousNovelRunner.run_batch(project_id=str(project.id), user_id=project.owner_id)
        except KeyboardInterrupt:
            project.refresh_from_db()
            AutonomousNovelRunner.request_pause(project)
            self.stdout.write(self.style.WARNING("\nAuto-Run paused cleanly via Ctrl+C."))
            return

        project.refresh_from_db()
        self.stdout.write(f"Auto-Run finished with status: {project.auto_run_status}")
