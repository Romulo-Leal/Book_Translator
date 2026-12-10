"""
Step 2 of the PDF translation pipeline.

Splits extracted.json (from 1_extract.py) into N page-range "chunk" files
that are then translated, either automatically by 3_translate_chunks.py
(offline Argos or free online MT + glossary.json term protection) or by hand / an LLM using the
prompt in TRANSLATION_INSTRUCTIONS.md.

Each chunk_<i>_in.json unit is either:
  {"page","block_id","class":"prose","text": "..."}
      -> translate as ONE flowing paragraph (reflow freely).
  {"page","block_id","class":"single"|"list"|"image_text","lines":[{"i","text","skip"}]}
      -> translate EACH line separately, same count/order.
         "skip": true lines are pure numbers/symbols - copy through unchanged,
         don't translate (page numbers, diagram scale marks, etc).

The translator must produce chunk_<i>_out.json with the same shape, adding:
  - "translation": "<translated paragraph>"   for class "prose"
  - "translations": ["<line0>", "<line1>", ...] for every other class

This script itself does not translate anything. Next steps:
  python 3_translate_chunks.py chunks --source en --target pt
  python 4_validate_chunks.py chunks
  python 5_rebuild.py source.pdf extracted.json chunks -o translated.pdf

If the output directory already holds chunk_<i>_out.json files from an
earlier run, they are left alone (so finished translations are not lost),
but a warning is printed: they were made against the OLD chunk layout and
are only safe to keep if extracted.json and -n are unchanged. Stale
chunk_<i>_in.json files from a previous run with a larger -n are removed,
so the later steps never pick up chunks that no longer exist.

Usage:
    python 2_prepare_chunks.py extracted.json -o chunks -n 8
"""
import argparse
import glob
import json
import os
import re


def is_skip_line(t):
    t = t.strip()
    if t == "":
        return True
    if re.fullmatch(r"[+\-0-9./%\s]+", t):
        return True
    return False


def build_chunks(pages_data, n_chunks):
    total_pages = len(pages_data)
    pages_per_chunk = max(1, -(-total_pages // n_chunks))  # ceil div
    ranges = []
    p = 1
    while p <= total_pages:
        a, b = p, min(p + pages_per_chunk - 1, total_pages)
        ranges.append((a, b))
        p = b + 1

    chunks = []
    for idx, (a, b) in enumerate(ranges, start=1):
        chunk_pages = [pg for pg in pages_data if a <= pg["page"] <= b]
        units = []
        for pg in chunk_pages:
            for blk in pg["blocks"]:
                lines = [l["text"] for l in blk["lines"]]
                if blk["class"] == "prose":
                    merged = " ".join(l.strip() for l in lines)
                    if is_skip_line(merged):
                        continue
                    units.append({"page": pg["page"], "block_id": blk["block_id"],
                                  "class": "prose", "text": merged})
                else:
                    line_units = [{"i": li, "text": lt, "skip": is_skip_line(lt)}
                                  for li, lt in enumerate(lines)]
                    units.append({"page": pg["page"], "block_id": blk["block_id"],
                                  "class": blk["class"], "lines": line_units})
        chunks.append({"chunk": idx, "page_range": [a, b], "units": units})
    return chunks


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("extracted", help="extracted.json produced by 1_extract.py")
    ap.add_argument("-o", "--outdir", default="chunks", help="Directory to write chunk_<i>_in.json files")
    ap.add_argument("-n", "--n-chunks", type=int, default=8, help="How many parallel chunks to split into")
    args = ap.parse_args()

    with open(args.extracted, encoding="utf-8") as f:
        pages_data = json.load(f)

    if args.n_chunks < 1:
        raise SystemExit("--n-chunks must be at least 1")

    os.makedirs(args.outdir, exist_ok=True)
    chunks = build_chunks(pages_data, args.n_chunks)

    # Remove chunk_<i>_in.json files left over from a previous run that used
    # more chunks - otherwise steps 3/4/5 would keep processing them.
    valid = {f"chunk_{c['chunk']}_in.json" for c in chunks}
    for old in glob.glob(os.path.join(args.outdir, "chunk_*_in.json")):
        if os.path.basename(old) not in valid:
            os.remove(old)
            print(f"removed stale {old}")

    existing_out = sorted(glob.glob(os.path.join(args.outdir, "chunk_*_out.json")))
    if existing_out:
        print(f"WARNING: {len(existing_out)} chunk_<i>_out.json file(s) from an earlier run already "
              f"exist in {args.outdir}. 3_translate_chunks.py will reuse any unit whose "
              f"(page, block_id) still matches. If extracted.json or -n changed since then, "
              f"delete those files first so old translations can't land on the wrong text.\n")
    for c in chunks:
        path = os.path.join(args.outdir, f"chunk_{c['chunk']}_in.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False, indent=1)
        print(f"chunk {c['chunk']}: pages {c['page_range'][0]}-{c['page_range'][1]}, "
              f"{len(c['units'])} units -> {path}")

    print("\nNext: fill in chunk_<i>_out.json for each chunk - either automatically "
          "(python 3_translate_chunks.py <outdir> --source en --target pt) or by hand/LLM "
          "per TRANSLATION_INSTRUCTIONS.md - then run 4_validate_chunks.py and 5_rebuild.py.")
