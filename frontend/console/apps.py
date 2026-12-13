from django.apps import AppConfig


class ConsoleConfig(AppConfig):
    name = 'console'

    def ready(self):
        from . import admin_timezone

        admin_timezone.install()
