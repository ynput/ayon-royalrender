"""Publish plugins must be discoverable outside of their host."""
import os

import pytest

publish_lib = pytest.importorskip("ayon_core.pipeline.publish.lib")

PLUGINS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "client", "ayon_royalrender", "plugins", "publish"
)


def test_publish_plugins_import_without_host_modules():
    result = publish_lib.publish_plugins_discover([PLUGINS_DIR])
    assert not result.crashed_file_paths, list(result.crashed_file_paths)
