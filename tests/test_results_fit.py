"""Every tool result reaches the agent that asked for it whole.

Claude Code cuts a tool result that is too long and the agent behind it is not
told. The first full runs of this engine raised 69 findings each, and
``list_findings`` answered with all of them at once: one editor could not open
29 of its 31 core findings and put them, unread, into a single major issue. The
large editor test did not see it, because it calls the server directly and no
harness limit applies there.

So these tests measure. A result is serialised the way the MCP server
serialises it and held to the limit ``read_paper`` is served under. Nothing here
calls a model.
"""

from __future__ import annotations

import json
from pathlib import Path

import pydantic_core
import pytest
from manuscripts import COVERAGE, seal_converted

from peerreviewagents import names
from peerreviewagents.engine import citation_ledger, code_source, reader, result_map, served
from peerreviewagents.engine.paper_view import PART_CHARACTERS
from peerreviewagents.plugin import server as srv

FIXTURE = Path(__file__).parent / 'fixtures' / 'single-column.pdf'

#: Seventy findings, one more than the runs that failed.
SHARE = {'core-1': 20, 'core-2': 20, 'core-3': 20, 'spec-stats': 10}

SENTENCE = ('The comparison the authors draw here needs a measurement that the paper does not '
            'report, and a reader cannot tell which of the two readings they mean. ')

CODES: dict = {}


@pytest.fixture(autouse=True)
def fresh_state():
    srv.STATE['run'] = None
    srv.STATE['plugin_root'] = None
    CODES.clear()
    yield
    srv.STATE['run'] = None


def fits(result):
    """*result*, once it has been measured in the form an agent receives."""
    text = result if isinstance(result, str) else pydantic_core.to_json(
        result, fallback=str, indent=2).decode()
    assert len(text) <= PART_CHARACTERS, f'{len(text)} characters: {text[:200]}'
    return result


def open_run(tmp_path, **kwargs):
    kwargs = {'reviewers': 3, **kwargs}
    opened = srv.ingest(str(FIXTURE), str(tmp_path / 'run'), **kwargs)
    assert 'request_rejected' not in opened, opened
    CODES.update({row['slot']: row['claim_code'] for row in opened.get('claim_codes', [])})
    seal_converted(opened)
    return srv.current()


def token_for(slot):
    """The slot's token, with the manuscript read and nothing else."""
    taken = fits(srv.claim_agent(slot, CODES[slot]))
    token = taken['agent_token']
    run = srv.current()
    if 'read_paper' in run.agent_for(token).allowed:
        for part in range(1, srv.paper_view.served(run.base) + 1):
            fits(srv.read_paper(token, part=part))
    return token


def passages(run, wanted):
    whole, found = run.base.text, []
    for line in range(1, run.base.line_count() + 1):
        for piece in run.base.line_text(line).split('. '):
            piece = piece.strip()
            if 30 < len(piece) < 160 and whole.count(piece) == 1:
                found.append((line, piece))
    assert len(found) >= wanted
    return found[:wanted]


def comment_for(slot, index):
    """A comment of 500 to 1,600 characters that no other finding carries."""
    return f'{slot} finding {index}. ' + SENTENCE * (3 + index % 8) + f'End of {slot} {index}.'


def file_findings(run, share=None, close=True):
    """Store the findings and close the reviewers. Returns ``{uid: comment}``."""
    share = SHARE if share is None else share
    pool, stored = passages(run, max(share.values())), {}
    for slot, count in share.items():
        token = token_for(slot)
        for index in range(count):
            line, quote = pool[index]
            comment = comment_for(slot, index)
            answer = srv.submit_finding(token, title=f'{slot} claim {index}', line=line,
                                        quote=quote, comment=comment,
                                        severity=('major', 'moderate', 'minor')[index % 3])
            assert answer.get('stored'), answer
            stored[answer['finding_uid']] = comment
        if close:
            closed = srv.submit_report(token, 'What I read and what I raised. ' * 20,
                                       coverage=COVERAGE)
            assert closed.get('closed'), closed
    return stored


def every_part(tool, token, **kwargs):
    first = fits(tool(token, **kwargs))
    assert 'request_rejected' not in first, first
    answers = [first] + [fits(tool(token, part=part, **kwargs))
                         for part in range(2, first['parts'] + 1)]
    assert [one['part'] for one in answers] == list(range(1, first['parts'] + 1))
    return answers


def one_issue(uids, rank=1):
    return {'name': f'Issue {rank}', 'severity': 'major',
            'category': 'claims-and-conclusions', 'rank': rank,
            'statement': 'The result is stated more strongly than these passages support.',
            'members': list(uids)}


def close(editor):
    return srv.submit_editor(editor, summary='One problem.', significance='Would matter.',
                             strength_of_evidence='Partly supported.',
                             verdict_reasoning='The evidence does not reach the claim.')


