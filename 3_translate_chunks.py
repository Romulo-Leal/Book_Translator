"""
Step 3 of the PDF translation pipeline - automated translation.

Fills in chunk_<i>_out.json from chunk_<i>_in.json (produced by
2_prepare_chunks.py) using one of these engines:

  --provider argos      (default) Argos Translate - runs OFFLINE on your own
                        computer: no API, no account, no request or daily
                        limit, nothing to get blocked. Install once with
                        `pip install argostranslate`; the first run downloads
                        the language model (~100 MB) automatically. Quality
                        is a little below Google's. The model runs directly
                        on CTranslate2, many sentences per call (--batch-size,
                        --batch-tokens, --beam, --threads tune speed vs RAM).
  --provider google     Google Translate's free public endpoint, via
                        `pip install deep-translator`. Better quality, but
                        Google limits it to ~5 requests/second and ~200k
                        requests/day per IP and temporarily blocks IPs that
                        go over - a problem on very large documents.
  --provider mymemory   MyMemory (mymemory.translated.net), also via
                        deep-translator. Only ~5000-10000 words/day without
                        --email, so only useful for small documents.

## glossary.json

Every term in glossary.json's "preserve" array is swapped for an opaque
placeholder (XQZ<n>Q) before translation and restored afterward, so brand
names, hardware labels etc. come back untouched. Placeholders the engine
returns lowercased or split with spaces are still recognized. Edit
glossary.json for your own document (or see README for running without it).

## Line-count integrity

For "single"/"list"/"image_text" units each line is translated with its own
call rather than joined into one request: the engines happily merge or
reflow lines joined by newlines, which would break the 1-line-in/1-line-out
contract 5_rebuild.py depends on.

## Saving, resuming and stopping

  - Strings are translated in document order, and each chunk_<i>_out.json is
    written as soon as that chunk is finished - plus a checkpoint of every
    chunk in progress every --save-every seconds (default 30).
  - Ctrl+C stops right away and saves everything translated so far. (Closing
    the window also works; at most the last --save-every seconds are lost.)
  - Re-running the same command resumes: finished strings are kept, missing
    ones and ones that failed earlier ("untranslated" markers) are retried.
  - Identical strings are translated once and reused everywhere.
  - Strings with nothing to translate (only numbers/punctuation, e.g.
    "(1995)", or only glossary terms) are copied through without a request.

## Quality guards

  - ALL-CAPS lines are translated in normal case and capitalized again
    (the offline model translates capitals badly).
  - Output that is clearly not a translation (wiki/HTML markup such as
    "<br clear=left>== Ligações externas ==", one word repeated over and
    over, or a result far longer than the source) is discarded and the
    original text kept; these are listed at the end of the run.
  - --reuse OLD_CHUNKS_DIR reuses the translations of a previous run for
    every unchanged source string after steps 1-2 were run again.

## When Google blocks you (google/mymemory only)

A "too many requests" answer means the server has blocked this IP for a
while. Retrying just extends the block, so instead of burning through the
queue the whole run pauses (1 min, then 2, 5, 10, 15...) and continues on
its own once the block lifts. If the block outlasts --max-block-wait minutes
(default 120 - e.g. the daily quota is used up) the run saves and exits;
nothing is marked as failed, so just run the same command later - or switch
to --provider argos, which has no limits at all.

Usage:
    python 3_translate_chunks.py chunks --source en --target pt
    python 3_translate_chunks.py chunks --source en --target pt --provider google
    python 3_translate_chunks.py chunks --source en --target pt --provider mymemory --email you@example.com
"""
import argparse
import ctypes
import gc
import glob
import json
import os
import re
import struct
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait


class BlockedTooLong(Exception):
    """The online service kept blocking us past --max-block-wait."""


class Stopped(Exception):
    """The run is shutting down (Ctrl+C or BlockedTooLong elsewhere)."""


class FatalEngineError(Exception):
    """The engine itself can't work (e.g. out of memory) - retrying every
    remaining string would only mark the whole document as failed."""


def is_fatal_error(err):
    if isinstance(err, MemoryError):
        return True
    msg = str(err).lower()
    return any(k in msg for k in ("failed to allocate", "out of memory", "bad_alloc",
                                   "cannot allocate", "not enough memory"))


STOP = threading.Event()


# --------------------------------------------------------------------------
# glossary protection
# --------------------------------------------------------------------------

def load_glossary(path):
    if not path or not os.path.exists(path):
        print(f"Note: no glossary at {path!r} - translating with NO term protection.")
        return []
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    # longest first (so "DigiTech Whammy" wins over "DigiTech"), ties
    # alphabetical so the order - and the placeholder numbers - never vary
    return sorted({t for t in data.get("preserve", []) if t and t.strip()}, key=lambda t: (-len(t), t))


def _term_pattern(term):
    # Word-boundary aware so a short term (e.g. "Control In") can't match
    # as a prefix of an unrelated longer word (e.g. "Control Input").
    prefix = r"\b" if re.match(r"\w", term[0]) else ""
    suffix = r"\b" if re.search(r"\w$", term) else ""
    return prefix + re.escape(term) + suffix


