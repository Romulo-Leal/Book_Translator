"""
Sanity-checks chunk_<i>_out.json files against their chunk_<i>_in.json
counterparts before you spend time running 5_rebuild.py on them.

Structural checks, per chunk (these fail validation - exit code 1):
  - every (page, block_id) in the input also appears in the output
  - no extra/duplicate keys
  - "single"/"list" units have a "translations" array of the same length
    as the input "lines" array
  - "prose" units have a non-empty "translation" string
  - lines marked "skip": true were copied through unchanged
  - every translation is a string (no null / non-text values)

Advisory checks (printed, don't affect the exit code):
  - units 3_translate_chunks.py marked as untranslated (the API failed on
    them and the original text was kept) - re-run step 3 to retry them

Glossary check (advisory only - printed, doesn't affect the exit code):
  if glossary.json is found (next to this script, or pass --glossary), every
  unit whose source text contains a glossary term is checked for that exact
  term surviving in the translation. Free MT engines occasionally paraphrase
  over a protected placeholder instead of leaving it alone (see
  TRANSLATION_INSTRUCTIONS.md) - this surfaces those spots so you can
  hand-fix or re-run 3_translate_chunks.py for just the affected chunk.

Usage:
    python 4_validate_chunks.py chunks/
    python 4_validate_chunks.py chunks/ --glossary glossary.json
"""
import argparse
import glob
import json
import os
import re


# EPUB inline placeholders (links, footnote marks...) - see epub_support.py
_TAG_TOKEN_RE = re.compile(r"X\s?Q\s?W\s?(\d+)\s?Q", re.IGNORECASE)


def _term_pattern(term):
    # Same word-boundary rule 3_translate_chunks.py uses to protect terms,
    # so this check doesn't flag e.g. "Vox" inside "Voxel".
    prefix = r"\b" if re.match(r"\w", term[0]) else ""
    suffix = r"\b" if re.search(r"\w$", term) else ""
    return re.compile(prefix + re.escape(term) + suffix)


def validate_dir(chunks_dir):
    problems = 0
    untranslated = []
    tokens_lost = []
    in_files = sorted(glob.glob(os.path.join(chunks_dir, "chunk_*_in.json")))
    for in_path in in_files:
        out_path = in_path.replace("_in.json", "_out.json")
        if not os.path.exists(out_path):
            print(f"MISSING output file: {out_path}")
            problems += 1
            continue

        with open(in_path, encoding="utf-8") as f:
            din = json.load(f)
        with open(out_path, encoding="utf-8") as f:
            dout = json.load(f)

        out_map = {(u["page"], u["block_id"]): u for u in dout["units"]}
        in_keys = {(u["page"], u["block_id"]) for u in din["units"]}
        out_keys = set(out_map)

        dup = len(dout["units"]) - len(out_keys)
        if dup:
            print(f"{out_path}: {dup} DUPLICATE unit(s) (same page + block_id more than once)")
            problems += dup

        missing = in_keys - out_keys
        extra = out_keys - in_keys
        if missing:
            print(f"{in_path}: MISSING {len(missing)} units: {sorted(missing)[:10]}")
            problems += len(missing)
        if extra:
            print(f"{in_path}: EXTRA {len(extra)} unexpected units: {sorted(extra)[:10]}")
            problems += len(extra)

        for u in din["units"]:
            key = (u["page"], u["block_id"])
            o = out_map.get(key)
            if o is None:
                continue
            if o.get("untranslated") or o.get("untranslated_lines"):
                untranslated.append((os.path.basename(out_path), key))
            if u["class"] == "prose":
                if not isinstance(o.get("translation"), str) or not o["translation"].strip():
                    print(f"{in_path}: BAD PROSE at {key} (empty/missing translation)")
                    problems += 1
                else:
                    src_tok = set(_TAG_TOKEN_RE.findall(u["text"]))
                    missing = src_tok - set(_TAG_TOKEN_RE.findall(o["translation"]))
                    if missing:
                        tokens_lost.append((os.path.basename(out_path), key, len(missing)))
            else:
                tr = o.get("translations")
                if not isinstance(tr, list) or len(tr) != len(u["lines"]):
                    got = len(tr) if isinstance(tr, list) else tr
                    print(f"{in_path}: LINE COUNT MISMATCH at {key}: "
                          f"expected {len(u['lines'])}, got {got}")
                    problems += 1
                else:
                    for li, ln in enumerate(u["lines"]):
                        if not isinstance(tr[li], str):
                            print(f"{in_path}: BAD LINE at {key} line {li}: "
                                  f"expected text, got {tr[li]!r}")
                            problems += 1
                        elif ln["skip"] and tr[li].strip() != ln["text"].strip():
                            print(f"{in_path}: SKIP LINE CHANGED at {key} line {li}: "
                                  f"{ln['text']!r} -> {tr[li]!r}")
                            problems += 1

    if tokens_lost:
        print(f"\n{len(tokens_lost)} EPUB unit(s) lost a link/footnote placeholder (XQW..Q) in "
              f"translation - 5_rebuild.py puts it back at the end of the paragraph:")
        for fname, key, n in tokens_lost[:10]:
            print(f"  {fname} page={key[0]} block={key[1]}: {n} missing")

    if not in_files:
        print(f"no chunk_*_in.json files found in {chunks_dir}")
        problems += 1

    print(f"\n{problems} structural problem(s) found" if problems else "\nAll chunks structurally consistent.")
    if untranslated:
        print(f"\n{len(untranslated)} unit(s) still in the ORIGINAL language because the "
              f"translation API failed on them - re-run 3_translate_chunks.py to retry:")
        for fname, key in untranslated[:20]:
            print(f"  {fname} page={key[0]} block={key[1]}")
        if len(untranslated) > 20:
            print(f"  ... and {len(untranslated) - 20} more")
    return problems


