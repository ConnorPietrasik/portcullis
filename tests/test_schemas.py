"""schemas.py (the exported contract's response half) vs what the producers
actually return, and vs the routes as registered.

A stale shape here is a bug a mobile client hits at runtime — the codegen'd
type says one thing and the wire answers another. The guards: the spec census,
the two doors' parity, the gen record/card/overview, the GPU pool view, the
metric readers.
"""

import ast
import asyncio
import inspect
import json
import subprocess
from pathlib import Path
from typing import get_args

import pytest
from fastapi import HTTPException, params
from fastapi.exception_handlers import http_exception_handler
from fastapi.routing import APIRoute

import gen_jobs as g
import gpu_pool as p
import main
import schemas

REPO = Path(__file__).resolve().parent.parent

# ── the exported spec ───────────────────────────────────────────────────────


def _spec() -> dict:
    return main.app.openapi()


def _success_schema(op: dict) -> dict:
    """The operation's documented success response (200, or 201 on create)."""
    for code in ("201", "200"):
        resp = op.get("responses", {}).get(code)
        if resp:
            return resp
    raise AssertionError(f"no success response documented: {op.get('operationId')}")


def test_every_route_documents_its_success_response():
    """Every exported operation names the shape it answers — no bare
    `{"schema": {}}` left over from a route that never got a model."""
    spec = _spec()
    names = set(spec.get("components", {}).get("schemas", {}))
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            content = _success_schema(op).get("content", {})
            assert content, f"{method} {path}: no response body documented"
            for media, entry in content.items():
                schema = entry.get("schema")
                assert schema, f"{method} {path}: {media} has no schema"
                for ref in _refs(schema):
                    assert ref.split("/")[-1] in names, f"{method} {path}: dangling {ref}"


def _api_routes(routes):
    """Every APIRoute under an app's routes — newer FastAPI wraps included
    routers instead of inlining their routes, so descend into them."""
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        inner = getattr(route, "original_router", None)
        if inner is not None:
            yield from _api_routes(inner.routes)


# The paths deliberately out of the exported contract (include_in_schema=False
# in main.py): the radiance dashboard's key-bootstrap page, the forwardAuth
# key checker, and the OpenAI-compatible passthrough whose contract is that
# API and not this route (one route across six methods would also export six
# operations sharing one operationId). Everything else must reach the spec —
# a route that quietly leaves it is drift the census below catches.
SPEC_EXCLUDED_PATHS = frozenset({"/open", "/gate/search", "/v1/{path:path}"})


def test_spec_covers_every_registered_route():
    """The census below only walks the spec, so a route that quietly left it
    (an accidental include_in_schema=False, a dropped decorator's responses)
    would go unnoticed — pin the other direction against the app's OWN route
    list: every registered operation is in the spec except SPEC_EXCLUDED_PATHS
    (and that list stays honest: each named path is a real route, out of it)."""
    routes = {
        (route.path, method.lower())
        for route in _api_routes(main.app.routes)
        for method in route.methods
    }
    spec_ops = {(path, method) for path, ops in _spec()["paths"].items() for method in ops}
    assert {path for path, _ in routes - spec_ops} <= SPEC_EXCLUDED_PATHS, sorted(routes - spec_ops)
    assert SPEC_EXCLUDED_PATHS <= {path for path, _ in routes}, sorted(SPEC_EXCLUDED_PATHS)
    assert not SPEC_EXCLUDED_PATHS & {path for path, _ in spec_ops}, sorted(SPEC_EXCLUDED_PATHS)
    assert spec_ops - routes == set(), sorted(spec_ops - routes)


def test_committed_openapi_is_current():
    """panel-api/openapi.json is the codegen input AND the review surface for
    an API change — a stale one is a silent lie. `make openapi` rewrites it;
    commit the diff."""
    committed = json.loads((REPO / "panel-api" / "openapi.json").read_text())
    assert committed == _spec()


