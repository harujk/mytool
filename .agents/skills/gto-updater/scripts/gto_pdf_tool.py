#!/usr/bin/env python3
"""
GTO Booklet PDF Inspector, Diff Engine & Smart JPEG Exporter.

Cross-platform (Linux remote containers & macOS/Windows local).
Validated against Air Canada GTO NB & WB Booklets (960x540 pt -> 3840x2160 JPEG).

Subcommands:
  inspect <pdf_path> [--repo <path>] [--prev-pdf <old_pdf>] [--json]
      Extracts version, effective date, page count, parsed aircraft types, base page
      numbers, and expanded FIN lists directly from the PDF, diffs them against
      index.html, and identifies changed pages (via --prev-pdf if provided, or via
      page_fingerprints.json + existing PG*.jpeg visual comparison).

  export-images <pdf_path> [--repo <path>] [--prev-pdf <old_pdf>] [--width 3840] [--quality 82] [--force] [--dry-run]
      Renders ONLY changed PDF pages to PG0001.jpeg .. PG0XXX.jpeg at 4K (3840x2160),
      removes stale PG*.jpeg files past the new page count, and refreshes
      page_fingerprints.json so future remote updates need only the new PDF.

  init-fingerprints <pdf_path> [--repo <path>]
      Writes/refreshes page_fingerprints.json from the current PDF without modifying
      any PG*.jpeg files.

  verify [--repo <path>]
      Validates index.html datasets, checks for duplicate FINs, confirms FIN 238 Alt
      split consistency, checks every referenced PG0XXX.jpeg exists on disk, and
      runs JS syntax validation if Node.js is available.
"""

import argparse
import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import fitz  # PyMuPDF
from PIL import Image, ImageChops


SCRIPT_DIR = Path(__file__).resolve().parent
FINGERPRINTS_FILENAME = "page_fingerprints.json"

# Visual grid comparison constants (empirically calibrated against real V4.9 & V5.0 booklets:
# unchanged Adobe-vs-PyMuPDF JPEG max diff <= 33; genuine layout/diagram changes >= 66)
GRID_SIZE = (96, 54)
GRID_DIFF_THRESHOLD = 45

# Canonical title-line matcher -> index.html aircraftData key
TITLE_MAP_RULES = [
    (r"^A320\s+MAINLINE\s*\(Layout\s*1\)$", "320 L1"),
    (r"^A320\s+MAINLINE\s*\(Layout\s*2\)$", "320 L2"),
    (r"^A320\s+MAINLINE\s*\(Layout\s*3\)$", "320 L3"),
    (r"^A320\s+MAINLINE\s*\(Dream\s*Cabin\s*Lite\)$", "320 Dream Cabin Lite"),
    (r"^A320\s+JETZ$", "320 Jetz"),
    (r"^A321\s+MAINLINE\s*\(Layout\s*2\)$", "321 L2"),
    (r"^A321\s+MAINLINE\s*\(Dream\)$", "321 Dream"),
    (r"^A321\s+MAINLINE\s*\(Glowing\s*Hearted\)$", "321 Glowing Hearted"),
    (r"^A220\s+MAINLINE$", "220"),
    (r"^737-8\s+MAX\s+UPLIFT$", "737-8 Max Uplift"),
    (r"^A321\s+XLR$", "321 XLR"),
    (r"^A319\s+ROUGE$", "R319"),
    (r"^A320\s+ROUGE$", "R320"),
    (r"^A321\s+ROUGE$", "R321"),
    (r"^737-8\s+MAX\s+ROUGE$", "R737-8 Max"),
    (r"^737-8\s+MAX\s+ROUGE\s*\(ex\s*lynx\)$", "R737-8 Max Ex Lynx"),
    (r"^A330-300\s+MAINLINE\s*\(Dream\)$", "A330-300 Dream"),
    (r"^A330-300\s+MAINLINE\s*\(Layout\s*2\)$", "A330-300 L2"),
    (r"^B?787-8\s+MAINLINE$", "787-8"),
    (r"^B?787-9\s+MAINLINE$", "787-9"),
    (r"^B?787-10\s+MAINLINE$", "787-10"),
    (r"^B?777-200LR\s+MAINLINE$", "777-200LR"),
    (r"^B?777-300ER\s+MAINLINE$", "777-300ER"),
    (r"^B?777-300HD\s+MAINLINE\s*\(Layout\s*2\)$", "777-300HD L2"),
]