# -- the findings -----------------------------------------------------------

def test_seventy_findings_are_served_whole_once_each_and_under_the_limit(tmp_path):
    run = open_run(tmp_path)
    comments = file_findings(run)
    editor = token_for('editor')

    answers = every_part(srv.list_findings, editor)

    rows = [row for one in answers for row in one['findings']]
    assert len(rows) == 70 and len(answers) > 1
    assert {row['finding_uid']: row['comment'] for row in rows} == comments
    assert all(one['count'] == 70 for one in answers)
    # Each part says how to get the next one, and the last says it is the last.
    for one in answers[:-1]:
        assert f"part={one['part'] + 1}" in one['next']
    assert 'the last' in answers[-1]['next']
    # Nothing empty and nothing said twice.
    assert not [key for row in rows for key, value in row.items()
                if value in (None, '', [], {}, False)]
    assert not {'id', 'track', 'order'} & {key for row in rows for key in row}
    # The reports and the ledger are served too, each once.
    assert len([row for one in answers for row in one.get('reports', [])]) == len(SHARE)
    assert len([one for one in answers if one.get('ledger')]) == 1

    again = every_part(srv.list_findings, editor)
    assert [row['finding_uid'] for one in again for row in one['findings']] == [
        row['finding_uid'] for row in rows], 'the order is fixed within a run'


def test_a_part_that_is_not_there_is_refused_and_so_are_the_old_arguments(tmp_path):
    file_findings(open_run(tmp_path), {'core-1': 1})
    editor = token_for('editor')
    for part in (0, 99, 'two', True):
        assert 'request_rejected' in fits(srv.list_findings(editor, part=part))
    for old in ({'include_comment': False}, {'track': 'core'}):
        with pytest.raises(TypeError):
            srv.list_findings(editor, **old)


def test_nothing_is_taken_from_an_editor_that_has_not_read_every_part(tmp_path):
    run = open_run(tmp_path)
    uids = list(file_findings(run))
    editor = token_for('editor')
    parts = len(srv._finding_parts(run, run.agent_for(editor)))
    assert parts >= 3

    nothing_read = fits(srv.submit_issues(editor, [one_issue(uids)]))
    assert nothing_read['unread_finding_parts'] == list(range(1, parts + 1))

    # The first and the last are read, so what is missing is in the middle.
    fits(srv.list_findings(editor))
    fits(srv.list_findings(editor, part=parts))
    missing = list(range(2, parts))
    for answer in (srv.submit_issues(editor, [one_issue(uids)]), close(editor)):
        assert fits(answer)['unread_finding_parts'] == missing
        assert ', '.join(str(part) for part in missing) in answer['request_rejected']
    assert fits(srv.list_issues(editor))['issues'] == [], 'nothing was stored'

    for part in missing:
        srv.list_findings(editor, part=part)
    assert srv.submit_issues(editor, [one_issue(uids)]).get('stored') == 1


def test_a_refused_batch_leaves_the_state_readable_and_the_reading_done(tmp_path):
    run = open_run(tmp_path)
    uids = list(file_findings(run))
    editor = token_for('editor')
    every_part(srv.list_findings, editor)
    assert srv.submit_issues(editor, [one_issue(uids[:30])]).get('stored') == 1

    refused = fits(srv.submit_issues(editor, [one_issue(['not-a-finding'], rank=2)]))
    assert 'request_rejected' in refused and 'unread_finding_parts' not in refused

    state = fits(srv.list_issues(editor))
    assert [issue['members'] for issue in state['issues']] == [uids[:30]]
    assert state['findings_without_issue'] == 40
    second = {**one_issue(uids[30:], rank=2)}
    assert srv.submit_issues(editor, [second]).get('stored') == 1


def test_a_finding_that_arrives_late_makes_only_its_own_part_unread(tmp_path):
    run = open_run(tmp_path)
    file_findings(run, {'core-1': 20, 'core-2': 20})
    late = token_for('core-3')
    editor = token_for('editor')
    every_part(srv.list_findings, editor)
    agent = run.agent_for(editor)
    assert srv._unread_finding_parts(run, agent) == []

    line, quote = passages(run, 25)[24]
    filed = srv.submit_finding(late, title='A late one', line=line, quote=quote,
                               comment=comment_for('late', 1), severity='minor')

    unread = srv._unread_finding_parts(run, agent)
    assert len(unread) == 1
    part = srv.list_findings(editor, part=unread[0])
    assert filed['finding_uid'] in [row['finding_uid'] for row in part['findings']]
    assert srv._unread_finding_parts(run, agent) == []


