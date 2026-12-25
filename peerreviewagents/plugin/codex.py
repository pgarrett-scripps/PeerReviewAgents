"""Running one core reviewer as a headless Codex CLI session.

Optional, and only for the core reviewers: ``--reviewer-models`` may name an
OpenAI model, and each reviewer that has one is run here instead of in Claude
Code. Every other role is refused one at start-up — see
:func:`peerreviewagents.plugin.models.problems`.

**This has not been checked against a live model.** Everything below was
settled from ``codex --help``, the published config reference, the source of
the 0.180.0 release and offline runs of ``codex debug prompt-input``, which
prints what a session would send without sending it. The flags and the feature
names are the ones 0.180.0 takes; another version that does not know one of
them refuses to start, and the agent fails with that line.

What confines a session:

* ``--ignore-user-config`` and ``--ignore-rules``: the owner's ``config.toml``
  and rule files are not read. ``--strict-config``: a key this version does not
  know is an error and not something quietly dropped.
* No shell, no image viewer, no browser, apps, plugins, hooks, goals or
  memories: every feature in :data:`DISABLED` is turned off. Web search is
  disabled, sub-agents are off with ``--no-subagents`` (turning the
  ``multi_agent`` features off is *not* enough on the newer models), and the
  sandbox is read-only with nobody to ask for more.
* **No ``apply_patch``.** No config key removes it by name, but it is offered
  because the model catalog says so, and ``model_catalog_json`` replaces that
  catalog. So each session is given the installed Codex's own bundled catalog
  with the edit tool and the experimental tools taken out: see
  :func:`without_tools`.
* The working directory is empty and thrown away, and ``project_doc_max_bytes``
  is 0. That does not stop Codex reading ``AGENTS.md`` from its own home
  folder, and nothing found does, so a home that holds one is refused before
  the run starts: see :func:`home_instructions`.
* The environment is built, with no API key in it: a session can only be the
  ChatGPT login under ``CODEX_HOME``.

What a session is left with is our tool server, Codex's own ``exec`` and
``wait`` (a JavaScript scratchpad with no files, processes or network, through
which the newer models call every tool) and three readers of MCP resources,
which our server has none of.

**The stream is watched as the second line, and watching is not preventing.**
A command, a file change, a web search, a sub-agent or a call to another server
showing up in the stream stops the agent and fails it. It has started by then,
and Codex reports a file change only once it has been made or refused.

Four things a Claude Code session tells us that this one does not:

* **Which model ran.** No event names it, so ``Outcome.model`` is always empty
  and the run reports that slot as unverified. The model asked for is never
  written there.
* **What it spent, until the end.** Usage comes with ``turn.completed``, so the
  token ceiling cannot stop a session part-way. The timeout is what bounds one.
* **Whether the tool server came up.** The server is marked ``required``, which
  is documented to stop a session that cannot reach it. An answer from a
  session that never called it is refused here as well.
* **A turn cap.** Codex has no flag for one, so ``Task.max_turns`` is not
  enforced.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from ..names import TOKEN_FIELDS
from .claude_code import GRACE, INHERITED, TICK, drain, end, events_of, keep, pump
from .runner import ANSWERED, FAILED, SILENT, TIMED_OUT, Outcome, Runner

BINARY = 'codex'
PROGRAM = 'codex'
#: The name our tool server is configured under.
SERVER = 'peerreview'
MISSING_CODEX = ('codex is not installed or not on this PATH, and it is what runs an OpenAI '
                 'model: install the Codex CLI and check that `codex --version` runs in this '
                 'shell, or change the model with --reviewer-models (no model was run)')
#: Everything that would put a tool, an instruction or another agent into the
#: session. The names are 0.180.0's own (``codex features list``).
#: ``code_mode_host`` is not here: the newer models call every tool through it.
DISABLED = (
    'shell_tool', 'unified_exec', 'unified_exec_tty', 'shell_snapshot', 'view_image',
    'image_generation', 'apps', 'browser_use', 'browser_use_external',
    'browser_use_full_cdp_access', 'in_app_browser', 'computer_use', 'hooks', 'goals',
    'defer_goal_tools', 'plugins', 'remote_plugin', 'plugin_sharing', 'multi_agent',
    'multi_agent_v2', 'sleep_tool', 'tool_suggest', 'skill_mcp_dependency_install',
    'workspace_dependencies', 'model_catalog_lookup', 'model_catalog_in_context',
    'auth_elicitation', 'tool_call_mcp_elicitation', 'external_agent_memory_import',
    'in_app_chat', 'in_app_local_automation', 'memories')
#: Seconds the tool server has to answer its first call, and any later one. A
#: literature search waits on public indexes, so the documented 60 is too short.
SERVER_STARTUP, SERVER_CALL = 30, 300
#: Item types that are a built-in at work, and what each is called when it
#: stops an agent.
FORBIDDEN_ITEMS = {'command_execution': 'ran a command', 'file_change': 'changed a file',
                   'web_search': 'searched the web', 'collab_tool_call': 'used a sub-agent',
                   'sub_agent_activity': 'used a sub-agent'}
#: The same built-ins where the stream only names the tool.
FORBIDDEN_TOOLS = frozenset({
    'apply_patch', 'shell', 'shell_command', 'local_shell', 'exec_command', 'write_stdin',
    'view_image', 'image_generation', 'web_search', 'spawn_agent'})
#: Codex's own readers of MCP resources, reported as calls to a server.
RESOURCE_READERS = frozenset({'list_mcp_resources', 'list_mcp_resource_templates',
                              'read_mcp_resource'})
#: Files Codex reads from its own home whatever the settings say.
HOME_INSTRUCTIONS = ('AGENTS.override.md', 'AGENTS.md')
VERSIONS, CATALOGS = {}, {}


def launcher(binary=BINARY):
    """The command that starts Codex, as a list, or ``None`` when it is not here."""
    found = shutil.which(binary)
    return [found] if found else None


def environment(extra=None):
    """The environment one session runs in, built rather than inherited.

    The same short list a Claude Code session gets, plus ``CODEX_HOME``, which
    is where the login is. ``OPENAI_API_KEY`` and ``CODEX_API_KEY`` are on
    neither list and are taken out by name as well.
    """
    built = {key: os.environ[key] for key in (*INHERITED, 'CODEX_HOME') if os.environ.get(key)}
    built.update({'PEERREVIEW_PLUGIN_RUN': '1', 'TERM': 'dumb', 'CI': '1'})
    built.update(extra or {})
    for key in ('OPENAI_API_KEY', 'CODEX_API_KEY'):
        built.pop(key, None)
    return built


def asked(arguments, binary=BINARY):
    """What one offline ``codex`` command prints, or ``''``.

    Run under an empty home, so the answer is the program's and not the
    owner's settings'.
    """
    start = launcher(binary)
    if not start:
        return ''
    with tempfile.TemporaryDirectory(prefix='peerreview-codex-') as home:
        try:
            done = subprocess.run([*start, *arguments], capture_output=True, text=True,
                                  timeout=60, encoding='utf-8', errors='replace', cwd=home,
                                  env=environment({'CODEX_HOME': home}),
                                  stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return ''
    return done.stdout if done.returncode == 0 else ''


def version(binary=BINARY):
    """``codex --version``'s first line, or ``None``. Asked once per process."""
    if binary not in VERSIONS:
        lines = asked(['--version'], binary).strip().splitlines()
        VERSIONS[binary] = lines[0][:120] if lines else None
    return VERSIONS[binary]