# Special FINs intentionally split into separate aircraftData keys in index.html
ALT_FIN_SPLITS = {
    "320 Dream Cabin Lite": {238: "320 Dream Cabin Lite (Alt)"},
}


def detect_repo_root(explicit_repo: str = "") -> Path:
    """Resolve the mytool repository root automatically for both remote and local runs."""
    if explicit_repo:
        return Path(explicit_repo).expanduser().resolve()

    # 1) Check if this script lives inside <repo>/.agents/skills/gto-updater/scripts/
    for ancestor in SCRIPT_DIR.parents:
        if (ancestor / "index.html").exists() and (ancestor / ".git").exists():
            return ancestor

    # 2) Check current working directory and its ancestors
    cwd = Path.cwd().resolve()
    for candidate in (cwd, *cwd.parents):
        if (candidate / "index.html").exists() and (candidate / ".git").exists():
            return candidate

    # 3) Fallback to git rev-parse
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        if out and (Path(out) / "index.html").exists():
            return Path(out).resolve()
    except Exception:
        pass

    return cwd


def fingerprints_path_for(repo_path: Path) -> Path:
    candidate = repo_path / ".agents" / "skills" / "gto-updater" / FINGERPRINTS_FILENAME
    if candidate.parent.exists():
        return candidate
    return SCRIPT_DIR.parent / FINGERPRINTS_FILENAME


def expand_fin_expr(expr: str):
    """Expand FIN string like '101-151, 153, 154, 156, 157' or '501 – 537, 538' into sorted ints."""
    cleaned = re.sub(r"^FIN\s*#?:?\s*", "", expr.strip(), flags=re.I)
    cleaned = cleaned.replace("–", "-").replace("—", "-")
    fins = set()
    for part in re.split(r"[,;]+", cleaned):
        part = part.strip()
        if not part:
            continue
        m_range = re.match(r"^(\d{3})\s*-\s*(\d{3})$", part)
        if m_range:
            a, b = int(m_range.group(1)), int(m_range.group(2))
            if a <= b and (b - a) <= 200:
                fins.update(range(a, b + 1))
        else:
            for num in re.findall(r"\b\d{3}\b", part):
                fins.add(int(num))
    return sorted(fins)


def parse_index_html(index_path: Path):
    text = index_path.read_text(encoding="utf-8")

    ver_match = re.search(r'<div class="last-updated">([^<]+)</div>', text)
    last_updated = ver_match.group(1).strip() if ver_match else ""

    ad_match = re.search(r"const\s+aircraftData\s*=\s*\{(.*?)\n\s*\};", text, re.S)
    aircraft_data = {}
    if ad_match:
        for m in re.finditer(
            r'"([^"]+)"\s*:\s*\{\s*pageNumber\s*:\s*(\d+)\s*,\s*lavkit\s*:\s*(\d+)\s*,\s*soap\s*:\s*(\d+)\s*\}',
            ad_match.group(1),
        ):
            aircraft_data[m.group(1)] = {
                "pageNumber": int(m.group(2)),
                "lavkit": int(m.group(3)),
                "soap": int(m.group(4)),
            }

    gf_match = re.search(r"const\s+groupedFins\s*=\s*\{(.*?)\n\s*\};", text, re.S)
    grouped_fins = {}
    if gf_match:
        for m in re.finditer(r'"([^"]+)"\s*:\s*\[([^\]]*)\]', gf_match.group(1)):
            nums = [int(x) for x in re.findall(r"\d+", m.group(2))]
            grouped_fins[m.group(1)] = nums

    return {
        "lastUpdated": last_updated,
        "aircraftData": aircraft_data,
        "groupedFins": grouped_fins,
    }


def match_aircraft_title(line: str):
    norm = re.sub(r"\s+", " ", line.strip())
    for pat, key in TITLE_MAP_RULES:
        if re.match(pat, norm, re.I):
            return key
    return None


