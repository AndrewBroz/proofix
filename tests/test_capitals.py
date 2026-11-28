"""Capital letters: Markdown sentence starts (capitals.sentence_starts) and the
proper-noun rule (capitals.proper_case, tiers.capital_outright)."""

import pytest

from adjudicate import protected_spans

from proofix.capitals import name_candidates, proper_case, sentence_starts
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
    ("# introduction", {("introduction", True)}),
    ("- the item is a sentence.", {("the", True)}),
    ("[^1]: the footnote text.", {("the", True)}),
    ("She left at 5. then he came. It rose by 3.5. then fell.", {("then", True)}),
    ('He said "yes. maybe." Done.', {("maybe", True)}),               # a sentence inside quotes
    ("We met Brož. after that we left.", {("after", True)}),         # a name ends the sentence
])
def test_sure_starts(text, expected):
    assert starts(text) == expected


@pytest.mark.parametrize("text, expected", [
    ("Read the details. npm installs it.", {("npm", False)}),            # not a dictionary word
    ("Run the tool via npm. then it works.", {("then", False)}),         # "npm." may be an abbreviation
    ("We sell apples, pears, etc. the rest is fruit.", {("the", False)}),  # "etc." may end a sentence
    ("We met U.S. officials. Then they left.", {("officials", False)}),
    ("Ask J. doe about it.", {("doe", False)}),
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
    "Ask Dr. smith or Mr. jones, e.g. bob, cf. that.",       # titles: name_candidates' job
    "We met at 3 p.m. today and saw fig. two.",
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
    ("url", "URL", True),             # only the capitalized form is a word
    ("iphone", "iPhone", True),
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


def test_partition_applies_a_multi_word_name_once():
    text = "We flew to hong kong."
    i = text.index("hong kong")
    ms = [Match(i, i + 9, "EN_SPECIFIC_CASE", "", "", "", ["Hong Kong"]),
          _spell(text, "kong", ["Kong", "long"]), _spell(text, "hong", ["Hong", "long"])]
    part = partition(text, ms)
    assert [(e.original, e.replacement) for e in part.edits] == [("hong kong", "Hong Kong")]
    assert part.items == []                     # its words are settled by the phrase


def test_partition_asks_about_a_multi_word_name_with_a_common_word():
    text = "We flew to new york."
    i = text.index("new york")
    ms = [Match(i, i + 8, "EN_SPECIFIC_CASE", "", "", "", ["New York"]),
          _spell(text, "york", ["York", "work"])]
    part = partition(text, ms)
    assert part.edits == []                     # "york" is a British word in lower case
    assert {it.word for it in part.items} == {"new york", "york"}


def test_case_only_spelling_items_ask_about_a_name():
    text = "I saw bill there."
    (it,) = partition(text, [_spell(text, "bill", ["Bill", "ball"])]).items
    assert it.source == "capitals" and "name" in it.rule and it.options[0] == "Bill"


@pytest.mark.parametrize("text, expected", [
    ("We met Dr. smith and Mary and john.", {"smith", "john"}),
    ("Mary and john left. The bill was paid.", {"john"}),
    ("I met John. Later john left with mark.", {"john"}),
    ("We used Google. I google things.", {"google"}),
])
def test_name_candidates(text, expected):
    assert {s.word for s in name_candidates(text, protected_spans(text))} == expected


@pytest.mark.parametrize("text", [
    "I may go. Will you? The bill came.",
    "# Rose Garden\n\nThe rose is red.",              # title case in a heading is no evidence
    "See @john and john_doe. Then John left.",
    "Apple and pear.",
    "John came. Later john left.",                     # a capital at a sentence start shows nothing
    "A small Python script. Two or more British people.",
    "Pick Other. On other systems, try again.",        # "other" has no capitalized entry
    "Mary saw `john` and [john](x) yesterday.",
])
def test_no_name_candidates(text):
    assert name_candidates(text, protected_spans(text)) == []


@pytest.mark.parametrize("text", ["(i) first", "i.e. this", "see item i)"])
def test_lowercase_i_left_alone_beside_a_bracket_or_period(text):
    i = text.index("i")
    part = partition(text, [Match(i, i + 1, "I_LOWERCASE", "", "", "", ["I"])], adjudicate_available=False)
    assert part.edits == []


# fix() end to end, without LanguageTool or typos: the sentence-start check needs neither.
from adjudicate import Cache, apply_changes  # noqa: E402

from proofix import api  # noqa: E402
from proofix.commas import CommaCache  # noqa: E402

NOTE = ("# notes\n\nthe meeting ran late. we left.\n\n- milk\n- eggs\n\nRun it. npm installs it.\n"
        "\nI met John. Later john left.\n")


def _fix(text, **kw):
    return api.fix(text, api.Options(commas="none", **kw), None, Cache(None), CommaCache(None))


def test_fix_capitalizes_sentence_starts(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    r = _fix(NOTE)
    assert r.text == (NOTE.replace("the meeting", "The meeting").replace("we left", "We left")
                      .replace("# notes", "# Notes"))
    assert apply_changes(NOTE, r.changes) == r.text
    assert {c.check for c in r.changes} == {"capitals"}
    assert sorted(m.message.split("'")[1] for m in r.lt_review) == ["john", "npm"]


def test_fix_asks_about_unsure_starts(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    r = _fix(NOTE, replay_cache=True)
    asked = {(q.check, q.options) for q in r.review if q.options}
    assert asked == {("capitals", ("Npm",)), ("capitals", ("John",))}


def test_fix_skip_capitals(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    r = _fix(NOTE, skip=frozenset({"capitals"}))
    assert r.text == NOTE and r.review == []
