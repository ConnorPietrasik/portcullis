"""gpu_pool's pure logic: live holds, free-card order, the plans, warnings,
and the override render. No server, no state files."""

import re
import subprocess
import sys
from pathlib import Path

import pytest

import gpu_pool as p

DEFS = [{"name": "gpu-a", "cards": 2}, {"name": "gpu-b", "cards": 1}]


def ledger(alloc=None, autostart=None, reserved=None, order=None):
    return {
        "allocations": alloc or {},
        "autostart": autostart or [],
        "reserved": reserved or {},
        "order": order or [],
    }


@pytest.mark.parametrize(
    ("spec", "want"),
    [("0,1", [0, 1]), (" 2 , 0 ", [0, 2]), ("01,2", [1, 2])],
)
def test_parse_cards(spec, want):
    assert p.parse_cards(spec) == want


@pytest.mark.parametrize("spec", ["0,0", "0,x", "", "1,-2"])
def test_parse_cards_refuses(spec):
    with pytest.raises(ValueError):
        p.parse_cards(spec)


LIVE = [
    {"service": "gpu-a", "state": "running", "gpus": [0, 1]},
    {"service": "gpu-b", "state": "exited", "gpus": [2]},  # exited holds nothing
    {"service": "gpu-c", "state": "running", "gpus": [1, 2]},
]


def test_live_holds():
    assert p.live_holds(LIVE) == {0: "gpu-a", 1: "gpu-a", 2: "gpu-c"}  # the first holding row wins
    assert p.holding_of(LIVE, "gpu-c") == [1, 2]
    assert p.is_running(LIVE, "gpu-b") is False
    assert p.is_running(LIVE, "gpu-a") is True


def test_free_cards():
    holds = {0: "x"}
    reserved = {2: {"for": "gpu-b", "note": "", "bdf": None}}
    assert p.free_cards(4, holds, reserved) == [1, 3]  # a foreign reservation fences
    assert p.free_cards(4, holds, reserved, for_service="gpu-b") == [2, 1, 3]  # the dedication comes first
    assert p.free_cards(4, holds, reserved, for_service="x") == [1, 3]


def test_allocate_explicit():
    ld = ledger(autostart=["gpu-a"], reserved={1: {"for": "gpu-a", "note": "", "bdf": None}})
    new, gpus = p.allocate(ld, DEFS, [], 4, "gpu-a", "0,1")
    assert gpus == [0, 1]
    assert new["allocations"] == {"gpu-a": [0, 1]}
    assert new["autostart"] == ["gpu-a"]  # EVERY key rides along (a dropped fence reopens its card)
    assert new["reserved"]


def test_allocate_auto_prefers_own_reserved():
    ld = ledger(reserved={1: {"for": "gpu-a", "note": "x8", "bdf": None}})
    _, gpus = p.allocate(ld, DEFS, [], 4, "gpu-a", "auto")
    assert gpus == [1, 0]  # the dedicated card first, then the lowest free


@pytest.mark.parametrize(
    ("live", "reserved", "spec", "want"),
    [
        ([], {}, "0", "needs exactly 2"),
        ([], {}, "0,4", "out of range"),
        ([{"service": "gpu-b", "state": "running", "gpus": [1]}], {}, "0,1", "held by gpu-b"),
        ([], {1: {"for": "gpu-b", "note": "", "bdf": None}}, "0,1", "reserved for gpu-b"),
    ],
)
def test_allocate_refuses(live, reserved, spec, want):
    with pytest.raises(ValueError, match=want):
        p.allocate(ledger(reserved=reserved), DEFS, live, 4, "gpu-a", spec)


def test_allocate_unknown_service():
    with pytest.raises(ValueError, match="not a gpu-"):
        p.allocate(ledger(), DEFS, [], 4, "gpu-zzz", "0,1")


def test_allocate_own_held_cards_allowed():
    live = [{"service": "gpu-a", "state": "running", "gpus": [0]}]  # a (re)create re-takes its own cards
    _, gpus = p.allocate(ledger(), DEFS, live, 4, "gpu-a", "0,1")
    assert gpus == [0, 1]


