"""Library API: proofread a Markdown string; the CLI is a wrapper around fix()."""

from __future__ import annotations

import difflib
import re
import shutil
import subprocess
from dataclasses import dataclass, replace

from adjudicate import Annotation, Change, ReviewItem, Skipped, compose, derive_changes
from adjudicate import Cache, Edit, adjudicate, apply_edits, protected_spans, question, system_prompt
from adjudicate.apply import to_offsets
from adjudicate.core import Decision
from adjudicate.llm import Endpoint

from . import basics, capitals, confusables, consistency, hygiene
from .commas import CommaCache, CommaResult, correct_commas, offer_item, split_edits
from .lt import LanguageToolServer, Match, find_languagetool, run_languagetool
from .tiers import (IGNORED, MECHANICAL, REPEAT, VARIETY_DISABLED, Partition, _line_col,
                    accepted_double, capital_item, confusable_item, double_item, double_message, double_route,
                    partition, typos_edits, typos_item, typos_matches)

TASK = "You are a meticulous copy editor fixing typos and punctuation in a document written in {variety}."
VARIETY = {"us": "American English", "uk": "British English"}
TIERS = ("hygiene", "mechanical", "basics", "typos", "adjudicated", "capitals", "confusables", "compounds",
         "commas")


@dataclass
class Options:
    target: str = "us"
    accept: frozenset[str] = frozenset()
    lt_level: str = "default"
    style: str = "none"
    commas: str = "gated"
    optional_commas: str = "leave"
    max_sentences: int | None = None
    min_confidence: float = 0.8
    parallel: int = 4
    verbose: bool = False
    skip: frozenset[str] = frozenset()
    replay_cache: bool = False    # ask with no endpoint: matches, doubles, held typos and compounds
                                  # go through adjudicate(), answered from the cache or left undecided
    oxford_ize: bool = False      # the style guide uses -ize: LanguageTool's Oxford rules stay on
    offer: frozenset[str] = frozenset()   # tiers whose matters of taste are asked, not applied:
                                          # "compounds" and "commas"; other names are ignored


@dataclass
class Result:
    text: str
    changes: list[Change]
    review: list[ReviewItem]
    skipped: list[Skipped]
    applied: list[Edit]
    decisions: list[Decision]
    comma_results: list[CommaResult]
    lt_review: list[Match]
    typos_fixed: int
    hygiene_notes: list[str]
    lt_missing: bool


def run_typos(text: str, accept: set[str] | frozenset[str] = frozenset()) -> tuple[list[Edit], list[Match]]:
    """Known misspellings from the `typos` tool, if installed: (edits applied outright,
    matches a model or a person decides). See tiers.typos_edits."""
    exe = shutil.which("typos")
    if not exe:
        return [], []
    proc = subprocess.run([exe, "--format", "json", "-"], input=text, capture_output=True, text=True)
    return typos_edits(text, proc.stdout, accept=accept), typos_matches(text, proc.stdout, accept=accept)


# Rules partition() ignores, and CONSECUTIVE_SPACES (WHITESPACE_RULE's duplicate), are
# disabled in LanguageTool itself: a server drops overlapping matches, so a rule that is
# ignored anyway must not knock out one that is not.
LT_DISABLED = IGNORED | {"CONSECUTIVE_SPACES"}


def lt_disabled(o: Options) -> list[str]:
    """The rules LanguageTool runs without: LT_DISABLED, and those that contradict the variety."""
    key = "us" if o.target == "us" else ("uk_ise" if not o.oxford_ize else None)
    return sorted(LT_DISABLED | (VARIETY_DISABLED[key] if key else frozenset()))


def _overlap_reviews(before: str, applied: list[Edit], rejected: list[Edit], after: str,
                     routed: set[tuple[int, int]], at_before: bool = False,
                     rules: dict | None = None) -> list[Match]:
    """Review matches for edits apply_edits rejected because another edit overlapped them,
    where the original is still in the text: nothing is dropped silently. Positions are in
    `after`, or in `before` with at_before (when the review list is read against it).
    `rules` names the LanguageTool rule behind a model's edit (its source is "adjudicated")."""
    out = []
    for e in rejected:
        s, _ = to_offsets(before, e)
        if before[s:s + len(e.original)] != e.original:
            continue                      # stale: the text no longer matches the edit
        pos = _shifted(before, applied, s)
        found = after.find(e.original, max(0, pos - len(e.original)), pos + 2 * len(e.original))
        if found < 0:
            continue                      # the overlapping edit changed this text too
        where = s if at_before else found
        key = _line_col(before if at_before else after, where)
        if key in routed:
            continue
        routed.add(key)
        rule = (rules or {}).get((e.line, e.start, e.original, e.replacement))
        out.append(Match(where, where + len(e.original), e.source, "",
                         f"'{e.original}' -> '{e.replacement}' not applied: it overlaps another edit"
                         + (f" ({rule})" if rule else ""), ""))
    return out