def catalog(binary=BINARY):
    """The model catalog built into this Codex, or ``None`` when it gives none."""
    if binary not in CATALOGS:
        held = events_of(asked(['debug', 'models', '--bundled'], binary)) or {}
        rows = held.get('models')
        CATALOGS[binary] = held if rows and isinstance(rows, list) else None
    return CATALOGS[binary]


def offered(held):
    """The ids a catalog offers a person to choose from."""
    return {row.get('slug') for row in (held or {}).get('models') or ()
            if isinstance(row, dict) and row.get('visibility') == 'list'}


def without_tools(held):
    """The same catalog with ``apply_patch`` and the experimental tools taken out."""
    return {**held, 'models': [
        {**row, 'apply_patch_tool_type': None, 'experimental_supported_tools': []}
        for row in held['models'] if isinstance(row, dict)]}


def home_instructions():
    """The instruction files Codex would read from its own home, by path.

    ``project_doc_max_bytes=0`` and ``--ignore-user-config`` both leave these
    in, so a reviewer would read the owner's instructions beside ours. Only
    whether each is there and holds anything is asked; none is opened.
    """
    home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    found = []
    for name in HOME_INSTRUCTIONS:
        try:
            if (home / name).stat().st_size:
                found.append(str(home / name))
        except OSError:
            continue
    return found