def test_one_very_long_finding_is_served_whole_and_a_longer_one_is_refused(tmp_path):
    run = open_run(tmp_path)
    comments = file_findings(run, {'core-1': 20})
    token = token_for('core-2')
    line, quote = passages(run, 1)[0]
    long = ('A long argument. ' * 2300).strip()
    assert 38000 < len(long) < served.ROW_CHARACTERS

    refused = srv.submit_finding(token, title='Too long', line=line, quote=quote,
                                 comment=long + ' ' + long, severity='major')
    assert str(served.ROW_CHARACTERS) in fits(refused)['request_rejected']
    stored = srv.submit_finding(token, title='Long', line=line, quote=quote, comment=long,
                                severity='major')
    assert stored.get('stored'), stored

    rows = [row for one in every_part(srv.list_findings, token_for('editor'))
            for row in one['findings']]
    assert {row['finding_uid']: row['comment'] for row in rows} == {
        **comments, stored['finding_uid']: long}


def test_the_issues_held_are_served_in_parts_when_there_are_many(tmp_path):
    run = open_run(tmp_path)
    editor = token_for('editor')
    issues = run.agent_for(editor).issues
    for rank in range(1, 201):
        name = f'issue-{rank} ' + 'about one of the claims in the paper ' * 5
        issues[name] = {'name': name, 'severity': 'major', 'category': 'claims-and-conclusions',
                        'rank': rank, 'member_uids': [f'{rank:064d}']}
    answers = every_part(srv.list_issues, editor)
    assert len(answers) > 1
    assert [row['rank'] for one in answers for row in one['issues']] == list(range(1, 201))


# -- the other tools whose answer grows ------------------------------------

def test_the_length_the_server_counts_is_the_length_the_agent_receives():
    for value in ({'a': ['é — “quoted”', 1, None, True, {}, []], 'b': {'c': 'line\nline'}},
                  {'rows': [{'text': 'tab\there', 'n': 1.5}] * 3}):
        assert served.characters(value) == len(
            pydantic_core.to_json(value, fallback=str, indent=2).decode())


def test_the_code_check_is_handed_every_claim_over_as_many_calls_as_it_takes(tmp_path):
    code = tmp_path / 'code'
    code.mkdir()
    (code / 'run.py').write_text('LIMIT = 1\n', encoding='utf-8')
    run = open_run(tmp_path, code=str(code))
    token = token_for('core-1')
    for index, (line, quote) in enumerate(passages(run, 8)):
        stored = srv.submit_finding(token, title=f'Claim {index}', line=line, quote=quote,
                                    comment=SENTENCE * 80, severity='major',
                                    assumed_method='The sample was drawn at random.')
        assert stored.get('stored'), stored
    checker = token_for(srv.CHECK_TRACK)
    fits(srv.read_code(checker, 'run.py'))
    seen, calls = [], 0
    while True:
        answer = fits(srv.method_claims(checker))
        calls += 1
        assert answer['count'] == len(answer['claims'])
        for claim in answer['claims']:
            seen.append(claim['finding_uid'])
            done = srv.submit_code_check(
                checker, claim['finding_uid'], 'confirmed', note='The file sets the limit.',
                code_path='run.py', code_start_line=1, code_end_line=1, code_quote='LIMIT = 1')
            assert 'request_rejected' not in done, done
        if not answer['waiting']:
            break
    assert calls > 1 and len(seen) == len(set(seen)) == 8


def test_a_fix_checker_is_handed_every_problem_over_as_many_calls_as_it_takes(tmp_path):
    rows = [{'id': f'i{index:02d}', 'statement': SENTENCE * 60, 'severity': 'major',
             'evidence': [{'document': '', 'quote': 'words the old draft held and this lacks'}],
             'author_reply': None} for index in range(1, 9)]
    path = tmp_path / 'problems.json'
    path.write_text(json.dumps({'schema_version': names.PROBLEMS_SCHEMA_VERSION,
                                'problems': rows}), encoding='utf-8')
    open_run(tmp_path, arm=srv.FIX_ARM, problems=str(path), reviewers=0)
    checker = token_for('fix-1')
    seen, calls = [], 0
    while True:
        answer = fits(srv.fix_queue(checker))
        calls += 1
        for problem in answer['problems']:
            seen.append(problem['id'])
            done = srv.submit_fix_check(checker, problem['id'], 'cannot-tell',
                                        reason='The draft does not settle it.',
                                        note='The draft no longer mentions it either way.')
            assert 'request_rejected' not in done, done
        if not answer['waiting']:
            break
    assert calls > 1 and seen == [row['id'] for row in rows]


