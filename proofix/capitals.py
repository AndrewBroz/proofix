"""Capital letters: sentence starts in Markdown, and proper nouns LanguageTool flags.

LanguageTool's UPPERCASE_SENTENCE_START reads Markdown as plain text. It misses a
line right under a heading and the second line of a quote, flags commands such as
"npm" at a sentence start, and does not run without LanguageTool. This check walks
the Markdown blocks instead.

A start is "sure" (capitalized outright) or "unsure" (a model decides, KEEP offered;
listed for review without one). Sure means both of these hold:

- the word opens a paragraph or a quote, or follows a period, question mark or
  exclamation mark after an ordinary dictionary word;
- the word itself is an ordinary dictionary word, so it is not a command, a file
  name or a username.

Unsure covers a heading's first word, a list item or footnote that ends like a
sentence, a period after a number or after a word the dictionaries don't know (a
name, a code word), a sentence inside quotes, and a start word the dictionaries
don't know. Never touched: protected spans (code, front matter, links, wikilinks,
tags), link text, table rows, HTML lines, a list item that doesn't end like a
sentence, a word after an abbreviation, an initial or an ellipsis, a word with a
capital already (iPhone, eBay), and a word joined to a file name or path
("config.yaml") or a Dataview field ("status::").
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from adjudicate import inside_quotes
from adjudicate.dictionary import known_anywhere

# Abbreviations a lower-case word often follows mid-sentence: titles, Latin tags,
# "etc.", "Inc.", months. A period after one is not taken as a sentence end, nor one
# after an initial or a period group ("J.", "U.S. officials", "3 p.m. then").
ABBREVIATIONS = frozenset(
    "dr mr mrs ms mx prof rev hon gen col capt lt sgt st fr jr sr e.g i.e cf vs viz etc al "
    "approx ca inc ltd co corp bros no nos vol vols fig figs ch sec eq pp dept est misc "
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
    why: str            # what makes it a sentence start, for the question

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
    if key in ABBREVIATIONS or "." in token or (len(token) < 2 and not token.isdigit()):
        return None
    if _WORD.fullmatch(token) and known_anywhere(token):
        return True
    return False                                       # a number, a name, a code word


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
        if sure and (inside_quotes(text, at) or not known_anywhere(word)):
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
            add(start + text_at, limit, False, "the first word of a heading")
            paragraph_start, carried = True, None
            continue
        if li:
            if line.rstrip()[-1:] in ".?!":
                add(start + text_at, limit, False,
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
    all lower case, the replacement only capitalizes its first letter (an acronym,
    "url" -> "URL", or "iphone" -> "iPhone" is a question), and the lower-case form is
    in neither the American nor the British dictionary while the recased form is in
    one ("paris" -> "Paris", "shakespearean" -> "Shakespearean"). A word that is also
    a common word (bill, mark, may, john, french) is in a dictionary in lower case,
    so it is never recased here. Nor is a word joined to a file name, a path, a
    handle or a slug ("paris.md", "@paris", "paris-trip")."""
    word = text[start:end]
    if not (word.isalpha() and word.islower() and replacement == word[0].upper() + word[1:]):
        return False
    before, after = text[start - 1:start] if start else "", text[end:end + 2]
    if before and (before.isalnum() or before in "@#/\\_.-"):
        return False
    if after[:1] and (after[:1].isalnum() or after[:1] in "@/\\_-" or (after[:1] == "." and after[1:2].isalnum())):
        return False
    return not known_anywhere(word) and known_anywhere(replacement)
