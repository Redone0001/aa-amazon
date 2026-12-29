"""File-backed SQLite connections with serialized writers for checkout races."""

import tempfile

from .settings import *  # noqa: F403

test_folder = tempfile.TemporaryDirectory()
DATABASES = {  # noqa: F405
    "default": {
        **DATABASES["default"],  # noqa: F405
        "TEST": {"NAME": f"{test_folder.name}/race.sqlite3"},
        "OPTIONS": {"transaction_mode": "IMMEDIATE", "timeout": 20},
    }
}
