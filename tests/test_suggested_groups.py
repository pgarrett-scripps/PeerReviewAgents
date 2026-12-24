"""Findings that may be one problem, put side by side for the editor and nothing more.

The rule is checked on its own first and then through ``list_findings``, where
what matters is that every finding is still served, once, whatever is suggested.
Nothing here runs a model.
"""

from __future__ import annotations

import itertools

import pytest
from test_results_fit import (  # noqa: F401 - `fresh_state` is an autouse fixture
    comment_for,
    every_part,
    file_findings,
    fresh_state,
    one_issue,
    open_run,
    passages,
    token_for,
)

from peerreviewagents.engine import served, suggested_groups
from peerreviewagents.plugin import server as srv


def finding(uid, title='The tank temperature is never reported', line=10, end_line=None, **more):
    return {'finding_uid': uid, 'title': title, 'line': line, 'end_line': end_line, **more}


def together(findings, salt='s'):
    """The groups as sets of ids, without the order."""
    return {frozenset(one['finding_uid'] for one in group)
            for group in suggested_groups.suggest(findings, salt)}


# -- the rule ---------------------------------------------------------------


def test_overlapping_lines_and_shared_title_words_are_suggested():
    assert together([
        finding('a', line=10, end_line=12),
        finding('b', 'Tank temperature is missing', line=12)]) == {frozenset('ab')}


@pytest.mark.parametrize('other', [
    {'line': 13},                                              # the next line, no overlap
    {'title': 'Sample sizes differ between panels'},           # the same lines, another subject
    {'title': 'The what is in the and of'},                    # nothing but stopwords in common
    {'document': 'supplement.md'},                             # another document
    {'line': None},                                            # anchored nowhere
])
def test_anything_less_is_not(other):
    pair = [finding('a', line=10, end_line=12), finding('b', **{'line': 12, **other})]
    assert together(pair) == {frozenset('a'), frozenset('b')}


def test_no_document_is_the_manuscript():
    assert together([finding('a', document=''), finding('b', document='paper.md'),
                     finding('c')]) == {frozenset('abc')}


def test_the_threshold_is_a_share_of_all_the_words():
    # Two words of thirteen in common is 0.154, and two of fourteen is 0.143.
    first = 'tank temperature one two three four five six'
    assert together([finding('a', first),
                     finding('b', 'tank temperature p q r s t')]) == {frozenset('ab')}
    assert len(together([finding('a', first),
                         finding('b', 'tank temperature p q r s t u')])) == 2


def test_a_chain_is_not_one_group():
    """a meets b and b meets c, but a and c share no line, so all three never join."""
    chain = [finding('a', line=1, end_line=5), finding('b', line=5, end_line=9),
             finding('c', line=9, end_line=12)]
    assert max(map(len, together(chain))) == 2
    for group in suggested_groups.suggest(chain):
        for one, other in itertools.combinations(group, 2):
            assert len(together([one, other])) == 1, 'every member matches every other'


