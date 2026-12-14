# -*- coding: utf-8 -*-
"""Collect shared environment files to be deleted."""
import os

import pyblish.api


class CollectEnvironmentFileToDelete(pyblish.api.ContextPlugin):
    """Marks files with extracted environments to be deleted too.

    'ayon_inject_envvar.py' extracts environments only once per render job
    and group of render nodes sharing 'AYON_SITE_ID', user and OS. They are
    stored in '.ayon_env_cache' folder in the image folder of the render job,
    which is next to the metadata .json, and are removed by the publish job.
    """

    order = pyblish.api.CollectorOrder
    label = "Collect Environment File"
    targets = ["royalrender"]

    def process(self, context):
        for instance in context:
            if instance.data.get("stagingDir_persistent", False):
                self.log.debug("Staging dir is persistent, no cleaning.")
                return

        publish_data_paths = os.environ.get("AYON_PUBLISH_DATA")
        if not publish_data_paths:
            self.log.warning("Cannot find folder with metadata files.")
            return

        anatomy = context.data["anatomy"]
        for path in publish_data_paths.split(os.pathsep):
            if not path:
                continue
            path = anatomy.fill_root(path)
            shared_env_folder = os.path.join(
                os.path.dirname(path), ".ayon_env_cache"
            )
            if not os.path.isdir(shared_env_folder):
                continue
            for file_name in os.listdir(shared_env_folder):
                if file_name.startswith("env_"):
                    context.data["cleanupFullPaths"].append(
                        os.path.join(shared_env_folder, file_name)
                    )

            context.data["cleanupEmptyDirs"].append(shared_env_folder)
