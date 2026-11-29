"""Constrained rewrite tier: the model corrects comma placement sentence by
sentence, and a diff guard admits only insertions and deletions of commas.
Anything else the model returns is rejected and reported."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from adjudicate import (FENCE, FRONT_MATTER, at_sentence_start, Cache, Edit, Endpoint, Item, LLMError, protected_spans,
                        sentence_context, strip_thinking)
from adjudicate.apply import to_offsets

VARIETY = {"us": "American English", "uk": "British English"}

SYSTEM = """You are a copy editor checking comma placement only, in {variety}.
For each numbered sentence, decide whether a comma is missing or misplaced. You may ONLY insert or delete commas.
Never change, add, or remove any other character, including other punctuation and spacing.
{optional}
Never add or remove a serial (Oxford) comma before the last item of a list; that is a style choice made elsewhere.
Do not "fix" a comma splice by changing punctuation; instead list it under "notes".
Return ONLY the sentences you changed. Respond with JSON only:
{{"changed": [{answer}],
 "notes": [{{"id": 2, "reason": "<e.g. comma splice; needs a semicolon or period>"}}]}}"""

OPTIONAL = {
    "leave": "Where a comma is optional by convention (after a short introductory phrase, before "
             "a short final clause), leave the sentence unchanged.",
    "add": "Where a comma is optional by convention, add it: this style guide prefers commas "
           "after introductory phrases and before coordinating conjunctions joining clauses.",
    "label": "Label each comma change required or optional. A change is required when the grammar "
             "needs it, such as a comma after a long introductory clause or around a non-restrictive "
             "clause. A change is optional when it follows a convention, such as a comma after a short "
             "introductory phrase or before a short final clause. For each sentence you change, give "
             "two versions: \"required\" makes only the required changes, and \"preferred\" makes "
             "those and the optional changes you recommend. With no required change, \"required\" is "
             "the sentence as written.",
}

# One changed sentence in the reply. In label mode it carries both versions.
ANSWER = {
    "text": '{"id": 1, "text": "<corrected sentence>", "confidence": 0.0, "reason": "<under 12 words>"}',
    "label": '{"id": 1, "required": "<sentence with the required changes>", '
             '"preferred": "<sentence with the required and optional changes>", '
             '"confidence": 0.0, "reason": "<under 12 words>"}',
}

# What an offered comma question says to the person answering.
COMMA_ADD = "A comma here is optional by convention. The sentence reads correctly with or without it."
COMMA_REMOVE = "The model would remove this comma, which you wrote. It stays unless you remove it."
COMMA_REMOVE_REQUIRED = ("The grammar doesn't take a comma here, so the model would remove it. "
                         "It stays unless you remove it.")

_SENT_END = re.compile(r"(?<=[.!?])[\"”’)]*\s+(?=[A-Z“\"(])")
_MD_LINE = re.compile(r"^(\s*(?:#{1,6}\s|[-*+]\s|\d+[.)]\s|>\s?|\|))")

# The gate: a sentence goes to the model only if a comma question can arise.
_OPENER = re.compile(r"^(?:After|Although|As|Because|Before|By|Despite|During|For|From|If|In|On|Once|"
                     r"Since|Though|Through|Unless|Until|When|Whenever|Where|Whereas|While|With|Without|"
                     r"Given|Having|Following|Under|Over|To|At|Like|Unlike|Beyond|Within|Throughout|"
                     r"According|Instead|Rather|First|Second|Third|Finally|Meanwhile|Today|Yesterday|"
                     r"Tomorrow|Now|Then|Thus|Hence|So|Yet|But|And|Or|Nor|However|Therefore|Moreover|"
                     r"Furthermore|Nevertheless|Nonetheless|Consequently|Otherwise|Indeed|Still|Also|"
                     r"Additionally|Importantly|Notably|Ultimately|Overall)\b")
_TRIGGER = re.compile(r"\b(?:which|however|therefore|moreover|for example|for instance|such as|including|"
                      r"e\.g\.|i\.e\.|said|says|asked|replied|added|noted|argued|wrote)\b|[\"“”]", re.I)
_CLAUSE_JOIN = re.compile(r"\b(?:and|but|so|yet|or|nor)\b", re.I)


def needs_check(sentence: str) -> bool:
    """True if the sentence contains a comma, an introductory opener, a
    clause-level trigger, or two clauses joined by a conjunction."""
    if "," in sentence:
        return True
    if _OPENER.match(sentence):
        return True
    if _TRIGGER.search(sentence):
        return True
    words = len(sentence.split())
    return words >= 12 and bool(_CLAUSE_JOIN.search(sentence))


PLACEHOLDER = "⟨…⟩"


@dataclass
class Sentence:
    start: int                       # absolute offset of the first character
    end: int
    text: str                        # what the model sees: protected spans as PLACEHOLDER
    segments: list[tuple[int, int, int]] = field(default_factory=list)
    # (display_start, display_end, absolute_start) for each real-text run

    def to_absolute(self, display_pos: int) -> int | None:
        """Absolute offset for a position in `text`; None inside a placeholder."""
        for ds, de, a in self.segments:
            if ds <= display_pos <= de:
                return a + (display_pos - ds)
        return None


@dataclass
class CommaResult:
    sentence: Sentence
    new_text: str | None        # None = unchanged / no answer
    confidence: float
    reason: str
    status: str                 # unchanged | edit | rejected | low | note | error
    preferred: str | None = None  # label mode: new_text plus the optional changes


def _paragraphs(text: str):
    """(start, end) of paragraphs outside front matter and fenced code."""
    blocked = []
    m = FRONT_MATTER.match(text)
    if m:
        blocked.append((0, m.end()))
    blocked += [m.span() for m in FENCE.finditer(text)]
    cursor = 0
    for bs, be in sorted(blocked):
        if bs > cursor:
            yield from _split_paras(text, cursor, bs)
        cursor = be
    if cursor < len(text):
        yield from _split_paras(text, cursor, len(text))


def _split_paras(text: str, lo: int, hi: int):
    """Paragraphs, and each list item on its own: an item is not part of a sentence
    that runs on into the next item."""
    for pm in re.finditer(r"[^\n]+(?:\n(?![ \t]*(?:[-*+]|\d{1,9}[.)])[ \t])[^\n]+)*", text[lo:hi]):
        yield lo + pm.start(), lo + pm.end()


# A bibliographic entry: a year and a page range, a volume and issue, or "pp.".
# "Parzen, Ann. Math. Stat. 33(3):1065–1076, 1962." is not a sentence to punctuate.
_YEAR = re.compile(r"\b(?:1[5-9]|20)\d\d\b")
_LOCATOR = re.compile(r"\d+\s*[–-]\s*\d+|\d+\s*\(\d+\)|\bpp?\.\s*\d")


def is_reference(unit: str) -> bool:
    return bool(_YEAR.search(unit) and _LOCATOR.search(unit))


def _display(text: str, a: int, b: int, spans: list[tuple[int, int]]) -> tuple[str, list[tuple[int, int, int]]]:
    """Text of [a, b) with protected spans replaced by PLACEHOLDER, plus the
    segment map back to absolute offsets."""
    out, segs, cursor = [], [], a
    dpos = 0
    for s_, e_ in spans:
        if e_ <= a or s_ >= b:
            continue
        s_, e_ = max(s_, a), min(e_, b)
        if s_ > cursor:
            piece = text[cursor:s_]
            segs.append((dpos, dpos + len(piece), cursor))
            out.append(piece); dpos += len(piece)
        out.append(PLACEHOLDER); dpos += len(PLACEHOLDER)
        cursor = e_
    if cursor < b:
        piece = text[cursor:b]
        segs.append((dpos, dpos + len(piece), cursor))
        out.append(piece)
    return "".join(out), segs


def sentences(text: str, min_words: int = 4, gate: bool = True) -> list[Sentence]:
    """Sentences in prose, excluding table rows and headings, with protected
    spans (code, link targets, URLs, HTML) shown as a placeholder so a link
    does not split its sentence. With gate, only sentences where a comma
    question can arise."""
    spans = protected_spans(text)
    out: list[Sentence] = []
    for ps, pe in _paragraphs(text):
        first = text[ps:pe].split("\n", 1)[0]
        if first.lstrip().startswith(("#", "|")) or is_reference(text[ps:pe]):
            continue
        display, segs = _display(text, ps, pe, spans)
        cursor = 0
        pieces = []
        for m in _SENT_END.finditer(display):
            if not at_sentence_start(display, m.end()):
                continue                # a full stop after an abbreviation: "Ann. Math."
            pieces.append((cursor, m.start() + len(m.group(0).rstrip())))
            cursor = m.end()
        pieces.append((cursor, len(display)))
        for a, b in pieces:
            raw = display[a:b]
            lead = len(raw) - len(raw.lstrip())
            body = raw.strip()
            if not body:
                continue
            words = len(body.replace(PLACEHOLDER, "").split())
            if words < min_words or (gate and not needs_check(body)):
                continue
            da, db = a + lead, a + lead + len(body)
            # segments clipped to this sentence, re-based to its display text
            fixed = []
            for ds, de, ab in [(ds - da, de - da, ab) for ds, de, ab in segs if de > da and ds < db]:
                clip = max(ds, 0)
                fixed.append((clip, min(de, len(body)), ab + (clip - ds)))
            abs_start = fixed[0][2] if fixed else ps
            abs_end = fixed[-1][2] + (fixed[-1][1] - fixed[-1][0]) if fixed else ps
            out.append(Sentence(abs_start, abs_end, body, fixed))
    return out


def only_commas(a: str, b: str) -> bool:
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        if set(a[i1:i2] + b[j1:j2]) - {","}:
            return False
    return True


def comma_edits(text: str, s: Sentence, new: str) -> list[Edit]:
    """Edits (line, col based) turning s.text into new; only comma changes.
    Returns [] if any change falls inside a placeholder."""
    edits = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, s.text, new, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        pos = s.to_absolute(i1)
        if pos is None or (i2 > i1 and s.to_absolute(i2) is None):
            return []
        original, repl = s.text[i1:i2], new[j1:j2]
        if original and text[pos:pos + len(original)] != original:
            return []
        line = text.count("\n", 0, pos) + 1
        col = pos - (text.rfind("\n", 0, pos) + 1) + 1
        edits.append(Edit(line, col, col + len(original) - 1, original, repl, "commas"))
    return edits


class CommaCache(Cache):
    """Corrected sentences, keyed by sentence. Loading and the merging,
    locked save come from adjudicate's Cache."""

    @staticmethod
    def key(scope: str, sentence: str) -> str:
        return hashlib.sha256(f"commas|{scope}|{sentence.strip()}".encode()).hexdigest()[:24]


