# Alternative translation step (manual / LLM-driven)

The default pipeline (see `README.md`) translates chunks automatically with
`3_translate_chunks.py`, a free machine-translation engine plus `glossary.json`
term protection. That approach is fast and free but has a measured failure
rate on protected terms (see README's **Translation quality & limitations**)
because a generic MT engine has no real understanding of the document.

This file documents the *other* way `chunk_<i>_in.json` can become
`chunk_<i>_out.json`: by hand, or via an LLM. This is how the actually
delivered, highest-fidelity translation of the RP70 manual was produced (one
Claude agent per chunk, run in parallel, given the prompt below). Use this
route — or use it to hand-correct specific units the automated route's
glossary check flags — whenever accuracy matters more than a fully hands-off
`3_translate_chunks.py` run.

## Prompt used for the DigiTech RP70 manual (English -> Brazilian Portuguese)

> You are translating an English guitar-effects-pedal owner's manual into
> Brazilian Portuguese for a PDF that will be rebuilt with the exact original
> layout. Precision and consistency matter because other agents are
> translating other chunks of the same manual in parallel and all outputs
> must read as one coherent document.
>
> Read `chunk_<i>_in.json`. Each unit is either:
> - `{"page","block_id","class":"prose","text": "..."}` — a full
>   paragraph/heading merged into one string. Translate it as a natural,
>   cohesive paragraph (you may reflow sentences; original line breaks don't
>   need to be preserved).
> - `{"page","block_id","class":"single"|"list"|"image_text","lines":[{"i","text","skip"}]}`
>   — an array of short independent lines (headings, bullet items,
>   table-of-contents rows, diagram labels). Translate EACH line separately,
>   preserving the same number of lines and order. If `"skip"` is true, the
>   line is pure numbers/symbols (a page number, a diagram scale mark) — copy
>   it through UNCHANGED.
>
> Rules:
> 1. Keep unchanged (do not translate): trademarks and brand/model names;
>    physical button/control labels printed on the hardware (translate the
>    sentence around them, not the label itself); effect/model category
>    names that are standard audio-engineering terms; preset/tone names
>    (proper names); units and codes (dB, Hz, VAC, parameter codes like
>    "b1-b9", "OF").
> 2. Translate everything else into natural, fluent target-language prose:
>    section titles, legal/safety boilerplate, instructions, descriptions.
> 3. Maintain terminology COHESION — once you pick a term for a recurring
>    concept, reuse the exact same term every time it recurs.
> 4. Preserve trademark symbols (®, ™, ©) attached to the term they were
>    attached to in the source.
> 5. Do not truncate or summarize — translate every unit in full, however
>    long.
>
> Write `chunk_<i>_out.json`: `{"chunk":i,"units":[...]}`, mirroring the
> input by page + block_id but replacing content with:
> - prose units: `{"page","block_id","class":"prose","translation":"<translated paragraph>"}`
> - single/list/image_text units: `{"page","block_id","class":"<same as input>","translations":["<line0>","<line1>",...]}`
>   — same array length/order as the input `"lines"`, skip=true lines copied
>   through verbatim.

## Adapting this to a different document/language pair

Rewrite the glossary section (rule 1) for your domain — the goal is always
the same: decide up front what must stay in the source language (brand
names, hardware labels, units, proprietary terms) versus what should read
naturally in the target language, and state it explicitly so every
chunk/agent stays consistent with every other one.

## Validating the output before rebuilding

Before running `5_rebuild.py`, check that every `chunk_<i>_out.json` has:
- the same set of `(page, block_id)` keys as the corresponding `_in.json`
  (nothing dropped),
- `translations` arrays the same length as the input `lines` array,
- non-empty text for every unit.

Units extracted from an EPUB may contain placeholders such as `XQW0Q`
(links, footnote marks, images inside a paragraph): keep every one of them,
unchanged, at the matching place in the translation.

(`image_text` units only appear when `1_extract.py` was run with `--ocr`;
they are text read from inside images and are translated line by line,
like `single`/`list`.)

Run `python 4_validate_chunks.py chunks/` to check all of this automatically
(it also runs the glossary-leakage check from `glossary.json` if present).
