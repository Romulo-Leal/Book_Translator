"""
EPUB support for the translation pipeline (used by 1_extract.py and
5_rebuild.py when the source file ends in .epub).

An EPUB is a zip of XHTML pages, so - unlike a PDF - there is no layout to
reproduce: text is replaced inside the XHTML and the reader reflows it.
What matters is keeping the STRUCTURE: headings, paragraphs, lists, links,
footnote references, images, italics and the table of contents.

## How text is cut into units

Every XHTML document in the book (spine order, then the other XHTML files
such as nav.xhtml) becomes one "page" of extracted.json, and every piece of
running text becomes one "prose" block:

  - an element holding only inline content (<p>, <h1>, <li>, <td>, ...)
    is one unit, translated as a whole;
  - in an element mixing text with block children (<li>Chapter<ol>...</ol>
    in a table of contents), each loose text run and each inline element
    with words becomes its own unit;
  - toc.ncx (the EPUB 2 table of contents / bookmarks) entries are units
    too, so bookmarks are translated.

## Keeping inline markup

Inline elements inside a unit are handled in one of three ways:

  - links (<a href> with words): replaced in the sentence by a placeholder
    token XQW<n>Q, and the link text is translated as its own unit - the
    translated sentence keeps a working link around the translated text;
  - elements without words (footnote reference numbers, <br>, <img>, page
    anchors): a placeholder token too, put back exactly as they were;
  - formatting (<em>, <i>, <strong>, <span>...) around words: the text is
    translated together with the sentence (so grammar stays right), and the
    formatting is re-applied if the same words appear in the translation
    (true for names, Latin species names, titles kept in the original...);
    otherwise the words stay but plain.

Tokens the engine drops are appended at the end of the paragraph rather
than lost (so a footnote link never disappears).
"""
import copy
import html.entities
import os
import posixpath
import re
import zipfile

try:
    from lxml import etree
except ImportError:  # pragma: no cover
    etree = None

XHTML_NS = "http://www.w3.org/1999/xhtml"
NCX_NS = "http://www.daisy.org/z3986/2005/ncx/"
OPF_NS = "http://www.idpf.org/2007/opf"
DC_NS = "http://purl.org/dc/elements/1.1/"
XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"

INLINE_TAGS = {
    "a", "abbr", "b", "bdi", "bdo", "br", "cite", "code", "data", "del", "dfn", "em",
    "font", "i", "img", "ins", "kbd", "label", "mark", "q", "rb", "rp", "rt", "ruby",
    "s", "samp", "small", "span", "strike", "strong", "sub", "sup", "time", "tt", "u",
    "var", "wbr", "image", "svg", "math",
}
FORMAT_TAGS = {"b", "cite", "em", "i", "small", "span", "strong", "u", "mark", "q",
               "s", "strike", "abbr", "dfn", "font", "tt", "bdi", "bdo", "ins", "del", "label"}
SKIP_TAGS = {"script", "style", "head", "pre", "code", "math", "svg", "kbd", "samp", "var"}

TOKEN_FMT = "XQW{}Q"
TOKEN_RE = re.compile(r"X\s?Q\s?W\s?(\d+)\s?Q", re.IGNORECASE)
_WORD_RE = re.compile(r"[^\W\d_]{2,}")
_WS_RE = re.compile(r"\s+")


def require_lxml():
    if etree is None:
        raise SystemExit("EPUB support needs lxml: pip install lxml")


def local(tag):
    if not isinstance(tag, str):
        return ""  # comments / processing instructions
    return tag.rsplit("}", 1)[-1].lower()


def has_words(text):
    return bool(_WORD_RE.search(TOKEN_RE.sub(" ", text or "")))


def norm_ws(text):
    return _WS_RE.sub(" ", text or "")


# --------------------------------------------------------------------------
# reading the container
# --------------------------------------------------------------------------

_XML_ENTITIES = {"amp", "lt", "gt", "quot", "apos"}
_ENTITY_RE = re.compile(r"&([A-Za-z][A-Za-z0-9]*);")


