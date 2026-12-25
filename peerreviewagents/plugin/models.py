"""Which model runs in which slot, and the refusal when one is not available.

Stage A ran three core reviewers on one model and they caught no more than one
of them did: three readings of the same manuscript by the same reader. So the
core reviewers are deliberately different models, and this module is the only
place that decides which:

* **Core reviewers** take their model from an ordered list and reviewer *i*
  uses ``list[(i - 1) % len(list)]``. The default list is
  ``claude-sonnet-5-6, claude-opus-5-6``, so one reviewer is Sonnet, the
  default two are Sonnet and Opus, and a third starts the list again.
  ``revision-1`` is ``core-1`` revising its own findings, so it takes
  ``core-1``'s model and never a different one. This is the one role that may
  also be given an OpenAI model (:data:`OPENAI`), which the Codex CLI runs.
  None is in the default list.
* **Specialists** are one model, ``claude-sonnet-5-6``.
* **The editor** is ``claude-fable-5-2``.
* **The recorder** has no model and is not in here at all: it is a slot in the
  plan, but its work happens in the command's own process, so there is nothing
  to choose and nothing to refuse for it.
* **Citation workers** (``cite-1``, ``cite-2``, …) are ``claude-haiku-5-5``.
  They answer one bounded question per in-text citation — does the stored
  source passage support this sentence — and submit no findings, so the work
  that scales with the length of the reference list runs on the cheapest model
  that can read it.

Every one of them is configurable, by flag on ``peerreview review``, by
environment variable in a session the starter launched, and by argument to
``ingest`` for a session that runs the workflow itself. There is no billing or
usage gate anywhere in here: which models a login may run is the user's
business, and this module's only job is to be honest about what it asked for.

**A model that is not available is a refusal, not a substitution.** Claude Code
itself falls back silently — a blocked family alias runs the newest permitted
version of that family and any other blocked value runs the inherited model —
so a run that asked for Opus and got Sonnet would be recorded as the arm it was
not. :func:`refuse` fails at startup instead, in one line per slot that names
the slot, the model and the flag that changes it.

Availability is read from the ``availableModels`` allowlist in the settings
files Claude Code reads, concatenated across those files the way Claude Code
concatenates them. A name outside :data:`KNOWN` is refused too, but for the
reason it is actually refused for: this version of the plugin does not know
that model, not that the login may not run it.

Two other things here are about the gap between the plan and what runs.
:func:`settle` is the one merge of flags over environment, so the starter and
the server cannot disagree about which models a run asked for. And
:func:`substitutions` compares what each slot was assigned against the model
the CLI says answered it, because Claude Code's silent fallback is exactly what
:func:`refuse` cannot catch when the substitution happens inside the session.
Every slot is started with a full model id, so any other model, another version
of the same family included, is a run that did not happen as planned.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

#: The short names a person may type, and the model each one means here. They
#: are resolved on the way in: what a session is started with is the full id.
ALIASES = {
    'sonnet': 'claude-sonnet-5-6',
    'opus': 'claude-opus-5-6',
    'haiku': 'claude-haiku-5-5',
    'fable': 'claude-fable-5-2',
}
#: Every model this plugin knows how to ask for by its full name.
KNOWN = tuple(sorted(ALIASES.values()))
#: The OpenAI models a core reviewer may run through the Codex CLI. These are
#: the ids Codex 0.180.0's own bundled catalog offers a person to choose from:
#: ``codex debug models --bundled``, the rows whose ``visibility`` is ``list``.
#: The installed Codex's catalog is asked again before a run starts, so an id
#: that version has dropped is refused there. No short names: one would be a
#: guess about which model a person meant.
OPENAI = ('gpt-6.3-astra', 'gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6-astra', 'gpt-6.1-sol',
          'gpt-6.1-terra', 'gpt-6-sol', 'gpt-6-luna', 'gpt-5.6-sol', 'gpt-5.6-terra',
          'gpt-5.6-luna', 'gpt-5.5')

DEFAULT_REVIEWER_MODELS = ('claude-sonnet-5-6', 'claude-opus-5-6')
#: How many core reviewers a run has when the caller does not say: one reading
#: per default model, so no model reads the paper twice.
DEFAULT_REVIEWERS = len(DEFAULT_REVIEWER_MODELS)
DEFAULT_SPECIALIST_MODEL = 'claude-sonnet-5-6'
#: The reader that transcribes the manuscript against its own page images
#: before any reviewer sees it. Sonnet because the whole job is reading
#: pictures of pages: every equation and table is checked against the image it
#: was printed on and every figure is described from one, so a model that reads
#: images poorly would produce a base that is wrong in a way nothing downstream
#: can detect. It is one pass over one paper, so it is also the one place where
#: paying for the better reader is cheapest.
DEFAULT_READER_MODEL = 'claude-sonnet-5-6'
DEFAULT_EDITOR_MODEL = 'claude-fable-5-2'
#: There is no recorder model. The recorder's work — ``ingest``, the reports,
#: the ledger it writes at the end — is done in the command's own process, with
#: no session and no model behind it, so the slot has no model to choose and
#: nothing to refuse: a model named for it would read as an agent that ran.
#: The citation workers that judge one in-text citation against its source.
#: Haiku because the job is small, bounded and repeated once per in-text use:
#: read a sentence and a stored passage, answer whether one supports the other,
#: quote the passage relied on. Nothing is synthesized and no finding is made —
#: the citations specialist re-checks every answer that says something is wrong
#: — so the work that scales with the reference list runs on the cheapest model
#: that can read, and the judgement that reaches the author does not.
DEFAULT_CITATION_WORKER_MODEL = 'claude-haiku-5-5'

#: The flag that changes each role's model, named in the refusal.
FLAG = {
    'core': '--reviewer-models',
    'specialist': '--specialist-model',
    'editor': '--editor-model',
    'citation-worker': '--citation-worker-model',
    'reader': '--reader-model',
}
#: How the starter hands the choice to the session it launches.
ENVIRONMENT = {
    'core': 'PEERREVIEW_REVIEWER_MODELS',
    'specialist': 'PEERREVIEW_SPECIALIST_MODEL',
    'editor': 'PEERREVIEW_EDITOR_MODEL',
    'citation-worker': 'PEERREVIEW_CITATION_WORKER_MODEL',
    'reader': 'PEERREVIEW_READER_MODEL',
}
#: Where Claude Code reads ``availableModels`` from, highest precedence first.
MANAGED_SETTINGS = (
    '/etc/claude-code/managed-settings.json',
    '/Library/Application Support/ClaudeCode/managed-settings.json',
    'C:\\ProgramData\\ClaudeCode\\managed-settings.json',
)


def normalize(name):
    """One model name as its full id: an alias is resolved, anything else kept.

    A name this module does not know is returned unchanged rather than guessed
    at, so :func:`problems` can refuse it by the name the caller actually typed.
    """
    text = str(name or '').strip()
    return ALIASES.get(text.casefold(), text)


def parse_list(text):
    """``"sonnet, opus,haiku"`` as the ordered tuple of full model ids.

    An empty string means "unset", not "an empty list": the caller then keeps
    the default. An *empty entry* inside a list that is otherwise a choice —
    ``sonnet,,haiku`` — is refused rather than dropped, because dropping it
    silently changes which reviewer runs which model: with the empty item
    dropped, reviewer 2 runs Haiku instead of the model the typo meant to name,
    and nothing in the run would say so.

    A list may be separated by commas or, when it holds no comma at all, by
    spaces. Whitespace around a comma is not an entry.
    """
    if text is None:
        return ()
    if isinstance(text, (list, tuple)):
        parts = [str(part).strip() for part in text]
    else:
        text = str(text).strip()
        if not text:
            return ()
        parts = ([part.strip() for part in text.split(',')] if ',' in text else text.split())
    if any(not part for part in parts):
        raise ValueError(f'a model list has an empty entry: {text!r}; separate the models with '
                         'single commas, as in sonnet,opus,haiku (no model was run)')
    return tuple(normalize(part) for part in parts)


def choice(wanted, default):
    """``wanted`` when the caller gave one, else ``default``, always normalized."""
    text = str(wanted or '').strip()
    return normalize(text) if text else normalize(default)


def from_environment(environ=None):
    """The three settings as the starter passes them to a session, or ``{}``.

    A variable that is not set, or is set to nothing, is absent: a blank value
    is how a shell passes "I did not choose", and it must not clear the default.
    """
    environ = os.environ if environ is None else environ
    chosen = {}
    reviewers = parse_list(environ.get(ENVIRONMENT['core']))
    if reviewers:
        chosen['reviewers'] = list(reviewers)
    for key, role in (('specialist', 'specialist'), ('editor', 'editor'),
                      ('citation_worker', 'citation-worker'), ('reader', 'reader')):
        value = str(environ.get(ENVIRONMENT[role]) or '').strip()
        if value:
            chosen[key] = normalize(value)
    return chosen


def settle(reviewers=None, specialist=None, editor=None, citation_worker=None,
           reader=None, environ=None):
    """What a run asked for: the arguments it was given, over the environment.

    This is the only merge of the two, so the process that launches a session
    and the server inside it cannot reach different answers. The starter used
    to plan from its flags alone while passing the environment through to the
    session, which meant that with ``PEERREVIEW_REVIEWER_MODELS`` set and no
    flag given, the starter wrote the defaults into the folder and the server
    then refused that folder for holding a run under other models.

    An argument beats a variable, because a flag is this run's own choice and
    a variable is the one the environment was left in. What nobody chose is
    absent from the result, so :func:`assign` applies the defaults once.
    """
    chosen = from_environment(environ)
    listed = parse_list(reviewers)
    if listed:
        chosen['reviewers'] = list(listed)
    for value, key in ((specialist, 'specialist'), (editor, 'editor'),
                       (citation_worker, 'citation_worker'), (reader, 'reader')):
        text = str(value or '').strip()
        if text:
            chosen[key] = normalize(text)
    return chosen


def to_environment(reviewers=None, specialist=None, editor=None,
                   citation_worker=None, reader=None):
    """The variables that carry a choice into a launched session, or ``{}``.

    Only what the caller actually chose is passed on: an unset variable leaves
    the session on the defaults, and a variable set to a model nobody asked for
    would be a choice this process invented.
    """
    chosen = {}
    listed = parse_list(reviewers)
    if listed:
        chosen[ENVIRONMENT['core']] = ','.join(listed)
    for value, role in ((specialist, 'specialist'), (editor, 'editor'),
                        (citation_worker, 'citation-worker'), (reader, 'reader')):
        text = str(value or '').strip()
        if text:
            chosen[ENVIRONMENT[role]] = normalize(text)
    return chosen


def role_of(slot):
    """The role one slot's model comes from, by the slot names the server mints."""
    if slot == 'editor':
        return 'editor'
    if slot == 'recorder':
        # No role, because no model: the recorder is the command's own process.
        # Named here all the same, because the fall-through below reads an
        # unknown slot as a core reviewer's, and a reviewer model on the
        # recorder would be a model nothing ran.
        return ''
    if slot == 'reader':
        return 'reader'
    if str(slot).startswith('spec-'):
        return 'specialist'
    if str(slot).startswith('cite-'):
        return 'citation-worker'
    # A fix-check slot reads one document closely and answers a fixed list of
    # questions about it, which is a specialist's work and not a reviewer's: it
    # looks for nothing of its own. So it takes the specialist's model rather
    # than a role of its own, and ``--specialist-model`` moves it.
    if str(slot).startswith('fix-'):
        return 'specialist'
    return 'core'


