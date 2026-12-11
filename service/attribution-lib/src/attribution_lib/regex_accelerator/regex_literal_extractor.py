#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Extract literal substrings from Python regexes for use as pre-filters.

This module provides functions to:
1. Parse regexes and find all literal substrings that MUST appear
2. Score literals by length and uniqueness across a corpus
3. Select the best literal for pre-filtering with Aho-Corasick
"""

import re
import sre_constants
import sre_parse
from collections import Counter
from collections.abc import Iterator
from typing import Any, Optional, cast

LiteralScore = tuple[Optional[str], float]

# Shortest literal worth indexing; shorter ones hit too many lines to filter anything.
MIN_LITERAL_LENGTH = 4


def extract_literals_from_regex(pattern: str) -> list[str]:
    """
    Extract all literal substrings that MUST appear in a match.

    This parses the regex and finds sequences of literal characters,
    avoiding optional constructs, alternations, and character classes.

    Args:
        pattern: The regex pattern string

    Returns:
        list of literal strings found in the pattern
    """
    try:
        parsed = sre_parse.parse(pattern)
    except re.error:
        # If regex parsing fails, try to extract simple literals with a fallback
        return _fallback_literal_extraction(pattern)

    literals: list[str] = []
    _extract_from_parsed(parsed, literals)
    return literals


def _extract_from_parsed(parsed: Any, literals: list[str], current: str = "") -> list[str]:
    """
    Recursively extract literals from parsed regex structure.

    Args:
        parsed: Parsed regex from sre_parse
        literals: list to accumulate found literals
        current: Current literal string being built
    """
    for op, av in parsed:
        if op == sre_constants.LITERAL:
            # Add literal character
            char = chr(av)
            current += char

        elif op == sre_constants.NOT_LITERAL:
            # Not a literal - flush current and skip
            if current:
                literals.append(current)
                current = ""

        elif op in (sre_constants.SUBPATTERN, sre_constants.GROUPREF_EXISTS):
            # Recurse into subpattern
            if current:
                literals.append(current)
                current = ""
            if isinstance(av, tuple) and len(av) > 1:
                _extract_from_parsed(av[-1], literals, "")

        elif op == sre_constants.BRANCH:
            # Alternation (a|b) - we can't guarantee which branch
            # Flush current and recursively extract from each branch
            if current:
                literals.append(current)
                current = ""
            # av is (None, [branch1, branch2, ...])
            for branch in av[1]:
                _extract_from_parsed(branch, literals, "")

        elif op in (sre_constants.MAX_REPEAT, sre_constants.MIN_REPEAT):
            # Repetition: {m,n}, *, +, ?
            min_count, _max_count, subpattern = av
            if current:
                literals.append(current)
                current = ""

            # Only recurse if the subpattern is required (min_count > 0)
            if min_count > 0:
                _extract_from_parsed(subpattern, literals, "")

        elif op == sre_constants.IN:
            # Character class [...] - not a literal
            if current:
                literals.append(current)
                current = ""

        elif op in (
            sre_constants.ANY,
            sre_constants.AT,
            sre_constants.ASSERT,
            sre_constants.ASSERT_NOT,
            sre_constants.AT_BEGINNING,
            sre_constants.AT_END,
        ):
            # Non-literal constructs - flush current
            if current:
                literals.append(current)
                current = ""

        else:
            # Unknown or other constructs - be conservative
            if current:
                literals.append(current)
                current = ""

    # Flush any remaining literal
    if current:
        literals.append(current)

    return literals


def required_literal_covers(pattern: str) -> list[frozenset[str]]:
    """
    Find sets of literals such that every match contains at least one literal of each set.

    Unlike extract_literals_from_regex, this keeps the structure of an
    alternation: a branch only yields a set when every alternative has a
    literal, and the set then holds one literal per alternative. Optional
    parts, lookarounds, and conditional groups yield nothing. Literals are
    returned as written; for a case-insensitive pattern, compare them
    case-folded.

    Args:
        pattern: The regex pattern string

    Returns:
        list of literal sets, strongest first (longest shortest literal, then
        fewest literals); empty when no literal is guaranteed

    Raises:
        re.error: If the pattern is not a valid regex
    """
    parsed = sre_parse.parse(pattern)
    return sorted(_covers_from_parsed(parsed), key=_cover_strength, reverse=True)


def has_required_literal(pattern: str, min_length: int = MIN_LITERAL_LENGTH) -> bool:
    """
    Say whether every match of the pattern contains a literal at least min_length long.

    True when some set from required_literal_covers holds only literals of at
    least min_length characters, so each alternative of a branch has one.

    Raises:
        re.error: If the pattern is not a valid regex
    """
    return any(min(len(lit) for lit in cover) >= min_length for cover in required_literal_covers(pattern))


def _covers_from_parsed(parsed: Any) -> list[frozenset[str]]:
    """Return the literal sets that a match of this parsed sequence must hit."""
    covers: list[frozenset[str]] = []
    current = ""
    for op, av in parsed:
        if op == sre_constants.LITERAL:
            current += chr(av)
            continue
        alternatives = av[1] if op == sre_constants.BRANCH else []
        if alternatives and current:
            # The parser moves a prefix shared by every alternative out of the
            # branch, so `INFO|INIT` arrives as `IN` then `FO|IT`; this puts it back.
            prefix = [(sre_constants.LITERAL, ord(ch)) for ch in current]
            alternatives = [prefix + list(alternative) for alternative in alternatives]
        if current:
            covers.append(frozenset({current}))
            current = ""
        if op == sre_constants.SUBPATTERN:
            covers.extend(_covers_from_parsed(av[-1]))
        elif op == sre_constants.BRANCH:
            branch_covers = [_covers_from_parsed(branch) for branch in alternatives]
            if all(branch_covers):
                # Each alternative contributes its own strongest set, so the
                # union is hit by whichever alternative matched.
                covers.append(frozenset().union(*(max(bc, key=_cover_strength) for bc in branch_covers)))
        elif op in (sre_constants.MAX_REPEAT, sre_constants.MIN_REPEAT):
            min_count, _max_count, subpattern = av
            if min_count > 0:
                covers.extend(_covers_from_parsed(subpattern))
    if current:
        covers.append(frozenset({current}))
    return covers


def _cover_strength(cover: frozenset[str]) -> tuple[int, int]:
    """Rank a literal set: a longer shortest literal first, then fewer literals."""
    return (min(len(lit) for lit in cover), -len(cover))


def _fallback_literal_extraction(pattern: str) -> list[str]:
    """
    Fallback: extract simple literal sequences if parsing fails.

    This is a simple approach that finds sequences of non-special characters.
    """
    # Remove common regex escapes and find remaining text
    # This is imperfect but works for simple patterns
    special_chars = r"\.^$*+?{}[]()|\\"

    literals = []
    current = ""

    i = 0
    while i < len(pattern):
        char = pattern[i]

        if char == "\\" and i + 1 < len(pattern):
            # Handle escape sequences
            next_char = pattern[i + 1]
            if next_char in "dDwWsS":
                # Character class - not literal
                if current:
                    literals.append(current)
                    current = ""
                i += 2
                continue
            elif next_char in special_chars:
                # Escaped special char - treat as literal
                current += next_char
                i += 2
                continue
            else:
                # Other escape - skip
                if current:
                    literals.append(current)
                    current = ""
                i += 2
                continue
        elif char in special_chars:
            # Special character - not literal
            if current:
                literals.append(current)
                current = ""
            i += 1
        else:
            # Regular character - add to current literal
            current += char
            i += 1

    if current:
        literals.append(current)

    return literals


def pattern_ignores_case(pattern: str) -> bool:
    """
    Covers global flags such as ``(?i)`` or ``(?im)`` and scoped groups such as
    `(?i:...)`, at any depth.

    Returns:
        true: if any part of the pattern has ignorecase rule
    Raises:
        re.error: If the pattern is not a valid regex (from regex lib)
    """
    parsed = sre_parse.parse(pattern)
    if parsed.state.flags & re.IGNORECASE:
        return True
    return _has_scoped_ignorecase(parsed)


def _has_scoped_ignorecase(parsed: sre_parse.SubPattern) -> bool:
    """Return whether a group nested anywhere in the parsed pattern turns on case-insensitive matching."""
    for op, av in parsed.data:
        if op == sre_constants.SUBPATTERN:
            # A group's argument is (group number, flags it adds, flags it removes, body).
            _group, add_flags, _del_flags, _body = cast("tuple[int | None, int, int, sre_parse.SubPattern]", av)
            if add_flags & re.IGNORECASE:
                return True
        if any(_has_scoped_ignorecase(child) for child in _child_subpatterns(av)):
            return True
    return False


def _child_subpatterns(av: object) -> Iterator[sre_parse.SubPattern]:
    """Yield the parsed subpatterns nested in a node's argument (group's body, branch, etc.)"""
    if isinstance(av, sre_parse.SubPattern):
        yield av
    elif isinstance(av, (tuple, list)):
        for item in av:
            yield from _child_subpatterns(item)


def score_literals_by_length(literals: list[str]) -> list[tuple[str, float]]:
    """
    Score literals by length (longer is better).

    Returns:
        list of (literal, score) tuples sorted by score descending
    """
    scored: list[tuple[str, float]] = [(lit, float(len(lit))) for lit in literals]
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored


def score_literals_by_uniqueness(pattern_literals: dict[int, list[str]]) -> dict[int, LiteralScore]:
    """
    Score literals across a corpus by uniqueness.

    Uses a TF-IDF (term frequency–inverse document frequency)-like approach:
    - Longer literals get higher base scores
    - Literals that appear in fewer patterns get boosted
    - Common literals (appearing in many patterns) get penalized

    Args:
        pattern_literals: dict mapping pattern_id -> list of literal strings

    Returns:
        dict mapping pattern_id -> (best_literal, score)
    """
    # Count how many patterns each literal appears in
    literal_pattern_count: Counter[str] = Counter()
    for _pattern_id, literals in pattern_literals.items():
        unique_literals = set(literals)
        for lit in unique_literals:
            literal_pattern_count[lit] += 1

    total_patterns = len(pattern_literals)
    best_for_pattern: dict[int, LiteralScore] = {}

    for pattern_id, literals in pattern_literals.items():
        if not literals:
            best_for_pattern[pattern_id] = (None, 0.0)
            continue

        # Score each literal
        scored: list[tuple[str, float]] = []
        for lit in literals:
            # Base score: length (favor longer strings)
            length_score = len(lit)

            # Uniqueness score: inverse document frequency
            pattern_count = literal_pattern_count[lit]
            uniqueness_score = total_patterns / pattern_count

            # Combined score (you can adjust the weights)
            combined_score = length_score * uniqueness_score
            scored.append((lit, combined_score))

        # Pick the best
        scored.sort(key=lambda x: x[1], reverse=True)
        best_for_pattern[pattern_id] = scored[0]

    return best_for_pattern


def extract_best_literal(pattern: str) -> Optional[str]:
    """
    Extract the single best literal substring from a regex pattern.

    Args:
        pattern: Regex pattern string

    Returns:
        The best literal string, or None if no literals found
    """
    literals = extract_literals_from_regex(pattern)
    if not literals:
        return None

    # Score by length
    scored = score_literals_by_length(literals)
    return scored[0][0] if scored else None


def extract_best_literals_from_corpus(patterns: list[str], strategy: str = "uniqueness") -> dict[int, Optional[str]]:
    """
    Extract the best literal from each pattern in a corpus.

    Args:
        patterns: list of regex pattern strings
        strategy: "length" or "uniqueness"

    Returns:
        dict mapping pattern index -> best literal string
    """

    # Extract all literals
    pattern_literals = {}
    for i, pattern in enumerate(patterns):
        literals = extract_literals_from_regex(pattern)
        pattern_literals[i] = literals

    if strategy == "uniqueness":
        # Score by uniqueness across corpus
        best = score_literals_by_uniqueness(pattern_literals)
        return {i: lit for i, (lit, _score) in best.items()}
    else:
        # Score by length only
        result: dict[int, Optional[str]] = {}
        for i, literals in pattern_literals.items():
            if literals:
                scored = score_literals_by_length(literals)
                result[i] = scored[0][0]
            else:
                result[i] = None
        return result


def demonstrate_extraction() -> None:
    """Demonstrate the literal extraction on various regex patterns"""

    test_patterns = [
        (r"error", "Simple literal"),
        (r"ERROR:\s+\d+", "Literal with special chars"),
        (r"user_id:\s*(?P<id>\d+)", "Named group with literal prefix"),
        (r"(failed|failure)", "Alternation"),
        (r"connection\s+timeout", "Literal with whitespace"),
        (r"\d{3}-\d{3}-\d{4}", "Phone number (no literals)"),
        (r"(?:log|error):\s*(.+)", "Non-capturing group with alternation"),
        (r"^ERROR.*database.*", "Start anchor with literals"),
        (r"file\.txt", "Escaped dot"),
        (r"(pre_)?process(ing|ed)?", "Optional prefix and suffix"),
    ]

    print("=" * 80)
    print("LITERAL EXTRACTION EXAMPLES")
    print("=" * 80)

    for pattern, description in test_patterns:
        print(f"\nPattern: {pattern!r}")
        print(f"Description: {description}")
        literals = extract_literals_from_regex(pattern)
        print(f"Literals found: {literals}")
        best = extract_best_literal(pattern)
        print(f"Best literal: {best!r}")

    # Demonstrate corpus-level uniqueness scoring
    print("\n" + "=" * 80)
    print("CORPUS UNIQUENESS SCORING")
    print("=" * 80)

    corpus_patterns = [
        r"long_common_error:\s+\d+",
        r"long_common_error:\s+connection",
        r"long_common_error:\s+database",
        r"warning:\s+\d+",
        r"info:\s+started",
    ]

    print("\nPatterns in corpus:")
    for i, p in enumerate(corpus_patterns):
        print(f"  {i}: {p!r}")

    best_by_length = extract_best_literals_from_corpus(corpus_patterns, strategy="length")
    print("\nBest by length:")
    for i, lit in best_by_length.items():
        print(f"  Pattern {i}: {lit!r}")

    best_by_uniqueness = extract_best_literals_from_corpus(corpus_patterns, strategy="uniqueness")
    print("\nBest by uniqueness (penalizes common 'error'):")
    for i, lit in best_by_uniqueness.items():
        print(f"  Pattern {i}: {lit!r}")


if __name__ == "__main__":
    demonstrate_extraction()
