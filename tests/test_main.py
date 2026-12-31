"""The write side of the progress-poison fix: a radiance video status can
report ANY JSON value as `progress` — _gen_video_tail must not mark a
non-finite or non-number onto the record (a non-finite mark would blow
save_jobs' allow_nan=False door and fail the job). The load-side heal of an
already-poisoned store is covered in test_gen_jobs (load_jobs)."""

import asyncio
import base64
import io
import json
import re
import time
import zipfile
from pathlib import Path

import pytest
from fastapi import HTTPException

import gen_jobs as g
import main

# ── /api/procs: the /proc-only top ────────────────────────────────────────


@pytest.mark.parametrize(
    ("text", "want"),
    [
        (f"0::/docker/{'a' * 64}", "a" * 64),  # cgroupfs driver (v2)
        (f"0::/system.slice/docker-{'b' * 64}.scope", "b" * 64),  # systemd driver
        (f"4:pids:/docker/{'c' * 64}", "c" * 64),  # v1
        ("0::/user.slice/user-1000.slice/session-1.scope", None),  # a host process
        ("", None),
    ],
)
def test_container_id(text, want):
    assert main._container_id(text) == want


def _fake_stat(pid: int, comm: str, utime: int, stime: int, threads: int, starttime: int) -> str:
    # fields 3..23 after the comm; f[k] = field k+3 in /proc/<pid>/stat
    f = ["0"] * 21
    f[11] = str(utime)  # field 14
    f[12] = str(stime)  # field 15
    f[17] = str(threads)  # field 20
    f[19] = str(starttime)  # field 22
    return f"{pid} ({comm}) " + " ".join(f)


def test_proc_samples_parses_stat_statm_cgroup(tmp_path):
    # pins the field offsets of _proc_samples: comm with a space AND a close
    # paren (fields start after the LAST ')'), utime+stime, threads, starttime,
    # statm pages → MiB, the cgroup join — plus a non-pid dir (ignored) and an
    # unreadable pid (skipped, never raised)
    d = tmp_path / "4242"
    d.mkdir()
    (d / "stat").write_text(_fake_stat(4242, "weird ) comm", 300, 200, 8, 777))
    (d / "statm").write_text("4242 512 100 100 1 0 4\n")
    (d / "cgroup").write_text(f"0::/docker/{'a' * 64}\n")
    (tmp_path / "not-a-pid").mkdir()
    (tmp_path / "7").mkdir()  # no stat file → skipped
    before = time.monotonic()
    got = main._proc_samples(str(tmp_path))
    after = time.monotonic()
    assert len(got) == 1
    pid, name, jiffies, rss_mib, threads, cid, now, starttime = got[0]
    assert (pid, name, jiffies, threads, cid, starttime) == (4242, "weird ) comm", 500.0, 8, "a" * 64, 777)
    assert rss_mib == round(512 * main._PROC_PAGE_MIB)
    assert before <= now <= after


# (pid, name, jiffies, rss_mib, threads, cid, monotonic, starttime)
def test_proc_rows_delta_attribution_and_reuse():
    prev = {42: (100.0, 0.0, 10.0), 7: (500.0, 0.0, 20.0), 9: (50.0, 0.0, 30.0), 13: (200.0, 0.6, 40.0)}
    samples = [
        (42, "python3", 150.0, 512, 8, "cid1", 1.0, 10.0),  # same instance → 50 jiffies / 1 s at 100 Hz → 50 %
        (7, "nginx", 480.0, 256, 4, None, 1.0, 20.0),  # jiffies went backwards — a reused pid, not a negative rate
        (9, "sshd", 80.0, 16, 1, "cid2", 1.0, 31.0),  # jiffies rose but starttime changed — reused pid
        (11, "cron", 10.0, 16, 1, None, 1.0, 32.0),  # first sight → null, like every other rate
        (13, "bash", 210.0, 16, 1, None, 1.0, 40.0),  # dt 0.4 s — too small a window for a rate → null
    ]
    rows = {r["pid"]: r for r in main._proc_rows(samples, prev, {"cid1": "LLM TP2", "cid2": "SearXNG"})}
    assert rows[42]["cpu_pct"] == 50.0 and rows[42]["container"] == "LLM TP2"
    assert rows[7]["cpu_pct"] is None and rows[7]["container"] is None
    assert rows[9]["cpu_pct"] is None and rows[9]["container"] == "SearXNG"
    assert rows[11]["cpu_pct"] is None
    assert rows[13]["cpu_pct"] is None


def test_proc_container_join_is_on_the_short_id(monkeypatch):
    # docker ps IDs are 12-hex while /proc/<pid>/cgroup names the full 64 —
    # the join must be on the prefix or every container renders as a host proc
    monkeypatch.setattr(
        main,
        "containers_cached",
        lambda: [{"ID": "a1b2c3d4e5f6", "Names": "/gen-tp1a", "Labels": ""}],
    )
    main._proc_names_cache["data"] = None  # the name cache outlives the monkeypatch
    names = main._proc_container_names()
    cid = main._container_id(f"0::/docker/{'a1b2c3d4e5f6' + '0' * 52}")
    assert cid is not None and names.get(cid[:12]) == "gen-tp1a"


def test_proc_container_names_negative_cache(monkeypatch):
    # a failing docker must not re-spawn the sudo panel-do subprocess per procs
    # poll — the failure is cached for PROCS_NAMES_FAIL_TTL
    calls = []

    def boom():
        calls.append(1)
        raise HTTPException(500, "docker down")

    monkeypatch.setattr(main, "containers_cached", boom)
    monkeypatch.setitem(main._proc_names_cache, "data", None)
    monkeypatch.setitem(main._proc_names_cache, "ttl", main._PROCS_NAMES_TTL)
    assert main._proc_container_names() == {}
    assert main._proc_container_names() == {}  # cached failure — no second fetch
    assert len(calls) == 1
    assert main._proc_names_cache["ttl"] == main._PROCS_NAMES_FAIL_TTL


def test_proc_union_caps_both_sorts_and_dedupes():
    # 120 rows whose two metrics are anti-correlated, so the RSS top and the
    # CPU top are disjoint: the union is exactly 2×limit, the middle is out
    rows = [
        {"pid": i, "name": f"p{i}", "cpu_pct": float(119 - i), "rss_mib": float(i), "threads": 1, "container": None}
        for i in range(120)
    ]
    got = main._proc_union(rows, 50)
    pids = {r["pid"] for r in got}
    assert len(got) == 100
    assert {0, 119} <= pids  # one top of each sort
    assert not (set(range(50, 70)) & pids)  # neither top — out


def _seed_video_job(tmp_path, monkeypatch) -> str:
    p = tmp_path / "gen-jobs.json"
    monkeypatch.setattr(g, "JOBS_PATH", p)
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")  # the real update_job takes the store lock
    jid = g.create_job("Vid", "video", "prompt", False, {}, "u")["id"]
    g.update_job(jid, lambda j: j.update(radiance_video_id="vid"))  # skip the submit
    return jid


def test_video_tail_refuses_junk_progress(tmp_path, monkeypatch):
    jid = _seed_video_job(tmp_path, monkeypatch)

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
    text = (tmp_path / "gen-jobs.json").read_text()
    assert "NaN" not in text and "Infinity" not in text  # the file was never poisoned
    job = g.get_job(jid)
    assert job["state"] == g.COMPLETED
    assert job["progress"] == 57.0
    json.dumps(job, allow_nan=False)  # the poll serializer survives the record


def test_video_status_passes_the_step_counters_through(monkeypatch):
    """The ETA stands on radiance's own step counters (the video object carries
    steps_done/steps_total beside progress) — the poll must not drop them."""

    class Reply:
        status_code = 200

        def json(self):
            return {"id": "v1", "status": "in_progress", "progress": 30, "steps_done": 9, "steps_total": 30}

    class Client:
        async def get(self, *a, **k):
            return Reply()

    monkeypatch.setattr(main, "_gen_http", Client())
    v = asyncio.run(main._gen_video_status("http://slot", "v1"))
    assert (v["status"], v["progress"], v["steps_done"], v["steps_total"]) == ("in_progress", 30, 9, 30)


def test_video_tail_publishes_and_clears_the_eta(tmp_path, monkeypatch):
    """The ETA's plumbing: the tail feeds its in_progress polls (junk and all)
    to the estimator, publishes the figure on _GEN_ETA — what the overview's
    in-flight rows serve — and clears it on the way out."""
    jid = _seed_video_job(tmp_path, monkeypatch)
    polls = [
        {"status": "queued", "progress": 0},  # radiance has not reached the steps
        {"status": "in_progress", "progress": 10.0, "steps_done": 3, "steps_total": 30},
        {"status": "in_progress", "progress": 20.0, "steps_done": "6", "steps_total": True},  # junk counters
        {"status": "completed", "progress": None},
    ]
    served, pushed = [], []

    async def status(base, vid):
        served.append(dict(main._GEN_ETA))  # what the overview would answer right now
        return polls.pop(0)

    class FakeEta:
        def push(self, t, prog, done, total):
            pushed.append((prog, done, total))
            return None if len(pushed) == 1 else 12.0

    async def content(base, vid):
        return (b"mp4", None)

    monkeypatch.setattr(main, "_GenEta", FakeEta)
    monkeypatch.setattr(main, "GEN_VIDEO_POLL_S", 0.0)
    monkeypatch.setattr(main, "_gen_video_status", status)
    monkeypatch.setattr(main, "_gen_video_content", content)
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", tmp_path / "art")

    asyncio.run(main._gen_video_tail(jid, "http://slot", "prompt"))

    assert pushed == [(10.0, 3.0, 30.0), (20.0, None, None)]  # junk counters arrive as None
    assert served == [{}, {}, {}, {jid: 12.0}]  # queued: no push · no rate yet · the figure · completion
    assert main._GEN_ETA == {}


# ── the render's ETA (main._GenEta) ────────────────────────────────────────


def _eta_run(samples):
    eta = main._GenEta()
    out = None
    for s in samples:
        out = eta.push(*s)
    return out


def _steps(total: int, t0: float, dt: float, upto: int):
    """One render's in_progress polls: `upto` of `total` steps, one every `dt`
    seconds from t0, progress on radiance's 0-90 mapping."""
    return [(t0 + i * dt, 90.0 * i / total, float(i), float(total)) for i in range(upto + 1)]


def test_video_eta_is_the_steps_remainder():
    # 20 of 40 steps done at a steady 5 s/step → 20 steps left at 0.2/s
    assert _eta_run(_steps(40, 0.0, 5.0, 20)) == 100.0


def test_video_eta_prices_the_rest_at_the_recent_rate():
    """An upscaled video's small steps run faster than its full ones, so the
    rate is the WINDOW's: the mean since the first step would price the
    remaining full steps at the small ones' speed."""
    slow = [(15.0 + (i - 11) * 5.0, 90.0 * i / 40, float(i), 40.0) for i in range(11, 21)]
    got = _eta_run(_steps(40, 0.0, 1.0, 10) + slow)
    assert got == 100.0  # 20 steps left at the recent 5 s/step …
    assert got != 60.0  # … not at the whole run's 3 s/step


def test_video_eta_a_junk_poll_does_not_blind_it():
    """A poll whose counters are junk still knows the steps of the one before."""
    assert _eta_run(_steps(40, 0.0, 5.0, 19) + [(100.0, None, None, None)]) == 105.0


def test_video_eta_a_stall_falls_back_to_the_longer_history():
    """No step inside the window (a slow one between polls): the rate is the
    whole history's, rather than a span of zero."""
    pts = _steps(40, 0.0, 5.0, 4) + [(25.0 + i * 5.0, 11.25, 5.0, 40.0) for i in range(5)]
    assert _eta_run(pts) == 315.0  # 35 steps left at the history's 5 steps / 45 s


