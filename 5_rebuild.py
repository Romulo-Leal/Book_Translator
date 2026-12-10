"""
Step 5 of the PDF translation pipeline.

Reads extracted.json (step 1) + the translated chunk_<i>_out.json files
(step 3, or filled in by hand / an LLM per TRANSLATION_INSTRUCTIONS.md) and rebuilds the PDF: for every text
block/line it redacts the original glyphs - WITHOUT touching images or
vector drawings - and re-inserts the translated text at the same position,
auto-shrinking the font and, only if truly necessary, wrapping onto more
lines or nudging into the surrounding whitespace so nothing gets silently
dropped or overlaps its neighbors.

Layout-fidelity techniques used (see README.md for the story behind each):
  - Per-line baseline placement (not a fitted textbox) for single-line
    items, so tightly stacked rows (TOC entries, spec tables) can't
    overlap or vanish the way a box-fit call can.
  - "Container" detection: simple rectangle borders drawn on the page
    (boxes around notices, tables, diagrams) are found and used as hard
    clipping bounds so translated text never spills across a border.
  - "Obstacle" detection: other text lines/blocks AND vector drawings
    (diagrams, illustrations) below/right of a line cap how far it may
    grow, computed per line (not just per block) so a label sharing a
    block with its value column can't run into that value.
  - Exact text widths (fitz.Font.text_length - fitz.get_text_length
    measures accented letters at half their width).
  - Each line is erased through a thin band across its letters, not its
    whole bbox: line boxes overlap in tight layouts, and erasing a full box
    also deleted the top of the next line.
  - Clickable links (index entries, cross references) are put back after
    redaction removed them; bookmarks keep their targets and get translated
    titles.
  - ASCII-safe substitutes for punctuation the built-in Base14 fonts
    render as a placeholder dot despite reporting a glyph (curly quotes,
    em/en dash, ellipsis, bullet, trademark sign, musical flat/sharp).
  - Automatic ghost-text detection. Some documents render title/cover text
    (or other spots) through a blend mode or soft-shadow effect that
    ordinary redaction can't fully strip - the original stays visible
    underneath the translated text drawn on top of it. This doesn't happen
    on every document, or even every page of one, so instead of requiring
    you to find and list the affected pages, the rebuild checks every
    redacted spot right after redacting: if it still yields extractable
    text, the redaction silently failed there, and that spot is patched
    with a background-color-matched gradient (sampled from the page
    itself) and redacted again before anything new is drawn on it.
    --patch-page N still exists to force this on a specific page even if
    the check doesn't trigger (e.g. a non-text ghost artifact).

For an .epub source, see epub_support.py (no layout work is needed there).

Usage:
    python 5_rebuild.py source.pdf extracted.json chunks/ -o translated.pdf
    python 5_rebuild.py source.pdf extracted.json chunks/ -o translated.pdf --patch-page 1
    python 5_rebuild.py book.epub extracted.json chunks/ -o translated.epub --lang pt-BR
"""
import argparse
import glob
import json
import os
import time
import unicodedata

try:
    import pymupdf as fitz  # PyMuPDF >= 1.24.3; the old "fitz" name is deprecated
except ImportError:  # older PyMuPDF releases only ship the "fitz" module name
    import fitz


def color_tuple(c):
    r = ((c >> 16) & 255) / 255.0
    g = ((c >> 8) & 255) / 255.0
    b = (c & 255) / 255.0
    return (r, g, b)


SERIF_HINTS = ("Times", "Serif", "Roman", "Georgia", "Garamond", "Minion", "Palatino",
               "Cambria", "Book", "Baskerville", "Caslon", "Bodoni", "Didot", "Century",
               "Charter", "Utopia", "Merriweather", "Gentium", "Cochin", "Plantin")
SANS_HINTS = ("Sans", "Arial", "Helvetica", "Verdana", "Calibri", "Tahoma", "Gothic", "Grotesk")
MONO_HINTS = ("Mono", "Courier", "Consolas", "Code")


def font_for(fontname, flags):
    """Closest built-in (Base14) font for a span. PyMuPDF's span flags carry
    the font's own serif (4) / monospace (8) / bold (16) / italic (2) bits,
    which are more reliable than the name alone ("LiberationSerif" used to be
    drawn as Helvetica because only "Times" in the name was recognized)."""
    bold = bool(flags & 16) or any(k in fontname for k in ("Bold", "Heavy", "Black", "Semibold"))
    italic = bool(flags & 2) or any(k in fontname for k in ("Italic", "Ital", "Oblique"))
    if bool(flags & 8) or any(k in fontname for k in MONO_HINTS):
        return "cobi" if bold and italic else "cobo" if bold else "coit" if italic else "cour"
    sans_name = any(k in fontname for k in SANS_HINTS)
    serif = any(k in fontname for k in SERIF_HINTS) or (bool(flags & 4) and not sans_name)
    if serif:
        return "tibi" if bold and italic else "tibo" if bold else "tiit" if italic else "tiro"
    return "hebi" if bold and italic else "hebo" if bold else "heit" if italic else "helv"