def many():
    return [finding(f'u{index}', f'Tank {"temperature" if index % 2 else "volume"} unreported',
                    line=index // 4 + 1 if index % 7 else None) for index in range(60)]


def test_no_finding_is_lost_or_repeated():
    groups = suggested_groups.suggest(many(), 'salt')
    served_ids = [one['finding_uid'] for group in groups for one in group]
    assert sorted(served_ids) == sorted(one['finding_uid'] for one in many())


def test_the_order_is_fixed_within_a_run_and_random_between_runs():
    def order(findings, salt):
        return [[one['finding_uid'] for one in group]
                for group in suggested_groups.suggest(findings, salt)]

    assert order(many(), 'one') == order(many()[::-1], 'one'), 'nor does arrival order matter'
    assert order(many(), 'one') != order(many(), 'two')
    assert together(many(), 'one') == together(many(), 'two'), 'only the order is random'
    # Inside a group too: whoever filed first is not always read first.
    pair = [finding('a'), finding('b')]
    assert {tuple(order(pair, str(salt))[0]) for salt in range(40)} == {('a', 'b'), ('b', 'a')}


# -- in parts ---------------------------------------------------------------


def test_a_group_moves_to_the_next_part_whole_and_a_longer_one_runs_on():
    row = {'text': 'x' * 100}
    size = served.in_list(row)
    room = 3 * size
    assert [len(part) for part in served.grouped_parts([[row] * 2, [row] * 2], room)] == [2, 2]
    assert [len(part) for part in served.grouped_parts([[row], [row] * 5], room)] == [3, 3]
    assert served.grouped_parts([], room) == [[]]


# -- through the server -----------------------------------------------------


def file_same(run, slots, line, quote):
    uids = {}
    for index, slot in enumerate(slots):
        answer = srv.submit_finding(token_for(slot), title=f'Comparison lacks a control, says {slot}',
                                    line=line, quote=quote, severity='major',
                                    comment=comment_for(slot, index))
        assert answer.get('stored'), answer
        uids[answer['finding_uid']] = slot
    return uids


def test_the_editor_gets_a_group_together_and_labelled_as_a_suggestion(tmp_path):
    run = open_run(tmp_path)
    places = passages(run, 5)
    same = file_same(run, ('core-1', 'core-2', 'core-3'), *places[0])
    alone = file_same(run, ('spec-stats',), *places[4])
    editor = token_for('editor')

    rows = [row for part in every_part(srv.list_findings, editor) for row in part['findings']]

    assert {row['finding_uid'] for row in rows} == {*same, *alone}
    at = [index for index, row in enumerate(rows) if row['finding_uid'] in same]
    assert at == list(range(at[0], at[0] + 3))
    labels = [rows[index]['suggested_group'] for index in at]
    for position, label in enumerate(labels, 1):
        assert label.startswith(f'Suggestion only: finding {position} of 3 in group 1')
        assert 'parts' not in label, 'it is all in this one'
    assert [row for row in rows if 'suggested_group' in row] == [rows[index] for index in at]
    # A suggestion binds nothing: the editor may split the group as it likes.
    first, *rest = same
    assert srv.submit_issues(editor, [one_issue([first]), one_issue([*rest, *alone], rank=2)]
                             ).get('stored') == 2


def test_a_reviewer_is_told_of_no_group(tmp_path):
    run = open_run(tmp_path)
    file_same(run, ('core-1',), *passages(run, 1)[0])
    agent = next(one for one in run.agents.values() if one.slot == 'core-1')
    for rows in srv._finding_parts(run, agent):
        assert not [row for _, row in rows if 'suggested_group' in row]


def test_a_group_longer_than_a_part_says_which_parts_it_covers(tmp_path, monkeypatch):
    run = open_run(tmp_path)
    monkeypatch.setattr(suggested_groups, 'TITLE_OVERLAP', 0)
    monkeypatch.setattr(suggested_groups, '_match', lambda one, other: True)
    comments = file_findings(run)
    editor = token_for('editor')
    answers = every_part(srv.list_findings, editor)
    holding = [one['part'] for one in answers if one['findings']]
    rows = [row for one in answers for row in one['findings']]
    assert len(holding) > 1
    assert {row['finding_uid']: row['comment'] for row in rows} == comments
    assert all(row['suggested_group'].endswith(
        f'This group runs over parts 1 to {holding[-1]}.') for row in rows)


def test_a_late_finding_that_joins_a_group_does_not_unread_the_others(tmp_path):
    run = open_run(tmp_path)
    place = passages(run, 1)[0]
    file_same(run, ('core-1', 'core-2'), *place)
    editor = token_for('editor')
    every_part(srv.list_findings, editor)
    agent = run.agent_for(editor)
    before = set(agent.findings_served)
    late = file_same(run, ('core-3',), *place)

    unread = [row['finding_uid'] for rows in srv._finding_parts(run, agent) for kind, row in rows
              if kind == 'findings' and srv._served_key(kind, row) not in before]
    assert unread == list(late)