def _fix_entities(raw):
    """XHTML files sometimes use HTML entities (&nbsp; &mdash;) that an XML
    parser doesn't know without the DTD; turn them into numeric references."""
    def sub(m):
        name = m.group(1)
        if name in _XML_ENTITIES or name not in html.entities.name2codepoint:
            return m.group(0)
        return f"&#{html.entities.name2codepoint[name]};"
    return _ENTITY_RE.sub(sub, raw)


def parse_xml(data):
    require_lxml()
    text = data.decode("utf-8", errors="replace") if isinstance(data, bytes) else data
    text = re.sub(r"^﻿", "", text)
    text = _fix_entities(text)
    parser = etree.XMLParser(recover=True, resolve_entities=False, huge_tree=True,
                             remove_blank_text=False, load_dtd=False, no_network=True)
    root = etree.fromstring(text.encode("utf-8"), parser)
    if root is None:
        raise ValueError("unparseable XML")
    return root.getroottree()


def book_documents(zf):
    """(opf_path, ordered list of (zip path, kind)) where kind is 'xhtml'
    or 'ncx'. Spine order first, then other XHTML files, then the NCX."""
    container = parse_xml(zf.read("META-INF/container.xml"))
    rootfile = None
    for el in container.iter():
        if local(el.tag) == "rootfile" and el.get("full-path"):
            rootfile = el.get("full-path")
            break
    if not rootfile:
        raise ValueError("META-INF/container.xml has no rootfile")
    opf = parse_xml(zf.read(rootfile))
    base = posixpath.dirname(rootfile)

    manifest = {}
    for el in opf.iter():
        if local(el.tag) == "item" and el.get("id") and el.get("href"):
            href = el.get("href").split("#")[0]
            path = posixpath.normpath(posixpath.join(base, _unquote(href)))
            manifest[el.get("id")] = (path, el.get("media-type", ""))

    names = set(zf.namelist())
    ordered, seen = [], set()

    def add(path, kind):
        if path in names and path not in seen:
            seen.add(path)
            ordered.append((path, kind))

    for el in opf.iter():
        if local(el.tag) == "itemref" and el.get("idref") in manifest:
            path, mt = manifest[el.get("idref")]
            if "html" in mt or path.lower().endswith((".xhtml", ".html", ".htm")):
                add(path, "xhtml")
    for path, mt in manifest.values():
        if "html" in mt or path.lower().endswith((".xhtml", ".html", ".htm")):
            add(path, "xhtml")
    for path, mt in manifest.values():
        if "ncx" in mt or path.lower().endswith(".ncx"):
            add(path, "ncx")
    return rootfile, ordered


def _unquote(href):
    from urllib.parse import unquote
    return unquote(href)


# --------------------------------------------------------------------------
# finding text units
# --------------------------------------------------------------------------

def _is_block(el):
    return local(el.tag) not in INLINE_TAGS


def _has_block_descendant(el):
    return any(isinstance(d.tag, str) and _is_block(d) for d in el.iterdescendants())


def _content_text(el):
    """All text inside an element (no tail)."""
    return "".join(el.itertext())


def _descend_single_wrapper(el):
    """<li><a href>Chapter 1</a></li>, <p><em>Whole italic paragraph</em></p>:
    when an element's only content is one inline child, translate that
    child's content instead (keeps the link / formatting around it)."""
    while True:
        kids = [k for k in el if isinstance(k.tag, str)]
        if len(kids) != 1 or (el.text or "").strip() or (kids[0].tail or "").strip():
            return el
        k = kids[0]
        if local(k.tag) not in INLINE_TAGS or local(k.tag) in ("br", "img", "image"):
            return el
        if not has_words(_content_text(k)):
            return el
        el = k


