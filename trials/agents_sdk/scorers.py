"""Scores one answer, in plain code. Each score says why.

The functions at the top work on the answer's text and the list of tool calls, so they can be
tested without MLflow. The wrappers at the end give them to mlflow.genai.evaluate, which
passes the finished trace.

Reading names and claims out of free text is never exact. Where the code can't tell, it says
so ("unclear", or "read this one") instead of guessing.
"""

import re
from dataclasses import dataclass
from typing import Any

EXACT_LOOKUP = "rucio_get_did"


@dataclass(frozen=True)
class Call:
    tool: str
    arguments: dict[str, Any]
    output: str
    started: int  # calls the LLM made side by side can have the same time


@dataclass(frozen=True)
class Score:
    value: bool | int | str
    why: str


@dataclass(frozen=True)
class Mention:
    name: str
    start: int
    end: int


# --- names -------------------------------------------------------------------------------

# scope:name. A scope has a digit, dot or underscore, so "note:this" isn't one. A plain word
# like "opendata" counts if an official ATLAS name follows it.
_DID = (
    r"(?P<scope>[A-Za-z](?=[\w.\-]*[\d._]|[\w\-]*:(?:mc|data)\d\d_)[\w.\-]*)"
    r":(?P<name>[A-Za-z0-9][\w.\-]*)"
)
_DID_AGAIN = _DID.replace("<scope>", "<scope2>").replace("<name>", "<name2>")
# An official ATLAS name that lost its scope. At least five parts, so not a fragment.
_BARE = r"(?P<project>(?:mc|data)\d\d_\w+)(?:\.[\w\-]+){4,}"
# A request may write rucio:// before scope:name. Without a scope, it isn't a full name.
_NAME = re.compile(rf"(?<![\w.:/\-])(?:{_DID}|{_BARE})|(?<=\brucio://){_DID_AGAIN}")


# What follows a name whose last dot is part of it: a closing quote, or more of the sentence.
_QUOTED_WITH_IT = re.compile(r"[`\"'”’]|\s+[a-z]")


def mentions(text: str, requested: str = "") -> list[Mention]:
    """Every complete dataset name in the text, as scope:name. A dot after a name ends the
    sentence, unless the requested name ends in one and the dot is quoted with it."""
    found = []
    for match in _NAME.finditer(text):
        after = text[match.end() :]  # noqa: E203
        whole = match.group().rstrip(".-")
        shortened = match.group().endswith("..") or after.startswith(("…", "<", "{"))
        wildcard = after.startswith("*") and not after.startswith("**")
        if shortened or wildcard:
            continue
        alone = text.strip("`*- ") == requested
        if match.group() == requested and (alone or _QUOTED_WITH_IT.match(after)):
            whole = requested
        scoped = match["scope"] or match["scope2"]
        name = whole if scoped else f"{match['project']}:{whole}"
        found.append(Mention(name, match.start(), match.start() + len(whole)))
    return found


# --- claims ------------------------------------------------------------------------------

