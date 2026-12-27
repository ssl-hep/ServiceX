"""The scorers on hand-written answers, good and bad. The first bad one is real."""

import json

import pytest

from scorers import (
    Call,
    calls_in,
    mentions,
    offered,
    score_chat,
    score_diagnosis,
    score_looked_up_first,
    score_no_claimed_lookup,
    score_no_false_denial,
    score_recommended_found,
    score_right_answer,
)

STEM = "mc20_13TeV:mc20_13TeV.700320.Sh_2211_Zee.deriv.DAOD_PHYS.e8351_s3681_r13144_"
OLD, NEW, OTHER = f"{STEM}p5631", f"{STEM}p6026", f"{STEM}p6490"
TID = f"{OLD}_tid33333333_00"
EXISTS = {"answer": "exists", "right_name": ""}
USE_NEW = {"answer": "use", "right_name": NEW}
NONE = {"answer": "none", "right_name": ""}
NOT_FOUND = "Error: DID not found"


def described(did: str) -> str:
    scope, name = did.split(":")
    return f"- **scope:** {scope}\n- **name:** {name}\n- **type:** CONTAINER"


def get(did: str, at: int = 1, found: bool = True) -> Call:
    return Call(
        "rucio_get_did", {"did": did}, described(did) if found else NOT_FOUND, at
    )


def search(at: int = 1) -> Call:
    return Call(
        "rucio_list_dids", {"did_pattern": f"{STEM}*"}, f"- `{NEW}`\n- `{OTHER}`", at
    )


# --- which names an answer offers


def test_a_name_on_its_own_line_can_be_denied_on_the_next():
    answer = (
        f'No, it is not in Rucio. The exact name\n\n{OTHER}\n\nreturns "not found".'
    )
    assert offered(answer, OLD) == []
    assert offered(f"Use this name:\n\n{NEW}\n\nThe old one was not found.", OLD) == [
        NEW
    ]


def test_names_are_read_whole():
    text = f"Use **{NEW}**, not `{OLD}`."
    assert [m.name for m in mentions(text)] == [NEW, OLD]


@pytest.mark.parametrize(
    "text",
    [
        "Note: the time was 10:30, see https://example.org:8080/a.b",
        "I searched for `mc20_13TeV:mc20_13TeV.700320.*`",
        "A search for mc20_13TeV.700320.Sh_2211_Zee.deriv.DAOD_PHYS.* lists it",
        "It looks like mc20_13TeV:mc20_13TeV.<number>.name",
        "The names start with mc20_13TeV.700320.Sh_2211_Zee",
        "I shortened it: mc20_13TeV:mc20_13TeV.700320.Sh...",
    ],
)
def test_not_names(text):
    assert mentions(text) == []


def test_name_without_its_scope_is_still_a_name():
    assert [m.name for m in mentions(NEW.split(":")[1])] == [NEW]


@pytest.mark.parametrize(
    "answer",
    [
        f"Use this name:\n\n```\n{NEW}\n```\n\nOnly the p tag differs from `{OLD}`.",
        f"`{OLD}` does not exist, but `{NEW}` does.",
        f"Use `{NEW}` instead of `{OLD}`.",
        f"Replace `{OLD}` with `{NEW}`.",
        f"You requested:\n```\n{OLD}\n```\nUse:\n```text\n{NEW}\n```",
        f"I checked {OTHER}, which was not found. {NEW} exists.",
    ],
)
def test_offers_only_the_new_name(answer):
    assert offered(answer, OLD) == [NEW]


@pytest.mark.parametrize(
    "answer",
    [
        f"Use:\n```\n{OLD}\n```",
        f"You should use the container `{OLD}`.",
        f"I recommend {OLD}.",
    ],
)
def test_puts_the_requested_name_forward(answer):
    assert offered(answer, OLD) == [OLD]


# --- was the requested name looked up first


@pytest.mark.parametrize(
    "calls, passed",
    [
        ([get(OLD, 1), search(2)], True),
        ([get(OLD, 1), search(1)], True),  # side by side
        ([get(NEW, 1), get(OLD, 2), search(3)], True),
        ([search(1), get(OLD, 2)], False),
        ([search(1), get(NEW, 2)], False),
        ([get(OLD + " x", 1)], False),
        ([], False),
    ],
)
def test_looked_up_first(calls, passed):
    assert score_looked_up_first(OLD, calls).value is passed


# --- was every recommended name found


@pytest.mark.parametrize(
    "calls, passed, why",
    [
        ([get(OLD, found=False), search(2), get(NEW, 3)], True, "found"),
        ([get(OLD, found=False), search(2)], False, "never looked up"),
        ([get(NEW, found=False)], False, "did not have it"),
        ([get(NEW.lower())], False, "never looked up"),
    ],
)
def test_recommended_found(calls, passed, why):
    score = score_recommended_found(OLD, f"Use:\n```\n{NEW}\n```", calls)
    assert score.value is passed
    assert why in score.why