def dominant_span(line):
    spans = line["spans"]
    if not spans:
        return {"font": "ArialMT", "size": 8, "color": 0, "flags": 0}
    return max(spans, key=lambda s: len(s["text"]))


def dominant_style(lines):
    """Font/size/color/flags covering the most characters across a whole
    block (so a paragraph whose first word is italic isn't drawn all-italic)."""
    weight, sizes = {}, {}
    for line in lines:
        for sp in line["spans"]:
            if sp.get("flags", 0) & 1 or not sp["text"].strip():
                continue  # superscript footnote markers don't define the style
            n = len(sp["text"].strip())
            key = (sp["font"], sp.get("flags", 0), sp["color"])
            weight[key] = weight.get(key, 0) + n
            # size is decided by letters only, so the digits/brackets of a
            # small-caps line like "(BRINTON 1887)" don't make it look big
            letters = sum(c.isalpha() for c in sp["text"])
            sizes[sp["size"]] = sizes.get(sp["size"], 0) + (letters or 0.1 * n)
    if not weight:
        sp = dominant_span(lines[0]) if lines else {}
        return {"font": sp.get("font", "ArialMT"), "size": sp.get("size", 8),
                "color": sp.get("color", 0), "flags": sp.get("flags", 0)}
    font, flags, color = max(weight, key=weight.get)
    size = max(sizes, key=sizes.get)
    return {"font": font, "flags": flags, "size": size, "color": color}


def line_baseline(line):
    """(baseline y, font size) of a line - recorded by 1_extract.py, or
    estimated from the bbox for extracted.json files made before that."""
    b, s = line.get("baseline"), line.get("base_size")
    if b is None or not s:
        y0, y1 = line["bbox"][1], line["bbox"][3]
        h = max(0.1, y1 - y0)
        b, s = y0 + 0.78 * h, h / 1.37
    return b, s


def erase_rect(line):
    """The area to redact for one line. MuPDF removes every character whose
    (font-height) box touches the redaction, and line boxes overlap their
    neighbours in tight layouts - redacting the whole bbox used to wipe the
    top of the NEXT line as well, which then vanished whenever that line was
    not redrawn (left untranslated, a number, a name kept as is). A thin band
    across the middle of the letters removes exactly this line."""
    x0, _y0, x1, _y1 = line["bbox"]
    b, s = line_baseline(line)
    return fitz.Rect(x0 + 0.3, b - 0.6 * s, max(x0 + 0.6, x1 - 0.3), b - 0.2 * s)


def glyph_rect(core):
    """Full letter height (ascenders to descenders) around an erase_rect()
    band - what a ghost patch must cover."""
    s = core.height / 0.4
    b = core.y1 + 0.2 * s
    return fitz.Rect(core.x0 - 0.3, b - 0.95 * s, core.x1 + 0.3, b + 0.25 * s)


