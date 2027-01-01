"""A Django app whose ``ready()`` changes the project as NATIVE_REFUSE says."""

import os

from django.apps import AppConfig


class NativeApp(AppConfig):
    name = "native_app"

    def ready(self):
        if os.environ.get("NATIVE_REFUSE"):
            import native_refuse

            native_refuse.apply()