def _unshift(spans: list[tuple[int, int, int]], pos: int, end: bool = False) -> int:
    """Where offset `pos` of an edited text was before the edits. Each span is an edit's
    (start, end, replacement length), in the earlier text, in order. A start offset inside
    a replacement maps to the start of the text it replaced. An exclusive end offset maps
    to the end of that text, and one at an edit's start stays before the edit: it does not
    take in text the edit removed."""
    delta = 0
    for s, t, n in spans:
        if pos < s + delta or (end and pos == s + delta):
            break
        if pos < s + delta + n:
            return t if end else s
        delta += n - (t - s)
    return pos - delta


def _line_spans(before: str, after: str) -> list[tuple[int, int, int]]:
    """The (start, end, replacement length) spans that turn `before` into `after`, two
    texts with the same lines: hygiene's normalisation (CRLF and lone CR to LF, NFC).
    Line by line, with each line ending apart from the line's text, so a change to one
    never takes in the other."""
    spans, pos = [], 0
    for line_a, line_b in zip(before.splitlines(keepends=True), after.splitlines(keepends=True)):
        body_a, body_b = line_a.splitlines()[0], line_b.splitlines()[0]
        parts = ((body_a, body_b, pos), (line_a[len(body_a):], line_b[len(body_b):], pos + len(body_a)))
        for a, b, at in parts:
            if a != b:
                ops = difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
                spans += [(at + i, at + j, n - m) for tag, i, j, m, n in ops if tag != "equal"]
        pos += len(line_a)
    return spans


def _unstaged(stages: list[tuple[str, list[Edit]]], pos: int, end: bool = False) -> int:
    """Where offset `pos` of the text after `stages` (each a text and the edits applied
    to it) was in the first stage's text. See _unshift for `end`."""
    for before, applied in reversed(stages):
        pos = _unshift(sorted((*to_offsets(before, e), len(e.replacement)) for e in applied), pos, end)
    return pos


def _input_line(stages: list[tuple[str, list[Edit]]], pos: int) -> int:
    """The line of fix()'s input that offset `pos` of the text after `stages` came from:
    review lines are the reader's lines."""
    return _line_of(stages[0][0], _unstaged(stages, pos))


def _line_start(text: str, line: int) -> int:
    pos = 0
    for _ in range(line - 1):
        nxt = text.find("\n", pos)
        if nxt < 0:
            break
        pos = nxt + 1
    return pos


def _quoted(message: str, word: str) -> bool:
    return any(f"{a}{word}{b}" in message for a, b in (("'", "'"), ("\u2018", "\u2019"), ('"', '"'),
                                                         ("\u201c", "\u201d")))


def _named(text: str, m: Match) -> Match:
    """A review match whose message names the text it flags ("'colur': Possible spelling
    mistake found."), unless the message already quotes it."""
    word = " ".join(text[m.start:m.end].split())
    if not word or _quoted(m.message, word):
        return m
    return replace(m, message=f"'{word}': {m.message}")


def _staged_changes(original: str, middle: str, final: str, first_ann: list[Annotation],
                    rest_ann: list[Annotation]) -> list[Change]:
    """Changes original -> final, labelled stage by stage: pass 1's on original -> middle,
    the rest on middle -> final, composed onto the original. A later change that overlaps
    a pass-1 change replaces it (one change, labelled by the later edit)."""
    first = derive_changes(original, middle, first_ann, "proofix")
    second = derive_changes(middle, final, rest_ann, "proofix")
    for n, c in enumerate(first, 1):
        c.id = f"a{n}"
    for n, c in enumerate(second, 1):
        c.id = f"b{n}"
    composed = compose(original, middle, first, second)
    superseded = {d for c in composed for d in c.depends_on}
    out = [c for c in composed if c.id not in superseded]
    for c in out:
        c.id, c.depends_on = "", ()
    return sorted(out, key=lambda c: (c.start, c.end))