def line_pitch(lines, size):
    """Original distance between consecutive lines, as a multiple of the font
    size, so the translated paragraph keeps the same line spacing."""
    tops = sorted(l["bbox"][1] for l in lines)
    gaps = sorted(b - a for a, b in zip(tops, tops[1:]) if b - a > 0.3 * size)
    if not gaps or size <= 0:
        return DEFAULT_LINE_HEIGHT
    lh = gaps[len(gaps) // 2] / size
    return min(max(lh, 1.0), 1.6)


# PyMuPDF's built-in Base14 fonts silently render these as a dot/placeholder
# glyph even though has_glyph() reports a mapping, so swap in ASCII-safe forms.
SANITIZE = {
    "‘": "'", "’": "'", "“": '"', "”": '"',
    "–": "-", "—": "-", "…": "...", "•": "-",
    "™": "TM", " ": " ", " ": " ", "♭": "b", "♯": "#",
    "​": "", "‌": "", "‍": "", "﻿": "",
}


def sanitize(text):
    if not isinstance(text, str):
        return ""
    for k, v in SANITIZE.items():
        if k in text:
            text = text.replace(k, v)
    # The Base14 fonts only cover Latin-1. Anything beyond that (e.g. the
    # "≥" sign, Polish/Czech letters, typographic symbols the table above
    # doesn't list) would render as a placeholder dot - fall back to its
    # closest ASCII form when one exists, else "?" so the gap is visible.
    if any(ord(ch) > 255 for ch in text):
        out = []
        for ch in text:
            if ord(ch) <= 255:
                out.append(ch)
                continue
            base = unicodedata.normalize("NFKD", ch).encode("latin-1", "ignore").decode("latin-1")
            out.append(base if base else "?")
        text = "".join(out)
    return text


DEFAULT_LINE_HEIGHT = 1.2
# insert_textbox needs n * lineheight * size for n lines PLUS about 0.33 *
# size of slack for the last line's descender (measured), or it refuses to
# draw anything at all.
TEXTBOX_SLACK = 0.36
# fitz.get_text_length() measures accented characters (ã, ç, é, ...) at HALF
# their real width, so Portuguese text was measured far too narrow and could
# run past the column or page edge. fitz.Font(...).text_length() measures
# exactly what insert_text draws; a tiny pad covers rounding.
WIDTH_FUDGE = 1.01
_FONTS = {}


def text_width(text, fontname, fontsize):
    font = _FONTS.get(fontname)
    if font is None:
        font = _FONTS[fontname] = fitz.Font(fontname)
    return font.text_length(text, fontsize=fontsize) * WIDTH_FUDGE


def wrap_lines(text, fontname, fontsize, width):
    words = text.split()
    if not words:
        return 0
    lines = 1
    cur = ""
    curw = 0.0
    space_w = text_width(" ", fontname, fontsize)
    for w in words:
        ww = text_width(w, fontname, fontsize)
        if not cur:
            cur, curw = w, ww
            continue
        if curw + space_w + ww <= width:
            cur += " " + w
            curw += space_w + ww
        else:
            lines += 1
            cur, curw = w, ww
    return lines


def needed_height(text, fontname, fontsize, width, lineheight=DEFAULT_LINE_HEIGHT):
    n = wrap_lines(text, fontname, fontsize, width)
    return fontsize * (n * lineheight + TEXTBOX_SLACK) + 0.5


def overlaps(a, b, margin=2.0):
    return a[0] < b[1] + margin and b[0] < a[1] + margin


def get_containers(page):
    """Simple rectangle borders (notice boxes, tables, diagram frames)."""
    conts = []
    for d in page.get_drawings():
        items = d.get("items", [])
        if len(items) > 2:
            continue
        r = d.get("rect")
        if r is None:
            continue
        r = fitz.Rect(r)
        if r.width > 12 and r.height > 12:
            conts.append(r)
    return conts


def find_container(containers, bbox, tol=1.0):
    r = fitz.Rect(bbox)
    best, best_area = None, None
    for c in containers:
        if c.x0 - tol <= r.x0 and c.y0 - tol <= r.y0 and c.x1 + tol >= r.x1 and c.y1 + tol >= r.y1:
            area = c.width * c.height
            if best_area is None or area < best_area:
                best, best_area = c, area
    return best


def get_drawing_rects(page):
    """Any sizeable vector drawing (illustrations, diagrams) - used as an
    obstacle so translated text never grows over one."""
    rects = []
    for d in page.get_drawings():
        r = d.get("rect")
        if r is None:
            continue
        r = fitz.Rect(r)
        if r.width > 15 and r.height > 15:
            rects.append(r)
    return rects


def get_image_rects(page):
    """Bounding boxes of images placed on the page - like get_drawing_rects,
    but for raster images specifically, since page.get_drawings() doesn't
    include them."""
    rects = []
    for info in page.get_image_info():
        r = info.get("bbox")
        if r is None:
            continue
        r = fitz.Rect(r)
        if r.width > 8 and r.height > 8:
            rects.append(r)
    return rects


def adjacent_to_protected(rect, protected, margin=0.5):
    """True if a protected image/drawing sits right next to `rect` without
    overlapping it - the case the padding in patch_rects_gradient must not
    bleed into. Deliberately NOT triggered by a protected rect that already
    overlaps `rect` itself (e.g. a decorative glow/shadow image sitting
    directly behind a title, which is a common source of the ghost-text
    effect, not something to protect - the translated text is about to be
    drawn right there regardless, ghost or not)."""
    for p in protected:
        already_overlapping = (overlaps((rect.x0, rect.x1), (p.x0, p.x1), 0.0)
                                and overlaps((rect.y0, rect.y1), (p.y0, p.y1), 0.0))
        if already_overlapping:
            continue
        if (overlaps((rect.x0, rect.x1), (p.x0, p.x1), margin)
                and overlaps((rect.y0, rect.y1), (p.y0, p.y1), margin)):
            return True
    return False


def pixel_variance(page, rect, scale=3):
    """Standard deviation of one color channel across the rendered rect.
    A cleanly redacted, uniform-background spot measures ~0; leftover
    text-like edges (real or a blend-mode ghost that redaction can't touch
    at the text-object level) measure much higher."""
    if rect.width < 0.5 or rect.height < 0.5:
        return 0.0
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=rect)
    samples = pix.samples
    n = pix.n
    if not samples:
        return 0.0
    vals = samples[0::n]
    mean = sum(vals) / len(vals)
    return (sum((v - mean) ** 2 for v in vals) / len(vals)) ** 0.5