def test_plan_start_saved_set_wins():
    new, gpus = p.plan_start(ledger(alloc={"gpu-a": [2, 3]}), DEFS, [], 4, "gpu-a")
    assert gpus == [2, 3]  # the saved set is the lane, even with lower free cards
    assert new["allocations"]["gpu-a"] == [2, 3]


@pytest.mark.parametrize(
    ("ld", "live", "want"),
    [
        (ledger(alloc={"gpu-a": [0, 1]}), [{"service": "gpu-b", "state": "running", "gpus": [0]}], [1, 2]),  # held
        (ledger(alloc={"gpu-a": [0, 1]}, reserved={0: {"for": "gpu-b", "note": "", "bdf": None}}), [], [1, 2]),  # fenced
        (ledger(alloc={"gpu-a": [0]}), [], [0, 1]),  # wrong shape
    ],
)
def test_plan_start_falls_back(ld, live, want):
    _, gpus = p.plan_start(ld, DEFS, live, 4, "gpu-a")
    assert gpus == want  # the lowest free set


def test_plan_start_refuses():
    live = [{"service": "gpu-a", "state": "running", "gpus": [0, 1]}]
    with pytest.raises(ValueError, match="already running"):
        p.plan_start(ledger(), DEFS, live, 4, "gpu-a")
    full = [{"service": f"z{i}", "state": "running", "gpus": [i]} for i in range(4)]
    with pytest.raises(ValueError, match="not enough free cards"):
        p.plan_start(ledger(), DEFS, full, 4, "gpu-a")


def test_start_preference():
    # the saved set — even while a partner still holds part of it (stopping the
    # holder is exactly what a re-plan would then take back)
    ld = ledger(alloc={"gpu-a": [0, 1]})
    live = [{"service": "gpu-b", "state": "running", "gpus": [0]}]
    assert p.start_preference(ld, DEFS, live, 4, "gpu-a") == [0, 1]
    # no usable saved set: the lowest free set, what a re-plan would take
    assert p.start_preference(ledger(), DEFS, live, 4, "gpu-a") == [1, 2]
    # a reservation for another service fences the saved set too
    ld2 = ledger(alloc={"gpu-a": [0, 1]}, reserved={0: {"for": "gpu-b", "note": "", "bdf": None}})
    assert p.start_preference(ld2, DEFS, [], 4, "gpu-a") == [1, 2]


def test_plan_boot_honors_saved_and_order():
    ld = ledger(alloc={"gpu-a": [0, 1], "gpu-b": [2]}, autostart=["gpu-a", "gpu-b"])
    _, plan, skipped = p.plan_boot(ld, DEFS, [], 4)
    assert plan == [("gpu-a", [0, 1]), ("gpu-b", [2])]  # gpu-a needs 2 cards (its gpu.cards)
    assert skipped == []


def test_plan_boot_grabs_in_order():
    ld = ledger(autostart=["gpu-b", "gpu-a"])  # b is 1 card, a is 2
    _, plan, skipped = p.plan_boot(ld, DEFS, [], 4)
    assert plan == [("gpu-b", [0]), ("gpu-a", [1, 2])]  # a sees b's grab
    assert skipped == []


def test_plan_boot_skips():
    ld = ledger(alloc={"gpu-a": [0, 1]}, autostart=["gpu-a", "gpu-gone", "gpu-b"])
    _, plan, skipped = p.plan_boot(ld, DEFS, [], 4)
    assert plan == [("gpu-a", [0, 1]), ("gpu-b", [2])]
    assert skipped == ["gpu-gone: no longer in the deployed compose"]


def test_plan_boot_short_pool():
    ld = ledger(autostart=["gpu-a"])  # needs 2, the pool has 1
    _, plan, skipped = p.plan_boot(ld, DEFS, [], 1)
    assert plan == []
    assert skipped == ["gpu-a: needs 2 card(s), only 1 free"]


def test_plan_boot_leaves_running_alone():
    ld = ledger(autostart=["gpu-a", "gpu-b"])
    live = [{"service": "gpu-a", "state": "running", "gpus": [0, 1]}]
    _, plan, skipped = p.plan_boot(ld, DEFS, live, 4)
    assert plan == [("gpu-b", [2])]
    assert skipped == []