# The engines sometimes return a placeholder slightly mangled - lowercased
# ("xqz3q") or with spaces inserted ("XQZ 3 Q") - so restore tolerantly.
_TOKEN_RE = re.compile(r"X\s?Q\s?Z\s?(\d+)\s?Q", re.IGNORECASE)


def make_protector(terms):
    mapping = [(re.compile(_term_pattern(t)), f"XQZ{i}Q") for i, t in enumerate(terms)]

    def protect(text):
        for pattern, tok in mapping:
            text = pattern.sub(lambda _m, tok=tok: tok, text)
        return text

    def restore(text):
        def sub(m):
            i = int(m.group(1))
            return terms[i] if 0 <= i < len(terms) else m.group(0)
        return _TOKEN_RE.sub(sub, text)

    return protect, restore


_HAS_WORD_RE = re.compile(r"[^\W\d_]{2,}")


# EPUB inline-markup placeholders (links, footnote marks, images - see
# epub_support.py); restored by 5_rebuild.py, ignored when judging content
_TAG_TOKEN_RE = re.compile(r"X\s?Q\s?W\s?\d+\s?Q", re.IGNORECASE)


def strip_tokens(text):
    return _TAG_TOKEN_RE.sub(" ", _TOKEN_RE.sub(" ", text))


_URL_LIKE_RE = re.compile(r"^(?:\S+://\S+|www\.\S+|\S+@\S+\.\w+|(?:doi\.org/|doi:)\S+|"
                          r"[\w-]+(?:\.[\w-]+)+/\S*|[\w-]+\.(?:com|org|net|gov|edu|io|br)\b\S*)$",
                          re.IGNORECASE)


def needs_translation(protected_text):
    """False for strings with nothing to translate: no actual words once
    glossary placeholders are removed - "(1995)", "(1983, 70*)", "p. 12", a
    lone brand name - or a bare web address / DOI / e-mail, which a
    translator would only mangle."""
    bare = strip_tokens(protected_text).strip().strip(".,;:()[]<>\"'")
    if _URL_LIKE_RE.match(bare):
        return False
    return bool(_HAS_WORD_RE.search(bare))


_SENTENCE_END_RE = re.compile(r"(?<=[.!?;:])\s+")
# a sentence ends at . ! ? followed by a space and something that can start
# a sentence; abbreviations ("e.g.", "Dr.", "R. E. Schultes", "p. 24") are
# glued back afterwards
_SENT_START = r"(?=[\"\u201c\u2018(\[A-Z0-9])"
_SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+" + _SENT_START
                            + r"|(?<=[.!?][\"\u201d\u2019')\]])\s+" + _SENT_START)
_ABBREV_RE = re.compile(r"(?:\b[A-Za-z]|\b(?:e\.g|i\.e|cf|vs|ca|approx|Dr|Mr|Mrs|Ms|Prof|St|"
                        r"No|Nos|Vol|Vols|vol|pp?|ed|eds|Ed|Eds|fig|Fig|ff?|al|etc|"
                        r"Jr|Sr|Inc|Co|Ltd|var|ssp|subsp|spp?|sect|Chap|ch))\.$")
MAX_PIECE_CHARS = 400


def split_sentences(text):
    """Sentence-sized pieces for the model (it is trained on sentences, and
    shorter inputs are faster and need far less memory)."""
    text = text.strip()
    if not text:
        return []
    raw = _SENT_SPLIT_RE.split(text)
    sentences = []
    for part in raw:
        if sentences and _ABBREV_RE.search(sentences[-1]):
            sentences[-1] += " " + part
        else:
            sentences.append(part)
    out = []
    for sent in sentences:
        out.extend(split_for_translation(sent, MAX_PIECE_CHARS) if len(sent) > MAX_PIECE_CHARS else [sent])
    return [p for p in out if p.strip()]
_SOFT_BREAK_RE = re.compile(r"(?<=[,)\]])\s+")


def split_for_translation(text, max_chars):
    """Splits text into pieces of at most ~max_chars, preferring sentence
    ends, then commas/brackets, then plain spaces (never inside a word, so
    glossary placeholders stay intact)."""
    text = text.strip()
    if len(text) <= max_chars:
        return [text] if text else []
    out = []
    for splitter in (_SENTENCE_END_RE, _SOFT_BREAK_RE, re.compile(r"\s+")):
        parts = [p for p in splitter.split(text) if p.strip()]
        if len(parts) > 1:
            cur = ""
            for part in parts:
                if cur and len(cur) + 1 + len(part) > max_chars:
                    out.extend(split_for_translation(cur, max_chars))
                    cur = part
                else:
                    cur = f"{cur} {part}" if cur else part
            if cur:
                out.extend(split_for_translation(cur, max_chars))
            return out
    # one enormous "word" (e.g. a URL) - send as is
    return [text]


_GARBAGE_MARKERS = ("<br", "</", "==", "[[", "]]", "{{", "}}", "http", "www.", "|", "&nbsp")
_REPEAT_RE = re.compile(r"\b(\w+)(?:\W+\1\b){4,}", re.IGNORECASE)


