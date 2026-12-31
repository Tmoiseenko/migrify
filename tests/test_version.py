from importlib.metadata import version

import migrify


def test_runtime_version_matches_package_metadata():
    assert migrify.__version__ == version("migrify")