def strict(schema):
    """An answer schema in the form Codex sends it, which is OpenAI's strict one.

    Strict mode wants every property required and no others allowed, so a field
    that was optional may be null instead: :func:`answer_of` drops it again.
    """
    if schema.get('type') == 'array' and isinstance(schema.get('items'), dict):
        return {**schema, 'items': strict(schema['items'])}
    if schema.get('type') != 'object':
        return schema
    needed = schema.get('required') or ()
    fields = {}
    for name, field in (schema.get('properties') or {}).items():
        field = strict(field)
        if name not in needed:
            field = {**field, 'type': [field['type'], 'null']}
        fields[name] = field
    return {**schema, 'properties': fields, 'required': list(fields),
            'additionalProperties': False}


def answer_of(text, schema):
    """An agent message as the final answer, or ``None`` where it is not one."""
    held = events_of(text)
    if held is None or any(held.get(name) is None for name in schema.get('required') or ()):
        return None
    return {name: value for name, value in held.items() if value is not None}


def usage_of(usage):
    """One ``turn.completed`` usage block in the units the run keeps.

    ASSUMPTION: the documentation shows these numbers and does not say which
    contain which. They are read here the way OpenAI's API reports usage:
    ``cached_input_tokens`` and ``cache_write_input_tokens`` are part of
    ``input_tokens``, and ``reasoning_output_tokens`` is part of
    ``output_tokens``. If that is wrong the total here is too low.
    """
    held = usage if isinstance(usage, dict) else {}

    def number(key):
        value = held.get(key)
        return max(0, int(value)) if isinstance(value, (int, float)) else 0

    whole, output = number('input_tokens'), number('output_tokens')
    read = min(number('cached_input_tokens'), whole)
    # In the stream's source and absent from the documented sample.
    wrote = min(number('cache_write_input_tokens'), whole - read)
    return dict(zip(TOKEN_FIELDS[:5], (whole + output, whole - read - wrote, wrote, read,
                                       output)))


def setting(key, value):
    """One ``-c key=value``. A JSON string or list is also a TOML one."""
    return ['-c', f'{key}={json.dumps(value)}']