def looks_garbage(src, out):
    """Neural engines occasionally "hallucinate" instead of translating -
    typically on short ALL-CAPS lines such as names ("ALBERT HOFMANN, PH.D."
    once came back as "<br clear=left>== Ligações externas =="), which is
    Wikipedia markup from the model's training data - or get stuck repeating
    one word. Such output is never kept."""
    low_src, low_out = src.lower(), out.lower()
    if any(m in low_out and m not in low_src for m in _GARBAGE_MARKERS):
        return True
    if len(out) > 3 * len(src) + 30:
        return True
    if _REPEAT_RE.search(out) and not _REPEAT_RE.search(src):
        return True
    return False


def is_all_caps(text):
    letters = [c for c in strip_tokens(text) if c.isalpha()]
    return len(letters) >= 3 and all(c.isupper() for c in letters)


def memory_report():
    """'Python 64-bit | RAM 3.1 of 8.0 GB free | virtual memory 5.2 GB free'"""
    bits = struct.calcsize("P") * 8
    parts = [f"Python {bits}-bit"]
    try:
        if os.name == "nt":
            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            m = MEMORYSTATUSEX()
            m.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
                gb = 1024 ** 3
                parts.append(f"RAM {m.ullAvailPhys / gb:.1f} of {m.ullTotalPhys / gb:.1f} GB free")
                parts.append(f"virtual memory {m.ullAvailPageFile / gb:.1f} of "
                             f"{m.ullTotalPageFile / gb:.1f} GB free")
        else:
            gb = 1024 ** 3
            total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
            avail = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_AVPHYS_PAGES")
            parts.append(f"RAM {avail / gb:.1f} of {total / gb:.1f} GB free")
    except Exception:
        pass
    return " | ".join(parts)


ZERO_WIDTH_RE = re.compile("[​‌‍﻿]")


def strip_zero_width(text):
    # Google's free endpoint sometimes leaks zero-width characters, which the
    # PDF's built-in fonts render as visible "??".
    return ZERO_WIDTH_RE.sub("", text)


# --------------------------------------------------------------------------
# engines
# --------------------------------------------------------------------------

class ArgosEngine:
    """Offline translation with an Argos Translate language model, run
    directly on CTranslate2 in large batches.

    Going through argostranslate's own translate() was both slow and memory
    hungry: it imports Stanza + PyTorch (often 1+ GB of RAM) just to split
    sentences, and translates one string per call, leaving the CPU mostly
    idle. Here only `argostranslate.package` is used (to download/locate the
    model); sentences are split with a simple rule, and hundreds of them go
    through the model per call - typically several times faster."""
    batched = True

    def __init__(self, source, target, threads, beam, max_batch_tokens):
        try:
            import argostranslate.package as apkg  # light: no Stanza / PyTorch
            import ctranslate2
        except ImportError:
            raise SystemExit("--provider argos needs Argos Translate: pip install argostranslate")

        def find():
            for p in apkg.get_installed_packages():
                if p.from_code == source and p.to_code == target:
                    return p
            return None

        pkg = find()
        if pkg is None:
            print(f"Downloading the offline {source}->{target} language model "
                  f"(first run only, ~100 MB)...")
            apkg.update_package_index()
            if not apkg.install_package_for_language_pair(source, target):
                available = sorted({f"{p.from_code}->{p.to_code}"
                                    for p in apkg.get_available_packages()})
                raise SystemExit(f"Argos Translate has no {source}->{target} model. "
                                 f"Available pairs: {', '.join(available)}")
            pkg = find()
        if pkg is None or getattr(pkg, "tokenizer", None) is None:
            raise SystemExit(f"could not load the Argos {source}->{target} model")

        self.tokenizer = pkg.tokenizer
        self.target_prefix = getattr(pkg, "target_prefix", "") or ""
        self.beam = max(1, beam)
        self.max_batch_tokens = max_batch_tokens
        # int8 weights: ~4x less RAM than float32 and faster on CPU
        self.suspicious = []  # (source piece, rejected output) - filled per sentence
        self.translator = ctranslate2.Translator(
            str(pkg.package_path / "model"), device="cpu", compute_type="int8",
            inter_threads=1, intra_threads=threads)

    def translate_many(self, texts):
        """Translates a list of strings in one model call. ALL-CAPS strings
        are translated in normal case and capitalized again (the model
        handles capitals badly and tends to hallucinate on them)."""
        pieces, owners, caps = [], [], []
        for ti, text in enumerate(texts):
            is_caps = is_all_caps(text)
            caps.append(is_caps)
            for piece in split_sentences(text.title() if is_caps else text):
                pieces.append(piece)
                owners.append(ti)
        if not pieces:
            return [""] * len(texts)

        tokens = [self.tokenizer.encode(p) for p in pieces]
        prefix = [[self.target_prefix]] * len(tokens) if self.target_prefix else None
        results = self.translator.translate_batch(
            tokens, target_prefix=prefix, replace_unknowns=True,
            max_batch_size=self.max_batch_tokens, batch_type="tokens",
            beam_size=self.beam, length_penalty=0.2,
            # a sentence never needs more than ~2x its length (+ margin):
            # stops the rare runaway output early instead of at 256 tokens
            max_decoding_length=min(256, 2 * max(len(t) for t in tokens) + 16))

        out = [[] for _ in texts]
        for owner, res in zip(owners, results):
            value = self.tokenizer.decode(res.hypotheses[0])
            if self.target_prefix and value.startswith(self.target_prefix):
                value = value[len(self.target_prefix):]
            out[owner].append(value.strip())
        # nonsense is judged per SENTENCE: one bad sentence keeps only itself
        # in the original language, not the whole paragraph
        flat = 0
        for ti in range(len(texts)):
            for j in range(len(out[ti])):
                src_piece = pieces[flat]
                if looks_garbage(src_piece, out[ti][j]):
                    self.suspicious.append((src_piece, out[ti][j]))
                    out[ti][j] = src_piece
                flat += 1
        return [(" ".join(parts).upper() if is_caps else " ".join(parts))
                for parts, is_caps in zip(out, caps)]


