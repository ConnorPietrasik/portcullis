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


def _seed_orphan(monkeypatch, tmp_path, state, **fields):
    """A store with one in-flight record and no live task — the orphan the
    boot reaper used to be the only healer of."""
    p = tmp_path / "gen-jobs.json"
    monkeypatch.setattr(g, "JOBS_PATH", p)
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    jid = g.create_job("M", "image", "prompt", False, {}, "u")["id"]
    g.update_job(jid, lambda j: j.update(state=state, slot="s1", **fields))
    return jid


def test_orphan_sweep_heals_without_restart(tmp_path, monkeypatch):
    jid = _seed_orphan(monkeypatch, tmp_path, "starting")
    main._gen_reconcile_orphans(frozenset())
    job = g.get_job(jid)
    # lossless arm: back to QUEUED, seat released, the reason says why
    assert (job["state"], job["slot"], job["started_at"]) == (g.QUEUED, None, None)
    assert "state write failed" in job["error"] and "re-queued" in job["error"]
    # RUNNING without a radiance id: failed, with the unseen-render say-so
    g.update_job(jid, lambda j: j.update(state="running", slot="s1"))
    main._gen_reconcile_orphans(frozenset())
    job = g.get_job(jid)
    assert job["state"] == g.FAILED
    assert "unseen" in job["error"]
    # a live task is spared (the predicate is the point, not the arms)
    g.update_job(jid, lambda j: j.update(state="starting", slot="s1"))
    main._gen_reconcile_orphans(frozenset({jid}))
    assert g.get_job(jid)["state"] == g.STARTING


def test_orphan_sweep_survives_its_own_write_failure(tmp_path, monkeypatch, capsys):
    """A store that stays unwritable: the sweep's own save raises, it prints
    (rate-limited) instead of killing the tick, and heals on the first tick
    the write succeeds again — no restart."""
    jid = _seed_orphan(monkeypatch, tmp_path, "loading")
    real_save = g.save_jobs

    def boom(state):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(g, "save_jobs", boom)
    monkeypatch.setattr(main, "_gen_orphan_log_at", None)  # never logged — the first failure must print
    main._gen_reconcile_orphans(frozenset())  # must not raise
    assert "gen orphan sweep failed" in capsys.readouterr().out
    main._gen_reconcile_orphans(frozenset())  # rate-limited: no second line within 60 s
    assert "gen orphan sweep failed" not in capsys.readouterr().out
    assert g.get_job(jid)["state"] == g.LOADING  # still orphaned while the store is dead
    # the transient clears — the next sweep heals the orphan
    monkeypatch.setattr(g, "save_jobs", real_save)
    main._gen_reconcile_orphans(frozenset())
    assert g.get_job(jid)["state"] == g.QUEUED


def test_reap_stale_boot_form(tmp_path, monkeypatch):
    """The boot reaper rides the shared policy: empty live set, the restart
    reasons (the reason strings are UI-visible — pin them)."""
    jid = _seed_orphan(monkeypatch, tmp_path, "loading")
    main._gen_reap_stale()
    job = g.get_job(jid)
    assert (job["state"], job["slot"]) == (g.QUEUED, None)
    assert job["error"] == "panel-api restarted before the gen request — re-queued"
    g.update_job(jid, lambda j: j.update(state="running", slot="s1"))
    main._gen_reap_stale()
    assert g.get_job(jid)["error"] == "panel-api restarted mid-job"


def test_overview_key_census():
    """The overview payload's keys are exactly the union of the two sets (the
    note on MACHINE_OVERVIEW_KEYS in main): a new payload key, or a stale
    name, fails here."""
    w = {
        "store": {"order": []},
        "jobs": {},
        "slots": {},
        "instances": {},
        "status": {},
        "enhance_target": {},
    }
    settings = {"purposes": {"image": "M"}, "enhance": {"enabled": False}, "gc_days": 14}
    payload = main._gen_overview_payload(w, settings, None)
    m, a = set(main.MACHINE_OVERVIEW_KEYS), set(main.ADMIN_ONLY_OVERVIEW_KEYS)
    assert set(payload) == m | a  # every payload key is classified
    assert not (m & a)  # a key is machine-visible or admin-only, not both


def test_fleet_defs_dev_reports_mounted_config(tmp_path, monkeypatch):
    # the dev defs carry the mounted config's basename (the service→config
    # mapping panel-do's gpu-fleet reports on the server) — slot discovery
    # reads it, and the service-name fallback is dead for seat-shared files.
    (tmp_path / "compose").mkdir()
    (tmp_path / "compose" / "docker-compose.yml").write_text(
        "services:\n"
        "  gpu-a:\n"
        "    labels:\n"
        "      - panel.manage=A\n"
        "      - gpu.cards=1\n"
        "    volumes:\n"
        "      - ./gpu-configs/seat.yaml:/etc/radiance/radiance.yaml:ro\n"
        "  gpu-b:\n"
        "    labels:\n"
        "      - gpu.cards=2\n"
    )
    monkeypatch.chdir(tmp_path)
    defs = {d["name"]: d for d in main._fleet_defs_dev()}
    assert defs["gpu-a"]["config"] == "seat.yaml"  # a seat file, not the service name
    assert defs["gpu-b"]["config"] == ""  # no mount → the fallback upstream
    assert (defs["gpu-a"]["display"], defs["gpu-b"]["cards"]) == ("A", 2)
