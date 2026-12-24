"""What a review opens with, what it leaves for last, and a passage printed once.

Offline: every run folder here is a handful of JSON files made up in the test.
"""

from __future__ import annotations

import pytest

from peerreviewagents import ISSUES_SCHEMA_VERSION
from peerreviewagents.engine.run_report import write_reports
from peerreviewagents.engine.storage import write

ORDER = ['Verdict', 'Problems that matter most', 'Review', 'Required changes', 'Suggestions',
         'Limitations', 'Reviewer 1 (independent)', 'Citations', 'Run', 'Agents']


def member(uid, slot='core-1', line=10, quote='The rate rose in every tank.', **more):
    return {'finding_uid': uid, 'slot': slot, 'track': 'core', 'title': f'Finding {uid}',
            'severity': 'major', 'kind': 'question', 'document': 'paper.md', 'line': line,
            'end_line': None, 'placement': 'anchored', 'quote': quote, **more}


def issue(rank, severity='major', members=None, **more):
    return {'id': f'i{rank:02}', 'name': f'Invented problem {rank}', 'severity': severity,
            'category': 'claims-and-conclusions', 'rank': rank,
            'statement': f'Statement {rank}.',
            'members': members or [member(f'f{rank}', line=10 * rank)], **more}


def document(issues, **more):
    return {'schema_version': ISSUES_SCHEMA_VERSION, 'issues_source': 'editor',
            'summary': 'What the paper does.',
            'verdict': {'significance': 'useful', 'strength_of_evidence': 'partial',
                        'reasoning': 'The tanks were not randomised.',
                        'limitation': 'The raw counts were not available.'},
            'issues': issues, 'limitations': ['No supplement was supplied.'], **more}


def protocol(run, editor=True, ran_as='claude-sonnet-5-6'):
    agents = {'core-1': {'role': 'core', 'track': 'core', 'attempt': 1, 'tool_calls': 4,
                         'assigned_model': 'claude-sonnet-5-6', 'model': ran_as}}
    if editor:
        agents['editor'] = {'role': 'editor', 'track': 'editor', 'attempt': 1, 'tool_calls': 3,
                            'assigned_model': 'claude-fable-5-2', 'model': 'claude-fable-5-2'}
    write(run / 'protocol.json', {
        'arm': 'full-two-track' if editor else 'reviewers-only', 'paper_id': 'p1',
        'reviewers': 1, 'agents': agents,
        'plan': {'reviewers': 1, 'specialists': [], 'editor': editor}})


@pytest.fixture
def folder(tmp_path):
    run = tmp_path / 'run' / 'review'
    protocol(run)
    write(run / 'progress.json', {'status': 'complete'})
    write(run / 'reviewer-1' / 'findings.json', {
        'summary': 'One reader.', 'findings': [member('f1', comment='Say how it was measured.')]})
    return run


def pages(run, issues_document=None):
    if issues_document is not None:
        write(run / 'issues.json', issues_document)
    paths = write_reports(run)
    return (paths['markdown'].read_text(encoding='utf-8'),
            paths['text'].read_text(encoding='utf-8'))


def headings(markdown):
    return [line[3:] for line in markdown.splitlines() if line.startswith('## ')]


def section(markdown, name):
    return markdown.split(f'## {name}\n', 1)[1].split('\n## ', 1)[0]


def listed(markdown):
    return [line for line in section(markdown, 'Problems that matter most').splitlines()
            if line.startswith('- ')]


# -- the order --------------------------------------------------------------


def test_the_page_opens_with_the_verdict_and_ends_with_the_run(folder):
    markdown, text = pages(folder, document([issue(1), issue(2, 'minor')]))

    assert headings(markdown) == ORDER
    # The text version is the same blocks, so the same order.
    lines = text.splitlines()
    assert [line for line, rule in zip(lines, lines[1:])
            if rule and set(rule) == {'-'} and len(rule) == len(line)] == ORDER
    assert 'Read this first' not in markdown, 'nothing went wrong'
    verdict = section(markdown, 'Verdict')
    assert 'useful' in verdict and 'partial' in verdict and 'not randomised' in verdict
    assert 'raw counts' not in verdict
    assert '- The raw counts were not available.\n- No supplement was supplied.' in section(
        markdown, 'Limitations')


@pytest.mark.parametrize('major, moderate, wanted, left_out', [
    (0, 0, [], 0),
    (0, 2, [1, 2], 0),
    (3, 4, [1, 2, 3, 4, 5], 0),
    (7, 4, [1, 2, 3, 4, 5, 6, 7], 0),
    (15, 4, list(range(1, 11)), 5),
])
def test_the_list_at_the_top_holds_the_major_issues_and_tops_up(
        folder, major, moderate, wanted, left_out):
    ranked = ['major'] * major + ['moderate'] * moderate + ['minor'] * 2
    # Handed over backwards: the order on the page is the rank's.
    markdown, _ = pages(folder, document(
        [issue(rank, severity) for rank, severity in enumerate(ranked, 1)][::-1]))

    lines = listed(markdown)
    assert [int(line.split('Issue ')[1].split(':')[0]) for line in lines] == wanted
    top = section(markdown, 'Problems that matter most')
    assert ('No major or moderate issues were raised.' in top) is (not wanted)
    assert ('more major issue' in top) is bool(left_out)
    if left_out:
        assert f'{left_out} more major issues' in top
    # Every one of them, listed or not, is in full below.
    for rank in range(1, len(ranked) + 1):
        assert markdown.count(f'### {rank}. Invented problem {rank}\n') == 1


