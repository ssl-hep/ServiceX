"""What the page says under an answer about the names in it"""

import pytest

from servicex_app.diagnosis import lookup_note, names_in

SCOPED = "mc23_13p6TeV:mc23_13p6TeV.601237.PhPy8EG_A14.deriv.DAOD_PHYSLITE.e8514_p7266"
BARE = SCOPED.split(":")[1]
OTHER = SCOPED.replace("p7266", "p7999")
EVERY = "The assistant looked up every name in this answer."
SEE = "open the list to see what came back."
NOTHING = "Nothing was looked up for this answer."
CHECK = "Check any name it suggests before you use it."


def lookup(input, ok=True, **more):
    return {"name": "rucio_get_did", "input": input, "ok": ok, **more}


def down(error):
    return {
        "name": "af",
        "input": "",
        "ok": False,
        "unavailable": True,
        "error": error,
    }


@pytest.mark.parametrize(
    "text, names",
    [
        (f"Use this:\n\n{SCOPED}\n\nIt holds data.", [SCOPED]),
        (f"{SCOPED}. And ({BARE}), `{SCOPED}`", [SCOPED, BARE]),
        ("user.jane:sample is there", ["user.jane:sample"]),
        # What Rucio is asked for if the prefix is there twice
        (f"rucio://{BARE}", [BARE]),
        # ServiceX's options are no part of the name
        (f"Submit {SCOPED}?files=10 again", [SCOPED]),
        ("Write it as scope:name. Note: see https://rucio.cern.ch/a.b.c.d_1", []),
        ("Search for mc23_13p6TeV:mc23_13p6TeV.601237.* first", []),
        ("Files through _000017.pool.root.1", []),
        ("The tag e8514_p7266 at 10:30, e.g. DAOD_PHYS", []),
    ],
)
def test_names_in(text, names):
    assert names_in(text) == names


@pytest.mark.parametrize(
    "content, tools, earlier, says",
    [
        # As before there were lookups
        ("Try a:b_1.", [], [], f"{NOTHING} {CHECK}"),
        (
            f"Use {SCOPED}",
            [lookup(SCOPED)],
            [],
            f"{EVERY} ServiceX doesn't check what it says about them: {SEE}",
        ),
        (
            f"Use {OTHER}, not {SCOPED}",
            [lookup(SCOPED)],
            [],
            f"Not looked up by that exact name: {OTHER}. Check it before you use it.",
        ),
        (
            "No such name.",
            [lookup("a:b")],
            [],
            "ServiceX doesn't check what the assistant says about its lookups: " + SEE,
        ),
        (
            f"As I said, {SCOPED}",
            [],
            [lookup(SCOPED)],
            f"{NOTHING} Every name in it was looked up earlier in this chat.",
        ),
        (
            f"Or {OTHER}",
            [],
            [lookup(SCOPED)],
            f"{NOTHING} Not looked up by that exact name: {OTHER}. "
            "Check it before you use it.",
        ),
        ("It is a derivation.", [], [lookup(SCOPED)], NOTHING),
        (
            "A guess.",
            [down("GatewayBusy")],
            [],
            "The lookup service is busy, so nothing was looked up for this answer. "
            + CHECK,
        ),
        (
            "A guess.",
            [down("GatewayDenied")],
            [],
            "The lookup service refused this ServiceX, so nothing was looked up for this "
            "answer. " + CHECK,
        ),
        (
            "A guess.",
            [down("GatewayUnavailable")],
            [down("GatewayUnavailable")],
            "The lookup service couldn't be used, so nothing was looked up for this "
            "answer. " + CHECK,
        ),
        (
            f"Use {SCOPED}",
            [lookup(SCOPED), down("GatewayDenied")],
            [],
            "The lookup service stopped answering before the end. "
            f"{EVERY} ServiceX doesn't check what it says about them: {SEE}",
        ),
    ],
)
def test_the_note(content, tools, earlier, says):
    assert lookup_note(content, tools, earlier) == says


@pytest.mark.parametrize(
    "name, tool, counts",
    [
        (SCOPED, lookup(SCOPED), True),
        (BARE, lookup(SCOPED), True),
        # Its scope wasn't in the lookup.
        (SCOPED, lookup(BARE), False),
        (SCOPED, lookup(f"scope: mc23_13p6TeV, pattern: {BARE}"), True),
        (SCOPED, lookup(SCOPED.replace("p7266", "p*")), False),
        (SCOPED, lookup(f"{SCOPED}_tid01_00"), False),
        (f"{SCOPED}?files=10", lookup(SCOPED), True),
        # Rucio was asked for a name with "?files=10" in it.
        (SCOPED, lookup(f"{SCOPED}?files=10"), False),
        (SCOPED, lookup(f"scope: mc23_13p6TeV, name: {BARE}?files=10"), False),
        # "Not found" is an answer. No answer is none.
        (SCOPED, {**lookup(SCOPED), "ok": False, "result": "not found"}, True),
        (SCOPED, lookup(SCOPED, ok=False, error="GatewayTimeout"), False),
    ],
)
def test_what_counts_as_looked_up(name, tool, counts):
    note = lookup_note(f"Use {name}", [tool], [])
    assert ("every name" in note) is counts
    assert ("Not looked up by that exact name" in note) is not counts
