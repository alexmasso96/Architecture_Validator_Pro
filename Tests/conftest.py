"""Shared fixtures."""
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath("src"))


@pytest.fixture()
def reloaded_modules():
    """For a test that reloads modules: puts them back as they were. Otherwise other
    modules keep the classes from before, and a later test's errors are a class
    the app doesn't recognize. Ask for it before ``monkeypatch``."""
    import Application_Logic.Logic_AI_Credentials as creds
    import Application_Logic.Logic_AI_Providers as providers
    before = [(m, dict(m.__dict__)) for m in (creds, providers)]
    yield
    for module, names in before:
        module.__dict__.clear()
        module.__dict__.update(names)