def _index(slot):
    """Which core reviewer a slot is, 1-based. ``revision-1`` is ``core-1``."""
    if slot == 'revision-1':
        return 1
    try:
        return int(str(slot).rsplit('-', 1)[1])
    except (IndexError, ValueError):
        return 1


def assign(slots, reviewers=None, specialist=None, editor=None,
           citation_worker=None, reader=None):
    """The model for every slot in ``slots`` that runs one, as ``{slot: model}``.

    ``reviewers`` is the ordered list; the rest are one model each. Anything
    left out takes this module's default. The mapping is the run's record of
    what was asked for, so it is computed once, at ingest, and written down.

    A slot with no model — the recorder, which is the command's own process —
    is left out of the mapping rather than given one, so nothing downstream
    reads a model where no session ran.
    """
    chosen = tuple(parse_list(reviewers)) or tuple(
        normalize(model) for model in DEFAULT_REVIEWER_MODELS)
    specialist = choice(specialist, DEFAULT_SPECIALIST_MODEL)
    editor = choice(editor, DEFAULT_EDITOR_MODEL)
    citation_worker = choice(citation_worker, DEFAULT_CITATION_WORKER_MODEL)
    reader = choice(reader, DEFAULT_READER_MODEL)
    out = {}
    for slot in slots:
        role = role_of(slot)
        if role == 'core':
            out[slot] = chosen[(_index(slot) - 1) % len(chosen)]
        elif role == 'specialist':
            out[slot] = specialist
        elif role == 'editor':
            out[slot] = editor
        elif role == 'citation-worker':
            out[slot] = citation_worker
        elif role == 'reader':
            out[slot] = reader
    return out