def patch_rects_gradient(page, rects, page_bottom, protected=()):
    """Paints an opaque, background-color-matched vertical gradient over
    each rect (sampled from the page just above/below it), hiding whatever
    is there for good regardless of *why* it's still visible - covering a
    redaction failure works the same as covering a soft-shadow blend
    effect that was never real removable text in the first place.

    `protected` (images/diagrams) is never painted over: normally the
    patch is padded a few points past the rect on every side to fully
    cover a blur that extends past the tight text bbox, but that padding
    is dropped on any side where it would reach into a real image or
    drawing, so a ghost sitting right next to a diagram can't eat into it."""
    pre_pix = page.get_pixmap(matrix=fitz.Matrix(4, 4))

    def median_color(xs, ys, scale=4):
        """Median color across the given pixel-space coordinate ranges -
        a strip, not one point sample. A single pixel taken right next to
        a patch can easily land on a neighboring glyph's ink instead of
        the real background, painting a visible dark box instead of
        blending in. The background occupies most of a strip's area even
        when text sits nearby, so the median is robust to a minority of
        dark ink pixels in the sample."""
        sx0 = min(max(int(xs[0] * scale), 0), pre_pix.width - 1)
        sx1 = min(max(int(xs[1] * scale), 0), pre_pix.width - 1)
        sy0 = min(max(int(ys[0] * scale), 0), pre_pix.height - 1)
        sy1 = min(max(int(ys[1] * scale), 0), pre_pix.height - 1)
        if sx1 <= sx0:
            sx1 = sx0 + 1
        if sy1 <= sy0:
            sy1 = sy0 + 1
        xstep = max(1, (sx1 - sx0) // 40)
        ystep = max(1, (sy1 - sy0) // 40)
        rs, gs, bs = [], [], []
        for sy in range(sy0, sy1, ystep):
            for sx in range(sx0, sx1, xstep):
                p = pre_pix.pixel(sx, sy)
                rs.append(p[0])
                gs.append(p[1])
                bs.append(p[2])
        rs.sort()
        gs.sort()
        bs.sort()
        mid = len(rs) // 2
        return (rs[mid] / 255.0, gs[mid] / 255.0, bs[mid] / 255.0)

    def safe_edge_color(patch, y_pt):
        """A strip directly above/below the patch is the natural place to
        sample from, but fails on tightly-packed multi-line content (a
        wrapped table cell, a dense diagram list) where the next line
        sits only a few points away - even the median across that strip's
        width ends up dominated by that neighboring line's ink, not the
        true background. The area beside the patch, at the same rows,
        usually still has real background regardless of how tight the
        line spacing is above/below, so this also samples left and right
        of the patch and keeps whichever candidate is lightest overall -
        the background is reliably lighter than text in these documents,
        so a contaminated (darker) direction just loses to a clean one."""
        y0, y1 = max(y_pt - 1.5, 0), y_pt + 1.5
        candidates = [median_color((patch.x0, patch.x1), (y0, y1))]
        for x0, x1 in ((max(patch.x0 - 4, 0), max(patch.x0 - 1, 0)),
                       (patch.x1 + 1, patch.x1 + 4)):
            candidates.append(median_color((x0, x1), (patch.y0, patch.y1)))
        return max(candidates, key=sum)

    for r in rects:
        pad_l = pad_t = pad_r = pad_b = 3.0
        for p in protected:
            if not overlaps((r.y0 - pad_t, r.y1 + pad_b), (p.y0, p.y1)):
                continue
            if p.x1 <= r.x0:
                pad_l = min(pad_l, max(0.0, r.x0 - p.x1))
            if p.x0 >= r.x1:
                pad_r = min(pad_r, max(0.0, p.x0 - r.x1))
            if not overlaps((r.x0 - pad_l, r.x1 + pad_r), (p.x0, p.x1)):
                continue
            if p.y1 <= r.y0:
                pad_t = min(pad_t, max(0.0, r.y0 - p.y1))
            if p.y0 >= r.y1:
                pad_b = min(pad_b, max(0.0, p.y0 - r.y1))

        patch = fitz.Rect(r.x0 - pad_l, r.y0 - pad_t, r.x1 + pad_r, r.y1 + pad_b)
        top_color = safe_edge_color(patch, max(patch.y0 - 2, 0))
        bot_color = safe_edge_color(patch, min(patch.y1 + 2, page_bottom - 0.5))
        strips = 14
        for i in range(strips):
            t0, t1 = i / strips, (i + 1) / strips
            y0 = patch.y0 + t0 * patch.height
            y1 = patch.y0 + t1 * patch.height
            tm = (t0 + t1) / 2.0
            col = tuple(top_color[k] + (bot_color[k] - top_color[k]) * tm for k in range(3))
            page.draw_rect(fitz.Rect(patch.x0, y0 - 0.3, patch.x1, y1 + 0.3),
                            color=None, fill=col, overlay=True)


def load_translations(chunks_dir):
    translations = {}
    for path in sorted(glob.glob(os.path.join(chunks_dir, "chunk_*_out.json"))):
        # Skip leftovers from an earlier run with a different chunk count:
        # their page/block keys could otherwise overwrite current translations.
        if not os.path.exists(path.replace("_out.json", "_in.json")):
            print(f"  skipping {path} (no matching _in.json - left over from an older run?)")
            continue
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        for u in d["units"]:
            translations[(u["page"], u["block_id"])] = u
    return translations


def load_text_map(chunks_dir):
    """source text -> translated text, for translating the PDF's bookmarks
    (outline) with the same translations used on the pages."""
    tmap = {}
    for in_path in glob.glob(os.path.join(chunks_dir, "chunk_*_in.json")):
        out_path = in_path.replace("_in.json", "_out.json")
        if not os.path.exists(out_path):
            continue
        try:
            with open(in_path, encoding="utf-8") as f:
                din = json.load(f)
            with open(out_path, encoding="utf-8") as f:
                outs = {(u["page"], u["block_id"]): u for u in json.load(f)["units"]}
        except (ValueError, KeyError):
            continue
        for u in din["units"]:
            o = outs.get((u["page"], u["block_id"]))
            if not o:
                continue
            if u["class"] == "prose":
                if isinstance(o.get("translation"), str) and not o.get("untranslated"):
                    tmap.setdefault(_norm(u["text"]), o["translation"])
            else:
                tr = o.get("translations") or []
                for i, ln in enumerate(u["lines"]):
                    if i < len(tr) and isinstance(tr[i], str) and tr[i].strip():
                        tmap.setdefault(_norm(ln["text"]), tr[i])
    return tmap


def _norm(text):
    return " ".join(text.split()).casefold()


def save_links(doc):
    """Every clickable link (table of contents entries, cross references,
    web links), per page. Redaction deletes the links lying under the text
    it removes, so they are put back after the page is rebuilt."""
    return {pno: page.get_links() for pno, page in enumerate(doc)}


def restore_links(doc, saved):
    restored = 0
    for pno, links in saved.items():
        if not links:
            continue
        page = doc[pno]
        current = {(round(l["from"].x0), round(l["from"].y0), round(l["from"].x1), round(l["from"].y1))
                   for l in page.get_links()}
        for link in links:
            r = link["from"]
            if (round(r.x0), round(r.y0), round(r.x1), round(r.y1)) in current:
                continue
            link = {k: v for k, v in link.items() if k not in ("xref", "id")}
            try:
                page.insert_link(link)
                restored += 1
            except Exception as e:
                print(f"\n  ! page {pno + 1}: could not restore a link ({e})")
    return restored


def translate_outline(doc, tmap):
    """Bookmarks keep their targets; their titles are translated when the
    same text was translated on the pages (e.g. chapter headings)."""
    toc = doc.get_toc(simple=False)
    if not toc:
        return 0, 0
    changed = 0
    for entry in toc:
        new = tmap.get(_norm(entry[1]))
        if new and new.strip() and new.strip() != entry[1].strip():
            entry[1] = " ".join(new.split())
            changed += 1
    if changed:
        doc.set_toc(toc)
    return changed, len(toc)


class MismatchError(Exception):
    pass


def check_matches_source(pages_data, doc, extracted_path, src_pdf):
    """extracted.json is just page/bbox/text data with no link back to the
    PDF it came from, and this script trusts pages_data[i] belongs to
    doc[i] without checking. If extracted.json was regenerated for a
    *different* PDF in between (very easy to do if you reuse the same
    output filename across projects), that trust is misplaced: every page
    gets redacted and overlaid using some other document's coordinates and
    text, and because it's the same file format, nothing raises an error —
    it just silently produces a corrupted-looking PDF. Catch that here
    instead, with a message that names the actual mismatch.
    """
    if len(pages_data) != len(doc):
        raise MismatchError(
            f"{extracted_path} has {len(pages_data)} page(s) but {src_pdf} has "
            f"{len(doc)}. This almost always means extracted.json belongs to a "
            f"different document (e.g. it was regenerated for another PDF using "
            f"the same output filename). Re-run 1_extract.py on {src_pdf} into "
            f"a fresh path — ideally a project-specific one, e.g. "
            f"'-o mydoc/extracted.json' — before rebuilding."
        )
    first_rect = pages_data[0]["rect"]
    actual_rect = [doc[0].rect.x0, doc[0].rect.y0, doc[0].rect.x1, doc[0].rect.y1]
    if any(abs(a - b) > 1.0 for a, b in zip(first_rect, actual_rect)):
        raise MismatchError(
            f"{extracted_path}'s page 1 is {first_rect} but {src_pdf}'s page 1 "
            f"is {actual_rect}. This strongly suggests extracted.json was built "
            f"from a different PDF. Re-run 1_extract.py on {src_pdf} into a "
            f"fresh, project-specific path before rebuilding."
        )


def rebuild(src_pdf, extracted_path, chunks_dir, out_path, patch_pages=()):
    with open(extracted_path, encoding="utf-8") as f:
        pages_data = json.load(f)
    translations = load_translations(chunks_dir)

    doc = fitz.open(src_pdf)
    check_matches_source(pages_data, doc, extracted_path, src_pdf)
    total_pages = len(doc)
    t_start = time.time()

    saved_links = save_links(doc)

    for pno, page in enumerate(doc):
        # the ghost-detection re-render (pixel_variance) and gradient
        # patches are real per-page rendering work, not instant - worth
        # reporting progress rather than only "saved ..." at the very end.
        print(f"  página {pno + 1}/{total_pages}", end="\r")
        pdata = pages_data[pno]
        blocks = pdata["blocks"]
        page_bottom = pdata["rect"][3]
        page_right = pdata["rect"][2]
        containers = get_containers(page)
        drawing_rects = get_drawing_rects(page)
        image_rects = get_image_rects(page)
        protected_rects = drawing_rects + image_rects

        plan = []
        redact_rects = []
        image_patch_rects = []  # class "image_text": pixels, not vector glyphs

        for blk in blocks:
            key = (pdata["page"], blk["block_id"])
            tr = translations.get(key)
            if tr is None:
                continue
            if blk["class"] == "prose":
                text = sanitize(tr.get("translation"))
                if not text.strip():
                    continue
                redact_rects.extend(erase_rect(l) for l in blk["lines"])
                dom = dominant_style(blk["lines"])
                plan.append({
                    "type": "prose", "bbox": blk["bbox"], "text": text,
                    "font": font_for(dom["font"], dom["flags"]), "size": dom["size"],
                    "color": color_tuple(dom["color"]),
                    "lineheight": line_pitch(blk["lines"], dom["size"]),
                })
            else:
                trs = tr.get("translations") or []
                for li, line in enumerate(blk["lines"]):
                    if li >= len(trs):
                        continue
                    new_text = sanitize(trs[li])
                    orig_text = line["text"]
                    if new_text.strip() == orig_text.strip() or not new_text.strip():
                        continue
                    line_rect = fitz.Rect(line["bbox"])
                    # "image_text" (from 1_extract.py --ocr) is pixels baked
                    # into an image, not a removable vector glyph - ordinary
                    # redaction is a no-op on it (images=0 leaves image
                    # content alone, by design, everywhere else on purpose).
                    # It needs a direct opaque patch instead, applied
                    # unconditionally: unlike the ghost-detection patch,
                    # this one is deliberately covering real content we
                    # know is there, not guessing whether something lingers.
                    if blk["class"] == "image_text":
                        image_patch_rects.append(line_rect)
                    else:
                        redact_rects.append(erase_rect(line))
                    dom = dominant_style([line])
                    plan.append({
                        "type": "line", "bbox": line["bbox"], "text": new_text,
                        "baseline": line_baseline(line)[0] if blk["class"] != "image_text" else None,
                        "font": font_for(dom["font"], dom.get("flags", 0)), "size": dom["size"],
                        "color": color_tuple(dom["color"]),
                    })

        if image_patch_rects:
            patch_rects_gradient(page, image_patch_rects, page_bottom)

        # Forced patch (--patch-page): some documents render title/cover
        # text through a blend mode or soft-shadow effect that ordinary
        # redaction can't strip at all, leaving a full-strength ghost. When
        # the user already knows which page that is, patch pre-emptively.
        if (pno + 1) in patch_pages and redact_rects:
            patch_rects_gradient(page, [glyph_rect(r) for r in redact_rects], page_bottom,
                                 protected=protected_rects)

        for r in redact_rects:
            page.add_redact_annot(r, fill=None)
        if redact_rects:
            # images=0: never touch images. graphics=1: only remove vector
            # drawings fully contained in the (tight, text-sized) rect, so
            # diagrams/illustrations survive untouched.
            page.apply_redactions(images=0, graphics=1)

        # Automatic ghost detection: this same effect (redaction leaving
        # visible content behind) doesn't happen on every document, or even
        # on every page of one - it's specific to how that particular
        # page's text was composited. Rather than requiring the user to
        # find and list every affected page by hand, check every redacted
        # spot right after redacting, two different ways, since there are
        # two different failure modes:
        #  - extractable text remains: apply_redactions() genuinely failed
        #    to strip a real text object (rare, but possible for text
        #    inside an unusual graphics state).
        #  - the pixels are still non-uniform even though no text remains:
        #    the "ghost" was never real removable text to begin with - it's
        #    a blend/soft-shadow effect rendered some other way - so a
        #    plain background patch is the only fix (measured: a cleanly
        #    redacted spot renders with ~0 pixel variance; a leftover
        #    blended ghost measured 40-55 in the same units, an order of
        #    magnitude higher - 4.0 sits well clear of both). The variance
        #    check is skipped for any rect touching a real image/drawing,
        #    since a legitimate photo or diagram is exactly as "non-uniform"
        #    as a ghost would be - patching over one to fix the other would
        #    be a worse failure than the ghost itself. The text-based check
        #    stays on regardless: real leftover text is unambiguous.
        residual = [r for r in redact_rects
                    if page.get_text("text", clip=r).strip()
                    or (not adjacent_to_protected(r, protected_rects) and pixel_variance(page, r) > 4.0)]
        if residual:
            patch_rects_gradient(page, [glyph_rect(r) for r in residual], page_bottom,
                                 protected=protected_rects)
            for r in residual:
                page.add_redact_annot(r, fill=None)
            page.apply_redactions(images=0, graphics=1)

        block_xranges = [(b["bbox"][0], b["bbox"][2], b["bbox"][1]) for b in blocks]
        # Line-level ranges catch neighbors that share a block with the
        # current line (e.g. a label and its value column extracted as
        # separate lines of one block).
        line_yranges = [(l["bbox"][1], l["bbox"][3], l["bbox"][0])
                         for b in blocks for l in b["lines"]]

        def avail_height_for(rect, xr, container, size=10.0):
            below_tops = [t for (x0, x1, t) in block_xranges
                          if t > rect.y0 + 1 and overlaps(xr, (x0, x1))]
            below_tops += [dr.y0 for dr in drawing_rects
                           if dr.y0 > rect.y0 + 1 and overlaps(xr, (dr.x0, dr.x1))
                           and not (container is not None and dr == container)]
            if below_tops:
                # keep part of the original white gap to the next block, so a
                # paragraph that grows in translation doesn't touch it
                nearest = min(below_tops)
                gap = max(0.0, nearest - rect.y1)
                limit = nearest - max(2.0, min(0.5 * size, 0.5 * gap))
            else:
                limit = page_bottom - 2
            if container is not None:
                limit = min(limit, container.y1 - 1.5)
            return max(rect.height, limit - rect.y0)

        def draw_wrapped(rect, text, fname, color, start_size, avail_w, avail_h, min_size=2.6,
                         lineheight=DEFAULT_LINE_HEIGHT):
            """Draws text wrapped inside (avail_w x avail_h) at the largest font
            size that REALLY fits. insert_textbox draws nothing when the text
            doesn't fit (rc < 0), so it doubles as an exact fit test - unlike
            a width-based estimate, which can be off by a line and let the
            text spill over the next paragraph."""
            avail_h = max(avail_h, rect.height)
            box = fitz.Rect(rect.x0, rect.y0, rect.x0 + avail_w, rect.y0 + avail_h)
            # the estimate only picks a starting point close to the answer
            fs = start_size
            while fs > min_size and needed_height(text, fname, fs, avail_w, lineheight) > avail_h * 1.15:
                fs -= 0.2
            fs = min(start_size, fs + 0.6)
            while True:
                rc = page.insert_textbox(box, text, fontname=fname, fontsize=fs, color=color,
                                         align=0, lineheight=lineheight)
                if rc >= 0:
                    return
                if fs - 0.2 < min_size:
                    break
                fs -= 0.2
            # not even the minimum size fits: never drop text, let it run longer
            tall = fitz.Rect(box.x0, box.y0, box.x1,
                             box.y0 + needed_height(text, fname, fs, avail_w, lineheight) * 1.5 + 10)
            rc = page.insert_textbox(tall, text, fontname=fname, fontsize=fs, color=color,
                                     align=0, lineheight=lineheight)
            if rc < 0:
                print(f"\n  ! page {pno + 1}: text did not fit and was not drawn: {text[:60]!r}")

        for item in plan:
            rect = fitz.Rect(item["bbox"])
            fname, text, color = item["font"], item["text"], item["color"]
            container = find_container(containers, item["bbox"])

            if item["type"] == "line":
                if container is not None:
                    x_limit = container.x1 - 1.0
                else:
                    yr = (rect.y0, rect.y1)
                    right_edges = [x0 for (y0, y1, x0) in line_yranges
                                   if x0 > rect.x1 - 1 and overlaps(yr, (y0, y1))]
                    right_edges += [dr.x0 for dr in drawing_rects
                                    if dr.x0 > rect.x1 - 1 and overlaps(yr, (dr.y0, dr.y1))]
                    x_limit = (min(right_edges) - 2.0) if right_edges else (page_right - 1.0)
                avail_w = max(rect.width, x_limit - rect.x0)

                fs = item["size"]
                min_size = 2.6
                while fs > min_size:
                    w = text_width(text, fname, fs)
                    if w <= avail_w:
                        break
                    fs -= 0.2
                w = text_width(text, fname, fs)

                if w <= avail_w * 1.01:
                    # Baseline placement (not a fitted box): tightly stacked
                    # list/TOC rows can never overlap their neighbors or
                    # silently fail to render the way a box-fit call can.
                    baseline_y = item.get("baseline") or (rect.y1 - 0.2 * item["size"])
                    page.insert_text((rect.x0, baseline_y), text, fontname=fname, fontsize=fs, color=color)
                else:
                    # A long sentence squeezed onto one original line: it
                    # doesn't fit even at floor size, so wrap instead of
                    # overflowing the column/page edge.
                    avail_h = avail_height_for(rect, (rect.x0, rect.x1), container, item["size"])
                    draw_wrapped(rect, text, fname, color, item["size"], avail_w, avail_h)
            else:
                avail_h = avail_height_for(rect, (rect.x0, rect.x1), container, item["size"])
                draw_wrapped(rect, text, fname, color, item["size"], rect.width, avail_h,
                             lineheight=item.get("lineheight", DEFAULT_LINE_HEIGHT))

    print(f"  {total_pages}/{total_pages} páginas processadas "
          f"({time.time() - t_start:.1f}s)")

    n_links = restore_links(doc, saved_links)
    if n_links:
        print(f"  {n_links} clickable link(s) restored (index / cross references)")
    changed, total_toc = translate_outline(doc, load_text_map(chunks_dir))
    if total_toc:
        print(f"  bookmarks kept: {total_toc} ({changed} title(s) translated)")

    # garbage/deflate: drop the objects redaction orphaned and compress
    # streams, otherwise the output can be much larger than the source.
    doc.save(out_path, garbage=3, deflate=True)
    doc.close()
    return out_path


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pdf", help="Original source PDF or EPUB")
    ap.add_argument("extracted", help="extracted.json from 1_extract.py")
    ap.add_argument("chunks_dir", help="Directory containing chunk_<i>_out.json translation files")
    ap.add_argument("-o", "--out", default=None,
                     help="Output path (default: translated.pdf / translated.epub)")
    ap.add_argument("--lang", default=None,
                     help="EPUB only: language code to mark the translated book with, e.g. pt-BR")
    ap.add_argument("--patch-page", type=int, action="append", default=[], dest="patch_pages",
                     help="1-based page number to force-patch before redacting, even if the "
                          "automatic ghost-text check doesn't flag it (this check runs on every "
                          "page regardless - this flag is only for edge cases it misses). Repeatable.")
    args = ap.parse_args()

    is_epub = args.pdf.lower().endswith(".epub")
    if args.out is None:
        args.out = "translated.epub" if is_epub else "translated.pdf"
    if os.path.abspath(args.out) == os.path.abspath(args.pdf):
        raise SystemExit("error: --out must be a different file from the source file")

    if is_epub:
        from epub_support import rebuild_epub
        with open(args.extracted, encoding="utf-8") as f:
            pages_data = json.load(f)
        if not pages_data or "epub_doc" not in pages_data[0]:
            raise SystemExit(f"error: {args.extracted} was not made from an EPUB - re-run "
                             f"1_extract.py on {args.pdf}")
        out = rebuild_epub(args.pdf, pages_data, load_translations(args.chunks_dir), args.out,
                           lang=args.lang)
        print("saved", out)
        raise SystemExit(0)

    try:
        out = rebuild(args.pdf, args.extracted, args.chunks_dir, args.out, set(args.patch_pages))
    except MismatchError as e:
        raise SystemExit(f"error: {e}")
    print("saved", out)
