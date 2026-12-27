import re
from pathlib import Path

from django.test import SimpleTestCase

CONSOLE_DIR = Path(__file__).resolve().parent
STATIC_TAG = re.compile(r"""{%\s*static\s+["']([^"']+)["']""")


class StaticFilesTests(SimpleTestCase):
    """The console serves its static files itself, with no collectstatic step."""

    def get(self, name):
        response = self.client.get(f"/static/{name}", secure=True)
        self.assertEqual(response.status_code, 200, name)
        return b"".join(response)

    def test_serves_every_source_file_as_it_is(self):
        source = CONSOLE_DIR / "static"
        files = [path for path in source.rglob("*") if path.is_file()]
        self.assertTrue(files)
        for path in files:
            name = path.relative_to(source).as_posix()
            with self.subTest(name):
                self.assertEqual(self.get(name), path.read_bytes())

    def test_serves_every_file_the_templates_load(self):
        names = set()
        for template in (CONSOLE_DIR / "templates").rglob("*.html"):
            names.update(STATIC_TAG.findall(template.read_text()))
        self.assertTrue(names)
        for name in sorted(names):
            with self.subTest(name):
                self.get(name)

    def test_serves_the_django_admin_files(self):
        self.get("admin/css/base.css")