def parse_pdf_booklet(doc: fitz.Document):
    """Extract cover metadata and per-aircraft base page + FINs from PDF."""
    total_pages = len(doc)
    cover_text = doc[0].get_text("text").strip() if total_pages >= 1 else ""

    ver_m = re.search(r"V(\d+\.\d+)", cover_text, re.I)
    date_m = re.search(r"EFFECTIVE\s+DATE\s*:\s*([A-Z]+\s+\d{1,2},?\s+\d{4})", cover_text, re.I)

    found_aircraft = {}
    unknown_titles = []

    for idx in range(total_pages):
        pg = idx + 1
        txt = doc[idx].get_text("text")
        lines = [re.sub(r"\s+", " ", ln.strip()) for ln in txt.splitlines() if ln.strip()]
        if not lines:
            continue
        if pg == 1 or any(ln.upper().startswith("CONTENT") for ln in lines[:3]):
            continue
        if any("QR CODES" in ln.upper() or "REFERENCES" in ln.upper() for ln in lines[:3]):
            continue

        matched_key = None
        fin_line = ""
        for i, ln in enumerate(lines):
            key = match_aircraft_title(ln)
            if key:
                matched_key = key
                for j in range(i + 1, min(i + 5, len(lines))):
                    if re.match(r"^FIN\b", lines[j], re.I):
                        fin_line = lines[j]
                        break
                break

        if not matched_key:
            for ln in lines:
                if re.search(r"\b(MAINLINE|ROUGE|JETZ|XLR|UPLIFT)\b", ln, re.I) and len(ln) < 55:
                    if not any(ln == u["title"] for u in unknown_titles):
                        unknown_titles.append({"page": pg, "title": ln})
                    break
            continue

        if matched_key not in found_aircraft:
            fins = expand_fin_expr(fin_line) if fin_line else []
            found_aircraft[matched_key] = {
                "pageNumber": pg,
                "fins": fins,
                "finLine": fin_line,
            }

    resolved = {}
    for key, info in found_aircraft.items():
        if key in ALT_FIN_SPLITS:
            split_map = ALT_FIN_SPLITS[key]
            main_fins = []
            alt_buckets = {alt_k: [] for alt_k in split_map.values()}
            for fin in info["fins"]:
                if fin in split_map:
                    alt_buckets[split_map[fin]].append(fin)
                else:
                    main_fins.append(fin)
            resolved[key] = {**info, "fins": main_fins}
            for alt_k, alt_fins in alt_buckets.items():
                resolved[alt_k] = {
                    "pageNumber": info["pageNumber"],
                    "fins": sorted(alt_fins),
                    "finLine": f"Split from {key}",
                }
        else:
            resolved[key] = info

    return {
        "pageCount": total_pages,
        "version": f"v{ver_m.group(1)}" if ver_m else "",
        "effectiveDateRaw": date_m.group(1).strip() if date_m else "",
        "coverText": cover_text,
        "aircraft": resolved,
        "unknownTitles": unknown_titles,
    }


def page_text_sha256(doc: fitz.Document, idx: int) -> str:
    """OS-independent SHA-256 of normalized page text (catches any text/FIN/date edit)."""
    norm = " ".join(doc[idx].get_text("text").split())
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]


def build_fingerprints(doc: fitz.Document, parsed_pdf: dict) -> dict:
    return {
        "schemaVersion": 1,
        "version": parsed_pdf.get("version", ""),
        "pageCount": len(doc),
        "textHashes": [page_text_sha256(doc, i) for i in range(len(doc))],
    }


