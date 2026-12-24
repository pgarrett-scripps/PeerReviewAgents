"""What a core reviewer says it covered: six areas, each accounted for once.

A review that names no problem with a paper's controls may mean the controls
are sound, or that nobody looked. The record is where a reviewer says which. It
is an account and not a verdict: the server checks that every area is answered
and that a quoted passage is in the manuscript, and neither of those is evidence
that the area was read well or that the paper passed.

It costs no tool call. It arrives with the report that closes the stage, and
its quotes are placed by :func:`peerreviewagents.engine.quotes.anchor`, the
matcher findings go through.
"""
from __future__ import annotations

from . import quotes

#: The areas, in the order they are shown. What each one asks is in
#: ``agents/core-reviewer.md``, which is where the reviewer reads it.
AREAS = ('claims', 'comparators', 'measurement', 'interventions', 'replication', 'consistency')

EXAMINED, UNRESOLVED, NOT_APPLICABLE = 'examined', 'unresolved', 'not_applicable'
STATUSES = (EXAMINED, UNRESOLVED, NOT_APPLICABLE)

#: Characters in one area's reason, and passages quoted for one area. The
#: record is read beside the review, so it stays a line or two an area.
REASON_LIMIT = 450
EVIDENCE_LIMIT = 3

#: Printed with the record wherever it is shown.
NOTICE = ('This is what the reviewer says it covered. The quoted passages were checked against '
          'the manuscript and nothing else was: it is not proof that the paper passed.')


def check(base, rows):
    """``(record, problems)`` for one reviewer's ``coverage`` argument.

    Every problem is named at once, so one more call can fix them all. The
    record is only for storing where ``problems`` is empty.
    """
    if not isinstance(rows, list):
        return [], ['coverage is a list with one row for each area: ' + ', '.join(AREAS)]
    problems, held = [], {}
    for index, row in enumerate(rows, 1):
        area = row.get('area') if isinstance(row, dict) else None
        if not isinstance(area, str) or area not in AREAS:
            problems.append(f'coverage row {index} names no area. The areas are: '
                            + ', '.join(AREAS))
        elif area in held:
            problems.append(f'{area}: answered more than once. Give it one row')
        else:
            held[area], found = _row(base, area, row)
            problems += found
    missing = [area for area in AREAS if area not in held]
    if missing:
        problems.append('no row for: ' + ', '.join(missing))
    return [held[area] for area in AREAS if area in held], problems


def _row(base, area, row):
    """One area's stored row, and what is wrong with it."""
    problems = []
    status, reason, evidence = row.get('status'), row.get('reason'), row.get('evidence')
    if status not in STATUSES:
        problems.append(f'{area}: status is one of ' + ', '.join(STATUSES))
    if not isinstance(reason, str) or not reason.strip():
        problems.append(f'{area}: give a short reason')
        reason = ''
    elif len(reason.strip()) > REASON_LIMIT:
        problems.append(f'{area}: the reason is {len(reason.strip())} characters, and the limit '
                        f'is {REASON_LIMIT}')
    if evidence is None:
        evidence = []
    if not isinstance(evidence, list):
        problems.append(f'{area}: evidence is a list of quotes')
        evidence = []
    if len(evidence) > EVIDENCE_LIMIT:
        problems.append(f'{area}: at most {EVIDENCE_LIMIT} quotes')
        evidence = evidence[:EVIDENCE_LIMIT]
    placed = []
    for item in evidence:
        place, problem = _place(base, item)
        if problem:
            problems.append(f'{area}: {problem}')
        else:
            placed.append(place)
    if status == EXAMINED and not evidence:
        problems.append(f'{area}: an examined area carries at least one exact quote of the '
                        'manuscript in evidence. If you did not get to it, say unresolved')
    return {'area': area, 'status': status, 'reason': reason.strip(), 'evidence': placed}, problems


def _place(base, item):
    """Where one quote is, as ``(placement, None)`` or ``(None, problem)``."""
    given = {'quote': item} if isinstance(item, str) else item
    if not isinstance(given, dict) or not isinstance(given.get('quote'), str) \
            or not given['quote'].strip():
        return None, 'a piece of evidence is an exact quote, or {quote, line, end_line, document}'
    lines = [given.get('line') or None, given.get('end_line') or None]
    if any(line is not None and (isinstance(line, bool) or not isinstance(line, int))
           for line in lines):
        return None, 'line and end_line are whole numbers'
    document = given.get('document') or None
    if document is not None and not isinstance(document, str):
        return None, 'document is the name of one of the manuscript\'s documents'
    found = quotes.anchor(base, given['quote'], *lines, document)
    if 'refused' in found:
        return None, found['refused']
    place = found['placement']
    return {'document': place['document'], 'line': place['line'], 'end_line': place['end_line'],
            'quote': place['text']}, None


__all__ = ['AREAS', 'EVIDENCE_LIMIT', 'EXAMINED', 'NOTICE', 'NOT_APPLICABLE', 'REASON_LIMIT',
           'STATUSES', 'UNRESOLVED', 'check']
