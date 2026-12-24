"""What a core reviewer says it covered: checked, stored, shown, and nothing more.

The record is six rows that arrive with ``submit_report``. These tests hold the
server to what it can check (every area once, quotes that are in the manuscript)
and to what it must not do with the answer: spend a tool call on it, ask for a
finding because of it, or hand it to the editor. No model is run.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from manuscripts import COVERAGE

from peerreviewagents import agents as agent_pack
from peerreviewagents.engine import coverage
from peerreviewagents.plugin import orchestrator
from peerreviewagents.plugin import server as srv
from peerreviewagents.scripted import ReviewRefused, scripted_review

FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'single-column.pdf'


@pytest.fixture(autouse=True)
def one_run_per_test():
    srv.STATE['run'] = None
    yield
    srv.STATE['run'] = None


def rows(**changed):
    """Six acceptable rows, with one or more areas changed."""
    held = copy.deepcopy(COVERAGE)
    for row in held:
        row.update(changed.get(row['area'], {}))
    return held


def core(act, tmp_path, **options):
    """One review whose core reviewer runs *act* before it closes its slot."""
    def reviewer(slot):
        slot.whole_paper()
        act(slot)
    return scripted_review(FIXTURE, tmp_path / 'run', {'core': reviewer}, **options)


def refused(slot, record):
    """What the server answered a closing report carrying *record*."""
    with pytest.raises(ReviewRefused) as caught:
        slot.submit_report('Read.', none_found=True, coverage=record)
    return caught.value.answer


def held(folder, pattern):
    return [json.loads(path.read_text()) for path in sorted(Path(folder).rglob(pattern))]


# What the server refuses

def test_every_wrong_row_is_named_in_one_refusal_and_nothing_is_stored(tmp_path):
    said = {}

    def act(slot):
        wrong = rows(claims={'status': 'examined'},
                     measurement={'status': 'passed'},
                     interventions={'reason': ' '},
                     replication={'reason': 'x' * (coverage.REASON_LIMIT + 1)})[:-1]
        wrong += [dict(wrong[1]), {'area': 'novelty', 'status': 'examined', 'reason': 'New.'}]
        said['refused'] = refused(slot, wrong)
        said['report'] = srv.current().agents['core-1'].report
        said['closed'] = slot.submit_report('Read.', none_found=True, coverage=rows())

    core(act, tmp_path)
    problems = said['refused']['problems']
    for expected in ('claims: an examined area', 'measurement: status is one of',
                     'interventions: give a short reason', 'replication: the reason is',
                     'comparators: answered more than once', 'names no area',
                     'no row for: consistency'):
        assert sum(expected in problem for problem in problems) == 1, (expected, problems)
        assert expected in said['refused']['request_rejected']
    assert not said['report'], 'a refused report closes nothing'
    assert said['closed']['closed']


@pytest.mark.parametrize('given', [None, {}, 'all six', []])
def test_a_core_report_without_a_record_is_refused(tmp_path, given):
    said = {}

    def act(slot):
        said['refused'] = refused(slot, given)
        slot.submit_report('Read.', none_found=True, coverage=rows())

    core(act, tmp_path)
    assert 'claims, comparators' in said['refused']['request_rejected']


def test_a_quote_is_held_to_the_matcher_findings_use(tmp_path):
    said = {}

    def act(slot):
        line, quote = slot.anchor()
        evidence = [{'quote': 'A sentence this manuscript does not contain anywhere.'}]
        wrong = rows(claims={'status': 'examined', 'evidence': evidence})
        said['misquoted'] = refused(slot, wrong)
        many = rows(claims={'status': 'examined', 'evidence': [quote] * 4})
        said['many'] = refused(slot, many)
        # A quote alone is enough: the server finds the line, as it does for a finding.
        right = rows(claims={'status': 'examined', 'evidence': [quote]})
        said['closed'] = slot.submit_report('Read.', none_found=True, coverage=right)
        said['line'], said['quote'] = line, quote

    review = core(act, tmp_path)
    assert said['misquoted']['problems'][0].startswith('claims: ')
    assert 'at most 3 quotes' in said['many']['request_rejected']
    assert said['closed']['closed']
    (stored,) = held(review.read()['review'], 'core-1/report.json')
    (place,) = stored['coverage'][0]['evidence']
    assert place['line'] == said['line'] and said['quote'] in place['quote']


# What becomes of it

def test_the_record_costs_no_tool_call_and_asks_for_no_finding(tmp_path):
    said = {}

    def act(slot):
        agent = srv.current().agents['core-1']
        before = agent.calls
        found = slot.coverage()
        said['closed'] = slot.submit_report('Sound.', none_found=True, coverage=found)
        said['spent'] = agent.calls - before

    core(act, tmp_path)
    assert said['closed']['closed'] and said['closed']['none_found'] is True
    assert said['spent'] == 0


def test_it_is_stored_and_shown_and_not_handed_to_the_editor(tmp_path):
    review = core(lambda slot: slot.submit_report('Sound.', none_found=True,
                                                  coverage=slot.coverage()), tmp_path)
    reports = review.slot('editor').last('list_findings')['reports']
    folder = Path(review.read()['review'])
    (stored,) = held(folder, 'core-1/report.json')
    (package,) = held(folder, 'reviewer-1/findings.json')
    assert [row['area'] for row in stored['coverage']] == list(coverage.AREAS)
    assert package['coverage'] == stored['coverage']
    assert reports and all('coverage' not in report for report in reports)
    page = (folder / 'REVIEW.md').read_text()
    assert coverage.NOTICE in page
    assert all(f'| {area} |' in page for area in coverage.AREAS)


def test_no_other_slot_needs_one_and_none_is_kept_from_one(tmp_path):
    def editor(slot):
        slot.whole_paper()
        slot.all_findings()
        slot.submit_editor(summary='Nothing to raise.', significance='Would matter.',
                           strength_of_evidence='Supported.', verdict_reasoning='It holds.')
        assert slot.coverage() is None
        assert slot.submit_report('Nothing to pool.', coverage='anything')['closed']

    def reviewer(slot):
        slot.whole_paper()
        slot.submit_report('Sound.', none_found=True, coverage=slot.coverage())

    review = scripted_review(FIXTURE, tmp_path / 'run', {'core': reviewer, 'editor': editor})
    (stored,) = held(review.read()['review'], 'editor/report.json')
    assert 'coverage' not in stored


# What the reviewer is told

def test_the_reviewer_is_told_every_area_and_every_status():
    text = agent_pack.definition('core-reviewer').instructions
    for word in coverage.AREAS + coverage.STATUSES:
        assert f'`{word}`' in text, word
    assert 'defend beat eight' not in text
    for slot in ('core-1', 'revision-1'):
        assert 'coverage' in orchestrator.reclose_prompt(slot, 'code')
    assert 'coverage' not in orchestrator.reclose_prompt('spec-stats', 'code')