def load_fingerprints(repo_path: Path):
    fp_path = fingerprints_path_for(repo_path)
    if not fp_path.exists():
        return None
    try:
        return json.loads(fp_path.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_fingerprints(repo_path: Path, data: dict) -> Path:
    fp_path = fingerprints_path_for(repo_path)
    fp_path.parent.mkdir(parents=True, exist_ok=True)
    fp_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return fp_path


def render_page_rgb(doc: fitz.Document, idx: int, width: int) -> Image.Image:
    page = doc[idx]
    scale = width / max(page.rect.width, 1.0)
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
    return Image.frombytes("RGB", [pix.width, pix.height], pix.samples)


def images_visually_identical_img(img_a: Image.Image, img_b: Image.Image, thresh: int = 22, max_px: int = 15) -> bool:
    if img_a.size != img_b.size:
        return False
    diff = ImageChops.difference(img_a, img_b).convert("L")
    changed_px = sum(diff.histogram()[thresh:])
    return changed_px <= max_px


def grid_max_diff_against_jpeg(existing_path: Path, doc: fitz.Document, idx: int) -> int:
    """Compare BOX-downsampled 96x54 RGB grid of existing PG*.jpeg vs rendered PDF page."""
    try:
        with Image.open(existing_path) as old_img:
            old_grid = old_img.convert("RGB").resize(GRID_SIZE, Image.Resampling.BOX)
        new_grid = render_page_rgb(doc, idx, 960).resize(GRID_SIZE, Image.Resampling.BOX)
        diff = ImageChops.difference(old_grid, new_grid)
        return max(ext[1] for ext in diff.getextrema())
    except Exception:
        return 255


def detect_changed_pages(
    doc: fitz.Document,
    repo_path: Path,
    prev_doc: fitz.Document = None,
    fingerprints: dict = None,
):
    """
    Determine which 1-based page numbers changed.
    - If prev_doc is supplied: exact PyMuPDF-vs-PyMuPDF visual comparison.
    - Otherwise (remote-friendly default): combines OS-independent text SHA-256
      fingerprints (catches all text/FIN/date edits) with 96x54 BOX-grid visual
      comparison against existing PG*.jpeg (catches diagram/icon/color edits).
    """
    changed = []
    reasons = {}
    total_pages = len(doc)
    prev_hashes = fingerprints.get("textHashes", []) if fingerprints else []

    for idx in range(total_pages):
        pg = idx + 1
        out_path = repo_path / f"PG{pg:04d}.jpeg"
        if not out_path.exists():
            changed.append(pg)
            reasons[pg] = "missing_jpeg"
            continue

        if prev_doc is not None:
            if idx >= len(prev_doc):
                changed.append(pg)
                reasons[pg] = "new_page"
                continue
            im_prev = render_page_rgb(prev_doc, idx, 1920)
            im_new = render_page_rgb(doc, idx, 1920)
            if not images_visually_identical_img(im_prev, im_new):
                changed.append(pg)
                reasons[pg] = "prev_pdf_visual"
            continue

        # Remote-friendly mode (no --prev-pdf required)
        text_changed = False
        if prev_hashes:
            if idx >= len(prev_hashes) or page_text_sha256(doc, idx) != prev_hashes[idx]:
                text_changed = True

        grid_diff = grid_max_diff_against_jpeg(out_path, doc, idx)
        visual_changed = grid_diff > GRID_DIFF_THRESHOLD

        if text_changed and visual_changed:
            changed.append(pg)
            reasons[pg] = f"text+visual(diff={grid_diff})"
        elif text_changed:
            changed.append(pg)
            reasons[pg] = "text"
        elif visual_changed:
            changed.append(pg)
            reasons[pg] = f"visual(diff={grid_diff})"

    return changed, reasons


def diff_against_index(parsed_pdf, current_index):
    cur_ad = current_index.get("aircraftData", {})
    cur_gf = current_index.get("groupedFins", {})
    new_ac = parsed_pdf["aircraft"]

    page_shifts = []
    fin_changes = []
    added_types = []
    removed_types = []

    for k in new_ac:
        if k not in cur_ad:
            added_types.append({"type": k, "pageNumber": new_ac[k]["pageNumber"], "fins": new_ac[k]["fins"]})
        else:
            if cur_ad[k]["pageNumber"] != new_ac[k]["pageNumber"]:
                page_shifts.append({
                    "type": k,
                    "oldPage": cur_ad[k]["pageNumber"],
                    "newPage": new_ac[k]["pageNumber"],
                })
            old_set = set(cur_gf.get(k, []))
            new_set = set(new_ac[k]["fins"])
            if old_set != new_set:
                fin_changes.append({
                    "type": k,
                    "added": sorted(new_set - old_set),
                    "removed": sorted(old_set - new_set),
                })

    for k in cur_ad:
        if k not in new_ac:
            removed_types.append({"type": k, "oldPage": cur_ad[k]["pageNumber"], "oldFins": cur_gf.get(k, [])})

    return {
        "addedTypes": added_types,
        "removedTypes": removed_types,
        "pageShifts": page_shifts,
        "finChanges": fin_changes,
    }


def cmd_inspect(args):
    pdf_path = Path(args.pdf).expanduser().resolve()
    repo_path = detect_repo_root(args.repo)
    if not pdf_path.exists():
        print(f"ERROR: PDF not found: {pdf_path}", file=sys.stderr)
        sys.exit(1)

    doc = fitz.open(str(pdf_path))
    parsed_pdf = parse_pdf_booklet(doc)

    current_index = {}
    index_path = repo_path / "index.html"
    if index_path.exists():
        current_index = parse_index_html(index_path)

    diff = diff_against_index(parsed_pdf, current_index)

    prev_doc = None
    diff_mode = "fingerprints+jpeg"
    if args.prev_pdf:
        prev_path = Path(args.prev_pdf).expanduser().resolve()
        if prev_path.exists():
            prev_doc = fitz.open(str(prev_path))
            diff_mode = f"prev-pdf ({prev_path.name})"

    fingerprints = None if prev_doc is not None else load_fingerprints(repo_path)
    if prev_doc is None and fingerprints is None:
        diff_mode = "jpeg-only (no page_fingerprints.json found)"

    changed_pages, reasons = detect_changed_pages(doc, repo_path, prev_doc=prev_doc, fingerprints=fingerprints)

    if args.json:
        print(json.dumps({
            "repo": str(repo_path),
            "pdf": str(pdf_path),
            "parsed": parsed_pdf,
            "currentBanner": current_index.get("lastUpdated", ""),
            "diffVsIndex": diff,
            "pageDiffMode": diff_mode,
            "changedPages": changed_pages,
            "changedPageReasons": reasons,
        }, indent=2, ensure_ascii=False))
        return

    print("=== GTO PDF INSPECTION ===")
    print(f"Repo:           {repo_path}")
    print(f"PDF:            {pdf_path.name}")
    print(f"Version:        {parsed_pdf['version'] or '(not detected)'}")
    print(f"Effective Date: {parsed_pdf['effectiveDateRaw'] or '(not detected)'}")
    print(f"PDF Pages:      {parsed_pdf['pageCount']} (Repo JPEGs: {len(list(repo_path.glob('PG*.jpeg')))})")
    print(f"Current Banner: {current_index.get('lastUpdated', '(none)')}")

    print("\n--- DIFF vs CURRENT index.html ---")
    if not any(diff.values()):
        print("  No aircraft/FIN/page differences vs current index.html (already up to date!)")
    else:
        for t in diff["addedTypes"]:
            print(f"  + NEW AIRCRAFT: {t['type']} (pg {t['pageNumber']}, FINs: {t['fins']})")
        for t in diff["removedTypes"]:
            print(f"  - REMOVED AIRCRAFT: {t['type']} (was pg {t['oldPage']})")
        for s in diff["pageShifts"]:
            print(f"  ~ PAGE SHIFT: {s['type']} ({s['oldPage']} -> {s['newPage']})")
        for c in diff["finChanges"]:
            print(f"  ~ FIN CHANGE: {c['type']} | +{c['added']} | -{c['removed']}")

    if parsed_pdf["unknownTitles"]:
        print("\n--- UNRECOGNIZED TITLES (CHECK MANUALLY!) ---")
        for u in parsed_pdf["unknownTitles"]:
            print(f"  Page {u['page']}: {u['title']}")

    print(f"\n--- PAGE DIFF [{diff_mode}] ({len(changed_pages)} pages) ---")
    if changed_pages:
        summary = ", ".join(f"{pg}({reasons[pg]})" for pg in changed_pages[:30])
        if len(changed_pages) > 30:
            summary += f" ... (+{len(changed_pages) - 30} more)"
        print(f"  Changed pages: {summary}")
    else:
        print("  No page image changes detected.")


def cmd_export_images(args):
    pdf_path = Path(args.pdf).expanduser().resolve()
    repo_path = detect_repo_root(args.repo)
    if not pdf_path.exists():
        print(f"ERROR: PDF not found: {pdf_path}", file=sys.stderr)
        sys.exit(1)
    repo_path.mkdir(parents=True, exist_ok=True)

    doc = fitz.open(str(pdf_path))
    parsed_pdf = parse_pdf_booklet(doc)
    total_pages = len(doc)

    prev_doc = None
    if args.prev_pdf:
        prev_path = Path(args.prev_pdf).expanduser().resolve()
        if prev_path.exists():
            prev_doc = fitz.open(str(prev_path))

    fingerprints = None if prev_doc is not None else load_fingerprints(repo_path)

    if args.force:
        target_pages = set(range(1, total_pages + 1))
        reasons = {pg: "force" for pg in target_pages}
    else:
        changed_list, reasons = detect_changed_pages(doc, repo_path, prev_doc=prev_doc, fingerprints=fingerprints)
        target_pages = set(changed_list)

    updated = []
    created = []
    unchanged = []

    for idx in range(total_pages):
        page_num = idx + 1
        out_path = repo_path / f"PG{page_num:04d}.jpeg"
        existed = out_path.exists()

        if page_num not in target_pages:
            unchanged.append(out_path.name)
            continue

        if not args.dry_run:
            img = render_page_rgb(doc, idx, args.width)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=args.quality, optimize=True)
            out_path.write_bytes(buf.getvalue())

        if existed:
            updated.append(out_path.name)
        else:
            created.append(out_path.name)

    removed = []
    for p in sorted(repo_path.glob("PG*.jpeg")):
        m = re.match(r"PG(\d+)\.jpeg$", p.name)
        if m and int(m.group(1)) > total_pages:
            if not args.dry_run:
                p.unlink()
            removed.append(p.name)

    if not args.dry_run and not args.no_update_fingerprints:
        fp_data = build_fingerprints(doc, parsed_pdf)
        fp_path = save_fingerprints(repo_path, fp_data)
    else:
        fp_path = None

    mode_tag = " [DRY RUN]" if args.dry_run else ""
    print(f"=== GTO JPEG EXPORT COMPLETE{mode_tag} ({total_pages} pages @ {args.width}px) ===")
    print(f"Created  ({len(created)}): {', '.join(created[:25])}{' ...' if len(created) > 25 else ''}")
    print(f"Updated  ({len(updated)}): {', '.join(updated[:30])}{' ...' if len(updated) > 30 else ''}")
    print(f"Unchanged({len(unchanged)})")
    print(f"Removed  ({len(removed)}): {', '.join(removed)}")
    if fp_path:
        print(f"Fingerprints updated: {fp_path}")