def _ask(ep: Endpoint, system: str, batch: list[Sentence]) -> dict[int, dict] | None:
    """{id: {"text", "confidence", "reason"} or {"note": reason}}; None on a bad reply."""
    user = "\n".join(f"{i + 1}. {s.text}" for i, s in enumerate(batch))
    reply = strip_thinking(ep.chat(system, user))
    m = re.search(r"\{.*\}", reply, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    out: dict[int, dict] = {}
    for d in data.get("changed") or data.get("sentences") or []:
        try:
            out[int(d["id"])] = d
        except (KeyError, TypeError, ValueError):
            continue
    for d in data.get("notes") or []:
        try:
            out.setdefault(int(d["id"]), {"note": str(d.get("reason", ""))})
        except (KeyError, TypeError, ValueError):
            continue
    return out


# A comma splice joins two clauses with a comma alone. A comma before a conjunction
# ("chosen, and the choice") joins them properly, so a sentence with no other comma
# has no splice, and nor does a comma inside a number ("32,000"). The model reports
# splices in such sentences, often in list items.
_SPLICE_COMMA = re.compile(r"(?:(?<!\d),|,(?!\d))(?!\s*(?:and|but|or|nor|for|so|yet)\b)")


def _could_be_splice(sentence: str, note: str) -> bool:
    """False for a comma-splice note on a sentence with no comma that could make one.
    Other notes pass."""
    return "splice" not in note.lower() or bool(_SPLICE_COMMA.search(sentence))


def correct_commas(text: str, target: str, ep: Endpoint | None, cache: CommaCache,
                   optional: str = "leave", min_confidence: float = 0.8, batch_size: int = 15,
                   parallel: int = 4, verbose: bool = False, gate: bool = True,
                   max_sentences: int | None = None) -> tuple[list[Edit], list[CommaResult]]:
    sents = sentences(text, gate=gate)
    if max_sentences is not None:
        sents = sents[:max_sentences]
    scope = f"{target}|{optional}"
    label = optional == "label"
    results: dict[int, CommaResult] = {}
    todo: list[tuple[int, Sentence]] = []
    for i, s in enumerate(sents):
        hit = cache.data.get(CommaCache.key(scope, s.text))
        if hit is not None:
            new = hit.get("text")
            preferred = (hit.get("preferred") or new) if label else None
            changed = any(t and t != s.text for t in (new, preferred))
            results[i] = CommaResult(s, new if changed else None,
                                     float(hit.get("confidence", 1.0)), hit.get("reason", "") + " (cached)",
                                     "edit" if changed else "unchanged", preferred if changed else None)
        else:
            todo.append((i, s))
    if todo and ep is not None:
        system = SYSTEM.format(variety=VARIETY[target], optional=OPTIONAL[optional],
                               answer=ANSWER["label" if label else "text"])
        batches = [todo[k:k + batch_size] for k in range(0, len(todo), batch_size)]
        if verbose:
            print(f"proofix: checking commas in {len(todo)} sentence(s), {len(batches)} batch(es)",
                  file=sys.stderr)

        def run(batch):
            try:
                return batch, _ask(ep, system, [s for _, s in batch])
            except LLMError as e:
                return batch, {"error": str(e)}

        with ThreadPoolExecutor(max_workers=max(1, parallel)) as pool:
            for batch, answers in pool.map(run, batches):
                for n, (i, s) in enumerate(batch, 1):
                    if answers is None or "error" in answers:
                        why = answers["error"] if answers else "unparseable reply"
                        results[i] = CommaResult(s, None, 0.0, f"model error: {why}", "error")
                        continue
                    a = answers.get(n)
                    if a is None:                      # not listed: unchanged
                        results[i] = CommaResult(s, None, 1.0, "", "unchanged")
                        cache.data[CommaCache.key(scope, s.text)] = {"text": s.text, "confidence": 1.0, "reason": ""}
                        continue
                    if "note" in a:
                        if not _could_be_splice(s.text, a["note"]):
                            results[i] = CommaResult(s, None, 0.0, "", "unchanged")
                            continue
                        results[i] = CommaResult(s, None, 0.0, a["note"], "note")
                        continue
                    new = a.get("required" if label else "text")
                    preferred = a.get("preferred", new) if label else None
                    if not isinstance(new, str) or (label and not isinstance(preferred, str)):
                        results[i] = CommaResult(s, None, 0.0, "malformed answer", "error")
                        continue
                    new = new.strip()
                    preferred = preferred.strip() if label else None
                    try:
                        conf = float(a.get("confidence", 0))
                    except (TypeError, ValueError):
                        conf = 0.0
                    reason = str(a.get("reason", ""))[:160]
                    if new == s.text and preferred in (None, s.text):
                        results[i] = CommaResult(s, None, conf, reason, "unchanged")
                        cache.data[CommaCache.key(scope, s.text)] = {"text": s.text, "confidence": conf, "reason": reason}
                    elif not only_commas(s.text, new) or (label and not only_commas(s.text, preferred)):
                        results[i] = CommaResult(s, new, conf, reason, "rejected", preferred)
                    elif conf < min_confidence:
                        results[i] = CommaResult(s, new, conf, reason, "low", preferred)
                    else:
                        results[i] = CommaResult(s, new, conf, reason, "edit", preferred)
                        entry = {"text": new, "confidence": conf, "reason": reason}
                        if label:
                            entry["preferred"] = preferred
                        cache.data[CommaCache.key(scope, s.text)] = entry
        cache.save()
    elif todo:
        for i, s in todo:
            results[i] = CommaResult(s, None, 0.0, "no model configured", "error")
    ordered = [results[i] for i in range(len(sents)) if i in results]
    edits = [e for r in ordered for e in split_edits(text, r)[0]]
    return edits, ordered


def split_edits(text: str, r: CommaResult) -> tuple[list[Edit], list[Edit], list[Edit]]:
    """The edits of a result: (applied, required removals, optional edits). Outside label
    mode every edit is applied. In label mode a required insertion is applied. A required
    removal of a comma the author wrote is offered, and so is every optional edit."""
    if r.status != "edit" or not r.new_text:
        return [], [], []
    required = comma_edits(text, r.sentence, r.new_text)
    if r.preferred is None:
        return required, [], []
    optional = [e for e in comma_edits(text, r.sentence, r.preferred) if e not in required]
    return ([e for e in required if not e.original], [e for e in required if e.original],
            optional)


def offer_item(text: str, e: Edit, item_id: int, required: bool = False) -> Item | None:
    """The question for an offered comma edit: the word before the comma, with the comma
    as written, and the edited form as its option. None when no word precedes it.
    `required` marks the removal of a comma the grammar doesn't take."""
    s, t = to_offsets(text, e)
    line_start = text.rfind("\n", 0, s) + 1
    lead = re.search(r"\S*$", text[line_start:s]).group(0)
    if not lead:
        return None
    start = s - len(lead)
    word, option = text[start:t], lead + e.replacement
    col = start - line_start + 1
    explain = COMMA_REMOVE_REQUIRED if required else COMMA_REMOVE if e.original else COMMA_ADD
    return Item(item_id, word, (option, "KEEP"), "", sentence_context(text, start, t), e.line, col,
                col + len(word) - 1, source="commas", explain=explain)