def check_glossary(chunks_dir, glossary_path):
    with open(glossary_path, encoding="utf-8") as f:
        terms = sorted({t for t in json.load(f).get("preserve", []) if t and t.strip()},
                       key=lambda t: (-len(t), t))
    patterns = [(t, _term_pattern(t)) for t in terms]

    flagged = []
    for in_path in sorted(glob.glob(os.path.join(chunks_dir, "chunk_*_in.json"))):
        out_path = in_path.replace("_in.json", "_out.json")
        if not os.path.exists(out_path):
            continue
        with open(in_path, encoding="utf-8") as f:
            din = json.load(f)
        with open(out_path, encoding="utf-8") as f:
            dout = json.load(f)
        out_map = {(u["page"], u["block_id"]): u for u in dout["units"]}

        for u in din["units"]:
            key = (u["page"], u["block_id"])
            o = out_map.get(key)
            if o is None:
                continue
            if u["class"] == "prose":
                src, out = u["text"], o.get("translation") or ""
                for t, pat in patterns:
                    if pat.search(src) and t not in out:
                        flagged.append((os.path.basename(out_path), key, "prose", t))
                        break
            else:
                out_list = o.get("translations") or []
                for li, ln in enumerate(u["lines"]):
                    if ln["skip"]:
                        continue
                    src = ln["text"]
                    out = out_list[li] if li < len(out_list) and isinstance(out_list[li], str) else ""
                    for t, pat in patterns:
                        if pat.search(src) and t not in out:
                            flagged.append((os.path.basename(out_path), key, f"line {li}", t))
                            break

    if flagged:
        print(f"\n{len(flagged)} spot(s) where a glossary term may not have survived translation "
              f"(review, don't necessarily fix - some are false positives):")
        for fname, key, where, term in flagged:
            print(f"  {fname} page={key[0]} block={key[1]} {where}: {term!r} not found in output")
    else:
        print("\nNo glossary leakage detected.")
    return flagged


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("chunks_dir", help="Directory containing chunk_<i>_in.json / chunk_<i>_out.json")
    ap.add_argument("--glossary", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "glossary.json"),
                     help="Path to glossary.json (skipped if not found)")
    args = ap.parse_args()

    n = validate_dir(args.chunks_dir)
    if os.path.exists(args.glossary):
        check_glossary(args.chunks_dir, args.glossary)
    raise SystemExit(1 if n else 0)