def test_no_handler_loses_a_parameter_on_the_way_to_the_spec():
    """The census below walks the SPEC, so a parameter FastAPI could not read —
    and so never documented, never accepted — is invisible to it. That is not
    hypothetical: `tags: Optional[list[str]] = None` on a route vanishes from
    both (a list annotation with no default FastAPI can put on the wire), and
    the endpoint answers as if the caller never sent it.

    So compare the two: every parameter a handler declares that is neither a
    dependency, a header, nor the request body must be in its operation."""
    spec = _spec()
    routes = [r for r in _api_routes(main.app.routes) if isinstance(r, APIRoute)]
    assert {r.path for r in routes} - set(spec["paths"]) <= SPEC_EXCLUDED_PATHS, "a route with no spec entry"
    for route in routes:
        if route.path in SPEC_EXCLUDED_PATHS:
            continue
        endpoint = route.endpoint
        for method in sorted(route.methods):
            if method.lower() not in spec["paths"][route.path]:
                continue  # HEAD/OPTIONS FastAPI adds but does not document
            op = spec["paths"][route.path][method.lower()]
            documented = {prm["name"] for prm in op.get("parameters", [])}
            declared = set()
            for name, prm in inspect.signature(endpoint, eval_str=True).parameters.items():  # main.py defers annotations
                default = prm.default
                # the gate's headers and the dependencies are not this operation's
                # own parameters (their refusals are credited by the census below),
                # and neither is the request body — which every handler here names
                # `body` (FastAPI's own body_params cannot tell the two apart: it
                # files an UNREADABLE param under the body too, which is the very
                # case below)
                if isinstance(default, (params.Header, params.Depends)) or name == "body":
                    continue
                if prm.kind is inspect.Parameter.VAR_KEYWORD:
                    continue
                declared.add(name)
            missing = declared - documented
            assert not missing, f"{method} {route.path}: {sorted(missing)} never reached the spec"
            # and FastAPI has to actually READ them: a param missing here is
            # answered as if the caller never sent it, whatever the spec says
            read = {f.name for f in route.dependant.query_params} | {f.name for f in route.dependant.path_params}
            unread = declared - read
            assert not unread, f"{method} {route.path}: {sorted(unread)} FastAPI does not read as a query param"


def test_every_operation_names_its_door():
    """Tags are the spec's only grouping, and openapi-generator's `apis=`
    filter is an include-list: a client that cannot reach the edge segment
    generates with apis=Admin. An untagged route is then silently missing from
    that client, and a mislabelled one is present in it. The two deliberately
    ungated operations (liveness probe, root sanity) are `public` so an
    apis=Admin client doesn't read admin-gated into them."""
    spec = _spec()
    public = {"/", "/api/health"}
    for path, ops in spec["paths"].items():
        if path in public:
            want = ["public"]
        else:
            want = ["machine"] if path.startswith("/machine") else ["admin"]
        for method, op in ops.items():
            assert op.get("tags") == want, f"{method} {path}: tags {op.get('tags')}, want {want}"


def _refs(node, seen=None):
    """Every $ref under a schema node (nested in items/properties/...)."""
    seen = [] if seen is None else seen
    if isinstance(node, dict):
        for key, val in node.items():
            if key == "$ref":
                seen.append(val)
            else:
                _refs(val, seen)
    elif isinstance(node, list):
        for item in node:
            _refs(item, seen)
    return seen


# The two doors must document the same shape — the overview excepted (its payload
# is allowlisted per door, and that difference is the point of the two models).
# Each pair names the model the MACHINE route must carry.
DOOR_PAIRS = {
    ("/machine/gen", "get"): ("/api/gen", "GenOverviewMachine"),
    ("/machine/gen/jobs", "get"): ("/api/gen/jobs", "GenPage"),
    ("/machine/gen/jobs", "post"): ("/api/gen/jobs", "GenJob"),
    ("/machine/gen/sweep", "post"): ("/api/gen/sweep", "GenSweepResults"),
    ("/machine/gen/jobs/{jid}", "get"): ("/api/gen/jobs/{jid}", "GenJob"),
    ("/machine/gen/jobs/{jid}", "delete"): ("/api/gen/jobs/{jid}", "GenRemoved"),
    ("/machine/gen/jobs/{jid}/content", "get"): ("/api/gen/jobs/{jid}/content", None),
}


