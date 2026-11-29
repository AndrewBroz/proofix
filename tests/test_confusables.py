"""Confusable words (confusables.candidates): its/it's, their/there/they're,
your/you're, whose/who's and then/than, where the context leaves doubt."""

import pytest

from adjudicate import Cache, apply_changes, protected_spans

from proofix import api
from proofix.commas import CommaCache
from proofix.confusables import candidates


def found(text, accept=frozenset()):
    """{(word as written, options)} for each doubtful occurrence in text."""
    return {(c.word, c.options) for c in candidates(text, protected_spans(text), accept)}


@pytest.mark.parametrize("text, expected", [
    ("Do labs have oversight, given that it's grading is all automated?", {("it's", ("its",))}),
    ("given that it’s grading is automated", {("it’s", ("its",))}),       # keeps the curly apostrophe
    ("Its raining today.", {("Its", ("It's",))}),                          # keeps the capital
    ("Their going home now.", {("Their", ("There", "They're"))}),
    ("They're house is big.", {("They're", ("Their", "There"))}),
    ("Your going to love it.", {("Your", ("You're",))}),
    ("Who's book is this?", {("Who's", ("Whose",))}),
    ("She is taller then him.", {("then", ("than",))}),
    ("We ate, than we left.", {("than", ("then",))}),
])
def test_doubtful_occurrences(text, expected):
    assert found(text) == expected


def test_a_new_apostrophe_follows_the_note():
    assert found("It’s a long day and its raining.") == {("its", ("it’s",))}
    assert found("It's a long day and its raining.") == {("its", ("it's",))}


@pytest.mark.parametrize("text", [
    "It's a good day. It's not over. It's been long. It's the end.",
    "The firm kept its own counsel.",
    "There is time. There are two. There was one. There's more.",
    "I was there. Put it over there, then leave.",
    "We went there yesterday.",
    "You're a star. You're not alone.",
    "Who's the author? Who's been here?",
    "It is more than enough. Better than ever. Rather than wait.",
    "Eat, and then leave. Since then, quiet. Back then it was. Then we left.",
    "Run `its value` and see [the docs](https://example.com/their).",
    "---\ntitle: its there\n---\n",
])
def test_clear_occurrences_are_left_alone(text):
    assert found(text) == set()


def test_accept_list_words_are_left_alone():
    assert found("Their going home.", accept=frozenset({"their"})) == set()


# fix() end to end, without LanguageTool or typos: the check needs neither.
SENTENCE = "Do labs have oversight over current post-training, given that it’s grading is all automated?\n"


def _fix(text, **kw):
    return api.fix(text, api.Options(commas="none", **kw), None, Cache(None), CommaCache(None))


def test_fix_asks_the_model(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    r = _fix(SENTENCE, replay_cache=True, skip=frozenset({"capitals", "compounds"}))
    asked = {(q.check, q.options) for q in r.review if q.options}
    assert asked == {("confusables", ("its",))}


def test_fix_without_a_model_leaves_them(monkeypatch):
    # Most occurrences are right: without a model to ask, listing each would bury the
    # real questions. The missing model is reported once, as model decisions skipped.
    monkeypatch.setenv("PATH", "/nonexistent")
    r = _fix(SENTENCE, skip=frozenset({"capitals", "compounds"}))
    assert r.text == SENTENCE and r.review == []


def test_fix_skip_confusables(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    r = _fix(SENTENCE, replay_cache=True, skip=frozenset({"capitals", "compounds", "confusables"}))
    assert not any(q.options for q in r.review)


def test_fix_applies_a_confident_answer(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    from adjudicate.core import Decision

    def fake_adjudicate(ep, scope, items, *a, **k):
        return [Decision(i, i.options[0], 0.95, "possessive") for i in items]

    monkeypatch.setattr(api, "adjudicate", fake_adjudicate)
    r = _fix(SENTENCE, replay_cache=True, skip=frozenset({"capitals", "compounds"}))
    assert r.text == SENTENCE.replace("it’s grading", "its grading")
    assert apply_changes(SENTENCE, r.changes) == r.text
    assert {c.check for c in r.changes} == {"adjudicated"}


def test_a_model_answer_keeps_the_notes_apostrophe(monkeypatch):
    # LanguageTool and the model suggest "you're" with a straight apostrophe.
    monkeypatch.setenv("PATH", "/nonexistent")
    from adjudicate.core import Decision

    def fake_adjudicate(ep, scope, items, *a, **k):
        return [Decision(i, "you're" if i.word == "your" else "KEEP", 0.95, "") for i in items]

    monkeypatch.setattr(api, "adjudicate", fake_adjudicate)
    text = "It’s late, and your going to love it.\n"
    r = _fix(text, replay_cache=True, skip=frozenset({"capitals", "compounds"}))
    assert r.text == "It’s late, and you’re going to love it.\n"
    assert apply_changes(text, r.changes) == r.text


def test_a_curly_apostrophe_is_straightened_in_a_straight_note():
    from proofix.confusables import in_note_style
    assert in_note_style("you’re", "'") == "you're"
    assert in_note_style("you're", "’") == "you’re"


def test_foreign_titles_and_citation_keys_are_left_alone(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    text = ("- VC theory: Vapnik & Chervonenkis, *Teor. Veroyatnost. i Primenen.* 16:2 (1971);\n"
            "- As shown [@recieve2020; @smith:teh-result].\n")
    r = _fix(text, replay_cache=True)
    assert r.text == text


def test_languagetools_confusable_item_gets_the_confusables_rule(monkeypatch):
    # LanguageTool's YOUR rule raises "your going"; its generic rule let the model keep it.
    import json
    from proofix.lt import parse_matches
    text = "He said it works and your going to love it.\n"
    at = text.index("your")
    fixture = json.dumps({"matches": [{
        "offset": at, "length": 4, "message": "Did you mean you're?",
        "replacements": [{"value": "you're"}], "rule": {"id": "YOUR", "category": {"id": "GRAMMAR"}},
        "context": {"text": text.strip(), "offset": at, "length": 4}}]})
    monkeypatch.setenv("PATH", "/nonexistent")
    monkeypatch.setattr(api, "find_languagetool", lambda: "/replay/languagetool")
    monkeypatch.setattr(api, "run_languagetool", lambda t, *a, **k: parse_matches(fixture, t))
    seen = []

    def fake_adjudicate(ep, scope, items, *a, **k):
        seen.extend(items)
        return []

    monkeypatch.setattr(api, "adjudicate", fake_adjudicate)
    _fix(text, replay_cache=True, skip=frozenset({"capitals", "compounds"}))
    [it] = [i for i in seen if i.word == "your"]
    assert it.source == "confusables" and "no verb follows" in it.rule
