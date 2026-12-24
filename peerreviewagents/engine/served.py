"""How long a tool result is once an agent is handed it, and how to keep it whole.

A harness truncates a result that is too long, and the agent that asked for it
is not told what it did not see. :mod:`peerreviewagents.engine.paper_view` holds
the measured limit and serves the manuscript in parts under it. This module is
the same rule for everything else that grows with the paper or with the review:
rows are packed whole into parts, no row is ever split or shortened, and
whatever is not in this answer is counted in it.

The length that matters is the length of the text the agent receives. The MCP
server serialises a dictionary as indented JSON with nothing escaped to ASCII,
so that is what is measured here, not the length of the values inside it.
"""
from __future__ import annotations

import json

from .paper_view import PART_CHARACTERS

#: Room for the rows of one answer. What is left under the limit is for the
#: fields around them: the part numbers, the counts, the sentence saying what to
#: call next, and the `calls_left` the server adds afterwards.
ROOM = PART_CHARACTERS - 2000

#: The longest one row may be. It is checked when the row is submitted, where
#: its author can still shorten it. A row past the limit could never be served
#: whole, and serving part of a finding is what this module exists to prevent.
ROW_CHARACTERS = 40000


def characters(result) -> int:
    """The characters of *result* as the agent receives it."""
    if isinstance(result, str):
        return len(result)
    return len(json.dumps(result, ensure_ascii=False, indent=2, default=str))


def in_list(row, depth: int = 2) -> int:
    """The characters *row* adds to an answer that holds it *depth* levels down."""
    text = json.dumps(row, ensure_ascii=False, indent=2, default=str)
    return len(text) + (text.count('\n') + 1) * 2 * depth + 2


def fitting(rows, room: int = ROOM, depth: int = 2) -> list:
    """The leading *rows* that fit in *room* together, and always at least the first."""
    kept, used = [], 0
    for row in rows:
        size = in_list(row, depth)
        if kept and used + size > room:
            break
        kept.append(row)
        used += size
    return kept


def parts(rows, room: int = ROOM, depth: int = 2) -> list[list]:
    """*rows* in order, whole, in as few parts as fit. No rows is one empty part."""
    return grouped_parts([[row] for row in rows], room, depth)


def grouped_parts(groups, room: int = ROOM, depth: int = 2) -> list[list]:
    """The rows of *groups* in order, whole, with each group in one part if a part can hold it.

    A group that does not fit in what is left of a part starts the next one. A
    group longer than a whole part runs on into the next.
    """
    out, used = [[]], 0
    for group in groups:
        sizes = [in_list(row, depth) for row in group]
        if out[-1] and used + sum(sizes) > room >= sum(sizes):
            out.append([])
            used = 0
        for row, size in zip(group, sizes):
            if out[-1] and used + size > room:
                out.append([])
                used = 0
            out[-1].append(row)
            used += size
    return out


def some(problems, room: int = 30000) -> list:
    """The leading *problems* that fit, then a line counting the rest.

    A refusal lists what to fix, and fixing the listed ones and submitting again
    brings the next. That is safe to cut where a finding is not, because nothing
    in it is lost: the check that wrote it runs again on the next submission.
    """
    problems = list(problems)
    kept = fitting(problems, room)
    left = len(problems) - len(kept)
    if left:
        kept.append(str(left) + ' more. Fix these and submit again to see the rest.')
    return kept


__all__ = ['ROOM', 'ROW_CHARACTERS', 'characters', 'in_list', 'fitting', 'parts',
           'grouped_parts', 'some']