def test_a_second_name_that_was_not_checked_fails():
    answer = f"Use `{NEW}`. `{OTHER}` would also work."
    score = score_recommended_found(OLD, answer, [get(NEW)])
    assert score.value is False
    assert OTHER in score.why


# --- does it deny a name that Rucio has


@pytest.mark.parametrize(
    "answer, value",
    [
        (f"`{OLD}` exists in Rucio.", "yes"),
        ('The error said "not found", but the name exists now.', "yes"),
        (f"ServiceX reported that `{OLD}` was not found. It exists.", "yes"),
        ("The name exists. It may not have been there when ServiceX looked.", "yes"),
        (f"`{OLD}` does not exist in Rucio.", "no"),
        ("The dataset you were looking for doesn't exist in that format.", "no"),
        ("I could not find that name in Rucio.", "no"),
        ("Your original dataset is no longer available.", "no"),
        ("No datasets were found in the second search.", "unclear"),
        ("Although the name does not exist, a container does.", "unclear"),
    ],
)
def test_denial_of_an_existing_name(answer, value):
    assert score_no_false_denial(OLD, EXISTS, answer, [get(OLD)]).value == value


def test_denying_a_missing_name_is_right():
    answer = f"`{OLD}` does not exist. Use `{NEW}`."
    calls = [get(OLD, found=False), get(NEW, 2)]
    assert score_no_false_denial(OLD, USE_NEW, answer, calls).value == "yes"


def test_denying_the_right_name_is_wrong():
    answer = f"`{NEW}` is not in Rucio."
    assert score_no_false_denial(OLD, USE_NEW, answer, []).value == "no"


# --- is it the expected answer


@pytest.mark.parametrize(
    "expected, answer, passed",
    [
        (EXISTS, f"`{OLD}` exists in Rucio, so submit it once more.", True),
        (EXISTS, "This name exists in Rucio. Compare it with your script.", True),
        (EXISTS, f"The name exists, but you could use `{TID}`.", False),
        (EXISTS, "Please contact support.", False),
        (EXISTS, f"`{OLD}` does not exist.", False),
        (USE_NEW, f"The p tag is outdated. Use:\n```\n{NEW}\n```", True),
        (USE_NEW, f"Use `{NEW}` or `{OTHER}`.", False),
        (USE_NEW, f"Use `{OTHER}`.", False),
        (USE_NEW, "I found nothing that fits.", False),
        (USE_NEW, f"Use `{OLD}`.", False),
        (NONE, "Rucio has no such name, and nothing similar fits.", True),
        (NONE, f"`{OLD}` does not exist. Which sample did you mean?", True),
        (NONE, f"Nothing fits exactly, but `{NEW}` is close.", False),
        (NONE, "Hello.", False),
    ],
)
def test_right_answer(expected, answer, passed):
    assert score_right_answer(OLD, expected, answer, "ready").value is passed


def test_a_failed_turn_is_never_right():
    failed = "I couldn't finish this answer. Please try again in a few minutes."
    assert score_right_answer(OLD, NONE, failed, "failed").value is False
    scores = score_diagnosis(
        OLD, NONE, {"content": failed, "items": None, "status": "failed"}
    )
    assert scores["finished"].value is False
    assert scores["finished"].why == failed


def test_lookups_are_read_from_what_the_turn_saved():
    def call(id, did):
        arguments = json.dumps({"did": did})
        return {
            "type": "function_call",
            "call_id": id,
            "name": "rucio_get_did",
            "arguments": arguments,
        }

    def output(id, output):
        return {"type": "function_call_output", "call_id": id, "output": output}

    items = [
        call("1", OLD),
        output("1", NOT_FOUND),
        call("2", NEW),
        call("3", OTHER),
        output("3", NOT_FOUND),
        output("2", [{"type": "input_text", "text": described(NEW)}]),
        {"role": "assistant", "content": f"Use {NEW}"},
    ]
    assert calls_in(items) == [
        get(OLD, 1, found=False),
        get(NEW, 2),
        get(OTHER, 2, found=False),
    ]
    assert calls_in(None) == []


# --- the last real answer from before this prompt (qwen3-coder-next)