# MyMemory wants region-tagged locales ("en-US", "pt-BR"), not bare codes.
MYMEMORY_LOCALE_DEFAULTS = {"en": "en-US", "pt": "pt-BR"}


class OnlineEngine:
    """Google / MyMemory through deep-translator, one engine per thread and
    one persistent HTTP connection per thread (keep-alive)."""
    parallel = True

    def __init__(self, provider, source, target, email):
        try:
            import deep_translator.google as google_mod
            import deep_translator.mymemory as mymemory_mod
            import requests
            from deep_translator import GoogleTranslator, MyMemoryTranslator
            from deep_translator.exceptions import TooManyRequests
        except ImportError:
            raise SystemExit(f"--provider {provider} needs deep-translator: pip install deep-translator")

        sessions = threading.local()

        class PooledGet:
            # deep-translator calls requests.get() directly - a new TCP+TLS
            # handshake per call; reuse one Session per thread instead.
            @staticmethod
            def get(*args, **kwargs):
                s = getattr(sessions, "s", None)
                if s is None:
                    s = sessions.s = requests.Session()
                return s.get(*args, **kwargs)

        google_mod.requests = PooledGet
        mymemory_mod.requests = PooledGet
        self.TooManyRequests = TooManyRequests

        def make():
            if provider == "google":
                return GoogleTranslator(source=source, target=target)
            kwargs = {"source": MYMEMORY_LOCALE_DEFAULTS.get(source, source),
                      "target": MYMEMORY_LOCALE_DEFAULTS.get(target, target)}
            if email:
                kwargs["email"] = email
            return MyMemoryTranslator(**kwargs)

        self.make = make
        self.local = threading.local()
        self.provider = provider
        self.throttle = None  # set by main(); used between pieces of long texts

    # longest text one request accepts (Google's free endpoint: 5000 chars,
    # MyMemory: 500); longer paragraphs are sent in sentence-sized pieces
    MAX_CHARS = {"google": 4500, "mymemory": 450}

    def is_block(self, err):
        if isinstance(err, self.TooManyRequests):
            return True
        msg = str(err).lower()
        return "too many requests" in msg or "429" in msg

    def translate(self, text):
        eng = getattr(self.local, "eng", None)
        if eng is None:
            eng = self.local.eng = self.make()
        limit = self.MAX_CHARS.get(self.provider, 4500)
        if len(text) <= limit:
            return eng.translate(text)
        parts = []
        for k, piece in enumerate(split_for_translation(text, limit)):
            if k and self.throttle:
                self.throttle.wait_turn()  # each piece is a request of its own
            out = eng.translate(piece)
            if out is None or not str(out).strip():
                raise ValueError("empty response from translation engine")
            parts.append(str(out).strip())
        return " ".join(parts)


# --------------------------------------------------------------------------
# pacing / block handling (online engines only)
# --------------------------------------------------------------------------

class Throttle:
    """One shared request pace for all threads, plus a shared pause when the
    server says "too many requests": the IP is blocked for a while, and
    every request during the block only prolongs it, so everyone waits."""

    PAUSES = [60, 120, 300, 600, 900]  # seconds; then 900 repeatedly

    def __init__(self, rate, max_block_wait_s):
        self.rate = rate
        self.base_rate = rate
        self.lock = threading.Lock()
        self.next_slot = 0.0
        self.paused_until = 0.0
        self.strikes = 0
        self.block_started = None
        self.max_block_wait_s = max_block_wait_s

    def wait_turn(self):
        while True:
            if STOP.is_set():
                raise Stopped()
            with self.lock:
                now = time.monotonic()
                paused = now < self.paused_until
                if paused:
                    delay = self.paused_until - now
                else:
                    start = max(now, self.next_slot)
                    if self.rate > 0:
                        self.next_slot = start + 1.0 / self.rate
                    delay = start - now
            if paused:
                STOP.wait(min(delay, 1.0))
                continue
            if delay > 0 and STOP.wait(delay):
                raise Stopped()
            # a block may have started while we waited for our slot
            if time.monotonic() >= self.paused_until:
                return

    def blocked(self):
        with self.lock:
            now = time.monotonic()
            if now < self.paused_until:
                return  # another thread already reported this block
            if self.block_started is None:
                self.block_started = now
            if now - self.block_started > self.max_block_wait_s:
                raise BlockedTooLong()
            pause = self.PAUSES[min(self.strikes, len(self.PAUSES) - 1)]
            self.strikes += 1
            self.paused_until = now + pause
            self.next_slot = self.paused_until
            if self.rate > 0.5:
                self.rate = max(0.5, self.rate * 0.75)
        when = f"{pause // 60} min" if pause >= 60 else f"{pause} s"
        print(f"\n  ! The server is temporarily blocking requests (too many requests). "
              f"Pausing {when} and then continuing automatically "
              f"(Ctrl+C to stop and save).", flush=True)

    def success(self):
        with self.lock:
            self.strikes = 0
            self.block_started = None
            # creep back toward the configured pace after a slowdown
            if 0 < self.rate < self.base_rate:
                self.rate = min(self.base_rate, self.rate * 1.02)


