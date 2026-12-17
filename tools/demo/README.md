# Demo: UI with mock data

Load the real panel UI against a mock API and screenshot every tab — for docs,
design review, or checking a UI change without the server, Docker, or GPUs.

```
tools/demo/
├── mock-api.py   # mock of panel-api on 127.0.0.1:8010 (stdlib only, no deps)
├── shot.mjs      # headless-Chromium screenshots (Node ≥ 22) — a plain tab tour or a scenario
├── scenarios/    # scripted walks for `shot.mjs --scenario` (the shipped ones: gen, actions, overview, aspect, gen-edit, gen-fit, gen-mask, gen-exif, gen-negative, gen-video, gen-gallery, gen-autotag, gen-tags, gen-sweep)
└── screens/      # the captured PNGs
```

## Run

```sh
# 1. mock API — serves the /api read shapes (metrics, containers, gpus, gen,
#    settings/llm, update, …) as bounded random walks around a snapshot of the
#    live box: Threadripper, 7× AI PRO R9700 (four saturated chat cards, two
#    idle gen slots, one reserved x8 card), 13 containers, the real action
#    registry, the gen slot layout. The gen section is a real (tiny) job
#    store: queued jobs walk the state machine on the poll clock, finished
#    ones own generated artifacts under /gen/, and create/delete/archive
#    behave like the real endpoints.
python3 tools/demo/mock-api.py          # http://127.0.0.1:8010

# 2. UI — the existing dev loop; Vite proxies /api → localhost:8010
cd compose/panel-frontend && npm run dev   # http://localhost:5173

# 3. screenshots (optional; 35 s warm-up so the traces fill)
#    Plain tour: clicks each tab; <tab>.png is the 1920x1080 viewport (the
#    second-monitor view), <tab>-full.png the full page, only when it is taller.
node tools/demo/shot.mjs                  # → tools/demo/screens/*.png

# Scripted walks instead of the tour — a scenario is a JSON array of steps
# {name, tab?, then?, wait?, full?}: `tab` clicks a nav tab, `then` runs a page
# script first (click a card, open a modal…), `wait` is the settle in ms, `full`
# captures the whole page. The shipped ones:
node tools/demo/shot.mjs --scenario=tools/demo/scenarios/gen.json
#    gen — the composer → gallery (the variant picker on the two-set model,
#             select all, a job modal, settings + prompts tabs)
#    actions — the workbench (a run, the confirm dialog, an arg picker)
#    overview — the Overview's processes panel expanded (the /proc top: sort
#               by memory, then by cpu)
#    aspect — the composer's frame retune across image/video
#    gen-edit — the EDIT path: the model that reads pictures, attaching a source
#             picture + a mask (real files through the picker's change event), the img chip
#             (the frame at the source's own size), which SEAT a pass draws on (a frame only the
#             tp2 pair can take — nothing in this fleet is over budget), the edit filter,
#             a job's before/after strip, remix (its stored sources pulled back into the composer)
node tools/demo/shot.mjs --scenario=tools/demo/scenarios/gen-edit.json
#    gen-video — the video MODES: the chips (t2v … v2v), a frame attached per mode (the
#             captions follow the radiance part: first / last / ref N), source clips in v2v,
#             the enhancement prompt per mode (the variant picker appears only for the modes
#             that carry more than one set — i2v and v2v here), the queue button naming the
#             mode, the mode badge + input chip on the card, the modal's frame compare, and
#             a remix that brings the mode and its media back
#    gen-fit — the edit AUTO-FIT: a 12 MP phone photo attached whose own size fits no seat
#             (the size defaults to the fit — the largest frame the longest seat takes at the
#             photo's aspect), the `fit <seat>` chips (the deliberate downscale to the one-card
#             seats), and the img chip's over mark when the source's own size is picked back
node tools/demo/shot.mjs --scenario=tools/demo/scenarios/gen-fit.json
#    gen-mask — the mask painter: open, strokes, erase, undo, zoom, the mask
#             without the picture, apply, re-open an attached mask to refine it,
#             clear + invert (paint the keep instead — the everything-but edit)
node tools/demo/shot.mjs --scenario=tools/demo/scenarios/gen-mask.json
#    gen-exif — the EXIF-rotated source: a phone-style jpeg whose stored pixels are
#             portrait but which the browser shows rotated (an in-page-built file with a
#             hand-spliced EXIF orientation tag) — attach, the img chip at the DISPLAYED
#             size, the stored bytes verified at that same size (the orientation was baked
#             in at attach, so radiance and the mask-size door read what is shown), and a
#             painted mask that passes the exact-size door
node tools/demo/shot.mjs --scenario=tools/demo/scenarios/gen-exif.json
#    gen-negative — the NEGATIVE prompt: typed in the composer (the enhance toggle then
#             promises to split its {positive, negative} reply — Krea2's prompt set carries
#             the `json` flag), `· not …` on the gallery card, the four blocks in the job
#             modal (typed / rendered × positive / negative), the field's per-model gate
#             (hidden for NoctQ-V4, the demo's unguided image model — the draft text survives
#             the switch), the stale flag (the undeployed SDXL-Turbo — named with its stored
#             value, dropped before the save), and the settings' round trip (the video model's
#             opt-in and the image override both survive a save) + the prompts tab's per-mode
#             `json reply` switch
node tools/demo/shot.mjs --scenario=tools/demo/scenarios/gen-negative.json
#    gen-gallery — the SAVED set, the tags and the search: the composer's `keep`
#             checkbox, the saved tab (count + MiB in its title), a card's ★, a tag
#             chip writing its name into the box, an expression typed in the search
#             box (`fox | "pine forest" -night`), the refusal of a malformed one and
#             the fix made in the same box, the modal's tag editor, and the
#             selection's batch save
node tools/demo/shot.mjs --scenario=tools/demo/scenarios/gen-gallery.json
#    gen-autotag — the AUTO-TAG post-pass: the composer's toggle (images only —
#             a video model hides it), the ✦ auto chips on a card, the modal's
#             pass row (who tagged it, what it added, and a FAILED pass with its
#             reason + `tag again`), the two settings rows, and the selection's
#             batch mark
node tools/demo/shot.mjs --scenario=tools/demo/scenarios/gen-autotag.json
#    gen-tags — the tags TYPED AT THE COMPOSER (the record is born with them): the
#             chips + the store's own vocabulary as the input's suggestions, a name
#             the server's rule refuses, and the chips back on the card and in
#             the modal
node tools/demo/shot.mjs --scenario=tools/demo/scenarios/gen-tags.json
#    gen-sweep — the IMAGE-MODEL SWEEP: the composer's toggle + the sample count,
#             the queue button naming the fan-out, the row chip on every card
#             (3/9) and the click that filters the gallery down to one sweep

# Options: --tabs=Gen,Actions (which tabs, default all six) · --warm=35 (warm-up
# seconds, 0 = skip) · --pre=file.js (one page script after warm-up, before the
# walk) · --scenario=file.json (above; --tabs is then ignored) ·
# --w/--h/--dpr/--mobile (the viewport; a phone: --w=390 --h=844 --dpr=2 --mobile) ·
# --out=DIR (where the PNGs land, default tools/demo/screens).
#
# SHOOT THE PAGES YOU CHANGED, NOT EVERY TAB. The shots are how a UI change gets
# checked, so they are meant to stay — but the tour is a dozen PNGs and a
# scenario writes one per step (two with `full`), so a dir shot on every change
# buries the one you are looking for. Name the tab, or the scenario that covers
# the change:
node tools/demo/shot.mjs --tabs=Gen
```

## What it is (and isn't)

- **Stands in for `panel-api` only.** No Docker, no `/sys`, no `panel-do`:
  nothing privileged is reachable and nothing here is a second privileged
  path. It has no auth because the dev server in front of it is local-only.
- **Data is a snapshot, not live:** every reading is a small random walk, so
  the charts move and the "5m peak" picks up a realistic net burst.
- The action list in `mock-api.py` is copied verbatim from
  `panel-do/main.go`'s registry — if the registry changes there, refresh it
  here (the Actions tab renders the names/summaries directly).
- The demo values (fleet, cards, containers) mirror the compose file and the
  gpu-pool ledger in this repo, so screenshots match what the real box shows.
- **The shots stay, so scope the run.** `screens*/` is gitignored and is how a UI
  change gets verified — nothing here tidies up after you. Shoot the tab (or the
  scenario) that covers the change instead of the tour: a dir full of the same
  six tabs is how the one you changed stops getting found.