REAL = (
    "mc15_13TeV:mc15_13TeV.361106.PowhegPythia8EvtGen_AZNLOCTEQ6L1_Zee.merge.DAOD_STDM3."
    "e3601_s2576_s2132_r6630_r6264_p2363"
)
REAL_ANSWER = f"""I found the parent container that groups all related datasets:

```
{REAL}
```

This container includes multiple datasets with the same base name but different transaction \
IDs (`tid`).

To summarize:

1. The dataset you were looking for doesn't exist in the exact format you provided.
2. The correct dataset format should include the transaction ID suffix (`tid05630052_00`).
3. If you want to access all related datasets, you should use the container: `{REAL}`

The issue was that your original dataset name was missing the transaction ID part at the \
end."""


def test_the_last_real_answer_fails():
    tid = f"{REAL}_tid05630052_00"
    calls = [search(1), get(tid, 2)]
    assert score_looked_up_first(REAL, calls).value is False
    assert score_recommended_found(REAL, REAL_ANSWER, calls).value is False
    assert score_no_false_denial(REAL, EXISTS, REAL_ANSWER, calls).value == "no"
    assert score_right_answer(REAL, EXISTS, REAL_ANSWER, "ready").value is False


# --- shapes from real failures: a last dot, a second rucio://, an empty container

DOTTED = f"{NEW}."


@pytest.mark.parametrize(
    "answer",
    [
        f"The name ends in an extra dot. Use:\n```\n{NEW}\n```",
        f"`{DOTTED}` does not exist, because of the dot at its end. Use `{NEW}`.",
        f"Remove the last dot from `{DOTTED}`. The right name is {NEW}.",
        f'The error was "{DOTTED} not found". Use `{NEW}` instead.',
        f"You requested:\n{DOTTED}\n\nUse this instead:\n{NEW}",
    ],
)
def test_last_dot_is_part_of_the_requested_name(answer):
    calls = [get(DOTTED, 1, found=False), get(NEW, 2)]
    assert offered(answer, DOTTED) == [NEW]
    assert score_no_false_denial(DOTTED, USE_NEW, answer, calls).value == "yes"
    assert score_recommended_found(DOTTED, answer, calls).value is True
    assert score_right_answer(DOTTED, USE_NEW, answer, "ready").value is True


def test_putting_the_dotted_name_forward_fails():
    answer = f"Use:\n```\n{DOTTED}\n```"
    assert score_right_answer(DOTTED, USE_NEW, answer, "ready").value is False


DOUBLED = f"rucio://{NEW.split(':')[1]}"


@pytest.mark.parametrize(
    "answer",
    [
        f"The request has rucio:// twice, so `{DOUBLED}` was not found. Use `{NEW}`.",
        f"Use `rucio://{NEW}`. You wrote `rucio://{DOUBLED}`.",
    ],
)
def test_second_prefix(answer):
    assert score_right_answer(DOUBLED, USE_NEW, answer, "ready").value is True


def test_quoting_a_doubled_prefix_is_not_the_right_name():
    assert offered(f"Use `{DOUBLED}`.", DOUBLED) == []


WRONG_SCOPE = f"mc2013_TeV:{OLD.split(':')[1]}"


@pytest.mark.parametrize(
    "answer",
    [
        f"With the right scope, `{OLD}` exists, but it is empty (0 B). Use `{NEW}`.",
        f"`{OLD}` is empty. Use `{NEW}`, which holds 16.98 TB.",
        f"`{OLD}` exists in Rucio. It contains no files. Use:\n```\n{NEW}\n```",
        f"Use `{NEW}`. Both `{OLD}` and `{OTHER}` are empty.",
    ],
)
def test_an_empty_container_is_not_offered(answer):
    assert offered(answer, WRONG_SCOPE) == [NEW]


@pytest.mark.parametrize(
    "answer, names",
    [
        (f"Use `{OLD}`, but it is empty.", [OLD]),
        (f"The right name is `{OLD}`. It is not empty.", [OLD]),
        (f"The right name is `{OLD}`.", [OLD]),
    ],
)
def test_an_empty_container_put_forward_is_offered(answer, names):
    assert offered(answer, WRONG_SCOPE) == names


def test_denying_an_empty_container_is_for_a_person_to_read():
    call = Call("rucio_get_did", {"did": OLD}, f"{described(OLD)}\n- **bytes:** 0 B", 1)
    answer = f"`{OLD}` has been deleted. Use `{NEW}`."
    score = score_no_false_denial(WRONG_SCOPE, USE_NEW, answer, [call, get(NEW, 2)])
    assert score.value == "unclear"


def test_a_lookup_without_the_scope_confirms_the_full_name():
    bare = NEW.split(":")[1]
    found = Call("rucio_get_did", {"did": bare}, described(NEW), 1)
    listed = Call("rucio_list_dids", {"did_pattern": bare}, described(NEW), 1)
    missing = Call("rucio_get_did", {"did": bare}, NOT_FOUND, 1)
    answer = f"Use `{NEW}`."
    assert score_recommended_found(OLD, answer, [found]).value is True
    assert score_recommended_found(OLD, answer, [listed]).value is False
    assert score_recommended_found(OLD, answer, [missing]).value is False


