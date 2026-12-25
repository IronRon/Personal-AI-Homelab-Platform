import json

from django.core.management.base import BaseCommand, CommandError

from apps.core.diagnostic_retention import maintain_diagnostics_tick, release_diagnostic_preparation


class Command(BaseCommand):
    help = 'Bounded diagnostics retention; dry-run unless --apply is explicit.'

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument('--dry-run', action='store_true')
        mode.add_argument('--apply', action='store_true')
        parser.add_argument('--max-ticks', type=int, default=1)

    def handle(self, *args, **options):
        ticks = options['max_ticks']
        if not 1 <= ticks <= 1000:
            raise CommandError('max-ticks must be 1..1000')
        dry_run = not options['apply']
        try:
            for _ in range(ticks):
                result = maintain_diagnostics_tick(dry_run=dry_run)
                self.stdout.write(json.dumps(result, sort_keys=True))
                if (result['status'] != 'progress' and not
                    (result['status'] == 'completed' and result['remaining_work']) and not
                    (result['status'] == 'deferred' and
                     result['error_category'] == 'source_rotated')):
                    break
        finally:
            release_diagnostic_preparation(dry_run=dry_run)