def test_the_citation_rows_come_in_parts_and_none_is_left_out(tmp_path, monkeypatch):
    open_run(tmp_path)
    token = token_for('spec-citations')
    found = {'references': [{'row_id': f'r{n}', 'printed': SENTENCE * 6} for n in range(60)],
             'uses': [{'row_id': f'u{n}', 'sentence': SENTENCE * 6} for n in range(60)]}
    for name in ('problem_rows', 'unverified_rows', 'supported_rows'):
        monkeypatch.setattr(citation_ledger, name, lambda ledger: {
            key: list(rows) for key, rows in found.items()})
    for kind in ('problems', 'unverified', 'supported'):
        answers = every_part(srv.citation_rows, token, kind=kind)
        assert len(answers) > 1 and answers[0]['count'] == 120
        for name, rows in found.items():
            assert [row for one in answers for row in one[name]] == rows


def test_a_citation_batch_claims_only_the_rows_it_hands_over(tmp_path, monkeypatch):
    ledger = citation_ledger.Ledger(tmp_path)
    ledger.append({'row_id': 'ref-1', 'kind': 'reference', 'reference_id': 'ref-1'})
    for number in range(25):
        ledger.append({'row_id': f'use-{number:02d}', 'kind': 'use', 'reference_id': 'ref-1',
                       'document': 'paper.md', 'line': number + 1, 'sentence_index': 0,
                       'sentence': SENTENCE, 'marker': '[1]'})
    monkeypatch.setattr(citation_ledger, 'source_window',
                        lambda reference, sentence: {'source_text': SENTENCE * 40})
    handed = []
    while True:
        rows = fits(citation_ledger.batch(ledger, f'cite-{len(handed)}', size=25))
        if not rows:
            break
        assert len(rows) < 25
        handed += [row['row_id'] for row in rows]
    assert handed == [f'use-{number:02d}' for number in range(25)]


def test_the_code_of_a_large_repository_fits_whatever_is_asked_of_it(tmp_path):
    source = tmp_path / 'code'
    for number in range(300):
        where = source / f'a_folder_with_a_long_name_{number % 40}' / f'module_{number:03d}.py'
        where.parent.mkdir(parents=True, exist_ok=True)
        where.write_text('VALUE = 1  # ' + 'x' * 900 + '\n', encoding='utf-8')
        where.with_suffix('.csv').write_text('a,b\n1,2\n', encoding='utf-8')
    (source / 'long.py').write_text(''.join(
        f'LINE_{number} = "{"y" * 180}"\n' for number in range(900)), encoding='utf-8')
    code_source.snapshot(str(source), tmp_path / 'snapshot')
    desk = code_source.CodeDesk(tmp_path / 'snapshot')

    first = fits(desk.list_code())
    answers = [first] + [fits(desk.list_code(part=part)) for part in range(2, first['parts'] + 1)]
    listed = [row['path'] for one in answers for row in one['files']]
    assert len(answers) > 1 and len(listed) == len(set(listed)) == first['count']

    whole = fits(desk.read_code('long.py'))
    texts = [whole['text']] + [fits(desk.read_code('long.py', part=part))['text']
                               for part in range(2, whole['of'] + 1)]
    assert len('\n'.join(texts).split('\n')) == 900

    found = fits(desk.search_code('VALUE'))
    assert found['count'] == len(found['matches']) and not found['complete']


def test_the_reader_is_told_what_is_left_of_a_long_paper_in_one_answer():
    pieces = [{'piece_id': f'p{number:04d}', 'kind': 'table', 'page': number // 4 + 1,
               'section': 'Supplementary results and further comparisons',
               'text': '| a | b |\n' * 60} for number in range(1200)]
    draft = {'documents': {'paper.md': pieces}, 'page_count': 300}
    left = fits(reader.left_to_do(draft))
    full = reader.outstanding(draft)
    for name, more in left['not_listed'].items():
        assert len(left[name]) + more == len(full[name])
    parts = reader.draft_parts(pieces)
    for rows in parts:
        # Beside the rows, `read_draft` answers with what is left to do.
        fits({'pieces': rows, 'outstanding': left})
    assert [row['piece'] for rows in parts for row in rows] == [
        piece['piece_id'] for piece in pieces]


def test_a_densely_linked_line_of_the_result_map_says_what_it_left_out():
    nodes = [{'document': 'paper.md', 'line': number, 'declares': [], 'references': ['Table 1'],
              'text': SENTENCE * 20, 'numbers': []} for number in range(1, 301)]
    edges = [{'document': 'paper.md', 'from': number, 'to': [
        {'document': 'paper.md', 'line': other} for other in range(1, 20)], 'reference': 'Table 1'}
        for number in range(1, 301)] * 3
    checks = [{'document': 'paper.md', 'lines': [1, 2], 'note': SENTENCE} for _ in range(300)]
    mapping = {'nodes': nodes, 'edges': edges, 'checks': checks, 'coverage': {},
               'limitation': 'A map and not a reading.'}
    view = fits(result_map.inspect_results(mapping))
    assert view['edges_omitted_from_view'] and view['checks_omitted_from_view']
