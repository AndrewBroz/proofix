"""Capital letters: sentence starts in Markdown, and proper nouns LanguageTool flags.

LanguageTool's UPPERCASE_SENTENCE_START reads Markdown as plain text. It misses a
line right under a heading and the second line of a quote, flags commands such as
"npm" at a sentence start, and does not run without LanguageTool. This check walks
the Markdown blocks instead.

A start is "sure" (capitalized outright) or "unsure" (a model decides, KEEP offered;
listed for review without one). Sure means both of these hold:

- the word opens a paragraph, a quote or a heading, opens a list item or footnote
  that ends like a sentence, or follows a period, question mark or exclamation
  mark after a dictionary word, a number or a capitalized name;
- the word itself is a dictionary word, so it is not a command, a file name or a
  username.

Unsure is only where lower case may be deliberate or the period may not end the
sentence: a start word no dictionary knows ("npm", "kubectl", a username), or a
period after an abbreviation that may end a sentence ("etc.", "Inc.", "U.S."), an
initial, or a lower-case word no dictionary knows. Never touched: protected spans
(code, front matter, links, wikilinks, tags), link text, table rows, HTML lines, a
list item that doesn't end like a sentence, a word after a title (name_candidates
asks about it), a Latin tag, a unit or an ellipsis, a word with a capital already
(iPhone, eBay), and a word joined to a file name or path ("config.yaml") or a
Dataview field ("status::").

name_candidates finds lower-case words the context marks as possible names
("Dr. smith", "I met John ... john left") for the model to decide.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

from adjudicate import at_sentence_start
from adjudicate.dictionary import DICT_DIR, known_anywhere

# Titles: the word after one is a name candidate ("Dr. smith"), not a sentence start.
TITLES = frozenset("dr mr mrs ms mx prof rev hon gen col capt lt sgt st fr sir".split())
# Abbreviations that never end a sentence in practice: Latin tags, units, references.
NEVER_END = frozenset(
    "e.g i.e cf vs viz approx ca no nos vol vols fig figs ch sec secs eq pp p para incl esp "
    "ref refs min mins max hr hrs ft oz lb lbs km cm mm kg mg ml wk yr yrs mo mos pt pts "
    "cont dept est misc ed eds trans govt univ".split())
# Abbreviations that often end a sentence too ("and so on, etc. The"): the model decides.
MAY_END = frozenset("etc al inc ltd co corp bros jr sr "
                    "jan feb mar apr jun jul aug sep sept oct nov dec".split())

_WORD = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)*")
# What may come before the word: emphasis, a bracket or an opening quote.
_OPENERS = "*_(\"'“‘"
_HEADING = re.compile(r"[ \t]{0,3}#{1,6}[ \t]+")
_LIST = re.compile(r"[ \t]*(?:[-*+]|\d{1,9}[.)])[ \t]+(?:\[[ xX]\][ \t]+)?")
_FOOTNOTE = re.compile(r"[ \t]*\[\^[^\]\n]+\]:[ \t]*")
_LINK_DEF = re.compile(r"[ \t]*\[[^\]\n]+\]:[ \t]*\S")
_QUOTE = re.compile(r"[ \t]*(?:>[ \t]?)+")
_SETEXT = re.compile(r"[ \t]*(?:=+|-+)[ \t]*")
_LINK_TEXT = re.compile(r"!?\[[^\]\n]*\]\(")
# A sentence end inside a line: the mark, any closing emphasis, spaces or tabs, then the
# next word's start ("done. then", "**Done.** then").
_END = re.compile(r"([.?!])[*_]*[ \t]+(?=\S)")


@dataclass(frozen=True)
class Start:
    pos: int            # where the word starts
    word: str           # the word as written, all lower case
    sure: bool          # capitalize outright, or a model or a person decides
    why: str            # what makes it a candidate, for the question
    name: bool = False  # a name candidate ("john"), not a sentence start

    @property
    def end(self) -> int:
        return self.pos + len(self.word)

    @property
    def capitalized(self) -> str:
        return self.word[0].upper() + self.word[1:]


def _end_kind(line: str, p: int) -> bool | None:
    """Whether the mark at line[p] ends a sentence: True (sure), False (unsure) or
    None (it does not)."""
    mark = line[p]
    if not line[p - 1:p] or line[p - 1].isspace():
        return None                                    # a key or a command: "Press ? for help"
    if mark in "?!":
        return True
    if line[p - 1:p] == ".":
        return None                                    # an ellipsis: "wait... then"
    token = line[:p].split()[-1] if line[:p].split() else ""
    token = token.lstrip(_OPENERS + "[")
    key = token.lower()
    if re.fullmatch(r"\d+(?:[.,]\d+)*", token):
        return True                                    # "at 5.", "rose by 3.5."
    if key in NEVER_END or key in TITLES or ("." in token and token.islower()):
        return None                                    # "e.g.", "Dr.", "3 p.m."
    if key in MAY_END or "." in token or (len(token) < 2 and not token.isdigit()):
        return False                                   # "etc.", "U.S.", "J."
    if _WORD.fullmatch(token) and (known_anywhere(token) or token[0].isupper()):
        return True                                    # "late.", "Brož."
    return False                                       # an unknown lower-case word: "npm."


def _word_at(text: str, pos: int, limit: int) -> tuple[int, str] | None:
    """The lower-case word starting at or after `pos` (past any openers), or None if
    something else starts there."""
    i = pos
    while i < limit and text[i] in _OPENERS:
        i += 1
    m = _WORD.match(text, i, limit)
    if not m or not m.group().islower():
        return None
    after = text[m.end():m.end() + 2]
    if after[:1] and (after[:1].isalnum() or after[:1] in "_/\\@("):
        return None                                    # "foo_bar", "dir/file", "f(x)"
    if after[:1] in ".-:" and (after[1:2].isalnum() or after == "::"):
        return None                                    # "config.yaml", "e.g.", "re-run", "status::"
    return i, m.group()


def sentence_starts(text: str, spans: list[tuple[int, int]],
                    accept: set[str] | frozenset[str] = frozenset()) -> list[Start]:
    """Lower-case words that start a sentence in Markdown prose. `spans` are the
    protected spans (adjudicate.protected_spans); words in `accept` are left alone."""
    blocked = sorted(spans + [m.span() for m in _LINK_TEXT.finditer(text)])

    def protected(pos: int) -> bool:
        return any(s <= pos < e for s, e in blocked)

    out: list[Start] = []

    def add(pos: int, limit: int, sure: bool, why: str) -> None:
        found = _word_at(text, pos, limit)
        if not found or protected(found[0]) or found[1] in accept:
            return
        at, word = found
        if sure and not known_anywhere(word):
            sure = False
        out.append(Start(at, word, sure, why))

    def covered(s: int, e: int) -> bool:
        return any(a <= s and e <= b for a, b in blocked)

    paragraph_start = True       # the next prose line opens a paragraph
    carried: bool | None = None  # how the previous prose line ended: see _end_kind
    in_quote = False
    pos = 0
    for raw in text.splitlines(keepends=True):
        line = raw.rstrip("\r\n")
        start, limit = pos, pos + len(line)
        pos += len(raw)
        if not line.strip() or covered(start, limit):
            paragraph_start, carried, in_quote = True, None, False   # blank, code, front matter
            continue
        q = _QUOTE.match(line)
        if q and not in_quote:
            paragraph_start, carried = True, None      # a quote opens
        in_quote = bool(q)
        body = q.end() if q else 0
        rest = line[body:]
        if not rest.strip():
            paragraph_start, carried = True, None      # an empty quote line ends a quote paragraph
            continue
        lead = len(rest) - len(rest.lstrip())
        if (rest.lstrip().startswith(("|", "<")) or _SETEXT.fullmatch(rest)
                or (_LINK_DEF.match(rest) and not _FOOTNOTE.match(rest))):
            paragraph_start, carried = True, None      # a table row, HTML, a heading underline
            continue
        h = _HEADING.match(rest)
        li = _LIST.match(rest) or _FOOTNOTE.match(rest)
        text_at = body + ((h or li).end() if (h or li) else lead)
        if h:
            add(start + text_at, limit, True, "the first word of a heading")
            paragraph_start, carried = True, None
            continue
        if li:
            if line.rstrip()[-1:] in ".?!":
                add(start + text_at, limit, True,
                    "the first word of a list item that ends like a sentence")
        elif rest.lstrip().startswith(":"):
            pass                                       # a definition list entry
        elif paragraph_start:
            add(start + text_at, limit, True, "the first word of a paragraph")
        elif carried is not None:
            add(start + text_at, limit, carried, "after the end of a sentence")
        for m in _END.finditer(line, text_at):
            kind = _end_kind(line, m.start(1))
            if kind is not None and not protected(start + m.start(1)):
                add(start + m.end(), limit, kind, "after the end of a sentence")
        stripped = line.rstrip()
        carried = (_end_kind(stripped, len(stripped) - 1)
                   if stripped[-1:] in ".?!" and not protected(start + len(stripped) - 1) else None)
        paragraph_start = False
    return out


def proper_case(text: str, start: int, end: int, replacement: str) -> bool:
    """True when text[start:end] may be recased to `replacement` outright: the word is
    all lower case, the replacement differs only in case, and the lower-case form is
    in neither the American nor the British dictionary while the recased form is in
    one ("paris" -> "Paris", "shakespearean" -> "Shakespearean", "url" -> "URL"). A word that is also
    a common word (bill, mark, may, john, french) is in a dictionary in lower case,
    so it is never recased here. Nor is a word joined to a file name, a path, a
    handle or a slug ("paris.md", "@paris", "paris-trip")."""
    word = text[start:end]
    if not (word.isalpha() and word.islower() and replacement.lower() == word and replacement != word):
        return False
    before, after = text[start - 1:start] if start else "", text[end:end + 2]
    if before and (before.isalnum() or before in "@#/\\_.-"):
        return False
    if after[:1] and (after[:1].isalnum() or after[:1] in "@/\\_-" or (after[:1] == "." and after[1:2].isalnum())):
        return False
    return not known_anywhere(word) and known_anywhere(replacement)


def phrase_case(original: str, replacement: str) -> bool:
    """True when a multi-word recasing may be applied outright ("hong kong" -> "Hong
    Kong"): only case changes, and every word it recases is in no dictionary in lower
    case. "new york" is routed: "york" is in the British dictionary in lower case."""
    words, reps = original.split(), replacement.split()
    if len(words) != len(reps) or replacement.lower() != original.lower():
        return False
    changed = [(w, r) for w, r in zip(words, reps) if w != r]
    return bool(changed) and all(w.isalpha() and w.islower() and not known_anywhere(w)
                                 and known_anywhere(r) for w, r in changed)


# Common words that are never a name in running text, though some have a capitalized
# dictionary entry ("The", "Will", "May" as a name is caught by the other signals).
_STOP = frozenset(
    "the a an and or but nor of to in on at by for with from as is are was were be been "
    "being am can will may might must shall should would could do does did has have had "
    "all any some no not it its this that these those he she they we you i my your our "
    "their his her them us me so if then than there here when where who what which more "
    "most one two three four five six seven eight nine ten".split())


@lru_cache(maxsize=None)
def ambiguous_names() -> frozenset[str]:
    """Lower-case words with a capitalized entry of their own in the shipped American
    or British dictionary: john, bill, mark, may, rose, china, polish, reading. The
    dictionary has both, so only the sentence can tell which is meant."""
    capital, lower = set(), set()
    for name in ("en_US", "en_GB"):
        for line in (DICT_DIR / f"{name}.dic").read_text(encoding="utf-8", errors="ignore").splitlines()[1:]:
            w = line.split("/")[0].strip()
            if w.isalpha():
                if w[0].isupper() and w[1:].islower():
                    capital.add(w.lower())
                elif w.islower():
                    lower.add(w)
    return frozenset((capital & lower) - _STOP)


_CAPITALIZED = re.compile(r"(?<![\w'\u2019.@#/-])[A-Z][a-z]+(?:['\u2019][a-z]+)?(?![\w'\u2019@/-])")
_RUNNING = re.compile(r"[\w,][ \t]+$")
_TITLE_BEFORE = re.compile(r"(?<![\w.])([A-Za-z]+)\.[ \t]+$")


def name_candidates(text: str, spans: list[tuple[int, int]],
                    accept: set[str] | frozenset[str] = frozenset()) -> list[Start]:
    """Lower-case words the context marks as possible names, for a model to decide
    (never applied outright). Three signals, each cheap to check:

    - the word follows a title ("Dr. smith", "Mr. jones");
    - the document writes the word capitalized elsewhere in running text, after a
      word or a comma ("I met John ... then john left");
    - the word has a capitalized dictionary entry of its own (ambiguous_names) and is
      joined by "and" to a name ("Mary and john").

    Except after a title, the word must have a capitalized dictionary entry of its
    own (ambiguous_names). Plain adjacency is no signal: "a small Python script",
    "more British".

    Sentence starts are sentence_starts' job and are not raised here."""
    blocked = sorted(spans + [m.span() for m in _LINK_TEXT.finditer(text)])

    def protected(pos: int) -> bool:
        return any(s <= pos < e for s, e in blocked)

    def heading_or_table(pos: int) -> bool:
        line = text[text.rfind("\n", 0, pos) + 1:].lstrip(" \t>")
        return line.startswith(("#", "|"))

    names = ambiguous_names()
    # Evidence of a name: a capital in running text, right after a word or a comma
    # ("met John", "Paris, London"), not in a heading, a table, a label or link text.
    # A capital at a sentence start shows nothing ("Two passes", "Left alone"), except
    # that a word only ever capitalized ("Mary") still counts as a name beside another.
    capitals = [m for m in _CAPITALIZED.finditer(text)
                if not protected(m.start()) and not heading_or_table(m.start())]
    running = [m for m in capitals if _RUNNING.search(text, max(0, m.start() - 40), m.start())
               and not at_sentence_start(text, m.start())]
    elsewhere = {m.group().lower() for m in running}
    capital_at = {m.start(): m.group() for m in running}
    capital_at.update({m.start(): m.group() for m in capitals if not known_anywhere(m.group().lower())})
    out: list[Start] = []
    for m in _WORD.finditer(text):
        word, pos = m.group(), m.start()
        if (not word.islower() or word in _STOP or word in accept or protected(pos)
                or text[pos - 1:pos] in ("@", "#", "/", "_", "-", ".") or heading_or_table(pos)
                or _word_at(text, pos, len(text)) != (pos, word)):
            continue
        title = _TITLE_BEFORE.search(text, max(0, pos - 12), pos)
        nxt = re.compile(r"[ \t]+and[ \t]+").match(text, m.end())
        prv = re.search(r"(\S+)[ \t]+and[ \t]+$", text[max(0, pos - 40):pos])
        joined = ((nxt and nxt.end() in capital_at)
                  or (prv and (pos - len(prv.group(0))) in capital_at))
        if word not in names and not (title and title.group(1).lower() in TITLES):
            continue
        if title and title.group(1).lower() in TITLES:
            why = f"it follows the title '{title.group(1)}.'"
        elif word in elsewhere:
            why = f"this document also writes '{word[0].upper() + word[1:]}'"
        elif joined:
            why = "it is joined by 'and' to a name"
        else:
            continue
        out.append(Start(pos, word, False, why, name=True))
    return out