def find_units(root):
    """Yields unit descriptors for one XHTML tree, in document order.
    Each is (kind, element, where) with kind 'elem' or 'text'
    (where = 'text' or 'tail' for text units)."""
    units = []
    body = None
    for el in root.iter():
        if local(el.tag) == "body":
            body = el
            break
    if body is None:
        return units

    def add_elem_unit(el):
        target = _descend_single_wrapper(el)
        units.append(("elem", target, None))
        for d in target.iterdescendants():
            if isinstance(d.tag, str) and local(d.tag) == "a" and d.get("href") \
                    and has_words(_content_text(d)):
                # links with words: own unit (a token stands in the sentence)
                units.append(("elem", _descend_single_wrapper(d), None))

    def walk(el):
        tag = local(el.tag)
        if not isinstance(el.tag, str) or tag in SKIP_TAGS:
            return
        if _is_block(el) and not _has_block_descendant(el):
            if has_words(_content_text(el)):
                add_elem_unit(el)
            return
        # mixed or container element: loose text runs and inline children
        if has_words(el.text) and tag != "body":
            units.append(("text", el, "text"))
        for child in el:
            if not isinstance(child.tag, str):
                if has_words(child.tail) and tag != "body":
                    units.append(("text", child, "tail"))
                continue
            if _is_block(child):
                walk(child)
            elif local(child.tag) not in SKIP_TAGS and has_words(_content_text(child)):
                add_elem_unit(child)
            if has_words(child.tail) and tag != "body":
                units.append(("text", child, "tail"))

    walk(body)
    return units


def serialize_unit(el, all_elems_index):
    """Text of an 'elem' unit with inline markup turned into tokens and
    formatting spans recorded. Returns (text, tokens, spans) where tokens
    maps token number -> element index and spans lists formatting runs."""
    tokens, spans = {}, []
    parts = []

    glued = []  # tokens that sat right against the previous text (footnote marks)

    def emit_token(child):
        n = len(tokens)
        tokens[str(n)] = all_elems_index[child]
        before = "".join(parts)
        if before and not before[-1].isspace():
            glued.append(n)
        parts.append(f" {TOKEN_FMT.format(n)} ")

    def walk(node, in_format):
        if node.text:
            parts.append(node.text)
        for child in node:
            if not isinstance(child.tag, str):
                pass  # comment / PI: dropped
            else:
                tag = local(child.tag)
                text = _content_text(child)
                if tag == "a" and child.get("href") and has_words(text):
                    emit_token(child)  # translated as its own unit
                elif tag in ("br", "img", "image", "wbr") or tag in SKIP_TAGS or not has_words(text):
                    emit_token(child)
                elif tag in FORMAT_TAGS:
                    simple = not any(isinstance(d.tag, str) for d in child.iterdescendants())
                    if simple and not in_format:
                        spans.append({"tag": child.tag, "attrib": dict(child.attrib),
                                      "text": norm_ws(text).strip()})
                    walk(child, True)
                else:
                    walk(child, in_format)
            if child.tail:
                parts.append(child.tail)

    walk(el, False)
    text = norm_ws("".join(parts)).strip()
    text = re.sub(r"\s+([.,;:!?)\]])", r"\1", text)
    if glued:
        tokens["glued"] = glued
    return text, tokens, spans


# --------------------------------------------------------------------------
# step 1: extraction
# --------------------------------------------------------------------------

