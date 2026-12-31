from django.apps import AppConfig


class ConsoleConfig(AppConfig):
    name = 'console'

    def ready(self):
        from . import admin_timezone, grants  # noqa: F401 (grants connects its signals)

        admin_timezone.install()
