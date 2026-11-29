"""The write side of the progress-poison fix: a radiance video status can
report ANY JSON value as `progress` — _gen_video_tail must not mark a
non-finite or non-number onto the record (a non-finite mark would blow
save_jobs' allow_nan=False door and fail the job). The load-side heal of an
already-poisoned store is covered in test_gen_jobs (load_jobs)."""

import asyncio
import json

import pytest
from fastapi import HTTPException

import gen_jobs as g
import main


def test_video_tail_refuses_junk_progress(tmp_path, monkeypatch):
    p = tmp_path / "gen-jobs.json"
    monkeypatch.setattr(g, "JOBS_PATH", p)
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")  # the real update_job takes the store lock
    jid = g.create_job("M", "video", "prompt", False, {}, "u")["id"]
    g.update_job(jid, lambda j: j.update(radiance_video_id="vid"))  # skip the submit

    polls = iter([
        {"status": "in_progress", "progress": float("nan")},   # the poison
        {"status": "in_progress", "progress": float("inf")},   # the poison
        {"status": "in_progress", "progress": True},           # junk
        {"status": "in_progress", "progress": "57"},           # junk
        {"status": "in_progress", "progress": 57.0},           # the only markable one
        {"status": "completed", "progress": None},
    ])

    async def status(base, vid):
        return next(polls)

    async def content(base, vid):
        return (b"mp4", None)  # async like the real one, awaited through the real _gen_await_request

    marked = []
    real_mark = main._gen_mark

    async def mark(jid, **fields):
        if "progress" in fields:
            marked.append(fields["progress"])
        return await real_mark(jid, **fields)

    monkeypatch.setattr(main, "GEN_VIDEO_POLL_S", 0.0)
    monkeypatch.setattr(main, "_gen_video_status", status)
    monkeypatch.setattr(main, "_gen_mark", mark)
    monkeypatch.setattr(main, "_gen_video_content", content)
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", tmp_path / "art")

    asyncio.run(main._gen_video_tail(jid, "http://slot", "prompt"))

    assert marked == [57.0]  # only the finite number marked
    text = p.read_text()
    assert "NaN" not in text and "Infinity" not in text  # the file was never poisoned
    job = g.get_job(jid)
    assert job["state"] == g.COMPLETED
    assert job["progress"] == 57.0
    json.dumps(job, allow_nan=False)  # the poll serializer survives the record


def test_validate_params_seconds_refuses_non_finite():
    """A bare Infinity on the wire (json.loads accepts the token) would ride
    params into the store and 500 the allow_nan=False polls — refuse it at
    the door; NaN and -Infinity fail the same comparison, a finite number
    stands."""
    for v in (float("inf"), float("-inf"), float("nan")):
        with pytest.raises(HTTPException):
            main._gen_validate_params("video", {"seconds": v})
    assert main._gen_validate_params("video", {"seconds": 12})["seconds"] == 12.0
