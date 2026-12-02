"""The entry script tuxbox-release for tests: its path, and loaded as a module.

The script has no .py suffix, so it is loaded through its own loader; every
call gives a fresh module that a test can patch without affecting others.
"""
import importlib.machinery
import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "tuxbox-release"


def _load_cli():
    loader = importlib.machinery.SourceFileLoader("tuxbox_release_cli",
                                                  str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module
