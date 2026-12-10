"""
Step 1 of the PDF translation pipeline.

Reads a PDF and extracts every text block/line with its exact position (bbox),
font, size and color, using PyMuPDF. Also classifies each block as:

  - "single": a one-line block (headings, labels, callouts)
  - "list":   a multi-line block whose lines are short/independent
              (bullet lists, tables of contents, spec-sheet rows, diagram labels)
  - "prose":  a multi-line block that is really a wrapped paragraph

A block whose first line is noticeably larger/bolder than the rest (a heading
glued to the paragraph below it, as PDFs often produce) is split into two
separate blocks so the heading can be translated/rendered on its own.

## Text baked into images (--ocr)

PyMuPDF's text extraction only sees real vector text objects. Text that's
part of an image - a screenshot, a scanned page, a photographed label, a
diagram exported as a flat picture - is invisible to it by default and
silently skipped, so it never gets translated. Passing --ocr scans every
sizeable image on every page with Tesseract OCR (via pytesseract) and adds
whatever readable text it finds as ordinary blocks, tagged with class
"image_text" so 5_rebuild.py knows to patch over the pixels directly
(ordinary redaction leaves image content untouched by design) instead of
redacting vector glyphs.

Requires, in addition to `pip install pytesseract`:
  - The Tesseract OCR engine itself (a separate binary, not a Python
    package): on Windows via `winget install UB-Mannheim.TesseractOCR` or
    the installer at https://github.com/UB-Mannheim/tesseract/wiki; on
    macOS `brew install tesseract`; on Linux `apt install tesseract-ocr`.
  - If the tesseract binary isn't on PATH, point pytesseract at it with
    --tesseract-cmd "C:\\Program Files\\Tesseract-OCR\\tesseract.exe" (a
    common default install location on Windows) or the equivalent path.
  - Extra language packs (--ocr-lang) if the source isn't English -
    Tesseract ships "eng" by default; others need their .traineddata
    file installed alongside it.

OCR is inherently less precise than reading a PDF's real text: it can
misread characters, and there's no real font/size to match, only an
estimate from the detected text height. --ocr-confidence (0-100, default
40) filters out low-confidence guesses - raise it if the OCR'd text in
extracted.json looks like noise, lower it if it's clearly missing real
text on an image-heavy page.

Output: extracted.json - the only input step 5 (rebuild) needs, besides the
original PDF and the translated chunk_<i>_out.json files from step 3.

Usage:
    python 1_extract.py "input.pdf" -o extracted.json
    python 1_extract.py "input.pdf" -o extracted.json --ocr --ocr-lang eng
"""
import argparse
import io
import json
import time

try:
    import pymupdf as fitz  # PyMuPDF >= 1.24.3; the old "fitz" name is deprecated
except ImportError:  # older PyMuPDF releases only ship the "fitz" module name
    import fitz


def classify(lines):
    if len(lines) <= 1:
        return "single"
    words_per_line = [len(l["text"].split()) for l in lines]
    avg_words = sum(words_per_line) / len(words_per_line)
    listy_markers = sum(
        1 for l in lines
        if ("•" in l["text"]
            or (l["text"].strip().endswith(tuple("0123456789")) and ".." in l["text"]))
    )
    if avg_words <= 10 and (listy_markers >= 1 or avg_words <= 6):
        return "list"
    return "prose"