def test_machine_door_documents_what_it_answers():
    spec = _spec()
    for (machine_path, method), (admin_path, model) in DOOR_PAIRS.items():
        got = _refs(_success_schema(spec["paths"][machine_path][method]))
        if model:
            assert got == [f"#/components/schemas/{model}"], f"{method} {machine_path}: {got}"
            continue
        want = _refs(_success_schema(spec["paths"][admin_path][method]))
        assert got == want, f"{method} {machine_path}: {got} != admin's {want}"
    # the table above is only meaningful while the pairs are exhaustive
    machine_ops = {(p, m) for p, ops in spec["paths"].items() if p.startswith("/machine") for m in ops}
    assert machine_ops == set(DOOR_PAIRS), machine_ops
    # and the same for the parameters: each machine route is a forwarding
    # handler of its own, so the door documents its bearer and NOT the admin
    # gate's edge-injected headers (nor the other way round)
    for (machine_path, method), (admin_path, _) in DOOR_PAIRS.items():
        admin = {p["name"] for p in spec["paths"][admin_path][method]["parameters"]} - {"x-panel-token", "remote-user", "remote-groups"}
        machine = {p["name"] for p in spec["paths"][machine_path][method]["parameters"]} - {"authorization"}
        assert machine == admin, f"{method} {machine_path}: {sorted(machine)} != admin's {sorted(admin)}"


# ── the refusal surface: documented vs raised ─────────────────────────────────
#
# The census reads the codes the app can raise instead of a list of "codes so
# far". 422 is FastAPI's own.
NOT_REFUSALS = frozenset({200, 201, 422})

_TOP: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}


def _top_defs():
    """main.py parsed once; top-level defs only — a bare call means the local
    def first, so the scope decides which one it means."""
    global _TOP
    if not _TOP:
        for node in ast.parse(Path(main.__file__).read_text()).body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert node.name not in _TOP, f"main.py defines {node.name} twice — the census cannot tell them apart"
                _TOP[node.name] = node
    return _TOP


def _fn(name: str):
    node = _top_defs().get(name)
    assert node is not None, f"no top-level function {name!r} in main.py — the census cannot see it"
    return node


def _helper(scope, name: str):
    """The def a bare call inside `scope` means — a local one first."""
    for node in ast.walk(scope):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return node
    return _top_defs().get(name)


def _calls(node, name: str) -> bool:
    """Whether `node` calls `name` — by name, not by text."""
    return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == name for n in ast.walk(node))


def _follow(node):
    """Every node in `node`'s call graph. A `try` whose handler catches the
    HTTPException is left out: the route answers those, it does not raise them."""
    stack, seen = [node], {node}
    while stack:
        current = stack.pop()
        swallowed = _swallowed_nodes(current)
        for child in ast.walk(current):
            if id(child) in swallowed:
                continue
            yield child
            if isinstance(child, ast.Call) and isinstance(child.func, ast.Name):
                callee = _helper(current, child.func.id)
                if callee is not None and callee not in seen:
                    seen.add(callee)
                    stack.append(callee)


def _is_http_exception(node) -> bool:
    """`HTTPException` as a callee or as a raised type."""
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "HTTPException") or (
        isinstance(node, ast.Name) and node.id == "HTTPException"
    )


_SWALLOWS = frozenset({"HTTPException", "Exception", "BaseException"})


def _catches_http_exception(handler) -> bool:
    """Whether `handler` keeps an HTTPException off the wire — unless it
    re-raises. A broad `except Exception` counts: HTTPException is one."""
    if any(isinstance(n, ast.Raise) and n.exc is None for n in ast.walk(handler)):
        return False
    caught = handler.type
    types = caught.elts if isinstance(caught, ast.Tuple) else [caught]
    return any(t is None or (isinstance(t, ast.Name) and t.id in _SWALLOWS) for t in types)


def _swallowed_nodes(node):
    """Every node under a `try` (or `try … except*`) body a handler swallows."""
    swallowed = set()
    for child in ast.walk(node):
        if isinstance(child, (ast.Try, ast.TryStar)):
            for handler in child.handlers:
                if _catches_http_exception(handler):
                    for stmt in child.body:
                        swallowed.update(id(n) for n in ast.walk(stmt))
    return swallowed


def _status_of(node):
    """The code a node raises, or None. A non-literal code is a FAILURE, not a
    skip — hiding one would report the correctly documented code as extra."""
    if not (isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) and _is_http_exception(node.exc.func)):
        return None
    code = node.exc.args[0] if node.exc.args else next((k.value for k in node.exc.keywords if k.arg == "status_code"), None)
    assert isinstance(code, ast.Constant) and isinstance(code.value, int), (
        f"main.py:{node.lineno}: HTTPException whose status code is missing or not a literal — name it, or the census cannot read it"
    )
    return code.value


