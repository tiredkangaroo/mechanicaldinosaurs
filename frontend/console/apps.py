from django.apps import AppConfig


class ConsoleConfig(AppConfig):
    name = 'console'

    def ready(self):
        from . import grants  # noqa: F401 (connects its signals)