def test_apply_instance_order():
    names = ["gpu-a", "gpu-b", "gpu-c"]
    assert p.apply_instance_order(names, []) == names
    assert p.apply_instance_order(names, ["gpu-c", "gpu-a"]) == ["gpu-c", "gpu-a", "gpu-b"]
    # stale names are ignored; unlisted keep the incoming order
    assert p.apply_instance_order(names, ["gpu-x", "gpu-b"]) == ["gpu-b", "gpu-a", "gpu-c"]
    assert p.apply_instance_order(names, ["gpu-c", "gpu-c", "gpu-a"]) == ["gpu-c", "gpu-a", "gpu-b"]


def test_autostart_warnings():
    ws = p.autostart_warnings(ledger(alloc={"a": [1, 2], "b": [2, 3]}, autostart=["a", "b"]))
    assert len(ws) == 1 and "card(s) 2" in ws[0]
    assert p.autostart_warnings(ledger(alloc={"a": [1], "b": [2]}, autostart=["a", "b"])) == []
    assert p.autostart_warnings(ledger(alloc={"a": [1]}, autostart=["a", "b"])) == []  # b auto-grabs


def test_assignment_warnings():
    defs = [{"name": "gpu-a", "cards": 2}]
    ws = p.assignment_warnings(defs, ledger(alloc={"gpu-a": [0]}))
    assert len(ws) == 1 and "needs 2" in ws[0]
    assert p.assignment_warnings(defs, ledger(alloc={"gpu-a": [0, 1]})) == []


OK = {"for": "gpu-a", "note": "", "bdf": "BDF-A"}


def test_reservation_warnings():
    assert p.reservation_warnings(DEFS, ledger(reserved={0: dict(OK)}), 4, {}, {0: "BDF-A"}) == []
    ws = p.reservation_warnings(DEFS, ledger(reserved={0: dict(OK)}), 4, {}, {0: "BDF-B"})
    assert len(ws) == 1 and "tile 0 is now BDF-B" in ws[0]  # the tiles renumbered
    ws = p.reservation_warnings(DEFS, ledger(reserved={4: dict(OK)}), 4, {}, {})
    assert len(ws) == 1 and "renumbered" in ws[0]  # the card left the pool
    ws = p.reservation_warnings(DEFS, ledger(reserved={0: {"for": "gpu-gone", "note": "", "bdf": None}}), 4, {}, {})
    assert len(ws) == 1 and "not in the deployed compose" in ws[0]  # the owner left the fleet
    ws = p.reservation_warnings(DEFS, ledger(reserved={0: dict(OK)}), 4, {0: "gpu-b"}, {0: "BDF-A"})
    assert len(ws) == 1 and "held by gpu-b" in ws[0]  # a hand-run compose pinned it
    ws = p.reservation_warnings(DEFS, ledger(alloc={"gpu-b": [0, 1]}, reserved={1: dict(OK)}), 4, {}, {1: "BDF-A"})
    assert len(ws) == 1 and "gpu-b's saved set" in ws[0]  # another's saved set still names it


def test_render_override():
    text = p.render_override({"gpu-a": [1, 0], "gpu-b": [3]}, {"gpu-a", "gpu-b"})
    assert 'ROCR_VISIBLE_DEVICES: "0,1"' in text  # sorted
    assert 'ROCR_VISIBLE_DEVICES: "3"' in text
    # a service that left the fleet is pruned (a phantom would merge into every render)
    text = p.render_override({"gpu-a": [0], "gpu-zzz": [1]}, {"gpu-a"})
    assert "gpu-zzz" not in text and "gpu-a:" in text
    # empty: a no-op compose document
    assert p.render_override({}, {"gpu-a"}) == (
        "# Generated by panel-api (GPU pool) — do not edit by hand.\n"
        "# Card sets live in the ledger (gpu-pool.json); this file is its\n"
        "# compose projection. ROCR_VISIBLE_DEVICES merges key-by-key over\n"
        "# the base block, so the key/model flags in the base are kept.\n"
        "services:\n  {}\n"
    )


