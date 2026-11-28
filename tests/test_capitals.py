"""Capital letters: Markdown sentence starts (capitals.sentence_starts) and the
proper-noun rule (capitals.proper_case, tiers.capital_outright)."""

import pytest

from adjudicate import protected_spans

from proofix.capitals import proper_case, sentence_starts
from proofix.lt import Match
from proofix.tiers import partition


def starts(text, accept=frozenset()):
    """{word as written: sure} for each lower-case sentence start in text."""
    return {(s.word, s.sure) for s in sentence_starts(text, protected_spans(text), accept)}


@pytest.mark.parametrize("text, expected", [
    ("the meeting ran late. we left at nine.", {("the", True), ("we", True)}),
    ("Done? yes. Really! no.", {("yes", True), ("no", True)}),
    ("# Heading\nthe text right under.", {("the", True)}),
    ("> First line. second part\n> continues here.", {("second", True)}),
    ("A line\n\n> the quote opens.", {("the", True)}),
    ("It ended.\nthe next line follows.", {("the", True)}),
    ("**Bold start.** then more.", {("then", True)}),
])
def test_sure_starts(text, expected):
    assert starts(text) == expected


@pytest.mark.parametrize("text, expected", [
    ("# introduction", {("introduction", False)}),                      # headings may be lower case by choice
    ("- the item is a sentence.", {("the", False)}),
    ("[^1]: the footnote text.", {("the", False)}),
    ("She left at 5. then he came.", {("then", False)}),
    ('He said "yes. maybe." Done.', {("maybe", False)}),                 # a sentence inside quotes
    ("Read the details. npm installs it.", {("npm", False)}),            # not a dictionary word
    ("We met Brož. after that we left.", {("after", False)}),            # a name may not end a sentence
])
def test_unsure_starts(text, expected):
    assert starts(text) == expected


@pytest.mark.parametrize("text", [
    "---\ntitle: the note. here\n---\n",
    "```\nthe code. here\n```\n",
    "    the indented code. here\n",
    "See `foo. bar` now.",
    "[[note. name]] and ![[embed. here]]",
    "[link. text](https://example.com/a. b)",
    "[the docs](https://example.com) explain it.",
    "#tag here and there.",
    "- milk\n- eggs and bread\n",
    "| name | role |\n| ---- | ---- |\n| alice | lead. here |\n",
    "<div>html block. here</div>",
    "iPhone sales rose. eBay fell.",
    "See the file. config.yaml holds it.",
    "Ask Dr. smith or Mr. jones, e.g. bob, etc. and so on.",
    "We met U.S. officials. Then J. doe came at 3 p.m. today.",
    "It was... then it went.",
    "status:: done",
    "Term\n: definition here.",
    "> [!note] the callout title",
    "The cat sat.[^1] and more.",
    "Visit https://example.com. next sentence.",
    "Press ? for help. Type ! to run a shell.",
])
def test_markdown_left_alone(text):
    assert starts(text) == set()


def test_accept_list_words_are_left_alone():
    assert starts("It ran. kubectl applied it.", accept={"kubectl"}) == set()


def test_capitalized_keeps_the_rest_of_the_word():
    (s,) = sentence_starts("Done. i'm here.", [])
    assert s.capitalized == "I'm"


@pytest.mark.parametrize("word, replacement, ok", [
    ("paris", "Paris", True),
    ("june", "June", True),
    ("shakespearean", "Shakespearean", True),
    ("atlantic", "Atlantic", True),
    ("bill", "Bill", False),          # also a common word: in the dictionary in lower case
    ("mark", "Mark", False),
    ("may", "May", False),
    ("john", "John", False),
    ("french", "French", False),      # "to french" is in the American dictionary
    ("url", "URL", False),            # an acronym, not a capital letter: a question
    ("paris", "parish", False),       # not a change of case
])
def test_proper_case(word, replacement, ok):
    text = f"We saw {word} today."
    assert proper_case(text, 7, 7 + len(word), replacement) is ok


@pytest.mark.parametrize("text", ["See paris.md now.", "Ask @paris now.", "The paris-trip note.",
                                  "The paris_trip note.", "See notes/paris now."])
def test_proper_case_leaves_names_joined_to_files_and_handles(text):
    i = text.index("paris")
    assert not proper_case(text, i, i + 5, "Paris")


def _spell(text, word, reps, rule="MORFOLOGIK_RULE_EN_US"):
    i = text.index(word)
    return Match(i, i + len(word), rule, "", "Possible spelling mistake found.", "", reps)


def test_partition_applies_proper_nouns_and_routes_the_rest():
    text = "We met in paris. I saw bill there. i think so."
    ms = [_spell(text, "paris", ["Paris", "parts"]), _spell(text, "bill", ["Bill"]),
          Match(text.index("i think"), text.index("i think") + 1, "I_LOWERCASE", "", "", "", ["I"])]
    part = partition(text, ms)
    assert {(e.original, e.replacement, e.source) for e in part.edits} == {
        ("paris", "Paris", "capitals"), ("i", "I", "capitals")}
    assert [it.word for it in part.items] == ["bill"]


def test_partition_leaves_proper_nouns_to_questions_without_capitals():
    text = "We met in paris."
    part = partition(text, [_spell(text, "paris", ["Paris", "parts"])], capitals=False)
    assert part.edits == [] and [it.word for it in part.items] == ["paris"]


def test_partition_routes_a_word_of_a_multi_word_name():
    text = "We flew to hong kong."
    i = text.index("hong kong")
    ms = [Match(i, i + 9, "EN_SPECIFIC_CASE", "", "", "", ["Hong Kong"]),
          _spell(text, "kong", ["Kong", "long"])]
    part = partition(text, ms)
    assert part.edits == []                     # not "hong Kong": the phrase is one question
    assert {it.word for it in part.items} == {"hong kong", "kong"}


@pytest.mark.parametrize("text", ["(i) first", "i.e. this", "see item i)"])
def test_lowercase_i_left_alone_beside_a_bracket_or_period(text):
    i = text.index("i")
    part = partition(text, [Match(i, i + 1, "I_LOWERCASE", "", "", "", ["I"])], adjudicate_available=False)
    assert part.edits == []


# fix() end to end, without LanguageTool or typos: the sentence-start check needs neither.
from adjudicate import Cache, apply_changes  # noqa: E402

from proofix import api  # noqa: E402
from proofix.commas import CommaCache  # noqa: E402

NOTE = "# notes\n\nthe meeting ran late. we left.\n\n- milk\n- eggs\n\nRun it. npm installs it.\n"


def _fix(text, **kw):
    return api.fix(text, api.Options(commas="none", **kw), None, Cache(None), CommaCache(None))


def test_fix_capitalizes_sentence_starts(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    r = _fix(NOTE)
    assert r.text == NOTE.replace("the meeting", "The meeting").replace("we left", "We left")
    assert apply_changes(NOTE, r.changes) == r.text
    assert {c.check for c in r.changes} == {"capitals"}
    assert sorted(m.message.split("'")[1] for m in r.lt_review) == ["notes", "npm"]


def test_fix_asks_about_unsure_starts(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    r = _fix(NOTE, replay_cache=True)
    asked = {(q.check, q.options) for q in r.review if q.options}
    assert asked == {("capitals", ("Notes",)), ("capitals", ("Npm",))}


def test_fix_skip_capitals(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    r = _fix(NOTE, skip=frozenset({"capitals"}))
    assert r.text == NOTE and r.review == []