def _settings_models(path):
    """``availableModels`` from one settings file, or ``None`` if it says nothing."""
    try:
        text = Path(path).read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return None
    try:
        settings = json.loads(text)
    except ValueError:
        return None
    if not isinstance(settings, dict):
        return None
    listed = settings.get('availableModels')
    if isinstance(listed, str):
        listed = [listed]
    if not isinstance(listed, list):
        return None
    names = [str(name).strip() for name in listed if str(name or '').strip()]
    return names or None


def settings_files(environ=None, project=None):
    """The settings files Claude Code reads, highest precedence first."""
    environ = os.environ if environ is None else environ
    paths = [Path(name) for name in MANAGED_SETTINGS]
    config = str(environ.get('CLAUDE_CONFIG_DIR') or '').strip()
    home = Path(config) if config else Path(environ.get('HOME') or Path.home()) / '.claude'
    project = Path(project) if project else Path.cwd()
    paths += [home / 'settings.json',
              project / '.claude' / 'settings.local.json',
              project / '.claude' / 'settings.json']
    return tuple(paths)


def allowlist(environ=None, project=None, files=None):
    """The ``availableModels`` allowlist in force, or ``None`` when there is none.

    Claude Code concatenates this one across the settings files rather than
    letting the highest-precedence file replace the others, so a project file
    naming one model does not hide the two in the user's own settings. Reading
    only the first file would refuse models that are in fact available, which
    is a refusal with nothing wrong behind it.

    Read-only, always: a settings file is the user's, and nothing here writes
    one or suggests editing one.
    """
    allowed = set()
    for path in (files if files is not None else settings_files(environ, project)):
        for name in _settings_models(path) or ():
            allowed |= {name, normalize(name)}
    return frozenset(allowed) if allowed else None