_RAISED_CACHE: dict[ast.FunctionDef | ast.AsyncFunctionDef, set[int]] = {}


def _raised_codes(node):
    """The codes `node` raises, following the helpers it calls.

    Scope limit: the walk stays inside main.py, so a code raised behind an
    attribute call is invisible. Those modules raise no refusals today; this is
    a drift alarm, not a proof."""
    if node not in _RAISED_CACHE:
        _RAISED_CACHE[node] = {code for n in _follow(node) if (code := _status_of(n)) is not None}
    return _RAISED_CACHE[node]


def _route_of(path, method):
    for route in _api_routes(main.app.routes):
        if isinstance(route, APIRoute) and route.path == path and method.upper() in route.methods:
            return route
    raise AssertionError(f"no route for {method} {path}")


def _gate_codes(route):
    """What the route's dependencies answer — the gates are plain deps on both
    doors, so each route is credited with its own door's refusals only."""
    codes, seen, stack = set(), set(), [route.dependant]
    while stack:
        dep = stack.pop()
        stack.extend(dep.dependencies)
        if dep.call is None or dep.call.__name__ in seen:
            continue
        seen.add(dep.call.__name__)
        codes |= _raised_codes(_fn(dep.call.__name__))
    return codes


def test_documented_refusals_are_the_ones_the_route_answers():
    """Both directions, per operation: UNDER-documenting is the bug a generated
    client hits, OVER-documenting is the same lie backwards — a code no path
    through the handler can produce."""
    spec = _spec()
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            if not isinstance(op, dict):
                continue
            route = _route_of(path, method)
            raised = _raised_codes(_fn(route.endpoint.__name__)) | _gate_codes(route)
            documented = {int(c) for c in op["responses"]} - NOT_REFUSALS
            missing = raised - documented
            assert not missing, f"{method} {path}: answers {sorted(missing)} but documents only {sorted(documented)}"
            # 304 is a reply the handler returns, not a raise — the poll test owns it
            extra = documented - raised - {304}
            assert not extra, f"{method} {path}: documents {sorted(extra)} the route never answers"


def test_detail_is_what_fastapi_answers_on_a_refusal():
    """The model is the wire shape and not a guess: extra=forbid is the point —
    a refusal body carrying a second key must fail here, not be dropped."""
    reply = asyncio.run(http_exception_handler(None, HTTPException(404, "no such job")))
    assert schemas.Detail.model_validate(json.loads(reply.body)).detail == "no such job"


def test_two_refusals_cannot_share_a_code():
    """_doc merges, and a merge that quietly dropped one of two 404s would put
    the wrong description in the contract — so it fails at import instead."""
    with pytest.raises(ValueError):
        main._doc(schemas.GenJob, schemas.JOB_NOT_FOUND, schemas.ARTIFACT_NOT_FOUND)


def test_only_the_two_gen_polls_document_304():
    """Both directions: a route that conditional-responds documents 304, and one
    that documents 304 conditional-responds."""
    spec = _spec()
    documented, conditional = set(), set()
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            if not isinstance(op, dict):
                continue
            endpoint = _route_of(path, method).endpoint
            if any(_calls(n, "_gen_conditional") for n in _follow(_fn(endpoint.__name__))):
                conditional.add(path)
            if "304" in op["responses"]:
                documented.add(path)
    assert documented == conditional == {"/api/gen", "/api/gen/jobs", "/machine/gen", "/machine/gen/jobs"}
    # and the polls declare the header the 304 is conditional on
    for path in sorted(documented):
        names = [prm["name"] for prm in spec["paths"][path]["get"]["parameters"]]
        assert "if-none-match" in names, f"{path}: documents 304 with no If-None-Match parameter"


def test_create_documents_201_not_200():
    """A job is created with 201 — documenting 200 would describe a code the
    endpoint never answers."""
    for path in ("/api/gen/jobs", "/machine/gen/jobs"):
        op = _spec()["paths"][path]["post"]
        assert "201" in op["responses"] and "200" not in op["responses"]
        assert _refs(_success_schema(op)) == ["#/components/schemas/GenJob"]


