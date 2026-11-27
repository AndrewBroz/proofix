"""Every question kind carries explain: plain prose for the person answering."""

import re

import pytest

from proofix import consistency, tiers
from proofix.basics import doubled_words
from proofix.lt import Match


def _match(text, word, rule, message, replacements):
    s = text.index(word)
    return Match(s, s + len(word), rule, "", message, "", replacements)


def _item(text, m):
    part = tiers.partition(text, [m], adjudicate_available=True)
    assert len(part.items) == 1
    return part.items[0]


def test_spelling_names_the_variety():
    text = "I recieve mail.\n"
    item = _item(text, _match(text, "recieve", "MORFOLOGIK_RULE_EN_GB", "Possible spelling mistake found.",
                              ["receive", "relieve"]))
    assert item.explain == ("'recieve' isn't in the British English dictionary. "
                            "LanguageTool suggests the spellings shown.")
    assert item.rule == tiers.SPELLING_RULE


@pytest.mark.parametrize("message, explain", [
    # "Did you mean …?" goes when more remains; the options already show the word
    ('Did you mean "fewer"? The noun "people" is countable.', "The noun 'people' is countable."),
    ("Did you mean simply \"discussed the\"? You do not need the word \"about\" here.",
     "You do not need the word 'about' here."),
    # a message that is only the question becomes a statement
    ("Did you mean \"it's\" (short for 'it is') instead of 'its' (possessive pronoun)?",
     "LanguageTool suggests 'it's' (short for 'it is') instead of 'its' (possessive pronoun)."),
    # a parenthesised remark left on its own is unwrapped
    ("Did you mean \"have\"? ('could of' is probably an incorrect use of the verb phrase 'could have')",
     "'could of' is probably an incorrect use of the verb phrase 'could have'."),
    # quotes made single; a full stop added
    ("Two consecutive dots", "Two consecutive dots."),
    ('Use "an" instead of \'a\' if the following word starts with a vowel sound, e.g. \'an article\'.',
     "Use 'an' instead of 'a' if the following word starts with a vowel sound, e.g. 'an article'."),
    # at most two sentences
    ("One. Two. Three.", "One. Two."),
    ("", "LanguageTool flags this wording."),
])
def test_languagetool_message_cleaned(message, explain):
    assert tiers.lt_explain(message) == explain


def test_grammar_item_uses_the_message_and_keeps_the_rule_id_out():
    text = "Less people came.\n"
    item = _item(text, _match(text, "Less", "FEWER_LESS", 'Did you mean "fewer"? The noun "people" is countable.',
                              ["Fewer"]))
    assert item.explain == "The noun 'people' is countable."
    assert "FEWER_LESS" in item.rule and "FEWER_LESS" not in item.explain


def test_typos_item_names_the_correction():
    text = "Teh plan.\n"
    m = Match(0, 3, "typos", "TYPOS", "", "", ["The"])
    assert tiers.typos_item(text, m, 1).explain == "'Teh' is a common misspelling of 'The'."
    m = Match(0, 3, "typos", "TYPOS", "", "", ["The", "Ten"])
    assert tiers.typos_item(text, m, 1).explain == "'Teh' is a common misspelling of 'The' or 'Ten'."


def test_compound_explains_by_case():
    text = "Send an e-mail. The longterm plan is a long-term plan, a long-term goal and a long term view.\n"
    its, _ = consistency.items(text, "uk")
    by_word = {i.word: i.explain for i in its}
    assert by_word["e-mail"] == "In British English, Oxford spells this 'email', without a hyphen."
    assert by_word["longterm"] == ("In British English, 'longterm' is not one word: write 'long-term' "
                                   "before a noun it describes, and 'long term' elsewhere.")
    assert by_word["long term"] == ("In British English, write 'long-term' before a noun it describes, "
                                    "and 'long term' elsewhere.")
    its, _ = consistency.items(text, "us", "ap")
    assert {i.word: i.explain for i in its}["long term"] == (
        "In American English, write 'long-term' before a noun it describes, and 'long term' elsewhere. "
        "AP style leaves that hyphen out when the meaning is clear without it.")
    its, _ = consistency.items("A cyber attack.\n", "us")
    assert its[0].explain == ("In American English, this may be one word: 'cyberattack'. American usage "
                              "closes most established compounds.")


def test_case_explain_counts_the_forms():
    text = "Some Frontier AI labs, frontier AI labs, frontier AI labs and frontier AI labs.\n"
    its, _ = consistency.items(text, "us")
    assert [i.explain for i in its] == [
        "This document writes 'frontier AI' 3 times and 'Frontier AI' once. A term keeps one "
        "capitalisation throughout, unless one use is a heading or a proper name."]


def _all_kinds():
    """One item of every question kind."""
    out = []
    t = "I recieve mail. Less people came.\n"
    part = tiers.partition(t, [
        _match(t, "recieve", "MORFOLOGIK_RULE_EN_US", "Possible spelling mistake found.", ["receive"]),
        _match(t, "Less", "FEWER_LESS", 'Did you mean "fewer"?', ["Fewer"])], adjudicate_available=True)
    out += part.items
    t = "We saw the the cat.\n"
    out.append(tiers.double_item(t, doubled_words(t, [])[0], 1))
    out.append(tiers.typos_item("Teh plan.\n", Match(0, 3, "typos", "TYPOS", "", "", ["The"]), 1))
    for variety in ("us", "uk"):
        its, _ = consistency.items("Send an e-mail. The longterm plan, a long-term plan and a long term "
                                   "plan. Some Frontier AI labs, frontier AI labs, frontier AI labs.\n", variety)
        out += its
    assert {i.source for i in out} == {"spelling", "grammar", "repeat", "compound", "consistency"}
    return out


@pytest.mark.parametrize("item", _all_kinds(), ids=lambda i: f"{i.source}:{i.word}")
def test_every_kind_has_a_plain_explain(item):
    assert item.explain
    assert "KEEP" not in item.explain and "[[" not in item.explain
    assert not re.search(r"\b(choose|option)", item.explain, re.I)
    assert not re.search(r"[A-Z]+_[A-Z_]+", item.explain)      # no rule ids
    assert item.explain not in item.rule                          # written once