def group_ocr_words_into_lines(ocr_data, min_confidence):
    """pytesseract's image_to_data gives one row per word, with a
    block/paragraph/line hierarchy that's usually right for a plain
    paragraph but is not reliable on tables and diagrams: with no visible
    grid to guide it, Tesseract will often lump words from two different
    table *columns*, or two different lines of a wrapped table *cell*,
    into the same nominal "line" if they happen to sit on a similar
    horizontal band. Trusting that blindly produces a "line" whose words
    are actually scattered across a wide area - and since font size gets
    estimated from that line's bbox height/width elsewhere, a wrongly
    merged line reads as one huge string of unrelated words rendered far
    too large, overlapping whatever real, correctly sized text is next to
    it (this was reproduced and confirmed on a synthetic multi-column
    table before writing this fix).

    So Tesseract's grouping is only a starting point here: each of its
    groups is re-split by actual word geometry, using the group's own
    median word height as the yardstick for what a plausible gap is -
    a vertical jump much bigger than one word's height means a different
    row/cell, and a horizontal gap much wider than one word's height
    (words are usually much narrower than one space-width apart) means a
    different column.
    """
    n = len(ocr_data["text"])
    words = []
    for i in range(n):
        word = ocr_data["text"][i].strip()
        try:
            conf = float(ocr_data["conf"][i])
        except (TypeError, ValueError):
            conf = -1.0
        if not word or conf < min_confidence:
            continue
        x, y, w, h = (ocr_data["left"][i], ocr_data["top"][i],
                      ocr_data["width"][i], ocr_data["height"][i])
        if h <= 0:
            continue
        key = (ocr_data["block_num"][i], ocr_data["par_num"][i], ocr_data["line_num"][i])
        words.append({"x": x, "y": y, "w": w, "h": h, "text": word, "key": key})
    if not words:
        return []

    heights = sorted(w["h"] for w in words)
    median_h = heights[len(heights) // 2]

    tess_groups = {}
    for w in words:
        tess_groups.setdefault(w["key"], []).append(w)

    clusters = []
    for group in tess_groups.values():
        group.sort(key=lambda w: w["x"])
        current = [group[0]]
        for prev, cur in zip(group, group[1:]):
            v_gap = abs((cur["y"] + cur["h"] / 2) - (prev["y"] + prev["h"] / 2))
            h_gap = cur["x"] - (prev["x"] + prev["w"])
            if v_gap > median_h * 0.6 or h_gap > median_h * 2.5:
                clusters.append(current)
                current = [cur]
            else:
                current.append(cur)
        clusters.append(current)

    lines = []
    for ws in clusters:
        ws.sort(key=lambda w: w["x"])
        text = " ".join(w["text"] for w in ws)
        x0 = min(w["x"] for w in ws)
        y0 = min(w["y"] for w in ws)
        x1 = max(w["x"] + w["w"] for w in ws)
        y1 = max(w["y"] + w["h"] for w in ws)
        ws_heights = sorted(w["h"] for w in ws)
        local_h = ws_heights[len(ws_heights) // 2]  # median word height, not the bbox
                                                     # height - robust against one stray
                                                     # tall/short glyph within the line
        if len(ws) >= 3:
            # 3+ words agreeing on a similar height is trustworthy signal
            # that this line's text really is a different size (a heading,
            # say) - use it as reported.
            line_height = local_h
        else:
            # A 1-2 word line has no such corroboration, and Tesseract has
            # been observed reporting an inflated per-word height for a
            # short line sitting next to a wrapped multi-line paragraph
            # (its own line-box metric leaking into the word box) - blend
            # toward the page's overall median so one such outlier can't
            # render several times too large and swallow its neighbors.
            line_height = (local_h + median_h) / 2
        lines.append({
            "pixel_bbox": (x0, y0, x1, y1),
            "text": text,
            "line_height": line_height,
        })
    lines.sort(key=lambda l: (l["pixel_bbox"][1], l["pixel_bbox"][0]))
    return lines


def measure_ink_height(pil_img, pixel_bbox, pad=3):
    """Measures a line's actual rendered text height directly from pixel
    ink extent, instead of trusting Tesseract's own per-word bounding box.
    That box has been observed reflecting the height of the whole
    enclosing Tesseract paragraph/line rather than that specific word's
    glyphs, especially near a wrapped multi-line cell - and critically,
    this inflation is a property of Tesseract's internal line metric, so
    multiple words sharing the same (bad) source line can all report the
    same wrong height and "corroborate" each other without actually being
    independent measurements.

    A naive tight bbox of all ink pixels isn't quite right either: it
    varies with *content*, not just font size - "Peyote" (with a
    descender on the "y") measures noticeably taller than "Mushrooms" (no
    descenders) at the identical point size, purely because one word
    happens to dip below the baseline and the other doesn't (confirmed by
    reproducing this exact pair as a synthetic test, both rendered at
    10pt). A per-row ink-density threshold relative to that word's OWN
    peak row doesn't fix this either: a short/sparse word has a lower
    peak, so the same 20%-of-peak cutoff becomes a lower ABSOLUTE bar and
    ends up counting a thin descender/ascender as "real" anyway (verified
    on the same pair - it narrowed the gap but didn't close it).

    What actually stayed stable across both test words: cumulative ink
    MASS. A descender/ascender is thin - it adds rows, but each one has
    little ink - so it barely moves the running total, while the dense
    x-height/cap-height body most of the word's letters sit in accounts
    for the bulk of the mass regardless of word length. So this measures
    the span between the row where cumulative ink first reaches 8% of the
    word's total, and where it reaches 92% - i.e. "where the middle 84% of
    the ink actually is" - which is far less sensitive to a couple of thin
    extension rows than any row-count threshold.

    Returns None (caller falls back to the Tesseract-based estimate) if
    the crop has too little contrast to threshold reliably, or contains no
    ink at all - both can happen on a noisy/blank crop."""
    x0, y0, x1, y1 = pixel_bbox
    img_w, img_h = pil_img.size
    cx0, cy0 = max(0, int(x0) - pad), max(0, int(y0) - pad)
    cx1, cy1 = min(img_w, int(x1) + pad), min(img_h, int(y1) + pad)
    if cx1 <= cx0 or cy1 <= cy0:
        return None
    gray = pil_img.crop((cx0, cy0, cx1, cy1)).convert("L")
    lo, hi = gray.getextrema()
    if hi - lo < 20:
        return None
    mask = gray.point(lambda p: 255 if p < (lo + hi) / 2 else 0)
    w, h = mask.size
    px = mask.load()
    row_counts = [sum(1 for x in range(w) if px[x, y]) for y in range(h)]
    total = sum(row_counts)
    if total == 0:
        return None
    lo_mass, hi_mass = total * 0.08, total * 0.92
    cum = 0
    y_top = y_bot = None
    for y, c in enumerate(row_counts):
        cum += c
        if y_top is None and cum >= lo_mass:
            y_top = y
        if cum >= hi_mass:
            y_bot = y
            break
    if y_top is None or y_bot is None or y_bot <= y_top:
        return None
    return y_bot - y_top + 1


def extract_image_text_ocr(doc, page, lang, min_confidence, tesseract_cmd=None, cache=None):
    """Finds text baked into raster images on one page via OCR. Returns
    blocks in the same shape 1_extract.py otherwise produces from vector
    text, tagged class="image_text" so 5_rebuild.py patches the pixels
    directly instead of using ordinary text redaction (which never
    touches image content, by design - it would leave the original text
    sitting untouched right under the translation).

    `cache` (a dict shared across pages) memoizes the OCR result per image
    xref, so an image repeated on many pages (a logo, a header banner) is
    only OCR'd once instead of once per page."""
    import pytesseract
    from PIL import Image

    if tesseract_cmd:
        pytesseract.pytesseract.tesseract_cmd = tesseract_cmd

    blocks = []
    for info in page.get_image_info(xrefs=True):
        xref = info.get("xref")
        bbox = info.get("bbox")
        if not xref or not bbox:
            continue
        rect = fitz.Rect(bbox)
        if rect.width < 20 or rect.height < 20:
            continue  # too small to plausibly hold readable text

        cached = cache.get(xref) if cache is not None else None
        if cached is None:
            try:
                raw = doc.extract_image(xref)
                pil_img = Image.open(io.BytesIO(raw["image"])).convert("RGB")
            except Exception:
                continue  # unsupported/corrupt image stream - skip, don't crash the run
            img_w, img_h = pil_img.size
            if img_w == 0 or img_h == 0:
                continue

            try:
                ocr_data = pytesseract.image_to_data(pil_img, lang=lang,
                                                      output_type=pytesseract.Output.DICT)
            except Exception as e:
                print(f"  ! OCR failed on an image on page {page.number + 1}: {e}")
                continue

            lines = group_ocr_words_into_lines(ocr_data, min_confidence)
            # pixel ink heights don't depend on where the image is placed,
            # only the pixel->point scale does, so they can be cached too
            ink_heights = [measure_ink_height(pil_img, line["pixel_bbox"]) for line in lines]
            cached = (img_w, img_h, lines, ink_heights)
            if cache is not None:
                cache[xref] = cached
        img_w, img_h, lines, ink_heights = cached

        sx, sy = rect.width / img_w, rect.height / img_h

        raw_sizes = []
        for line, ink_h in zip(lines, ink_heights):
            if ink_h is not None:
                # true pixel ink extent - calibrated against a known font
                # size on a synthetic test page (tight ink bbox undershoots
                # a font's nominal point size a bit, since point size
                # includes some built-in space above ascenders/below
                # descenders that isn't actual ink).
                raw_sizes.append(max(ink_h * sy * 1.9, 4.0))
            else:
                # fallback: median word height, not the line's own bbox
                # height - the bbox spans ascenders/descenders/multiple
                # words and is stretched by any leftover bad merge, so it
                # overstates size far more often than it understates it.
                raw_sizes.append(max(line["line_height"] * sy * 0.8, 4.0))

        # Real books are typographically uniform - a table/diagram is
        # almost always one body size plus maybe one heading size, not a
        # different size per word. But even the pixel-ink measurement
        # above still varies *within a single size* by which specific
        # letters a word has (verified on a synthetic set of 10pt words:
        # "Titi" vs "Item" swung ~35% from measurement noise alone, with
        # no actual size difference). A real size difference (a heading
        # vs body text) is a much bigger jump than that noise band, so
        # shrinking each line toward this image's OWN median - fully for
        # a small deviation (almost certainly noise), partially for a
        # large one (likely a real heading) - keeps genuine size
        # differences while erasing the letter-shape noise between lines
        # that are actually all the same size.
        sizes = list(raw_sizes)
        if len(sizes) >= 2:
            med = sorted(sizes)[len(sizes) // 2]
            if med > 0:
                for i, s in enumerate(sizes):
                    dev = abs(s - med) / med
                    if dev < 0.25:
                        sizes[i] = med
                    else:
                        shrink = 0.3 + 0.7 * min(1.0, (dev - 0.25) / 0.5)
                        sizes[i] = med + (s - med) * shrink

        for line, size in zip(lines, sizes):
            px0, py0, px1, py1 = line["pixel_bbox"]
            pdf_bbox = [rect.x0 + px0 * sx, rect.y0 + py0 * sy,
                        rect.x0 + px1 * sx, rect.y0 + py1 * sy]
            blocks.append({
                "bbox": pdf_bbox,
                "class": "image_text",
                "lines": [{
                    "bbox": pdf_bbox, "text": line["text"],
                    "spans": [{"font": "OCR", "size": round(size, 2), "color": 0,
                               "text": line["text"], "flags": 0}],
                }],
            })
    return blocks


def _line_style(line):
    """What makes a line visually a different kind of text: noticeably
    different size, whole line bold, whole line italic, or ALL CAPS / small
    caps (book attributions like "ALBERT HOFMANN" under a quote)."""
    spans = [sp for sp in line["spans"] if sp["text"].strip()]
    if not spans:
        return None
    # footnote markers (superscript) and the small letters of small caps
    # must not make a line look like "different size" text
    body = [sp for sp in spans if not sp["flags"] & 1] or spans
    size = max(body, key=lambda sp: len(sp["text"].strip()))["size"]
    if any(sp["size"] > size for sp in body):
        size = max(sp["size"] for sp in body)  # small caps: use the capitals' size
    bold = all((sp["flags"] & 16) or "Bold" in sp["font"] for sp in spans)
    italic = all((sp["flags"] & 2) or "Italic" in sp["font"] or "Oblique" in sp["font"]
                 for sp in spans)
    letters = [c for c in line["text"] if c.isalpha()]
    caps = len(letters) >= 4 and all(c.isupper() for c in letters)
    return {"size": size, "bold": bold, "italic": italic, "caps": caps}


def _same_style(a, b):
    if a is None or b is None:
        return True
    big, small = max(a["size"], b["size"]), min(a["size"], b["size"])
    if big >= small * 1.15 and big - small >= 0.8:
        return False
    return (a["bold"], a["italic"], a["caps"]) == (b["bold"], b["italic"], b["caps"])


def split_by_style(raw_lines):
    """PDFs often glue visually separate things into one text block: a bold
    heading and the paragraph under it ("Drug Culture" + body text), or a
    quotation and its ALL-CAPS attribution, book title and year. Kept
    together they get translated as ONE sentence (the heading/attribution
    is merged into the prose or dropped by the translator) and drawn in a
    single style. So a block is split wherever the line style changes."""
    groups = [[raw_lines[0]]]
    prev = _line_style(raw_lines[0])
    for line in raw_lines[1:]:
        st = _line_style(line)
        if _same_style(prev, st):
            groups[-1].append(line)
        else:
            groups.append([line])
        if st is not None:
            prev = st
    return groups


def line_size(line):
    sizes = [sp["size"] for sp in line["spans"]] if line["spans"] else [8]
    return sum(sizes) / len(sizes)


def extract(pdf_path, ocr=False, ocr_lang="eng", ocr_confidence=40, tesseract_cmd=None):
    doc = fitz.open(pdf_path)
    pages_data = []
    ocr_image_count = 0
    ocr_text_blocks = 0
    candidate_pages = []  # pages with images but little/no vector text - OCR candidates
    total_pages = len(doc)
    t_start = time.time()
    ocr_cache = {}

    for pno, page in enumerate(doc):
        # OCR (when on) does most of the work here and is the slow part -
        # a page with several images can take a few seconds by itself, so
        # this is worth reporting per page rather than only at the end.
        print(f"  página {pno + 1}/{total_pages}", end="\r")
        d = page.get_text("dict")
        blocks_out = []
        bi_counter = 0
        vector_char_count = 0

        for b in d["blocks"]:
            if b.get("type", 0) != 0:
                continue  # real text handled below; images are read separately (see --ocr)

            raw_lines = []
            for line in b["lines"]:
                line_text = "".join(sp["text"] for sp in line["spans"])
                if line_text.strip() == "":
                    continue
                ldir = line.get("dir", (1, 0))
                if abs(ldir[0] - 1) > 0.01 or abs(ldir[1]) > 0.01:
                    # rotated / vertical text (table headers, spine labels):
                    # it can't be redrawn rotated, so it is left untouched
                    continue
                spans_info = [
                    {"font": sp["font"], "size": round(sp["size"], 2),
                     "color": sp["color"], "text": sp["text"], "flags": sp["flags"]}
                    for sp in line["spans"]
                ]
                # baseline of the line's main (non-superscript) text: lets the
                # rebuild erase exactly this line - erasing the whole bbox
                # also wipes the top of the line below in tight layouts - and
                # put the translation on the same baseline
                body = [sp for sp in line["spans"] if sp["text"].strip() and not sp["flags"] & 1] \
                    or [sp for sp in line["spans"] if sp["text"].strip()]
                main = max(body, key=lambda sp: len(sp["text"]))
                raw_lines.append({
                    "bbox": list(line["bbox"]), "text": line_text,
                    "spans": spans_info, "size": line_size(line),
                    "baseline": round(main["origin"][1], 2), "base_size": round(main["size"], 2),
                })
                vector_char_count += len(line_text)
            if not raw_lines:
                continue

            groups = split_by_style(raw_lines)

            for g in groups:
                if not g:
                    continue
                xs0 = min(l["bbox"][0] for l in g)
                ys0 = min(l["bbox"][1] for l in g)
                xs1 = max(l["bbox"][2] for l in g)
                ys1 = max(l["bbox"][3] for l in g)
                blocks_out.append({
                    "block_id": bi_counter,
                    "bbox": [xs0, ys0, xs1, ys1],
                    "class": classify(g),
                    "lines": [{"bbox": l["bbox"], "text": l["text"], "spans": l["spans"],
                               "baseline": l["baseline"], "base_size": l["base_size"]} for l in g],
                })
                bi_counter += 1

        images_here = page.get_images(full=True)
        if ocr and images_here:
            ocr_blocks = extract_image_text_ocr(doc, page, ocr_lang, ocr_confidence,
                                                tesseract_cmd, cache=ocr_cache)
            for ob in ocr_blocks:
                ob["block_id"] = bi_counter
                blocks_out.append(ob)
                bi_counter += 1
            ocr_image_count += len(images_here)
            ocr_text_blocks += len(ocr_blocks)
        elif images_here and vector_char_count < 20:
            candidate_pages.append(pno + 1)

        pages_data.append({"page": pno + 1, "rect": list(page.rect), "blocks": blocks_out})

    print(f"  {total_pages}/{total_pages} páginas processadas "
          f"({time.time() - t_start:.1f}s)")

    if ocr:
        print(f"OCR: scanned images on every page, found {ocr_text_blocks} "
              f"text line(s) across {len(doc)} page(s)")
    elif candidate_pages:
        shown = candidate_pages[:10]
        more = f" (+{len(candidate_pages) - 10} more)" if len(candidate_pages) > 10 else ""
        print(f"Note: page(s) {shown}{more} have images and almost no extractable "
              f"text - if they contain text (scans, screenshots, photographed "
              f"labels), re-run with --ocr to also translate that text. Skipping "
              f"this note is fine if those images are purely decorative.")

    return pages_data


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pdf", help="Path to the source PDF or EPUB")
    ap.add_argument("-o", "--out", default="extracted.json", help="Output JSON path")
    ap.add_argument("--ocr", action="store_true",
                     help="Also scan every sizeable image for baked-in text via Tesseract OCR "
                          "(requires 'pip install pytesseract' AND the Tesseract binary - see "
                          "the module docstring above for install links). Without this flag, "
                          "text inside images is silently skipped, same as before.")
    ap.add_argument("--ocr-lang", default="eng",
                     help="Tesseract language code(s) for OCR, e.g. 'eng', 'por', 'eng+por' "
                          "(default: eng). Each needs its .traineddata file installed.")
    ap.add_argument("--ocr-confidence", type=float, default=40,
                     help="Minimum OCR confidence 0-100 to keep a detected word (default: 40). "
                          "Raise if extracted.json's image_text blocks look like noise; lower "
                          "if real text on an image is being missed.")
    ap.add_argument("--tesseract-cmd", default=None,
                     help="Full path to the tesseract executable, if it's not on PATH "
                          "(e.g. 'C:\\Program Files\\Tesseract-OCR\\tesseract.exe').")
    args = ap.parse_args()

    if args.ocr:
        try:
            import pytesseract  # noqa: F401
        except ImportError:
            raise SystemExit(
                "--ocr requires the pytesseract package: pip install pytesseract\n"
                "It also requires the separate Tesseract OCR engine binary - see the "
                "module docstring at the top of this file for install instructions."
            )

    if args.pdf.lower().endswith(".epub"):
        # EPUB: text comes straight from the book's XHTML (see epub_support.py)
        from epub_support import extract_epub
        if args.ocr:
            print("Note: --ocr is ignored for EPUB files")
        pages_data = extract_epub(args.pdf)
    else:
        pages_data = extract(args.pdf, ocr=args.ocr, ocr_lang=args.ocr_lang,
                              ocr_confidence=args.ocr_confidence, tesseract_cmd=args.tesseract_cmd)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(pages_data, f, ensure_ascii=False)

    total_blocks = sum(len(p["blocks"]) for p in pages_data)
    print(f"{len(pages_data)} pages, {total_blocks} blocks -> {args.out}")