def test_byte_paths_document_bytes_not_json():
    """The artifact and the archive are not JSON: no application/json entry
    beside them, and every media type carries the same binary schema. The
    artifact endpoint answers whichever type gen_jobs.sniff produced (or the
    octet-stream fallback), so the content map lists them ALL — derived from
    sniff's own outputs, not a copy of the list."""
    magics = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff\xe0", b"RIFF\x00\x00\x00\x00WEBP", b"\x1a\x45\xdf\xa3\x00", b"\x00\x00\x00\x00ftypiso")
    sniffed = {g.sniff(m)[1] for m in magics}
    spec = _spec()
    for path, method in (
        ("/api/gen/jobs/{jid}/content", "get"),
        ("/machine/gen/jobs/{jid}/content", "get"),
    ):
        content = _success_schema(spec["paths"][path][method])["content"]
        assert "application/json" not in content, f"{path}: json beside the bytes"
        assert sniffed | {"application/octet-stream"} <= set(content), f"{path}: {sorted(content)}"
        assert all(entry["schema"] == {"type": "string", "format": "binary"} for entry in content.values()), path
    archive = _success_schema(spec["paths"]["/api/gen/jobs/archive"]["post"])["content"]
    assert list(archive) == ["application/zip"], f"archive: {list(archive)}"


# ── gen: the record, the card, the overview ─────────────────────────────────


@pytest.fixture
def store(monkeypatch):
    """A gen store that never touches disk."""
    state = {"seq": 0, "jobs": {}, "order": []}
    monkeypatch.setattr(g, "load_jobs", lambda: state)
    monkeypatch.setattr(g, "save_jobs", lambda s: None)
    return state


def _record(store, user=None, **blocks):
    job = g.create_job("Krea2", "image", "a fox", False, {"size": "1024x1024"}, user)
    job.update(blocks)
    return job


def test_gen_job_record_is_the_modeled_record(store):
    """Every key create_job mints is in the model, and the model adds none —
    a new record field fails here until the contract names it."""
    job = _record(store, artifact={"url": "/gen/job-000001.png", "mime": "image/png", "size": 3, "thumb": None})
    assert schemas.GenJob.model_validate(job).id == job["id"]
    assert set(schemas.GenJob.model_fields) == set(job)


def test_gen_autotag_block_is_the_modeled_pass(store):
    """The pass rides the record (curation, not run state): null is "never
    marked" and a marked one validates as the shape the runner writes."""
    assert schemas.GenJob.model_validate(_record(store)).autotag is None
    marked = _record(store)
    marked["autotag"] = {"state": "done", "model": "Uncensored", "at": 1.0, "added": ["fox"], "error": None}
    got = schemas.GenJob.model_validate(marked).autotag
    assert (got.state, got.model, got.added) == ("done", "Uncensored", ["fox"])
    # the contract's states ARE the module's — a new pass state fails here until
    # the model names it too
    assert set(get_args(schemas.GenAutotag.model_fields["state"].annotation)) == set(g.AUTOTAG_STATES)
    assert "autotag" in g.JOB_CARD_FIELDS  # the modal reads the provenance off the card


def test_gen_card_is_the_card_field_set(store):
    """The page projection: the modal-only fields are absent on the wire, so
    the model declares them optional (and the gen_jobs census guarantees the
    card fields are exactly the record's minus those)."""
    job = _record(store, prompt="x" * 400)
    card = main._gen_card(job)
    assert schemas.GenJobCard.model_validate(card)  # the card validates as itself
    assert set(card) == set(g.JOB_CARD_FIELDS)  # the projection drops, never adds
    assert set(schemas.GenJobCard.model_fields) - set(g.JOB_CARD_HIDDEN) == set(g.JOB_CARD_FIELDS)
    for field in g.JOB_CARD_HIDDEN:
        assert not schemas.GenJobCard.model_fields[field].is_required()
    # the machine card is the admin's plus MACHINE_CARD_ADD minus
    # MACHINE_CARD_DROP — same model while the projection still validates as
    # GenJobCard (progress is a nullable field of it)
    assert set(main._MACHINE_CARD_KEEP) == (
        (set(g.JOB_CARD_FIELDS) | set(g.MACHINE_CARD_ADD)) - set(g.MACHINE_CARD_DROP)
    )
    machine = main._gen_card(job, main._MACHINE_CARD_KEEP)
    assert "progress" in machine and schemas.GenJobCard.model_validate(machine)


