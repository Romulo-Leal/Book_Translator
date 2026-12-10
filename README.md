# PDF / EPUB translator (layout-preserving, free translation)

Translates PDF files keeping the original page layout, images, diagrams,
links and bookmarks intact - and EPUB books keeping their structure (see
**EPUB books** below). Originally built to translate the DigiTech RP70
owner's manual from English to Brazilian Portuguese. Built with:

- [PyMuPDF](https://pymupdf.readthedocs.io/) for PDF reading/writing (`pip install pymupdf`)
- [Argos Translate](https://github.com/argosopentech/argos-translate) for the
  actual translation by default — runs offline on your own computer, with no
  account, API key, request limit or daily quota (`pip install argostranslate`)
- optionally [deep-translator](https://deep-translator.readthedocs.io/) to use
  Google Translate's or MyMemory's free online endpoints instead
  (`pip install deep-translator`)

Translation is fully automated (step 3, `3_translate_chunks.py`). See
**Choosing a translation engine** and **Translation quality & limitations**
below before using this on anything where a mistranslated brand name or
button label would matter.

## How it works

```
source.pdf
    │
    ▼  1_extract.py
extracted.json           (every text block/line: bbox, font, size, color,
    │                      classified as single / list / prose)
    ▼  2_prepare_chunks.py
chunks/chunk_N_in.json    (page-range chunks ready for translation)
    │
    ▼  3_translate_chunks.py   (Argos/Google + glossary.json term protection)
chunks/chunk_N_out.json
    │
    ▼  4_validate_chunks.py    (structural + glossary-leakage check)
    ▼  5_rebuild.py
translated.pdf            (original images/diagrams untouched; original text
                            redacted and replaced in place, auto-sized to fit)
```

## Quick start

```bash
pip install pymupdf argostranslate

python 1_extract.py source.pdf -o extracted.json
python 2_prepare_chunks.py extracted.json -o chunks -n 8
python 3_translate_chunks.py chunks --source en --target pt
python 4_validate_chunks.py chunks
python 5_rebuild.py source.pdf extracted.json chunks -o translated.pdf
```

`5_rebuild.py` detects title/cover text that resists redaction on its own
(see below). If a faint ghost of the original text still shows on some
page, force the fix there with `--patch-page N` (1-based), e.g.
`--patch-page 1`.

`3_translate_chunks.py` saves as it goes (each chunk as soon as it's done,
plus a checkpoint every 30 s) and stops immediately on Ctrl+C after saving.
To continue, just run the same command again: finished strings are kept,
and missing ones — plus any the engine gave up on, which stay in the
original language and are marked as untranslated in `chunk_N_out.json` —
are translated.

## Choosing a translation engine

| `--provider` | Install | Limits | Notes |
|---|---|---|---|
| `argos` (default) | `pip install argostranslate` | none — offline | First run downloads the language model (~100 MB). Speed depends on your CPU; quality a bit below Google's. |
| `google` | `pip install deep-translator` | ~5 requests/s and ~200k/day per IP | Better quality. Google temporarily blocks IPs that go over; the script then pauses and resumes on its own, and after `--max-block-wait` minutes (default 120) saves and exits so you can continue later or switch to `argos`. |
| `mymemory` | `pip install deep-translator` | ~5–10k words/day (more with `--email`) | Only for small documents. |

### Speed and memory with `argos`

The model runs directly on CTranslate2 (without the PyTorch/Stanza stack
that `argostranslate` itself would load), compact int8 weights, sentence-
sized pieces, and many sentences per call. Knobs:

| Option | Default | Effect |
|---|---|---|
| `--batch-size` | 64 | strings per model call — higher is faster, uses more RAM |
| `--batch-tokens` | 1024 | tokens processed together — the main RAM knob |
| `--beam` | 2 | 1 = fastest (greedy), 4 = slightly better, slower |
| `--threads` | half your cores (max 8) | CPU threads used by the model |

If memory runs out, the batch is retried smaller automatically; only if a
single string doesn't fit does the run stop (saving progress). Then: close
heavy programs, try `--batch-tokens 256 --threads 1`, make sure Python is
64-bit (shown at start-up), and if "virtual memory ... free" is low, enlarge
the Windows page file: Settings > System > About > Advanced system settings
> Performance "Settings..." > Advanced > Virtual memory "Change...",
untick "Automatically manage", choose "System managed size" on C:, Set, OK,
restart.

You can mix engines: start with `--provider google`, and if it gets blocked
continue the same `chunks` folder with `--provider argos` (or the other way
around) — only the missing strings are translated.

If you re-run `2_prepare_chunks.py` after changing the PDF, `extracted.json`
or `-n`, don't reuse the old `chunks` folder as is (old translations would
land on the wrong blocks; the script warns you). Rename it instead and let
step 3 reuse every translation whose source text didn't change:

```bash
ren chunks chunks_old            # Windows (Linux/macOS: mv chunks chunks_old)
python 2_prepare_chunks.py extracted.json -o chunks -n 40
python 3_translate_chunks.py chunks --source en --target pt --reuse chunks_old
```

## EPUB books

The same five steps work on `.epub` files (needs `pip install lxml`):

```bash
python 1_extract.py livro.epub -o extracted.json
python 2_prepare_chunks.py extracted.json -o chunks -n 40
python 3_translate_chunks.py chunks --source en --target pt
python 4_validate_chunks.py chunks
python 5_rebuild.py livro.epub extracted.json chunks -o livro_traduzido.epub --lang pt-BR
```

An EPUB has no fixed layout, so the text is simply replaced inside the
book's XHTML and the e-reader reflows it — no font fitting is involved.
Structure is kept: headings, paragraphs, lists, tables, images, styles,
the table of contents (nav.xhtml and the toc.ncx bookmarks, both
translated), links and footnote references. Inside a paragraph, links and
footnote marks are carried through the translation as placeholders and
put back (a link's own text is translated separately); italics/bold are
re-applied when the same words appear in the translation (names, species,
titles), otherwise the words are kept but plain. `--lang` marks the book
and its pages with the new language. Code blocks (`<pre>`, `<code>`) are
left untouched. See `epub_support.py` for details.

## The `glossary.json` term-protection step

A generic MT engine has no idea that "RP70" is a product name, "Tone
Library" is a button printed on the hardware, or that "Rock"/"Clean"/"PUNK"
are proprietary preset names in *this* manual rather than ordinary words —
left alone, it "helpfully" translates or mangles all of them.

`3_translate_chunks.py` swaps every term listed in `glossary.json`'s
`preserve` array for an opaque placeholder token before sending text to the
API, then restores it verbatim afterward — so it comes back untouched no
matter what the engine would otherwise have done with it.

**When adapting this to another document, rewrite `glossary.json` first.**
The included one is specific to the RP70 manual (brand names, hardware
labels, effect names, every Tone Library/Effects Library/preset name that
appears in it). Skipping this step is the single most common way this
pipeline produces a wrong-looking translation.

## Text baked into images (`--ocr`)

By default, text that's part of an image — a screenshot, a scanned page, a
photographed label, a diagram exported as a flat picture — is invisible to
`1_extract.py` and silently skipped, so it never gets translated (only real
vector text objects are read). Pass `--ocr` to also scan every sizeable
image on every page with Tesseract OCR and pick up whatever readable text
it finds:

```bash
python 1_extract.py source.pdf -o extracted.json --ocr
```

This needs two things installed, not just one `pip install`:
- `pip install pytesseract` (the Python wrapper)
- The Tesseract OCR engine itself — a separate binary. Windows:
  `winget install UB-Mannheim.TesseractOCR` or the installer at
  https://github.com/UB-Mannheim/tesseract/wiki; macOS: `brew install
  tesseract`; Linux: `apt install tesseract-ocr`. If it's not on PATH,
  point at it directly with `--tesseract-cmd "C:\Program Files\Tesseract-OCR\tesseract.exe"`.

Text found this way is tagged `class: "image_text"` in `extracted.json` and
flows through translation exactly like any other short label. `5_rebuild.py`
handles it differently at the last step, though: ordinary redaction is a
no-op on image content by design (that's what keeps real photos and
diagrams untouched everywhere else in this pipeline), so a detected
`image_text` line gets a direct opaque patch over those exact pixels
instead, before the translated text is drawn on top.

Without `--ocr`, `1_extract.py` still checks every page for a low-text,
image-heavy pattern (candidate for containing untranslated image text) and
prints a one-line note listing the page numbers, so this doesn't have to be
run "just in case" on every document — only when that note (or your own
knowledge of the source) says it's worth it.

OCR is inherently less precise than reading a PDF's real text: characters
can be misread, and there's no real font/size to match, only an estimate
from the detected text height. `--ocr-confidence` (0–100, default 40)
filters out low-confidence guesses.

## Translation quality & limitations

Free MT engines are not perfectly reliable at honoring the placeholder
tokens: on this manual, `4_validate_chunks.py`'s glossary check flagged
roughly 5-10% of units where a protected term came back paraphrased instead
of preserved verbatim (the model sometimes reinterprets an unrecognized
token using nearby sentence context instead of passing it through). This is
a real, measured limitation (measured with Google) of the free-MT approach — not a bug in the
protection mechanism, which works correctly whenever the underlying engine
cooperates. (Placeholders the engine merely lowercases or splits with
spaces, e.g. `xqz 3 q`, are recognized and restored correctly.)

Before trusting the output for anything you'll publish or print:

1. Run `python 4_validate_chunks.py chunks` and read the glossary-leakage
   list it prints.
2. For a flagged unit, either hand-edit the string in `chunk_N_out.json`,
   or delete that unit's entry from the `units` array in `chunk_N_out.json`
   and re-run `3_translate_chunks.py` (occasionally a fresh translation of
   updated glossary terms clears it up automatically — but note the free
   engines are otherwise deterministic, so re-running against an *unchanged*
   glossary won't change an existing leak).
3. Re-run `4_validate_chunks.py` until it reports no leakage, then rebuild.

For higher-fidelity results (better handling of ambiguous phrasing,
consistent terminology across the whole document, near-zero glossary
leakage), translate the chunks with an LLM instead — see
`TRANSLATION_INSTRUCTIONS.md`, which documents the prompt/glossary approach
used for the actually-delivered translation of this manual. You can mix
approaches: run `3_translate_chunks.py` for a fast free draft, then
hand-correct only the units the leakage check flags.

## Why `5_rebuild.py` isn't a one-liner: the hard parts

A naive "extract text, translate, draw translated text back at the same
spot" approach breaks constantly, because translated text is essentially
never the same length as the source, especially into Portuguese, which reads
15-25% longer than English on average. `5_rebuild.py` exists to solve that
without ever silently dropping text or corrupting the layout:

- **Font substitution.** PyMuPDF can't reuse the original PDF's embedded
  fonts for arbitrary new text, so every span is mapped to the closest
  built-in Base14 font (Times/Helvetica/Courier, regular/bold/italic/
  bold-italic) using the span's serif/mono/bold/italic flags plus the font
  name (so e.g. "LiberationSerif" becomes Times, not Helvetica).
- **Blocks are split where the line style changes.** PDFs often glue a
  heading to the paragraph below it, or a quotation to its ALL-CAPS
  attribution and book title. `1_extract.py` splits such blocks wherever
  size, bold, italic or all-caps changes (ignoring footnote superscripts),
  so headings aren't merged into — or dropped from — the translated prose.
- **Auto-fit, not fixed-size.** Every piece of translated text tries its
  original font size first, then shrinks (down to a floor) until it fits
  the space actually available — which is *not* just the original
  bounding box (see next point).
- **Available space is computed from the page, not assumed.** The rebuild
  finds the nearest bordering rectangle ("container", e.g. a notice box or
  table frame) and the nearest text/diagram *below or to the right*
  ("obstacle") and uses whichever is closer as the hard limit, so
  translated text can grow into real whitespace but never past a border,
  into a neighboring table column, or across a diagram.
- **Line-level, not just block-level, obstacles.** A label and its value
  (e.g. `Drum Tempo` / `1-99`) are often two *lines* of the very same
  extracted block. Only checking other *blocks* for what's "to the right"
  misses this — the rebuild checks every line on the page.
- **Baseline placement for single lines.** Single lines are placed by
  baseline point rather than a fitted box, so tightly stacked rows (tables
  of contents, spec tables) can never overlap or vanish.
- **Exact widths.** `fitz.get_text_length()` measures accented letters
  (ã, ç, é...) at half their real width, which made Portuguese lines run
  past the column or page edge; widths are measured with
  `fitz.Font(...).text_length()` instead, which matches what is drawn.
- **Erasing only what is redrawn.** MuPDF's redaction removes every
  character whose box touches the redaction area, and line boxes overlap
  their neighbours in tight layouts, so erasing a full line box also wiped
  the top of the next line — which then simply vanished whenever that line
  was not redrawn (a name kept in the original, a number, an untranslated
  line). Each line is now erased through a thin band across the middle of
  its letters, located from its recorded baseline, and the translation is
  drawn on that same baseline.
- **Paragraphs keep their line spacing and fit exactly.** The original
  distance between lines is measured and reused, and the font size is
  chosen by actually test-inserting the paragraph (`insert_textbox` draws
  nothing when the text doesn't fit), so text neither spills onto the next
  paragraph nor shrinks more than necessary. Part of the original white gap
  below a paragraph is always kept.
- **ASCII-safe punctuation.** The built-in fonts silently render curly
  quotes, em/en dashes, ellipsis, bullets, the trademark sign, and musical
  flat/sharp signs as an anonymous placeholder dot — despite reporting a
  valid glyph for them. All of these are swapped for ASCII-safe equivalents
  before rendering.
- **Redaction that leaves images and diagrams alone.** `apply_redactions`
  is called with `images=0` (never touch images) and `graphics=1` (only
  strip vector drawings *fully contained* in the — tight, text-sized —
  redaction rectangle), so illustrations and diagrams next to translated
  text survive untouched.
- **Automatic ghost-text patching (+ `--patch-page`).** Some cover/title
  designs use a blended or soft-shadow text effect that ordinary redaction
  can't fully strip (a faint ghost of the original text remains under the
  new one). After redacting, the rebuild checks every spot for leftover
  text or non-uniform pixels and paints a background-color-matched
  gradient patch (sampled from the page itself, not a flat fill) over any
  that fail. `--patch-page N` forces this on a page the check misses.
- **Links and bookmarks survive.** Redaction deletes the clickable links
  lying under the text it removes (table-of-contents entries, cross
  references, web links), so every link is recorded before the rebuild and
  put back afterwards, with the same target. The PDF's bookmarks (outline)
  keep their targets, and their titles are translated with the same
  translation the matching heading got on the page.
- **Latin-1 safety net.** Any character outside what the built-in fonts
  can draw is replaced with its closest plain form (or `?`), so nothing
  silently turns into an invisible placeholder.

## Files

| File | Purpose |
|---|---|
| `1_extract.py` | PDF → `extracted.json` (layout + text) |
| `2_prepare_chunks.py` | `extracted.json` → `chunks/chunk_N_in.json` |
| `3_translate_chunks.py` | Translates (offline Argos by default, or Google/MyMemory) + `glossary.json` term protection → `chunks/chunk_N_out.json` |
| `glossary.json` | Terms to keep untranslated (edit this per document/domain) |
| `4_validate_chunks.py` | Structural check + glossary-leakage check before rebuilding |
| `5_rebuild.py` | `extracted.json` + `chunks/chunk_N_out.json` → `translated.pdf` / `.epub` |
| `epub_support.py` | EPUB reading/writing used by steps 1 and 5 |
| `TRANSLATION_INSTRUCTIONS.md` | Prompt/glossary for translating chunks with an LLM instead (higher fidelity, manual step) |

Works with both current PyMuPDF (imported as `pymupdf`) and older
releases that only provide the deprecated `fitz` module name.

## Adapting to another document or language pair

- Re-run `1_extract.py` / `2_prepare_chunks.py` on the new source PDF.
- **Rewrite `glossary.json`** for the new domain/language pair before
  translating — this is the step that determines whether brand names,
  UI labels and proprietary terms survive intact.
- `3_translate_chunks.py --source xx --target yy` accepts any language pair
  the chosen provider supports (`--provider google` or `--provider mymemory`).
- Everything in `5_rebuild.py` is language- and document-agnostic except
  the Base14 font choices (fine for Latin-script languages; a CJK or
  Cyrillic target would need different built-in fonts, since PyMuPDF's
  Base14 set only covers Latin-1).