def test_video_eta_the_decode_band_is_the_remaining_progress():
    """The steps are done and nothing counts the frames' work: the last 10
    progress points are extrapolated at their own rate."""
    pts = [(i * 5.0, 90.0 + 2.0 * i, 40.0, 40.0) for i in range(4)]
    assert _eta_run(pts) == 10.0  # 4 points left at 2 points / 5 s


def test_video_eta_needs_a_rate_to_stand_on():
    assert _eta_run([]) is None
    assert _eta_run([(0.0, 0.0, 0.0, 40.0)]) is None  # one poll — nothing to compare
    assert _eta_run([(0.0, None, None, None), (5.0, None, None, None)]) is None  # junk from the slot
    # a rate so slow the figure would be nonsense rather than an estimate
    assert _eta_run([(0.0, 0.0, 0.0, 1000.0), (20000.0, 0.09, 1.0, 1000.0)]) is None


def test_validate_params_seconds_refuses_non_finite():
    """A bare Infinity on the wire (json.loads accepts the token) would ride
    params into the store and 500 the allow_nan=False polls — refuse it at
    the door; NaN and -Infinity fail the same comparison, a finite number
    stands."""
    for v in (float("inf"), float("-inf"), float("nan")):
        with pytest.raises(HTTPException):
            main._gen_validate_params("video", {"seconds": v})
    assert main._gen_validate_params("video", {"seconds": 12})["seconds"] == 12.0


def test_validate_params_latent_upscale():
    """Shape only, as with seconds: a positive finite factor stands (2 = the
    toggle's), the model's own max factor is radiance's submit 400 — and the
    field is video-only (the image's allowed set refuses it by name)."""
    assert main._gen_validate_params("video", {"latent_upscale": 2})["latent_upscale"] == 2.0
    assert main._gen_validate_params("video", {"latent_upscale": 2.0})["latent_upscale"] == 2.0
    for v in (True, 0, -1, "2", float("nan"), float("inf")):
        with pytest.raises(HTTPException):
            main._gen_validate_params("video", {"latent_upscale": v})
    with pytest.raises(HTTPException):
        main._gen_validate_params("image", {"latent_upscale": 2})


def test_latent_upscale_travels_with_the_video_submit(monkeypatch):
    """The factor > 1 rides the radiance body; absent or 1 (the absence)
    sends no field at all — a model without an upscaler would 400 it."""
    sent = _stub_post(monkeypatch, {"id": "vid"})
    job = {"model": "V", "params": {"latent_upscale": 2.0}, "size": "1344x768"}
    asyncio.run(main._gen_video_submit("http://slot:8000", job, "a fox"))
    assert sent["body"]["latent_upscale"] == 2.0
    asyncio.run(main._gen_video_submit("http://slot:8000", {"model": "V", "params": {"latent_upscale": 1.0}}, "a fox"))
    assert "latent_upscale" not in sent["body"]
    asyncio.run(main._gen_video_submit("http://slot:8000", {"model": "V", "params": {}}, "a fox"))
    assert "latent_upscale" not in sent["body"]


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
        "autotag_target": {},
    }
    settings = {"purposes": {"image": "M"}, "enhance": {"enabled": False}, "autotag": {"enabled": False},
                "negative": {}, "gc_days": 14}
    payload = main._gen_overview_payload(w, settings, None)
    m, a = set(main.MACHINE_OVERVIEW_KEYS), set(main.ADMIN_ONLY_OVERVIEW_KEYS)
    assert set(payload) == m | a  # every payload key is classified
    assert not (m & a)  # a key is machine-visible or admin-only, not both


def test_settings_body_carries_negative():
    """The endpoint's body model must forward every settings key to
    validate_settings — Pydantic drops undeclared keys, and the
    rebuild-from-body PUT would then silently wipe them from the file."""
    parsed = main.GenSettingsBody.model_validate(
        {"purposes": {"image": "M"}, "enhance": {"enabled": False}, "autotag": {"enabled": True},
         "negative": {"M": False, "V": True}, "gc_days": 14})
    clean, errors = g.validate_settings(
        parsed.model_dump(),
        {"s1": {"name": "s1", "models": {"M": "image", "V": "video"},
                "mlens": {"M": 8000, "V": 8000}, "running": True, "ip": "10.0.0.1"}},
        {"gpu-writer": {"llms": ["Writer", "Uncensored"]}})
    assert errors == []
    assert clean["negative"] == {"M": False, "V": True}
    assert clean["autotag"]["enabled"] is True


def test_settings_patch_writes_only_what_it_sends(tmp_path, monkeypatch):
    """PATCH through the route: a partial body changes its own keys and
    leaves the stored document's rest alone, an unknown key is refused by
    name, and a patch that would validate badly applies nothing."""
    monkeypatch.setattr(g, "SETTINGS_PATH", tmp_path / "gen-settings.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-settings.lock")
    monkeypatch.setattr(g, "load_caps", lambda: {"models": {"M": {"edits": False, "path": "", "at": 1.0}}})
    monkeypatch.setattr(
        main, "_gen_world",
        lambda: {"slots": {"s1": {"name": "s1", "models": {"M": "image"}, "mlens": {"M": 8000},
                                  "running": True, "ip": "10.0.0.1"}},
                 "instances": {"gpu-writer": {"llms": ["Writer", "Uncensored"]}}})
    assert main.gen_settings_put(main.GenSettingsBody(purposes={"image": "M"}, gc_days=7), "admin")["settings"]["gc_days"] == 7

    got = main.gen_settings_patch({"gc_days": 30, "enhance": {"enabled": False}}, "admin")["settings"]
    assert (got["gc_days"], got["purposes"], got["enhance"]["enabled"]) == (30, {"image": "M"}, False)
    assert (got["enhance"]["instance"], got["enhance"]["model"]) == ("gpu-writer", "Writer")
    assert g.load_settings()["gc_days"] == 30  # on disk, not only in the reply

    with pytest.raises(HTTPException) as bad_key:
        main.gen_settings_patch({"gc_day": 30}, "admin")
    assert bad_key.value.status_code == 400 and "'gc_day'" in bad_key.value.detail
    with pytest.raises(HTTPException) as bad_value:
        main.gen_settings_patch({"purposes": {"image": "Nope"}}, "admin")
    assert bad_value.value.status_code == 400 and "unknown model" in bad_value.value.detail
    assert g.load_settings()["gc_days"] == 30  # neither refusal wrote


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
        "      - gpu.private=true\n"
        "    volumes:\n"
        "      - ./gpu-configs/seat.yaml:/etc/radiance/radiance.yaml:ro\n"
        "  gpu-b:\n"
        "    labels:\n"
        "      - gpu.cards=2\n"
        "      - gpu.host=shared\n"
        "  gpu-c:\n"
        "    labels:\n"
        "      - gpu.cards=1\n"
        "      - gpu.host=shared_bad\n"
    )
    monkeypatch.chdir(tmp_path)
    defs = {d["name"]: d for d in main._fleet_defs_dev()}
    assert defs["gpu-a"]["config"] == "seat.yaml"  # a seat file, not the service name
    assert defs["gpu-b"]["config"] == ""  # no mount → the fallback upstream
    assert (defs["gpu-a"]["display"], defs["gpu-b"]["cards"]) == ("A", 2)
    assert (defs["gpu-a"]["private"], defs["gpu-b"]["private"]) == (True, False)
    assert (defs["gpu-a"]["host"], defs["gpu-b"]["host"], defs["gpu-c"]["host"]) == ("", "shared", "c")


# ── the negative prompt → radiance's request ─────────────────────────────────


def _stub_post(monkeypatch, payload):
    """The gen client's post → captures the body, answers `payload`. `_gen_http`
    is built in the lifespan, so a test never has a real one."""
    sent = {}

    class Resp:
        status_code = 200
        text = ""

        def json(self):
            return payload

    class Client:
        @staticmethod
        async def post(url, headers=None, json=None, **kw):
            sent["url"] = url
            sent["body"] = json
            sent["data"] = kw.get("data")  # a form post (a conditioned video)
            sent["files"] = kw.get("files")
            return Resp()

    monkeypatch.setattr(main, "_gen_http", Client())
    return sent


_PIC = base64.b64encode(b"png-bytes").decode()


@pytest.mark.parametrize(
    ("job", "want"),
    [
        ({}, None),  # a job that never asked for a negative
        ({"negative_prompt": "blurry"}, "blurry"),
        ({"negative_prompt": ""}, None),  # blank sends no field at all
        ({"negative_prompt": None, "enhanced_negative": None}, None),
        # the enhance phase's split wins — the typed text is the fallback
        ({"negative_prompt": "blurry", "enhanced_negative": "text, watermark"}, "text, watermark"),
        ({"enhanced_negative": "text"}, "text"),
    ],
)
def test_gen_negative(job, want):
    assert main._gen_negative(job) == want


def test_negative_travels_with_the_image_request(monkeypatch):
    sent = _stub_post(monkeypatch, {"data": [{"b64_json": _PIC}]})
    job = {"model": "M", "params": {}, "negative_prompt": "blurry, text"}
    assert asyncio.run(main._gen_image_call("http://slot:8000", job, "a fox")) == b"png-bytes"
    assert sent["body"]["negative_prompt"] == "blurry, text"
    asyncio.run(main._gen_image_call("http://slot:8000", {**job, "negative_prompt": None}, "a fox"))
    assert "negative_prompt" not in sent["body"]  # a refused field must never be sent


def test_negative_travels_with_the_edit_request(monkeypatch):
    sent = _stub_post(monkeypatch, {"data": [{"b64_json": _PIC}]})
    job = {"model": "M", "params": {}, "negative_prompt": "blurry", "edit": {"images": []}}
    monkeypatch.setattr(main, "_gen_input_urls", lambda j: ["data:image/png;base64," + _PIC])
    asyncio.run(main._gen_image_call("http://slot:8000", job, "a fox"))
    assert sent["url"] == "http://slot:8000/v1/images/edits"
    assert sent["body"]["negative_prompt"] == "blurry"


def test_negative_travels_with_the_video_submit(monkeypatch):
    sent = _stub_post(monkeypatch, {"id": "vid"})
    job = {"model": "V", "params": {}, "enhanced_negative": "captions"}
    assert asyncio.run(main._gen_video_submit("http://slot:8000", job, "a fox")) == "vid"
    assert sent["body"]["negative_prompt"] == "captions"
    asyncio.run(main._gen_video_submit("http://slot:8000", {**job, "enhanced_negative": None}, "a fox"))
    assert "negative_prompt" not in sent["body"]


def test_plain_video_submit_is_json_with_no_task(monkeypatch):
    """t2v (no cond block) keeps the JSON request: no `task`, no file parts."""
    sent = _stub_post(monkeypatch, {"id": "vid"})
    asyncio.run(main._gen_video_submit("http://slot:8000", {"model": "V", "params": {"seconds": 5}}, "a fox"))
    assert sent["body"]["seconds"] == "5" and "task" not in sent["body"]
    assert sent["data"] is None and sent["files"] is None


