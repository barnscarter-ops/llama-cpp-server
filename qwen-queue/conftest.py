"""Pytest configuration: isolate unit tests from the host .guardian.env file."""

import os
from pathlib import Path

os.environ["GUARDIAN_ENV_FILE"] = str(Path(__file__).resolve().parent / "__test_no_guardian_env__.env")