def extract_epub(path):
    require_lxml()
    pages = []
    with zipfile.ZipFile(path) as zf:
        _opf, docs = book_documents(zf)
        for pno, (doc_path, kind) in enumerate(docs, start=1):
            print(f"  documento {pno}/{len(docs)}", end="\r")
            try:
                tree = parse_xml(zf.read(doc_path))
            except Exception as e:
                print(f"\n  ! skipping {doc_path}: {e}")
                continue
            root = tree.getroot()
            elems = list(root.iter())
            index = {el: i for i, el in enumerate(elems)}
            blocks = []
            if kind == "ncx":
                for el in elems:
                    if local(el.tag) == "text" and el.getparent() is not None \
                            and local(el.getparent().tag) in ("navlabel", "doctitle", "docauthor") \
                            and has_words(el.text):
                        blocks.append(_block(len(blocks), norm_ws(el.text).strip(),
                                             {"kind": "text", "idx": index[el], "where": "text"}))
            else:
                for kind_u, el, where in find_units(root):
                    if kind_u == "elem":
                        text, tokens, spans = serialize_unit(el, index)
                        if not has_words(text):
                            continue
                        loc = {"kind": "elem", "idx": index[el], "tokens": tokens, "spans": spans}
                    else:
                        text = norm_ws(getattr(el, where)).strip()
                        loc = {"kind": "text", "idx": index[el], "where": where}
                    blocks.append(_block(len(blocks), text, loc))
            pages.append({"page": pno, "rect": None, "epub_doc": doc_path,
                          "epub_kind": kind, "blocks": blocks})
    total = sum(len(p["blocks"]) for p in pages)
    print(f"  {len(pages)} documento(s) do EPUB lidos, {total} trecho(s) de texto")
    return pages


def _block(i, text, loc):
    return {"block_id": i, "bbox": None, "class": "prose",
            "lines": [{"bbox": None, "text": text, "spans": []}], "epub": loc}


# --------------------------------------------------------------------------
# step 5: rebuild
# --------------------------------------------------------------------------

def _apply_text(el, where, translated):
    old = getattr(el, where) or ""
    lead = old[: len(old) - len(old.lstrip())]
    trail = old[len(old.rstrip()):]
    setattr(el, where, lead + translated.strip() + trail)


def _apply_elem(el, translated, loc, elems):
    """Rebuilds an element's content from the translated text: tokens become
    the original inline elements again, formatting runs are re-applied."""
    tok = loc.get("tokens", {})
    glued = set(tok.get("glued", []))
    token_els = {int(n): elems[i] for n, i in tok.items() if n != "glued" and i < len(elems)}
    spans = [s for s in loc.get("spans", []) if s.get("text")]

    # detach the token elements first (they are descendants of el)
    for t_el in token_els.values():
        parent = t_el.getparent()
        if parent is not None:
            # keep text that followed the element in place for the removal
            parent.remove(t_el)
        t_el.tail = None
    for child in list(el):
        el.remove(child)
    el.text = None

    pieces = []  # list of str or element
    pos, used = 0, set()
    for m in TOKEN_RE.finditer(translated):
        pieces.append(translated[pos:m.start()])
        n = int(m.group(1))
        if n in token_els and n not in used:
            pieces.append(token_els[n])
            used.add(n)
        pos = m.end()
    pieces.append(translated[pos:])
    for n in sorted(set(token_els) - used):  # dropped by the engine: keep at the end
        pieces.append(" ")
        pieces.append(token_els[n])

    # re-apply formatting runs found verbatim in the text pieces
    final = []
    for piece in pieces:
        if not isinstance(piece, str):
            final.append(piece)
            continue
        final.extend(_split_spans(piece, spans))

    # tidy spaces around tokens: "palavra  XQW0Q ." -> "palavra<x/>."
    last = None
    for piece in final:
        if isinstance(piece, str):
            text = re.sub(r"\s{2,}", " ", piece)
            if last is None:
                el.text = (el.text or "") + text.lstrip() if el.text is None else el.text + text
            else:
                last.tail = (last.tail or "") + text
        else:
            el.append(piece)
            last = piece
    if el.text is not None:
        el.text = el.text.lstrip() or None
    for child in el:
        if child.tail:
            child.tail = re.sub(r"^\s+([.,;:!?)\]])", r"\1", child.tail)
    _glue_tokens(el, {id(token_els[n]) for n in glued if n in token_els})


def _glue_tokens(el, glued_ids):
    """'palavra ³' -> 'palavra³': an inline element that touched the word
    before it in the original (footnote marks) touches it again; everything
    else (an index entry's page link, an image) keeps its space."""
    prev = None
    for child in el:
        if id(child) in glued_ids:
            if prev is None:
                if el.text:
                    el.text = el.text.rstrip()
            elif prev.tail:
                prev.tail = prev.tail.rstrip()
        prev = child


