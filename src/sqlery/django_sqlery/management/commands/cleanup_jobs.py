"""Management command for database cleanup."""

from django.core.management.base import BaseCommand, CommandError

# Old: from .cleanup import CleanupManager  (there is no such module here, #100)
from sqlery.django_sqlery.cleanup import CleanupManager
from sqlery.django_sqlery.models import JobRegistry


def _count(result):
    return result.get('deleted', result.get('would_delete', 0))


class Command(BaseCommand):
    help = 'Clean up old jobs and registry entries'

    def add_arguments(self, parser):
        parser.add_argument(
            'action',
            type=str,
            choices=['auto', 'jobs', 'registries', 'stats', 'vacuum'],
            help='Cleanup action to perform',
        )
        parser.add_argument(
            '--status',
            type=str,
            help='Job status to filter by (for jobs action)',
        )
        parser.add_argument(
            '--days',
            type=int,
            help='Max age in days',
        )
        parser.add_argument(
            '--count',
            type=int,
            help='Max number of jobs to keep (for count-based cleanup)',
        )
        parser.add_argument(
            '--registry-type',
            type=str,
            choices=[name for name, _label in JobRegistry.REGISTRY_TYPES],
            help='Registry type to clean up',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Show what would be deleted without actually deleting',
        )

    def handle(self, *args, **options):
        action = options['action']
        for name in ('days', 'count'):
            if (options.get(name) or 0) < 0:
                raise CommandError(f"--{name} cannot be negative")
        manager = CleanupManager()

        if action == 'auto':
            self.auto_cleanup(manager, options.get('dry_run', False))
        elif action == 'jobs':
            self.cleanup_jobs(manager, options)
        elif action == 'registries':
            self.cleanup_registries(manager, options)
        elif action == 'stats':
            self.show_stats(manager)
        elif action == 'vacuum':
            self.vacuum_database(manager)

    def auto_cleanup(self, manager, dry_run):
        """Run automatic cleanup based on configuration."""
        self.stdout.write("\n=== Automatic Cleanup ===\n")

        if dry_run:
            self.stdout.write(self.style.WARNING("DRY RUN MODE - No data will be deleted\n"))

        results = manager.auto_cleanup(dry_run=dry_run)

        lines = {
            'cleanup_per_job_ttl': "jobs past their own result_ttl or failure_ttl",
            'cleanup_daemon_commands': "processed daemon commands",
            'cleanup_by_age': "{status} jobs older than {days} days",
            'cleanup_by_count': "{status} jobs (kept {kept:,} most recent)",
            'cleanup_registries': "{registry_type} registry entries",
        }
        cleaned = False
        for action in results['actions']:
            result = action['result']
            if _count(result):
                cleaned = True
                kept = result.get('kept', result.get('would_keep', 0))
                self._report(result, lines[action['action']].format(kept=kept, **action), dry_run)
        if not cleaned:
            self.stdout.write(self.style.SUCCESS("✓ No cleanup needed"))

        self.stdout.write("")

    def _report(self, result, what, dry_run):
        verb = "Would delete" if dry_run else "Deleted"
        self.stdout.write(self.style.SUCCESS(f"✓ {verb} {_count(result):,} {what}"))

    def cleanup_jobs(self, manager, options):
        """Clean up jobs by age or count."""
        status = options.get('status')
        days = options.get('days')
        count = options.get('count')
        dry_run = options.get('dry_run', False)

        if (days is None) == (count is None):
            raise CommandError("Specify either --days or --count")

        self.stdout.write("\n=== Job Cleanup ===\n")

        if dry_run:
            self.stdout.write(self.style.WARNING("DRY RUN MODE - No data will be deleted\n"))

        if days is not None:
            result = manager.cleanup_old_jobs(status=status, max_age_days=days, dry_run=dry_run)
            limit = f"older than {days} days"
        else:
            result = manager.cleanup_by_count(status=status, keep_count=count, dry_run=dry_run)
            limit = f"(kept {count:,} most recent)"

        if _count(result):
            self._report(result, f"{status} jobs {limit}" if status else f"jobs {limit}", dry_run)
        else:
            self.stdout.write(self.style.SUCCESS("✓ No jobs to clean up"))

        self.stdout.write("")

    def cleanup_registries(self, manager, options):
        """Clean up registry entries."""
        registry_type = options.get('registry_type')
        days = options.get('days')
        dry_run = options.get('dry_run', False)

        self.stdout.write("\n=== Registry Cleanup ===\n")

        if dry_run:
            self.stdout.write(self.style.WARNING("DRY RUN MODE - No data will be deleted\n"))

        if registry_type is None and days is None:
            results = manager.cleanup_registries_by_retention(dry_run=dry_run)
        else:
            results = [
                (registry_type, days, manager.cleanup_old_registries(registry_type, days, dry_run))
            ]

        for name, _days, result in results:
            if _count(result):
                self._report(
                    result, f"{name} registry entries" if name else "registry entries", dry_run
                )
        if not any(_count(result) for _name, _days, result in results):
            self.stdout.write(self.style.SUCCESS("✓ No registry entries to clean up"))

        self.stdout.write("")

    def show_stats(self, manager):
        """Show database statistics."""
        self.stdout.write("\n=== Database Statistics ===\n")

        stats = manager.get_database_stats()

        # Job counts
        self.stdout.write("Jobs by status:")
        for status, count in stats.get('job_counts', {}).items():
            self.stdout.write(f"  {status}: {count:,}")
        self.stdout.write(f"  Total: {stats.get('total_jobs', 0):,}\n")

        # Registry counts
        self.stdout.write("Registries by type:")
        for registry_type, count in stats.get('registry_counts', {}).items():
            self.stdout.write(f"  {registry_type}: {count:,}")
        self.stdout.write(f"  Total: {stats.get('total_registries', 0):,}\n")

        # Table sizes (PostgreSQL only)
        if 'jobs_table_size' in stats:
            self.stdout.write("Table sizes:")
            self.stdout.write(f"  Jobs: {stats['jobs_table_size']}")
            self.stdout.write(f"  Registries: {stats['registry_table_size']}\n")

        self.stdout.write("")

    def vacuum_database(self, manager):
        """Run database vacuum."""
        self.stdout.write("\n=== Database Vacuum ===\n")

        result = manager.vacuum_database()

        if result['success']:
            self.stdout.write(
                self.style.SUCCESS(f"✓ {result['message']}")
            )
        else:
            raise CommandError(result.get('error') or result.get('message'))

        self.stdout.write("")