# A slot hosting a gen model, and the llm instance the enhance target names.
SEAT_CFG = """\
models:
  Krea2:
    model: /models/image/krea.rad
    tp: 1
    max-model-len: 9500
    image-gen-max-pixels: 4194304
  Vid:
    model: /models/video/vid.rad
"""
WRITER_CFG = """\
models:
  Writer:
    model: /models/llm/writer.rad
    max-model-len: 32000
"""

DEFS = [
    {"name": "gpu-gentp1a", "display": "Gen TP1 A", "cards": 1, "config": "seat.yaml", "private": True, "host": ""},
    {"name": "gpu-writer", "display": "Writer", "cards": 1, "config": "writer.yaml", "private": True, "host": ""},
]
LIVE = [{"service": "gpu-gentp1a", "container": "panel-gpu-gentp1a", "state": "running", "gpus": [0]}]
IPS = {"panel-gpu-gentp1a": "172.17.0.9"}


@pytest.fixture
def world(monkeypatch, tmp_path, store):
    """The gen world `_gen_world()` builds on the server, built here from the
    same pure functions (defs + live containers + the ledger)."""
    (tmp_path / "seat.yaml").write_text(SEAT_CFG)
    (tmp_path / "writer.yaml").write_text(WRITER_CFG)
    monkeypatch.setattr(g, "CONFIG_DIR", tmp_path)
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(
        '{"purposes": {"image": "Krea2"}, "gc_days": 7, "negative": {"Vid": true},'
        ' "enhance": {"enabled": true, "instance": "gpu-writer", "model": "Writer",'
        ' "prompts": {"Krea2": {"default": {"image": {"text": "rewrite", "json": false}}}}},'
        ' "autotag": {"enabled": false, "instance": "gpu-writer", "model": "Writer"}}'
    )
    monkeypatch.setattr(g, "SETTINGS_PATH", settings_path)
    monkeypatch.setattr(g, "load_caps", lambda: {"models": {}})

    ledger = p._empty()
    ledger["allocations"] = {"gpu-gentp1a": [0]}
    ledger["reserved"] = {1: {"for": "gpu-writer", "note": "the odd tile", "bdf": "0000:c1:00.0"}}
    ledger["order"] = ["gpu-writer", "gpu-gentp1a"]
    instances = g.build_instances(DEFS, LIVE, ledger, IPS)
    slots = g.build_slots(instances)
    jobs = {
        "job-000001": _record(
            store,
            user="machine",
            edit={"images": [{"url": "/gen/job-000001-in0.png", "mime": "image/png", "size": 3}], "mask": None},
        ),
        "job-000002": _record(
            store,
            kind="video",
            model="Vid",
            cond={"mode": "i2v", "parts": [{"part": "image", "url": "/gen/job-000002-in0.png", "mime": "image/png", "size": 3}]},
        ),
    }
    store["jobs"], store["order"] = jobs, list(jobs)
    return {
        "defs": DEFS,
        "live": LIVE,
        "ledger": ledger,
        "ips": IPS,
        "instances": instances,
        "slots": slots,
        "store": {"jobs": jobs, "order": list(jobs)},
        "jobs": jobs,
        "holds": p.live_holds(LIVE),
        "status": g.slot_status(slots, jobs, p.live_holds(LIVE), 2, ledger["reserved"]),
        "enhance_target": main._gen_enhance_target(g.load_settings(), instances),
        "autotag_target": main._gen_autotag_target(g.load_settings(), instances),
    }


def test_gen_overview_payload_is_the_modeled_overview(world):
    settings = g.load_settings()
    payload = main._gen_overview_payload(world, settings, None)
    admin = schemas.GenOverview.model_validate(payload)
    # the machine door's payload: the same builder scoped to its namespace, then
    # allowlisted (gen_overview does both — MACHINE_OVERVIEW_KEYS is the
    # existing census's subject)
    machine_payload = {
        k: v
        for k, v in main._gen_overview_payload(world, settings, "machine").items()
        if k in main.MACHINE_OVERVIEW_KEYS
    }
    machine = schemas.GenOverviewMachine.model_validate(machine_payload)
    for model, sent in ((admin, payload), (machine, machine_payload)):
        assert set(model.model_dump()) == set(sent), "the model must name every payload key"
    assert [s.name for s in admin.slots] == [s.name for s in machine.slots] == ["gpu-gentp1a"]
    assert admin.slots[0].status.state == "running"  # the slot holds its card
    assert admin.enhance_target.ok and admin.enhance_target.instance == "gpu-writer"
    assert admin.autotag_target.ok and admin.autotag_target.model == "Writer"
    assert admin.enhance.prompts["Krea2"]["default"]["image"].text == "rewrite"
    assert set(admin.models) == {"Krea2", "Vid"} and admin.models["Krea2"].mlen == 9500
    assert admin.counts.active == 2 and admin.counts.edit == 1
    assert machine.counts.active == 1  # the machine door sees its own job only
    assert admin.active[0].edit.images[0].mime == "image/png"
    assert admin.active[1].cond.parts[0].part == "image"


