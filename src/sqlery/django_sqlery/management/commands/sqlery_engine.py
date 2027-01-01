"""Management command for the native worker engine: its alarms, and the switch back to Python."""

from django.core.management.base import BaseCommand

from sqlery.core import engine_watch


class Command(BaseCommand):
    help = "Show the native worker engine's alarms, or allow it again after repeated crashes"

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["status", "reset"])
        parser.add_argument("--node", help="Reset only this node (default: all)")

    def handle(self, *args, **options):
        if options["action"] == "status":
            self.stdout.write("\n".join(engine_watch.status_lines()))
            return
        nodes = engine_watch.reset(options["node"], by="manage.py sqlery_engine reset")
        self.stdout.write(
            f"The native engine is allowed again on: {', '.join(nodes)}"
            if nodes
            else "The native engine is not switched off there; nothing to reset"
        )
