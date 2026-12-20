#!/usr/bin/env python3
"""Pick each country's published top 10 by Unified Score.

A model is eligible only when both its Avg IQ and its Value can be calculated;
one without benchmark results or public pricing never goes on the list.
Benchmark coverage is otherwise descriptive and never restricts selection or
breaks ties.
"""
from preconditions import preconditions
from typing import Callable, List, TypeVar

T = TypeVar('T')
TEAM_SIZE = 10


@preconditions(entries='sequence', unified='callable', team_size='positive_int', eligible='callable')
def select_team(entries: List[T], unified: Callable[[T], float],
                team_size: int = TEAM_SIZE,
                eligible: Callable[[T], bool] = lambda entry: True) -> List[T]:
    """Return the highest eligible scores, preserving input order for tied scores."""
    return sorted((entry for entry in entries if eligible(entry)), key=unified, reverse=True)[:team_size]
