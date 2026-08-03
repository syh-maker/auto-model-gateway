from __future__ import annotations

import os


# Tests must not inherit deployment secrets from the project's .env file.
# conftest.py is imported before test modules, so this prevents app.config from
# loading .env while preserving per-test environment changes made by monkeypatch.
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
