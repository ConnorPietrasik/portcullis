"""gen_jobs' pure logic: header parsing, row costs, routing, admission, fit,
slot status, queue waits, config parsing, state-file coercion, job-store
trim, model resolution, settings validation.

Table-driven; no server, no real state files — the load_* readers are
pointed at tmp files, and the entry points that reach the capability cache
(resolve_model, validate_settings) run with load_caps pinned. A regression
in any case is a mis-routed, mis-priced or mis-gated job.
"""

import io
import json
import math
import os
import struct

import pytest

import gen_jobs as g

# ── header builders (exactly the bytes image_size reads) ──────────────────


def png(w: int, h: int) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", w, h)


def webp(chunk: bytes, payload: bytes) -> bytes:
    return b"RIFF\x00\x00\x00\x00WEBP" + chunk + b"\x00" * 4 + payload


def jpeg(*segments: bytes) -> bytes:
    return b"\xff\xd8" + b"".join(segments)


def sof0(h: int, w: int) -> bytes:
    return b"\xff\xc0" + struct.pack(">H", 17) + b"\x08" + struct.pack(">HH", h, w)


APP0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00" + b"\x00" * 9


@pytest.mark.parametrize(
    ("data", "want"),
    [
        (png(1920, 1080), (1920, 1080)),
        (png(0, 1080), None),
        (png(1080, 0), None),
        (webp(b"VP8 ", b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", 1920, 1080)), (1920, 1080)),
        (webp(b"VP8 ", b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", 0, 1080)), None),
        (webp(b"VP8L", b"\x2f" + struct.pack("<I", (100 - 1) | ((50 - 1) << 14)) + b"\x00" * 9), (100, 50)),
        # VP8X: 1 flag byte + 3 reserved, then 24-bit (w-1) / (h-1)
        (webp(b"VP8X", b"\x00" + b"\x00" * 3 + struct.pack("<I", 2500 - 1)[:3] + struct.pack("<I", 1800 - 1)[:3]), (2500, 1800)),
        # EXIF flag
        (webp(b"VP8X", b"\x08" + b"\x00" * 3 + struct.pack("<I", 2500 - 1)[:3] + struct.pack("<I", 1800 - 1)[:3]), (2500, 1800)),
        (webp(b"ALPH", b"\x00" * 12), None),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", None),  # shorter than a chunk's dimension bytes
        (jpeg(sof0(720, 960)), (960, 720)),
        (jpeg(APP0, sof0(1080, 1920)), (1920, 1080)),  # the marker walk passes APP0
        (jpeg(b"\xff\xc2" + struct.pack(">H", 17) + b"\x08" + struct.pack(">HH", 300, 600)), (600, 300)),  # SOF2
        (jpeg(APP0, b"\xff\xd0", sof0(720, 960)), (960, 720)),  # an RST carries no length field
        (b"\xff\xd8\xff\xc0" + struct.pack(">H", 100) + b"\x08", None),  # SOF0 cut off
        (b"\xff\xd8\xff\xd9", None),  # EOI
        (b"\xff\xd8\xff\xed" + struct.pack(">H", 1) + b"\x00\x00", None),  # a segment length under 2
        (b"\x89PNG\r\n\x1a\n", None),  # truncated PNG
        (b"", None),
        (b"not an image", None),
    ],
)
def test_image_size(data, want):
    assert g.image_size(data) == want


@pytest.mark.parametrize(
    ("data", "want"),
    [
        (png(1, 1), (".png", "image/png")),
        (jpeg(sof0(1, 1)), (".jpg", "image/jpeg")),
        (webp(b"VP8X", b"\x00" * 7), (".webp", "image/webp")),
        (b"\x1a\x45\xdf\xa3" + b"\x00" * 8, (".webm", "video/webm")),
        (b"\x00\x00\x00\x18ftypisom" + b"\x00" * 8, (".mp4", "video/mp4")),
        (b"????", (".png", "image/png")),  # the fallback is krea-2's PNG
    ],
)
def test_sniff(data, want):
    assert g.sniff(data) == want


# ── row costs ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("size", "want"),
    [
        ("1024x1024", 4096),
        ("2048x1152", 128 * 72),
        ("1000x999", 62 * 62),  # floored per side, never rounded up
        (" 512 * 512 ", 1024),
        ("1024X1024", 4096),
        ("0x1024", None),
        ("1024x0", None),
        ("1024", None),
        ("1024x", None),
        ("nope", None),
        (1024, None),  # not a str
        (None, None),
    ],
)
def test_size_rows(size, want):
    assert g.size_rows(size) == want


def test_pass_rows():
    assert g.pass_rows("video", {"size": "1024x1024"}) is None  # a video's bound is its own
    assert g.pass_rows("image", {}) is None  # no size — radiance answers
    assert g.pass_rows("image", {"size": "1024x1024"}) == 4096 + g.PROMPT_ROWS
    assert g.pass_rows("image", {"size": "1024x1024"}, refs=2) == 4096 + 2 * g.EDIT_REF_ROWS + g.PROMPT_ROWS
    assert g.pass_rows("image", {"size": "1024x1024"}, refs=-1) == 4096 + g.PROMPT_ROWS


def test_job_rows():
    job = {"kind": "image", "params": {"size": "1024x1024"}, "edit": {"images": ["a", "b"]}}
    assert g.job_rows(job) == 4096 + 2 * g.EDIT_REF_ROWS + g.PROMPT_ROWS
    assert g.job_rows({"kind": "video", "params": {"size": "1024x1024"}}) is None


def test_slot_covers():
    slot = {"mlens": {"M": 8000}}
    assert g.slot_pass(slot, "M") == 8000
    assert g.slot_pass(slot, "X") == 0
    assert g.slot_covers(slot, "M", 8000)
    assert not g.slot_covers(slot, "M", 8001)
    assert g.slot_covers(slot, "M", None)  # unknown cost — radiance answers
    assert g.slot_covers({"mlens": {"M": 0}}, "M", 10**9)  # unbounded


# ── routing ────────────────────────────────────────────────────────────────


def slot(name, bound, running=True, ip="10.0.0.1", models=None):
    return {
        "name": name,
        "models": models or {"M": "image"},
        "mlens": {"M": bound},
        "running": running,
        "ip": ip,
    }


def job(size="1024x1024", model="M"):
    return {"id": "job-1", "kind": "image", "model": model, "params": {"size": size}}


def names(cands):
    return [n for n, _ in cands]


def test_job_candidates_running_beats_down():
    slots = {"tp1": slot("tp1", 8000), "tp2": slot("tp2", 20000, running=False)}
    got = g.job_candidates({}, slots, job())
    assert names(got) == ["tp1", "tp2"]  # a cold start is dearer than the card-minutes
    assert (got[0][1], got[1][1]) == ("", "down")


def test_job_candidates_cheapest_fit_wins():
    slots = {"big": slot("big", 20000), "tight": slot("tight", 8000)}
    assert names(g.job_candidates({}, slots, job())) == ["tight", "big"]
    # a frame tight can never take routes to big only
    assert names(g.job_candidates({}, slots, job("2048x2048"))) == ["big"]


def test_job_candidates_unbounded_is_dearest():
    slots = {"bounded": slot("bounded", 8000), "open": slot("open", 0)}
    assert names(g.job_candidates({}, slots, job())) == ["bounded", "open"]


def test_job_candidates_least_loaded_then_name():
    jobs = {"j1": {"id": "j1", "slot": "a", "state": "running", "model": "M"}}
    slots = {"a": slot("a", 8000), "b": slot("b", 8000)}
    assert names(g.job_candidates(jobs, slots, job())) == ["b", "a"]


def test_job_candidates_not_hosted():
    assert g.job_candidates({}, {"a": slot("a", 8000, models={"N": "image"})}, job()) == []


# ── admission ──────────────────────────────────────────────────────────────


def J(i, state, slot="s", model="A"):
    return {f"j{i}": {"id": f"j{i}", "slot": slot, "state": state, "model": model}}


def test_admission_gen_phase_cap():
    cap = f"slot s is at its cap ({g.GEN_CAP})"
    assert g.admission({**J(1, "running"), **J(2, "running")}, "s") == (False, cap)
    assert g.admission({**J(1, "starting"), **J(2, "starting")}, "s") == (True, "")  # STARTING holds no gen seat
    assert g.admission({**J(1, "loading"), **J(2, "starting")}, "s") == (True, "")
    assert g.admission({**J(1, "completed"), **J(2, "queued")}, "s") == (True, "")
    # one model at a time — the self job names its model
    assert g.admission({**J(0, "queued", model="A"), **J(1, "running", model="B")}, "s", "j0")[0] is False
    assert g.admission({**J(0, "queued"), **J(1, "running")}, "s", "j0")[0] is True
    # no self job: nothing to compare models against, the cap alone counts
    assert g.admission(J(1, "running", model="B"), "s") == (True, "")


def test_claim_admission():
    cap = f"slot s is at its cap ({g.GEN_CAP})"
    assert g.claim_admission({**J(1, "starting"), **J(2, "starting")}, "s") == (False, cap)
    assert g.claim_admission({**J(1, "starting"), **J(2, "running")}, "s")[0] is False
    assert g.claim_admission({**J(1, "enhancing"), **J(2, "running")}, "s")[0] is False
    assert g.claim_admission(J(1, "running"), "s") == (True, "")


def test_enhance_admission():
    jobs = {f"j{i}": {"id": f"j{i}", "slot": f"s{i % 3}", "state": "enhancing", "model": "A"} for i in range(g.GEN_ENHANCE_CAP)}
    assert g.enhance_admission(jobs) == (False, f"the enhance target is at its cap ({g.GEN_ENHANCE_CAP})")
    assert g.enhance_admission(dict(list(jobs.items())[:-1])) == (True, "")  # global, not per slot


# ── orphan reconciliation (an in-flight record with no live task) ─────────


def test_reconcile_taskless_skips():
    jobs = {
        **J(1, "queued"),
        **J(2, "completed"),
        **J(3, "starting"),  # a live task owns it
        **J(4, "running"),   # a live task owns it
        **J(5, "running"),   # the re-attach pass owns it
    }
    jobs["j5"]["radiance_video_id"] = "vid"
    assert g.reconcile_taskless(jobs, frozenset({"j3", "j4"}), 1.0, "F", "R") is False
    assert jobs["j3"]["state"] == "starting"
    assert jobs["j5"]["state"] == "running"


@pytest.mark.parametrize("st", ["starting", "enhancing", "loading"])
def test_reconcile_taskless_pre_request_requeues(st):
    jobs = J(1, st)
    jobs["j1"].update(slot="s1", started_at=9.0)
    assert g.reconcile_taskless(jobs, frozenset(), 1.0, "F", "R") is True
    # lossless arm: the seat is released, the next tick re-picks and re-runs
    assert (jobs["j1"]["state"], jobs["j1"]["slot"], jobs["j1"]["started_at"], jobs["j1"]["error"]) == ("queued", None, None, "R")


def test_reconcile_taskless_running_arms():
    now = 1.0
    jobs = J(1, "running")
    assert g.reconcile_taskless(jobs, frozenset(), now, "F", "R") is True
    # the request may have landed on the slot — failed, with the say-so
    assert (jobs["j1"]["state"], jobs["j1"]["error"], jobs["j1"]["finished_at"]) == ("failed", "F", now)
    jobs = J(2, "running")
    jobs["j2"]["radiance_video_id"] = "vid"
    assert g.reconcile_taskless(jobs, frozenset(), now, "F", "R") is False  # re-attach owns it


def test_reconcile_taskless_frees_the_lane():
    # the wedge: a task-less STARTING holds a claimed seat (the one-model
    # rule blocks another model) — the sweep frees it without a restart
    jobs = {**J(0, "queued", model="B"), **J(1, "starting", model="A")}
    assert g.claim_admission(jobs, "s", "j0")[0] is False
    assert g.reconcile_taskless(jobs, frozenset(), 1.0, "F", "R") is True
    assert g.claim_admission(jobs, "s", "j0") == (True, "")
    # the boot form (no live tasks) reconciles every in-flight state at once
    jobs = {**J(1, "starting"), **J(2, "enhancing"), **J(3, "loading"), **J(4, "running")}
    assert g.reconcile_taskless(jobs, frozenset(), 1.0, "F", "R") is True
    assert {j["state"] for j in jobs.values()} == {"queued", "failed"}


# ── fit ────────────────────────────────────────────────────────────────────


def test_fit_size_largest_grid_frame():
    for bound, refs, max_px, want in [
        (10000, 0, 0, (1568, 1568)),
        (10000, 1, 0, (1120, 1120)),
        (10000, 0, 2_000_000, (1408, 1408)),  # the model's own max image clamps
    ]:
        assert g.fit_size((1024, 1024), bound, refs, max_px) == want
        # cross-check "LARGEST": the biggest grid square inside the budget
        cap = (bound - refs * g.EDIT_REF_ROWS - g.PROMPT_ROWS) * g.LATENT_ROW_PX ** 2
        if max_px:  # 0 = not declared, no clamp (the code's own rule)
            cap = min(cap, max_px)
        s = 32 * math.isqrt(cap // (32 * 32))
        assert want == (s, s)


def test_fit_size_refuses():
    assert g.fit_size(None, 10000, 0) is None
    assert g.fit_size((1024, 1024), 0, 0) is None  # unbounded seat — radiance answers
    assert g.fit_size((1024, 1024), g.PROMPT_ROWS, 0) is None  # no frame left in the budget
    assert g.fit_size((9999, 1), 100000, 0) is None  # no gate-legal frame at that aspect


def test_fit_size_non_square_maximal():
    ww, hh = g.fit_size((1920, 1080), 10000, 0)
    assert ww % 32 == 0 and hh % 32 == 0
    cap = (10000 - g.PROMPT_ROWS) * g.LATENT_ROW_PX ** 2
    assert ww * hh <= cap
    # one grid step up must be illegal — that is what "largest" means
    up = (hh + 32) * 1920 // 1080 // 32 * 32
    assert up > g.SIZE_SIDE_MAX or up * (hh + 32) > cap


SLOTS8000 = {"s1": {"name": "s1", "models": {"M": "image"}, "mlens": {"M": 8000}}}
SLOTS_OPEN = {"s1": {"name": "s1", "models": {"M": "image"}, "mlens": {"M": 0}}}


def test_edit_default_size():
    assert g.edit_default_size(None, 0, "M", SLOTS8000) == (None, "source")
    assert g.edit_default_size((50000, 100), 0, "M", SLOTS8000) == (None, "source")  # SIZE_RE (a typed size) refuses the five-digit side
    assert g.edit_default_size((1024, 1024), 0, "M", SLOTS8000) == ("1024x1024", "source")
    # over the model's own max image: the fit, marked as such
    assert g.edit_default_size((1024, 1024), 0, "M", SLOTS8000, max_px=1024 * 1024 - 1) == ("992x992", "fit")
    # over the seat's bound: the fit, marked as such
    assert g.edit_default_size((2048, 2048), 0, "M", SLOTS8000) == ("1408x1408", "fit")
    # no seat bounds the model: radiance answers
    assert g.edit_default_size((2048, 2048), 0, "M", SLOTS_OPEN) == ("2048x2048", "source")
    # the sweep's bound: 0 defers to the model's own pass, a figure overrides it
    assert g.edit_default_size((2048, 2048), 0, "M", SLOTS8000, bound=0) == ("1408x1408", "fit")
    assert g.edit_default_size((2048, 2048), 0, "M", SLOTS8000, bound=20000) == ("2048x2048", "source")


# ── artifact naming + GC ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "want"),
    [
        ("job-7.png", "job-7"),
        ("job-7-thumb.png", "job-7"),
        ("job-7-mask.webp", "job-7"),
        ("job-7-in2.png", "job-7"),
        ("job-7-in2-thumb.webp", "job-7"),  # a source picture's own thumb
        ("job-12-in12.jpg", "job-12"),
    ],
)
def test_artifact_job_id(name, want):
    assert g._artifact_job_id(name) == want


def test_thumb_name_reads_back_as_its_job():
    """A thumb is named after the file it shrinks, so the age GC and the
    record's delete reach it by the artifact's own rule."""
    assert g.thumb_name("job-7") == "job-7-thumb.webp"
    assert g.thumb_name("job-7-in0") == "job-7-in0-thumb.webp"
    assert g._artifact_job_id(g.thumb_name("job-7-in0")) == "job-7"


def _png(w: int, h: int, mask: bool = False) -> bytes:
    """A real PNG: a photo-ish source (fine structure upscaled from a small
    noise field — heavy as a PNG, light as a webp), or a mask, for the
    transparency case."""
    from PIL import Image

    if mask:
        im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        im.paste((255, 255, 255, 255), (w // 8, h // 8, w - w // 8, h - h // 8))
    else:
        im = (
            Image.effect_noise((max(2, w // 8), max(2, h // 8)), 80)
            .convert("L")
            .resize((w, h), Image.BICUBIC)
            .convert("RGB")
        )
    out = io.BytesIO()
    im.save(out, "PNG", compress_level=6)
    return out.getvalue()


def test_make_thumb_shrinks_and_encodes():
    """The gallery's whole point: a heavy artifact becomes a light webp no
    longer than THUMB_MAX_PX on its long edge, aspect kept."""
    from PIL import Image

    blob = _png(2048, 1024)
    assert len(blob) > 400_000
    thumb = g.make_thumb(blob)
    assert thumb is not None
    im = Image.open(io.BytesIO(thumb))
    assert (im.format, im.size) == ("WEBP", (640, 320))
    assert len(thumb) < len(blob) / 10


def test_make_thumb_keeps_a_masks_transparency():
    from PIL import Image

    im = Image.open(io.BytesIO(g.make_thumb(_png(512, 512, mask=True))))
    assert im.mode == "RGBA" and im.getextrema()[3] == (0, 255)


def test_make_thumb_is_none_for_no_picture():
    assert g.make_thumb(b"not a picture") is None
    assert g.make_thumb(b"") is None


def test_input_names():
    assert g.input_names("job-3", 2, True) == (["job-3-in0", "job-3-in1"], "job-3-mask")
    assert g.input_names("job-3", 0, False) == ([], None)


@pytest.mark.parametrize(
    ("mode", "pics", "clips", "want"),
    [
        ("t2v", 0, 0, []),
        ("i2v", 1, 0, ["first_frame"]),
        ("fl2v", 2, 0, ["first_frame", "last_frame"]),
        ("ref2v", 1, 0, ["ref_image_1"]),
        ("ref2v", 3, 0, ["ref_image_1", "ref_image_2", "ref_image_3"]),
        ("v2v", 0, 1, ["ref_video_1"]),
        ("v2v", 2, 1, ["ref_image_1", "ref_image_2", "ref_video_1"]),
        ("v2v", 0, 3, ["ref_video_1", "ref_video_2", "ref_video_3"]),
    ],
)
def test_video_parts(mode, pics, clips, want):
    assert g.video_parts(mode, pics, clips) == want


@pytest.mark.parametrize(
    ("mode", "pics", "clips"),
    [
        ("t2v", 1, 0),  # media with no mode
        ("t2v", 0, 1),
        ("i2v", 0, 0),  # a pinned frame that is not there
        ("i2v", 2, 0),  # … and one too many (that is fl2v)
        ("i2v", 1, 1),
        ("fl2v", 1, 0),
        ("fl2v", 3, 0),
        ("ref2v", 0, 0),
        ("ref2v", 10, 0),  # past radiance's kMaxRefImages
        ("ref2v", 1, 1),  # a clip belongs to v2v
        ("v2v", 0, 0),  # the mode's own input, missing
        ("v2v", 0, 4),  # past radiance's kMaxRefVideos
    ],
)
def test_video_parts_refuse(mode, pics, clips):
    with pytest.raises(ValueError, match=f"{mode}"):
        g.video_parts(mode, pics, clips)


def test_video_parts_unknown_mode():
    with pytest.raises(ValueError, match="not a video mode"):
        g.video_parts("l2v", 1, 0)


def test_video_task_names():
    # t2v sends no `task` field at all
    assert g.VIDEO_TASK["i2v"] == "i2va" and g.VIDEO_TASK["fl2v"] == "fl2va"
    assert g.VIDEO_TASK["ref2v"] == g.VIDEO_TASK["v2v"] == "ref2va"
    assert "t2v" not in g.VIDEO_TASK


def test_gc_old_artifacts(tmp_path):
    now = 1_000_000.0
    old = now - 2 * 86400
    for name, mt in {
        "job-1.png": old,  # old, not kept — gone
        "job-2.png": old,  # old, kept — stands
        "job-3-thumb.png": old,  # old, kept via its record — stands
        "job-4.png": now - 100,  # fresh — stands
        "notes.txt": old,  # not ours — untouched
    }.items():
        p = tmp_path / name
        p.write_text("x")
        os.utime(p, (mt, mt))
    (tmp_path / "job-5").mkdir()  # a directory is never touched
    removed = g.gc_old_artifacts(tmp_path, 1, keep_ids=frozenset({"job-2", "job-3"}), now=now)
    assert removed == ["job-1.png"]
    assert (tmp_path / "job-2.png").exists()
    assert (tmp_path / "job-3-thumb.png").exists()
    assert (tmp_path / "notes.txt").exists()
    assert (tmp_path / "job-5").is_dir()


def test_gc_old_artifacts_unreadable_dir(tmp_path):
    assert g.gc_old_artifacts(tmp_path / "nope", 1) == []  # a missing dir is a no-op


# ── state files: coercion + the job store's trim ─────────────────────────────


def test_load_settings_coerces(tmp_path, monkeypatch):
    p = tmp_path / "gen-settings.json"
    monkeypatch.setattr(g, "SETTINGS_PATH", p)
    assert g.load_settings() == g._empty_settings()  # missing
    p.write_text("{corrupt")
    assert g.load_settings() == g._empty_settings()  # corrupt
    p.write_text(json.dumps({"purposes": {"image": "M"}, "gc_days": 1000}))
    s = g.load_settings()
    assert s["purposes"] == {"image": "M"}
    assert s["gc_days"] == 365  # clamped to the range
    p.write_text(json.dumps({"gc_days": 0}))
    assert g.load_settings()["gc_days"] == 1
    p.write_text(json.dumps({
        "purposes": {"image": "M", "bogus": 1, "video": ""},
        "enhance": {
            "enabled": "yes",
            "prompts": {"M": {"bad!": {"image": "x"}, "default": {
                "image": "  ",
                "bogus": "x",
                "edit": "keep",
                "video": {"text": "V", "json": True},
                "nope": {"text": 7},
            }}},
            "instance": "",
            "model": 7,
        },
        "negative": {"M": False, "V": True, "bad": 7, "x": "yes"},
        "gc_days": True,
    }))
    s = g.load_settings()
    assert s["purposes"] == {"image": "M"}  # a non-str or blank value is dropped
    assert s["enhance"]["enabled"] is True  # a non-bool is dropped
    # load_settings keeps a blank prompt (the PUT path's validation is the door)
    # and normalizes BOTH stored shapes: a bare string is the pre-split one
    assert s["enhance"]["prompts"] == {"M": {"default": {
        "image": {"text": "  ", "json": False},
        "edit": {"text": "keep", "json": False},
        "video": {"text": "V", "json": True},
    }}}
    assert (s["enhance"]["instance"], s["enhance"]["model"]) == ("gpu-writer", "Writer")
    assert s["negative"] == {"M": False, "V": True}  # non-bool values are dropped
    assert s["gc_days"] == 14  # a bool is not a day count


def test_load_jobs_coerces(tmp_path, monkeypatch):
    p = tmp_path / "gen-jobs.json"
    monkeypatch.setattr(g, "JOBS_PATH", p)
    empty = {"seq": 0, "jobs": {}, "order": []}
    assert g.load_jobs() == empty  # missing
    p.write_text("nope")
    assert g.load_jobs() == empty  # corrupt
    p.write_text(json.dumps({
        "seq": -3,
        "jobs": {"job-000001": {"id": "job-000001", "state": "running"}, "bad": {"id": "bad"}},
        "order": ["gone", "job-000001"],
    }))
    s = g.load_jobs()
    assert s["seq"] == 0  # a negative seq is clamped
    assert list(s["jobs"]) == ["job-000001"]  # a record without a state is dropped
    assert s["order"] == ["job-000001"]  # an id without a record is filtered
    p.write_text(json.dumps({
        "seq": 5,
        "jobs": {"a": {"id": "a", "state": "queued"}, "b": {"id": "b", "state": "queued"}},
        "order": ["a"],
    }))
    assert g.load_jobs()["order"] == ["a", "b"]  # a record missing from order is appended
    # a poisoned store: bare NaN/Infinity (json.dumps writes them — the
    # serializer 500s on those), a bool, a non-number (junk) — all coerce to
    # None; a non-finite anywhere in the record (params, …) too; a missing
    # progress key stays missing
    p.write_text(json.dumps({
        "seq": 6,
        "jobs": {
            "n": {"id": "n", "state": "queued", "progress": float("nan")},
            "i": {"id": "i", "state": "queued", "progress": float("inf")},
            "b": {"id": "b", "state": "queued", "progress": True},
            "s": {"id": "s", "state": "queued", "progress": "42"},
            "ok": {"id": "ok", "state": "queued", "progress": 42.5},
            "q": {"id": "q", "state": "queued", "progress": 1.0, "params": {"seconds": float("inf")}},
            "m": {"id": "m", "state": "queued"},
        },
        "order": ["n", "i", "b", "s", "ok", "q", "m"],
    }))
    s = g.load_jobs()
    for jid in ("n", "i", "b", "s"):
        assert s["jobs"][jid]["progress"] is None  # non-finite, bool, non-number → None
    assert s["jobs"]["ok"]["progress"] == 42.5  # a finite number stands
    assert (s["jobs"]["q"]["progress"], s["jobs"]["q"]["params"]["seconds"]) == (1.0, None)  # non-finite anywhere in the record → None
    assert "progress" not in s["jobs"]["m"]  # load doesn't rewrite a record's shape


def test_save_jobs_refuses_non_finite(tmp_path, monkeypatch):
    # the write door: a non-finite float fails the save loudly and writes
    # nothing (a bare NaN in the store would 500 the allow_nan=False polls)
    p = tmp_path / "gen-jobs.json"
    monkeypatch.setattr(g, "JOBS_PATH", p)
    state = {"seq": 1, "jobs": {"j": {"id": "j", "state": "queued", "params": {"seconds": float("inf")}}}, "order": ["j"]}
    with pytest.raises(ValueError):
        g.save_jobs(state)
    assert not p.exists()


def test_load_caps_coerces(tmp_path, monkeypatch):
    p = tmp_path / "gen-capabilities.json"
    monkeypatch.setattr(g, "CAPS_PATH", p)
    assert g.load_caps() == {"models": {}}  # missing
    p.write_text("x")
    assert g.load_caps() == {"models": {}}  # corrupt
    p.write_text(json.dumps({"models": {
        "M": {"edits": "yes", "path": "/p", "at": 1},
        "N": {"edits": False, "path": 7, "at": "old"},
        "O": "not a row",
    }}))
    assert g.load_caps() == {"models": {"N": {"edits": False, "path": "", "at": 0.0}}}


def test_create_job_trim(monkeypatch):
    n = g.MAX_JOBS_KEPT
    store = {"seq": n, "jobs": {}, "order": []}
    for i in range(1, n + 1):
        jid = f"job-{i:06d}"
        store["jobs"][jid] = {"id": jid, "state": "completed"}
        store["order"].append(jid)
    saved = {}
    monkeypatch.setattr(g, "load_jobs", lambda: store)
    monkeypatch.setattr(g, "save_jobs", lambda s: saved.update(s))
    job = g.create_job("M", "image", "p", False, {}, None)
    assert job["id"] == f"job-{n + 1:06d}"
    assert "job-000001" not in saved["jobs"]  # the oldest terminal drops
    assert (len(saved["jobs"]), len(saved["order"])) == (n, n)


def test_create_job_trim_keeps_in_flight(monkeypatch):
    n = g.MAX_JOBS_KEPT
    store = {"seq": n, "jobs": {}, "order": []}
    for i in range(1, n + 1):
        jid = f"job-{i:06d}"
        store["jobs"][jid] = {"id": jid, "state": "running"}
        store["order"].append(jid)
    saved = {}
    monkeypatch.setattr(g, "load_jobs", lambda: store)
    monkeypatch.setattr(g, "save_jobs", lambda s: saved.update(s))
    g.create_job("M", "image", "p", False, {}, None)
    assert "job-000001" in saved["jobs"]  # in-flight never drops
    assert (len(saved["jobs"]), len(saved["order"])) == (n + 1, n + 1)  # grows until it finishes


def test_create_job_trim_spares_saved(monkeypatch):
    """The pin's whole point: a trimmed record orphans its files and the age GC
    takes an orphan, so a saved job that trimmed itself would delete its own
    artifact. The store therefore grows past the cap by however much is
    pinned — the kept set is the cap PLUS the saved, by design."""
    n = g.MAX_JOBS_KEPT
    store = {"seq": n + 1, "jobs": {}, "order": []}
    for i in range(1, n + 2):
        jid = f"job-{i:06d}"
        store["jobs"][jid] = {"id": jid, "state": "completed", "saved": i == 1}
        store["order"].append(jid)
    saved = {}
    monkeypatch.setattr(g, "load_jobs", lambda: store)
    monkeypatch.setattr(g, "save_jobs", lambda s: saved.update(s))
    g.create_job("M", "image", "p", False, {}, None)
    # the new job pushes TWO records into the trim's window: the pinned oldest
    # survives it, the unsaved one beside it drops as always
    assert "job-000001" in saved["jobs"]
    assert "job-000002" not in saved["jobs"]
    assert (len(saved["jobs"]), len(saved["order"])) == (n + 1, n + 1)


def test_create_job_saved_and_tags_defaults(monkeypatch):
    """Unmarked is the ordinary job: not saved, no tags — and both keys are
    minted anyway, so a reader never has to ask whether a record has them."""
    monkeypatch.setattr(g, "load_jobs", lambda: {"seq": 0, "jobs": {}, "order": []})
    monkeypatch.setattr(g, "save_jobs", lambda s: None)
    plain = g.create_job("M", "image", "p", False, {}, None)
    assert (plain["saved"], plain["tags"]) == (False, [])
    pinned = g.create_job("M", "image", "p", False, {}, None, saved=True, tags=["fox", "snow"])
    assert (pinned["saved"], pinned["tags"]) == (True, ["fox", "snow"])


# ── tags: the gallery's vocabulary ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("given", "want"),
    [
        (["fox", "snow"], ["fox", "snow"]),  # as typed
        ([" Golden Hour ", "GOLDEN-HOUR"], ["golden-hour"]),  # normalized, then de-duplicated
        (["golden hour", "night_city"], ["golden-hour", "night-city"]),  # spaces and _ fold to -
        (["a", "", "  ", "b"], ["a", "b"]),  # an empty entry is nothing to add
        (["fox", "fox", "snow"], ["fox", "snow"]),
        ([f"t{i}" for i in range(20)], [f"t{i}" for i in range(20)]),  # nothing caps how many
        ([], []),
    ],
)
def test_coerce_tags(given, want):
    assert g.coerce_tags(given) == (want, "")


@pytest.mark.parametrize(
    "given",
    [
        "fox",  # not a list
        None,
        ["fox", 3],  # not a string
        ["two words!!"],  # punctuation is not a tag name
        ["-leading"],  # a name starts with a letter or a digit
        ["trailing-"],  # ... and ends with one; no doubled hyphens either
        ["a--b"],
        ["x" * 33],  # too long
    ],
)
def test_coerce_tags_refuses(given):
    tags, err = g.coerce_tags(given)
    assert tags == [] and err  # a bad tag is the caller's 400, never a silent drop


def test_apply_tag_delta():
    assert g.apply_tag_delta(["fox"], ["snow"], []) == ["fox", "snow"]
    assert g.apply_tag_delta(["fox", "snow"], ["fox"], []) == ["fox", "snow"]  # already there
    assert g.apply_tag_delta(["fox", "snow"], [], ["fox"]) == ["snow"]
    # a remove of a tag the job does not carry is a no-op — a stale chip's ✕
    # (another tab just tagged it) must not fail the call
    assert g.apply_tag_delta(["fox"], [], ["ghost"]) == ["fox"]


# ── auto-tagging (the post-pass over a finished picture) ─────────────────────

VOCAB = ["golden-hour", "fox", "snow", "city"]


def marked(**over):
    """A record whose pass is marked pending (the create-time stamp, or a
    marking endpoint's)."""
    job = {
        "id": "job-1", "kind": "image", "state": g.COMPLETED, "tags": [], "slot": None,
        "autotag": {"state": g.AUTOTAG_PENDING, "model": "", "at": None, "added": [], "error": None},
    }
    job.update(over)
    return job


@pytest.mark.parametrize(
    ("job", "want"),
    [
        (marked(), True),  # marked, completed, an image
        (marked(state=g.QUEUED), False),  # not finished — a queued job is simply not due yet
        (marked(state=g.FAILED), False),
        (marked(kind="video"), False),  # a video has no picture to read tags from
        (marked(tags=[f"t{i}" for i in range(20)]), True),  # however many it carries — a pass is still due
        ({"kind": "image", "state": g.COMPLETED}, False),  # null: never marked, never backfilled
        (marked(autotag={"state": g.AUTOTAG_DONE}), False),
        (marked(autotag={"state": g.AUTOTAG_RUNNING}), False),
        (marked(autotag={"state": g.AUTOTAG_FAILED}), False),  # terminal for the pass: re-marking is the retry
        (marked(autotag=None), False),
        (marked(autotag="pending"), False),  # a hand-edited store's junk is not a mark
    ],
)
def test_autotag_due(job, want):
    assert g.autotag_due(job) is want


def test_tag_batch_is_the_pending_set_oldest_first_capped():
    jobs = {
        "a": marked(id="a"), "b": marked(id="b"), "c": marked(id="c"),
        "d": marked(id="d", autotag={"state": g.AUTOTAG_DONE}),
        "e": {"id": "e", "kind": "image", "state": g.COMPLETED},  # never marked
    }
    assert g.tag_batch(jobs, 4, ["a", "b", "c", "d", "e"]) == ["a", "b", "c"]
    assert g.tag_batch(jobs, 2, ["c", "b", "a"]) == ["c", "b"]  # the store's order, not the dict's
    assert g.tag_batch(jobs, 0) == []
    assert g.tag_batch({}, 4) == []


def test_claim_autotag(monkeypatch, tmp_path):
    """The runner's claim: pending → running with the model stamped on it, and
    NO slot touched (the record is terminal — a pass is not a flight). Anything
    not due is refused."""
    store = {"seq": 1, "jobs": {}, "order": ["a", "b"]}
    monkeypatch.setattr(g, "load_jobs", lambda: store)
    monkeypatch.setattr(g, "save_jobs", lambda s: None)
    monkeypatch.setattr(g, "LOCK_PATH", tmp_path / "gen-jobs.lock")
    store["jobs"] = {"a": marked(id="a"), "b": marked(id="b", state=g.QUEUED)}
    got = g.claim_autotag("a", "Uncensored")
    assert (got["autotag"]["state"], got["autotag"]["model"]) == (g.AUTOTAG_RUNNING, "Uncensored")
    assert got["slot"] is None and got["state"] == g.COMPLETED
    assert g.claim_autotag("b") is None  # not completed — not due
    assert g.claim_autotag("a") is None  # already running
    assert g.claim_autotag("nope") is None


def test_mark_autotag_is_the_whole_block():
    """The mark on a record that was NEVER marked (null) still has to be a
    complete pass block — the contract names every key of it."""
    fresh = g.mark_autotag({"id": "a"})
    assert fresh == {"state": g.AUTOTAG_PENDING, "model": "", "at": None, "added": [], "error": None}
    # a re-mark of a done pass keeps the provenance (and who tagged it) until the
    # new one overwrites it, and clears the failure's reason + clock
    again = g.mark_autotag({
        "autotag": {"state": g.AUTOTAG_DONE, "model": "Uncensored", "at": 1.0, "added": ["fox"], "error": None},
    })
    assert again == {"state": g.AUTOTAG_PENDING, "model": "Uncensored", "at": None, "added": ["fox"], "error": None}


def test_reconcile_autotag_requeues_the_in_flight_pass():
    """A pass in flight when the process died is simply due again: the barrier's
    tasks were in memory and a pass writes no artifact."""
    jobs = {"a": marked(autotag={"state": g.AUTOTAG_RUNNING}), "b": marked()}
    jobs["c"] = {"id": "c", "state": g.RUNNING}
    assert g.reconcile_autotag(jobs) is True
    assert jobs["a"]["autotag"]["state"] == g.AUTOTAG_PENDING
    assert g.reconcile_autotag(jobs) is False  # nothing left in flight


def test_create_job_stamps_the_pass_it_was_asked_for(monkeypatch):
    monkeypatch.setattr(g, "load_jobs", lambda: {"seq": 0, "jobs": {}, "order": []})
    monkeypatch.setattr(g, "save_jobs", lambda s: None)
    assert g.create_job("M", "image", "p", False, {}, None)["autotag"] is None
    job = g.create_job("M", "image", "p", False, {}, None, autotag=True)
    assert job["autotag"] == {"state": g.AUTOTAG_PENDING, "model": "", "at": None, "added": [], "error": None}


# a scrape shaped like radiance's (/metrics, Prometheus text; only an OPEN
# entry reports, so a cold target has no series at all)
METRICS = """\
# HELP vllm:num_requests_running Number of requests currently running on GPU.
# TYPE vllm:num_requests_running gauge
vllm:num_requests_running{model_name="Uncensored"} 0
vllm:num_requests_waiting{model_name="Uncensored"} 0
vllm:num_requests_running{model_name="Writer"} 2
vllm:num_requests_waiting{model_name="Writer"} 1
vllm:gpu_cache_usage_perc{model_name="Writer"} 0.42
radiance:sched_aged_waiting 7
"""


def test_parse_busy_metrics_sums_every_series():
    # the two entries of one instance: a request on EITHER is the card being busy
    assert g.parse_busy_metrics(METRICS) == (2, 1)
    assert g.parse_busy_metrics("") == (0, 0)
    assert g.parse_busy_metrics("vllm:num_requests_running 0\nvllm:num_requests_waiting 0\n") == (0, 0)
    # a value this reader cannot take is nothing to gate on
    assert g.parse_busy_metrics("vllm:num_requests_running{m=\"x\"} NaN\n") == (0, 0)


@pytest.mark.parametrize(
    ("reply", "want"),
    [
        ('["golden hour", "fox"]', ["golden-hour", "fox"]),  # normalized like a typed tag
        ('```json\n["snow", "snow", "city"]\n```', ["snow", "city"]),  # a fence, a repeat
        ('Sure — ["fox"]\nHope that helps.', ["fox"]),  # prose around the array
        ('["fox", "SNOW"]', ["fox", "snow"]),
        ('["fox", "city",]', ["fox", "city"]),  # a trailing comma is formatting
        ('- fox\n- city\n', ["fox", "city"]),  # a newline list with bullets
        ('fox, city', ["fox", "city"]),  # a comma list
        ('["fox", 3, null]', ["fox"]),  # a number or a null in the array is nothing
        ('[]', []),
        ('["NOPE", "also-nope"]', []),  # select-only: the vocabulary is the operator's
        ('["fox", "fox"]', ["fox"]),
    ],
)
def test_parse_tag_reply(reply, want):
    assert g.parse_tag_reply(reply, VOCAB) == (want, "")


def test_parse_tag_reply_takes_the_whole_selection_and_refuses():
    many = [f"t{i}" for i in range(11)]
    names, err = g.parse_tag_reply(", ".join(many), many)
    assert err == "" and names == many
    assert g.parse_tag_reply('["fox"]', []) == ([], "")  # nothing to select from
    for bad in ("none apply", "", "{}", '["fox"', '["fox"}'):  # not a list at all
        names, err = g.parse_tag_reply(bad, VOCAB)
        assert names == [] and "tag reply is not a list" in err, bad
    # the error quotes the reply, the way parse_enhance_reply's does
    _, err = g.parse_tag_reply("a lovely red fox", VOCAB)
    assert "a lovely red fox" in err


def test_autotag_instruction_carries_the_vocabulary_and_the_contract():
    text = g.autotag_instruction(VOCAB)
    assert "golden-hour, fox, snow, city" in text
    assert "JSON array" in text and "actually apply" in text


# ── the search expression ───────────────────────────────────────────────────

# Two records with everything a term can look at: the id, the model, both
# prompts, the negative, the tags, the state and the user.
RECORDS = [
    {
        "name": "fox",
        "id": "job-000007",
        "model": "Krea2",
        "prompt": "a red fox in fresh snow",
        "negative_prompt": "blurry",
        "tags": ["fox", "snow", "golden-hour"],
        "state": "completed",
        "user": "machine",
        "enhanced_prompt": "a better red fox",
    },
    {
        "name": "boat",
        "id": "job-000009",
        "model": "Minimax-H3-T2V",
        "prompt": "a paper boat drifting down a gutter",
        "negative_prompt": None,
        "tags": ["city"],
        "state": "failed",
        "user": "piet",
        "enhanced_prompt": None,
    },
]


def hits(q: str) -> list[str]:
    """The records a query answers (by name) — refusals are failures here, not
    results: a query this suite types is one the endpoint accepts."""
    node, err = g.parse_query(q)
    assert not err, err
    return [r["name"] for r in RECORDS if g.query_matches(r, node)]


@pytest.mark.parametrize(
    ("q", "want"),
    [
        # THE DEFAULT IS THE TAGS: a bare word is a name in the vocabulary
        ("fox", ["fox"]),
        ("FOX", ["fox"]),  # case is not the query's business
        ("snow", ["fox"]),  # tagged — and its prompt says it too
        ("golden-hour", ["fox"]),
        ("city", ["boat"]),
        # QUOTES are the text: a substring of the record's whole text
        ('"fox"', ["fox"]),
        ('"RED"', ["fox"]),
        ('"snow"', ["fox"]),
        ('"job-000009"', ["boat"]),
        ('"blurry"', ["fox"]),  # its negative
        ('"drifting"', ["boat"]),
        ('"better red"', ["fox"]),  # the rewrite is text too
        ('"better"', ["fox"]),
        ('"golden-hour"', ["fox"]),  # the tags are part of that text
        # quotes mean prose: a phrase in the text (a tag cannot hold a space)
        ('"fresh snow"', ["fox"]),
        ('"red dragon"', []),
        # the other qualifiers: a substring of their own field
        ("model:krea", ["fox"]),
        ("model:minimax", ["boat"]),
        ("state:completed", ["fox"]),
        ("state:failed", ["boat"]),
        ("user:mach", ["fox"]),
        # a QUOTED value stays a field term (the quotes collapse whitespace,
        # they do not turn the term into text): "fresh snow" is in the fox's
        # prompt but in no model name
        ('model:"fresh snow"', []),
        ('model:"minimax"', ["boat"]),
        ('user:"machine"', ["fox"]),
        # AND — a term beside a term, spelled out or not
        ("fox snow", ["fox"]),
        ("fox,snow", ["fox"]),  # a comma separates terms, like whitespace
        ("fox boat", []),  # no record carries both tags
        ("fox & snow", ["fox"]),
        ("fox || snow", ["fox"]),  # `||` is one `|`
        # OR
        ("fox | boat", ["fox"]),  # `boat` is a prompt word, not a tag
        ("fox | city", ["fox", "boat"]),
        ('"dragon" | "minimax"', ["boat"]),
        # NOT — a term ANDs with the one beside it
        ("-snow", ["boat"]),
        ("-city", ["fox"]),
        ("fox -snow", []),  # and it IS tagged snow
        ('"fox" -snow', []),
        # NOT binds to the term beside it — the fox record is ALSO tagged snow,
        # so which half the `-snow` landed on is the whole question
        ("fox | city -snow", ["fox", "boat"]),
        ("(fox | city) -snow", ["boat"]),
        # groups, and precedence (NOT > AND > OR)
        ("(fox | city) & model:krea2", ["fox"]),
        ('fox | ("boat" & model:minimax)', ["fox", "boat"]),
        ("-(fox | city)", []),
    ],
)
def test_query(q: str, want: list[str]) -> None:
    assert hits(q) == want, q


@pytest.mark.parametrize(
    ("q", "why"),
    [
        ("fox |", "an operator with no term"),
        ("| fox", "an operator with no term"),
        ("(fox", 'unbalanced "("'),
        ("fox)", 'unbalanced ")"'),
        ("model:", "no value"),
        ("bogus:fox", "unknown qualifier"),
        ("4:3", "unknown qualifier"),  # a ratio in a prompt is quoted
        ('"unterminated', "never closed"),
        ('""', "empty phrase"),
        ("-", "missing a term"),
        ("fox -", "missing a term"),
        ("fox &", "no term"),  # and `fox && snow` is the tolerant `&&`, tested above
        ("a - ) b", 'unexpected ")"'),  # a stray close after `-` is not a term
        ("(-)", 'unexpected ")"'),
    ],
)
def test_query_refuses(q: str, why: str) -> None:
    node, err = g.parse_query(q)
    assert node is None and why in err, (q, err)


@pytest.mark.parametrize(
    ("q", "where"),
    [('fox)', 'unbalanced ")" at 3'), ('(fox', 'unbalanced "(" (the group opened at 0'),
     ("bogus:fox", "at 0"), ('"fox', 'the " at 0 is never closed')],
)
def test_a_refusal_names_where(q: str, where: str) -> None:
    """A hand-typed query is the only way to hit these, so the message points at
    the character rather than just refusing."""
    _node, err = g.parse_query(q)
    assert err and where in err, (q, err)


def test_a_colon_inside_quotes_is_a_colon() -> None:
    """`4:3` is a ratio in a prompt and the parser refuses it as a qualifier —
    quoted, it is the text it looks like."""
    node, err = g.parse_query('"4:3"')
    assert not err, err
    assert node == ("text", "4:3")


def test_an_implicit_and_tolerates_a_run_of_ampersands() -> None:
    """`&` is the implicit AND spelled out, so a run of them is one AND — the
    box does not have to be exact about a character that means nothing extra."""
    node, err = g.parse_query("fox && snow")
    assert not err, err
    assert hits("fox && snow") == ["fox"]


def test_query_over_its_caps_is_a_400() -> None:
    node, err = g.parse_query(" ".join(f"t{i}" for i in range(g.QUERY_TERMS_MAX + 1)))
    assert node is None and f"at most {g.QUERY_TERMS_MAX} terms" in err
    node, err = g.parse_query("x" * (g.QUERY_MAX_LEN + 1))
    assert node is None and f"at most {g.QUERY_MAX_LEN} characters" in err


def test_an_empty_query_is_no_filter() -> None:
    for blank in ("", "   ", None):
        node, err = g.parse_query(blank)
        assert (node, err) == (None, "")
        assert all(g.query_matches(r, node) for r in RECORDS)


def test_search_text_is_the_one_haystack() -> None:
    """What an unqualified term matches against — one home for it, and it is the
    record's TEXT: what rendered is searchable, the user and the state are
    fields (they have their own qualifiers)."""
    hay = g.search_text(RECORDS[0])
    for word in ("job-000007", "krea2", "fresh snow", "blurry", "golden-hour", "a better red fox"):
        assert word in hay, word
    assert "machine" not in hay and "completed" not in hay


def test_sweep_qualifier_reads_the_block() -> None:
    """`sweep:` matches the id INSIDE the fan-out block — the block's own repr
    would make every row of a sweep answer for the others'. A record queued on
    its own has no id to match."""
    one = {"id": "job-1", "sweep": g.sweep_block("ab12cd", ["M", "N"], 2, 1)}
    two = {"id": "job-2", "sweep": g.sweep_block("ab12cd", ["M", "N"], 2, 2)}
    other = {"id": "job-3", "sweep": g.sweep_block("99ee00", ["M"], 1, 1)}
    alone = {"id": "job-4"}
    node, err = g.parse_query("sweep:ab12")
    assert not err, err
    assert [g.query_matches(r, node) for r in (one, two, other, alone)] == [True, True, False, False]
    assert (g.sweep_of(alone), g.sweep_of(one)) == ("", "ab12cd")
    # the id is the plan's, not the count that landed: a refused model leaves a gap
    assert (one["sweep"]["idx"], one["sweep"]["n"]) == (1, 4)


def test_tag_list_coerces_a_poisoned_store():
    """A hand-edited record can carry anything as its tags — the readers
    (filter, counts, vocabulary, the delta) get the valid names only, so the
    tabs and the chips cannot disagree about what a job carries."""
    assert g.tag_list({"tags": ["fox", "BAD NAME", 3, None, "fox", "snow"]}) == ["fox", "snow"]
    assert g.tag_list({}) == []
    assert g.tag_list({"tags": "fox"}) == []
    assert g.tag_list({"tags": None}) == []


def test_card_field_census(monkeypatch):
    """The card classification names every create_job record key (the note
    in gen_jobs): an unclassified field, or a stale name, fails here."""
    monkeypatch.setattr(g, "load_jobs", lambda: {"seq": 0, "jobs": {}, "order": []})
    monkeypatch.setattr(g, "save_jobs", lambda s: None)
    job = g.create_job("M", "image", "p", False, {}, None)
    card, hidden = set(g.JOB_CARD_FIELDS), set(g.JOB_CARD_HIDDEN)
    assert card | hidden == set(job)  # every record key is classified
    assert not (card & hidden)  # a key is on the card or hidden, not both
    assert set(g.MACHINE_CARD_DROP) <= card  # the machine drops card fields only
    assert set(g.MACHINE_CARD_ADD) <= hidden and not (set(g.MACHINE_CARD_ADD) & card)
    # the negative pair follows the positive one's rule: what was typed
    # previews on the card, the rewrite is the modal's
    assert "negative_prompt" in card and "enhanced_negative" in hidden


def test_create_job_negative(monkeypatch):
    """A blank/absent negative stores as None."""
    monkeypatch.setattr(g, "load_jobs", lambda: {"seq": 0, "jobs": {}, "order": []})
    monkeypatch.setattr(g, "save_jobs", lambda s: None)
    assert g.create_job("M", "image", "p", False, {}, None)["negative_prompt"] is None
    assert g.create_job("M", "image", "p", False, {}, None, None, "  ")["negative_prompt"] is None
    job = g.create_job("M", "image", "p", False, {}, None, None, "blurry, text")
    assert job["negative_prompt"] == "blurry, text"
    assert job["enhanced_negative"] is None  # the enhance phase fills it in


# ── config parsing ──────────────────────────────────────────────────────────

# shaped like the shipped configs (compose/gpu-configs/gpu-gentp1.yaml)
CFG = """\
server:
  host: 0.0.0.0
  port: 8000
models:
  # One model per card at a time (parking partners; gen_jobs.admission).
  Krea2:
    model: /models/image/krea-2-raw-iq8r.rad
    tp: 1
    image-gen-max-pixels: 4194304
    park: {ram: never}
  NoctQ-V4:
    model: /models/image/noctq-v4-uncensored-iq8r.rad
    tp: 1
    max-model-len: 9500 # the inline comment ends the value, not the line
    image-gen-max-pixels: 4300800
  Writer:
    model: /models/llm/writer.rad
    max-model-len: 32000
  Ghost:
    aliases: [default]
  Weird:
    model: /models/audio/other.rad
"""


def test_parse_slot_config():
    m = g.parse_slot_config(CFG)
    assert set(m) == {"Krea2", "NoctQ-V4", "Writer", "Weird"}  # no path → dropped
    assert m["Krea2"] == {
        "path": "/models/image/krea-2-raw-iq8r.rad",
        "kind": "image",  # from the /models layout, not a config key
        "tp": 1,
        "mlen": None,
        "max_px": 4194304,
    }
    assert (m["NoctQ-V4"]["mlen"], m["NoctQ-V4"]["max_px"]) == (9500, 4300800)
    assert (m["Writer"]["kind"], m["Writer"]["mlen"]) == ("llm", 32000)
    assert m["Weird"]["kind"] is None  # not a known class — kept, unusable by kind


def test_parse_slot_config_section_boundaries():
    # a top-level key after models: ends the section; before it, nothing parses
    text = "models:\n  A:\n    model: /models/image/a.rad\nserver:\n  port: 8000\nextra:\n  B:\n    model: /models/image/b.rad\n"
    m = g.parse_slot_config(text)
    assert set(m) == {"A"}
    assert g.parse_slot_config("server:\n  port: 8000\n") == {}


def test_slot_models_reads_the_mounted_config(monkeypatch, tmp_path):
    # the config is the file the block mounts (panel-do's gpu-fleet `config`
    # field) — a seat file shared by several instances, so usually NOT named
    # after the service; without the field (an older panel-do), the
    # service-name file is the fallback
    (tmp_path / "gpu-gentp1.yaml").write_text(CFG)
    (tmp_path / "gpu-tp2-1.yaml").write_text("models:\n  A:\n    model: /models/image/a.rad\n")
    monkeypatch.setattr(g, "CONFIG_DIR", tmp_path)
    m = g.slot_models({"name": "gpu-gentp1b", "config": "gpu-gentp1.yaml"})
    assert "Krea2" in m  # the seat file under a name that isn't the service's
    assert set(g.slot_models({"name": "gpu-tp2-1"})) == {"A"}  # fallback path
    assert g.slot_models({"name": "gpu-gentp1b"}) == {}  # no fallback file
    assert g.slot_models({"name": "gpu-x", "config": "gone.yaml"}) == {}


# ── discovered capabilities ─────────────────────────────────────────────────


def test_caps_of():
    assert g.caps_of({"models": {}}, "M", "/p") is None  # never probed
    caps = {"models": {"M": {"edits": False, "path": "/x", "at": 1.0}}}
    assert g.caps_of(caps, "M", "/x") is False
    assert g.caps_of(caps, "M", "/y") is None  # the answer belongs to another file
    assert g.caps_of({"models": {"M": {"edits": True, "path": "", "at": 1.0}}}, "M", "/any") is True  # no path: no identity check


KM_SLOTS = {
    "s1": {
        "name": "s1",
        "models": {"M": "image", "L": "llm"},
        "paths": {"M": "/models/image/a", "L": "/models/llm/l"},
        "mlens": {"M": 8000, "L": 100000},
        "max_px": {"M": 2_000_000, "L": 0},
    },
    "s2": {
        "name": "s2",
        "models": {"M": "image", "V": "video"},
        "paths": {"M": "/models/image/b", "V": "/models/video/v"},
        "mlens": {"M": 20000, "V": 0},
        "max_px": {"M": 0, "V": 0},  # not declared on s2
    },
}


def test_known_models():
    caps = {"models": {"M": {"edits": True, "path": "/models/image/a", "at": 1.0}}}
    km = g.known_models(KM_SLOTS, caps)
    assert set(km) == {"M", "V"}  # llm entries are not gen models
    assert km["V"] == {"kind": "video", "slots": ["s2"], "edits": None, "mlen": 0, "mlen_min": 0, "max_px": 0}
    e = km["M"]
    assert (e["kind"], e["slots"]) == ("image", ["s1", "s2"])  # sorted
    assert (e["mlen"], e["mlen_min"]) == (20000, 8000)  # longest bound / tightest
    assert e["max_px"] == 0  # only the MIN of the entries that ALL declare it
    assert e["edits"] is True  # s1's row matches its path; s2's is a different file


def test_known_models_edits():
    row = {"edits": False, "path": "/models/image/a", "at": 1.0}
    # the row answers only for the slot whose file it belongs to; s2's M is a different file
    assert g.known_models(KM_SLOTS, {"models": {"M": dict(row)}})["M"]["edits"] is False
    assert g.known_models(KM_SLOTS, {"models": {}})["M"]["edits"] is None  # never probed
    assert g.known_models(KM_SLOTS, {"models": {"M": dict(row, edits=True)}})["M"]["edits"] is True
    # an unpathed row has no identity check — it answers for every slot of the model
    vrow = {"edits": True, "path": "", "at": 1.0}
    assert g.known_models(KM_SLOTS, {"models": {"V": vrow}})["V"]["edits"] is True


def test_known_models_unbounded_min():
    # a 0 bound is "no bound", not the tightest bound
    slots = {
        "s1": dict(KM_SLOTS["s1"], mlens={"M": 0, "L": 0}),
        "s2": KM_SLOTS["s2"],
    }
    e = g.known_models(slots, {"models": {}})["M"]
    assert (e["mlen"], e["mlen_min"]) == (20000, 20000)  # s2's bound is the only bounded pass


def test_known_models_all_unbounded():
    slots = {
        "s1": dict(KM_SLOTS["s1"], mlens={"M": 0, "L": 0}),
        "s2": dict(KM_SLOTS["s2"], mlens={"M": 0, "V": 0}),
    }
    e = g.known_models(slots, {"models": {}})
    assert (e["M"]["mlen"], e["M"]["mlen_min"]) == (0, 0)  # no seat bounds the model


# ── model resolution + settings validation ──────────────────────────────────

V_SLOTS = {"s1": slot("s1", 8000, models={"M": "image", "V": "video"})}
INSTANCES = {"gpu-s": {"llms": ["Writer"]}}


def test_resolve_model(monkeypatch):
    monkeypatch.setattr(g, "load_caps", lambda: {"models": {}})
    settings = {"purposes": {"image": "M", "video": "V"}}
    assert g.resolve_model("image", settings, V_SLOTS) == ("M", "image", "image")
    assert g.resolve_model(" M ", settings, V_SLOTS) == ("M", "image", None)  # stripped, exact name
    assert g.resolve_model("V", settings, V_SLOTS) == ("V", "video", None)
    with pytest.raises(ValueError, match="is not configured"):
        g.resolve_model("edit", settings, V_SLOTS)
    with pytest.raises(ValueError, match="points at unknown model"):
        g.resolve_model("video", {"purposes": {"video": "X"}}, V_SLOTS)
    with pytest.raises(ValueError, match=r"unknown model 'Nope' \(known: M, V\)"):
        g.resolve_model("Nope", settings, V_SLOTS)
    with pytest.raises(ValueError, match="model is required"):
        g.resolve_model("", settings, V_SLOTS)


BASE_SETTINGS = {
    "purposes": {"image": "M", "video": "V"},
    "enhance": {
        "enabled": False,
        "prompts": {"M": {"default": {"image": {"text": "rewrite it", "json": True}}}},
        "instance": "gpu-s",
        "model": "Writer",
    },
    "autotag": {"enabled": False, "instance": "gpu-s", "model": "Writer"},
    "negative": {"M": False},
    "gc_days": 14,
}


def validate(s, monkeypatch):
    # the M row answers edits=False for every slot (no path = no identity check)
    monkeypatch.setattr(g, "load_caps", lambda: {"models": {"M": {"edits": False, "path": "", "at": 1.0}}})
    return g.validate_settings(s, V_SLOTS, INSTANCES)


@pytest.mark.parametrize(
    ("mutate", "want"),
    [
        (lambda s: s["purposes"].update({"bogus": "M"}), "unknown purpose 'bogus'"),
        (lambda s: s["purposes"].update({"image": "V"}), "not an image model"),
        (lambda s: s["purposes"].update({"image": "image"}), "reserved purpose key"),
        (lambda s: s["purposes"].update({"image": "Q"}), "unknown model 'Q'"),
        (lambda s: s["purposes"].update({"edit": "V"}), "not an image model"),
        (lambda s: s["purposes"].update({"edit": "M"}), "refuses /v1/images/edits"),
        (lambda s: s["enhance"].__setitem__("prompts", "nope"), "must be an object"),
        (lambda s: s["enhance"]["prompts"].update({"Q": {"default": {"image": "x"}}}), "unknown gen model 'Q'"),
        (lambda s: s["enhance"]["prompts"]["M"].update({"bad!": {"image": "x"}}), "bad variant name"),
        (lambda s: s["enhance"]["prompts"]["M"]["default"].update({"bogus": "x"}), "is not one of"),
        (lambda s: s["enhance"]["prompts"]["M"]["default"].update({"image": "   "}), "non-blank string"),
        (lambda s: s["enhance"]["prompts"]["M"]["default"].update({"image": {"text": "   "}}), "non-blank string"),
        (lambda s: s["enhance"]["prompts"]["M"]["default"].update({"image": {"json": True}}), "text: must be a string"),
        (lambda s: s["enhance"]["prompts"]["M"]["default"].update({"image": {"text": "x", "json": "yes"}}), "json: must be true or false"),
        (lambda s: s["enhance"]["prompts"]["M"]["default"].update({"image": 7}), "must be a non-blank string"),
        (lambda s: s["enhance"].__setitem__("instance", "gpu-x"), "is not a deployed gpu-* instance"),
        (lambda s: s["enhance"].__setitem__("model", "Nope"), "hosts no llm model 'Nope'"),
        (lambda s: s.__setitem__("negative", "nope"), "negative must be an object"),
        (lambda s: s.__setitem__("negative", {"Q": False}), "unknown gen model 'Q'"),
        (lambda s: s.__setitem__("negative", {"M": "nope"}), "negative.M: must be a boolean"),
        (lambda s: s.__setitem__("gc_days", 0), "gc_days must be an integer 1-365"),
        (lambda s: s.__setitem__("gc_days", True), "gc_days must be an integer 1-365"),  # bool is not a day count
        (lambda s: s["autotag"].__setitem__("instance", "gpu-x"), "autotag.instance"),
        (lambda s: s["autotag"].__setitem__("model", "Nope"), "hosts no llm model 'Nope'"),
        (lambda s: s.__setitem__("autotag", "nope"), "autotag must be an object"),
    ],
)
def test_validate_settings_refuses(monkeypatch, mutate, want):
    s = {"purposes": dict(BASE_SETTINGS["purposes"]),
         "enhance": {**BASE_SETTINGS["enhance"], "prompts": {
             k: {vn: dict(m)} for k, v in BASE_SETTINGS["enhance"]["prompts"].items() for vn, m in v.items()}},
         "autotag": dict(BASE_SETTINGS["autotag"]),
         "negative": dict(BASE_SETTINGS["negative"]),
         "gc_days": BASE_SETTINGS["gc_days"]}
    mutate(s)
    clean, errors = validate(s, monkeypatch)
    assert any(want in e for e in errors), errors


def test_validate_settings_accepts(monkeypatch):
    clean, errors = validate({k: v for k, v in BASE_SETTINGS.items()}, monkeypatch)
    assert errors == []
    assert clean == BASE_SETTINGS


def test_validate_settings_edit_unprobed_allowed(monkeypatch):
    # edits None (never probed) is addressable — radiance answers at submit
    monkeypatch.setattr(g, "load_caps", lambda: {"models": {}})
    s = {
        "purposes": {"edit": "M"},
        "enhance": dict(BASE_SETTINGS["enhance"]),
        "autotag": dict(BASE_SETTINGS["autotag"]),
        "gc_days": 14,
    }
    _, errors = g.validate_settings(s, V_SLOTS, INSTANCES)
    assert errors == []


def test_validate_settings_legacy_prompt_strings(monkeypatch):
    # the pre-split shape still validates: a bare string is the text, no JSON reply
    s = {
        "purposes": {},
        "enhance": {"prompts": {"M": {"default": {"image": "rewrite it"}}}, "instance": "gpu-s", "model": "Writer"},
        "autotag": {"instance": "gpu-s", "model": "Writer"},
        "gc_days": 14,
    }
    clean, errors = validate(s, monkeypatch)
    assert errors == []
    assert clean["enhance"]["prompts"] == {"M": {"default": {"image": {"text": "rewrite it", "json": False}}}}


def test_validate_settings_shape_refusals(monkeypatch):
    monkeypatch.setattr(g, "load_caps", lambda: {"models": {}})
    for bad in ("nope", [], 7):
        clean, errors = g.validate_settings(bad, V_SLOTS, INSTANCES)
        assert errors == ["settings must be a JSON object"]
        assert clean == g._empty_settings()
    s = {"purposes": "nope", "enhance": "nope", "gc_days": 14}
    _, errors = g.validate_settings(s, V_SLOTS, INSTANCES)
    assert any("purposes must be an object" in e for e in errors)
    assert any("enhance must be an object" in e for e in errors)


# ── the PATCH merge ────────────────────────────────────────────────────────


def stored() -> dict:
    """A deep copy of BASE_SETTINGS (the merge must not touch what it is given)."""
    return json.loads(json.dumps(BASE_SETTINGS))


def test_merge_touches_only_what_it_sends():
    got, errors = g.merge_settings(stored(), {"gc_days": 30})
    assert errors == []
    assert got["gc_days"] == 30
    assert {k: got[k] for k in ("purposes", "enhance", "negative")} == {
        k: BASE_SETTINGS[k] for k in ("purposes", "enhance", "negative")
    }
    assert g.merge_settings(stored(), {})[0] == BASE_SETTINGS  # an empty patch is a no-op


def test_merge_leaves_a_partially_sent_section_alone():
    """The reason PATCH exists: a client that sends one field of a section
    cannot wipe the rest of it (the PUT rebuilds the file from the body)."""
    got, errors = g.merge_settings(stored(), {"enhance": {"enabled": False}})
    assert errors == []
    assert got["enhance"]["enabled"] is False
    assert got["enhance"]["prompts"] == BASE_SETTINGS["enhance"]["prompts"]
    assert (got["enhance"]["instance"], got["enhance"]["model"]) == ("gpu-s", "Writer")


@pytest.mark.parametrize(
    ("patch", "want"),
    [
        ({"purposes": {"image": None}}, lambda s: s["purposes"].pop("image")),
        ({"negative": {"M": None}}, lambda s: s["negative"].clear()),
        ({"enhance": {"prompts": {"M": None}}}, lambda s: s["enhance"]["prompts"].clear()),
        # a variant under a kept model
        ({"enhance": {"prompts": {"M": {"default": None}}}},
         lambda s: s["enhance"]["prompts"]["M"].clear()),
    ],
)
def test_merge_null_deletes_a_key(patch, want):
    """null is how a PATCH unsets — omitting a key only leaves it (that's the
    whole point), so an unset prompt / purpose / negative override needs a
    value to say so."""
    base = stored()
    want(base)
    got, errors = g.merge_settings(base, patch)
    assert errors == []
    assert got == base


@pytest.mark.parametrize(
    ("patch", "want"),
    [
        ({"gc_day": 30}, "'gc_day' is not a settings key"),  # a typo'd key reads as applied otherwise
        ({"enhance": {"coloured": True}}, "'coloured' is not a settings key"),
        ({"autotag": {"cap": 4}}, "'cap' is not a settings key"),  # the batch size is a constant, not a knob
    ],
)
def test_merge_refuses_an_unknown_key_by_name(patch, want):
    got, errors = g.merge_settings(stored(), patch)
    assert any(want in e for e in errors), errors
    assert got == BASE_SETTINGS  # an unknown key applies nothing


def test_patched_document_still_goes_through_validation(monkeypatch):
    """The merge is not a validation bypass: a patch that would leave the
    settings inconsistent fails whole, like a PUT that sent the same body."""
    monkeypatch.setattr(g, "load_caps", lambda: {"models": {"M": {"edits": False, "path": "", "at": 1.0}}})
    merged, errors = g.merge_settings(stored(), {"enhance": {"instance": "gpu-x"}})
    assert errors == []
    _, errors = g.validate_settings(merged, V_SLOTS, INSTANCES)
    assert any("is not a deployed gpu-* instance" in e for e in errors), errors


# ── prompt + visibility basics ──────────────────────────────────────────────

PROMPTS_SETTINGS = {"enhance": {"prompts": {"M": {
    "default": {"image": {"text": "A", "json": True}, "edit": {"text": " E "}},
    "x2": {"image": "B"},  # the pre-split shape reads as text only
}}}}


@pytest.mark.parametrize(
    ("variant", "mode", "want"),
    [
        (None, "image", "A"),  # None = the default variant
        (None, "edit", "E"),  # the text is stripped
        ("x2", "image", "B"),
        ("nope", "image", ""),  # a miss is the caller's mark, never a swap
        (None, "video", ""),
        (None, "  ", ""),  # unreachable in practice — blank is still "" here
    ],
)
def test_enhance_instruction(variant, mode, want):
    assert g.enhance_instruction(PROMPTS_SETTINGS, "M", variant, mode) == want
    assert g.enhance_instruction(PROMPTS_SETTINGS, "N", variant, mode) == ""  # unknown model


@pytest.mark.parametrize(
    ("variant", "mode", "want"),
    [
        (None, "image", ("A", True)),
        (None, "edit", ("E", False)),
        ("x2", "image", ("B", False)),  # a bare string never means a JSON reply
        ("nope", "image", ("", False)),
        ("x2", "edit", ("", False)),  # a variant with no text for the mode
    ],
)
def test_enhance_prompt(variant, mode, want):
    assert g.enhance_prompt(PROMPTS_SETTINGS, "M", variant, mode) == want
    assert g.enhance_prompt(PROMPTS_SETTINGS, "N", variant, mode) == ("", False)


def test_enhance_instruction_strips():
    s = {"enhance": {"prompts": {"M": {"default": {"image": "  hi  "}}}}}
    assert g.enhance_instruction(s, "M", None, "image") == "hi"


@pytest.mark.parametrize(
    ("reply", "want"),
    [
        ('{"positive": "a fox", "negative": "blurry"}', ("a fox", "blurry")),
        ('  \n{"positive":" a fox ","negative":" blurry, text "}  ', ("a fox", "blurry, text")),
        ('{"positive": "a fox"}', ("a fox", None)),  # no negative: the job's own stands
        ('{"positive": "a fox", "negative": ""}', ("a fox", None)),
        ('{"positive": "a fox", "negative": null}', ("a fox", None)),
        ('{"positive": "a fox", "negative": []}', ("a fox", None)),
        ('{"positive": "a fox", "negative": ["blurry", "  ", "hands"]}', ("a fox", "blurry, hands")),
        ('{"positive": "a fox", "shot": "wide"}', ("a fox", None)),  # extra keys are ignored
        ('```json\n{"positive": "a fox", "negative": "blurry"}\n```', ("a fox", "blurry")),
        ('Sure! Here you go:\n{"positive": "a fox"}\nHope that helps.', ("a fox", None)),
    ],
)
def test_parse_enhance_reply(reply, want):
    assert g.parse_enhance_reply(reply) == want


@pytest.mark.parametrize(
    "reply",
    [
        "a red fox in the snow",  # plain prose: the prompt asked for an object
        "",
        "{}",
        '{"negative": "blurry"}',  # the positive is the one thing it must carry
        '{"positive": "  "}',
        '{"positive": "a fox", "negative": 3}',
        '{"positive": "a fox",',  # not parseable JSON
    ],
)
def test_parse_enhance_reply_refuses(reply):
    with pytest.raises(ValueError):
        g.parse_enhance_reply(reply)


def test_parse_enhance_reply_error_names_the_reply():
    with pytest.raises(ValueError, match="a fox that is very nice"):
        g.parse_enhance_reply('{"positive": "a fox that is very nice", oops')


@pytest.mark.parametrize(
    ("job", "want"),
    [
        ({"kind": "image", "edit": {"images": ["a"]}}, "edit"),
        ({"kind": "image"}, "image"),
        ({"kind": "video"}, "video"),
        ({}, "image"),
        ({"kind": "video", "cond": {"mode": "i2v", "parts": []}}, "i2v"),
        ({"kind": "video", "cond": {"mode": "v2v", "parts": []}}, "v2v"),
        ({"kind": "video", "cond": None}, "video"),
        # an edit block wins over everything else
        ({"kind": "image", "edit": {"images": ["a"]}, "cond": None}, "edit"),
    ],
)
def test_job_mode(job, want):
    assert g.job_mode(job) == want


@pytest.mark.parametrize(
    ("kind", "editing", "vmode", "want"),
    [
        ("image", False, "t2v", "image"),
        ("image", True, "t2v", "edit"),
        ("video", False, "t2v", "video"),  # t2v is spelled video
        ("video", False, "i2v", "i2v"),
        ("video", False, "fl2v", "fl2v"),
        ("video", False, "ref2v", "ref2v"),
        ("video", False, "v2v", "v2v"),
        ("video", True, "i2v", "i2v"),  # a video job is never an edit
    ],
)
def test_prompt_mode(kind, editing, vmode, want):
    assert g.prompt_mode(kind, editing, vmode) == want


def test_validate_settings_prompt_modes_per_kind(monkeypatch):
    """An image model gets image/edit only, a video model its conditioning
    modes — a mode the class cannot run is refused, not carried as if it were
    configured."""
    def model(modes):
        return {"default": {m: {"text": f"{m} instruction", "json": False} for m in modes}}

    s = {
        "purposes": dict(BASE_SETTINGS["purposes"]),
        "enhance": {"prompts": {"V": model(g.VIDEO_PROMPT_MODES), "M": model(["image"])}, "instance": "gpu-s", "model": "Writer"},
        "autotag": dict(BASE_SETTINGS["autotag"]),
        "gc_days": 14,
    }
    clean, errors = validate(s, monkeypatch)
    assert errors == []
    assert set(clean["enhance"]["prompts"]["V"]["default"]) == set(g.VIDEO_PROMPT_MODES)
    s["enhance"]["prompts"]["M"]["default"]["i2v"] = {"text": "never runs", "json": False}
    _, errors = validate(s, monkeypatch)
    assert any("i2v" in e and "is not one of a image model's modes" in e for e in errors), errors


@pytest.mark.parametrize(
    ("job", "who", "want"),
    [
        ({"user": "machine"}, "machine", True),
        ({"user": "alice"}, "machine", False),
        ({}, "machine", False),
        ({"user": "alice"}, None, True),  # the admin door sees everything
        ({"user": "machine"}, None, True),
    ],
)
def test_job_visible(job, who, want):
    assert g.job_visible(job, who) is want


# ── queue waits ─────────────────────────────────────────────────────────────

Q_SLOTS = {"tp1": slot("tp1", 8000), "tp2": slot("tp2", 20000)}


def test_queue_wait_reason():
    assert g.queue_wait_reason(job(), Q_SLOTS) is None  # no status: the normal queue
    assert g.queue_wait_reason(job(), Q_SLOTS, {"tp1": {"state": "down"}}) is None  # one slot not blocked
    assert g.queue_wait_reason(job(), Q_SLOTS, {"tp1": {"state": "blocked", "blockers": ["b"]}}) is None
    # every hosting slot blocked: the first blocker, name order
    st = {"tp1": {"state": "blocked", "blockers": ["b1"]}, "tp2": {"state": "blocked", "blockers": ["b2"]}}
    assert g.queue_wait_reason(job(), Q_SLOTS, st) == "waiting for the lane: b1"
    # a slot whose pass never covers the job is not "blocked on its lane"
    big = job("2048x2048")  # 16640 rows: only tp2 takes it
    st = {"tp1": {"state": "blocked", "blockers": ["y"]}, "tp2": {"state": "blocked", "blockers": ["x"]}}
    assert g.queue_wait_reason(big, Q_SLOTS, st) == "waiting for the lane: x"


def test_queue_wait_reason_config_drift():
    assert g.queue_wait_reason(job("1024x1024", model="N"), Q_SLOTS) == (
        "no gen slot hosts 'N' (a config changed since the job was queued)"
    )
    tight = {"tp1": slot("tp1", 8000), "tp2": slot("tp2", 8000)}
    assert g.queue_wait_reason(job("2048x2048"), tight) == (
        "no slot hosting 'M' takes a 16640-row pass (the longest bound is 8000) "
        "— a smaller frame or one fewer reference picture fits (the configs changed since this was queued)"
    )


# ── slot status (the lane) ──────────────────────────────────────────────────


def lane(name, cards=1, assigned=None, running=False):
    return {"name": name, "cards": cards, "assigned": assigned, "running": running}


def test_slot_status_running():
    slots = {"s1": lane("s1", 1, [0], running=True)}
    out = g.slot_status(slots, {}, {0: "s1"}, 4)
    assert out["s1"] == {"state": "running", "stops": [], "blockers": [], "busy": False}
    out = g.slot_status(slots, {"j": {"slot": "s1", "state": "running"}}, {0: "s1"}, 4)
    assert out["s1"]["busy"] is True  # a flight counts; a completed one would not


def test_slot_status_down_saved_free():
    out = g.slot_status({"s1": lane("s1", 1, [2])}, {}, {}, 4)
    assert out["s1"]["state"] == "down"  # nothing to stop, nothing blocking


def test_slot_status_down_idle_stops_saved():
    # an idle (running, flight-less) gen slot holding the saved cards is the
    # stop set (deduped) — a card holder is a running slot by construction
    slots = {"s1": lane("s1", 2, [0, 1]), "s2": lane("s2", 2, [0, 1], running=True)}
    out = g.slot_status(slots, {}, {0: "s2", 1: "s2"}, 4)
    assert (out["s1"]["state"], out["s1"]["stops"]) == ("down-idle-stops", ["s2"])
    # a busy holder is a blocker (one per held card), never a stop
    slots = {"s1": lane("s1", 2, [0, 1]), "s2": lane("s2", 2, running=True)}
    out = g.slot_status(slots, {"j": {"slot": "s2", "state": "running"}}, {0: "s2", 1: "s2"}, 4)
    assert out["s1"]["state"] == "blocked"
    assert out["s1"]["stops"] == []  # a blocked lane is never stopped into
    assert out["s1"]["blockers"] == [
        "card 0 held by s2 (busy — its jobs finish first)",
        "card 1 held by s2 (busy — its jobs finish first)",
    ]


def test_slot_status_non_gen_holder():
    out = g.slot_status({"s1": lane("s1", 1, [0])}, {}, {0: "gpu-llm"}, 4)
    assert out["s1"]["state"] == "blocked"
    assert out["s1"]["blockers"] == ["card 0 held by gpu-llm (not a gen slot — stop it in the GPU view)"]


def test_slot_status_grab_own_reserved_first():
    # no saved set: the free-grab lane, the slot's own reserved card inside it
    out = g.slot_status({"s1": lane("s1", 2)}, {}, {}, 4, {3: {"for": "s1", "note": "", "bdf": None}})
    assert out["s1"]["state"] == "down"  # 3 + the lowest free cover the need, no stops


def test_slot_status_grab_idle_topup_and_fence():
    # the grab tops up with the LOWEST idle-held cards; a card reserved for
    # another service is fenced out of the top-up, and its idle holder stands
    slots = {"s1": lane("s1", 2), "s2": lane("s2", 1, running=True), "s3": lane("s3", 2, running=True)}
    holds = {0: "s2", 1: "s3", 2: "s3"}
    out = g.slot_status(slots, {}, holds, 3)
    assert (out["s1"]["state"], out["s1"]["stops"]) == ("down-idle-stops", ["s2", "s3"])  # 0, 1 are taken
    out = g.slot_status(slots, {}, holds, 3, {0: {"for": "s3", "note": "", "bdf": None}})
    assert out["s1"]["stops"] == ["s3"]  # card 0 is fenced: only 1, 2 are taken


def test_slot_status_lane_short_unassigned():
    slots = {"s1": lane("s1", 2), "s2": lane("s2", 1, running=True)}
    holds = {0: "gpu-llm", 1: "s2"}
    jobs = {"j": {"slot": "s2", "state": "running"}}
    out = g.slot_status(slots, jobs, holds, 2)
    assert out["s1"]["state"] == "blocked"
    assert out["s1"]["stops"] == []
    assert out["s1"]["blockers"] == [
        "lane short: s1 needs 2 card(s), only 0 free even after stopping the idle gen slots (none) — "
        "card(s) 1 held by s2 (busy — it drains on its own); "
        "card(s) 0 held by gpu-llm (stop it in the GPU view) — "
        "unassigned: assign its lane cards in the GPU view"
    ]


def test_slot_status_lane_short_fenced_saved():
    # a saved set fenced by a reservation for another service is unusable —
    # the grab runs over what is left and names the fence + the stale set
    out = g.slot_status({"s1": lane("s1", 2, [0, 1])}, {}, {}, 2, {1: {"for": "s3", "note": "", "bdf": None}})
    assert out["s1"]["state"] == "blocked"
    assert out["s1"]["blockers"] == [
        "lane short: s1 needs 2 card(s), only 1 free even after stopping the idle gen slots (none) — "
        "card 1 reserved for s3 (fenced — unreserve it in the GPU view) — "
        "its saved set [0, 1] is unusable (fenced or drifted): reassign it (auto)"
    ]


def test_slot_status_lane_short_pool_small():
    out = g.slot_status({"s1": lane("s1", 2)}, {}, {}, 1)  # the pool is one card
    assert out["s1"]["blockers"] == [
        "lane short: s1 needs 2 card(s), only 1 free even after stopping the idle gen slots (none) — "
        "the pool has no more cards — unassigned: assign its lane cards in the GPU view"
    ]
