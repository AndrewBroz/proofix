import json
from pathlib import Path

import pytest

from adjudicate import Cache, apply_changes
from adjudicate.llm import Endpoint
from proofix import api
from proofix.commas import COMMA_REMOVE, COMMA_REMOVE_REQUIRED, CommaCache
from proofix.lt import parse_matches

TYPOS = (Path(__file__).parent.parent / "examples" / "typos.md").read_text()


def run(text, **kw):
    return api.fix(text, api.Options(**kw), None, Cache(None), CommaCache(None))


def test_changes_reproduce_the_output(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")             # no LanguageTool, no typos
    r = run("Bad​space and&#32;entity.\r\n")
    assert apply_changes("Bad​space and&#32;entity.\r\n", r.changes) == r.text
    assert r.lt_missing
    assert {s.why for s in r.skipped} >= {"LanguageTool not found"}


def test_skip_hygiene():
    text = "Bad​space.\n"
    assert run(text, skip=frozenset({"hygiene", "mechanical", "adjudicated", "typos"})).text == text


def test_no_file_io(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", "/nonexistent")
    run(TYPOS)
    assert list(tmp_path.iterdir()) == []


def test_cached_comma_decision_is_labelled_cache(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    text = "The committee, decided to postpone the vote.\n"
    cc = CommaCache(None)
    cc.data[CommaCache.key("us|leave", "The committee, decided to postpone the vote.")] = {
        "text": "The committee decided to postpone the vote.", "confidence": 0.95, "reason": "stub"}
    r = api.fix(text, api.Options(skip=frozenset({"typos"})), None, Cache(None), cc)
    assert r.text == "The committee decided to postpone the vote.\n"
    commas = [c for c in r.changes if c.check == "commas"]
    assert len(commas) == 1 and commas[0].decided_by == "cache"
    assert apply_changes(text, r.changes) == r.text


class Fake(Endpoint):
    def chat(self, system, user, timeout=None, json_mode=True):
        if "comma placement" in system:
            return json.dumps({"changed": [], "notes": []})
        ds = []
        for line in user.splitlines():
            if line.startswith("Item "):
                options = [o.split("] ", 1)[-1] for o in line.split("options: ")[1].split(" | ")]
                ds.append({"id": int(line.split()[1]), "choice": options[0],
                           "confidence": 0.9, "reason": "model says so"})
        return json.dumps({"decisions": ds})


def test_model_decided_compound_is_labelled_model(monkeypatch):
    fixture = (Path(__file__).parent / "fixtures" / "typos.lt.json").read_text()
    monkeypatch.setattr(api, "find_languagetool", lambda: "/replay/languagetool")
    monkeypatch.setattr(api, "run_languagetool", lambda t, target, level="default", **kw: parse_matches(fixture, t))
    r = api.fix(TYPOS, api.Options(skip=frozenset({"typos", "commas"})),
                Fake(url="http://x/v1", model="m"), Cache(None), CommaCache(None))
    assert apply_changes(TYPOS, r.changes) == r.text
    third = [c for c in r.changes if c.after == "-" and c.decided_by == "model"]
    assert third and third[0].check == "adjudicated" and third[0].reason == "model says so"


def test_no_endpoint_is_not_a_review_item_per_sentence(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    r = run(TYPOS)
    assert not [i for i in r.review if "no model configured" in i.message]


# Undecided decisions are review items a reader can answer: offsets into fix()'s input,
# the options, the model's pick and the cache key.

class Picks(Endpoint):
    """Picks each item's first option with a set confidence."""
    def __init__(self, confidence):
        super().__init__(url="http://x/v1", model="m")
        self.confidence = confidence

    def chat(self, system, user, timeout=None, json_mode=True):
        ds = []
        for line in user.splitlines():
            if line.startswith("Item "):
                options = [o.split("] ", 1)[-1] for o in line.split("options: ")[1].split(" | ")]
                ds.append({"id": int(line.split()[1]), "choice": options[0],
                           "confidence": self.confidence, "reason": "model says so"})
        return json.dumps({"decisions": ds})


def ask(text, ep=None, cache=None, **kw):
    kw.setdefault("skip", frozenset({"typos", "commas"}))
    return api.fix(text, api.Options(replay_cache=True, **kw), ep, cache or Cache(None),
                   CommaCache(None))


def undecided(r):
    return [i for i in r.review if i.kind == "undecided"]


def test_undecided_double_is_question(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    text = "I saw saw it.\n"
    r = ask(text)
    [i] = undecided(r)
    [d] = r.decisions
    assert text[i.start:i.end] == "saw saw"
    assert i.options == ("saw",)
    assert i.key == Cache.key("proofix|us", d.item)
    assert i.suggestion is None and i.confidence is None
    assert i.check == "repeat" and i.pass_ == "proofix"
    assert i.explain == d.item.explain and i.explain.startswith("A word appears twice")


def test_low_confidence_pick_is_suggestion(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    text = "I saw saw it.\n"
    r = ask(text, ep=Picks(0.3))
    assert r.text == text
    [i] = undecided(r)
    assert i.suggestion == "saw" and i.confidence == 0.3
    assert i.reason == "model says so"
    assert "low confidence" in i.message


def test_offsets_map_through_pass_one(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    text = "Hello , I saw saw it.\n"
    r = ask(text)
    assert r.applied                      # pass 1 removed a space before the double
    [i] = undecided(r)
    assert text[i.start:i.end] == "saw saw"


def test_offsets_crlf_input(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    text = "First line.\r\nHello , I saw saw it.\r\n"
    r = ask(text)
    [i] = undecided(r)
    assert text[i.start:i.end] == "saw saw"
    assert i.line == 2


def test_offsets_after_pass_two(monkeypatch):
    # a consistency item sits on the text after pass 2: a pass-2 edit before it moves it
    monkeypatch.setenv("PATH", "/nonexistent")
    text = "I saw saw the e-mail and the email.\n"
    cache = Cache(None)
    first = ask(text, cache=cache)
    double = next(d for d in first.decisions if d.item.source == "repeat")
    cache.put_user(Cache.key("proofix|us", double.item), "saw")
    r = ask(text, cache=cache)
    assert r.text.startswith("I saw the")
    [i] = undecided(r)
    assert i.check == "compound"
    assert text[i.start:i.end] == "e-mail"


def test_user_answer_applied_on_replay(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    text = "I saw saw it.\n"
    [d] = ask(text).decisions
    key = Cache.key("proofix|us", d.item)
    cache = Cache(None)
    cache.put_user(key, "have seen")
    r = ask(text, cache=cache)
    assert r.text == "I have seen it.\n"
    assert undecided(r) == []
    cache.put_user(key, "KEEP")
    r = ask(text, cache=cache)
    assert r.text == text
    assert undecided(r) == []


needs_lt = pytest.mark.skipif(api.find_languagetool() is None, reason="languagetool not installed")


@needs_lt
def test_replay_cache_asks_about_lt_matches_without_endpoint():
    text = "The lettr arrived yesterday.\n"
    r = ask(text)
    assert r.text == text
    spelling = [i for i in undecided(r) if i.check == "spelling"]
    assert spelling
    i = spelling[0]
    assert text[i.start:i.end] == "lettr"
    assert len(i.options) >= 2 and "KEEP" not in i.options
    assert i.key


def test_offsets_end_before_removed_text(monkeypatch):
    # pass 1 or hygiene removes text right after the item: the end stays at the item's end
    monkeypatch.setenv("PATH", "/nonexistent")
    for text in ("I saw saw\u200b next.\n", "I saw saw .\n", "I saw saw\r\nnext.\r\n"):
        r = ask(text)
        [i] = undecided(r)
        assert text[i.start:i.end] == "saw saw", text


def test_offsets_crlf_one_word_line(monkeypatch):
    # each line ending is mapped on its own, not as one change spanning the line
    monkeypatch.setenv("PATH", "/nonexistent")
    text = "First.\r\ne-mail\r\nand the email.\r\n"
    [i] = undecided(ask(text))
    assert text[i.start:i.end] == "e-mail"


# Options.offer: matters of taste are asked, with the model's pick as the suggestion.

def test_offered_compounds_are_questions(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    text = "Send an e-mail.\n"
    assert ask(text, ep=Picks(0.95)).text == "Send an email.\n"
    r = ask(text, ep=Picks(0.95), offer=frozenset({"compounds"}))
    assert r.text == text
    [i] = undecided(r)
    assert i.check == "compound" and text[i.start:i.end] == "e-mail"
    assert (i.options, i.suggestion, i.confidence) == (("email",), "email", 0.95)
    assert "low confidence" not in i.message


def test_offered_compound_keeps_the_users_answer(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    text = "Send an e-mail.\n"
    cache = Cache(None)
    [d] = ask(text, ep=Picks(0.95), cache=cache).decisions
    cache.put_user(Cache.key("proofix|us", d.item), "email")
    r = ask(text, cache=cache, offer=frozenset({"compounds"}))
    assert r.text == "Send an email.\n" and undecided(r) == []


GROUPED = "When people speak or walk, or dance or sing or play an instrument, they move."
LATE = "Although the committee met for three hours on Tuesday the vote was postponed in the end."


class Labels(Endpoint):
    """Answers the comma prompt in label mode from a table: sentence -> (required, preferred)."""
    def __init__(self, table, confidence=0.9):
        super().__init__(url="http://x/v1", model="m")
        self.table, self.confidence, self.systems = table, confidence, []

    def chat(self, system, user, timeout=None, json_mode=True):
        self.systems.append(system)
        if "comma placement" not in system:
            return json.dumps({"decisions": []})
        changed = []
        for line in user.splitlines():
            n, sentence = line.split(". ", 1)
            if sentence in self.table:
                required, preferred = self.table[sentence]
                changed.append({"id": int(n), "required": required, "preferred": preferred,
                                "confidence": self.confidence, "reason": "model says so"})
        return json.dumps({"changed": changed, "notes": []})


def labelled(text, ep=None, cache=None, comma_cache=None, **kw):
    kw.setdefault("skip", frozenset({"typos"}))
    return api.fix(text, api.Options(offer=frozenset({"commas"}), **kw), ep, cache or Cache(None),
                   comma_cache if comma_cache is not None else CommaCache(None))


def comma_questions(r):
    return [i for i in r.review if i.check == "commas"]


def test_label_mode_offers_removing_the_authors_comma(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    ep = Labels({GROUPED: (GROUPED, GROUPED.replace("walk,", "walk"))})
    r = labelled(GROUPED + "\n", ep)
    assert r.text == GROUPED + "\n"
    [q] = comma_questions(r)
    assert q.kind == "undecided" and q.pass_ == "proofix"
    assert (q.options, q.suggestion, q.confidence) == (("walk",), "walk", 0.9)
    assert GROUPED[q.start:q.end] == "walk,"
    assert q.reason == "model says so" and q.explain == COMMA_REMOVE
    [system] = [s for s in ep.systems if "comma placement" in s]
    assert "required" in system and "optional" in system


def test_label_mode_applies_required_and_offers_optional(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    required = LATE.replace("Tuesday", "Tuesday,")
    preferred = required.replace("hours", "hours,")
    r = labelled(LATE + "\n", Labels({LATE: (required, preferred)}))
    assert r.text == required + "\n"
    [q] = comma_questions(r)
    assert (q.options, q.suggestion) == (("hours,",), "hours,")
    assert LATE[q.start:q.end] == "hours"
    assert apply_changes(LATE + "\n", r.changes) == r.text
    assert [c.after for c in r.changes if c.check == "commas"] == [","]


def test_label_mode_never_applies_a_required_removal(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    text = "The committee, decided to postpone the vote."
    fixed = text.replace("committee,", "committee")
    r = labelled(text + "\n", Labels({text: (fixed, fixed)}))
    assert r.text == text + "\n"
    [q] = comma_questions(r)
    assert (q.options, q.suggestion) == (("committee",), "committee")
    assert q.explain == COMMA_REMOVE_REQUIRED


def test_comma_question_ids_follow_the_other_decisions(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    text = "I saw saw it. " + GROUPED + "\n"
    r = labelled(text, Labels({GROUPED: (GROUPED, GROUPED.replace("walk,", "walk"))}))
    assert {d.item.source for d in r.decisions} == {"repeat", "commas"}
    ids = [d.item.id for d in r.decisions]
    assert len(ids) == len(set(ids))


def test_answered_comma_question_applies(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    comma_cache, cache = CommaCache(None), Cache(None)
    ep = Labels({GROUPED: (GROUPED, GROUPED.replace("walk,", "walk"))})
    [q] = comma_questions(labelled(GROUPED + "\n", ep, cache, comma_cache))
    cache.put_user(q.key, "walk")
    r = labelled(GROUPED + "\n", None, cache, comma_cache)      # from the caches, no model
    assert r.text == GROUPED.replace("walk,", "walk") + "\n"
    assert comma_questions(r) == []
    assert apply_changes(GROUPED + "\n", r.changes) == r.text
    cache.put_user(q.key, "KEEP")
    r = labelled(GROUPED + "\n", None, cache, comma_cache)
    assert r.text == GROUPED + "\n" and comma_questions(r) == []


def test_label_mode_guards_both_sentences(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    ep = Labels({GROUPED: (GROUPED, GROUPED.replace("walk,", "walk;"))})
    r = labelled(GROUPED + "\n", ep)
    assert r.text == GROUPED + "\n"
    assert [q.kind for q in comma_questions(r)] == ["rejected"]


def test_label_mode_has_its_own_cache_entries(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    comma_cache = CommaCache(None)
    leave = CommaCache.key("us|leave", GROUPED)
    comma_cache.data[leave] = {"text": GROUPED, "confidence": 1.0, "reason": ""}
    labelled(GROUPED + "\n", Labels({GROUPED: (GROUPED, GROUPED.replace("walk,", "walk"))}),
             comma_cache=comma_cache)
    assert comma_cache.data[leave] == {"text": GROUPED, "confidence": 1.0, "reason": ""}
    entry = comma_cache.data[CommaCache.key("us|label", GROUPED)]
    assert (entry["text"], entry["preferred"]) == (GROUPED, GROUPED.replace("walk,", "walk"))


def test_no_offer_leaves_commas_as_today(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    class Plain(Endpoint):
        def chat(self, system, user, timeout=None, json_mode=True):
            assert "required" not in system
            if "comma placement" not in system:
                return json.dumps({"decisions": []})
            return json.dumps({"changed": [{"id": 1, "text": GROUPED.replace("walk,", "walk"),
                                            "confidence": 0.9, "reason": "r"}]})
    r = api.fix(GROUPED + "\n", api.Options(skip=frozenset({"typos"}), offer=frozenset({"nonsense"})),
                Plain(url="http://x/v1", model="m"), Cache(None), CommaCache(None))
    assert r.text == GROUPED.replace("walk,", "walk") + "\n"
    assert comma_questions(r) == []


def test_comma_question_offsets_crlf_input(monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    text = "First line here.\r\n" + GROUPED + "\r\n"
    r = labelled(text, Labels({GROUPED: (GROUPED, GROUPED.replace("walk,", "walk"))}))
    [q] = comma_questions(r)
    assert text[q.start:q.end] == "walk," and q.line == 2
