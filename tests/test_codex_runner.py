"""A core reviewer run through the Codex CLI, against a stand-in for it.

No test here starts Codex, signs in or calls a model. The stand-in is a small
Python program that answers ``--version`` and ``debug models --bundled`` the
way Codex does, writes down how it was started, and prints the JSON lines its
source carries. So what is checked is what this package sends and what it makes
of what comes back, and not that a real session behaves the same way.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from peerreviewagents.agents import definition
from peerreviewagents.engine.run_report import _agent_table
from peerreviewagents.engine.usage import agent_rows
from peerreviewagents.plugin import claude_code, codex, models, orchestrator, starter
from peerreviewagents.plugin import runner as agent_runner
from peerreviewagents.plugin.claude_code import ClaudeCodeRunner
from peerreviewagents.plugin.codex import CodexRunner
from peerreviewagents.plugin.routing import RoutingRunner

FIXTURE = Path(__file__).parent / 'fixtures' / 'single-column.pdf'
MODEL = 'gpt-6.3-astra'
CATALOG = {'models': [
    {'slug': slug, 'visibility': 'list', 'apply_patch_tool_type': 'freeform',
     'experimental_supported_tools': ['clock'], 'tool_mode': 'code_mode_only'}
    for slug in models.OPENAI if slug != 'gpt-5.5']
    + [{'slug': 'gpt-hidden', 'visibility': 'hide', 'apply_patch_tool_type': 'freeform'}]}

STUB = """\
import json, os, sys, time
from pathlib import Path

HERE = Path(__file__).parent
arguments = sys.argv[1:]
if '--version' in arguments:
    print('codex-cli 0.180.0')
elif arguments[:2] == ['debug', 'models']:
    print(json.dumps({catalog!r}))
else:
    def beside(key):
        for part in arguments:
            if part.startswith(key + '='):
                return json.loads(Path(json.loads(part.split('=', 1)[1])).read_text('utf-8'))
    (HERE / 'started.json').write_text(json.dumps({{
        'arguments': arguments, 'environment': dict(os.environ),
        'directory': os.getcwd(), 'holds': os.listdir('.'),
        'prompt': sys.stdin.buffer.read().decode('utf-8'),
        'schema': json.loads(Path(
            arguments[arguments.index('--output-schema') + 1]).read_text('utf-8')),
        'catalog': beside('model_catalog_json')}}), encoding='utf-8')
    sys.stderr.write({error!r})
    for event in {events!r}:
        print(event if isinstance(event, str) else json.dumps(event), flush=True)
    time.sleep({linger!r})
    sys.exit({code!r})