def test_gen_overview_rows_carry_the_derived_eta(world, monkeypatch):
    """`eta_s` rides the in-flight rows and nothing else: not the store, not a
    card, not the single-job GET (it is the render tail's figure, in memory)."""
    jid = next(iter(world["store"]["jobs"]))
    assert all("eta_s" in row for row in main._gen_overview_payload(world, g.load_settings(), None)["active"])
    assert "eta_s" not in main._gen_card(world["store"]["jobs"][jid])
    monkeypatch.setitem(main._GEN_ETA, jid, 42.5)
    payload = main._gen_overview_payload(world, g.load_settings(), None)
    row = next(r for r in payload["active"] if r["id"] == jid)
    assert set(schemas.GenActiveJob.model_fields) == set(row)  # the model names the row exactly
    assert schemas.GenActiveJob.model_validate(row).eta_s == 42.5


def test_gen_settings_view_is_the_modeled_settings(world):
    """load_settings coerces a file into exactly the settings shape."""
    settings = g.load_settings()
    assert schemas.GenSettings.model_validate(settings).gc_days == 7
    assert set(schemas.GenSettingsView.model_fields) == {"settings", "models"}
    assert set(schemas.GenSettingsSaved.model_fields) == {"settings"}


# ── GPU pool ────────────────────────────────────────────────────────────────


def test_gpu_pool_view_is_the_modeled_view():
    gpus = [{"card": "card1", "rocr_index": 0, "driver": "amdgpu", "pci_id": "1002:744c", "pci_slot": "0000:c1:00.0"}]
    ledger = p._empty()
    ledger["allocations"] = {"gpu-gentp1a": [0]}
    ledger["autostart"] = ["gpu-gentp1a"]
    got = schemas.GpuPool.model_validate(main._gpu_pool_view(gpus, DEFS, LIVE, ledger))
    assert (got.cards, [i.name for i in got.instances]) == (1, ["gpu-gentp1a", "gpu-writer"])
    assert got.pool[0].holder == "gpu-gentp1a"
    assert (got.instances[0].autostart, got.instances[0].private) == (True, True)  # a gen slot, in the boot list
    assert (got.instances[0].host, got.instances[1].host) == ("", "")
    assert got.instances[1].assigned is None and got.instances[1].state == "absent"


# ── host metrics ────────────────────────────────────────────────────────────


@pytest.mark.skipif(not Path("/proc/self/mountinfo").exists(), reason="reads /proc + /sys")
def test_metrics_is_the_modeled_metrics():
    """The whole /api/metrics body, read off this host — every reading the
    sysfs/proc readers can produce is inside the model (nulls included)."""
    assert schemas.Metrics.model_validate(main.metrics()).ts > 0


def test_metric_blocks_are_the_modeled_blocks():
    mi = {"MemTotal": 65536000, "MemAvailable": 32000000, "MemFree": 1024000}  # kB, as _meminfo parses it
    assert schemas.Ram.model_validate(main.ram(mi)).total_mib == 64000
    assert schemas.Swap.model_validate(main.swap(mi)).total_mib is None  # no swap configured
    assert schemas.Ram.model_validate(main.ram({})) == schemas.Ram()  # unreadable → empty
    row = main._container_view({"ID": "a" * 64, "Names": ["/panel-web"], "Image": "img:1", "State": "running", "Status": "Up"})
    assert schemas.Container.model_validate(row).name == "panel-web"
    assert schemas.Containers.model_validate({"containers": [row]}).containers[0].private is False
    row = main._container_view({
        "ID": "b" * 64, "Names": ["/panel-gpu-fork-tp6-1"], "Image": "radiance:latest",
        "Labels": "com.docker.compose.service=gpu-fork-tp6,gpu.host=fork",
        "State": "running", "Status": "Up",
    })
    assert schemas.Container.model_validate(row).host == "fork"


