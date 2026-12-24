"""The model a run records is the one its sessions were seen running.

Whole runs through the orchestrator with a script in every seat. ``ran_as=`` is
what stands in for the CLI's own account of the model, which is the only account
a run takes: nothing here starts Claude Code and no model is run.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_scripted_panel import REVIEW_SCRIPTS

from peerreviewagents.plugin import models as model_plan
from peerreviewagents.plugin import server as srv
from peerreviewagents.plugin import starter
from peerreviewagents.plugin.runner import ScriptedRunner
from peerreviewagents.runs import read_fix_check, read_run
from peerreviewagents.scripted import scripted_fix_check, scripted_review

FIXTURE = Path(__file__).resolve().parent / 'fixtures' / 'single-column.pdf'
OLDER = 'claude-sonnet-5-5'
FULL_IDS = set(model_plan.ALIASES.values())


@pytest.fixture(autouse=True)
def one_run_per_test():
    srv.STATE['run'] = None
    yield
    srv.STATE['run'] = None


def test_every_stage_is_started_with_a_full_id_and_recorded_as_what_answered(tmp_path):
    asked = {}

    def answers(task):
        asked[task.label] = task.model
        return task.model

    runner = ScriptedRunner(REVIEW_SCRIPTS, ran_as=answers)
    summary = starter.review(str(FIXTURE), str(tmp_path / 'run'), reviewers=2,
                             arm='reviewers-only', runner=runner)
    assert summary['status'] == 'complete', summary
    assert set(asked) == {'reader', 'core-1', 'core-2', 'editor'}
    assert set(asked.values()) <= FULL_IDS, 'never a family alias'
    reading = read_run(summary['review'])
    seen = {row['slot']: row['model'] for row in reading['agents'] if row['slot'] != 'recorder'}
    assert seen == asked
    assert reading['identity']['models_unverified'] == []


def test_the_specialists_and_the_workers_are_planned_with_full_ids(tmp_path):
    scripted_review(FIXTURE, tmp_path / 'run', arm='full-two-track', offline=True)
    rows = [row for row in read_run(tmp_path / 'run')['agents'] if row['slot'] != 'recorder']
    assert {'reader', 'core-1', 'editor', 'spec-stats', 'spec-citations'} <= {
        row['slot'] for row in rows}
    assert {row['assigned_model'] for row in rows} <= FULL_IDS


def test_the_reader_is_recorded_as_the_version_that_read_the_paper(tmp_path):
    """The manifest carries both, and a sibling version is not a clean run."""
    scripted_review(FIXTURE, tmp_path / 'run', ran_as={'reader': OLDER})
    reading = read_run(tmp_path / 'run')
    manuscript = reading['manuscript']
    assert manuscript['reader_model'] == OLDER
    assert manuscript['reader_model_assigned'] == model_plan.DEFAULT_READER_MODEL
    held = json.loads((Path(manuscript['folder']) / 'manifest.json').read_text(encoding='utf-8'))
    assert held['ai_read']['reader_model'] == OLDER
    assert reading['publishable'] is False
    named = [line for line in reading['problems'] if line.startswith('reader ')]
    assert len(named) == 1 and OLDER in named[0]
    assert named[0] in reading['not_publishable_reasons']


def test_a_session_that_names_no_model_leaves_an_unknown_not_the_plan(tmp_path):
    scripted_review(FIXTURE, tmp_path / 'run', ran_as={'core-1': '', 'reader': ''})
    reading = read_run(tmp_path / 'run')
    row = next(one for one in reading['agents'] if one['slot'] == 'core-1')
    assert not row['model'] and row['assigned_model']
    assert not reading['manuscript']['reader_model']
    assert {'core-1', 'reader'} <= set(reading['identity']['models_unverified'])
    assert not [line for line in reading['problems'] if 'was assigned' in line]
    filed = next((tmp_path / 'run').rglob('core-1/report.json'))
    assert json.loads(filed.read_text(encoding='utf-8'))['model'] is None


def test_a_wrong_first_attempt_is_still_reported_after_a_clean_retry(tmp_path):
    """The first attempt wrote into this run too, whichever one closed the slot."""
    attempts = []

    def silent_once(tools, task):
        attempts.append(task.label)
        return None if len(attempts) == 1 else REVIEW_SCRIPTS['core-reviewer'](tools, task)

    def answers(task):
        first = task.label.startswith('core-1') and len(attempts) == 0
        return OLDER if first else task.model

    runner = ScriptedRunner({**REVIEW_SCRIPTS, 'core-reviewer': silent_once}, ran_as=answers)
    summary = starter.review(str(FIXTURE), str(tmp_path / 'run'), reviewers=1,
                             arm='reviewers-only', runner=runner)
    assert summary['status'] == 'complete', summary
    assert len(attempts) == 2
    reading = read_run(summary['review'])
    row = next(one for one in reading['agents'] if one['slot'] == 'core-1')
    assert row['model'] == OLDER
    assert reading['publishable'] is False
    assert any(line.startswith('core-1 ') for line in reading['not_publishable_reasons'])


def test_a_fix_check_that_ran_another_version_says_so(tmp_path):
    rows = [{'id': 'i01', 'statement': 'The draft says something it cannot show.',
             'severity': 'major', 'evidence': [{'quote': 'the old sentence'}]}]
    scripted_fix_check(FIXTURE, tmp_path / 'run', rows, ran_as={'fix-1': OLDER})
    held = read_fix_check(tmp_path / 'run')
    assert len([line for line in held['file_problems'] if OLDER in line]) == 1, held