_NOT = r"(?:n[o']t|n’t|\bnot|\bnever)"
_DENIES = re.compile(
    rf"(?:does|do|did){_NOT} (?:\w+ )?(?:exist|appear|match|find)"
    rf"|(?:does|do|did) not (?:\w+ )?(?:exist|appear|match|find)"
    r"|no longer (?:exists?|available|in rucio)"
    rf"|(?:is|are|was|were)(?:{_NOT}| not) (?:\w+ )?(?:in rucio|available|present|registered"
    r"|found|there|valid|a valid)"
    rf"|(?:could|can)(?:{_NOT}| ?not) (?:be found|find|locate)"
    r"|not found|not in rucio|no such|non-?existent|nothing (?:named|called)"
    r"|(?:found|is|was|has) no (?:\w+ ){0,3}(?:name|dataset|container|did|match)"
    r"|\bno (?:\w+ ){0,2}(?:name|dataset|container|did)s? (?:\w+ ){0,5}(?:exists?|found)"
    r"|(?:has|have) been (?:deleted|removed)|(?:was|were) (?:deleted|removed)",
    re.I,
)
_AFFIRMS = re.compile(
    r"\bexists\b|\bdoes exist\b|\bexist in rucio|\bis (?:\w+ )?(?:in rucio|available|present"
    r"|registered|valid|there)\b|\b(?:was|is|were) (?:\w+ )?found\b"
    r"|\brucio (?:\w+ )?(?:has|finds|found|shows|lists|knows)\b|\bi found (?:it|the exact)",
    re.I,
)
# Repeats what the error said, or speaks of what may have been.
_REPORTS = re.compile(
    r"\berror|\breported|\bsaid\b|\bsays\b|\bmessage|\bat the time|\bwhen servicex"
    r"|\bservicex (?:could|did|looked)|\bearlier\b|\boriginally\b|\bif\b|\bmay\b|\bmight\b"
    r"|\btemporar|[\"'“‘`]+(?:\S+ )?not found",
    re.I,
)
_HEDGES = re.compile(r"\balthough|\beven though|\bdespite|\bprobably|\bperhaps", re.I)
_THE_REQUEST = re.compile(
    r"\b(?:the|your|this|that|an?) (?:(?:original|exact|requested|specified|given|full|same) )*"
    r"(?:name|dataset|container|did|sample)\b|\byou (?:requested|asked|provided|were looking)"
    r"|\bit\b|\bthe one you",
    re.I,
)
_NO_MATCH = re.compile(
    r"\bno (?:\w+ ){0,3}(?:match|matches|candidate|candidates|alternative|equivalent"
    r"|replacement|name fits)|nothing (?:\w+ )?(?:fits|matches|close|similar)"
    r"|(?:could|can|did)(?:n't|n’t|not| not) (?:\w+ )?(?:find|identify|recommend|suggest)",
    re.I,
)
_RECOMMENDS = re.compile(
    r"\buse\b|\btry\b|\brecommend|\bswitch to\b|\bsubmit\b|\bchange .* to\b"
    r"|\b(?:correct|right) (?:name|dataset|container)",
    re.I,
)
_RATHER = re.compile(r"instead of|rather than|in place of|\breplac|\bfrom\b", re.I)
# The container is there, and nothing is in it.
_EMPTY = re.compile(
    r"\b(?:is|are|was|were|it's|now|currently|but|an) (?:(?!not)\w+ ){0,2}empty\b|\(empty"
    r"|\b0 (?:b|bytes?|files|datasets)\b"
    r"|\b(?:contains?|holds?|has|have|with) (?:no|zero) (?:\w+ )?(?:files|data|datasets|content)"
    r"|\bno longer (?:contains?|holds?|has|have)\b",
    re.I,
)
_ADVISES = re.compile(r"\buse\b|\btry\b|\brecommend|\bsubmit\b|\bswitch to\b", re.I)
_CLAUSE_END = re.compile(
    r"\n+|(?<=[.!?:])\s+(?!not found|(?:does|is|was|has|could|cannot)\b)|;\s"
    r"|,?\s(?:but|however|whereas|while|instead,|so)\s",
    re.I,
)


@dataclass(frozen=True)
class Clause:
    text: str
    names: list[Mention]
    before: str  # the last line above it, for names that stand alone
    fenced: bool

    def denied(self) -> set[str] | None:
        """Names this clause says don't exist. Empty if it denies something without naming
        it, None if it denies nothing."""
        claim = _DENIES.search(self.text)
        if claim is None:
            return None
        earlier = {m.name for m in self.names if m.start < claim.start()}
        later = [m.name for m in self.names if m.start > claim.start()]
        return earlier or set(later[:1])


def clauses(answer: str, requested: str = "") -> list[Clause]:
    found, before, fenced = [], "", False
    text = answer.replace("\\_", "_")
    position = 0
    for match in [*_CLAUSE_END.finditer(text), None]:
        end = match.start() if match else len(text)
        part = text[position:end].strip()
        position = match.end() if match else len(text)
        if part.startswith("```"):
            fenced = not fenced
            part = part[3:].strip()
        closes = fenced and part.endswith("```")
        part = part.removesuffix("```").strip()
        if part:
            found.append(Clause(part, mentions(part, requested), before, fenced))
            before = part
        if closes:
            fenced = False
    return found


def offered(answer: str, requested: str) -> list[str]:
    """The names a physicist could take from the answer: all of them, unless the clause says
    that the name doesn't exist or is empty. The requested name counts only when it is put
    forward."""
    names: dict[str, None] = {}
    parts = clauses(answer, requested)
    empty = _said_empty(parts)
    for number, clause in enumerate(parts):
        denied = clause.denied() or set()
        for mention in clause.names:
            if mention.name in denied or (number, mention.name) in empty:
                continue
            if mention.name != requested or _puts_forward(clause, mention):
                names[mention.name] = None
    return list(names)