def cmd_init_fingerprints(args):
    pdf_path = Path(args.pdf).expanduser().resolve()
    repo_path = detect_repo_root(args.repo)
    if not pdf_path.exists():
        print(f"ERROR: PDF not found: {pdf_path}", file=sys.stderr)
        sys.exit(1)

    doc = fitz.open(str(pdf_path))
    parsed_pdf = parse_pdf_booklet(doc)
    fp_data = build_fingerprints(doc, parsed_pdf)
    fp_path = save_fingerprints(repo_path, fp_data)
    print(f"Initialized fingerprints for {parsed_pdf['version'] or 'unknown'} ({len(doc)} pages) -> {fp_path}")


def check_js_syntax(index_path: Path):
    html = index_path.read_text(encoding="utf-8")
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S | re.I)
    if not scripts:
        return True, "no <script> tags found"
    combined = "\n".join(scripts)

    node_bin = shutil.which("node")
    if node_bin:
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
            tf.write(combined)
            tmp_path = Path(tf.name)
        try:
            res = subprocess.run([node_bin, "--check", str(tmp_path)], capture_output=True, text=True)
            if res.returncode == 0:
                return True, "node --check OK"
            return False, f"node --check failed: {(res.stderr or res.stdout).strip()}"
        finally:
            tmp_path.unlink(missing_ok=True)

    return True, "node not installed (skipped JS syntax check)"