def is_openai(model):
    """Whether a model is one Codex runs rather than Claude Code."""
    return normalize(model) in OPENAI


def available(model, allowed=None):
    """Whether one model can be asked for: by the allowlist, or by being known."""
    full = normalize(model)
    if allowed is not None:
        return bool({model, full} & set(allowed))
    return full in KNOWN


def problems(assignment, allowed=None):
    """One line per slot whose model cannot be asked for, naming the flag.

    The line is the whole refusal: a reader has the slot, the model it would
    have run and the flag that changes it, and does not have to work out which
    of several settings put that model there.

    There are three refusals and they are not the same thing. A name this
    version of the plugin does not know is not a model anybody's login was
    asked about — only :data:`KNOWN`, by alias or by full id, and
    :data:`OPENAI` are named here — and saying it was unavailable on the login
    would send a reader to their settings over a misspelling. A known model
    that an ``availableModels`` allowlist leaves out is the login refusing it.
    An OpenAI model on any slot but a core reviewer's is one this package does
    not run there: the reader needs the page images its tools return, which
    Codex does not say reach the model, and the others have not been tried.
    That allowlist is Claude Code's, so it says nothing about an OpenAI model.
    """
    lines = []
    for slot, model in assignment.items():
        role = role_of(slot)
        full = normalize(model)
        if is_openai(full):
            if role != 'core':
                lines.append(f'{slot} would run {full}, and an OpenAI model can only be a core '
                             f'reviewer; change it with {FLAG[role]} (no model was run)')
            continue
        if available(model, allowed):
            continue
        flag = FLAG[role]
        if full not in KNOWN:
            also = (f', or through Codex {", ".join(OPENAI)}' if role == 'core' else '')
            lines.append(f'{slot} would run {full}, which is not a model this version knows '
                         f'(known: {", ".join(KNOWN)}, or their aliases '
                         f'{", ".join(sorted(ALIASES))}{also}); change it with {flag} '
                         '(no model was run)')
        else:
            lines.append(f'{slot} would run {full}, which the availableModels allowlist in this '
                         f'login\'s settings does not include; change it with {flag} '
                         '(no model was run)')
    return lines


