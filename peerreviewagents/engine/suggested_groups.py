"""Which findings are probably the same problem, as a suggestion to the editor.

Several reviewers reading one passage often raise one problem in different
words. This module puts such findings side by side before the editor reads
them. It is a guess from two cheap signals, the lines a finding is anchored to
and the words of its title, and nothing depends on it: the editor reads every
finding whatever is suggested, joins and splits freely, and no finding is
merged, dropped or hidden here.

The rule is deliberately narrow. Two findings match when they are anchored in
the same document, their lines overlap, and their titles share enough words.
Findings that are the same problem but quote different passages are not
suggested, so the absence of a suggestion says nothing.
"""
from __future__ import annotations

import re

from . import paper_base
from .storage import digest

#: The least share of title words two findings have in common, after the
#: stopwords are gone: shared words over all words (Jaccard). It was picked on
#: a single paper, so it is a starting point and not a calibrated value.
TITLE_OVERLAP = 0.15

STOPWORDS = frozenset("""
a an and any are as at be been but by can could do does for from had has have how in into is it
its may might more no nor not of on or our out over should so some such than that the their them
then there these they this those to too under up was were what when where which while who why will
with without would
""".split())


def title_words(title) -> frozenset:
    """The words of a title that say what it is about."""
    return frozenset(re.findall(r'[^\W_]+', str(title or '').casefold())) - STOPWORDS


def _place(finding):
    """``(document, first line, last line)``, or ``None`` for a finding anchored to no line."""
    first = int(finding.get('line') or 0)
    if not first:
        return None
    last = int(finding.get('end_line') or 0)
    return finding.get('document') or paper_base.MAIN_DOCUMENT, first, max(first, last)


def _match(one, other) -> bool:
    (document, first, last), words = one
    (other_document, other_first, other_last), other_words = other
    if document != other_document or first > other_last or other_first > last:
        return False
    union = words | other_words
    return bool(union) and len(words & other_words) / len(union) >= TITLE_OVERLAP


def suggest(findings, salt: str = '') -> list[list]:
    """*findings* as groups that may be one problem each, and every finding exactly once.

    A finding joins a group only if it matches every member of it, so a long
    chain of findings that each resemble only their neighbour is not one group.
    A finding that matches nothing is a group of its own.

    Which findings are together depends on the findings alone. The order of the
    groups, and the order inside each, is shuffled by *salt*: random from one
    run to the next, the same every time within a run.
    """
    groups = []
    for finding in sorted(findings, key=lambda one: (_place(one) or ('', 0, 0),
                                                     str(one['finding_uid']))):
        place = _place(finding)
        read = place and (place, title_words(finding.get('title')))
        joined = next((group for group in groups if read and all(
            member and _match(read, member) for member, _ in group)), None)
        if joined is None:
            groups.append([(read, finding)])
        else:
            joined.append((read, finding))

    def shuffled(finding):
        return digest(salt + str(finding['finding_uid']))

    # A group is placed by its first member in reading order. Placing it by the
    # smallest digest it holds would put large groups early.
    groups.sort(key=lambda group: shuffled(group[0][1]))
    return [sorted((finding for _, finding in group), key=shuffled) for group in groups]


def label(number: int, position: int, size: int, first_part: int = 0, last_part: int = 0) -> str:
    """What a finding in a suggested group says about it, where the editor reads it."""
    text = (f'Suggestion only: finding {position} of {size} in group {number}, which code put '
            'together because they may be the same problem.')
    if last_part > first_part:
        text += f' This group runs over parts {first_part} to {last_part}.'
    return text


__all__ = ['TITLE_OVERLAP', 'title_words', 'suggest', 'label']