class CodexRunner(Runner):
    """Runs each agent as its own headless Codex session."""

    remote = True

    def __init__(self, binary=BINARY, keep_events=False):
        self.binary = binary
        self.keep_events = keep_events
        self.events_root = None

    def unavailable(self, models):
        """Why these models cannot be run by the Codex on this machine.

        Nothing here asks about the login: finding out would mean reading its
        file or starting a session, so a login that has expired, or may not run
        a model, is found by the first agent and is that agent's failure.
        """
        start = launcher(self.binary)
        if not start:
            return [MISSING_CODEX]
        if start[0].lower().endswith(('.cmd', '.bat')):
            return [f'{start[0]} is a batch file, which cannot carry a reviewer\'s instructions '
                    'to Codex: put the native codex.exe on this PATH (no model was run)']
        lines = [f'{path} would be read by every OpenAI reviewer and no setting turns it off: '
                 'move it away, or sign in under a separate folder with '
                 '`CODEX_HOME=<folder> codex login` and run this with the same CODEX_HOME '
                 '(no model was run)' for path in home_instructions()]
        held = catalog(self.binary)
        if held is None:
            return [*lines, 'this Codex would not print its model catalog '
                            '(`codex debug models --bundled`), and a reviewer is not started '
                            'without one (no model was run)']
        there = offered(held)
        return lines + [
            f'{slot} would run {model}, which the installed Codex ({version(self.binary)}) does '
            'not offer; change it with --reviewer-models (no model was run)'
            for slot, model in models.items() if model not in there]

    def programs(self):
        return {PROGRAM: version(self.binary)}

    def describe(self):
        return f'codex {version(self.binary) or "(version unknown)"}'

    # -- running one agent -----------------------------------------------

    def command(self, task, folder):
        """The whole command line. The prompt goes in on standard input.

        *folder* is this session's own: ``work`` is the empty directory it runs
        in, and the schema and the catalog sit beside that and not in it.
        """
        folder = Path(folder)
        schema, listed = folder / 'schema.json', folder / 'models.json'
        schema.write_text(json.dumps(strict(task.schema)), encoding='utf-8')
        listed.write_text(json.dumps(without_tools(catalog(self.binary))), encoding='utf-8')
        server = f'mcp_servers.{SERVER}'
        return [
            *launcher(self.binary), 'exec', '--json', '--ephemeral',
            '--ignore-user-config', '--ignore-rules', '--strict-config',
            '--skip-git-repo-check', '--no-subagents', '--no-read-memories',
            '--web-search', 'disabled', '--sandbox', 'read-only', '--color', 'never',
            '-C', str(folder / 'work'),
            '--model', task.model, '--effort', task.effort,
            '--output-schema', str(schema),
            *(part for name in DISABLED for part in ('--disable', name)),
            *setting('approval_policy', 'never'),
            *setting('project_doc_max_bytes', 0),
            *setting('skills.include_instructions', False),
            *setting('model_catalog_json', str(listed)),
            *setting('developer_instructions', task.instructions),
            *setting(f'{server}.url', task.address),
            *setting(f'{server}.enabled_tools', list(task.tools)),
            *setting(f'{server}.required', True),
            *setting(f'{server}.default_tools_approval_mode', 'approve'),
            *setting(f'{server}.startup_timeout_sec', SERVER_STARTUP),
            *setting(f'{server}.tool_timeout_sec', SERVER_CALL),
            '-',
        ]

    def run(self, task):
        wrong = ('no tool server address was given to this agent' if not task.address else
                 MISSING_CODEX if not launcher(self.binary) else
                 '' if catalog(self.binary) else 'this Codex would not print its model catalog')
        if wrong:
            return Outcome(ending=FAILED, detail=wrong, program=PROGRAM)
        folder = tempfile.mkdtemp(prefix='peerreview-agent-')
        try:
            return self._session(task, Path(folder))
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def _session(self, task, folder):
        (folder / 'work').mkdir()
        command = self.command(task, folder)
        prompt = folder / 'prompt.txt'
        prompt.write_text(task.prompt, encoding='utf-8')
        started = time.monotonic()
        deadline = started + float(task.timeout) if task.timeout else None
        with prompt.open('rb') as said:
            child = subprocess.Popen(command, stdin=said, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, cwd=folder / 'work',
                                     env=environment(), encoding='utf-8', errors='replace',
                                     bufsize=1)
        lines, tail, events = queue.Queue(), [], []
        threading.Thread(target=pump, args=(child.stdout, lines), daemon=True).start()
        errors = threading.Thread(target=drain, args=(child.stderr, tail), daemon=True)
        errors.start()
        state = {'usage': {}, 'items': set(), 'served': set(), 'other': [], 'answer': None,
                 'last': '', 'error': '', 'failed': '', 'finished': False, 'forbidden': '',
                 'thread': None}

        def read(line):
            event = events_of(line)
            if event is not None:
                self._read(task, event, state)
                if self.keep_events:
                    events.append(event)

        late = False
        while not (late or state['forbidden']):
            try:
                line = lines.get(timeout=TICK)
            except queue.Empty:
                line = ''
            if line is None:
                break
            read(line)
            late = bool(deadline and time.monotonic() > deadline)
        if late or state['forbidden']:
            end(child)
            # What it had already said: a built-in at work must not go unseen
            # because the clock ran out with the line still waiting.
            try:
                while (line := lines.get(timeout=GRACE)) is not None:
                    read(line)
            except queue.Empty:
                pass
        else:
            try:
                child.wait(timeout=GRACE)
            except subprocess.TimeoutExpired:
                end(child)
        errors.join(timeout=GRACE)
        return self._outcome(task, state, started, tail, events, late, child.poll())

    def _read(self, task, event, state):
        """One line of the stream. An event or an item not named here is ignored."""
        kind = event.get('type')
        if kind == 'thread.started':
            state['thread'] = event.get('thread_id')
        elif kind == 'turn.completed':
            state['finished'] = True
            for name, value in usage_of(event.get('usage')).items():
                state['usage'][name] = state['usage'].get(name, 0) + value
        elif kind == 'turn.failed':
            state['failed'] = said_in(event.get('error')) or 'no reason was given'
        elif kind == 'error':
            state['error'] = said_in(event)
        elif kind in ('item.started', 'item.updated', 'item.completed'):
            item = event.get('item')
            if isinstance(item, dict):
                self._item(task, item, kind == 'item.completed', state)

    def _item(self, task, item, done, state):
        kind = item.get('type')
        if kind in FORBIDDEN_ITEMS:
            what = item.get('command') or item.get('query') or item.get('tool')
            state['forbidden'] = state['forbidden'] or (
                FORBIDDEN_ITEMS[kind] + (f' ({str(what)[:200]})' if what else ''))
        elif kind == 'tool_call':
            tool = str(item.get('tool') or '')
            if tool in FORBIDDEN_TOOLS:
                state['forbidden'] = state['forbidden'] or f'reached for {tool}'
            elif tool and tool not in state['other']:
                state['other'].append(tool)
        elif kind == 'mcp_tool_call':
            server, tool = item.get('server'), item.get('tool')
            if tool in RESOURCE_READERS:
                return
            state['items'].add(str(item.get('id') or f'anonymous-{len(state["items"])}'))
            if not done or item.get('status') == 'failed':
                # A refused call is the boundary holding, not a way round it.
                return
            if server != SERVER or tool not in task.tools:
                state['forbidden'] = state['forbidden'] or (
                    f'called {server}/{tool}, which it was not given')
            else:
                state['served'].add(tool)
        elif kind == 'agent_message' and done:
            text = str(item.get('text') or '').strip()
            state['last'] = text or state['last']
            state['answer'] = answer_of(text, task.schema) or state['answer']
        elif kind == 'error':
            state['error'] = said_in(item) or state['error']

    def _outcome(self, task, state, started, tail, events, late, code):
        record = {'thread_id': state['thread'], 'exit_code': code,
                  'other_tools': list(state['other'])}
        if self.keep_events and self.events_root:
            record['events'] = keep(self.events_root, task, events)
        answer, notes = state['answer'], []
        if state['forbidden']:
            ending = FAILED
            notes.append(f'the agent {state["forbidden"]}, which no reviewer is allowed, so it '
                         'was stopped and nothing it said is used')
        elif late and answer is None:
            ending = TIMED_OUT
        elif state['failed']:
            ending = FAILED
            notes.append(f'the turn failed: {state["failed"]}')
        elif not (late or state['finished']):
            ending = FAILED
            notes.append(f'codex ended (exit code {code}) without finishing its turn')
        elif answer is None:
            ending = SILENT
        elif not state['served']:
            ending = FAILED
            notes.append('the agent answered without one successful call to the run\'s tool '
                         'server, so it reviewed nothing')
        else:
            ending = ANSWERED
        common = {'tokens': state['usage'].get(TOKEN_FIELDS[0], 0), 'usage': state['usage'],
                  'tool_calls': len(state['items']), 'seconds': time.monotonic() - started,
                  'record': record, 'program': PROGRAM}
        # No `model`: nothing in this stream names the one that answered.
        if ending == ANSWERED:
            if late:
                record['stopped'] = TIMED_OUT
                notes.append(f'the agent answered and was then stopped: {TIMED_OUT}. '
                             'The answer it gave is this stage\'s.')
            return Outcome(ending=ANSWERED, answer=answer, detail='; '.join(notes), **common)
        if state['error'] and state['error'] != state['failed']:
            notes.append(f'codex reported: {state["error"][:600]}')
        if state['last'] and not state['forbidden']:
            notes.append(f'the agent signed off: {state["last"][:600]}')
        if tail and not (state['failed'] or state['forbidden'] or state['last']):
            notes.append('stderr ended: ' + ''.join(tail[-6:]).strip()[:600])
        return Outcome(ending=ending, detail='; '.join(notes), **common)


def said_in(held):
    """The message in an error block, or ``''``."""
    return str(held.get('message') or '').strip() if isinstance(held, dict) else ''