def _decided_by(d: Decision, model_used: bool) -> str:
    return "cache" if d.cached else ("model" if model_used else "rule")


def _line_of(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _shifted(text: str, applied: list[Edit], pos: int) -> int:
    """Where offset `pos` of `text` lands once `applied` (edits on `text`) are made."""
    delta = 0
    for e in applied:
        s, t = to_offsets(text, e)
        if t <= pos:
            delta += len(e.replacement) - (t - s)
    return pos + delta


def fix(text: str, options: Options, endpoint: Endpoint | None, cache: Cache,
        comma_cache: CommaCache, lt_server: LanguageToolServer | None = None) -> Result:
    """Proofread text; no I/O on the caller's files. Raises LTError if LanguageTool fails.
    With `lt_server` (a running LanguageToolServer), LanguageTool is asked through it."""
    o, ep = options, endpoint
    skip = o.skip
    asking = ep is not None or o.replay_cache
    accept = {w.lower() for w in o.accept}
    original = text
    skipped: list[Skipped] = []
    hygiene_notes: list[str] = []
    edits: list[Edit] = []
    typos_held: list[Match] = []
    if "hygiene" not in skip:
        text, hygiene_notes = hygiene.normalize_text(text)
        h_edits, h_notes = hygiene.plan(text)
        edits += h_edits
        hygiene_notes += [f"L{n.line} {n.message}" for n in h_notes]
    if "typos" not in skip:
        if shutil.which("typos") is None:
            skipped.append(Skipped("known-misspelling fixes", "typos not found", "brew install typos-cli"))
        else:
            t_edits, typos_held = run_typos(text, accept)
            edits += t_edits
    typos_fixed = sum(1 for e in edits if e.source == "typos")
    decisions: list[Decision] = []
    review: list[Match] = []
    review_items: list[ReviewItem] = []
    lt_wanted = not {"mechanical", "adjudicated"} <= skip
    disabled = lt_disabled(o)
    # what the server's overlap filtering must not hide: every rule tier 1 applies or routes
    ensure = sorted(MECHANICAL) if lt_server is not None else None
    lt = find_languagetool() if lt_wanted else None
    lt_missing = lt_wanted and not lt
    if lt_missing:
        skipped.append(Skipped("grammar and spelling fixes (tiers 1 and 2)", "LanguageTool not found",
                               "brew install languagetool"))
    # basics' doubled words always run (LanguageTool misses "that that"), deduplicated
    # against its repeat rule; basics' spacing stands in for LanguageTool's mechanical
    # pass only when that pass will not run.
    use_doubles = "basics" not in skip
    use_spacing = use_doubles and not (lt and "mechanical" not in skip)
    # Pass 1: mechanical faults (typos, whitespace, doubled punctuation), applied.
    pass1_review: list[Match] = []
    lt_repeats: set[tuple[int, int]] = set()
    lt_p1 = bool(lt) and "mechanical" not in skip
    lt_flagged: set[int] = set()          # where pass 1's LanguageTool saw a repeated word
    unflagged: list[int] = []             # closed-list doubles it did not see: routed, not applied
    if lt_p1:
        matches = run_languagetool(text, o.target, o.lt_level, disabled=disabled, server=lt_server,
                                   ensure=ensure)
        lt_flagged = {m.start for m in matches if m.rule == REPEAT}
        p1 = partition(text, matches, accept, adjudicate_available=False,
                       capitals="capitals" not in skip)
        edits += p1.edits
        lt_repeats = {(e.line, e.start) for e in p1.edits if e.source == REPEAT}
        if "adjudicated" in skip:      # no pass 2 to route them: keep pass 1's mechanical reviews
            pass1_review = [m for m in p1.review if m.rule in MECHANICAL]
    if use_doubles:
        spans = protected_spans(text)
        if use_spacing:
            edits += basics.spacing_edits(text, spans)
        for d in basics.doubled_words(text, spans):
            if double_route(d, asking) != "edit" or accepted_double(text, d, accept):
                continue
            if lt_p1 and d.first_start not in lt_flagged:
                # LanguageTool knows exceptions the closed list does not: its silence means
                # a model or a person decides (below, on the cleaned text).
                unflagged.append(d.first_start)
                continue
            e = basics.double_edit(text, d)
            if (e.line, e.start) not in lt_repeats:        # LanguageTool's edit is the one kept
                edits.append(e)
    pre_text = text
    text, rejected_p1 = apply_edits(text, edits)
    applied = [e for e in edits if e not in rejected_p1]
    stages: list[tuple[str, list[Edit]]] = [(pre_text, list(applied))]
    unflagged_at = {_line_col(text, _shifted(pre_text, applied, p)) for p in unflagged}
    p1_rejected_repeats = [e for e in rejected_p1 if e.source == REPEAT]
    lt_pass2 = bool(lt) and "adjudicated" not in skip
    item_rules: dict[int, str] = {}       # item id -> the rule that raised it
    # Pass 2: judgement calls on the cleaned text, so spans no longer collide.
    review_text = text
    if lt_pass2:
        matches = run_languagetool(text, o.target, o.lt_level, disabled=disabled, server=lt_server,
                                   ensure=ensure)
        part = partition(text, matches, accept, adjudicate_available=asking,
                         capitals="capitals" not in skip)
        item_rules.update(part.rules)
        # Pass 2's outright edits are audited like pass 1's: anything pass 1 exposed, a repeat
        # pass 1 did not catch ("the  the"), or an edit that lost to an overlapping one there.
        edits = list(part.edits)
        review = part.review
    else:
        part = Partition([], [], [])
        edits = []
        review = [replace(m, start=_shifted(pre_text, applied, m.start),
                          end=_shifted(pre_text, applied, m.end)) for m in pass1_review]
    if use_doubles:
        # Doubles outside the closed list: adjudicated with a model, else reviewed.
        # One LanguageTool's repeat rule already routed is not raised twice.
        seen = ({(i.line, i.start) for i in part.items if i.source == "repeat"}
                | {_line_col(text, m.start) for m in review if m.rule in (REPEAT, "basics")})
        next_id = max((i.id for i in part.items), default=0) + 1
        spans = protected_spans(text)
        seen |= {(e.line, e.start) for e in edits if e.source == REPEAT}
        for d in basics.doubled_words(text, spans):
            route = double_route(d, asking)
            if accepted_double(text, d, accept) or _line_col(text, d.first_start) in seen:
                continue
            # A closed-list double LanguageTool ran over and did not flag (pass 2 did not, or
            # pass 1 did not and there is no pass 2): a model or a person decides.
            if route == "edit" and (lt_pass2 or _line_col(text, d.first_start) in unflagged_at):
                route = "item" if asking else "review"
            if route == "edit":       # one pass 1 could not apply ("the  the" beside a whitespace fix)
                edits.append(basics.double_edit(text, d))
                seen.add(_line_col(text, d.first_start))
            elif route == "item":
                part.items.append(double_item(text, d, next_id))
                next_id += 1
            else:      # listed with LanguageTool's review matches, so the CLI shows it too
                review.append(Match(d.first_start, d.end, "basics", "", double_message(text, d), ""))
        # A space before : ; ! ? with more text after it may be a key ("Press : to"): a person decides.
        if use_spacing:
            review += [Match(p, p + 1, "basics", "", f"space before '{mark}'", "")
                       for p, mark in basics.spacing_notes(text, spans)]
    if "capitals" not in skip:
        # Lower-case sentence starts: sure ones capitalized, the rest a model or a person
        # decides. A word another check already routes is not raised twice.
        taken = ({(e.line, e.start) for e in edits} | {(i.line, i.start) for i in part.items}
                 | {_line_col(text, m.start) for m in review})
        next_id = max((i.id for i in part.items), default=0) + 1
        spans = protected_spans(text)
        found = capitals.sentence_starts(text, spans, accept)
        found += capitals.name_candidates(text, spans, accept)
        for st in found:
            line, col = _line_col(text, st.pos)
            if (line, col) in taken:
                continue
            taken.add((line, col))
            if st.sure:
                edits.append(Edit(line, col, col + len(st.word) - 1, st.word, st.capitalized, "capitals"))
            elif asking:
                part.items.append(capital_item(text, st, next_id))
                item_rules[next_id] = "SENTENCE_START"
                next_id += 1
            else:
                kind = "be a name" if st.name else "start a sentence"
                review.append(Match(st.pos, st.end, "capitals", "",
                                    f"'{st.word}' may {kind} ({st.why}): '{st.capitalized}'?", ""))
    if "confusables" not in skip and asking:
        # its/it's, their/there/they're and the like where the context leaves doubt: a
        # model decides. Without one they are left: most are right. A word another check
        # already routes is not raised twice.
        taken = ({(e.line, e.start) for e in edits} | {(i.line, i.start) for i in part.items}
                 | {_line_col(text, m.start) for m in review})
        next_id = max((i.id for i in part.items), default=0) + 1
        lt_items = {(i.line, i.start): n for n, i in enumerate(part.items)}
        for c in confusables.candidates(text, protected_spans(text), accept):
            at = _line_col(text, c.pos)
            n = lt_items.get(at)
            if n is not None and part.items[n].word == c.word:
                # LanguageTool raised it with a generic rule, which lets the model keep
                # "your going to love it". The confusables question asks it properly.
                part.items[n] = confusable_item(text, c, part.items[n].id)
                continue
            if at in taken:
                continue
            part.items.append(confusable_item(text, c, next_id))
            item_rules[next_id] = "CONFUSABLE"
            next_id += 1
    if not lt_pass2 and p1_rejected_repeats:
        # A pass-1 repeat edit that lost to an overlapping edit, with no pass 2 to catch it
        # and basics not routing it either: a person decides, nothing is dropped silently.
        routed = ({(e.line, e.start) for e in edits} | {(i.line, i.start) for i in part.items}
                  | {_line_col(text, m.start) for m in review})
        for e in p1_rejected_repeats:
            pos = _shifted(pre_text, applied, to_offsets(pre_text, e)[0])
            m = re.match(r"([^\W\d_]\S*)[ \t]+(\S+)", text[pos:])
            if not m or m.group(1).lower() != m.group(2).lower() or _line_col(text, pos) in routed:
                continue
            review.append(Match(pos, m.end() + pos, REPEAT, "",
                                f"repeated word '{m.group(1)} {m.group(2)}'", ""))
    routed = ({(e.line, e.start) for e in edits} | {(i.line, i.start) for i in part.items}
              | {_line_col(text, m.start) for m in review})
    if typos_held:
        # typos' findings that are not provably right: a model decides (KEEP offered), else
        # a person. One LanguageTool already routed at the same place is not raised twice.
        next_id = max((i.id for i in part.items), default=0) + 1
        for m in typos_held:
            s = _shifted(pre_text, applied, m.start)
            word = pre_text[m.start:m.end]
            if text[s:s + len(word)] != word:
                found = text.find(word, max(0, s - len(word)), s + 2 * len(word))
                if found < 0:
                    continue              # an overlapping fix changed the word
                s = found
            key = _line_col(text, s)
            held = replace(m, start=s, end=s + len(word))
            if key in routed:
                # typos' reason names the word and its correction: it replaces a
                # LanguageTool review of the same word ("Possible spelling mistake found.")
                same = [k for k, r in enumerate(review) if r.start == s and r.end == s + len(word)]
                if same and not asking:
                    review[same[0]] = held
                continue
            routed.add(key)
            if asking:
                part.items.append(typos_item(text, held, next_id))
                item_rules[next_id] = "TYPOS"
                next_id += 1
            else:
                review.append(held)
    # A pass-1 edit that lost to an overlapping one (other than the repeats above).
    # One a pass-2 edit covers is resolved by it: not listed.
    covered = [to_offsets(text, e) for e in edits]
    review += [m for m in _overlap_reviews(pre_text, applied,
                                           [e for e in rejected_p1 if e.source != REPEAT], text, routed)
               if not any(s < m.end and m.start < t for s, t in covered)]
    system = system_prompt(TASK.format(variety=VARIETY[o.target]))
    adj_rules: dict[tuple, str] = {}
    apostrophe = confusables.note_apostrophe(text)
    if part.items:
        decisions = adjudicate(ep, f"proofix|{o.target}", part.items, cache,
                               parallel=o.parallel, verbose=o.verbose, system=system,
                               log_name="proofix")
        for d in decisions:
            d.withhold(o.min_confidence)
            if d.replacement is not None:
                e = Edit(d.item.line, d.item.start, d.item.end, d.item.word,
                         confusables.in_note_style(d.replacement, apostrophe), "adjudicated")
                edits.append(e)
                if d.item.id in item_rules:
                    adj_rules[(e.line, e.start, e.original, e.replacement)] = item_rules[d.item.id]
    new_text, rejected = apply_edits(text, edits)
    pass2_applied = [e for e in edits if e not in rejected]
    # an edit (a decision, too) that lost to an overlapping one: listed unless already listed
    review += _overlap_reviews(text, pass2_applied, rejected, new_text,
                               {_line_col(text, m.start) for m in review}, at_before=True,
                               rules=adj_rules)
    applied += pass2_applied
    stages.append((text, pass2_applied))
    p2_items = {id(d.item) for d in decisions}
    text = after_p2 = new_text
    # Pass 3: compounds and consistency, on the text as it now stands.
    if "compounds" not in skip and asking:
        c_items, groups = consistency.items(text, o.target, o.style)
        if c_items:
            c_decisions = adjudicate(ep, f"proofix|{o.target}", c_items, cache,
                                     parallel=o.parallel, verbose=o.verbose, system=system,
                                     log_name="proofix")
            c_edits = []
            for d in c_decisions:
                d.withhold(o.min_confidence)
                if "compounds" in o.offer and d.item.source == "compound":
                    d.offer()
                if not d.replacement:
                    continue
                for g in groups[d.item.id]:
                    line = text.count("\n", 0, g.start) + 1
                    col = g.start - (text.rfind("\n", 0, g.start) + 1) + 1
                    rep = consistency._recase(g.form, d.replacement.lower())
                    c_edits.append(Edit(line, col, col + (g.end - g.start) - 1, g.form, rep,
                                        "adjudicated"))
            decisions += c_decisions
            new_text, rejected = apply_edits(text, c_edits)
            applied += [e for e in c_edits if e not in rejected]
            stages.append((text, [e for e in c_edits if e not in rejected]))
            text = new_text
    new_text = text

    before_commas = new_text
    comma_results: list[CommaResult] = []
    comma_decisions: list[Decision] = []
    if "commas" not in skip and o.commas != "none":
        label = "commas" in o.offer
        cedits, comma_results = correct_commas(new_text, o.target, ep, comma_cache,
                                               "label" if label else o.optional_commas, o.min_confidence,
                                               parallel=o.parallel, verbose=o.verbose,
                                               gate=o.commas == "gated",
                                               max_sentences=o.max_sentences)
        if label:
            # Each offered edit is a question. A user's answer from the cache applies it
            # or leaves it; otherwise the model's edit is the suggestion. Their ids follow
            # the earlier decisions' ids, so each id in Result.decisions is unique.
            first_id = max((d.item.id for d in decisions), default=0) + 1
            offered = []
            for r in comma_results:
                _, removals, optional = split_edits(new_text, r)
                for e in removals + optional:
                    item = offer_item(new_text, e, first_id + len(offered), required=e in removals)
                    if item is not None:
                        offered.append((r, item))
            answers = adjudicate(None, f"proofix|{o.target}", [item for _, item in offered], cache)
            for (r, item), d in zip(offered, answers):
                if not d.user:
                    d = Decision(item, item.options[0], r.confidence, r.reason.removesuffix(" (cached)"),
                                 cached=r.reason.endswith("(cached)"))
                    d.offer()
                elif d.replacement is not None:
                    cedits.append(Edit(item.line, item.start, item.end, item.word, d.replacement, "commas"))
                comma_decisions.append(d)
        final, cskipped = apply_edits(new_text, cedits)
        applied += [e for e in cedits if e not in cskipped]
        new_text = final

    # Most specific label last-wins-first: commas, then adjudicated, then plain edits.
    ann: list[Annotation] = []
    for r in comma_results:
        by = "cache" if r.reason.endswith("(cached)") else ("model" if ep is not None else "rule")
        for e in split_edits(before_commas, r)[0]:
            ann.append(Annotation(e.original, e.replacement, "commas", r.reason, by, r.confidence))
    for d in comma_decisions:
        if d.replacement is not None:
            ann.append(Annotation(d.item.word, d.replacement, "commas", d.reason, "cache", d.confidence))
    for d in decisions:
        if d.replacement is not None:
            ann.append(Annotation(d.item.word, confusables.in_note_style(d.replacement, apostrophe),
                                  "adjudicated", d.reason,
                                  _decided_by(d, ep is not None), d.confidence))
    ann += [Annotation(e.original, e.replacement, e.source) for e in applied]
    changes = derive_changes(original, new_text, ann, "proofix")
    if any(c.check == "proofix" for c in changes):
        # A pass-1 edit can make the text a later edit applies to ("teh the" -> "the the"
        # -> "the"), which no annotation reproduces on the original: label each stage on
        # its own text and compose them, when that leaves fewer changes unlabelled.
        p1 = len(stages[0][1])                 # applied[:p1] are pass 1's edits
        n_plain = len(applied)
        first_ann = ann[len(ann) - n_plain:len(ann) - n_plain + p1]
        rest_ann = ann[:len(ann) - n_plain] + ann[len(ann) - n_plain + p1:]
        staged = _staged_changes(original, review_text, new_text, first_ann, rest_ann)
        if sum(c.check == "proofix" for c in staged) < sum(c.check == "proofix" for c in changes):
            changes = staged
    for c in changes:
        c.pass_ = "proofix"

    # Review lines are fix()'s input lines: each position is mapped back through the
    # edits applied after the text it was found in (pass 1 can remove a line break).
    review = [_named(review_text, m) for m in review]
    # Offsets into fix()'s input: back through the stages, then through hygiene's
    # normalisation (CRLF and lone CR to LF, NFC), which no stage records.
    undecided = [d for d in decisions if d.choice is None]
    comma_questions = [d for d in comma_decisions if d.choice is None]
    normalised = (_line_spans(original, stages[0][0])
                  if (undecided or comma_questions or review) and original != stages[0][0] else [])
    # An alert's span is the words it flags, such as one misspelt word, so a reader can act on them.
    review_items += [ReviewItem(_input_line(stages[:1], m.start), "alert", m.message, m.rule, "proofix",
                                _unshift(normalised, _unstaged(stages[:1], m.start)),
                                _unshift(normalised, _unstaged(stages[:1], m.end, True), True))
                     for m in review]

    def item_stage(item) -> tuple[list, str]:   # pass 2's items are on review_text, pass 3's on after_p2
        return (stages[:1], review_text) if id(item) in p2_items else (stages[:2], after_p2)

    def item_line(item) -> int:
        before, at = item_stage(item)
        return _input_line(before, _line_start(at, item.line))

    def input_offset(item, pos: int, end: bool = False) -> int:
        return _unshift(normalised, _unstaged(item_stage(item)[0], pos, end), end)

    for d in undecided:
        s, e = to_offsets(item_stage(d.item)[1], Edit(d.item.line, d.item.start, d.item.end, "", "", ""))
        message = (f"repeated word '{' '.join(d.item.word.split())}': {d.reason}"
                   if d.item.source == "repeat" else f"'{d.item.word}': {d.reason}")
        review_items.append(question(d, f"proofix|{o.target}", item_line(d.item), input_offset(d.item, s),
                                     input_offset(d.item, e, end=True), message, "proofix"))
    for d in comma_questions:       # on the text before the comma tier: after every stage
        s, e = to_offsets(before_commas, Edit(d.item.line, d.item.start, d.item.end, "", "", ""))
        review_items.append(question(d, f"proofix|{o.target}", _input_line(stages, s),
                                     _unshift(normalised, _unstaged(stages, s)),
                                     _unshift(normalised, _unstaged(stages, e, True), True),
                                     f"comma: '{d.item.word}' -> '{d.item.options[0]}'", "proofix"))
    for r in comma_results:
        if r.status in ("rejected", "note"):
            review_items.append(ReviewItem(_input_line(stages, r.sentence.start),
                                           r.status, r.reason, "commas", "proofix"))
        elif r.status == "error" and r.reason != "no model configured":   # reported once, as a skipped capability
            review_items.append(ReviewItem(_input_line(stages, r.sentence.start),
                                           "note", r.reason, "commas", "proofix"))
    return Result(new_text, changes, review_items, skipped, applied, decisions + comma_decisions,
                  comma_results, review, typos_fixed, hygiene_notes, lt_missing)