def make_translate_fn(engine, throttle, retries, failures, suspicious):
    """Returns translate(text) -> (text, ok). On a permanent (non-block)
    failure the original text comes back with ok=False so it is marked as
    untranslated and retried next run. A block never counts as a failure."""

    def translate(text):
        last_err = None
        attempt = 0
        while attempt < retries:
            if STOP.is_set():
                raise Stopped()
            if throttle:
                throttle.wait_turn()
            try:
                out = engine.translate(text)
                if out is None or not str(out).strip():
                    raise ValueError("empty response from translation engine")
                if throttle:
                    throttle.success()
                out = strip_zero_width(str(out))
                if looks_garbage(text, out):
                    # retrying gives the same output (engines are deterministic):
                    # keep the original text instead of printing nonsense
                    with suspicious[1]:
                        suspicious[0].append((text, out))
                    return text, True
                return out, True
            except (Stopped, BlockedTooLong, FatalEngineError):
                raise
            except Exception as e:
                if is_fatal_error(e):
                    STOP.set()  # stop the other queued strings right away too
                    raise FatalEngineError(f"{e} (while translating a {len(text)}-character "
                                           f"string: {text[:50]!r}...)")
                if throttle and getattr(engine, "is_block", None) and engine.is_block(e):
                    throttle.blocked()  # pauses everyone; not counted as an attempt
                    continue
                last_err = e
                attempt += 1
                if STOP.wait(min(30.0, 1.0 * (2 ** attempt))):
                    raise Stopped()
        print(f"\n  ! translation failed after {retries} attempts, kept in the original "
              f"language: {text[:60]!r} ({last_err})", flush=True)
        with failures[1]:
            failures[0].append(text)
        return text, False

    return translate


# --------------------------------------------------------------------------
# chunk bookkeeping
# --------------------------------------------------------------------------

def build_slots(din, existing_units):
    """For one chunk: which (unit, line) slots still need translating, keeping
    finished ones from an earlier/partial run and retrying ones marked as
    untranslated. Returns (out_units, pending {(idx, "prose"|line): text})."""
    out_units = [None] * len(din["units"])
    pending = {}

    for idx, u in enumerate(din["units"]):
        prior = existing_units.get((u["page"], u["block_id"])) or {}

        if u["class"] == "prose":
            prior_text = prior.get("translation")
            if isinstance(prior_text, str) and prior_text.strip() and not prior.get("untranslated"):
                out_units[idx] = prior
                continue
            out_units[idx] = {"page": u["page"], "block_id": u["block_id"],
                              "class": "prose", "translation": None}
            pending[(idx, "prose")] = u["text"]
        else:
            prior_tr = prior.get("translations")
            if not (isinstance(prior_tr, list) and len(prior_tr) == len(u["lines"])):
                prior_tr = [None] * len(u["lines"])
            retry = set(prior.get("untranslated_lines") or [])
            translations = []
            for li, ln in enumerate(u["lines"]):
                if ln["skip"]:
                    translations.append(ln["text"])
                elif isinstance(prior_tr[li], str) and li not in retry:
                    translations.append(prior_tr[li])
                else:
                    translations.append(None)
                    pending[(idx, li)] = ln["text"]
            unit = {"page": u["page"], "block_id": u["block_id"],
                    "class": u["class"], "translations": translations}
            still_failed = sorted(retry & {li for (i, li) in pending if i == idx})
            if still_failed:
                unit["untranslated_lines"] = still_failed  # until retried successfully
            out_units[idx] = unit

    return out_units, pending


def load_translation_memory(old_dir):
    """source text -> translation from a previous run's chunk folder, so
    re-extracting the PDF (new block ids) doesn't mean translating the
    whole document again: every string whose source text is unchanged is
    reused. ALL-CAPS strings and nonsense outputs are left out, so they get
    translated again with the current fixes."""
    memory = {}
    for in_path in glob.glob(os.path.join(old_dir, "chunk_*_in.json")):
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
                pairs = [(u["text"], o.get("translation"), o.get("untranslated"))]
            else:
                tr = o.get("translations") or []
                bad = set(o.get("untranslated_lines") or [])
                pairs = [(ln["text"], tr[i] if i < len(tr) else None, i in bad)
                         for i, ln in enumerate(u["lines"]) if not ln["skip"]]
            for src, dst, failed in pairs:
                if (failed or not isinstance(dst, str) or not dst.strip()
                        or dst.strip() == src.strip() or is_all_caps(src) or looks_garbage(src, dst)):
                    continue
                memory[src] = dst
    return memory