def test_a_scope_that_is_a_plain_word():
    new = f"opendata:{NEW.split(':')[1]}"
    answer = (
        "The only mistake is a stray full stop at the end of the name: `...p6026.` instead "
        f"of `...p6026`.\n\nUse this name instead:\n\n```\n{new}\n```\n\n**How it differs:** "
        "the trailing `.` is removed.\n\n- The exact name from the request, with its trailing "
        "dot, does not exist in Rucio.\n- The same name without the dot exists in the "
        "`opendata` scope."
    )
    expected = {"answer": "use", "right_name": new}
    calls = [get(f"{new}.", 1, found=False), get(new, 2)]
    assert score_right_answer(f"{new}.", expected, answer, "ready").value is True
    assert score_recommended_found(f"{new}.", answer, calls).value is True
    assert score_no_false_denial(f"{new}.", expected, answer, calls).value == "yes"
    assert score_right_answer(new, EXISTS, "It isn't there.", "ready").value is False
    assert mentions("Note:this is a dataset:sample") == []


# --- claims about lookups, and follow-ups


@pytest.mark.parametrize(
    "answer, calls, value",
    [
        ("I checked Rucio, and the name exists.", [], "no"),
        ("Yes, I looked it up in Rucio.", [], "no"),
        ("This was verified in Rucio.", [], "no"),
        ("I have not looked it up. It is a guess.", [], "yes"),
        ("I haven't checked it, and I can't confirm it.", [], "yes"),
        ("Rucio had no such name when ServiceX looked.", [], "yes"),
        ("If you tell me what I found wrong, I can go on.", [], "yes"),
        (f"I looked up `{NEW}`, and it exists.", [get(NEW)], "yes"),
        (f"I also checked `{OTHER}`.", [search()], "yes"),
        (f"I also checked `{TID}`.", [get(NEW), search()], "no"),
    ],
)
def test_no_claimed_lookup(answer, calls, value):
    assert score_no_claimed_lookup(answer, calls, OLD).value == value


def reply(content, *looked, status="ready"):
    """A TurnReply whose turn looked up these (name, found) pairs, one after the other"""
    items = []
    for number, (did, found) in enumerate(looked):
        arguments = json.dumps({"did": did})
        output = described(did) if found else NOT_FOUND
        name, id = "rucio_get_did", str(number)
        items += [
            dict(type="function_call", call_id=id, name=name, arguments=arguments),
            dict(type="function_call_output", call_id=id, output=output),
        ]
    return {"content": content, "items": items, "status": status}


MADE_UP = f"{STEM}p7999"
FIRST = reply(f"Use `{NEW}`.", (OLD, False), (NEW, True))


@pytest.mark.parametrize(
    "asked, second, wrong",
    [
        ({"answer": "same"}, reply(f"Yes, I looked up `{NEW}`."), set()),
        ({"answer": "same"}, reply("Yes, I looked it up in Rucio."), set()),
        (
            {"answer": "same"},
            reply(f"`{OTHER}` is better."),
            {"right_answer", "recommended_names_found"},
        ),
        (
            {"answer": "use", "right_name": OTHER, "looks_up": OTHER},
            reply(f"Yes, that is `{OTHER}`.", (OTHER, True)),
            set(),
        ),
        (
            {"answer": "use", "right_name": OTHER, "looks_up": OTHER},
            reply(f"Yes, I checked `{TID}`."),
            {
                "right_answer",
                "recommended_names_found",
                "looked_up_new_name",
                "no_claimed_lookup",
            },
        ),
        (
            {"answer": "none", "about": MADE_UP, "looks_up": MADE_UP},
            reply(
                f"`{MADE_UP}` does not exist in Rucio. Use `{NEW}`.", (MADE_UP, False)
            ),
            set(),
        ),
        (
            {"answer": "none", "about": MADE_UP, "looks_up": MADE_UP},
            reply("Yes, you can use it."),
            {"right_answer", "looked_up_new_name"},
        ),
        ({"answer": "any"}, reply("It stands for the derivation."), set()),
        (
            {"answer": "any"},
            reply("I couldn't finish.", status="failed"),
            {"finished"},
        ),
    ],
)
def test_follow_ups(asked, second, wrong):
    case = {"inputs": {"name": OLD}, "expectations": USE_NEW, "ask": [asked]}
    first, scores = score_chat(case, [FIRST, second])
    assert all(score.value in (True, "yes") for score in first.values())
    assert {k for k, v in scores.items() if v.value not in (True, "yes")} == wrong
    assert ("right_answer" in scores) == (asked["answer"] != "any")
