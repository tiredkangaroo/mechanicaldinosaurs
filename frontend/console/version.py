import subprocess
from os import environ

from django.conf import settings


def _read_commit():
    """The short hash of the commit the console runs from, or "" if it can't be found."""
    configured = environ.get("CONSOLE_VERSION", "").strip()
    if configured:
        return configured
    try:
        # safe.directory: git otherwise refuses a checkout that another user owns, which
        # is the case when the service runs as root
        return subprocess.run(
            ["git", "-c", "safe.directory=*", "rev-parse", "--short=7", "HEAD"],
            cwd=settings.BASE_DIR, capture_output=True, text=True, timeout=5, check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


# read once at startup, so it stays the version that is running after a later `git pull`
CONSOLE_VERSION = _read_commit()


def console_version(request):
    return {"console_version": CONSOLE_VERSION}