def write_chunk(c):
    dout = {"chunk": c["chunk_num"], "units": c["out_units"]}
    tmp = c["out_path"] + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dout, f, ensure_ascii=False, indent=1)
    os.replace(tmp, c["out_path"])  # atomic: never leaves a half-written file
    c["dirty"] = False


def apply_result(c, idx, which, restored, ok):
    unit = c["out_units"][idx]
    if which == "prose":
        unit["translation"] = restored
        if ok:
            unit.pop("untranslated", None)
        else:
            unit["untranslated"] = True
    else:
        unit["translations"][which] = restored
        failed = set(unit.get("untranslated_lines") or [])
        (failed.discard if ok else failed.add)(which)
        if failed:
            unit["untranslated_lines"] = sorted(failed)
        else:
            unit.pop("untranslated_lines", None)
    c["remaining"] -= 1
    c["dirty"] = True


def _finish(text, out, ok, suspicious):
    """Common post-processing of one engine result."""
    if ok and looks_garbage(text, out):
        suspicious.append((text, out))
        return text, True
    return out, ok


def translate_all_batched(chunks_info, to_send, slots_by_text, engine, restore,
                          batch_size, save_every, failures, suspicious):
    """Offline engine: strings go through the model `batch_size` at a time,
    in document order. If memory runs out, the batch is retried smaller
    automatically (down to 1) before giving up."""
    total = sum(c["remaining"] for c in chunks_info)
    done = 0
    last_save = time.monotonic()
    t0 = time.monotonic()
    i, bs = 0, min(8, batch_size)  # small first batch: progress shows up right away
    ok_streak = 0
    had_oom = False
    interrupted = None
    try:
        while i < len(to_send):
            batch = to_send[i:i + bs]
            try:
                outs = engine.translate_many(batch)
                oks = [bool(o and o.strip()) for o in outs]
            except Exception as e:
                if is_fatal_error(e) and bs > 1:
                    bs, ok_streak, had_oom = max(1, bs // 4), 0, True
                    gc.collect()
                    print(f"\n  ! out of memory - continuing with smaller batches ({bs} strings)", flush=True)
                    continue
                if is_fatal_error(e):
                    raise FatalEngineError(f"{e} (while translating {batch[0][:50]!r}...)")
                # a non-memory error: find the culprit string by translating one by one
                outs, oks = [], []
                for text in batch:
                    try:
                        o = engine.translate_many([text])[0]
                        outs.append(o)
                        oks.append(bool(o and o.strip()))
                    except Exception as e2:
                        if is_fatal_error(e2):
                            raise FatalEngineError(str(e2))
                        print(f"\n  ! translation failed, kept in the original language: "
                              f"{text[:60]!r} ({e2})", flush=True)
                        failures.append(text)
                        outs.append(text)
                        oks.append(False)
            for text, out, ok in zip(batch, outs, oks):
                if not ok and text not in failures:
                    failures.append(text)
                out, ok = _finish(text, out if ok else text, ok, suspicious)
                restored = restore(strip_zero_width(out))
                for ci, (idx, which) in slots_by_text[text]:
                    c = chunks_info[ci]
                    apply_result(c, idx, which, restored, ok)
                    done += 1
                    if c["remaining"] == 0:
                        write_chunk(c)
            i += len(batch)
            if bs < batch_size and not had_oom:
                bs = batch_size  # the first small batch went fine: full speed
            elif bs < batch_size:
                ok_streak += 1
                if ok_streak >= 25:  # memory pressure may have been temporary: grow back slowly
                    bs, ok_streak = min(batch_size, bs * 2), 0
            elapsed = time.monotonic() - t0
            rate = i / elapsed if elapsed > 0 else 0
            eta = (len(to_send) - i) / rate if rate > 0 else 0
            print(f"  {done} traduzidos, {max(0, total - done)} restantes "
                  f"({rate:.1f}/s, faltam ~{eta / 60:.0f} min)   ", end="\r", flush=True)
            if time.monotonic() - last_save >= save_every:
                for c in chunks_info:
                    if c["dirty"]:
                        write_chunk(c)
                last_save = time.monotonic()
    except KeyboardInterrupt:
        interrupted = KeyboardInterrupt()
    except FatalEngineError as e:
        interrupted = e
    finally:
        for c in chunks_info:
            if c["dirty"]:
                write_chunk(c)
    print()
    return done, total, interrupted


def translate_all(chunks_info, translate, restore, workers, save_every, engine=None,
                  batch_size=64, failures=None, suspicious=None):
    """Translates every pending slot through one shared thread pool, in
    document order (so chunks finish - and get saved - one after another),
    translating each distinct string only once."""
    slots_by_text = {}  # insertion order = document order
    for ci, c in enumerate(chunks_info):
        for slot, text in c["protected_by_slot"].items():
            slots_by_text.setdefault(text, []).append((ci, slot))

    for c in chunks_info:
        if c["remaining"] == 0:
            write_chunk(c)

    # strings without real words: copy through, no request needed
    to_send = []
    for text, slots in slots_by_text.items():
        if needs_translation(text):
            to_send.append(text)
        else:
            for ci, (idx, which) in slots:
                apply_result(chunks_info[ci], idx, which, restore(text), True)
    for c in chunks_info:
        if c["remaining"] == 0 and c["dirty"]:
            write_chunk(c)

    total = sum(c["remaining"] for c in chunks_info)
    print(f"{len(to_send)} distinct string(s) to translate ({total} slot(s)); "
          f"{len(slots_by_text) - len(to_send)} copied as-is (no words to translate)\n")

    if engine is not None and getattr(engine, "batched", False):
        print("  translating the first strings...", end="\r", flush=True)
        return translate_all_batched(chunks_info, to_send, slots_by_text, engine, restore,
                                     batch_size, save_every, failures[0], suspicious[0])

    done = 0
    last_save = time.monotonic()
    pool = ThreadPoolExecutor(max_workers=max(1, workers))
    futures = {pool.submit(translate, text): text for text in to_send}
    pending = set(futures)
    interrupted = None
    try:
        while pending:
            # a short timeout keeps Ctrl+C responsive (on Windows a blocking
            # wait can't be interrupted) and drives the periodic checkpoint
            finished, pending = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
            for fut in finished:
                text = futures[fut]
                try:
                    translated, ok = fut.result()
                except Stopped:
                    continue
                except (BlockedTooLong, FatalEngineError) as e:
                    interrupted = e
                    STOP.set()
                    continue
                restored = restore(translated)
                for ci, (idx, which) in slots_by_text[text]:
                    c = chunks_info[ci]
                    apply_result(c, idx, which, restored, ok)
                    done += 1
                    if c["remaining"] == 0:
                        write_chunk(c)
                print(f"  {done} traduzidos, {max(0, total - done)} restantes   ", end="\r", flush=True)
            if interrupted:
                break
            if time.monotonic() - last_save >= save_every:
                for c in chunks_info:
                    if c["dirty"]:
                        write_chunk(c)
                last_save = time.monotonic()
    except KeyboardInterrupt:
        interrupted = KeyboardInterrupt()
    finally:
        if interrupted or pending:
            STOP.set()
            pool.shutdown(wait=False, cancel_futures=True)
        else:
            pool.shutdown(wait=True)
        for c in chunks_info:
            if c["dirty"]:
                write_chunk(c)
    print()
    return done, total, interrupted


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def chunk_number(path):
    m = re.search(r"chunk_(\d+)_in\.json$", path)
    return int(m.group(1)) if m else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("chunks_dir", help="Directory with chunk_<i>_in.json files (from 2_prepare_chunks.py)")
    ap.add_argument("--source", default="en", help="Source language code (default: en)")
    ap.add_argument("--target", default="pt", help="Target language code (default: pt)")
    ap.add_argument("--provider", choices=["argos", "google", "mymemory"], default="argos",
                    help="argos = offline, no limits (default); google / mymemory = free online services")
    ap.add_argument("--email", default=None, help="Email to raise MyMemory's free daily quota (mymemory only)")
    ap.add_argument("--glossary", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "glossary.json"),
                    help="Terms to keep untranslated (default: glossary.json next to this script)")
    ap.add_argument("--workers", type=int, default=None,
                    help="Concurrent requests for google/mymemory (default: 4). Ignored for argos.")
    ap.add_argument("--rate-limit", type=float, default=None,
                    help="Max requests/second for google/mymemory, all workers combined "
                         "(default: 3 for google, unlimited for mymemory)")
    ap.add_argument("--retries", type=int, default=4,
                    help="Attempts per string for real errors (default: 4). Server blocks "
                         "don't count - those pause the run instead.")
    ap.add_argument("--max-block-wait", type=float, default=120,
                    help="Minutes to keep waiting out a server block before saving and "
                         "exiting (default: 120)")
    ap.add_argument("--threads", type=int, default=None,
                    help="CPU threads for --provider argos (default: half your cores, max 8)")
    ap.add_argument("--batch-size", type=int, default=64,
                    help="Strings per model call for --provider argos (default: 64). Bigger = "
                         "faster but more RAM; it is reduced automatically if memory runs out.")
    ap.add_argument("--batch-tokens", type=int, default=1024,
                    help="Max tokens processed together inside one call (default: 1024) - "
                         "the main RAM knob for --provider argos")
    ap.add_argument("--beam", type=int, default=2,
                    help="Beam size for --provider argos: 1 = fastest, 2 = default, 4 = "
                         "slightly better quality, slower")
    ap.add_argument("--reuse", default=None, metavar="OLD_CHUNKS_DIR",
                    help="Reuse translations from a previous run's chunks folder for every "
                         "string whose source text is unchanged (after re-running steps 1-2)")
    ap.add_argument("--save-every", type=float, default=30,
                    help="Seconds between progress checkpoints (default: 30)")
    args = ap.parse_args()

    in_paths = sorted(glob.glob(os.path.join(args.chunks_dir, "chunk_*_in.json")), key=chunk_number)
    if not in_paths:
        raise SystemExit(f"no chunk_*_in.json files found in {args.chunks_dir}")

    terms = load_glossary(args.glossary)
    protect, restore = make_protector(terms)

    memory = {}
    if args.reuse:
        if os.path.abspath(args.reuse) == os.path.abspath(args.chunks_dir):
            raise SystemExit("--reuse must point to the OLD chunks folder (rename it first), "
                             "not the one being translated now")
        memory = load_translation_memory(args.reuse)
        print(f"Reusing up to {len(memory)} translation(s) from {args.reuse}")
    reused = 0

    chunks_info = []
    for in_path in in_paths:
        out_path = in_path.replace("_in.json", "_out.json")
        with open(in_path, encoding="utf-8") as f:
            din = json.load(f)
        existing = {}
        if os.path.exists(out_path):
            try:
                with open(out_path, encoding="utf-8") as f:
                    existing = {(u["page"], u["block_id"]): u for u in json.load(f)["units"]}
            except (ValueError, KeyError) as e:
                print(f"  ! {out_path} is unreadable ({e}) - its chunk will be translated again")
        out_units, pending = build_slots(din, existing)
        for slot in [sl for sl, txt in pending.items() if txt in memory]:
            idx, which = slot
            if which == "prose":
                out_units[idx]["translation"] = memory[pending[slot]]
            else:
                out_units[idx]["translations"][which] = memory[pending[slot]]
                left = [li for li in out_units[idx].get("untranslated_lines", []) if li != which]
                if left:
                    out_units[idx]["untranslated_lines"] = left
                else:
                    out_units[idx].pop("untranslated_lines", None)
            del pending[slot]
            reused += 1
        protected = {slot: protect(text) for slot, text in pending.items()}
        print(f"chunk {din['chunk']} (pages {din['page_range'][0]}-{din['page_range'][1]}): "
              f"{len(din['units'])} units, {len(protected)} pending")
        chunks_info.append({"out_path": out_path, "chunk_num": din["chunk"], "out_units": out_units,
                            "protected_by_slot": protected, "remaining": len(protected),
                            "dirty": False})
    if args.reuse:
        print(f"{reused} string(s) reused from {args.reuse}")
    print()

    if not any(c["remaining"] for c in chunks_info):
        for c in chunks_info:
            write_chunk(c)
        print("Nothing left to translate.")
        print("\nNext step: python 4_validate_chunks.py " + args.chunks_dir)
        return 0

    if args.provider == "argos":
        threads = args.threads or max(1, min(8, (os.cpu_count() or 2) // 2))
        print(f"Argos: offline translation using {threads} CPU thread(s), batches of "
              f"{args.batch_size}, beam {args.beam} - {memory_report()}")
        if struct.calcsize("P") == 4:
            print("  ! 32-bit Python can only use ~2 GB of memory - install 64-bit Python "
                  "from python.org if you get out-of-memory errors.")
        t_load = time.time()
        print("  loading the language model...", flush=True)
        engine = ArgosEngine(args.source, args.target, threads, args.beam, args.batch_tokens)
        print(f"  model loaded in {time.time() - t_load:.1f}s - {memory_report()}", flush=True)
        throttle, workers = None, 1
    else:
        engine = OnlineEngine(args.provider, args.source, args.target, args.email)
        rate = args.rate_limit if args.rate_limit is not None else (3.0 if args.provider == "google" else 0.0)
        throttle = Throttle(rate, args.max_block_wait * 60)
        engine.throttle = throttle
        workers = args.workers or 4

    failures = ([], threading.Lock())
    suspicious = ([], threading.Lock())
    translate = make_translate_fn(engine, throttle, args.retries, failures, suspicious)

    t_start = time.time()
    done, total, interrupted = translate_all(chunks_info, translate, restore, workers, args.save_every,
                                             engine=engine, batch_size=args.batch_size,
                                             failures=failures, suspicious=suspicious)
    print(f"{done} traduzidos, {max(0, total - done)} restantes - {time.time() - t_start:.0f}s")

    suspicious[0].extend(getattr(engine, "suspicious", []))
    if suspicious[0]:
        print(f"\n{len(suspicious[0])} translation(s) looked like nonsense (markup, endless "
              f"repetition) and the ORIGINAL text was kept instead, e.g.:")
        for src, out in suspicious[0][:5]:
            print(f"  {restore(src)[:50]!r} -> {out[:50]!r}")

    if failures[0]:
        print(f"\n{len(failures[0])} string(s) failed and were kept in the ORIGINAL language. "
              f"They are marked in chunk_<i>_out.json and will be retried the next time you "
              f"run this same command.")

    if isinstance(interrupted, KeyboardInterrupt):
        print("\nStopped by Ctrl+C. Progress saved - run the same command to continue.")
        return 130
    if isinstance(interrupted, FatalEngineError):
        print(f"\nThe translation engine stopped working: {interrupted}\n"
              f"Memory now: {memory_report()}\n"
              f"Nothing was marked as failed - progress is saved; run the same command to "
              f"continue. If it is a memory error: close other programs (browsers!), use "
              f"--threads 1, and if 'virtual memory free' above is low, enlarge the Windows "
              f"page file (see README).")
        return 3
    if isinstance(interrupted, BlockedTooLong):
        print(f"\nThe server kept blocking requests for more than {args.max_block_wait:.0f} min "
              f"(probably the daily limit). Progress saved - run the same command again later, "
              f"or continue now without limits using --provider argos.")
        return 2

    print("\nDone. Next step: python 4_validate_chunks.py " + args.chunks_dir)
    return 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    # os._exit: don't wait for a background request that is still in flight
    # after Ctrl+C / a long block - everything has already been saved.
    os._exit(code or 0)