def test_conditioned_video_posts_a_form_named_by_the_record(monkeypatch, tmp_path):
    """The media forces a form: the mode's radiance task and the scalar fields
    ride as form values, every file under the part its record names, in the
    record's order."""
    art = tmp_path / "gen"
    art.mkdir()
    (art / "job-1-in0.png").write_bytes(b"png-bytes")
    (art / "job-1-in1.mp4").write_bytes(b"mp4-bytes")
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", art)
    sent = _stub_post(monkeypatch, {"id": "vid"})
    job = {
        "model": "V",
        "params": {"seconds": 5.0, "size": "1344x768", "seed": 3, "latent_upscale": 2.0},
        "negative_prompt": "text",
        "cond": {
            "mode": "v2v",
            "parts": [
                {"part": "ref_image_1", "url": "/gen/job-1-in0.png", "mime": "image/png", "size": 9},
                {"part": "ref_video_1", "url": "/gen/job-1-in1.mp4", "mime": "video/mp4", "size": 9},
            ],
        },
    }
    assert asyncio.run(main._gen_video_submit("http://slot:8000", job, "a fox")) == "vid"
    assert sent["body"] is None and sent["data"]["task"] == "ref2va"
    assert sent["data"]["model"] == "V" and sent["data"]["negative_prompt"] == "text"
    assert sent["data"]["seconds"] == "5.0" and sent["data"]["seed"] == 3
    assert sent["data"]["latent_upscale"] == 2.0  # the factor > 1 still rides (the absence never does)
    assert [p[0] for p in sent["files"]] == ["ref_image_1", "ref_video_1"]
    assert sent["files"][1][1] == ("job-1-in1.mp4", b"mp4-bytes", "video/mp4")


def test_media_door_reads_images_by_the_kind(tmp_path):
    """The same `images` field means two things: an image model's pictures are
    its edit's sources (the mode table never gates them), a video model's are
    its conditioning. A mode, clip or mask on the wrong kind is refused."""
    pic = "data:image/png;base64," + _PIC
    clip = "data:video/mp4;base64," + base64.b64encode(b"\0\0\0 ftypmp42").decode()
    body = lambda **kw: main.GenJobBody(model="m", prompt="a fox", **kw)  # noqa: E731
    # an edit's pictures are not video conditioning: no parts, no refusal
    assert main._gen_media_door("image", "NoctQ-V4", body(images=[pic] * 3)) == ("t2v", [])
    assert main._gen_media_door("video", "Minimax", body()) == ("t2v", [])
    assert main._gen_media_door("video", "Minimax", body(mode="v2v", images=[pic], clips=[clip])) == (
        "v2v",
        ["ref_image_1", "ref_video_1"],
    )
    # up to three source clips, in order
    assert main._gen_media_door("video", "Minimax", body(mode="v2v", clips=[clip] * 3)) == (
        "v2v",
        ["ref_video_1", "ref_video_2", "ref_video_3"],
    )
    with pytest.raises(ValueError, match="a mode conditions a video"):
        main._gen_media_door("image", "NoctQ-V4", body(mode="i2v", images=[pic]))
    with pytest.raises(ValueError, match="a source clip goes to a video"):
        main._gen_media_door("image", "NoctQ-V4", body(images=[pic], clips=[clip]))
    with pytest.raises(ValueError, match="image edit.s first picture"):
        main._gen_media_door("video", "Minimax", body(mode="i2v", images=[pic], mask=pic))
    with pytest.raises(ValueError, match="not a video mode"):
        main._gen_media_door("video", "Minimax", body(mode="l2v"))
    with pytest.raises(ValueError, match="takes no pictures"):
        main._gen_media_door("video", "Minimax", body(images=[pic]))  # the mode left at t2v
    with pytest.raises(ValueError, match="1–3 clips"):
        main._gen_media_door("video", "Minimax", body(mode="v2v", clips=[clip] * 4))  # past radiance's kMaxRefVideos


def test_missing_video_media_fails_rather_than_drops_it(monkeypatch, tmp_path):
    """A cond file the age GC took fails the job — the request must not go out
    without it."""
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", tmp_path)
    job = {
        "cond": {
            "mode": "i2v",
            "parts": [{"part": "first_frame", "url": "/gen/job-9-in0.png", "mime": "image/png"}],
        }
    }
    with pytest.raises(main._GenError, match="job-9-in0.png is gone"):
        main._gen_cond_parts(job)


def test_conditioning_pictures_exclude_the_clip():
    """The pictures are the pictures: a v2v job's clip is a row _gen_pics
    leaves out (it rides as a video part — _gen_clips)."""
    pic, clip = {"part": "ref_image_1", "mime": "image/png"}, {"part": "ref_video_1", "mime": "video/mp4"}
    assert main._gen_pics({"cond": {"mode": "v2v", "parts": [pic, clip]}}) == [pic]
    assert main._gen_pics({"edit": {"images": [pic]}}) == [pic]
    assert main._gen_pics({}) == []


def test_delete_takes_the_conditioning_files(tmp_path, monkeypatch):
    """One rule drops a job's files: the record's delete reaches the mode's
    media exactly like an edit's pictures (they share the -inN naming) — and
    every thumb written beside them."""
    art = tmp_path / "gen"
    art.mkdir()
    for name in (
        "job-2.png",
        "job-2-thumb.webp",
        "job-2-in0.png",
        "job-2-in0-thumb.webp",
        "job-2-in1.mp4",
        "job-2-in2.png",
    ):
        (art / name).write_bytes(b"x")
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", art)
    main._gen_delete_artifacts(
        {
            "artifact": {"url": "/gen/job-2.png", "thumb": "/gen/job-2-thumb.webp"},
            "edit": {"images": [{"url": "/gen/job-2-in0.png", "thumb": "/gen/job-2-in0-thumb.webp"}]},
            "cond": {
                "mode": "v2v",
                "parts": [
                    {"part": "ref_image_1", "url": "/gen/job-2-in0.png"},
                    {"part": "ref_video_1", "url": "/gen/job-2-in1.mp4"},
                    {"part": "ref_image_2", "url": "/gen/job-2-in2.png"},
                ],
            },
        }
    )
    assert sorted(p.name for p in art.iterdir()) == []


# ── thumbnails: what the gallery loads instead of the full files ────────────