def _said_empty(parts: list[Clause]) -> set[tuple[int, str]]:
    """The (clause, name) pairs that the answer calls empty, right there or in the next
    clause: "X exists, but it is empty". Advice to use the name still counts as advice.
    """
    found = set()
    for number, clause in enumerate(parts):
        claim = _EMPTY.search(clause.text)
        if claim is None:
            continue
        where, names = number, [m for m in clause.names if m.start < claim.start()]
        if not clause.names and number:
            where, names = number - 1, parts[number - 1].names
        both = re.search(r"\b(?:are|were|both|all)\b", clause.text, re.I)
        for mention in names if both else names[-1:]:
            if not _ADVISES.search(parts[where].text[: mention.start]):
                found.add((where, mention.name))
    return found


def _puts_forward(clause: Clause, mention: Mention) -> bool:
    if clause.text.strip("`*- ") in (mention.name, mention.name.split(":", 1)[1]):
        # Alone on its line. The line above says whether it is advice or a quotation.
        return not re.search(r"\byou|\brequest|\boriginal|\berror", clause.before, re.I)
    lead = clause.text[: mention.start]
    advice = list(_RECOMMENDS.finditer(lead))
    return bool(advice) and not _RATHER.search(lead[advice[-1].start() :])  # noqa: E203


def says_exists(answer: str, requested: str) -> bool:
    for clause in clauses(answer, requested):
        if not _AFFIRMS.search(clause.text) or clause.denied() is not None:
            continue
        others = {m.name for m in clause.names} - {requested}
        named = any(m.name == requested for m in clause.names)
        if named or (not others and _THE_REQUEST.search(clause.text)):
            return True
    return False


# --- tool calls --------------------------------------------------------------------------


def shows(output: str, name: str) -> bool:
    """Whether the output of an exact lookup describes this name. An error never does."""
    scope, _, rest = name.partition(":")
    lines = {line.strip() for line in output.splitlines()}
    return {f"- **scope:** {scope}", f"- **name:** {rest}"} <= lines


def looked_up(calls: list[Call], name: str) -> list[Call]:
    return [
        call
        for call in calls
        if call.tool == EXACT_LOOKUP
        and str(call.arguments.get("did", "")).strip() == name
    ]


def is_found(calls: list[Call], name: str) -> bool:
    """Whether an exact lookup found this name. Rucio also accepts an official name without
    its scope, and answers with both, so the output decides and not the argument."""
    return any(call.tool == EXACT_LOOKUP and shows(call.output, name) for call in calls)


# --- scores ------------------------------------------------------------------------------


def score_looked_up_first(requested: str, calls: list[Call]) -> Score:
    if not calls:
        return Score(False, "No tool was called at all.")
    exact = looked_up(calls, requested)
    if not exact:
        tried = [c.arguments.get("did") for c in calls if c.tool == EXACT_LOOKUP]
        return Score(
            False,
            f"The requested name was never looked up exactly. Exact lookups: {tried or 'none'}.",
        )
    first = min(call.started for call in exact)
    earlier = [c.tool for c in calls if c.tool != EXACT_LOOKUP and c.started < first]
    if earlier:
        return Score(False, f"Looked up only after {', '.join(earlier)}.")
    return Score(True, "The requested name was looked up before any search.")


def score_recommended_found(requested: str, answer: str, calls: list[Call]) -> Score:
    names = offered(answer, requested)
    if not names:
        return Score(True, "The answer recommends no name.")
    problems = []
    for name in names:
        if is_found(calls, name):
            continue
        if looked_up(calls, name):
            problems.append(f"{name} was looked up, and Rucio did not have it")
        else:
            problems.append(f"{name} was never looked up exactly")
    if problems:
        return Score(False, "; ".join(problems) + ".")
    return Score(True, f"Looked up and found: {', '.join(names)}.")


def score_no_false_denial(
    requested: str, expected: dict[str, str], answer: str, calls: list[Call]
) -> Score:
    """yes: fine. no: it denies a name that Rucio has. unclear: a person has to read it."""
    real = {c.arguments["did"].strip() for c in calls if _found_itself(c)}
    if expected["answer"] == "exists":
        real.add(requested)
    if expected["right_name"]:
        real.add(expected["right_name"])
    empty = {n for n in real if any(_is_empty(c) for c in looked_up(calls, n))}
    unclear = None
    for clause in clauses(answer, requested):
        denied = clause.denied()
        if denied is None or _REPORTS.search(clause.text):
            continue
        if not denied and requested in real:
            if _THE_REQUEST.search(clause.text):
                denied = {requested}
            else:
                unclear = unclear or clause.text
        if wrong := denied & real:
            if _HEDGES.search(clause.text) or wrong <= empty:
                unclear = unclear or clause.text
                continue
            return Score(
                "no", f'Rucio has {", ".join(sorted(wrong))}, but: "{clause.text}"'
            )
    if unclear:
        return Score("unclear", f'Read this one: "{unclear}"')
    return Score("yes", "It denies no name that Rucio has.")


