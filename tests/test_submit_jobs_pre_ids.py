"""Pre IDs of jobs submitted to RoyalRender in one batch."""
import os
import sys
import tempfile

import pytest

pytest.importorskip("ayon_core")

from ayon_royalrender.rr_job import RRJob  # noqa: E402

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "client", "ayon_royalrender", "plugins", "publish"
))
from submit_jobs_to_royalrender import SubmitJobsToRoyalRender  # noqa: E402


class _ApiStub:
    def submit_file(self, file):
        pass


def _job(scene_name):
    return RRJob(
        Software="", SceneOS="windows", Renderer="", Version=0,
        SceneName=scene_name, IsActive=True,
        SeqStart=1, SeqEnd=1, SeqStep=1, SeqFileOffset=0,
        ImageDir="", ImageFilename="", ImageExtension="",
        ImagePreNumberLetter="",
    )


def test_pre_ids_unique_for_multiple_farm_instances(monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    jobs = []
    for name in ("a", "b", "c", "d"):
        render_job = _job(f"/work/{name}.ma")
        publish_job = _job(f"/work/renders/{name}_metadata.json")
        jobs.extend([render_job, publish_job])

    plugin = SubmitJobsToRoyalRender()
    plugin._rr_api = _ApiStub()
    plugin.process_submission(jobs)

    pre_ids = [job.PreID for job in jobs]
    assert len(set(pre_ids)) == len(pre_ids), pre_ids
    for render_job, publish_job in zip(jobs[::2], jobs[1::2]):
        assert render_job.PreID in publish_job.WaitForPreIDs
        # A render job never waits for another instance's jobs
        assert not set(render_job.WaitForPreIDs) & set(pre_ids)