def _split_spans(text, spans):
    if not spans or not text:
        return [text]
    out = [text]
    for span in spans:
        new = []
        done = False
        for piece in out:
            if done or not isinstance(piece, str):
                new.append(piece)
                continue
            idx = piece.find(span["text"])
            if idx < 0:
                new.append(piece)
                continue
            new.append(piece[:idx])
            node = etree.Element(span["tag"], attrib=span["attrib"])
            node.text = span["text"]
            new.append(node)
            new.append(piece[idx + len(span["text"]):])
            done = True
        out = new
    return out


def _set_lang(root, lang):
    if local(root.tag) == "html":
        if root.get("lang") is not None or root.get(XML_LANG) is None:
            root.set("lang", lang)
        root.set(XML_LANG, lang)


def rebuild_epub(src, pages_data, translations, out_path, lang=None, sanitize=None):
    require_lxml()
    by_doc = {p["epub_doc"]: p for p in pages_data if p.get("epub_doc")}
    changed_docs, applied = {}, 0
    with zipfile.ZipFile(src) as zin:
        opf_path, _docs = book_documents(zin)
        for n, (doc_path, pdata) in enumerate(by_doc.items(), start=1):
            print(f"  documento {n}/{len(by_doc)}", end="\r")
            todo = [(b, translations.get((pdata["page"], b["block_id"]))) for b in pdata["blocks"]]
            todo = [(b, t) for b, t in todo if t and isinstance(t.get("translation"), str)
                    and t["translation"].strip() and not t.get("untranslated")]
            if not todo and not (lang and pdata.get("epub_kind") == "xhtml"):
                continue
            tree = parse_xml(zin.read(doc_path))
            root = tree.getroot()
            elems = list(root.iter())
            # resolve every target BEFORE changing anything (indices refer to
            # the original document order)
            resolved = []
            for b, t in todo:
                loc = b["epub"]
                if loc["idx"] >= len(elems):
                    continue
                resolved.append((loc, elems[loc["idx"]], t["translation"]))
            # inner units (links inside a paragraph) first: their element is
            # moved, not copied, into the paragraph afterwards
            resolved.sort(key=lambda r: -_depth(r[1]))
            for loc, el, text in resolved:
                if sanitize:
                    text = sanitize(text)
                if loc["kind"] == "text":
                    _apply_text(el, loc["where"], text)
                else:
                    _apply_elem(el, text, loc, elems)
                applied += 1
            if lang and pdata.get("epub_kind") == "xhtml":
                _set_lang(root, lang)
            changed_docs[doc_path] = etree.tostring(tree, xml_declaration=True, encoding="utf-8")

        if lang:
            try:
                opf = parse_xml(zin.read(opf_path))
                for el in opf.iter():
                    if local(el.tag) == "language":
                        el.text = lang
                changed_docs[opf_path] = etree.tostring(opf, xml_declaration=True, encoding="utf-8")
            except Exception as e:
                print(f"\n  ! could not set the book language: {e}")

        tmp = out_path + ".tmp"
        with zipfile.ZipFile(tmp, "w") as zout:
            infos = zin.infolist()
            # the "mimetype" file must come first and uncompressed
            infos.sort(key=lambda i: i.filename != "mimetype")
            for info in infos:
                data = changed_docs.get(info.filename)
                if data is None:
                    data = zin.read(info.filename)
                if info.filename == "mimetype":
                    zout.writestr(info, data, compress_type=zipfile.ZIP_STORED)
                else:
                    zout.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED)
    os.replace(tmp, out_path)
    print(f"  {len(by_doc)} documento(s), {applied} trecho(s) substituídos")
    return out_path


def _depth(el):
    d = 0
    while el is not None:
        el = el.getparent()
        d += 1
    return d