def refuse(assignment, allowed=None, environ=None, project=None):
    """Raise :class:`ValueError` naming every slot whose model is unavailable.

    Called at startup, before a session is launched and before the manuscript
    is imported, because the alternative is Claude Code substituting a model of
    its own choosing and the run recording an arm it did not run.
    """
    if allowed is None:
        allowed = allowlist(environ=environ, project=project)
    lines = problems(assignment, allowed)
    if lines:
        raise ValueError('\n'.join(lines))
    return assignment


#: What an observed id may carry after the assigned one and still be the same
#: version: the snapshot date, and the marker for the long context window.
SAME_VERSION = re.compile(r'(-\d{8})?(\[1m\])?', re.IGNORECASE)


def substituted(assigned, observed):
    """Whether ``observed`` is any model other than ``assigned``.

    Another version of the same family counts exactly as another family does:
    every slot is started with a full model id, so there is no version left for
    a login to resolve and a different one is a model the plan does not name.
    ``observed`` is compared as it was written. A bare ``sonnet`` is not a
    version, so it does not confirm one.
    """
    wanted, ran = normalize(assigned), str(observed or '').strip()
    if not wanted or not ran:
        return False
    return not (ran.startswith(wanted) and SAME_VERSION.fullmatch(ran[len(wanted):]))


def observed_of(assigned, seen):
    """The one model to record for a slot, out of every model it was seen running.

    The first that is not the assigned one, because a slot that ran two models
    did not run the plan and the second answer must not hide the first. With
    none, the last seen; with nothing seen, ``''``, which is recorded as not
    known and never filled in from the plan.
    """
    names = [str(name).strip() for name in seen or () if str(name or '').strip()]
    return next((name for name in names if substituted(assigned, name)),
                names[-1] if names else '')


def substitution_line(slot, assigned, observed):
    """One sentence naming the slot, what it was assigned and what ran."""
    return (f'{slot} was assigned {normalize(assigned)} but ran {observed}, '
            'so this run did not run the models it was planned with')


def unverified(rows):
    """The slots that were assigned a model and have none on record as run.

    A slot with a plan and no observation is not a substitution — nothing was
    seen to disagree with the plan — and it does not hold a review back. What
    it does mean is that the plan for those slots is only a plan: the session's
    output named no model, so nobody can tell from this folder whether they ran
    it, and the plan is never written down in its place. Named here once, so
    the report and :func:`peerreviewagents.read_run` say the same thing about
    the same folder.

    A row with no ``assigned_model`` is not counted: a pre-0.9.0 run recorded no
    plan at all, and there is nothing there to be unverified against.
    """
    return [row.get('slot') or 'a slot' for row in rows or ()
            if row.get('assigned_model') and not row.get('model')]


def unverified_line(slots):
    """One sentence naming the slots whose assigned model nothing observed."""
    names = list(slots or ())
    if not names:
        return ''
    return ('the model that ran was not recorded for ' + str(len(names))
            + (' slot (' if len(names) == 1 else ' slots (') + ', '.join(names)
            + '), so the plan for ' + ('it' if len(names) == 1 else 'them')
            + ' is unverified')


def substitutions(rows):
    """One line per agent row whose observed model is not the one it was given.

    ``rows`` are :func:`peerreviewagents.engine.usage.agent_rows` rows, where
    ``assigned_model`` is the plan and ``model`` is what the CLI named as having
    answered. A slot with no observation is not a substitution: nothing was seen
    to disagree with (see :func:`unverified`). Every kind of slot counts, the
    reader and the citation workers included.
    """
    return [substitution_line(row.get('slot') or 'a slot', row.get('assigned_model'),
                              row.get('model'))
            for row in rows or ()
            if substituted(row.get('assigned_model'), row.get('model'))]


def summary(assignment):
    """The distinct models in one assignment, in the order the slots use them."""
    seen = []
    for model in assignment.values():
        if model not in seen:
            seen.append(model)
    return seen


def describe(assignment):
    """``protocol.json``'s ``model``: a sentence, because consumers read a string."""
    models = summary(assignment)
    if not models:
        return 'per-slot, pinned in the plugin agent files'
    return ', '.join(models) + ' (per slot; see models)'