def cmd_verify(args):
    repo_path = detect_repo_root(args.repo)
    index_path = repo_path / "index.html"
    if not index_path.exists():
        print(f"ERROR: index.html not found in {repo_path}", file=sys.stderr)
        sys.exit(1)

    parsed = parse_index_html(index_path)
    ad = parsed["aircraftData"]
    gf = parsed["groupedFins"]
    errors = []

    for k in gf:
        if k not in ad:
            errors.append(f"groupedFins key '{k}' missing from aircraftData")
    for k in ad:
        if k not in gf:
            errors.append(f"aircraftData key '{k}' missing from groupedFins")

    seen = {}
    for ac_type, fins in gf.items():
        for fin in fins:
            if fin in seen:
                errors.append(f"Duplicate FIN {fin} in both '{seen[fin]}' and '{ac_type}'")
            seen[fin] = ac_type

    # Confirm FIN 238 Alt split consistency when present
    if "320 Dream Cabin Lite" in ad and "320 Dream Cabin Lite (Alt)" in ad:
        if ad["320 Dream Cabin Lite"]["pageNumber"] != ad["320 Dream Cabin Lite (Alt)"]["pageNumber"]:
            errors.append("320 Dream Cabin Lite and 320 Dream Cabin Lite (Alt) pageNumber mismatch")

    missing_imgs = set()
    for ac_type, fins in gf.items():
        if ac_type not in ad:
            continue
        base_pg = ad[ac_type]["pageNumber"]
        if fins:
            is_narrow = min(fins) < 700
        else:
            is_narrow = not any(w in ac_type for w in ("A330", "787", "777"))
        offsets = [0, 1] if is_narrow else list(range(12))
        for off in offsets:
            pg = base_pg + off
            fname = f"PG{pg:04d}.jpeg"
            if not (repo_path / fname).exists():
                missing_imgs.add(f"{fname} (for {ac_type})")

    if missing_imgs:
        for m in sorted(missing_imgs):
            errors.append(f"Missing image: {m}")

    js_ok, js_msg = check_js_syntax(index_path)
    if not js_ok:
        errors.append(js_msg)

    print(f"=== GTO VERIFY ({repo_path}) ===")
    print(f"Banner: {parsed['lastUpdated']}")
    print(f"Aircraft types: {len(ad)} | Total unique FINs: {len(seen)}")
    print(f"PG*.jpeg files on disk: {len(list(repo_path.glob('PG*.jpeg')))}")
    print(f"JS syntax check: {js_msg}")

    if errors:
        print("\nERRORS FOUND:")
        for e in errors:
            print(f"  - {e}")
        sys.exit(1)
    else:
        print("ALL CHECKS PASSED!")


