"""Confusable words: its/it's, their/there/they're, your/you're, whose/who's and then/than.

LanguageTool catches these only when the next word or two give it away ("changed it's
policy"). It misses "given that it's grading is automated", "Its raining" and "Their
going home", where the clue is further along. This check finds every occurrence and
leaves alone those whose neighbours make them clearly right ("it's a", "its own",
"there is", "more than", "and then"). The rest go to the model, with the other words of
the group and KEEP as options.

Without a model nothing is listed: most occurrences are right, and listing each would
bury the real questions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

GROUPS = (("its", "it's"), ("their", "there", "they're"), ("your", "you're"),
          ("whose", "who's"), ("then", "than"))
GROUP_OF = {w: g for g in GROUPS for w in g}

# What each word means, for the person reading a question and for the model.
GLOSS = {"its": "belonging to it", "it's": "it is, or it has", "their": "belonging to them",
         "there": "that place, or as in 'there is'", "they're": "they are",
         "your": "belonging to you", "you're": "you are", "whose": "belonging to whom",
         "who's": "who is, or who has", "then": "next, or at that time", "than": "in a comparison"}

# A contraction is clearly right before these: "it's a", "you're not", "who's been".
# None of them can follow a possessive.
AFTER_CONTRACTION = frozenset("a an the not been no never".split())
# "there" is clearly right before a verb of being, or after a word of motion or place.
AFTER_THERE = frozenset("is are was were be been being will would could should may might must "
                        "can seems seem seemed appears appear remains remain exists exist "
                        "has have had".split())
BEFORE_THERE = frozenset("over in out here from up down back get got go goes went going gone "
                         "be been stay stayed live lives lived sit stand stood near".split())
# "then" is clearly right after these, or at the start of a sentence or clause.
BEFORE_THEN = frozenset("and but since until till by just back only even so now from or".split())
# "than" is clearly right after a comparative.
BEFORE_THAN = frozenset("more less fewer rather other else better worse different sooner "
                        "later larger smaller greater higher lower longer".split())

_WORD = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)*")

RULE = ("These words are often confused: {glosses}. Test each one: put it in the sentence, "
        "expand any contraction (it's to 'it is' or 'it has', they're to 'they are', you're to "
        "'you are', who's to 'who is'), and read the whole sentence to its end. A contraction is "
        "wrong if the expanded sentence is ungrammatical, as in 'given that it is grading is "
        "automated', which has two main verbs. A possessive before an -ing word makes that "
        "word a noun, which then needs a verb of its own: 'your going home surprised me' is right, "
        "but in 'and your going to love it' no verb follows, so it is 'you're'. Choose the word "
        "that makes the sentence "
        "grammatical. KEEP if the word as written already does, or if the sentence quotes it "
        "as an example of a mistake.")


@dataclass(frozen=True)
class Candidate:
    pos: int
    word: str                   # as written
    options: tuple[str, ...]    # the other words of its group, cased and spelled to match

    @property
    def end(self) -> int:
        return self.pos + len(self.word)

    @property
    def explain(self) -> str:
        key = _key(self.word)
        return f"'{self.word}' may be confused with " + " or ".join(
            f"'{w}' ({GLOSS[_key(w)]})" for w in self.options) + f"; '{self.word}' means {GLOSS[key]}."

    @property
    def rule(self) -> str:
        group = GROUP_OF[_key(self.word)]
        return RULE.format(glosses="; ".join(f"'{w}' means {GLOSS[w]}" for w in group))


def _key(word: str) -> str:
    return word.lower().replace("’", "'")


def _clear(key: str, prev: str | None, nxt: str | None, clause_start: bool, punct_after: bool) -> bool:
    """Whether the neighbours make the word clearly right. `prev` and `nxt` are the
    neighbouring words in lower case (None past a sentence or clause boundary)."""
    if key in ("it's", "you're", "they're", "who's"):
        return nxt in AFTER_CONTRACTION
    if key in ("its", "your", "their", "whose"):
        return nxt == "own"
    if key == "there":
        return punct_after or nxt in AFTER_THERE or prev in BEFORE_THERE
    if key == "then":
        return clause_start or punct_after or prev in BEFORE_THEN
    if key == "than":                              # "taller than", "more than"
        return prev in BEFORE_THAN or bool(prev and len(prev) > 3 and prev.endswith("er"))
    return False


def _spelled(word: str, target: str, apostrophe: str) -> str:
    """`target` with the case of `word`'s first letter and the note's apostrophe."""
    if "'" in word or "’" in word:
        apostrophe = "’" if "’" in word else "'"
    out = target.replace("'", apostrophe)
    return out[0].upper() + out[1:] if word[0].isupper() else out


def note_apostrophe(text: str) -> str:
    """The apostrophe the note writes inside words: curly if it writes more curly ones."""
    return "’" if len(re.findall(r"\w’\w", text)) > len(re.findall(r"\w'\w", text)) else "'"


def in_note_style(replacement: str, apostrophe: str) -> str:
    """`replacement` with any apostrophe inside a word written as the note writes it.
    LanguageTool and the model suggest "you're" with a straight one, and a note may
    write them all straight on purpose."""
    return re.sub(r"(?<=\w)['’](?=\w)", apostrophe, replacement)


def candidates(text: str, spans: list[tuple[int, int]],
               accept: set[str] | frozenset[str] = frozenset()) -> list[Candidate]:
    """Occurrences of a confusable word whose neighbours leave doubt. `spans` are the
    protected spans (adjudicate.protected_spans); words in `accept` are left alone."""
    apostrophe = note_apostrophe(text)
    words = [m for m in _WORD.finditer(text) if not any(s <= m.start() < e for s, e in spans)]
    out: list[Candidate] = []
    for i, m in enumerate(words):
        key = _key(m.group())
        if key not in GROUP_OF or key in accept:
            continue
        before = text[words[i - 1].end():m.start()] if i else "\n"
        after = text[m.end():words[i + 1].start()] if i + 1 < len(words) else "\n"
        clause_start = i == 0 or bool(re.search(r"[.,;:!?\n]", before))
        punct_after = bool(re.match(r"[ \t]*[.,;:!?)]", after)) or "\n" in after
        prev = words[i - 1].group().lower() if i and not re.search(r"[.;:!?\n]", before) else None
        nxt = words[i + 1].group().lower() if i + 1 < len(words) and not punct_after else None
        if _clear(key, prev, nxt, clause_start, punct_after):
            continue
        options = tuple(_spelled(m.group(), w, apostrophe) for w in GROUP_OF[key] if w != key)
        out.append(Candidate(m.start(), m.group(), options))
    return out
