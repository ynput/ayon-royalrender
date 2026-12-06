# -*- coding: utf-8 -*-
"""Submitting render job to RoyalRender."""
import os

from ayon_royalrender import lib


class CreateMayaCacheRoyalRenderJob(lib.BaseCreateRoyalRenderJob):
    label = "Create Maya Cache job in RR"
    hosts = ["maya"]
    families = ["pointcache"]
    targets = ["local"]

    def update_job_with_host_specific(self, instance, job):
        from maya.OpenMaya import MGlobal

        job.Software = "Maya"
        job.Renderer = "RemotePublish"
        job.Version = "{0:.2f}".format(MGlobal.apiVersion() / 10000)
        job.CustomScriptFile = "<rrLocalRenderScripts>/ayon_remote_publish.py"
        workspace = instance.context.data["workspaceDir"]
        job.SceneDatabaseDir = workspace
        job.rrEnvList += f"~~~INSTANCE_IDS={instance.data['instance_id']}"

        return job

    def process(self, instance):
        """Plugin entry point."""
        from maya import cmds

        if not instance.data.get("farm"):
            self.log.info("Skipping local instance.")
            return

        super().process(instance)

        # append full path
        renders_dir = os.path.join(
           cmds.workspace(query=True, rootDirectory=True),
           cmds.workspace(fileRuleEntry="images")
        )

        job = self.get_job(
            instance,
            self.scene_path,
            renders_dir,
            "",
            job_type="REMOTE"
        )
        job = self.update_job_with_host_specific(instance, job)

        instance.data["rrJobs"].append(job)