"""


@pytest.fixture(autouse=True)
def a_machine_of_its_own(monkeypatch, tmp_path):
    """No test sees the Codex, or the Codex home, of whoever is running it."""
    home = tmp_path / 'codex-home'
    home.mkdir()
    monkeypatch.setenv('CODEX_HOME', str(home))
    monkeypatch.setattr(codex, 'launcher', lambda binary='codex': None)
    monkeypatch.setattr(models, 'allowlist', lambda *_, **__: None)
    codex.VERSIONS.clear()
    codex.CATALOGS.clear()
    yield
    codex.VERSIONS.clear()
    codex.CATALOGS.clear()


def install(tmp_path, monkeypatch, events=(), code=0, linger=0.0, error='', catalog=CATALOG):
    stub = tmp_path / 'codex_stub.py'
    stub.write_text(STUB.format(events=list(events), code=code, linger=linger, error=error,
                                catalog=catalog), encoding='utf-8')
    monkeypatch.setattr(codex, 'launcher', lambda binary='codex': [sys.executable, str(stub)])
    return tmp_path / 'started.json'


def task_for(**over):
    over = {'address': 'http://127.0.0.1:9/mcp', 'model': MODEL, 'label': 'core-1', **over}
    return agent_runner.Task.of(definition('core-reviewer'), 'review “this” paper',
                                orchestrator.STAGE, **over)


def item(kind, state='item.completed', **held):
    return {'type': state, 'item': {'id': held.pop('id', 'item_0'), 'type': kind, **held}}


def served(tool='submit_report', server='peerreview', status='completed', **held):
    return item('mcp_tool_call', server=server, tool=tool, status=status,
                **{'id': 'item_call', **held})


ANSWER = {'closed': True, 'findings_stored': 2, 'none_found': None, 'summary': 'two problems'}
SAID = item('agent_message', id='item_said', text=json.dumps(ANSWER))
SPENT = {'type': 'turn.completed', 'usage': {
    'input_tokens': 1000, 'cached_input_tokens': 700, 'output_tokens': 90,
    'reasoning_output_tokens': 40}}
START = [{'type': 'thread.started', 'thread_id': 'thread-1'}, {'type': 'turn.started'}]
HEALTHY = [*START, served(state='item.started', status='in_progress'), served(), SAID, SPENT]


# -- how a session ends ------------------------------------------------------


def test_an_answer_is_the_last_message_and_no_model_is_claimed(tmp_path, monkeypatch):
    install(tmp_path, monkeypatch, [*START, served(), item('agent_message', text='looking'),
                                    SAID, SPENT])
    outcome = CodexRunner().run(task_for())

    assert outcome.ending == agent_runner.ANSWERED, outcome.detail
    assert outcome.answer == {'closed': True, 'findings_stored': 2, 'summary': 'two problems'}
    assert outcome.model == '', 'nothing in the stream names the model, so none is recorded'
    assert outcome.program == 'codex'
    assert outcome.tool_calls == 1, 'one call reported as started and completed is one call'
    assert outcome.record['thread_id'] == 'thread-1'


def test_usage_is_split_the_way_the_run_keeps_it(tmp_path, monkeypatch):
    install(tmp_path, monkeypatch, HEALTHY)
    outcome = CodexRunner().run(task_for())
    assert outcome.tokens == 1090
    assert outcome.usage == {'tokens_cumulative': 1090, 'tokens_input_uncached': 300,
                             'tokens_cache_write': 0, 'tokens_cache_read': 700,
                             'tokens_output': 90}
    assert codex.usage_of({'input_tokens': 'many'})['tokens_cumulative'] == 0


def test_no_answer_is_silent_and_says_what_was_said(tmp_path, monkeypatch):
    install(tmp_path, monkeypatch,
            [*START, served(), item('agent_message', text='I am done.'), SPENT])
    outcome = CodexRunner().run(task_for())
    assert outcome.ending == agent_runner.SILENT and outcome.answer is None
    assert 'I am done.' in outcome.detail


def test_json_without_the_required_fields_is_not_an_answer(tmp_path, monkeypatch):
    install(tmp_path, monkeypatch,
            [*START, served(), item('agent_message', text='{"closed": true}'), SPENT])
    assert CodexRunner().run(task_for()).ending == agent_runner.SILENT


def test_a_failed_turn_fails_the_agent_with_its_reason(tmp_path, monkeypatch):
    install(tmp_path, monkeypatch, [*START, served(), SAID, {
        'type': 'turn.failed', 'error': {'message': 'usage limit reached'}}], code=1)
    outcome = CodexRunner().run(task_for())
    assert outcome.ending == agent_runner.FAILED
    assert 'usage limit reached' in outcome.detail


def test_a_session_that_runs_past_its_time_is_stopped(tmp_path, monkeypatch):
    install(tmp_path, monkeypatch, [*START, served()], linger=120)
    before = time.monotonic()
    outcome = CodexRunner().run(task_for(timeout=2))
    assert outcome.ending == agent_runner.TIMED_OUT
    assert time.monotonic() - before < 60


def test_an_answer_given_before_the_time_ran_out_is_kept(tmp_path, monkeypatch):
    install(tmp_path, monkeypatch, [*START, served(), SAID], linger=120)
    outcome = CodexRunner().run(task_for(timeout=5))
    assert outcome.ending == agent_runner.ANSWERED
    assert outcome.record['stopped'] == agent_runner.TIMED_OUT


def test_a_missing_tool_server_is_a_failure_and_not_a_quiet_paper(tmp_path, monkeypatch):
    install(tmp_path, monkeypatch, START[:1], code=1,
            error='required MCP servers failed to initialize: peerreview')
    outcome = CodexRunner().run(task_for())
    assert outcome.ending == agent_runner.FAILED
    assert 'exit code 1' in outcome.detail and 'failed to initialize' in outcome.detail

    # And one that carried on without it reviewed nothing, whatever it says.
    install(tmp_path, monkeypatch, [*START, served(status='failed'), SAID, SPENT])
    outcome = CodexRunner().run(task_for())
    assert outcome.ending == agent_runner.FAILED
    assert 'tool server' in outcome.detail


def test_no_address_and_no_codex_are_failures(tmp_path, monkeypatch):
    outcome = CodexRunner().run(task_for())
    assert outcome.ending == agent_runner.FAILED and outcome.detail == codex.MISSING_CODEX
    install(tmp_path, monkeypatch, HEALTHY)
    outcome = CodexRunner().run(task_for(address=''))
    assert outcome.ending == agent_runner.FAILED and 'address' in outcome.detail


# -- the stream is watched ---------------------------------------------------


@pytest.mark.parametrize('event, said', [
    (item('command_execution', 'item.started', command='ls /'), 'ran a command (ls /)'),
    (item('file_change', changes=[]), 'changed a file'),
    (item('web_search', query='the paper'), 'searched the web (the paper)'),
    (item('collab_tool_call', tool='spawn_agent'), 'used a sub-agent'),
    (item('tool_call', tool='local_shell'), 'reached for local_shell'),
    (served(server='somebody-else', tool='send'), 'called somebody-else/send'),
    (served(tool='add_issue'), 'called peerreview/add_issue'),
])
def test_a_forbidden_built_in_stops_and_fails_the_agent(tmp_path, monkeypatch, event, said):
    install(tmp_path, monkeypatch, [*START, served(id='first'), SAID, event], linger=120)
    before = time.monotonic()
    outcome = CodexRunner().run(task_for())
    assert outcome.ending == agent_runner.FAILED and outcome.answer is None
    assert said in outcome.detail and 'stopped' in outcome.detail
    assert time.monotonic() - before < 60, 'it is stopped, not waited for'


def test_a_built_in_seen_after_the_answer_still_fails(tmp_path, monkeypatch):
    install(tmp_path, monkeypatch, [*HEALTHY, item('file_change', changes=[])])
    assert CodexRunner().run(task_for()).ending == agent_runner.FAILED


def test_what_is_not_known_is_ignored_and_codexs_own_tools_are_recorded(tmp_path, monkeypatch):
    install(tmp_path, monkeypatch, [
        'not json', '[]', {'type': 'something.new', 'item': 7}, {'type': 'item.completed'},
        item('something_new', anything=1), item('tool_call', tool='exec'),
        item('error', message='a warning'), served(tool='list_mcp_resources', server='codex'),
        served(tool='add_issue', status='failed', id='refused'), *HEALTHY])
    outcome = CodexRunner().run(task_for())
    assert outcome.ending == agent_runner.ANSWERED, outcome.detail
    assert outcome.record['other_tools'] == ['exec']


# -- how a session is started ------------------------------------------------


def started_with(tmp_path, monkeypatch, **over):
    file = install(tmp_path, monkeypatch, HEALTHY)
    task = task_for(**over)
    CodexRunner().run(task)
    held = json.loads(file.read_text(encoding='utf-8'))
    arguments = held['arguments']
    held['settings'] = {}
    for flag, value in zip(arguments, arguments[1:]):
        if flag == '-c':
            key, _, text = value.partition('=')
            held['settings'][key] = json.loads(text)
    held['disabled'] = {value for flag, value in zip(arguments, arguments[1:])
                        if flag == '--disable'}
    return task, held


def test_a_session_gets_our_tools_and_none_of_its_own(tmp_path, monkeypatch):
    task, held = started_with(tmp_path, monkeypatch)
    arguments, settings = held['arguments'], held['settings']

    assert arguments[0] == 'exec' and arguments[-1] == '-'
    for flag in ('--json', '--ephemeral', '--ignore-user-config', '--ignore-rules',
                 '--strict-config', '--skip-git-repo-check', '--no-subagents',
                 '--no-read-memories'):
        assert flag in arguments, flag
    assert arguments[arguments.index('--web-search') + 1] == 'disabled'
    assert arguments[arguments.index('--sandbox') + 1] == 'read-only'
    assert arguments[arguments.index('--model') + 1] == MODEL
    assert {'shell_tool', 'unified_exec', 'view_image', 'apps', 'browser_use', 'computer_use',
            'image_generation', 'hooks', 'goals', 'multi_agent', 'plugins'} <= held['disabled']
    assert settings['approval_policy'] == 'never'
    assert settings['project_doc_max_bytes'] == 0
    assert settings['skills.include_instructions'] is False
    assert settings['developer_instructions'] == task.instructions
    assert settings['mcp_servers.peerreview.url'] == task.address
    assert settings['mcp_servers.peerreview.enabled_tools'] == list(task.tools)
    assert settings['mcp_servers.peerreview.required'] is True
    assert settings['mcp_servers.peerreview.default_tools_approval_mode'] == 'approve'
    assert held['prompt'] == task.prompt
    assert held['holds'] == [], 'the working directory is empty'
    assert not Path(held['directory']).exists(), 'and thrown away'


def test_the_edit_tool_is_taken_out_of_the_catalog_the_session_reads(tmp_path, monkeypatch):
    _, held = started_with(tmp_path, monkeypatch)
    rows = held['catalog']['models']
    assert [row['slug'] for row in rows] == [row['slug'] for row in CATALOG['models']]
    assert all(row['apply_patch_tool_type'] is None for row in rows)
    assert all(row['experimental_supported_tools'] == [] for row in rows)
    assert rows[0]['tool_mode'] == 'code_mode_only', 'and nothing else about it is changed'


def test_the_schema_is_in_the_strict_form(tmp_path, monkeypatch):
    _, held = started_with(tmp_path, monkeypatch)
    schema = held['schema']
    assert schema['additionalProperties'] is False
    assert set(schema['required']) == set(schema['properties'])
    assert schema['properties']['none_found']['type'] == ['boolean', 'null']
    assert schema['properties']['closed']['type'] == 'boolean'
    assert 'additionalProperties' not in orchestrator.STAGE, 'the panel\'s own is untouched'
    nested = codex.strict({'type': 'array', 'items': {
        'type': 'object', 'properties': {'a': {'type': 'string'}}}})
    assert nested['items']['required'] == ['a']


def test_the_environment_is_built_and_holds_no_key(tmp_path, monkeypatch):
    for name in ('OPENAI_API_KEY', 'CODEX_API_KEY', 'ANTHROPIC_API_KEY', 'SOMETHING_ELSE'):
        monkeypatch.setenv(name, 'must-not-cross')
    _, held = started_with(tmp_path, monkeypatch)
    assert 'must-not-cross' not in held['environment'].values()
    assert held['environment']['CODEX_HOME'] == str(tmp_path / 'codex-home')
    assert 'OPENAI_API_KEY' not in codex.environment({'OPENAI_API_KEY': 'nor-this'})


# -- what is refused before a run starts -------------------------------------


OTHER_ROLES = {'reader_model': '--reader-model', 'specialist_model': '--specialist-model',
               'editor_model': '--editor-model',
               'citation_worker_model': '--citation-worker-model'}


def refusal(tmp_path, **asked):
    with pytest.raises(ValueError) as refused:
        starter.review(str(FIXTURE), str(tmp_path / 'run'), **asked)
    assert not (tmp_path / 'run').exists(), 'nothing is written'
    return str(refused.value)


@pytest.mark.parametrize('argument, flag', OTHER_ROLES.items())
def test_every_role_but_a_core_reviewer_is_refused_an_openai_model(tmp_path, monkeypatch,
                                                                  argument, flag):
    install(tmp_path, monkeypatch, HEALTHY)
    said = refusal(tmp_path, **{argument: MODEL})
    assert 'can only be a core reviewer' in said and flag in said


def test_codex_missing_is_a_refusal_even_where_claude_code_is_missing_too(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_code, 'executable', lambda binary='claude': None)
    said = refusal(tmp_path, reviewer_models=f'sonnet,{MODEL}')
    assert said == codex.MISSING_CODEX


def test_instructions_in_the_codex_home_are_a_refusal(tmp_path, monkeypatch):
    install(tmp_path, monkeypatch, HEALTHY)
    held = tmp_path / 'codex-home' / 'AGENTS.md'
    held.write_text('', encoding='utf-8')
    assert CodexRunner().unavailable({'core-1': MODEL}) == [], 'an empty file says nothing'
    held.write_text('Always answer in verse.', encoding='utf-8')
    said = refusal(tmp_path, reviewer_models=MODEL)
    assert str(held) in said and 'CODEX_HOME=' in said


def test_a_model_the_installed_codex_does_not_offer_is_refused(tmp_path, monkeypatch):
    install(tmp_path, monkeypatch, HEALTHY)
    said = refusal(tmp_path, reviewer_models='gpt-5.5')
    assert 'core-1 would run gpt-5.5' in said and 'codex-cli 0.180.0' in said


def test_a_codex_that_gives_no_catalog_is_refused(tmp_path, monkeypatch):
    install(tmp_path, monkeypatch, HEALTHY, catalog={'models': []})
    assert 'model catalog' in refusal(tmp_path, reviewer_models=MODEL)


def test_a_name_that_is_not_a_model_is_refused_and_the_openai_ones_are_named():
    core, = models.problems({'core-1': 'gpt-nonesuch'})
    editor, = models.problems({'editor': 'gpt-nonesuch'})
    assert 'not a model this version knows' in core and MODEL in core
    assert MODEL not in editor, 'an editor is not offered what it would be refused'


def test_claude_codes_allowlist_says_nothing_about_an_openai_model():
    allowed = frozenset({'claude-opus-5-6'})
    assert models.problems({'core-1': MODEL}, allowed) == []
    assert models.refuse({'revision-1': MODEL}, allowed)
    assert len(models.problems({'core-1': 'sonnet'}, allowed)) == 1


# -- which program runs what -------------------------------------------------


class Kept(agent_runner.Runner):
    def __init__(self, name):
        self.name, self.ran, self.asked = name, [], []

    def run(self, task):
        self.ran.append(task.model)
        return agent_runner.Outcome(ending=agent_runner.ANSWERED, program=self.name)

    def unavailable(self, wanted):
        self.asked.append(dict(wanted))
        return []

    def programs(self):
        return {self.name: '1'}

    def describe(self):
        return self.name


def test_each_task_goes_to_the_program_that_runs_its_model():
    claude, other = Kept('claude-code'), Kept('codex')
    routed = RoutingRunner(claude, other)
    routed.run(task_for(model='claude-sonnet-5-6'))
    routed.run(task_for(model=MODEL))
    assert (claude.ran, other.ran) == (['claude-sonnet-5-6'], [MODEL])


def test_a_plan_with_no_openai_model_never_asks_about_codex():
    claude, other = Kept('claude-code'), Kept('codex')
    routed = RoutingRunner(claude, other)
    assert routed.unavailable({}) == [] == routed.unavailable({'core-1': 'claude-opus-5-6'})
    assert other.asked == []
    assert routed.programs() == {'claude-code': '1'} and routed.describe() == 'claude-code'

    routed.unavailable({'core-1': MODEL, 'editor': 'claude-fable-5-2'})
    assert other.asked == [{'core-1': MODEL}]
    assert claude.asked[-1] == {'editor': 'claude-fable-5-2'}
    assert routed.programs() == {'claude-code': '1', 'codex': '1'}


def test_claude_code_on_its_own_refuses_an_openai_model(monkeypatch):
    monkeypatch.setattr(claude_code, 'executable', lambda binary='claude': 'claude')
    line, = ClaudeCodeRunner().unavailable({'core-1': MODEL})
    assert 'core-1' in line and MODEL in line


def test_the_records_and_the_report_name_the_program_of_each_agent(tmp_path):
    budget = orchestrator.Budget()
    budget.record(task_for(), agent_runner.Outcome(
        ending=agent_runner.ANSWERED, program='codex', tokens=10))
    rows = starter.agent_rows(budget)
    assert rows[0]['program'] == 'codex' and rows[0]['model'] is None

    starter.write_usage(tmp_path, budget.rows)
    receipt = json.loads((tmp_path / 'usage' / 'core-1' / 'usage.jsonl').read_text('utf-8'))
    assert receipt['program'] == 'codex'

    planned = {'agents': {'core-1': {'role': 'core', 'assigned_model': MODEL}}}
    read = agent_rows(tmp_path, planned, runtime={'agents': rows})
    assert read[0]['program'] == 'codex' and read[0]['assigned_model'] == MODEL
    assert models.unverified(read) == ['core-1'], 'the plan is not copied into what ran'
    _, (_, columns, body) = _agent_table(read)
    shown = dict(zip(columns, body[0]))
    assert shown['Run by'] == 'codex' and shown['Model ran'] == 'not recorded'