# ── the small envelopes ─────────────────────────────────────────────────────


def _stub_sudo(monkeypatch, returncode=0, out="stdout", err=""):
    """panel-do answering successfully — `_sudo_panel_do` is the sudo call the
    endpoints make, so it is the seam."""
    def run(action, args, timeout):
        return subprocess.CompletedProcess(["panel-do", action, *args], returncode, out, err)

    monkeypatch.setattr(main, "_sudo_panel_do", run)


def test_action_envelopes_are_the_modeled_envelopes(monkeypatch):
    _stub_sudo(monkeypatch)
    assert schemas.ActionResult.model_validate(main._update_action("update-run", None, 5.0)).ok
    monkeypatch.setattr(main, "panel_do_actions", lambda: [{"name": "gpu-stop", "timeout_sec": 60}])
    assert schemas.ActionResult.model_validate(main.run_action("gpu-stop", main.ActionBody(args=[]), None)).exit_code == 0
    assert schemas.ContainerAction.model_validate(main.container_action("a" * 12, "stop", None)).ok


def test_list_envelopes_are_the_modeled_envelopes(monkeypatch):
    registry = [{"name": "gpu-stop", "summary": "Stop", "group": "gpu", "arity": 1, "patterns": [], "timeout_sec": 60, "confirm": True}]
    container = {"ID": "a" * 12, "Names": "gpu-tp2", "Labels": "panel.manage=TP2"}
    monkeypatch.setattr(main, "containers_cached", lambda: [container])
    assert schemas.Containers.model_validate(main.containers()).containers[0].name == "TP2"
    monkeypatch.setattr(main, "panel_do_actions", lambda: registry)
    assert schemas.Actions.model_validate(main.actions()).actions[0].name == "gpu-stop"
    svc = {"name": "n", "image": "i", "display": "N", "restart": "always", "category": ""}
    monkeypatch.setattr(main, "stack_services_cached", lambda: [svc])
    assert schemas.StackServices.model_validate(main.stack_services(None)).services[0].name == "n"


def test_llm_settings_is_the_modeled_settings(monkeypatch):
    labels = "com.docker.compose.service=gpu-tp2,panel.manage=TP2"
    monkeypatch.setattr(main, "containers_cached", lambda: [{"ID": "a" * 12, "Names": "gpu-tp2", "Labels": labels}])
    monkeypatch.setattr(main, "_llm_load", lambda: ["gpu-tp2"])
    monkeypatch.setattr(main, "_llm_health", {})
    got = schemas.LlmSettings.model_validate(main.llm_settings_get(None))
    assert (got.order, got.status, got.active) == (["gpu-tp2"], {"gpu-tp2": "unknown"}, "gpu-tp2")
    assert got.fleet[0].display == "TP2" and got.probe_interval_s == main.LLM_PROBE_INTERVAL_S
    status, active = main._llm_status_view(["gpu-tp2"])
    assert schemas.LlmSettingsSaved.model_validate({"order": ["gpu-tp2"], "status": status, "active": active})


def test_update_preview_changes_are_the_modeled_changes(monkeypatch, tmp_path):
    monkeypatch.setattr(
        main, "_read_text_or_empty", lambda p: "services:\n  web:\n    image: img:1.0\n"
    )
    changes = main._preview_changes({"files": {"compose": "services:\n  web:\n    image: img:1.1\n"}})
    got = schemas.UpdatePreview.model_validate(
        {"repo_root": "/r", "commits": [], "commit_count": 0, "dirty": [], "changes": changes}
    )
    assert (got.changes[0].kind, got.changes[0].name, got.changes[0].change) == ("image", "web", "minor")


def test_update_row_classification_is_the_modeled_change():
    images = {"web": "img:v2"}
    pre = {"service": "web", "pre_image": "sha:a", "pre_tags": "img:1.0", "pre_version": "1.0"}
    rows = [
        {**pre, "post_image": "sha:b", "post_version": "1.1", "state": "running"},
        {**pre, "post_image": None, "post_version": None, "state": ""},
    ]
    for row in rows:
        row["change"] = main._classify_update_row(row, images)
    report = schemas.UpdateReport.model_validate({"services": rows, "log_tail": "", "timer_enabled": None, "state": None})
    assert [r.change for r in report.services] == ["minor", "removed"]