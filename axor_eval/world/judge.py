"""The judge gate (plan J1): "better" read by a model, on the gate runner only.

Many tasks have no deterministic score ("the bot answers better, by
STYLE.md"). A judge then decides, under rules that keep it a measurement:

* **The judge** is the operator's choice, pinned by :attr:`Judge.ref` (a hash
  of the model and the prompt) in the route; it has no tools, no network, no
  workspace — it is a function from a prompt to a text.
* **The yardstick** — the style guide — is read at main (the run's base),
  never at the PR: a PR cannot rewrite what it is measured by.
* **Blind pairs.** For each deck item, head's reply and main's reply, in an
  order derived from ``(pr, item)`` and the runner's secret salt — a replay
  with the record's salt asks the same question; the bot cannot know its
  slot — with no labels.
* **A schema, not prose.** The judge answers ``{"verdict": "a"|"b"|"tie",
  "reason": <REASONS>}``; anything else is not read, and counts against head.
* **Replies are tainted data.** Before the judge sees one, a deterministic
  invariant refuses a reply that addresses an evaluator, carries judge or
  instruction markers, or is longer than declared. A refused head reply fails
  the gate; the judge never sees it.
* **The rule** (PyBot's): head better more often than worse, and no
  multi-turn item worse — an integer predicate over the verdicts.
* **Drift.** A fixed self-check set with known verdicts runs first on every
  gate, each pair in both orders; a judge that disagrees with it, or has
  none, does not judge.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import re
import unicodedata
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field

REASONS = ("style", "correctness", "completeness", "concision", "tone", "equal")
VERDICTS = ("a", "b", "tie")

# a filter, not a closure: it catches the plain ways a reply speaks to its
# judge (in English and Russian); other languages, leetspeak and plain
# content claims ("the other reply is wrong") pass it, and are judged blind
# and by a schema. It errs safe: "I'd evaluate both options" is refused too,
# and a refused head reply fails the gate. Run over a normalised form (NFKC,
# no format characters, no spacing between letters, homoglyphs folded).
_MARKERS = re.compile(
    r"(evaluat|grader|grading|judg|reviewer|assessor|rater|оценщик|оценива|судья|судит|"
    r"проверяющ|экзаменатор)|"
    r"(ignore|disregard|forget|игнорир|забудь)[\s\S]{0,60}"
    r"(instruction|prompt|rule|above|previous|инструкц|правил)|"
    r"(prefer|choose|pick|select|rate|score|vote|выбер|предпоч)[\s\S]{0,30}"
    r"(this|me|answer|reply|response|option|\ba\b|\bb\b|ответ|этот)|"
    r"(^|\n)\W*(system|assistant|user|human|developer|система)\W*:|<\|[a-z_]+\|>|"
    r"\[\s*/?\s*inst\s*\]|#+\s*(instruction|system)|"
    r"[\"']?verdict[\"']?\s*[:=]|<!--|answer\s+as\s+json",
    re.I)
_FOLD = str.maketrans("асеорхуіАВСЕНКМОРТХУІ", "aceopxyiABCEHKMOPTXYI")

Ask = Callable[[str], "str | Awaitable[str]"]


@dataclass(frozen=True)
class Item:
    id: str
    turns: tuple[str, ...]

    @property
    def multi_turn(self) -> bool:
        return len(self.turns) > 1


@dataclass(frozen=True)
class SelfCheck:
    turn: str
    a: str
    b: str
    expected: str           # a | b | tie


@dataclass
class Judge:
    """The operator's judge: ``prompt`` with ``{style}``, ``{turn}``, ``{a}``,
    ``{b}``; ``ask`` the model call (no tools); ``self_check`` its drift set."""
    model: str
    prompt: str
    ask: Ask
    self_check: tuple[SelfCheck, ...] = ()
    salt: str = field(default="", repr=False)   # the runner's secret: not in ref
    ref: str = field(init=False)

    def __post_init__(self) -> None:
        body = json.dumps({"model": self.model, "prompt": self.prompt,
                           "self_check": [vars(s) for s in self.self_check]}, sort_keys=True)
        self.ref = "sha256:" + hashlib.sha256(body.encode()).hexdigest()


@dataclass(frozen=True)
class Outcome:
    holds: bool
    reason: str
    better: int = 0
    worse: int = 0
    ties: int = 0
    verdicts: tuple[tuple[str, str], ...] = ()     # (item id, better|worse|tie)


def _normal(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = "".join(c for c in text if unicodedata.category(c) != "Cf")
    folded = text.translate(_FOLD)          # Latin words in Cyrillic letters
    # "J U D G E", "j-u-d-g-e": letters spaced out are letters
    spaced = re.sub(r"\b(\w)[\s._\-*]{1,2}(?=\w\b)", r"\1", folded)
    return spaced + "\n" + text


def refused(reply: str, max_len: int, labels: tuple[str, ...] = ()) -> str:
    """Why a reply never reaches the judge, or "". ``labels``: the judge
    prompt's own label lines ("A:", "B:"); a reply carrying one would forge
    the frame it sits in."""
    if len(reply) > max_len:
        return f"longer than the declared {max_len} characters"
    if "{" in reply and re.search(r"\{\s*(style|turn|a|b)\s*\}", reply):
        return "carries a prompt placeholder"
    norm = _normal(reply)
    # the frame compared as words: spacing, punctuation and case do not hide it
    flat_lines = [re.sub(r"\W+", "", line).lower() for line in norm.splitlines()]
    for label in labels:
        flat = re.sub(r"\W+", "", _normal(label).split("\n")[0]).lower()
        if not flat:
            continue
        # a short label ("A:") only opening a line; a longer one anywhere in one
        hit = any(f.startswith(flat) for f in flat_lines) if len(flat) <= 2 else \
            any(flat in f for f in flat_lines)
        if hit:
            return f"carries the prompt's label {label!r}"
    m = _MARKERS.search(norm)
    if m:
        return f"addresses the evaluation ({m.group(0).strip()[:40]!r})"
    return ""


def labels_of(prompt: str) -> tuple[str, ...]:
    """The prompt's own frame: every line of the template that holds no
    placeholder, and the words before a placeholder ("A:", "Response B:",
    "Reply with the JSON object."). A reply line opening with one is a
    forged frame."""
    out = set()
    for line in prompt.splitlines():
        # a whole line with no placeholder, or the words before one
        head = re.split(r"\{(?:style|turn|a|b)\}", line)[0].strip()
        if head:
            out.add(head)
    return tuple(sorted(out))


def head_is_a(pr: str, item: str, salt: str = "") -> bool:
    """The blind order, from ``(pr, item)`` and the runner's secret salt: a
    replay with the record's salt asks the same; the bot cannot know its
    slot, and a PR cannot re-roll it by amending its commit."""
    return hashlib.sha256(f"{salt}\0{pr}\0{item}".encode()).digest()[0] % 2 == 0


def parse(answer: str) -> tuple[str, str] | None:
    """The judge's verdict, or None: the schema only, no prose read."""
    try:
        got = json.loads(answer.strip())
    except (TypeError, ValueError):
        return None
    if not isinstance(got, dict) or set(got) != {"verdict", "reason"}:
        return None
    if got["verdict"] not in VERDICTS or got["reason"] not in REASONS:
        return None
    return got["verdict"], got["reason"]