def main():
    parser = argparse.ArgumentParser(description="GTO Booklet PDF Inspector, Diff Engine & Smart JPEG Exporter")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ins = sub.add_parser("inspect", help="Inspect new GTO PDF and auto-diff vs index.html + repo pages")
    p_ins.add_argument("pdf", help="Path to the new GTO PDF file")
    p_ins.add_argument("--repo", default="", help="Path to mytool repo (auto-detected by default)")
    p_ins.add_argument("--prev-pdf", default="", help="Optional previous GTO PDF for exact visual page diff")
    p_ins.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_ins.set_defaults(func=cmd_inspect)

    p_exp = sub.add_parser("export-images", help="Export changed PDF pages to PG0001.jpeg .. PG0XXX.jpeg")
    p_exp.add_argument("pdf", help="Path to the new GTO PDF file")
    p_exp.add_argument("--repo", default="", help="Path to mytool repo (auto-detected by default)")
    p_exp.add_argument("--prev-pdf", default="", help="Optional previous GTO PDF for exact visual diff")
    p_exp.add_argument("--width", type=int, default=3840, help="Target image width in pixels (default 3840)")
    p_exp.add_argument("--quality", type=int, default=82, help="JPEG quality 1-95 (default 82)")
    p_exp.add_argument("--force", action="store_true", help="Overwrite all pages even if unchanged")
    p_exp.add_argument("--dry-run", action="store_true", help="Show what would change without writing files")
    p_exp.add_argument("--no-update-fingerprints", action="store_true", help="Do not overwrite page_fingerprints.json")
    p_exp.set_defaults(func=cmd_export_images)

    p_fp = sub.add_parser("init-fingerprints", help="Initialize page_fingerprints.json from current PDF without exporting JPEGs")
    p_fp.add_argument("pdf", help="Path to the current GTO PDF matching the repo")
    p_fp.add_argument("--repo", default="", help="Path to mytool repo (auto-detected by default)")
    p_fp.set_defaults(func=cmd_init_fingerprints)

    p_ver = sub.add_parser("verify", help="Verify index.html datasets, JS syntax, and PG*.jpeg references")
    p_ver.add_argument("--repo", default="", help="Path to mytool repo (auto-detected by default)")
    p_ver.set_defaults(func=cmd_verify)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