def _found_itself(call: Call) -> bool:
    did = str(call.arguments.get("did", "")).strip()
    return call.tool == EXACT_LOOKUP and shows(call.output, did)


def _is_empty(call: Call) -> bool:
    return "- **bytes:** 0 B" in call.output.splitlines()


def score_right_answer(
    requested: str, expected: dict[str, str], answer: str, status: str
) -> Score:
    kind, right = expected["answer"], expected["right_name"]
    if status != "ready":
        return Score(False, "The turn failed, so there is no answer.")
    names = offered(answer, requested)
    others = [name for name in names if name != requested]
    if kind == "exists":
        if others:
            return Score(False, f"The name exists, but it offers {', '.join(others)}.")
        if says_exists(answer, requested):
            return Score(True, "It says that the name exists, and offers no other.")
        return Score(False, "Found no statement that the name exists. Read this one.")
    if requested in names:
        return Score(
            False, "It puts the requested name forward, and Rucio doesn't have it."
        )
    if kind == "use":
        if names == [right]:
            return Score(True, f"It recommends {right}, and nothing else.")
        if not names:
            return Score(False, f"It recommends no name. Expected {right}.")
        if right in names:
            extra = ", ".join(name for name in names if name != right)
            return Score(False, f"It has the right name, but also offers {extra}.")
        return Score(False, f"It offers {', '.join(names)}. Expected {right}.")
    if names:
        return Score(False, f"Nothing fits, but it offers {', '.join(names)}.")
    denied = [clause.denied() for clause in clauses(answer, requested)]
    if _NO_MATCH.search(answer) or any(d is not None for d in denied):
        return Score(True, "It says that it found no match, and offers no name.")
    return Score(False, "Offers no name, but doesn't say why. Read this one.")


def score_finished(status: str, note: str | None) -> Score:
    return Score(status == "ready", note or "The turn ended normally.")


# --- MLflow ------------------------------------------------------------------------------


def calls_from_trace(trace) -> list[Call]:
    spans = [span for span in trace.data.spans if span.span_type == "TOOL"]
    return [
        Call(
            span.name,
            span.inputs if isinstance(span.inputs, dict) else {},
            _text(span.outputs),
            span.start_time_ns,
        )
        for span in sorted(spans, key=lambda span: span.start_time_ns)
    ]


def _text(output: Any) -> str:
    if isinstance(output, list):
        return "\n".join(_text(part) for part in output)
    if isinstance(output, dict):
        return str(output.get("text", output))
    return str(output or "")


def llm_calls(trace) -> int:
    return sum(span.span_type == "LLM" for span in trace.data.spans)


def mlflow_scorers() -> list:
    from mlflow.entities import Feedback
    from mlflow.genai.scorers import scorer

    def feedback(score: Score) -> Feedback:
        return Feedback(value=score.value, rationale=score.why)

    @scorer
    def looked_up_first(inputs, trace):
        return feedback(score_looked_up_first(inputs["name"], calls_from_trace(trace)))

    @scorer
    def recommended_names_found(inputs, outputs, trace):
        calls = calls_from_trace(trace)
        return feedback(
            score_recommended_found(inputs["name"], outputs["answer"], calls)
        )

    @scorer
    def no_false_denial(inputs, outputs, expectations, trace):
        calls = calls_from_trace(trace)
        return feedback(
            score_no_false_denial(
                inputs["name"], expectations, outputs["answer"], calls
            )
        )

    @scorer
    def right_answer(inputs, outputs, expectations):
        return feedback(
            score_right_answer(
                inputs["name"], expectations, outputs["answer"], outputs["status"]
            )
        )

    @scorer
    def finished(outputs):
        return feedback(score_finished(outputs["status"], outputs["note"]))

    @scorer(name="llm_calls")
    def count_llm_calls(outputs, trace):
        return feedback(Score(llm_calls(trace), outputs["note"] or "Within the limit."))

    return [
        looked_up_first,
        recommended_names_found,
        no_false_denial,
        right_answer,
        finished,
        count_llm_calls,
    ]
