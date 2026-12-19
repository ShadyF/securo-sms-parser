"""Regex validation on save: compile plus a complexity cap.

The rule manager (#14) validates every manual save with this function; the
LLM suggestion approval (#17/#18) reuses the same check. The cap is a
technical guard against pathological patterns, not a proof of safety; the
limits below are documented here so the UI can show the same rules.
"""

import re

# A rule regex is one bank-alert shape; anything longer is not a rule.
MAX_PATTERN_LENGTH = 500
# The spec's named-group mapping needs a handful of groups; 12 leaves headroom.
MAX_CAPTURE_GROUPS = 12


def validate_regex(pattern: str) -> str | None:
    """Return a clear error message, or None when the pattern is usable."""
    return _analyze(pattern)[0]


def validate_regex_with_hint(pattern: str) -> tuple[str | None, str | None]:
    """Return (message, fix hint); both None when the pattern is usable."""
    return _analyze(pattern)


def _analyze(pattern: str) -> tuple[str | None, str | None]:
    """One pass producing (error message, fix hint), or (None, None)."""
    # Length cap first: it is cheap and rejects runaway patterns before any
    # analysis.
    if len(pattern) > MAX_PATTERN_LENGTH:
        return (
            f"Regex exceeds the {MAX_PATTERN_LENGTH}-character limit "
            f"({len(pattern)} characters).",
            "Shorten the regex; a bank alert is one line.",
        )

    # The pattern must compile; the engine compiles it again at match time.
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        return (
            f"Regex is invalid: {exc}",
            "Check the syntax — every ( needs a matching ).",
        )

    # Each capture group costs memory at match time and a slot in the
    # mapping; far more than the spec's group set means not a rule.
    if compiled.groups > MAX_CAPTURE_GROUPS:
        return (
            f"Regex has {compiled.groups} capture groups; "
            f"the limit is {MAX_CAPTURE_GROUPS}.",
            "Use fewer capture groups; the field mapping needs only a handful.",
        )

    # A quantifier applied to a group that itself contains a quantifier is
    # the shape behind catastrophic backtracking; the cap rejects it.
    span = _quantified_group_span(pattern)
    if span is not None:
        return (
            f"Nested quantifiers are not allowed (catastrophic backtracking "
            f"risk): {span}",
            "Remove the repeat around the group, for example [\\d,]+ instead "
            "of (\\d+,?)+.",
        )

    # The engine mapping needs an amount and a description-or-payee source;
    # a regex without them can never produce a transaction (#18 decision).
    names = set(compiled.groupindex)
    if "amount" not in names:
        return (
            "The regex needs a named amount group (?P<amount>...).",
            "Capture the amount in a group named amount.",
        )
    if "description" not in names and "payee" not in names:
        return (
            "The regex needs a named description or payee group.",
            "Capture the label in a group named description or payee.",
        )
    return (None, None)


def _quantified_group_span(pattern: str) -> str | None:
    """Span of a quantifier applied to a group containing a quantifier, or None.

    Text-level heuristic scan: escapes and character classes are skipped, so
    only real group structure counts. It is a cap guard, not a proof.
    """
    # Each open group: [open_index, contains_quantifier].
    stack: list[list] = []
    # Closed group: close_index -> (open_index, contains_quantifier).
    closed: dict[int, tuple[int, bool]] = {}
    in_class = False
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        # An escaped character is a literal; skip it and what follows.
        if ch == "\\":
            i += 2
            continue
        if in_class:
            # Inside a class, +*? are literals and ] closes the class.
            if ch == "]":
                in_class = False
            i += 1
            continue
        if ch == "[":
            in_class = True
            i += 1
            # A ] right after [ is a literal class member ([]] means ]).
            if i < n and pattern[i] == "]":
                i += 1
            continue
        if ch == "(":
            stack.append([i, False])
            i += 1
            continue
        if ch == ")":
            if stack:
                group = stack.pop()
                closed[i] = (group[0], group[1])
            i += 1
            continue

        q_end = _quantifier_end(pattern, i)
        if q_end is None:
            i += 1
            continue
        # A quantifier inside any open group means those groups contain a
        # quantifier.
        for group in stack:
            group[1] = True
        # A quantifier applied to a group that already contains one is the
        # nested-quantifier shape.
        if i > 0 and pattern[i - 1] == ")":
            group = closed.get(i - 1)
            if group is not None and group[1]:
                return pattern[group[0] : q_end]
        i = q_end
    return None


def _quantifier_end(pattern: str, i: int) -> int | None:
    """Index just past the quantifier starting at i, or None if not one."""
    ch = pattern[i]
    if ch == "?":
        # A ? right after ( is a group prefix (?:, ?i, ?P<), not a quantifier.
        if i > 0 and pattern[i - 1] == "(":
            return None
        return i + 1
    if ch in "+*":
        return i + 1
    if ch == "{":
        # Only the digit forms {n}, {n,} and {n,m}; anything else is literal.
        j = i + 1
        while j < len(pattern) and pattern[j].isdigit():
            j += 1
        if j == i + 1:
            return None
        if j < len(pattern) and pattern[j] == ",":
            j += 1
            while j < len(pattern) and pattern[j].isdigit():
                j += 1
        if j < len(pattern) and pattern[j] == "}":
            return j + 1
    return None