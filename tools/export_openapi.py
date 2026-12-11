#!/usr/bin/env python3
"""The panel-api contract, exported for client codegen (`make openapi`).

panel-api serves no /openapi.json on purpose (docs_url/redoc_url/openapi_url
are all off), so the schema is built in-process instead: no server, no .env,
no network.

The exported document describes routes, query/path params, request bodies and
response bodies (panel-api/schemas.py — documented through `responses=`, not
enforced, so it can never change what a route sends).

Every operation carries its door as a tag (`admin` / `machine`; the two
ungated ones — liveness probe, root sanity — are `public`) because
openapi-generator's `apis=` filter is an include-list: a client that cannot
reach the edge segment generates with `apis=Admin` and never sees /machine.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

os.environ.pop("PANEL_DEV", None)  # before importing main: it reads DEV_MODE at import

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "panel-api"))

import main  # noqa: E402  — panel-api/ is only importable after the insert

OUT = REPO / "panel-api" / "openapi.json"
spec = main.app.openapi()
OUT.write_text(json.dumps(spec, indent=2) + "\n")
print(f"openapi: {len(spec['paths'])} paths, "
      f"{len(spec.get('components', {}).get('schemas', {}))} schemas -> {OUT.relative_to(REPO)}")
