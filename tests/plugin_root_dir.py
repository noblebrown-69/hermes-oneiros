"""pytest plugin (loaded via pytest.ini ``-p``): collect the plugin root as a plain directory.

The root ``__init__.py`` is the Hermes plugin entry and uses package-relative
imports only (Hermes loads the folder as a package). Without this, pytest treats
the root as a Python package and imports that file as a bare ``__init__``
module for package-level setup, which a relative import cannot survive.
"""
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]


def pytest_collect_directory(path, parent):
    if Path(path) == _ROOT:
        return pytest.Dir.from_parent(parent, path=path)
    return None