def test_the_list_keeps_rank_order_when_a_moderate_issue_outranks_a_major_one(folder):
    markdown, _ = pages(folder, document(
        [issue(1, 'moderate'), issue(2, 'major'), issue(3, 'moderate')]))
    assert listed(markdown) == [
        '- Issue 1: Invented problem 1 (moderate, raised by 1 reviewer)',
        '- Issue 2: Invented problem 2 (major, raised by 1 reviewer)',
        '- Issue 3: Invented problem 3 (moderate, raised by 1 reviewer)']


def test_the_list_counts_the_reviewers_and_has_no_heading_of_its_own(folder):
    markdown, _ = pages(folder, document([issue(1, members=[
        member('a', 'core-1'), member('b', 'core-2'), member('c', 'core-2')])]))
    assert listed(markdown) == ['- Issue 1: Invented problem 1 (major, raised by 2 reviewers)']
    assert markdown.index('## Required changes') < markdown.index('\n### ')


# -- the line at the top ----------------------------------------------------


def first_line(markdown):
    return [line for line in markdown.splitlines() if line][1]


def test_a_blocked_run_says_so_before_anything_else(folder):
    write(folder / 'progress.json', {'status': 'blocked', 'error': 'the session ended early'})
    markdown, text = pages(folder)
    assert first_line(markdown) == ('**Read this first:** This run did not finish (blocked): the '
                                    'session ended early. No review was produced.')
    assert 'Read this first: This run did not finish' in ' '.join(text.split())
    assert '## Review\n\nNo review was produced.' in markdown
    assert headings(markdown) == ['Review', 'Reviewer 1 (independent)', 'Citations', 'Run',
                                  'Agents']


def test_an_unfinished_code_check_is_said_at_the_top(folder):
    markdown, _ = pages(folder, document([issue(1)], code_check={
        'silent': True, 'not_checked': 2, 'checks': []}))
    assert first_line(markdown).endswith('The check against the code reported nothing.')
    assert 'Checked against the code' in headings(markdown)


def test_an_agent_on_another_model_is_said_at_the_top(folder):
    protocol(folder, ran_as='claude-haiku-5-5')
    markdown, _ = pages(folder, document([issue(1)]))
    assert '1 agent(s) ran on another model than the one planned.' in first_line(markdown)


# -- without an editor ------------------------------------------------------


def ungrouped(reason):
    return document([issue(1), issue(2, 'moderate')], issues_source='server',
                    issues_source_reason=reason, verdict=None, limitations=[])


def test_a_run_whose_editor_failed_still_reads_and_says_what_is_missing(folder):
    markdown, _ = pages(folder, ungrouped('the editor made no submission call'))
    assert 'nobody grouped or ranked these findings' in first_line(markdown)
    assert headings(markdown) == [name for name in ORDER
                                  if name not in ('Verdict', 'Limitations')]
    assert len(listed(markdown)) == 2
    assert 'the editor made no submission call' in section(markdown, 'Review').lower()


def test_an_arm_that_has_no_editor_is_not_called_a_failure(folder):
    protocol(folder, editor=False)
    markdown, _ = pages(folder, ungrouped('the reviewers-only arm runs no editor'))
    assert 'Read this first' not in markdown
    assert 'Each finding is its own issue' in section(markdown, 'Review')
    assert 'did not check the references' in section(markdown, 'Citations')


# -- one passage, several members -------------------------------------------

LONG = 'The rate rose in every tank, and it stayed high for nine days.'
SHORT = 'it stayed high for nine days'


def evidence(folder, members):
    markdown, text = pages(folder, document([issue(1, members=members)]))
    return section(markdown, 'Required changes'), text


def test_a_passage_several_members_quote_is_printed_once_at_its_longest(folder):
    page, text = evidence(folder, [
        member('a', 'core-1', 12, SHORT), member('b', 'core-2', 11, LONG, end_line=12),
        member('c', 'spec-stats', 12, 'it  stayed high\nfor nine days', track='stats')])
    assert page.count('> ') == 1 and '> ' + LONG in page
    assert ('- core-1 · core · line 12: Finding a\n- core-2 · core · line 11–12: Finding b\n'
            '- spec-stats · stats · line 12: Finding c\n\n> ' + LONG) in page
    assert '- core-2 · core · line 11–12: Finding b' in text


def test_different_passages_keep_their_own_quotes_and_order(folder):
    page, _ = evidence(folder, [
        member('a', 'core-1', 12, SHORT), member('b', 'core-2', 40, 'Tank four was replaced.'),
        member('c', 'core-3', 11, LONG, end_line=12), member('d', 'core-4', 50, '')])
    assert page.count('> ') == 2
    places = [page.index(f'Finding {uid}') for uid in 'acbd']
    assert places == sorted(places)


@pytest.mark.parametrize('other', [
    {'line': 90},                                    # the same words somewhere else
    {'line': 12, 'document': 'supplement.md'},       # the same line of another document
])
def test_the_same_words_in_another_place_are_another_passage(folder, other):
    page, _ = evidence(folder, [member('a', quote=LONG, line=11, end_line=12),
                                member('b', quote=SHORT, **other)])
    assert '> ' + LONG in page and '> ' + SHORT in page