def test_prune_ledger():
    ld = ledger(
        alloc={"gpu-a": [0, 1], "gpu-zzz": [2]},
        autostart=["gpu-a", "gpu-zzz"],
        order=["gpu-zzz"],
        reserved={2: {"for": "gpu-zzz", "note": "", "bdf": None}},
    )
    new, changed = p.prune_ledger(ld, {"gpu-a", "gpu-b"})
    assert changed
    assert new["allocations"] == {"gpu-a": [0, 1]}
    assert new["autostart"] == ["gpu-a"]
    # reservations and order stay — not the view's call to prune
    assert new["reserved"] == ld["reserved"] and new["order"] == ["gpu-zzz"]
    assert ld["allocations"] == {"gpu-a": [0, 1], "gpu-zzz": [2]}  # original untouched


def test_prune_ledger_noop():
    ld = ledger(alloc={"gpu-a": [0]}, autostart=["gpu-a"], order=["gpu-zzz"])
    new, changed = p.prune_ledger(ld, {"gpu-a"})
    assert not changed and new is ld


def test_prune_ledger_empty_fleet_never_prunes():
    ld = ledger(alloc={"gpu-a": [0]}, autostart=["gpu-a"])
    new, changed = p.prune_ledger(ld, set())
    assert not changed and new is ld


# ── override shape gate ────────────────────────────────────────────────────────
# The override is panel-owned but consumed as ROOT in every stack render
# (panel-do + COMPOSE_STACK): the point-of-use gate (common.sh's
# gpu_override_error) must accept exactly what the producers can emit —
# render_override's output, and the setup seed — and refuse everything a
# panel foothold could inject instead. The validator is extracted from
# setup/common.sh, so this tests the deployed logic, not a copy of it.

_COMMON_SH = Path(__file__).resolve().parent.parent / "setup" / "common.sh"


def _override_validator() -> str:
    text = _COMMON_SH.read_text(encoding="utf-8")
    fn = text[text.index("gpu_override_error() {"):]
    fn = fn[: fn.index("\n}")]
    m = re.search(r"<<'PYEOF'\n(.*?)\nPYEOF", fn, re.S)
    assert m, "gpu_override_error's PYEOF heredoc not found in setup/common.sh"
    return m.group(1)


def _check_shape(content: str, tmp_path) -> tuple[int, str]:
    f = tmp_path / "gpu-pool-override.yml"
    f.write_text(content, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, "-", str(f)],
        input=_override_validator(),
        capture_output=True,
        text=True,
    )
    return proc.returncode, proc.stdout.strip()


def test_override_shape_accepts_producer_output(tmp_path):
    # every form a producer can emit: render_override with allocations, the
    # no-allocation render, and the setup seed
    assert _check_shape(p.render_override({"gpu-a": [0, 2], "gpu-b": [1]}, {"gpu-a", "gpu-b"}), tmp_path) == (0, "")
    assert _check_shape(p.render_override({}, {"gpu-a"}), tmp_path) == (0, "")
    assert _check_shape("services: {}\n", tmp_path) == (0, "")


def test_override_shape_rejects_injection(tmp_path):
    def rejected(content: str) -> None:
        rc, reason = _check_shape(content, tmp_path)
        assert rc == 1 and reason, content

    # the escalation payload: a phantom service the base file has no entry for
    rejected("services:\n  evil:\n    image: alpine\n    privileged: true\n")
    # a merge onto an existing instance: any key beyond the ROCR line
    rejected('services:\n  gpu-a:\n    environment:\n      ROCR_VISIBLE_DEVICES: "0"\n    command: [sh, -c, id]\n')
    # a non-fleet service name
    rejected('services:\n  traefik:\n    environment:\n      ROCR_VISIBLE_DEVICES: "0"\n')
    # a non-numeric card value
    rejected('services:\n  gpu-a:\n    environment:\n      ROCR_VISIBLE_DEVICES: "0;reboot"\n')
    # duplicate service blocks
    rejected(
        'services:\n  gpu-a:\n    environment:\n      ROCR_VISIBLE_DEVICES: "0"\n'
        '  gpu-a:\n    environment:\n      ROCR_VISIBLE_DEVICES: "1"\n'
    )
    # trailing content after the seed / empty form
    rejected("services: {}\n  evil:\n    image: alpine\n")
    rejected('services:\n  {}\n  gpu-a:\n    environment:\n      ROCR_VISIBLE_DEVICES: "0"\n')
    # a truncated block, and the bare key with nothing under it
    rejected("services:\n  gpu-a:\n    environment:\n")
    rejected("services:\n")