def _photo(w: int = 1024, h: int = 768) -> bytes:
    """A picture PIL can read (a thumb of it is what the test asserts on)."""
    from PIL import Image

    im = Image.effect_noise((w // 8, h // 8), 80).convert("L").resize((w, h)).convert("RGB")
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()


def test_every_kind_gets_a_thumb(tmp_path, monkeypatch):
    """The grid shows a page of these at once, so an IMAGE artifact gets a thumb
    too (not only a video's first frame) — and the video's is radiance's
    full-resolution frame shrunk, not stored as it came."""
    art = tmp_path / "gen"
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", art)
    pic = _photo(2048, 1024)

    image = main._gen_write_artifact({"id": "job-1", "kind": "image"}, pic, None)
    assert image["thumb"] == "/gen/job-1-thumb.webp"

    frame = _photo(2048, 1024)
    video = main._gen_write_artifact({"id": "job-2", "kind": "video"}, b"mp4-bytes", frame)
    assert video["thumb"] == "/gen/job-2-thumb.webp"

    for name, source in (("job-1-thumb.webp", pic), ("job-2-thumb.webp", frame)):
        blob = (art / name).read_bytes()
        assert blob[:4] == b"RIFF" and blob[8:12] == b"WEBP"
        assert len(blob) < len(source) / 10
        assert (art / name).stat().st_mode & 0o777 == 0o644  # panel-web reads it as another user


def test_an_unreadable_artifact_stands_without_a_thumb(tmp_path, monkeypatch):
    """A thumb is a bonus: bytes no library can decode leave the job
    completed, with the UI falling back to the full file."""
    art = tmp_path / "gen"
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", art)
    job = main._gen_write_artifact({"id": "job-3", "kind": "image"}, b"not a picture", None)
    assert job["thumb"] is None
    assert (art / "job-3.png").read_bytes() == b"not a picture"


def test_stored_inputs_carry_a_thumb_per_picture(tmp_path, monkeypatch):
    """A source picture is the page's heaviest file (a phone photo) and the
    gallery shows it in a chip and a strip; a clip has no thumb to give."""
    art = tmp_path / "gen"
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", art)
    rows = main._gen_store_inputs(
        "job-4",
        [("job-4-in0", (_photo(1600, 1200), "image/png")), ("job-4-in1", (b"\x1a\x45\xdf\xa3clip", "video/webm"))],
    )
    assert rows[0]["thumb"] == "/gen/job-4-in0-thumb.webp"
    assert (art / "job-4-in0-thumb.webp").is_file()
    assert rows[1]["thumb"] is None


def test_a_failed_thumb_write_never_sinks_the_job(tmp_path, monkeypatch):
    """The thumb is a bonus at every write site: a write that fails (a full
    disk — here a directory squatting on the thumb's name) leaves the job
    completed with thumb None, never a FAILED record and never a lost
    artifact."""
    art = tmp_path / "gen"
    art.mkdir()
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", art)
    (art / "job-5-thumb.webp").mkdir()
    (art / "job-6-thumb.webp").mkdir()
    (art / "job-7-in0-thumb.webp").mkdir()
    image = main._gen_write_artifact({"id": "job-5", "kind": "image"}, _photo(64, 64), None)
    assert image["thumb"] is None and (art / "job-5.png").is_file()
    video = main._gen_write_artifact({"id": "job-6", "kind": "video"}, b"mp4", _photo(64, 64))
    assert video["thumb"] is None and (art / "job-6.mp4").is_file()
    rows = main._gen_store_inputs("job-7", [("job-7-in0", (_photo(64, 64), "image/png"))])
    assert rows[0]["thumb"] is None and (art / "job-7-in0.png").is_file()


def test_a_refused_picture_is_remembered_where_it_is_stored(tmp_path, monkeypatch):
    """A picture make_thumb refuses AT STORE time is recorded right away —
    the backfill would otherwise re-read the same broken bytes once before
    learning what create already knew. A clip is not a refusal (its bytes are
    never read for one)."""
    art = tmp_path / "gen"
    art.mkdir()
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", art)
    failed: set[str] = set()
    monkeypatch.setattr(main, "_GEN_THUMB_FAILED", failed)
    rows = main._gen_store_inputs(
        "job-9",
        [("job-9-in0", (b"not a picture", "image/png")), ("job-9-in1", (b"\x1a\x45\xdf\xa3clip", "video/webm"))],
    )
    assert rows[0]["thumb"] is None and rows[1]["thumb"] is None
    assert failed == {"/gen/job-9-in0.png"}
    art_art = main._gen_write_artifact({"id": "job-8", "kind": "image"}, b"not a picture", None)
    assert art_art["thumb"] is None
    assert failed == {"/gen/job-9-in0.png", "/gen/job-8.png"}


def test_thumb_backfill_fills_what_predates_thumbs(tmp_path, monkeypatch):
    """The jobs stored before thumbs existed get theirs on the engine's GC
    window — the record and the file together, oldest first, `limit` at a
    time; the next window carries on."""
    art = tmp_path / "gen"
    art.mkdir()
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", art)
    monkeypatch.setattr(main, "_GEN_THUMB_FAILED", set())
    monkeypatch.setattr(g, "JOBS_PATH", tmp_path / "gen-jobs.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    photo = _photo(1024, 768)
    for n in (3, 2, 1):  # the last job created is the oldest
        jid = g.create_job("M", "image", "a fox", False, {}, "u")["id"]
        (art / f"{jid}.png").write_bytes(photo)
        (art / f"{jid}-in0.png").write_bytes(photo)
        g.update_job(
            jid,
            lambda j, n=n: j.update(
                created_at=j["created_at"] - 100 * n,
                state=g.COMPLETED,
                artifact={"url": f"/gen/{j['id']}.png", "mime": "image/png", "size": len(photo)},
                edit={"images": [{"url": f"/gen/{j['id']}-in0.png", "mime": "image/png", "size": len(photo)}]},
            ),
        )

    first = main._gen_thumb_backfill(limit=1)
    jobs = g.load_jobs()["jobs"]
    oldest = min(jobs, key=lambda j: jobs[j]["created_at"])
    assert first == [f"/gen/{oldest}-thumb.webp"]  # the row budget stops it mid-job
    assert g.get_job(oldest)["artifact"]["thumb"] == f"/gen/{oldest}-thumb.webp"
    assert "thumb" not in g.get_job(oldest)["edit"]["images"][0]  # its second row waits for the next window
    untouched = [j for j in jobs if j != oldest][0]
    assert not (art / f"{untouched}-thumb.webp").exists()  # the limit stops it here

    assert len(main._gen_thumb_backfill()) == 5  # the next window finishes the rest
    for jid, job in g.load_jobs()["jobs"].items():
        assert job["artifact"]["thumb"] == f"/gen/{jid}-thumb.webp"
        assert (art / f"{jid}-in0-thumb.webp").is_file()


def test_thumb_backfill_passes_over_what_it_cannot_shrink(tmp_path, monkeypatch):
    """A video's MP4 is never read for one (nothing here decodes a frame out of
    it) and a picture whose file is gone is skipped — neither turns the window
    into a failure, and neither leaves a record pointing at a thumb that isn't
    there."""
    art = tmp_path / "gen"
    art.mkdir()
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", art)
    monkeypatch.setattr(main, "_GEN_THUMB_FAILED", set())
    monkeypatch.setattr(g, "JOBS_PATH", tmp_path / "gen-jobs.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    jid = g.create_job("M", "video", "a fox", False, {}, "u")["id"]
    g.update_job(
        jid,
        lambda j: j.update(
            state=g.COMPLETED,
            artifact={"url": "/gen/job-000001.mp4", "mime": "video/mp4", "size": 3},
            cond={
                "mode": "i2v",
                "parts": [
                    {"part": "ref_video_1", "url": "/gen/job-000001-in0.mp4", "mime": "video/mp4", "size": 3},
                    {"part": "first_frame", "url": "/gen/job-000001-in1.png", "mime": "image/png", "size": 3},
                ],
            },
        ),
    )
    (art / "job-000001-in0.mp4").write_bytes(b"\x1a\x45\xdf\xa3clip")  # not a picture
    assert main._gen_thumb_backfill() == []  # the missing frame is skipped, not raised
    assert g.get_job(jid)["artifact"] == {"url": "/gen/job-000001.mp4", "mime": "video/mp4", "size": 3}


def test_thumb_backfill_never_re_reads_what_it_refused(tmp_path, monkeypatch):
    """A picture no library can decode is remembered as refused: the file is
    immutable, so every GC window re-reading it would decode the same broken
    bytes forever (a multi-MiB read + decode per window, for nothing)."""
    art = tmp_path / "gen"
    art.mkdir()
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", art)
    monkeypatch.setattr(main, "_GEN_THUMB_FAILED", set())
    monkeypatch.setattr(g, "JOBS_PATH", tmp_path / "gen-jobs.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    jid = g.create_job("M", "image", "a fox", False, {}, "u")["id"]
    g.update_job(
        jid,
        lambda j: j.update(
            state=g.COMPLETED, artifact={"url": f"/gen/{j['id']}.png", "mime": "image/png", "size": 3}
        ),
    )
    (art / f"{jid}.png").write_bytes(b"not a picture")
    reads: list[str] = []
    real_read = Path.read_bytes

    def traced(self: Path) -> bytes:
        reads.append(self.name)
        return real_read(self)

    monkeypatch.setattr(Path, "read_bytes", traced)
    assert main._gen_thumb_backfill() == []
    assert f"{jid}.png" in reads  # read once, refused…
    reads.clear()
    assert main._gen_thumb_backfill() == []  # …and never read again
    assert f"{jid}.png" not in reads
    assert g.get_job(jid)["artifact"] == {"url": f"/gen/{jid}.png", "mime": "image/png", "size": 3}


def test_thumb_backfill_forgets_refusals_of_gone_records(tmp_path, monkeypatch):
    """The refusal set stays bounded by the store: a record that left it
    (deleted, trimmed by the count cap) is never revisited, so its refused
    URLs are dropped instead of standing for the process's life."""
    art = tmp_path / "gen"
    art.mkdir()
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", art)
    failed: set[str] = set()
    monkeypatch.setattr(main, "_GEN_THUMB_FAILED", failed)
    monkeypatch.setattr(g, "JOBS_PATH", tmp_path / "gen-jobs.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    jid = g.create_job("M", "image", "a fox", False, {}, "u")["id"]
    g.update_job(
        jid,
        lambda j: j.update(
            state=g.COMPLETED, artifact={"url": f"/gen/{jid}.png", "mime": "image/png", "size": 3}
        ),
    )
    (art / f"{jid}.png").write_bytes(b"not a picture")
    assert main._gen_thumb_backfill() == []
    assert failed == {f"/gen/{jid}.png"}  # refused once, remembered

    g.remove_job(jid)
    g.create_job("M", "image", "another", False, {}, "u")  # a record in the store
    main._gen_thumb_backfill()
    assert failed == set()  # the gone record's refusal is forgotten


def test_content_variant_answers_the_thumb_bytes(tmp_path, monkeypatch):
    """The record's thumb URL is a /gen/ one — behind Authelia. A consumer with
    no browser session (the machine door) gets the same small webp through the
    byte path, as radiance's own video content does."""
    art = tmp_path / "gen"
    art.mkdir()
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", art)
    monkeypatch.setattr(g, "JOBS_PATH", tmp_path / "gen-jobs.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    photo = _photo(1024, 768)
    (art / "job-000001.png").write_bytes(photo)
    jid = g.create_job("M", "image", "a fox", False, {}, "u")["id"]
    g.update_job(
        jid,
        lambda j: j.update(
            artifact={
                "url": "/gen/job-000001.png",
                "mime": "image/png",
                "size": len(photo),
                "thumb": "/gen/job-000001-thumb.webp",
            }
        ),
    )
    main._gen_put_thumb("job-000001", g.make_thumb(photo))

    full = main.gen_job_content(jid=jid, variant="full", who=None)
    assert (full.media_type, Path(full.path).read_bytes()) == ("image/png", photo)
    small = main.gen_job_content(jid=jid, variant="thumbnail", who=None)
    assert small.media_type == "image/webp"
    assert Path(small.path).read_bytes()[:4] == b"RIFF"

    with pytest.raises(HTTPException) as bad:
        main.gen_job_content(jid=jid, variant="poster", who=None)
    assert bad.value.status_code == 400

    g.update_job(jid, lambda j: j["artifact"].pop("thumb"))
    with pytest.raises(HTTPException) as none:
        main.gen_job_content(jid=jid, variant="thumbnail", who=None)
    assert none.value.status_code == 404


def test_the_gen_allowlists_serve_every_name_the_backend_writes():
    """The nginx allowlist and the dev static route's regex must answer every
    file the backend stores — thumbs included, however the suffixes stack (a
    mask's own thumb is job-N-mask-thumb.webp: two suffixes on the job id).
    The demo mock serves its whole map with no allowlist, so nothing else
    catches a shape one of the two refuses."""
    stored = [
        "job-1.png", "job-1.jpg", "job-1.webp", "job-1.mp4", "job-1.webm",
        "job-1-thumb.webp", "job-1-in0.png", "job-1-in12.webp", "job-1-in0-thumb.webp",
        "job-1-mask.png", "job-1-mask.webp", "job-1-mask-thumb.webp",
    ]
    not_ours = [
        "job-1..png", "job-1-thumb-thumb.webp", "job-1-in-thumb.webp", "job-1-mask-in0.png",
        "job-x.png", "panel-x.png", "job-1.IN0.PNG", "job-1.zip",
    ]
    conf = (Path(__file__).resolve().parents[1] / "compose/panel-frontend/nginx.conf").read_text()
    m = re.search(r'\$uri !~ "\^/gen/([^"]+)"', conf)
    assert m, "the /gen/ location's allowlist moved — follow it here too"
    nginx_re = re.compile("^/gen/" + m.group(1))
    for name in stored:
        assert main._GEN_ARTIFACT_NAME_RE.match(name), name
        assert nginx_re.match(f"/gen/{name}"), name
    for name in not_ours:
        assert not main._GEN_ARTIFACT_NAME_RE.match(name), name
        assert not nginx_re.match(f"/gen/{name}"), name


def test_enhance_call_splits_the_json_reply(monkeypatch):
    sent = _stub_post(monkeypatch, {"choices": [{"message": {"content": '{"positive": "a fox", "negative": "blurry"}'}}]})
    got = asyncio.run(
        main._gen_enhance_call("http://w:8000", "Writer", "a fox", "answer in JSON", want_json=True)
    )
    assert got == ("a fox", "blurry")
    assert sent["body"]["messages"][0]["content"] == "answer in JSON"
    plain = asyncio.run(main._gen_enhance_call("http://w:8000", "Writer", "a fox", "rewrite"))
    assert plain == ('{"positive": "a fox", "negative": "blurry"}', None)  # no flag: the reply IS the prompt
    _stub_post(monkeypatch, {"choices": [{"message": {"content": "a red fox, in prose"}}]})
    with pytest.raises(main._GenError, match="not the"):
        asyncio.run(main._gen_enhance_call("http://w:8000", "Writer", "a fox", "x", want_json=True))


def test_enhance_call_sends_a_clips_own_video_part(monkeypatch, tmp_path):
    """A v2v job's enhance request carries the clip too: its pictures as image
    parts, the clip as a video_url part (radiance decodes and samples it), the
    prompt last. A job that reads no media keeps the plain string."""
    art = tmp_path / "gen"
    art.mkdir()
    (art / "job-1-in0.png").write_bytes(b"png-bytes")
    (art / "job-1-in1.mp4").write_bytes(b"mp4-bytes")
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", art)
    job = {
        "cond": {
            "mode": "v2v",
            "parts": [
                {"part": "ref_image_1", "url": "/gen/job-1-in0.png", "mime": "image/png"},
                {"part": "ref_video_1", "url": "/gen/job-1-in1.mp4", "mime": "video/mp4"},
            ],
        }
    }
    assert main._gen_clips(job)[0]["part"] == "ref_video_1"
    assert main._gen_clips_urls(job) == ["data:video/mp4;base64,bXA0LWJ5dGVz"]
    sent = _stub_post(monkeypatch, {"choices": [{"message": {"content": "the same shot, in rain"}}]})
    asyncio.run(
        main._gen_enhance_call(
            "http://w:8000", "Uncensored", "[5s video] a fox", "rewrite",
            main._gen_pics_urls(job), main._gen_clips_urls(job),
        )
    )
    user = sent["body"]["messages"][1]["content"]
    assert [p["type"] for p in user] == ["image_url", "video_url", "text"]
    assert user[1]["video_url"]["url"] == "data:video/mp4;base64,bXA0LWJ5dGVz"
    assert user[-1]["text"] == "[5s video] a fox"
    bare = _stub_post(monkeypatch, {"choices": [{"message": {"content": "a fox"}}]})
    asyncio.run(main._gen_enhance_call("http://w:8000", "Writer", "a fox", "rewrite"))
    assert bare["body"]["messages"][1]["content"] == "a fox"  # no media: no parts at all


# ── the gen polls' conditional reply ────────────────────────────────────────


def test_conditional_304s_on_an_equivalent_tag():
    """Weak comparison: the W/ marker is not part of the tag's identity, so a
    weak candidate for the body we issued is equivalent — and a list of
    candidates works the same: any one of them may match. `*` matches too:
    the precondition is "no current representation", and there always is one.
    Nor may a tag for a different body 304 — that reply would be wrong, not
    merely unhelpful."""
    payload = {"jobs": [], "next": None}
    first = main._gen_conditional(None, payload)
    etag = first.headers["etag"]
    assert etag.startswith('"') and not etag.startswith('W/'), "the tag must be strong"
    # every poll revalidates: no-cache on the reply, or a proxy serves stale
    assert first.headers["cache-control"] == "no-cache"

    for cand in (etag, f"W/{etag}", f'"other", {etag}', "*", 'W/"other", *'):
        hit = main._gen_conditional(cand, payload)
        assert hit.status_code == 304 and hit.body == b"", cand

    for cand in ('"' + "0" * 64 + '"', etag.strip('"'), "", None):
        assert main._gen_conditional(cand, payload).status_code == 200, cand


def test_a_progress_tick_leaves_the_page_tag_alone(tmp_path, monkeypatch):
    """The page's body IS its etag, so a card field that moves WITHIN a state
    re-sends the whole page on every tick of a long render — which is why
    progress is hidden (gen_jobs.JOB_CARD_HIDDEN) and the bar reads the
    overview's live set. A percentage alone must leave the tag alone; a real
    transition must move it (an etag that never moves would be a bug too).
    The record keeps progress — it is dropped from the WIRE, not from the
    store."""
    monkeypatch.setattr(g, "JOBS_PATH", tmp_path / "gen-jobs.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    jid = g.create_job("Vid", "video", "a fox runs", False, {}, "u")["id"]
    g.update_job(jid, lambda j: j.update(state="running", progress=10.0))

    page = main.gen_jobs_list(limit=50, cursor=0, q="", filter="all", who="admin", if_none_match=None)
    assert "progress" not in json.loads(page.body)["jobs"][0]  # the card drops it
    etag = page.headers["etag"]

    for pct in (25.0, 60.0, 60.0):  # the render's ticks — including a repeat
        g.update_job(jid, lambda j, p=pct: j.update(progress=p))
        assert main.gen_jobs_list(limit=50, who="admin", if_none_match=etag).status_code == 304
    assert g.get_job(jid)["progress"] == 60.0

    g.update_job(jid, lambda j: j.update(state="completed", finished_at=1.0))
    moved = main.gen_jobs_list(limit=50, who="admin", if_none_match=etag)
    assert moved.status_code == 200 and moved.headers["etag"] != etag


def test_the_machine_row_keeps_progress(tmp_path, monkeypatch):
    """The wire budget is the page's problem (gen_jobs' note); the machine
    door rarely polls and gets the simpler record — its row keeps progress."""
    monkeypatch.setattr(g, "JOBS_PATH", tmp_path / "gen-jobs.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    jid = g.create_job("Vid", "video", "a fox runs", False, {}, "machine")["id"]
    g.update_job(jid, lambda j: j.update(state="running", progress=40.0))
    page = json.loads(main.gen_jobs_list(limit=50, who="machine", if_none_match=None).body)
    assert page["jobs"][0]["progress"] == 40.0


# ── the negative on the read side: the card, the search, the manifest ────────


def test_card_clips_the_negative_like_the_prompt():
    job = {
        "id": "job-000001", "model": "M", "kind": "image", "prompt": "a fox",
        "negative_prompt": "x" * 500, "enhance": False, "enhance_variant": None,
        "user": "u", "state": "queued", "slot": None, "progress": None, "error": None,
        "artifact": None, "edit": None, "created_at": 0.0, "started_at": None,
        "finished_at": None, "params": {}, "radiance_video_id": None,
        "enhanced_prompt": "ep", "enhanced_negative": "en",
    }
    card = main._gen_card(job)
    assert card["negative_prompt"] == "x" * (main.GEN_CARD_TEXT_CHARS - 1) + "…"
    assert "enhanced_negative" not in card  # the rewrite is the modal's, as before


def test_search_matches_the_negatives(tmp_path, monkeypatch):
    p = tmp_path / "gen-jobs.json"
    monkeypatch.setattr(g, "JOBS_PATH", p)
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    typed = g.create_job("M", "image", "a fox", False, {}, "u", None, "blurry, watermark")["id"]
    split = g.create_job("M", "image", "a fox, again", False, {}, "u")["id"]
    # the split rides the FULL record only — the card never carries it
    g.update_job(split, lambda j: j.update(state="completed", enhanced_negative="watermark, captions"))
    plain = g.create_job("M", "image", "a fox, no negative", False, {}, "u")["id"]

    def ids(q: str) -> list[str]:
        page = json.loads(main.gen_jobs_list(limit=50, cursor=0, q=q, filter="all", who="admin", if_none_match=None).body)
        return [j["id"] for j in page["jobs"]]

    # QUOTES are the whole-record substring — a bare word is a tag now
    assert set(ids('"WATERMARK"')) == {typed, split}  # either negative, any case
    assert ids('"blurry"') == [typed]  # the typed one
    assert ids('"captions"') == [split]  # the split one
    assert ids('"no negative"') == [plain]  # the prompt still counts
    assert ids('"nothing matches this"') == []


def test_since_windows_the_history_by_queue_time(tmp_path, monkeypatch):
    """`since` is the recency filter the apps page by: an epoch-seconds lower
    bound on created_at (the unit the card is already in), composing with
    filter/q/cursor rather than replacing them. It bounds the QUEUE's line, so
    a job still rendering counts by when it was queued, not when it finished."""
    monkeypatch.setattr(g, "JOBS_PATH", tmp_path / "gen-jobs.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    old = g.create_job("M", "image", "last month", False, {}, "u")["id"]
    g.update_job(old, lambda j: j.update(state="completed", created_at=1000.0, finished_at=1000.0))
    mid = g.create_job("M", "image", "last week", False, {}, "u")["id"]
    g.update_job(mid, lambda j: j.update(state="completed", created_at=5000.0, finished_at=9000.0))
    fresh = g.create_job("Vid", "video", "just now", False, {}, "u")["id"]
    g.update_job(fresh, lambda j: j.update(state="running", created_at=9000.0))

    def ids(**kw) -> list[str]:
        page = json.loads(main.gen_jobs_list(who="admin", if_none_match=None, **kw).body)
        return [j["id"] for j in page["jobs"]]

    assert ids() == [fresh, mid, old]  # omitted = all history, newest first
    assert ids(since=5000.0) == [fresh, mid]  # the bound is inclusive
    assert ids(since=5000.1) == [fresh]  # and exclusive just above it
    assert ids(since=0.0) == [fresh, mid, old]
    # a window composes with the tabs and the search, and walks the cursor
    assert ids(since=5000.0, filter="video") == [fresh]
    assert ids(since=5000.0, q='"just"') == [fresh]
    page = json.loads(main.gen_jobs_list(limit=1, since=5000.0, who="admin", if_none_match=None).body)
    assert [j["id"] for j in page["jobs"]] == [fresh] and page["next"] == int(fresh.rsplit("-", 1)[1])
    older = json.loads(
        main.gen_jobs_list(limit=1, cursor=page["next"], since=5000.0, who="admin", if_none_match=None).body
    )
    assert [j["id"] for j in older["jobs"]] == [mid] and older["next"] is None


def test_since_skips_a_record_with_no_readable_created_at(tmp_path, monkeypatch):
    """A hand-edited store can hold a created_at that isn't a number (a string,
    null) — the recency line can't place it, so a window drops it (the same
    treatment a seq-less id gets) instead of guessing it in or out."""
    monkeypatch.setattr(g, "JOBS_PATH", tmp_path / "gen-jobs.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    real = g.create_job("M", "image", "a fox", False, {}, "u")["id"]
    g.update_job(real, lambda j: j.update(created_at=9000.0))
    junk = g.create_job("M", "image", "a fox, no clock", False, {}, "u")["id"]

    def listed(**kw) -> list[str]:
        page = json.loads(main.gen_jobs_list(who="admin", if_none_match=None, **kw).body)
        return [j["id"] for j in page["jobs"]]

    for bad in (None, "9000", True):
        g.update_job(junk, lambda j, b=bad: j.update(created_at=b))
        assert listed(since=0.0) == [real]  # the window can't place it
        assert listed() == [junk, real]  # but the unbounded page still shows it


def test_archive_manifest_carries_the_negatives(tmp_path, monkeypatch):
    p = tmp_path / "gen-jobs.json"
    monkeypatch.setattr(g, "JOBS_PATH", p)
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    art = tmp_path / "art"
    art.mkdir()
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", art)

    def done(jid: str, **fields) -> None:
        g.update_job(jid, lambda j: j.update(state="completed", **fields))
        (art / f"{jid}.png").write_bytes(b"png")

    typed = g.create_job("M", "image", "a fox", False, {}, "u", None, "blurry, text")["id"]
    done(typed, enhanced_prompt="a better fox", enhanced_negative="watermark",
         artifact={"url": f"/gen/{typed}.png", "mime": "image/png", "size": 4})
    bare = g.create_job("M", "image", "a fox, bare", False, {}, "u")["id"]
    done(bare, artifact={"url": f"/gen/{bare}.png", "mime": "image/png", "size": 4})

    resp = main.gen_jobs_archive(main.GenBatchBody(ids=[typed, bare]), "admin")
    with zipfile.ZipFile(resp.path) as zf:
        manifest = zf.read("prompts.txt").decode()
    typed_block = manifest.split(f"[{typed}]")[1].split("[")[0]
    bare_block = manifest.split(f"[{bare}]")[1].split("[")[0]
    assert "  prompt:   a fox\n" in typed_block
    assert "  negative: blurry, text\n" in typed_block
    assert "  enhanced: a better fox\n" in typed_block
    assert "  enhanced negative: watermark\n" in typed_block
    assert "negative" not in bare_block  # no field, no line


# ── the gallery: the pin and the tags ────────────────────────────────────────


@pytest.fixture
def gen_store(tmp_path, monkeypatch):
    """A gen store on tmp, so the endpoints run against real state files."""
    monkeypatch.setattr(g, "JOBS_PATH", tmp_path / "gen-jobs.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")


def test_the_saved_tab_and_the_search_window_the_page(gen_store):
    """"saved" is a cut over the whole history (whatever the state), and it
    composes with the search like every other param."""
    keep = g.create_job("M", "image", "a fox", False, {}, "u", None, None, True, ["fox", "snow"])["id"]
    other = g.create_job("M", "image", "a fox, tagged", False, {}, "u", None, None, False, ["city"])["id"]
    g.update_job(keep, lambda j: j.update(state="completed", artifact={"size": 1024}))
    g.update_job(other, lambda j: j.update(state="completed"))

    def ids(**kw) -> list[str]:
        page = json.loads(main.gen_jobs_list(who="admin", if_none_match=None, **kw).body)
        return [j["id"] for j in page["jobs"]]

    assert ids(filter="saved") == [keep]
    assert ids(filter="all") == [other, keep]
    assert ids(q="snow") == [keep]
    assert ids(q="city") == [other]
    assert ids(q="SNOW") == [keep]  # case aside
    assert ids(q='"tagged"') == [other]  # the prompt says it
    assert ids(filter="saved", q="fox") == [keep]
    # the card carries both, so the ★ and the chips render from the page
    card = json.loads(main.gen_jobs_list(who="admin", if_none_match=None).body)["jobs"][0]
    assert {"saved", "tags"} <= set(card)


def test_the_search_box_is_a_boolean_expression(gen_store):
    """One param, one grammar: a bare word is a tag, quotes reach the text, a
    qualifier scopes a term to a field, terms AND, `|` ORs, `-` negates."""
    fox = g.create_job("M", "image", "a red fox", False, {}, "u", None, None, False, ["fox", "snow"])["id"]
    city = g.create_job("Vid", "video", "a city at night", False, {}, "u", None, None, False, ["city"])[
        "id"
    ]
    g.update_job(city, lambda j: j.update(state="completed"))
    g.update_job(fox, lambda j: j.update(state="completed"))

    def ids(**kw) -> list[str]:
        page = json.loads(main.gen_jobs_list(who="admin", if_none_match=None, **kw).body)
        return sorted(j["id"] for j in page["jobs"])

    assert ids(q="fox") == [fox]  # a bare word is a TAG
    assert ids(q="snow") == [fox]
    assert ids(q="night") == []  # not a tag here — it is in a prompt
    assert ids(q='"night"') == [city]  # quoted: the text
    assert ids(q="fox snow") == [fox]  # a term beside a term ANDs
    assert ids(q="fox city") == []
    assert ids(q="fox | city") == sorted([fox, city])
    assert ids(q="-city") == [fox]
    assert ids(q="model:Vid") == [city]
    assert ids(q="state:completed") == sorted([fox, city])
    # NOT binds to the TERM beside it, and the fox job is the one tagged snow —
    # so the exclusion lands on `city` and the tagged-snow fox still answers
    assert ids(q="fox | city -snow") == sorted([fox, city])
    # the exclusion over the WHOLE expression is the paren form, and it drops the fox
    assert ids(q="(fox | city) -snow") == [city]
    assert ids(q='"red fox"') == [fox]
    assert ids(q='"nothing matches this"') == []
    # and the search composes with the tabs and the window like any other param
    assert ids(q="fox", filter="video") == []
    assert ids(q="city", filter="image") == []


@pytest.mark.parametrize(
    "q",
    [
        "fox |",  # an operator with nothing after it
        "(fox",  # an unclosed group
        "fox)",  # a group that was never opened
        "bogus:fox",  # a qualifier that isn't one
        '"unterminated phrase',
    ],
)
def test_a_malformed_search_is_a_400_naming_where(gen_store, q):
    with pytest.raises(HTTPException) as e:
        main.gen_jobs_list(who="admin", if_none_match=None, q=q)
    assert e.value.status_code == 400
    assert "q:" in str(e.value.detail)


def test_the_batch_save_is_per_id_and_the_pin_sticks(gen_store):
    a = g.create_job("M", "image", "a", False, {}, "u")["id"]
    b = g.create_job("M", "image", "b", False, {}, "machine")["id"]
    out = main.gen_jobs_save(main.GenSaveBody(ids=[a, b, "job-999999", a], saved=True), "admin")
    by_id = {r["id"]: r for r in out["results"]}
    assert by_id[a] == {"id": a, "ok": True, "saved": True}  # a repeated id acts once
    assert by_id["job-999999"] == {"id": "job-999999", "ok": False, "error": "no such job"}
    assert g.get_job(a)["saved"] is True
    assert by_id[b]["ok"] and g.get_job(b)["saved"] is True  # the operator pins the agent's job too
    # unpin: the record stays history, the files go back to the GC's reach
    assert main.gen_jobs_save(main.GenSaveBody(ids=[a], saved=False), "admin")["results"][0]["saved"] is False
    assert g.get_job(a)["saved"] is False


def test_the_machine_namespace_cannot_pin_anothers_job(gen_store):
    """The pin is curation, so the machine door has no route to it at all — and
    through the shared helper an id outside the caller's namespace answers the
    same 404 as an unknown one (no existence leak, as everywhere here)."""
    assert not any(
        getattr(r, "path", "") in ("/api/gen/jobs/save", "/api/gen/jobs/tags")
        for r in main.machine_gen.routes
    )
    foreign = g.create_job("M", "image", "a", False, {}, "u")["id"]
    with pytest.raises(HTTPException) as e:
        main._gen_set_saved(foreign, "machine", True)
    assert e.value.status_code == 404


def test_the_batch_tag_edit_answers_with_the_whole_list(gen_store):
    a = g.create_job("M", "image", "a", False, {}, "u", None, None, False, ["fox"])["id"]
    b = g.create_job("M", "image", "b", False, {}, "u")["id"]
    out = main.gen_jobs_tags(main.GenTagsBody(ids=[a, b, "job-999999"], add=["Golden Hour"], remove=["fox"]), "admin")
    by_id = {r["id"]: r for r in out["results"]}
    assert by_id[a]["tags"] == ["golden-hour"]  # normalized, fox dropped
    assert by_id[b]["tags"] == ["golden-hour"]
    assert by_id["job-999999"]["ok"] is False  # one bad id never aborts the rest
    assert g.tag_list(g.get_job(a)) == ["golden-hour"]


def test_nothing_caps_a_jobs_tags(gen_store):
    """Curation is the bound: a record already carrying many still takes more,
    and the batch answers the whole list back."""
    a = g.create_job("M", "image", "a", False, {}, "u", None, None, False, [f"t{i}" for i in range(20)])["id"]
    out = main.gen_jobs_tags(main.GenTagsBody(ids=[a], add=["one-more"]), "admin")
    assert out["results"][0]["tags"] == [f"t{i}" for i in range(20)] + ["one-more"]


def test_tag_refusals_are_the_requests_not_the_jobs(gen_store):
    a = g.create_job("M", "image", "a", False, {}, "u")["id"]
    for body in (
        main.GenTagsBody(ids=[]),  # nothing selected
        main.GenTagsBody(ids=[a]),  # neither add nor remove
        main.GenTagsBody(ids=[a], add=["bad tag!"]),  # a name the shape refuses
    ):
        with pytest.raises(HTTPException) as e:
            main.gen_jobs_tags(body, "admin")
        assert e.value.status_code == 400


def test_the_create_body_carries_the_pin_and_the_tags():
    """The composer's checkbox and the queue-time tags ride the create request
    (both doors share the body): Pydantic drops an undeclared key, so a field
    the model never names would vanish before the door could validate it."""
    body = main.GenJobBody.model_validate({"model": "M", "prompt": "a fox", "saved": True, "tags": [" Golden Hour ", "snow"]})
    assert body.saved is True
    assert gen_store_tags(body) == ["golden-hour", "snow"]  # the door's own coercion
    assert main.GenJobBody.model_validate({"model": "M", "prompt": "a fox"}).saved is False


def gen_store_tags(body) -> list[str]:
    tags, err = g.coerce_tags(body.tags)
    assert not err
    return tags


def test_the_overview_counts_the_pins_and_lists_the_vocabulary(gen_store):
    """counts feeds the tab, the vocabulary feeds the tag input's suggestions —
    both derived from the store (nothing to keep by hand), both scoped to the
    caller's namespace like every other count."""
    a = g.create_job("M", "image", "a", False, {}, "u", None, None, True, ["fox", "snow"])["id"]
    b = g.create_job("M", "image", "b", False, {}, "machine", None, None, True, ["fox"])["id"]
    g.create_job("M", "image", "c", False, {}, "u", None, None, False, ["city"])["id"]
    g.update_job(a, lambda j: j.update(state="completed", artifact={"size": 3000}))
    g.update_job(b, lambda j: j.update(state="completed", artifact={"size": 1000}))

    w = {
        "store": {"order": list(reversed(g.load_jobs()["order"]))},
        "jobs": g.load_jobs()["jobs"],
        "slots": {},
        "instances": {},
        "status": {},
        "enhance_target": {},
        "autotag_target": {},
    }
    settings = {"purposes": {}, "enhance": {"enabled": False}, "autotag": {"enabled": False},
                "negative": {}, "gc_days": 14}
    admin = main._gen_overview_payload(w, settings, "admin")
    assert admin["counts"]["saved"] == 2
    assert admin["counts"]["saved_bytes"] == 4000
    assert admin["counts"]["all"] == 3
    assert admin["tags"] == {"fox": 2, "city": 1, "snow": 1}  # most-used first, then alphabetical
    # the machine's payload as its route answers it — the allowlist is what
    # keeps the vocabulary (the operator's curation) off that door
    machine = {k: v for k, v in main._gen_overview_payload(w, settings, "machine").items() if k in main.MACHINE_OVERVIEW_KEYS}
    assert machine["counts"]["saved"] == 1 and machine["counts"]["saved_bytes"] == 1000
    assert "tags" not in machine


# ── auto-tagging (the post-pass) ─────────────────────────────────────────────


def test_the_tag_gate_yields_to_anything_on_the_target():
    """The gate is a pure predicate over one /health body and one /metrics
    scrape: a target that is loading or has work queued is BUSY, a COLD one is
    not (the first request cold-loads it — a cost, not a conflict)."""
    metrics = 'vllm:num_requests_running{model_name="Uncensored"} 0\nvllm:num_requests_waiting{model_name="Uncensored"} 0\n'
    cold = {"status": "ok", "models": {"Uncensored": "cold", "Writer": "resident"}}
    assert main._gen_tag_gate(cold, metrics, "Uncensored") == (False, "")
    loading = {"status": "loading", "models": {"Uncensored": "loading"}}
    busy, why = main._gen_tag_gate(loading, metrics, "Uncensored")
    assert busy and "loading" in why
    # a sibling entry loading holds the card too (the writer hosts both)
    sibling = {"status": "ok", "models": {"Uncensored": "cold", "Writer": "loading"}}
    busy, why = main._gen_tag_gate(sibling, metrics, "Uncensored")
    assert busy and "another model" in why
    # a chat request pinned to the instance counts too (radiance's own counter)
    running = metrics.replace("} 0\n", '} 1\n', 1)
    busy, why = main._gen_tag_gate(cold, running, "Uncensored")
    assert busy and "1 running" in why
    waiting = {"status": "ok", "models": {"Uncensored": "resident"}}
    busy, _ = main._gen_tag_gate(waiting, 'vllm:num_requests_waiting 2\n', "Uncensored")
    assert busy
    # an unreadable health body never gates on it — the metrics are the count
    assert main._gen_tag_gate(None, "", "Uncensored") == (False, "")
    assert main._gen_tag_gate("junk", 'vllm:num_requests_running 0\n', "Uncensored") == (False, "")


def test_the_tag_picture_is_the_thumb_when_there_is_one(tmp_path, monkeypatch):
    """The thumb first (640 px webp — a fraction of the artifact and plenty to
    select names from), the full file when there is none, and (b"", "") when the
    age GC took both."""
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", tmp_path)
    (tmp_path / "job-1.png").write_bytes(b"big-picture")
    (tmp_path / "job-1-thumb.webp").write_bytes(b"small")
    job = {"artifact": {"url": "/gen/job-1.png", "mime": "image/png", "thumb": "/gen/job-1-thumb.webp"}}
    assert main._gen_tag_picture(job) == (b"small", "image/webp")
    assert main._gen_tag_picture({"artifact": {"url": "/gen/job-1.png", "mime": "image/png"}}) == (
        b"big-picture",
        "image/png",
    )
    assert main._gen_tag_picture({"artifact": {"url": "/gen/job-9.png"}}) == (b"", "")
    assert main._gen_tag_picture({}) == (b"", "")


@pytest.fixture
def create_world(tmp_path, monkeypatch):
    """A gen store on tmp + the world gen_job_create reads, so the create door's
    autotag rules run for real (the target resolved by its own builder)."""
    monkeypatch.setattr(g, "JOBS_PATH", tmp_path / "gen-jobs.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    monkeypatch.setattr(g, "load_caps", lambda: {"models": {}})
    monkeypatch.setattr(g, "SETTINGS_PATH", tmp_path / "gen-settings.json")
    slots = {
        "s1": {
            "name": "s1", "display": "S1", "cards": 1, "running": True, "ip": "172.17.0.9",
            "models": {"M": "image", "V": "video"}, "paths": {}, "mlens": {"M": 8000, "V": 8000},
            "max_px": {"M": 4194304, "V": 4194304},
        }
    }
    target = main._gen_autotag_target(
        {"autotag": {"instance": "gpu-writer", "model": "Uncensored"}},
        {"gpu-writer": {"llms": ["Writer", "Uncensored"], "running": False, "ip": ""}},
    )
    monkeypatch.setattr(
        main, "_gen_world",
        lambda: {"slots": slots, "instances": {}, "enhance_target": target, "autotag_target": target},
    )
    return slots


def _settings(**autotag):
    """A stored document with the auto-tag block set (enhance off — the create
    door's enhance rules are not this test's subject)."""
    return {
        "purposes": {},
        "enhance": {"enabled": False, "prompts": {}, "instance": "gpu-writer", "model": "Writer"},
        "autotag": {"enabled": False, "instance": "gpu-writer", "model": "Uncensored", **autotag},
        "negative": {},
        "gc_days": 14,
    }


def test_create_stamps_the_pass_the_settings_default_asks_for(create_world):
    """Absent → the settings' default; an explicit false is a record that is
    never marked (null), so nothing backfills into it later."""
    g.save_settings(_settings())
    job = main.gen_job_create(main.GenJobBody(model="M", prompt="a fox"), "admin")
    assert job["autotag"] is None
    g.save_settings(_settings(enabled=True))
    assert main.gen_job_create(main.GenJobBody(model="M", prompt="a fox"), "admin")["autotag"]["state"] == (
        g.AUTOTAG_PENDING
    )
    assert main.gen_job_create(main.GenJobBody(model="M", prompt="a fox", autotag=False), "admin")[
        "autotag"
    ] is None  # refused is not stamped
    g.save_settings(_settings())
    assert main.gen_job_create(main.GenJobBody(model="M", prompt="a fox", autotag=True), "admin")[
        "autotag"
    ]["state"] == g.AUTOTAG_PENDING  # with a good target the explicit ask is honored


def test_create_refuses_only_an_EXPLICIT_autotag(create_world, monkeypatch):
    """The two refusals are the explicit ask's, exactly like the enhance
    target's: a video has no picture to read tags from, and a misconfigured
    target would fail the pass. The settings' default just skips."""
    ok = {"ok": True, "instance": "gpu-writer", "model": "Uncensored", "running": False, "ip": "", "reason": ""}
    bad = {**ok, "ok": False, "reason": "gpu-writer hosts no llm model 'Uncensored' (Gen settings)"}
    monkeypatch.setattr(main, "_gen_world", lambda: {
        "slots": create_world, "instances": {}, "enhance_target": ok, "autotag_target": bad,
    })
    g.save_settings(_settings())
    with pytest.raises(HTTPException) as video:
        main.gen_job_create(main.GenJobBody(model="V", prompt="a fox", autotag=True), "admin")
    assert video.value.status_code == 400 and "video model" in video.value.detail
    with pytest.raises(HTTPException) as target:
        main.gen_job_create(main.GenJobBody(model="M", prompt="a fox", autotag=True), "admin")
    assert target.value.status_code == 400 and "hosts no llm model" in target.value.detail
    # the default skips instead: the job queues, unmarked
    assert main.gen_job_create(main.GenJobBody(model="M", prompt="a fox"), "admin")["autotag"] is None
    assert main.gen_job_create(main.GenJobBody(model="V", prompt="a fox"), "admin")["autotag"] is None


@pytest.fixture
def sweep_world(tmp_path, monkeypatch):
    """The sweep's world: two image models on seats of DIFFERENT bounds and
    image caps (so a shared-frame resolution has something to choose between),
    a video model (never in a sweep's set) and a tmp store — the fan-out runs
    through the real create door."""
    monkeypatch.setattr(g, "JOBS_PATH", tmp_path / "gen-jobs.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    monkeypatch.setattr(g, "SETTINGS_PATH", tmp_path / "gen-settings.json")
    monkeypatch.setattr(g, "load_caps", lambda: {"models": {}})
    monkeypatch.setattr(main, "GEN_ARTIFACT_DIR", tmp_path / "art")
    slots = {
        "s1": {
            "name": "s1", "display": "S1", "cards": 1, "running": True, "ip": "172.17.0.9",
            "models": {"M": "image", "V": "video"}, "paths": {}, "mlens": {"M": 8000, "V": 8000},
            "max_px": {"M": 4194304, "V": 4194304},
        },
        "s2": {
            "name": "s2", "display": "S2", "cards": 2, "running": True, "ip": "172.17.0.10",
            "models": {"N": "image"}, "paths": {}, "mlens": {"N": 16000}, "max_px": {"N": 2097152},
        },
    }
    target = {"ok": True, "instance": "gpu-writer", "model": "Writer", "running": False, "ip": "", "reason": ""}
    monkeypatch.setattr(
        main, "_gen_world",
        lambda: {"slots": slots, "instances": {}, "enhance_target": target, "autotag_target": target},
    )
    g.save_settings(_settings())
    return slots


def _png_data_url(w: int, h: int) -> str:
    """A data: URL whose header reads (w, h) — the frame resolutions read the
    header only, so the pixels behind it are never decoded."""
    import struct

    head = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", w, h) + b"\0" * 13
    return "data:image/png;base64," + base64.b64encode(head).decode()


def test_sweep_fans_out_over_every_image_model(sweep_world):
    """Empty `models` = every kind=="image" model, `shots` samples each, MODEL
    MAJOR (a model's samples sit together in the queue); the video model is not
    in the set, and every record carries the one fan-out it belongs to."""
    out = main.gen_sweep(main.GenSweepBody(prompt="a fox"), "admin")
    assert (out["models"], out["shots"]) == (["M", "N"], 2)
    assert [r["model"] for r in out["results"]] == ["M", "M", "N", "N"]
    assert all(r["ok"] for r in out["results"])
    blocks = [r["job"]["sweep"] for r in out["results"]]
    assert {b["id"] for b in blocks} == {out["sweep"]}  # one fan-out, one id
    assert [b["idx"] for b in blocks] == [1, 2, 3, 4]
    assert (blocks[0]["models"], blocks[0]["shots"], blocks[0]["n"]) == (["M", "N"], 2, 4)
    # and it is the STORED record that carries it (the card projects from there)
    assert g.get_job(out["results"][0]["job"]["id"])["sweep"]["id"] == out["sweep"]


def test_sweep_takes_the_models_it_is_asked_for(sweep_world):
    """An explicit list is trimmed and de-duplicated, in the asked order; a
    video model and an unknown name are refusals, not skipped rows."""
    out = main.gen_sweep(main.GenSweepBody(prompt="a fox", models=[" N ", "N", "M"], shots=1), "admin")
    assert out["models"] == ["N", "M"] and len(out["results"]) == 2
    for body, want in [
        (main.GenSweepBody(prompt="a fox", models=["V"]), "video model"),
        (main.GenSweepBody(prompt="a fox", models=["Q"]), "unknown model"),
    ]:
        with pytest.raises(HTTPException) as e:
            main.gen_sweep(body, "admin")
        assert e.value.status_code == 400 and want in e.value.detail


def test_sweep_refuses_once_what_every_row_would(sweep_world):
    """The refusals that would be identical on every row — an empty prompt, a
    mode, a clip, a bad tag, a shots of 0, too many pictures, a mask without
    its picture, a bad params.size — answer as one 400 instead of a sweep of
    them. The fan-out itself is UNCAPPED, like the create path it is: `shots`
    is a count, not something to police."""
    for body, want in [
        (main.GenSweepBody(prompt="   "), "prompt is required"),
        (main.GenSweepBody(prompt="a fox", mode="i2v"), "conditions a video"),
        (main.GenSweepBody(prompt="a fox", clips=["data:video/mp4;base64,AAAA"]), "video model"),
        (main.GenSweepBody(prompt="a fox", tags=["x" * 40]), "not a tag name"),
        (main.GenSweepBody(prompt="a fox", shots=0), "shots"),
        (main.GenSweepBody(prompt="a fox", shots=-3), "shots"),
        (main.GenSweepBody(prompt="a fox", images=[_png_data_url(64, 64)] * 11), "at most 10"),
        (main.GenSweepBody(prompt="a fox", mask=_png_data_url(64, 64)), "mask belongs to the first picture"),
        (main.GenSweepBody(prompt="a fox", params={"size": "abc"}), "params.size"),
        (main.GenSweepBody(prompt="a fox", params={"size": "fit"}), "needs a source picture"),
        (
            main.GenSweepBody(
                prompt="a fox", images=[_png_data_url(64, 64)], mask=_png_data_url(64, 64), params={"size": "fit"}
            ),
            "don't mix",
        ),
        (
            main.GenSweepBody(
                prompt="a fox",
                images=["data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\njunk").decode()],
                params={"size": "fit"},
            ),
            "cannot be read from its header",
        ),
    ]:
        with pytest.raises(HTTPException) as e:
            main.gen_sweep(body, "admin")
        assert e.value.status_code == 400 and want in e.value.detail


def test_a_sweep_is_as_big_as_asked(sweep_world):
    """No ceiling on the fan-out: 8 samples of 2 models is 16 ordinary jobs, in
    the plan's order, with the plan's count on every record."""
    out = main.gen_sweep(main.GenSweepBody(prompt="a fox", shots=8), "admin")
    assert len(out["results"]) == 16
    assert [r["job"]["sweep"]["idx"] for r in out["results"]] == list(range(1, 17))
    assert {r["job"]["sweep"]["n"] for r in out["results"]} == {16}
    assert len(g.load_jobs()["order"]) == 16


def test_sweep_answers_a_refused_model_as_a_row(sweep_world, monkeypatch):
    """One awkward model does not cancel the sweep: the model radiance says
    reads no pictures answers as a row while the rest queue — and a sweep that
    queued NOTHING is a 400, not a 201 of empty rows."""
    monkeypatch.setattr(g, "load_caps", lambda: {"models": {"N": {"edits": False, "path": "", "at": 0.0}}})
    pic = _png_data_url(1024, 768)
    out = main.gen_sweep(main.GenSweepBody(prompt="a fox", images=[pic]), "admin")
    assert [(r["model"], r["ok"]) for r in out["results"]] == [("M", True), ("M", True), ("N", False), ("N", False)]
    assert "reads no pictures" in out["results"][2]["error"]
    assert len(g.load_jobs()["order"]) == 2  # the refused rows cost no record
    with pytest.raises(HTTPException) as none:
        main.gen_sweep(main.GenSweepBody(prompt="a fox", models=["N"], images=[pic]), "admin")
    assert none.value.status_code == 400 and "reads no pictures" in none.value.detail


def test_sweep_resolves_the_frame_once_for_all_of_them(sweep_world):
    """A typed size is the comparable case and rides as typed. An absent one is
    resolved ONCE against the seat and the image cap the SELECTED models share
    (the smallest longest pass here, 8000; the smallest max_px, 2 MP) — a
    per-model fit would hand N the roomier frame and answer "which size"."""
    typed = main.gen_sweep(main.GenSweepBody(prompt="a fox", params={"size": "1024x1024"}), "admin")
    assert {r["job"]["params"]["size"] for r in typed["results"]} == {"1024x1024"}
    pic = _png_data_url(4032, 3024)  # past every model's own cap: the fit answers
    fitted = main.gen_sweep(main.GenSweepBody(prompt="a fox", images=[pic]), "admin")
    sizes = {r["job"]["params"]["size"] for r in fitted["results"]}
    assert len(sizes) == 1, sizes
    want = g.fit_size((4032, 3024), 8000, 1, 2097152)
    assert sizes == {f"{want[0]}x{want[1]}"}


def test_sweep_fit_is_the_largest_shared_frame(sweep_world):
    """A typed "fit" prices the frame the way create's does — the LARGEST frame
    the shared longest pass takes at the source's aspect — not the edit
    default's "source when it fits": a small source comes back UP, the same on
    every row."""
    pic = _png_data_url(512, 384)  # fits both seats: the edit default would keep it
    want = g.fit_size((512, 384), 8000, 1, 2097152)  # refs=1: the source rides the pass, as create's fit does
    out = main.gen_sweep(main.GenSweepBody(prompt="a fox", images=[pic], params={"size": "fit"}), "admin")
    assert all(r["ok"] for r in out["results"])
    assert {r["job"]["params"]["size"] for r in out["results"]} == {f"{want[0]}x{want[1]}"}
    assert want[0] > 512  # up, not the source's own size


def test_sweep_fit_refuses_once_against_the_shared_figures(sweep_world):
    """The fit's two refusals — create answers them per model — answer ONCE
    here, against the shared figures: the pictures' reference rows leave the
    shared pass no frame, and no selected model is bounded anywhere."""
    pic = _png_data_url(512, 384)
    with pytest.raises(HTTPException) as e:
        main.gen_sweep(main.GenSweepBody(prompt="a fox", images=[pic, pic], params={"size": "fit"}), "admin")
    assert e.value.status_code == 400 and "leave no frame" in e.value.detail
    for s in sweep_world.values():
        s["mlens"] = {}
    with pytest.raises(HTTPException) as e:
        main.gen_sweep(main.GenSweepBody(prompt="a fox", images=[pic], params={"size": "fit"}), "admin")
    assert e.value.status_code == 400 and "no selected model is bounded" in e.value.detail


def test_a_machine_sweep_lands_in_the_machines_namespace(sweep_world):
    """The same handler over the machine key: its rows are its own jobs
    (job_visible), like any create from that door."""
    out = main.machine_sweep(main.GenSweepBody(prompt="a fox", shots=1), "machine")
    assert {r["job"]["user"] for r in out["results"]} == {"machine"}


def test_a_masked_sweep_never_resizes(sweep_world):
    """A masked edit's frame is its source's own — the canvas is 1:1 — so the
    sweep resolves no shared frame for it: a source no seat takes fails the
    rows exactly as the create door fails it, where a maskless sweep fits the
    same source down."""
    pic = _png_data_url(2048, 1536)  # a 17144-row pass: past both seats
    with pytest.raises(HTTPException) as e:
        main.gen_sweep(main.GenSweepBody(prompt="a fox", images=[pic], mask=pic), "admin")
    assert e.value.status_code == 400
    out = main.gen_sweep(main.GenSweepBody(prompt="a fox", images=[pic]), "admin")
    assert all(r["ok"] for r in out["results"])
    assert {r["job"]["params"]["size"] for r in out["results"]} != {"2048x1536"}


def test_a_row_that_is_not_a_refusal_is_still_a_row(sweep_world, monkeypatch):
    """A fault on one row that is not a refusal (a write that failed) answers
    as a row too: a 500 mid-fan-out would strand its queued rows un-audited."""
    real = main._gen_create

    def boom(body, who=None, sweep=None):
        if body.model == "N":
            raise OSError("disk full")
        return real(body, who, sweep)

    monkeypatch.setattr(main, "_gen_create", boom)
    out = main.gen_sweep(main.GenSweepBody(prompt="a fox", shots=1), "admin")
    assert [(r["model"], r["ok"]) for r in out["results"]] == [("M", True), ("N", False)]
    assert "OSError" in out["results"][1]["error"] and "disk full" in out["results"][1]["error"]


def test_the_batch_mark_is_per_id_and_requeues_the_pass(gen_store):
    """Marking is the only way an old picture is tagged, and it works whatever
    the settings say: pending, the previous failure cleared, per-id answers."""
    a = g.create_job("M", "image", "a", False, {}, "u")["id"]
    b = g.create_job("M", "image", "b", False, {}, "u")["id"]
    v = g.create_job("V", "video", "v", False, {}, "u")["id"]
    f = g.create_job("M", "image", "f", False, {}, "u", autotag=True)["id"]
    g.update_job(f, lambda j: j.update(state="failed"))
    g.update_job(a, lambda j: j.update(
        state="completed",
        autotag={"state": g.AUTOTAG_FAILED, "model": "Uncensored", "at": 1.0, "added": ["fox"], "error": "nope"},
    ))
    got = main.gen_jobs_autotag(main.GenBatchBody(ids=[a, b, v, f, "job-999999"]), "admin")["results"]
    assert [r["ok"] for r in got] == [True, True, False, False, False]
    assert got[0]["autotag"]["state"] == g.AUTOTAG_PENDING
    assert (got[0]["autotag"]["error"], got[0]["autotag"]["at"]) == (None, None)
    assert got[0]["autotag"]["added"] == ["fox"]  # the provenance stands until the pass overwrites it
    assert "video" in got[2]["error"]  # a video has no picture to read
    assert "failed" in got[3]["error"]  # a failed job has no FINISHED picture coming
    assert got[4]["error"] == "no such job"
    # a queued job is marked too — it simply is not due until it completes
    assert g.autotag_due(g.get_job(b)) is False and g.autotag_due(g.get_job(a)) is True
    with pytest.raises(HTTPException) as empty:
        main.gen_jobs_autotag(main.GenBatchBody(ids=[]), "admin")
    assert empty.value.status_code == 400


def test_a_job_that_will_not_complete_loses_its_pending_mark(gen_store):
    """A pending mark on a job that will not complete would read as "tagging
    soon" forever — the fail and cancel paths drop it (null: never marked);
    a completed job's mark stands (the pass is due)."""
    a = g.create_job("M", "image", "a", False, {}, "u", autotag=True)["id"]
    asyncio.run(main._gen_mark(a, state=g.FAILED, error="x", finished_at=time.time()))
    assert g.get_job(a)["autotag"] is None
    b = g.create_job("M", "image", "b", False, {}, "u", autotag=True)["id"]
    assert main._gen_remove(b, "u") == "canceled"
    assert g.get_job(b)["autotag"] is None
    c = g.create_job("M", "image", "c", False, {}, "u", autotag=True)["id"]
    g.update_job(c, lambda j: j.update(state="completed"))
    asyncio.run(main._gen_mark(c, state=g.FAILED, error="x"))  # terminal-sticky: nothing lands
    assert g.get_job(c)["autotag"]["state"] == g.AUTOTAG_PENDING and g.autotag_due(g.get_job(c))


def test_the_boot_reaper_requeues_a_pass_that_was_in_flight(tmp_path, monkeypatch):
    """A tag pass writes no artifact, so a restart re-queues it rather than
    losing it (the argument reconcile_taskless makes for the pre-request
    states)."""
    monkeypatch.setattr(g, "JOBS_PATH", tmp_path / "gen-jobs.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    jid = g.create_job("M", "image", "a fox", False, {}, "u", autotag=True)["id"]
    g.update_job(jid, lambda j: j.update(state="completed"))
    g.update_job(jid, lambda j: j["autotag"].update(state=g.AUTOTAG_RUNNING))
    main._gen_reap_stale()
    assert g.get_job(jid)["autotag"]["state"] == g.AUTOTAG_PENDING


def test_the_runner_claims_a_batch_only_when_the_target_is_quiet(tmp_path, monkeypatch):
    """The cycle's shape: a deferral records NOTHING (a record waits for the
    target, it is never failed by one), and a quiet target claims the batch,
    runs it to the barrier and writes the selection — names the vocabulary does
    not carry dropped, hand-typed tags never evicted."""
    monkeypatch.setattr(g, "JOBS_PATH", tmp_path / "gen-jobs.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    monkeypatch.setattr(main, "_gen_tag_cached", (0.0, {}))
    vocab = g.create_job("M", "image", "a fox in the snow", False, {}, "u", None, None, False, ["fox", "snow"])["id"]
    g.update_job(vocab, lambda j: j.update(state="completed"))
    a = g.create_job("M", "image", "a fox", False, {}, "u", autotag=True)["id"]
    b = g.create_job("M", "image", "a city", False, {}, "u", autotag=True)["id"]
    for jid in (a, b):
        g.update_job(jid, lambda j: j.update(state="completed", tags=["night"] if j["id"] == b else []))

    target = {"instance": "gpu-writer", "model": "Uncensored", "running": True, "ip": "172.18.0.6", "ok": True, "reason": ""}
    worlds: list[int] = []

    def world():
        worlds.append(len(worlds))
        return {"autotag_target": target}

    monkeypatch.setattr(main, "_gen_world", world)
    gates: list[bool] = []
    monkeypatch.setattr(main, "_gen_tag_busy", lambda ip, model: _gate(gates))
    monkeypatch.setattr(main, "_gen_tag_picture", lambda job: (b"webp-bytes", "image/webp"))
    replies: list[str] = []
    monkeypatch.setattr(main, "_gen_tag_call", lambda base, model, vocab, data, mime: _reply(replies))

    async def run() -> bool:
        return await main._gen_tag_once()

    # a busy target: no batch, no world build beyond the resolution, no record touched
    gates.append(True)
    assert asyncio.run(run()) is False
    assert g.get_job(a)["autotag"]["state"] == g.AUTOTAG_PENDING
    # quiet: both claimed, both run, the barrier waited for them
    gates.append(False)
    assert asyncio.run(run()) is True
    for jid, typed in ((a, []), (b, ["night"])):
        job = g.get_job(jid)
        assert job["state"] == g.COMPLETED, "a pass writes curation, not run state"
        assert job["autotag"]["state"] == g.AUTOTAG_DONE
        assert job["autotag"]["added"] == ["fox", "snow"]  # "city" is not in the vocabulary
        assert job["autotag"]["model"] == "Uncensored" and job["autotag"]["at"]
        assert job["tags"] == typed + ["fox", "snow"]
    assert replies  # the batch ran
    # nothing is due any more, so the next cycle reads no world at all
    before = len(worlds)
    assert asyncio.run(run()) is False
    assert len(worlds) == before
    # a target-state deferral holds the world build off for GEN_TAG_TARGET_S
    g.update_job(a, lambda j: j["autotag"].update(state=g.AUTOTAG_PENDING))
    monkeypatch.setattr(main, "_gen_tag_defer_at", time.time() + g.GEN_TAG_TARGET_S)
    before = len(worlds)
    assert asyncio.run(run()) is False
    assert len(worlds) == before
    # the hold expires: the re-marked picture is claimed again
    monkeypatch.setattr(main, "_gen_tag_defer_at", 0.0)
    gates.append(False)
    assert asyncio.run(run()) is True
    assert g.get_job(a)["autotag"]["state"] == g.AUTOTAG_DONE


def test_a_pass_merges_the_whole_selection(tmp_path, monkeypatch):
    """Nothing caps the record, so the selection lands whole: every name the
    tagger picked that the record does not carry yet is added."""
    monkeypatch.setattr(g, "JOBS_PATH", tmp_path / "gen-jobs.json")
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    monkeypatch.setattr(main, "_gen_tag_cached", (0.0, {}))
    names = [f"t{i}" for i in range(1, 9)]  # a vocab of 8
    g.create_job("M", "image", "seed vocab", False, {}, "u", None, None, False, names)
    a = g.create_job("M", "image", "a fox", False, {}, "u", autotag=True)["id"]
    g.update_job(a, lambda j: j.update(state="completed", tags=["keep1", "keep2"]))

    target = {"instance": "gpu-writer", "model": "Uncensored", "running": True, "ip": "172.18.0.6", "ok": True, "reason": ""}
    monkeypatch.setattr(main, "_gen_world", lambda: {"autotag_target": target})

    async def quiet(ip: str, model: str) -> tuple[bool, str]:
        return False, ""

    async def reply(base: str, model: str, vocab: list[str], data: bytes, mime: str) -> str:
        return json.dumps(names)  # all 8 vocabulary names

    monkeypatch.setattr(main, "_gen_tag_busy", quiet)
    monkeypatch.setattr(main, "_gen_tag_picture", lambda job: (b"webp", "image/webp"))
    monkeypatch.setattr(main, "_gen_tag_call", reply)
    assert asyncio.run(main._gen_tag_once()) is True

    job = g.get_job(a)
    assert job["autotag"]["state"] == g.AUTOTAG_DONE
    assert job["tags"] == ["keep1", "keep2"] + names
    assert job["autotag"]["added"] == names


async def _gate(gates: list[bool]) -> tuple[bool, str]:
    return (gates.pop(0), "")


async def _reply(replies: list[str]) -> str:
    replies.append("ok")
    return '["fox", "snow", "not-in-the-vocabulary"]'
