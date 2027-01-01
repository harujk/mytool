---
name: gto-updater
description: >-
  Automatically update the Air Canada GTO FIN Crew Selector web app
  (harujk/mytool, live at https://harujk.github.io/mytool/) from a new GTO
  NB & WB Workflow Booklet PDF — works in both Remote cloud sessions (Linux)
  and Local sessions (macOS). Use whenever the user uploads, attaches, links,
  or mentions a new GTO PDF manual/booklet, or asks to update GTO FIN numbers,
  aircraft layouts, page numbers, version/effective date, or PG0001.jpeg..PG0XXX.jpeg
  pages and push to GitHub.
---

# GTO Manual PDF Auto-Updater (Remote & Local)

Automates the Air Canada **Grooming Turn Optimization (GTO)** update workflow for this repository (`harujk/mytool`, GitHub Pages: `https://harujk.github.io/mytool/`).

---

## Repository & App Structure

- **Main file**: `index.html` (in repo root)
- **Page images**: `PG0001.jpeg` .. `PG0XXX.jpeg` (1-based, 4-digit zero-padded, 16:9 `3840×2160` JPEG from `960×540 pt` PDF)
- **Helper script**: `.agents/skills/gto-updater/scripts/gto_pdf_tool.py` (uses `pymupdf` + `Pillow`, auto-detects repo root)
- **Page fingerprints**: `.agents/skills/gto-updater/page_fingerprints.json` (stores per-page text SHA-256 hashes only — no PDF content — so remote updates only require the **new** PDF)
- **Privacy & security**:
  - **NEVER commit or push any `.pdf` file** to this repository (`.gitignore` blocks `*.pdf`, but always double-check `git status` before committing).
  - Keep `<meta name="robots" content="noindex, nofollow, noarchive, nosnippet, noimageindex">` and `robots.txt` intact.

### Critical Mapping Rules in `index.html`

1. **Cover Version & Effective Date**:
   - Cover page (Page 1, bottom-right) lists document code & version (e.g., `CSS.P.GTONBWB.EN_V5.1`) and `EFFECTIVE DATE: <MONTH DD, YYYY>`.
   - Update `<div class="last-updated">...Last updated: <Month D, YYYY> (vX.Y)</div>` preserving the current visual/seasonal icon style unless asked to change it.
2. **Narrowbody vs Widebody Crew Page Offsets**:
   - **Narrowbody (`FIN < 700`)**: 2 pages per aircraft type (`offset [0]` for Crew 1, `offset [1]` for Crew 2).
   - **Widebody (`FIN >= 700`: A330, 787, 777)**: 12 pages per aircraft type:
     - Crew 2: offsets `[0, 1, 2]` (3 pages)
     - Crew 3: offsets `[3, 4, 5, 6]` (4 pages)
     - Crew 4: offsets `[7, 8, 9, 10, 11]` (5 pages)
   - If a new aircraft type is added or removed, **all subsequent `pageNumber` values in `aircraftData` shift** — always verify EVERY `pageNumber` against the new PDF's Table of Contents (Pages 2–4) AND page headers!
3. **Preserve Custom `lavkit` / `soap` & FIN 238 Exception**:
   - In the booklet TOC, `Airbus 320 Dream Cabin Lite` lists FINs `236, 237, 238, 239, 240, 242, 245` together.
   - In `index.html`, **FIN `238` is intentionally separated** into `"320 Dream Cabin Lite (Alt)": { pageNumber: <same as 320 Dream Cabin Lite>, lavkit: 1, soap: 0 }` while the other Dream Cabin Lite FINs stay in `"320 Dream Cabin Lite"` (`lavkit: 0, soap: 1`).
   - **NEVER accidentally merge FIN 238 back into `"320 Dream Cabin Lite"`** unless the user explicitly says FIN 238's Lav Kit/Soap changed, and always preserve existing `lavkit` / `soap` flags for existing aircraft types unless the user says they changed (ask the user if a brand-new aircraft type appears so `lavkit`/`soap` are accurate!).
4. **Rouge vs Mainline Prefix Convention**:
   - Mainline (red maple leaf): `"320 L1"`, `"320 L2"`, `"320 L3"`, `"320 Dream Cabin Lite"`, `"320 Jetz"`, `"321 L2"`, `"321 Dream"`, `"321 Glowing Hearted"`, `"220"`, `"737-8 Max Uplift"`, `"321 XLR"`, `"A330-300 Dream"`, `"A330-300 L2"`, `"787-8"`, `"787-9"`, `"787-10"`, `"777-200LR"`, `"777-300ER"`, `"777-300HD L2"`.
   - Rouge (maroon `r` icon, gray-shaded TOC rows): prefixed with `R` — `"R319"`, `"R320"`, `"R321"`, `"R737-8 Max"`, `"R737-8 Max Ex Lynx"`.
   - Expand all ranges in the TOC (e.g. `101-151, 153, 154, 156, 157` or `501 – 537, 538...`) into explicit sorted integer arrays in `groupedFins`.

---

## Step-by-Step Workflow

### Step 0: Ensure Python Dependencies (`pymupdf` & `Pillow`)
In fresh remote Linux containers, `pymupdf` (`fitz`) or `Pillow` may not be pre-installed. Check and install if missing:
```bash
python3 -c "import fitz, PIL" 2>/dev/null || pip install --quiet pymupdf pillow
```
(If `pip` is unavailable, try `python3 -m pip install --quiet pymupdf pillow` or `uv pip install --system pymupdf pillow`.)

### Step 1: Inspect the New GTO PDF & Auto-Diff Against `index.html` + Repo Pages
Locate the PDF provided by the user (chat attachment path, uploaded file path, or downloaded path) and run:
```bash
python3 .agents/skills/gto-updater/scripts/gto_pdf_tool.py inspect "/path/to/new_gto.pdf"
```
(Optional: if a previous PDF is also locally available, you may pass `--prev-pdf "/path/to/prev_gto.pdf"`, though it is **not required** — by default the script uses `page_fingerprints.json` + existing `PG*.jpeg` visual comparison.)

- Automatically extracts:
  - New **version** & **effective date** from Page 1.
  - All aircraft types, base `pageNumber`s, and expanded FIN lists directly from the layout pages (preserving FIN 238 in `"320 Dream Cabin Lite (Alt)"`).
  - Exact diff vs current `index.html` (`addedTypes`, `removedTypes`, `pageShifts`, `finChanges`, and any unrecognized new aircraft titles).
  - Exact list of **changed pages** (catches both text/FIN edits via SHA-256 fingerprints and purely visual/diagram/color updates via `96×54` grid diff against existing `PG*.jpeg`).
- If a **brand-new aircraft type** was added and `lavkit`/`soap` isn't obvious, ask the user for its `lavkit` (`T`/`S`) and `soap` (`T`/`S`) values before finalizing.

### Step 2: Export ONLY Changed Page Images (`PG0001.jpeg` .. `PG0XXX.jpeg`)
```bash
python3 .agents/skills/gto-updater/scripts/gto_pdf_tool.py export-images "/path/to/new_gto.pdf"
```
- Renders ONLY changed pages at `3840×2160` (`quality=82`), removes any stale `PG*.jpeg` past the new page count, and automatically refreshes `.agents/skills/gto-updater/page_fingerprints.json`.
- Pass `--force` only if the user explicitly wants every single page re-exported.

### Step 3: Update `index.html`
Edit `index.html` carefully:
1. Update the `.last-updated` banner with the new effective date and version (e.g., `v5.1`).
2. Update `aircraftData` (including comments noting the version and any page shifts; keep FIN 238's `"320 Dream Cabin Lite (Alt)"` page number synced with `"320 Dream Cabin Lite"`).
3. Update `groupedFins` (with comments summarizing FIN additions/removals/moves for the new version).
4. Do **not** remove `noindex` meta tags or unrelated UI/theme code unless requested.

### Step 4: Verify Everything Before Pushing
Run the cross-platform verification script (checks dataset keys, duplicate FINs, FIN 238 consistency, all referenced `PG*.jpeg` files, and JS syntax via `node --check`):
```bash
python3 .agents/skills/gto-updater/scripts/gto_pdf_tool.py verify
```
Then confirm only expected files changed and NO `.pdf` files are staged:
```bash
git status --short
```

### Step 5: Commit & Push to GitHub (`harujk/mytool`)
1. Stage and commit (never stage any `.pdf` files):
   ```bash
   git add index.html PG*.jpeg .agents/skills/gto-updater/page_fingerprints.json
   git status --short
   git commit -m "Update GTO to vX.Y (<effective date>): <brief summary of FIN/page changes>"
   ```
   (If any `PG*.jpeg` files were removed, also run `git add -u` so deletions are staged.)
2. Push to `origin main` (or if running in a remote session configured to use a feature branch / PR, push the branch and open/report the PR):
   ```bash
   git push origin main
   ```
3. Report to the user in Korean:
   - Updated version & effective date
   - Exact FIN additions/removals/moves & page shifts
   - Number of updated/created/removed JPEG pages
   - Live URL (`https://harujk.github.io/mytool/`)