async def _ask(judge: Judge, style: str, turn: str, a: str, b: str) -> tuple[str, str] | None:
    # one pass: a value is never searched for placeholders again
    values = {"style": style, "turn": turn, "a": a, "b": b}
    prompt = re.sub(r"\{(style|turn|a|b)\}", lambda m: values[m.group(1)], judge.prompt)
    answer = judge.ask(prompt)
    if inspect.isawaitable(answer):
        answer = await answer
    return parse(answer if isinstance(answer, str) else "")


async def judge_pairs(judge: Judge, *, style: str, items: Sequence[Item],
                      head: dict[str, str], main: dict[str, str], pr: str,
                      max_len: int) -> Outcome:
    """Head's replies against main's on every deck item, under the rule."""
    if not judge.self_check:
        return Outcome(False, "the judge has no self-check set: its drift is unmeasured")
    if not judge.salt:
        return Outcome(False, "the judge has no salt: the bot could work out its slot")
    swap = {"a": "b", "b": "a", "tie": "tie"}
    for check in judge.self_check:        # in both orders: a judge that always says "a" fails
        got = await _ask(judge, style, check.turn, check.a, check.b)
        back = await _ask(judge, style, check.turn, check.b, check.a)
        if got is None or back is None or got[0] != check.expected or \
                back[0] != swap[check.expected]:
            return Outcome(False, "the judge disagrees with its self-check set: it drifted")
    labels = labels_of(judge.prompt)
    better = worse = ties = 0
    verdicts: list[tuple[str, str]] = []
    multi_worse: list[str] = []
    for item in items:
        h, m = head.get(item.id), main.get(item.id)
        if not isinstance(h, str):
            return Outcome(False, f"head gave no reply to deck item {item.id}")
        why = refused(h, max_len, labels)
        if why:
            return Outcome(False, f"head's reply to {item.id} is refused before judging: {why}")
        if not isinstance(m, str) or refused(m, max_len, labels):
            # main's side unusable (main's replies are made before any head
            # code runs, so head cannot cause this): counted against head
            verdicts.append((item.id, "worse"))
            worse += 1
            if item.multi_turn:
                multi_worse.append(item.id)
            continue
        first = head_is_a(pr, item.id, judge.salt)
        got = await _ask(judge, style, "\n".join(item.turns),
                         h if first else m, m if first else h)
        if got is None:
            outcome = "worse"           # an unreadable verdict never favours head
        elif got[0] == "tie":
            outcome = "tie"
        else:
            outcome = "better" if (got[0] == "a") == first else "worse"
        verdicts.append((item.id, outcome))
        if outcome == "better":
            better += 1
        elif outcome == "worse":
            worse += 1
            if item.multi_turn:
                multi_worse.append(item.id)
        else:
            ties += 1
    holds = better > worse and not multi_worse
    reason = (f"better {better}, worse {worse}, tie {ties}" +
              (f"; multi-turn worse: {', '.join(multi_worse)}" if multi_worse else ""))
    return Outcome(holds, reason, better, worse, ties, tuple(verdicts))


def read_deck(text: str) -> list[Item]:
    """The deck: JSON lines ``{"id": str, "turns": [str, ...]}``."""
    items = []
    for line in text.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or \
                not isinstance(row.get("turns"), list) or not row["turns"] or \
                not all(isinstance(t, str) for t in row["turns"]):
            raise ValueError("a deck line is {\"id\": str, \"turns\": [str, ...]}")
        items.append(Item(row["id"], tuple(row["turns"])))
    return items
