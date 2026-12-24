"""The model stages, driven in code, for a consumer's own tests.

An application that shows a sealed manuscript renders what the Read stage
wrote: a re-read part's ``part`` and ``of``, the ``absorbed`` reading of a
piece folded into the one it was debris of, the reader's ``note`` in the
manifest. Until this module the only folder holding those came out of a model
run, so a consumer's fixtures for them were hand-built JSON — a copy of the
engine's output shape, which drifts away from the engine the moment the engine
moves, silently, because nothing holds the copy against the code.

These three functions are the other way round. Each one runs a *real* run —
the orchestrator's own stage order, the real tool server, the real recorder,
the real run folder — with Python in the seat the model sits in. Nothing is
launched and no model reads anything: a script is the agent.

    from peerreviewagents import scripted_read

    read = scripted_read('paper.pdf', folder, pieces=CONVERTER_LEFT)
    base = read.base()        # PaperBase: `rows` and `manifest` as sealed

That call ran the whole Read stage with this module's default reader script,
which views every page, accounts for every outstanding piece and seals. A
fixture that wants something else of the reader passes its own script, which
is one function taking the slot it is running as::

    def reader(slot):
        slot.view_page(1)
        slot.replace_equation(slot.find('E = m c^{2'), 1, 'E = m c^{2}', number='(1)')
        slot.describe_figure(slot.find('Figure 1'), 1, 'A photograph of the bench …',
                             absorb=[slot.find('Concentration')])
        slot.seal(note='Table 2 was inside Table 1 and is put back.')

    read = scripted_read('paper.pdf', folder, reader, pieces=CONVERTER_LEFT)

The slot's methods are that agent's own tools under their own names, with the
token supplied, and it is confined to the tools its own agent definition
grants: anything else raises
:class:`~peerreviewagents.plugin.runner.NotGranted`, as it would for a model
whose prompt named a tool it does not have. A tool that answers a refusal
raises it — :class:`ReaderRefused`, :class:`CheckRefused`,
:class:`ReviewRefused` — because a script has no turn to read an answer in.

*pieces* is how a fixture gets the converter's failures into the draft without
a PDF that has them: each one is a piece in the shape
:func:`peerreviewagents.engine.ingest.convert_paper` writes, spliced into the
converted draft before the reference list.

:func:`scripted_fix_check` is the same for the other stage whose output an
application renders: the check of a new draft against the problems a review
raised. Every lane gets its own queue, and the default checker answers every
problem in it::

    from peerreviewagents import read_fix_check, scripted_fix_check

    def checker(slot):
        for problem in slot.fix_queue()['problems']:
            slot.submit_fix_check(problem['id'], 'cannot-tell',
                                  reason='The repeated experiment is not in this draft.')

    check = scripted_fix_check('paper-v2.pdf', folder, problems, {'fix-check': checker})
    reading = read_fix_check(folder)

:func:`scripted_review` is the third, and the one a consumer rendering a review
needs: a finished review folder — ``issues.json``, ``REVIEW.md``, the findings
and the editor's report that :func:`peerreviewagents.read_run` reads — written
by the engine with no model anywhere in it::

    from peerreviewagents import read_run, scripted_review

    def reviewer(slot):
        line, quote = slot.anchor()
        slot.submit_finding(title='The abstract overstates the result',
                            line=line, quote=quote, severity='major',
                            comment='The sentence asserts more than the measurement shows.')
        slot.submit_report('What I checked and what I raised.', coverage=slot.coverage())

    review = scripted_review('paper.pdf', folder, {'core': reviewer}, reviewers=1)
    reading = read_run(folder)

Scripts are keyed by slot (``core-1``), by the agent definition's name
(``core-reviewer``), by the role the server resolved the slot to (``core``) or
by ``'*'`` for every slot, in that order of preference; a slot no script names
runs this module's default for its role, which is :data:`DEFAULT_SCRIPTS`. So a
one-line call writes a whole folder, and a script is written only for the slot
a fixture cares about.

What a script returns is normally nothing: the stage's answer is read off what
the script did — the seal it took, the findings it stored, the reports it filed
— so a script cannot close a stage it did not do the work for. A dict is merged
over that answer for a fixture that means to say something else, and
:data:`NO_ANSWER` stands in for an agent that did the work and then said
nothing, which is the one thing a scripted run cannot do by returning ``None``.

**This is for tests and fixtures.** A review is a model run launched by
:func:`peerreviewagents.review` and a fix check one launched by
:func:`peerreviewagents.check_fixes`; those are what a consumer's own users
run. What this gives a consumer is a folder of exactly that shape — runtime
rows, token fields, the recorder's receipt, the tool-grant boundary — written
by the engine rather than by hand.
"""

from __future__ import annotations

import errno
import io
import json
import re
import urllib.error
import urllib.parse
from pathlib import Path

from . import issues as issue_model
from . import names
from . import problems as problem_list
from .engine import citation_ledger, paper_base, paper_view
from .engine import coverage as area_coverage
from .engine.ingest import DRAFT_FILE, convert_paper
from .engine.storage import write
from .plugin import runner as agent_runner
from .plugin import server as srv
from .plugin import starter

__all__ = ['scripted_read', 'ScriptedRead', 'ReaderRefused', 'PIECE',
           'scripted_fix_check', 'ScriptedFixCheck', 'CheckRefused',
           'scripted_review', 'ScriptedReview', 'ReviewRefused', 'ToolRefused',
           'ScriptedSlot', 'DEFAULT_SCRIPTS', 'NO_ANSWER',
           'CannedLookups', 'REFERENCE', 'citation_judge']

#: The keys a converter piece carries, with what a fixture usually leaves out.
#: It mirrors the piece ``convert_paper`` writes — ``docs/INTEGRATIONS.md``
#: documents the shape — so a fixture names a kind and a text and gets the
#: rest.
PIECE = {'text': '', 'section': '', 'kind': 'paragraph', 'page': 1, 'bbox': None,
         'citations': [], 'table': None, 'source': 'text', 'page_mapping': 'converter'}

#: The keys one entry of a ``references=`` list carries, with what a fixture
#: usually leaves out. It mirrors one entry of ``references.json`` — the
#: bibliography as a conversion writes it out, which is what the citation
#: ledger is built over — so a fixture names a title and a DOI and gets the
#: rest. The ``label`` is what the markers in the manuscript print, so a list
#: given for a paper whose text cites ``[1]`` keeps that label on the reference
#: those uses belong to.
REFERENCE = {'id': '', 'label': '', 'raw': '', 'title': '', 'year': '',
             'first_author': '', 'venue': '', 'doi': ''}


def _reference(reference, index):
    """One ``references=`` entry as a conversion would have written it out.

    An id and a label where a fixture named neither — the label is the marker
    the manuscript prints, so the nth reference is ``[n]`` unless the fixture
    says otherwise — and the printed line itself, which is what a reader and
    the report quote, assembled from the fields where it was not given. Empty
    fields are dropped rather than written as blanks: a reference that printed
    no DOI is one with no DOI field, not one whose DOI is the empty string.
    """
    row = {**REFERENCE, **dict(reference)}
    row['id'] = str(row['id'] or f'r{index}')
    row['label'] = str(row['label'] or index)
    if not row['raw']:
        row['raw'] = ' '.join(str(part) for part in (
            f"[{row['label']}]", row['first_author'],
            f"{row['title']}." if row['title'] else '',
            f"{row['venue']}," if row['venue'] else '', row['year'], row['doi']) if part)
    return {name: value for name, value in row.items() if value != ''}

#: What a script returns to stand in for an agent that worked and then answered
#: nothing. Returning ``None`` cannot mean that: almost every script returns
#: ``None`` — the stage's answer is read off the calls it made — so the one
#: outcome a scripted run could not otherwise produce gets a name of its own.
#: A stage that answers nothing is retried once and then blocks the run, which
#: is the behaviour a fixture of a *blocked* folder needs.
NO_ANSWER = 'no answer'

#: The claim code a brief hands its agent. A script does not have to find it —
#: the seat claims the slot before the script runs — but it is read the way the
#: model reads it, out of the prompt, so a brief that stopped carrying one
#: would fail here rather than quietly claiming nothing.
CLAIM_CODE = re.compile(r'claim_code="([^"]*)"')

#: What the default reader writes where a figure has no description, and the
#: note it seals with. Both are placeholders with the shape of the real thing:
#: long enough and specific enough that the server stores them.
FIGURE_DESCRIPTION = ('A photograph of the bench with the instrument clamped at the left and '
                      'three widgets in a row; the scale divisions are 0.5 mm apart.')
READER_NOTE = 'A script read this draft: every page was viewed and every piece accounted for.'


class ToolRefused(RuntimeError):
    """A server tool answered a refusal rather than doing the thing.

    The tools answer a refusal to the model, which keeps its turn and tries
    again. A script has no turn and nothing reads its answers, so a refusal is
    raised here instead: ``tool`` is which one, and ``answer`` is the whole
    thing the server said.

    It is raised inside the script, where the call was made. A script that does
    not catch it dies as a model that crashed would — the stage gets nothing —
    and the helper raises it again when the run is over, so a test sees the
    refusal and not only a blocked folder.

    :class:`ReaderRefused` is the Read stage's, :class:`CheckRefused` the fix
    check's and :class:`ReviewRefused` the review's, so a test may catch either
    the stage it drives or all of them.
    """

    def __init__(self, tool, answer):
        self.tool = tool
        self.answer = answer
        said = answer.get('request_rejected') if isinstance(answer, dict) else None
        super().__init__(str(tool) + ': ' + str(said or answer))


class ReaderRefused(ToolRefused):
    """A reader tool, or the ingest behind it, answered a refusal."""


class CheckRefused(ToolRefused):
    """A fix-check tool, or the ingest or write behind it, answered a refusal."""


class ReviewRefused(ToolRefused):
    """A review tool, or the ingest or write behind it, answered a refusal."""


class ScriptedSlot:
    """One agent of a scripted run, with its own tools as methods.

    This is what a script is handed. Every tool the slot's own agent definition
    grants is a method here under its own name, with the agent token supplied
    and the arguments exactly as the tool takes them::

        slot.submit_finding(title=…, line=14, quote=…, comment=…, severity='major')
        slot.submit_report('What I read and what I raised.', coverage=slot.coverage())

    The boundary is the agent's own: a tool the definition does not grant
    raises :class:`~peerreviewagents.plugin.runner.NotGranted` and one the
    server does not have raises :class:`AttributeError`, which is what a
    scripted panel is for. A tool that answers a refusal raises
    :attr:`refusal`. ``view_page`` answers its JSON payload alone, because the
    image block beside it is for a model.

    Beside the tools there is sugar a script would otherwise write itself:
    :meth:`find` and :meth:`pieces` for the reader's draft, :meth:`anchor` and
    :meth:`line` for a passage of the sealed manuscript to quote,
    :meth:`whole_paper` for the read every reviewing brief opens with. Nothing
    here reaches past the slot's own grants.

    Every call is kept on :attr:`calls`, which is where the stage's answer
    comes from: a script that filed two findings and closed its slot answered
    ``findings_stored: 2`` whether it said so or not.
    """

    def __init__(self, tools, task, token, role, index=0, refusal=ToolRefused):
        #: The slot this agent is: ``core-1``, from a label of ``core-1#2``.
        self.slot = str(task.label).split('#')[0]
        #: Which attempt at that slot this is, counting from 1.
        self.attempt = int(str(task.label).split('#')[1]) if '#' in str(task.label) else 1
        #: The role the server resolved this slot to: ``core``, ``editor``,
        #: ``reader``, ``specialist``, ``fix-check``, ``code-check``,
        #: ``citation-worker``.
        self.role = str(role or '')
        #: Where in the run this slot was claimed, counting from 0. The default
        #: reviewer anchors its finding at this index, so two reviewers of the
        #: same run quote two different passages.
        self.index = int(index)
        #: The agent token, for a call made through something other than this.
        self.token = token
        #: The model this slot was asked to run, for a report that records it.
        self.model = str(task.model or '')
        #: The task the orchestrator built: the brief, the schema, the grants.
        self.task = task
        #: Which :class:`ToolRefused` a refused tool raises.
        self.refusal = refusal
        #: One row per call: ``tool``, ``arguments``, ``keywords``, ``answer``.
        self.calls = []
        #: What this seat says it spent, from :meth:`spend`, or ``None`` for a
        #: seat that said nothing and takes the run's flat number.
        self.tokens = None
        self._tools = tools

    def __repr__(self):
        return f'<{type(self).__name__} {self.slot} ({self.role}), {len(self.calls)} call(s)>'

    # --- the tools ---------------------------------------------------------

    @property
    def granted(self):
        """Every tool this agent's own definition grants it, as it was granted."""
        return tuple(self.task.tools)

    def call(self, tool, *arguments, **named):
        """One of this slot's tools by name, with the token supplied.

        The methods are this. A refusal raises :attr:`refusal`; a tool the
        definition does not grant raises
        :class:`~peerreviewagents.plugin.runner.NotGranted`.
        """
        answer = getattr(self._tools, tool)(self.token, *arguments, **named)
        if isinstance(answer, list):
            # `view_page` answers an image block and a JSON payload. The image
            # is what a model looks at; a script gets what it can read.
            answer = json.loads(answer[-1])
        self.calls.append({'tool': tool, 'arguments': arguments, 'keywords': named,
                           'answer': answer})
        if isinstance(answer, dict) and 'request_rejected' in answer:
            raise self.refusal(tool, answer)
        return answer

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)
        tools = self.__dict__.get('_tools')
        if tools is None:
            raise AttributeError(name)
        getattr(tools, name)  # The grant boundary, asked before anything is called.

        def tool(*arguments, **named):
            return self.call(name, *arguments, **named)

        tool.__name__ = name
        tool.__doc__ = getattr(srv, name, None).__doc__ if hasattr(srv, name) else None
        return tool

    # --- what this slot did ------------------------------------------------

    def answers(self, tool):
        """Every answer this slot got from *tool*, in the order it called it."""
        return [row['answer'] for row in self.calls if row['tool'] == tool]

    def last(self, tool):
        """The last answer *tool* gave this slot, or ``None`` if it never called it."""
        found = self.answers(tool)
        return found[-1] if found else None

    def count(self, tool):
        """How many times this slot called *tool*."""
        return sum(1 for row in self.calls if row['tool'] == tool)

    def given(self, tool):
        """``(arguments, keywords)`` of every call this slot made to *tool*."""
        return [(row['arguments'], row['keywords']) for row in self.calls
                if row['tool'] == tool]

    # --- the editor's findings ---------------------------------------------

    def all_findings(self):
        """Every finding this slot may see, from every part of ``list_findings``.

        The server takes no issue and no review from an editor that has not been
        served every part, so an editor's script starts here.
        """
        first = self.call('list_findings')
        rows = list(first['findings'])
        for part in range(2, first['parts'] + 1):
            rows.extend(self.call('list_findings', part=part)['findings'])
        return rows

    # --- the reader's draft ------------------------------------------------

    def pieces(self, document=''):
        """``{piece id: row}`` of one document of the draft, as the reader sees it.

        ``read_draft`` is served a part at a time, as a long paper's draft is
        more than one turn's reading; this is every part of one document.
        """
        first = self.call('read_draft', document=document)
        rows = {row['piece']: row for row in first['pieces']}
        for part in range(2, int(first.get('parts') or 1) + 1):
            more = self.call('read_draft', document=document, part=part)
            rows.update({row['piece']: row for row in more['pieces']})
        return rows

    def outstanding(self, document=''):
        """What the draft still needs a reader for, as ``read_draft`` reports it."""
        return self.call('read_draft', document=document)['outstanding']

    def find(self, text, document=''):
        """The id of the one piece of the draft whose text holds *text*.

        A script works on the pieces by id and the ids are minted at the
        import, so this is how a fixture names one: by a few characters of
        what the converter read there. It is an error for *text* to match
        more than one piece, or none, because a fixture that silently works on
        a different piece than it means to is worse than one that stops.
        """
        rows = self.pieces(document)
        found = [key for key, row in rows.items() if text in str(row.get('text') or '')]
        if len(found) != 1:
            raise LookupError(repr(text) + ' is in ' + str(len(found)) + ' pieces of '
                              + (document or paper_base.MAIN_DOCUMENT)
                              + ', and `find` names one. Pieces there: '
                              + ', '.join(str(row.get('text') or '')[:40]
                                          for row in rows.values()) + '.')
        return found[0]

    def seal(self, note=''):
        """Seal the manuscript, with the reader's note. ``seal_manuscript``, named."""
        return self.call('seal_manuscript', note=note)

    # --- what this seat spent ----------------------------------------------

    def spend(self, tokens):
        """Say what this seat spent, in tokens, in place of the run's flat number.

        A scripted seat has no session to meter, so it declares its own spend.
        The panel handed this seat a ceiling out of the plan's
        ``per_run_tokens`` and ``per_agent_tokens``, and a seat that declares
        more than its ceiling ends over the ceiling with its answer dropped,
        exactly as a real session's child does when it is cut off — which is
        how a consumer builds a run stopped over a ceiling without a model::

            def greedy(slot):
                slot.spend(2_000_000)
                return scripted.NO_ANSWER   # never reached by the panel

        The ceiling itself is on the task, as ``slot.task.token_ceiling``, so a
        script can also spend just under it.
        """
        self.tokens = max(0, int(tokens or 0))
        return self.tokens

    # --- the sealed manuscript ---------------------------------------------

    def whole_paper(self, document=''):
        """Read every part of one document, as every reading brief says to first.

        Every core, specialist and editor seat calls this before it submits:
        the server refuses a submission from a seat that has not been served
        every part of the manuscript, by the same rule a model meets, and the
        refusal names ``read_paper`` — which is this, part by part.
        """
        parts = paper_view.served(self.base(), document or paper_base.MAIN_DOCUMENT)
        return '\n'.join(str(self.call('read_paper', document=document, part=part))
                         for part in range(1, parts + 1))

    # Kept under the name the handle used to carry, because a consumer's script
    # reads the paper and then quotes it, and `served` is what that was called.
    served = whole_paper

    def read_paper(self, document='', part=None):
        """The tool under its own name: one part, or every part with no ``part``.

        A seat that has not been served the whole manuscript is refused when it
        submits, and the refusal tells it to call ``read_paper`` — so that name
        works here, and with no ``part`` it is :meth:`whole_paper`, which is
        what the refusal is asking for.
        """
        if part is None:
            return self.whole_paper(document)
        return self.call('read_paper', document=document, part=part)

    def line(self, number, document=''):
        """One line of this manuscript, by number, as ``read_paper`` serves it.

        A finding and a verdict are both anchored by a passage matched against
        the manuscript, so this is where a script takes one from:
        ``quote=slot.line(14)`` quotes line 14 exactly.
        """
        return self.base().line_text(int(number), document or paper_base.MAIN_DOCUMENT)

    def anchor(self, index=0):
        """A passage of this manuscript that occurs once, and its line.

        ``(line, quote)``, or ``None`` where this manuscript has no *index*-th
        such passage. The server refuses a finding whose quote it cannot place,
        or places twice, so this is how a script quotes a real paper it has
        never seen: ``line, quote = slot.anchor()``.
        """
        base = self.base()
        text = base.text
        found = 0
        for number in range(1, base.line_count() + 1):
            for piece in base.line_text(number).split('. '):
                piece = piece.strip()
                if 30 < len(piece) < 160 and text.count(piece) == 1:
                    if found == index:
                        return number, piece
                    found += 1
                    break
        return None

    def coverage(self):
        """A coverage record the server accepts, for a core reviewer's report.

        ``slot.submit_report('…', coverage=slot.coverage())``. One row for each
        area, in order: ``claims`` examined, on this manuscript's first
        quotable passage, and the rest ``unresolved``, because a script looked
        at none of them. Edit the rows for a record that says more. ``None``
        for every other role, whose report carries no coverage.
        """
        if self.role != 'core':
            return None
        rows = [{'area': area, 'status': area_coverage.UNRESOLVED,
                 'reason': 'A script filed this report and did not look.', 'evidence': []}
                for area in area_coverage.AREAS]
        found = self.anchor()
        if found:
            line, quote = found
            rows[0].update(status=area_coverage.EXAMINED, reason='The passage was read.',
                           evidence=[{'quote': quote, 'line': line}])
        return rows

    def base(self):
        """This run's manuscript as a :class:`PaperBase`, or ``None`` before the seal."""
        return srv.current().base


# -- the default scripts ----------------------------------------------------


def read_stage(slot):
    """The reader: view every page, account for every outstanding piece, seal."""
    draft = slot.read_draft()
    for page in range(1, int(draft.get('page_count') or 0) + 1):
        slot.view_page(page)
    # A long draft's list of pieces is cut to what one answer holds, and the
    # rest come into it as these are settled.
    while True:
        left = slot.outstanding()
        for row in left['pieces']:
            if row['kind'] == 'figure':
                slot.describe_figure(row['piece'], row['page'], FIGURE_DESCRIPTION)
            else:
                slot.confirm_piece(row['piece'], row['page'])
        if not (left.get('not_listed') or {}).get('pieces'):
            break
    slot.seal(note=READER_NOTE)


def reviewer(slot):
    """One reviewer: read the paper, file one anchored finding, close the slot."""
    slot.whole_paper()
    found = slot.anchor(slot.index)
    if found is None:
        return nothing_found(slot)
    line, quote = found
    slot.submit_finding(title=f'{slot.slot} raised one problem',
                        line=line, quote=quote, severity='major',
                        comment='The sentence asserts more than the passage behind it shows.')
    slot.submit_report('What I read and what I raised.', coverage=slot.coverage())


def nothing_found(slot):
    """One reviewer with nothing to raise: read the paper, close the slot empty."""
    slot.whole_paper()
    slot.submit_report('I read the manuscript and found nothing to raise.',
                       none_found=True, coverage=slot.coverage())


def editor(slot):
    """The editor: one issue per finding, ruled on, then the pooled review."""
    slot.whole_paper()
    uids = [row['finding_uid'] for row in slot.all_findings()]
    issues = [{'name': f'Issue {rank}', 'severity': 'major',
               'category': 'claims-and-conclusions', 'rank': rank,
               'statement': 'The manuscript asserts more than the passage behind it supports, '
                            'and the authors have to say which reading they mean.',
               'members': [uid]}
              for rank, uid in enumerate(uids, 1)]
    for at in range(0, len(issues), issue_model.MAX_ISSUE_BATCH):
        slot.submit_issues(issues[at:at + issue_model.MAX_ISSUE_BATCH])
    slot.submit_editor(
        summary='The reviewers agree on one weakness, and it is answerable.'
                if issues else 'The reviewers raised nothing.',
        significance='Would matter to the field if it holds.',
        strength_of_evidence='Partly supported; the main comparison is underpowered.',
        verdict_reasoning='The claim is plausible but the evidence shown is thin.')
    slot.submit_report('The pooled review is above.')


def checker(slot):
    """One fix-check lane: a verdict for every problem in its own queue."""
    slot.whole_paper()
    while True:
        queue = slot.fix_queue()
        for problem in queue['problems']:
            slot.submit_fix_check(
                problem['id'], 'cannot-tell',
                reason='The experiment this problem asks for is not in this draft.',
                note='Nothing in the new draft settles it either way.')
        if not queue['waiting']:
            break


def code_checker(slot):
    """The code check: a verdict for every claim in the queue, then the close."""
    while True:
        queue = slot.method_claims()
        for claim in queue['claims']:
            looked = str(claim.get('assumed_method') or claim.get('title') or '')[:60]
            slot.search_code(looked or 'def ')
            slot.submit_code_check(
                claim['finding_uid'], 'not-shown', searches=[looked or 'def '],
                note='The snapshot does not hold the step this finding assumes.')
        if not queue['waiting']:
            break
    slot.submit_report('What I looked for in the snapshot, and what it does not show.')


def citation_worker(slot):
    """One citation worker: claim nothing and judge nothing.

    The ledger is a specialist's instrument, not a stage: a worker that judges
    nothing leaves rows unjudged and cannot hold a run open. A fixture that
    wants a judged ledger scripts this slot itself, or passes
    :func:`citation_judge`.
    """
    return {'judged': 0}


#: How much of a source one quoted passage is. Long enough to be a clause —
#: the ledger refuses a quote shorter than its own minimum — and short enough
#: to read as a quotation rather than as the source pasted back.
QUOTED = 240


def citation_judge(slot):
    """One citation worker that judges every row it is handed.

    The other half of :class:`CannedLookups`: a reference the lane resolved
    carries source text, and this quotes that source and answers ``supports``
    against it — the one verdict a fixture cannot reach by hand, because the
    passage is checked against the stored source by the server rather than
    taken on trust. A row with no source text behind it is answered ``cannot
    tell``, which is the only verdict such a row allows.

    It is a fixture's judge and not a reviewer: it does not read the citing
    sentence, so what it leaves behind is a judged ledger of known shape, not
    an opinion about a paper. Pass it for the lane's seats::

        scripted_review(paper, folder, {'citation-worker': citation_judge},
                        arm='full-two-track', lookups=lookups)
    """
    judged = 0
    # Bounded rather than `while True`: a batch is claimed on the rows it hands
    # out, so the queue does drain, but a fixture's loop around a server call
    # ends on a count of its own rather than on the server behaving.
    for _ in range(100):
        rows = slot.claim_citation_batch().get('rows') or []
        if not rows:
            break
        for row in rows:
            passage = _quotable(row)
            if passage:
                slot.submit_citation_verdict(row['row_id'], 'supports', passage=passage,
                                             note='Quoted from the source text this row carries.')
            else:
                slot.submit_citation_verdict(
                    row['row_id'], citation_ledger.NO_SOURCE_VERDICT,
                    note='The ledger holds no abstract or full text for this reference.')
            judged += 1
    return {'judged': judged}


def _quotable(row):
    """A passage of one row's source text the ledger will accept, or ``''``.

    The source's own words, measured the way the server measures them: the
    section labels in the stored text are this engine's and not the source's,
    so the text is taken through the engine's own reading of the window rather
    than off the row's string.
    """
    body = citation_ledger.source_body(row)
    if not body:
        return ''
    if len(body) <= QUOTED:
        return body
    cut = body[:QUOTED]
    return cut.rsplit(' ', 1)[0] if ' ' in cut else cut


#: The script each role runs where a caller names none, by the role the server
#: resolved the slot to. Together they are the smallest run that writes a whole
#: folder: a read manuscript, one anchored finding per core reviewer, an editor
#: that groups and rules on them, and a verdict on every problem of a check.
DEFAULT_SCRIPTS = {'reader': read_stage, 'core': reviewer, 'specialist': nothing_found,
                   'editor': editor, 'fix-check': checker, 'code-check': code_checker,
                   'citation-worker': citation_worker}


# -- the seat the model sits in ---------------------------------------------


def _queued(slot, tool):
    """The whole of a queue served over several answers: what the fullest one said was in it."""
    return max([int(row.get('count') or 0) + int(row.get('waiting') or 0)
                for row in slot.answers(tool) if isinstance(row, dict)], default=0)


def _answer_of(slot):
    """The stage's answer, read off what the script actually did.

    Every stage answers a schema the orchestrator reads — that it sealed, that
    it closed, how many findings it stored — and the server already knows all
    of it, because every one of those is a call this slot made. So the answer
    is assembled here rather than asked of the script: a script that files two
    findings and closes its slot cannot report one, and a script that does the
    work and returns nothing still closes its stage.
    """
    closed = bool((slot.last('submit_report') or {}).get('closed'))
    summary = f'{slot.slot} ran as a script.'
    if slot.role == 'reader':
        sealed = slot.last('seal_manuscript') or {}
        read = sealed.get('ai_read') or {}
        counts = sealed.get('citations') or {}
        lines = (sealed.get('statistics') or {}).get('lines') or {}
        answer = {'sealed': bool(sealed.get('sealed')),
                  'pages': int(read.get('pages') or 0),
                  'pages_viewed': int(read.get('pages_viewed') or 0),
                  'actions': int(read.get('actions') or 0),
                  'tool_calls': int(read.get('tool_calls') or len(slot.calls)),
                  'line_count': int(lines.get(paper_base.MAIN_DOCUMENT) or 0)}
        # Omitted rather than null where the paper has no reference list, which
        # is what the schema asks of a reader that got `citations: null`.
        for key in ('references', 'uses'):
            if counts.get(key) is not None:
                answer[key] = int(counts[key])
        return answer
    if slot.role in ('core', 'specialist'):
        stored = [row for row in slot.answers('submit_finding')
                  if isinstance(row, dict) and row.get('finding_uid')]
        return {'closed': closed, 'findings_stored': len(stored),
                'none_found': not stored,
                'summary': f'{slot.slot} filed {len(stored)} finding(s).'}
    if slot.role == 'editor':
        rows = [row for arguments, named in slot.given('submit_issues')
                for row in (named.get('issues') if named.get('issues') is not None
                            else (arguments[0] if arguments else []) or [])]
        severities = [str(row.get('severity') or '') for row in rows]
        required = sum(1 for one in severities if one in ('major', 'moderate'))
        return {'accepted': bool((slot.last('submit_editor') or {}).get('accepted')),
                'closed': closed, 'issues': len(rows), 'required_changes': required,
                'suggestions': len(rows) - required,
                'summary': f'the editor grouped the findings into {len(rows)} issue(s).'}
    if slot.role == 'code-check':
        verdicts = [(named.get('verdict') if 'verdict' in named
                     else (arguments[1] if len(arguments) > 1 else ''))
                    for arguments, named in slot.given('submit_code_check')]
        return {'closed': closed, 'claims': _queued(slot, 'method_claims'),
                'confirmed': sum(1 for one in verdicts if one == 'confirmed'),
                'contradicted': sum(1 for one in verdicts if one == 'contradicted'),
                'not_shown': sum(1 for one in verdicts if one == 'not-shown'),
                'summary': f'the code check answered {len(verdicts)} claim(s).'}
    if slot.role == 'fix-check':
        verdicts = [(named.get('verdict') if 'verdict' in named
                     else (arguments[1] if len(arguments) > 1 else ''))
                    for arguments, named in slot.given('submit_fix_check')]
        return {'answered': len(verdicts), 'count': _queued(slot, 'fix_queue'),
                'fixed': sum(1 for one in verdicts if one == 'fixed'),
                'not_fixed': sum(1 for one in verdicts if one == 'not-fixed'),
                'cannot_tell': sum(1 for one in verdicts if one == 'cannot-tell'),
                'summary': summary}
    if slot.role == 'citation-worker':
        return {'judged': slot.count('submit_citation_verdict')}
    return {'closed': closed, 'summary': summary}


class _Seat:
    """What sits where the model sits, for one scripted run.

    One of these is the whole runner's script list: it is registered for every
    slot and dispatches on the task it is handed, because the slots a run plans
    are not known until the ingest. It claims the slot, builds the
    :class:`ScriptedSlot`, runs the script the caller named or the default for
    that role, and assembles the stage's answer out of the calls the script
    made.

    An exception out of a script is not swallowed: the lane dies as a model
    that crashed would, and the exception is kept here so the helper can raise
    it again when the run is over. A blocked folder is a true account of the
    run but a poor account of a script with a bug in it.
    """

    def __init__(self, scripts=None, refusal=ToolRefused, defaults=None, tokens=1000):
        self.scripts = dict(scripts or {})
        self.refusal = refusal
        self.defaults = DEFAULT_SCRIPTS if defaults is None else dict(defaults)
        #: What a seat spends when its script does not say: the run's flat number.
        self.tokens = int(tokens or 0)
        #: ``{slot: ScriptedSlot}`` — every agent this run ran, in order.
        self.slots = {}
        #: Every exception a script raised, as ``(slot, exception)``.
        self.raised = []

    def script_for(self, slot, role, agent):
        """The script this slot runs: the caller's by slot, agent, role or ``'*'``."""
        for key in (slot, agent, role, '*'):
            if key in self.scripts:
                return self.scripts[key]
        return self.defaults.get(role)

    def tokens_for(self, task):
        """What the seat that just ran spent: its own :meth:`ScriptedSlot.spend`.

        The runner asks this after the script returns, so a script that
        declared a spend is metered at that number and one that said nothing
        is metered at the run's flat number — which is what every scripted run
        did before a script could say.
        """
        slot = self.slots.get(str(task.label).split('#')[0])
        declared = getattr(slot, 'tokens', None)
        return self.tokens if declared is None else declared

    def code_of(self, task):
        """The claim code out of the brief, the one place an agent is given it."""
        found = CLAIM_CODE.search(str(task.prompt or ''))
        if not found:
            raise self.refusal('claim_agent', {'request_rejected': 'the brief for ' + task.label
                                               + ' carries no claim code'})
        return found.group(1)

    def __call__(self, tools, task):
        name = str(task.label).split('#')[0]
        taken = tools.claim(name, self.code_of(task))
        if isinstance(taken, dict) and 'request_rejected' in taken:
            raise self.refusal('claim_agent', taken)
        slot = ScriptedSlot(tools, task, taken['agent_token'], taken.get('role'),
                            index=len(self.slots), refusal=self.refusal)
        self.slots[name] = slot
        script = self.script_for(name, slot.role, task.agent.name)
        if script is None:
            return None
        try:
            given = script(slot)
        except BaseException as problem:  # noqa: BLE001 - kept, then raised again
            self.raised.append((name, problem))
            raise
        if given is NO_ANSWER:
            return None
        answer = _answer_of(slot)
        return {**answer, **given} if isinstance(given, dict) else answer


# -- what a scripted run left behind ----------------------------------------


class ScriptedRun:
    """One finished scripted run: its summary, its folder and its slots.

    The run is over by the time a caller holds this. :attr:`summary` is the
    dict :func:`peerreviewagents.review` returns, :attr:`folder` is the run
    folder and :attr:`review` the review folder inside it, and :attr:`slots`
    holds every :class:`ScriptedSlot` that ran — so a test can assert on what
    a script was handed and what it called, after the fact.
    """

    def __init__(self, paper, folder, summary, seat):
        self.paper = Path(paper)
        self.folder = Path(folder)
        self.workspace = self.folder / names.MANUSCRIPT_DIRECTORY
        #: The summary the starter returned: status, folders, tokens, counts.
        self.summary = dict(summary)
        #: The review folder inside the run folder, where the stages wrote.
        self.review = Path(self.summary.get('review') or self.folder)
        #: ``{slot: ScriptedSlot}`` — every agent that ran, in the order it ran.
        self.slots = dict(seat.slots)

    def __repr__(self):
        return (f'<{type(self).__name__} {self.status} '
                f'[{", ".join(self.slots) or "nothing ran"}] {self.folder}>')

    @property
    def status(self):
        """How the run ended: ``complete``, ``blocked``, and the rest."""
        return self.summary.get('status')

    @property
    def blocked_reason(self):
        """Why the run is blocked, or ``None`` where it is not."""
        return self.summary.get('blocked_reason')

    @property
    def ran(self):
        """The slots that ran, in order. The recorder is not one: it is this process."""
        return tuple(self.slots)

    def slot(self, name):
        """One slot's :class:`ScriptedSlot`, by name."""
        held = self.slots.get(str(name))
        if held is None:
            raise LookupError(repr(str(name)) + ' did not run in this run. The slots that ran: '
                              + (', '.join(self.slots) or 'none') + '.')
        return held

    def base(self):
        """The manuscript this run left behind, read back as a :class:`PaperBase`.

        ``rows`` are the map rows the Read stage wrote and ``manifest`` holds
        the reader's note under ``ai_read``. It is
        :func:`peerreviewagents.read_manuscript` on :attr:`workspace`, which a
        consumer may call itself; this is here so a test does not have to know
        where in the run folder the workspace is.
        """
        return paper_base.load(self.workspace)


class ScriptedRead(ScriptedRun):
    """A finished scripted run whose Read stage is what the caller came for."""

    @property
    def sealed(self):
        """The reader's own answer to ``seal_manuscript``, or ``None``.

        ``None`` where no reader ran — a folder whose manuscript was already
        sealed plans no Read stage — or where the script sealed nothing.
        """
        held = self.slots.get('reader')
        return held.last('seal_manuscript') if held else None


class ScriptedFixCheck(ScriptedRun):
    """A finished scripted fix check: the verdicts are in the folder."""

    def read(self):
        """The written check, read back with :func:`peerreviewagents.read_fix_check`."""
        from .runs import read_fix_check  # Local: `runs` is the reader of what this writes.

        return read_fix_check(self.folder)


class ScriptedReview(ScriptedRun):
    """A finished scripted review: the issues and the report are in the folder."""

    def read(self):
        """The written review, read back with :func:`peerreviewagents.read_run`."""
        from .runs import read_run  # Local: `runs` is the reader of what this writes.

        return read_run(self.folder)


# -- the three helpers ------------------------------------------------------


def scripted_read(paper, folder, reader=None, *, pieces=(), title='', supplements=None,
                  scripts=None, reviewers=1, arm='single', missing='', **plan):
    """Run a review on *paper* in *folder* whose Read stage is a script.

    *reader* is the reader's script: one callable taking its
    :class:`ScriptedSlot`. The default views every page, accounts for every
    outstanding piece and seals, which is the fixture most tests want; a script
    that means to exercise one repair writes that one instead. Anything else
    the arm plans runs its own default, because a run is not a stage — the
    manuscript this seals is read by a reviewer and recorded by the recorder,
    which is what makes the folder the shape a model run leaves.

    *pieces* are extra converter pieces to put in the draft, each in the shape
    :func:`peerreviewagents.engine.ingest.convert_paper` writes and merged over
    :data:`PIECE`, so ``{'kind': 'equation', 'latex': 'E = m c^{2',
    'number': '(1)'}`` is a piece. They go in where the converter's own end
    and before the reference list, in the order given; one that names a
    ``document`` other than ``paper.md`` is appended to that document instead,
    which is how a fixture gets a supplement. This is how a fixture holds the
    failures this stage exists for — a mangled equation, a split one, a figure
    with nothing behind its caption, debris left as a heading of its own —
    without a PDF that has them.

    *scripts* names the other slots' scripts, as :func:`scripted_review`
    documents them. Anything else in *plan* is
    :func:`peerreviewagents.review`'s: the default is the smallest run there
    is, one core reviewer in the single arm, because what this is for is the
    manuscript.

    ``missing=`` is a runner that cannot run anything, as
    :func:`scripted_review` documents it — a folder with no read in it at all,
    because a run blocked at start-up never reaches this stage. ``ran_as=`` is
    documented there too.

    Returns a :class:`ScriptedRead`.
    """
    named = dict(scripts or {})
    if reader is not None:
        if not callable(reader):
            raise TypeError('the third argument of scripted_read is the reader\'s script, one '
                            'callable taking its slot. Converter pieces go in pieces=.')
        named['reader'] = reader
    return _run(paper, folder, ScriptedRead, ReaderRefused, named,
                pieces=pieces, title=title, supplements=supplements,
                reviewers=reviewers, arm=arm, missing=missing, **plan)


def scripted_fix_check(paper, folder, problems, scripts=None, *, title='', supplements=None,
                       missing='', **plan):
    """Run a fix check on *paper* against *problems* in *folder*, from a script.

    *problems* is the ``--problems`` file: a path to one, or the document
    itself — a list of problem rows or an object with ``problems`` — which is
    written to ``<folder>/problems.json`` and read back from there, so a test
    does not have to write the file itself. Either way the run validates it
    against :mod:`peerreviewagents.problems`, so a row the check cannot look
    for raises :class:`CheckRefused` naming every reason rather than being
    checked against nothing.

    The new draft is *read* before it is checked, by the Read stage, because a
    verdict quotes the lines of this draft and there are no lines until the
    manuscript is sealed. The default reader seals it; ``{'reader': …}`` in
    *scripts* is how a fixture reads it differently.

    *scripts* names each lane's script, as :func:`scripted_review` documents
    them. How many lanes there are is not a caller's to choose: the server
    plans one per batch of problems, up to its own cap, and each one is served
    its own queue — ``slot.fix_queue()`` is the problems that lane is to
    answer, and only those.

    A lane that answers nothing, or dies, does not block the check: its
    problems are written down as not checked with that lane named as the
    cause, and the written check says ``incomplete`` with the reason. Nor does
    a reader that fails — the draft is sealed as converted and the check runs
    over the converter's own text, with ``read`` in the result saying the
    reader failed. The same is true of a review: both are the one stage with a
    fallback behind it.

    ``tokens=``, the ceilings, ``ran_as=`` and ``missing=`` work as in
    :func:`scripted_review`.

    Returns a :class:`ScriptedFixCheck`.
    """
    folder = Path(folder)
    if isinstance(problems, (str, Path)):
        path = Path(problems)
    else:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / 'problems.json'
        path.write_text(json.dumps(problem_list.normalize(problems), indent=2) + '\n',
                        encoding='utf-8')
    return _run(paper, folder, ScriptedFixCheck, CheckRefused, scripts,
                title=title, supplements=supplements, problems=str(path),
                missing=missing, **plan)


def scripted_review(paper, folder, scripts=None, *, title='', supplements=None,
                    reviewers=1, arm='reviewers-only', missing='', offline=False,
                    lookups=None, references=None, **plan):
    """Run a review on *paper* in *folder* with a script in every seat.

    *scripts* is ``{key: script}``, where a script is one callable taking its
    :class:`ScriptedSlot` and a key is

    * a slot — ``'core-1'``, ``'editor'``, ``'reader'``, ``'code-check'``;
    * an agent definition's name — ``'core-reviewer'``, ``'fix-check'``;
    * a role — ``'core'``, ``'specialist'``, ``'editor'``, ``'reader'``;
    * or ``'*'``, for every slot the run plans,

    in that order of preference. A slot no key names runs the default for its
    role — :data:`DEFAULT_SCRIPTS` — so ``scripted_review('paper.pdf', folder)``
    writes a whole review folder with no script at all, and a fixture writes a
    script only for the slot it cares about.

    A script normally returns nothing: the stage's answer is read off the calls
    it made. Returning a dict overrides fields of that answer, and returning
    :data:`NO_ANSWER` stands in for an agent that worked and then said nothing,
    which the orchestrator retries once and then blocks over — the way to a
    *blocked* folder. An exception out of a script kills its lane, as a model
    that crashed would, and is raised again from this call when the run is
    over.

    Every core, specialist and editor seat calls ``slot.whole_paper()`` before
    it submits anything: the server refuses a submission from a seat it has
    not served the whole manuscript to, by the same rule a model meets. The
    defaults do it first thing, and a script that skips it is refused.

    What a seat spends is ``tokens=`` — one number for the run, overridden per
    seat by ``slot.spend(n)`` inside a script. The ceilings in *plan*
    (``per_run_tokens``, ``per_agent_tokens``) are enforced against it: a seat
    that spends more than the ceiling the panel handed it ends over the
    ceiling with its answer dropped, which the orchestrator retries once and
    then blocks over, as it does for a real session cut off mid-stream.

    *arm* and *reviewers* are the plan, and anything else in *plan* is
    :func:`peerreviewagents.review`'s — ``tracks``, ``code``,
    ``citation_workers``, the token ceilings. The default is the smallest
    review that writes a whole folder: one core reviewer and the editor, no
    specialists. ``arm='full-two-track'`` with ``code=`` adds the code lane and
    the ``code-check`` slot, which is scriptable like any other.

    ``ran_as=`` is ``{slot: model}`` for the slots whose session answered as a
    model other than the one they were assigned, which is the way to a run
    whose ``read_run()`` names a substitution; ``''`` is a session whose output
    named no model. Every slot left out is seen running its assigned model.

    A folder whose manuscript is already sealed — one :func:`scripted_read`
    left behind — plans no Read stage, which is how a fixture reviews a
    manuscript a reader read.

    ``missing=`` is a run blocked at start-up because there is nothing to run
    the agents with, which is the folder a machine with no harness installed
    leaves: the line given is what ``claude is not installed`` would be, and
    the run is opened, identified and marked blocked through the starter's own
    path for it. Nothing is ingested and no seat is reached, so the folder
    holds ``startup.json`` with the line under ``problems``, a
    ``runtime.json`` with no agents in it, and a status of ``blocked`` at the
    ``startup`` stage — the only run folder whose ``manuscript`` state is
    ``absent``. Returned rather than raised, because the folder is what the
    call was for.

    ``offline=True`` runs it with no network at all: every lookup the run would
    make — the citation ledger's reference lookups, a reviewer's
    ``fetch_source`` — fails the way it fails on a machine with no route out,
    and no socket is opened. An arm that runs the citations lane
    (``full-two-track``) then reaches the end of that lane in seconds rather
    than waiting out the retry gaps between attempts, and the folder says the
    references are unchecked because nothing could be reached:
    ``citations/stages.json`` carries ``hosts_reached: false`` and the reason
    under ``unchecked_reason``, and the ledger's problem lines say it in words.
    This is the supported way for a consumer's suite to cover the lane: a test
    that left the lookups real either reached the live indexes or, behind a
    firewall, spent minutes of its own on a lane that was never going to
    answer.

    ``lookups=`` is the other way to cover that lane: a
    :class:`CannedLookups`, which answers the reference lookups off a table a
    fixture builds rather than off a network, so the lane *resolves* — a
    reference with a title and a year, a work no index holds, a DOI that is not
    registered, an abstract and a full text a worker can quote. The answers go
    in at the transport, so the run's own resolver asks the questions and
    decides what each answer means. ``lookups=`` and ``offline=True`` are not
    given together: one is a network that answers and the other is no network
    at all.

    ``references=`` is the bibliography the ledger is built over, as a list of
    dicts shaped like :data:`REFERENCE` — a title, a label, a year, a DOI. A
    fixture needs it where what it is about is a *printed* detail: a DOI the
    paper printed and no registry holds, say, or a printed year the record
    disagrees with. Given, it replaces what the conversion read out of the
    manuscript, and the markers in the text attach to it by label.

    Returns a :class:`ScriptedReview`.
    """
    return _run(paper, folder, ScriptedReview, ReviewRefused, scripts,
                title=title, supplements=supplements, reviewers=reviewers, arm=arm,
                missing=missing, offline=offline, lookups=lookups,
                references=references, **plan)


def _no_network(request, timeout=None):
    """Every request failing the way it fails with no route out of the machine.

    The opener an ``offline=True`` run is given, for the citation ledger's
    lookups and for a reviewer's source fetches alike. ``URLError`` over
    ``ENETUNREACH`` is what :mod:`urllib` raises there, and the transport turns
    it into the ``unavailable`` status either way — so a test that asks for an
    offline run exercises the same path a user behind a firewall meets, and
    opens no socket while doing it.
    """
    raise urllib.error.URLError(OSError(errno.ENETUNREACH, 'Network is unreachable'))


#: An arXiv answer with no entries in it: a feed that came back and held
#: nothing, which is what an index that was asked and found nothing looks like.
EMPTY_FEED = '<?xml version="1.0" encoding="UTF-8"?>\n<feed xmlns="http://www.w3.org/2005/Atom">' \
             '<title>arXiv Query</title></feed>'
#: One archive answer, as the open-access mirrors give it: JATS with a body.
#: The lane reads the ``<body>`` alone — front matter is not full text — so a
#: canned full text is wrapped in one.
ARCHIVE = '<?xml version="1.0" encoding="UTF-8"?>\n<article><front/><body><p>{body}</p></body>' \
          '</article>'


class CannedLookups:
    """Canned answers for the reference lookups a run's citation lane makes.

    An opener, in the shape :mod:`urllib` openers take, handed to a scripted
    run as ``lookups=``::

        from peerreviewagents import CannedLookups, citation_judge, scripted_review

        lookups = CannedLookups().resolved(
            '10.1234/widgets', 'Reliable widget placement', year=2020,
            first_author='Ada Example', venue='Synthetic Journal',
            abstract='Widgets placed by the rule below held their position …',
            pmcid='PMC1234567', full_text='The body of the article, as an archive holds it …')

        review = scripted_review(paper, folder, {'citation-worker': citation_judge},
                                 arm='full-two-track', lookups=lookups)

    Nothing opens a socket, and nothing here is a second implementation of the
    lane. The answers go in where the network's would — the run's own resolver
    asks the questions, reads the bodies, decides what each answer means,
    caches each one in the run folder and writes the table — so a fixture built
    on this exercises the resolution rules themselves rather than a copy of
    their conclusions.

    A work this holds is one the indexes hold: Crossref answers its record for
    the DOI and for a bibliographic title search, the DOI resolver answers that
    the DOI resolves, and Europe PMC answers the article, its ``pmcid`` and its
    open-access full text. The lane resolves the reference, compares what the
    paper printed against the record, and stores the abstract and the full text
    as the source text a citation worker is then handed — which is what a
    ``supports`` verdict with a quoted passage needs.

    A DOI or title it does not hold is a work every index was asked about and
    none carried: 404 from Crossref and from its agency index, an empty title
    search at both indexes, and a DOI that resolves. That is ``not located`` —
    a real work outside these indexes, which is what a book, a standard or a
    thesis is — and never ``exists: 'no'``. :meth:`not_located` says so
    explicitly where a fixture means to.

    :meth:`unregistered` is the other one: the DOI resolver answering that it
    has no handle for that DOI, which is the only answer the lane reads as
    "there is no such work". It needs the paper to have *printed* the DOI, so
    the reference carrying it goes in ``references=``.

    Every answer here is an HTTP answer, from a host that was reached and
    replied. A run where nothing could be reached at all is ``offline=True``
    instead, and the two are not given together.
    """

    def __init__(self):
        self._works = []
        self._unregistered = set()
        self._absent = set()
        #: Every URL that was asked for, in order, so a test can hold the lane
        #: to the questions it says it asks.
        self.urls = []

    def __repr__(self):
        return (f'<{type(self).__name__} {len(self._works)} work(s), '
                f'{len(self._unregistered)} unregistered DOI(s)>')

    # --- what the indexes hold ---------------------------------------------

    def resolved(self, doi, title, *, year='', first_author='', venue='',
                 kind='journal-article', abstract='', pmcid='', full_text=''):
        """Hold one work the indexes carry, and answer every leg about it.

        *doi* and *title* are what Crossref answers with, and what the lane
        compares the paper's printed details against: a reference that prints a
        different year than *year* is resolved *and* mismatched, which is the
        reading a fixture of a wrong reference needs.

        ``abstract=`` is the source text the row carries, and ``pmcid=`` with
        ``full_text=`` the open-access body beside it — Europe PMC answers the
        article as open access, and the archive answers that text, so the row's
        stored source is an abstract and a full text exactly as a live run's
        would be. The passage a worker quotes has to be in one of them.

        Returns ``self``, so these chain.
        """
        key = self._key(doi)
        name = citation_ledger.normal(title)
        if not name:
            raise ValueError('A canned work needs the title an index holds for it')
        if key in self._unregistered or ('doi', key) in self._absent or (
                'title', name) in self._absent:
            raise ValueError('That work is already canned as one no index holds: ' + key)
        work = {'doi': key, 'title': str(title).strip(), 'name': name, 'year': str(year or ''),
                'first_author': str(first_author or ''), 'venue': str(venue or ''),
                'kind': str(kind or 'journal-article'), 'abstract': str(abstract or ''),
                'pmcid': str(pmcid or '').upper(), 'full_text': str(full_text or '')}
        if work['full_text'] and not work['pmcid']:
            raise ValueError('A canned full text needs the pmcid the archive holds it under')
        self._works = [one for one in self._works if one['doi'] != key] + [work]
        return self

    def unregistered(self, doi):
        """Hold one DOI the DOI resolver has no handle for: ``exists: 'no'``.

        The strongest thing the table says, and the only answer that makes it:
        Crossref has no record, no agency has registered the DOI, the resolver
        has no handle for it, and a title search finds nothing. The paper has
        to have printed the DOI for the lane to ask — a DOI it did not print is
        not its claim — so the reference carrying it goes in ``references=``.

        Returns ``self``.
        """
        key = self._key(doi)
        if any(one['doi'] == key for one in self._works):
            raise ValueError('That DOI is already canned as a work an index holds: ' + key)
        self._unregistered.add(key)
        return self

    def not_located(self, doi='', title=''):
        """Say plainly that every index answered and none carried this work.

        The default for a DOI or a title nothing here holds, written down: a
        fixture that means ``not located`` says so rather than relying on an
        absence, and a later :meth:`resolved` of the same work raises instead
        of quietly changing what the fixture is about.

        Returns ``self``.
        """
        if doi:
            key = self._key(doi)
            if any(one['doi'] == key for one in self._works) or key in self._unregistered:
                raise ValueError('That DOI is already canned as something else: ' + key)
            self._absent.add(('doi', key))
        name = citation_ledger.normal(title) if title else ''
        if name:
            if any(one['name'] == name for one in self._works):
                raise ValueError('That title is already canned as a work an index holds')
            self._absent.add(('title', name))
        if not doi and not name:
            raise ValueError('Name the DOI or the title no index holds')
        return self

    @staticmethod
    def _key(doi):
        """One DOI as the lane will put it in a URL, which is how it is keyed."""
        key = citation_ledger.clean_doi(doi)
        if not key:
            raise ValueError('That is not a DOI this version will look up: ' + str(doi)[:80])
        return key

    # --- the opener --------------------------------------------------------

    def __call__(self, request, timeout=None):
        """One lookup, answered off the table. No socket is opened.

        The signature is the transport's: a :class:`urllib.request.Request` and
        the timeout the lane bounds it with, answered with a readable body or
        raised as an :class:`urllib.error.HTTPError`, which is what the real
        opener does and what the lane's statuses are read off.
        """
        url = getattr(request, 'full_url', str(request))
        self.urls.append(url)
        answer = self._answer(url)
        if answer is None:
            # A host that answered, with nothing there. Not an `OSError`: that
            # is a host that could not be reached, and a run where nothing can
            # be reached is `offline=True` rather than a table of answers.
            raise urllib.error.HTTPError(url, 404, 'Not Found', None, None)
        status, payload = answer
        body = io.BytesIO(payload.encode('utf-8') if isinstance(payload, str)
                          else json.dumps(payload).encode('utf-8'))
        if status != 200:
            raise urllib.error.HTTPError(url, status, 'Not Found', None, body)
        return body

    def _answer(self, url):
        """``(status, payload)`` for one URL, or ``None`` for a plain 404."""
        parts = urllib.parse.urlsplit(url)
        host, path = parts.netloc.casefold(), parts.path
        query = urllib.parse.parse_qs(parts.query)
        if host == 'doi.org' and path.startswith('/api/handles/'):
            doi = urllib.parse.unquote(path[len('/api/handles/'):]).casefold()
            if doi in self._unregistered:
                # 404 *and* the code: the lane reads "no such DOI" off both,
                # because a rate limiter in front of the resolver answers a
                # status with whatever body it likes.
                return 404, {'responseCode': citation_ledger.HANDLE_NOT_FOUND, 'handle': doi}
            return 200, {'responseCode': citation_ledger.HANDLE_FOUND[0], 'handle': doi,
                         'values': []}
        if host == 'api.crossref.org':
            return self._crossref(path, query)
        if host == 'www.ebi.ac.uk':
            return self._europepmc(path, query)
        if host == 'eutils.ncbi.nlm.nih.gov':
            return self._archive(''.join(query.get('id') or ()))
        if host == 'export.arxiv.org':
            return 200, EMPTY_FEED
        return None

    def _crossref(self, path, query):
        """The record for a DOI, which agency registered it, or a title search."""
        if path.startswith('/works/'):
            rest = urllib.parse.unquote(path[len('/works/'):])
            agency = rest.endswith('/agency')
            work = self._work(doi=rest[:-len('/agency')] if agency else rest)
            if work is None:
                return None
            if agency:
                return 200, {'status': 'ok', 'message': {
                    'DOI': work['doi'], 'agency': {'id': 'crossref', 'label': 'Crossref'}}}
            return 200, {'status': 'ok', 'message': self._message(work)}
        if path.rstrip('/') == '/works':
            work = self._work(title=''.join(query.get('query.bibliographic') or ()))
            return 200, {'status': 'ok',
                         'message': {'items': [self._message(work)] if work else []}}
        return None

    def _europepmc(self, path, query):
        """The article for a DOI or a title, and its open-access full text."""
        stem = '/europepmc/webservices/rest/'
        if not path.startswith(stem):
            return None
        rest = path[len(stem):]
        if rest == 'search':
            asked = ''.join(query.get('query') or ())
            found = re.search(r'DOI:"([^"]+)"', asked)
            work = (self._work(doi=found.group(1)) if found
                    else self._work(title=asked))
            hits = [self._hit(work)] if work else []
            return 200, {'hitCount': len(hits), 'resultList': {'result': hits}}
        if rest.endswith('/fullTextXML'):
            return self._archive(urllib.parse.unquote(rest[:-len('/fullTextXML')]))
        return None

    def _archive(self, pmcid):
        """The full text one archive holds for a ``PMC`` identifier, or nothing."""
        wanted = str(pmcid or '').upper()
        work = next((one for one in self._works
                     if one['full_text'] and one['pmcid'] and one['pmcid'] == wanted), None)
        if work is None:
            return None
        body = work['full_text'].replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
        return 200, ARCHIVE.format(body=body)

    def _work(self, doi='', title=''):
        """The canned work one DOI or one title query names, or ``None``.

        A title query is matched on the normalized title rather than on the
        exact string, because the query the lane sends is the title squeezed
        and cut at a word — and an index answers a near miss, which is why the
        lane corroborates a search hit against the printed author and year.
        """
        if doi:
            key = citation_ledger.clean_doi(doi)
            return next((one for one in self._works if key and one['doi'] == key), None)
        asked = citation_ledger.normal(title)
        if len(asked) < citation_ledger.MIN_SEARCH_TITLE:
            return None
        return next((one for one in self._works
                     if one['name'] in asked or asked in one['name']), None)

    def _message(self, work):
        """One canned work as a Crossref ``message``."""
        names = work['first_author'].split()
        message = {'DOI': work['doi'], 'title': [work['title']], 'type': work['kind'],
                   'container-title': [work['venue']] if work['venue'] else []}
        if names:
            message['author'] = [{'given': ' '.join(names[:-1]), 'family': names[-1]}]
        if work['year']:
            message['issued'] = {'date-parts': [[int(work['year'])]]}
        if work['abstract']:
            message['abstract'] = work['abstract']
        return message

    def _hit(self, work):
        """One canned work as a Europe PMC search hit, in its own field names."""
        return {'source': 'MED', 'id': work['pmcid'] or work['doi'], 'doi': work['doi'],
                'pmcid': work['pmcid'] or None, 'title': work['title'],
                'authorString': (work['first_author'] + ' et al.'
                                 if work['first_author'] else ''),
                'firstPublicationDate': (work['year'] + '-01-01') if work['year'] else None,
                'journalTitle': work['venue'], 'abstractText': work['abstract'],
                # Open access is what lets the lane ask for the body at all, so
                # it says so exactly where there is a body to ask for.
                'isOpenAccess': 'Y' if work['full_text'] else 'N',
                'pubTypeList': {'pubType': ['journal article']}}


def _run(paper, folder, held, refusal, scripts, *, pieces=(), title='', supplements=None,
         problems=None, tokens=1000, missing='', offline=False, lookups=None,
         references=None, ran_as=None, **plan):
    """One scripted run, start to finish, through the orchestrator.

    The whole of what the three helpers share: the draft pre-written where a
    fixture asked for pieces or a title of its own, the seat registered as the
    runner's one script, the run driven by the starter exactly as a model run
    is, and the refusals a script met raised again once the folder is written.

    *missing* is a runner that cannot run anything, which is the one start-up
    failure that is an outcome rather than a caller's mistake: the run is
    returned instead of raised, because the folder it wrote is what the caller
    came for. Every other start-up refusal still raises.

    *offline* hands the server :func:`_no_network` as the opener every lookup
    goes through, for the length of this run and no longer: the previous opener
    is put back afterwards, the way the attached run is. *lookups* goes in at
    the same seam and is the same arrangement with answers in it, so the two
    are exclusive — a table of answers is not a machine with no route out.

    *ran_as* is ``{slot: model}`` for the slots seen running something other
    than their plan, with ``''`` for one whose session named no model.
    """
    paper, folder = Path(paper), Path(folder)
    ran_as = dict(ran_as or {})
    if lookups is not None and offline:
        raise ValueError('offline=True is no network at all and lookups= is a network that '
                         'answers: give one or the other, not both')
    _prepare(paper, folder, pieces, title, supplements, references)
    seat = _Seat(scripts, refusal, tokens=tokens)
    runner = agent_runner.ScriptedRunner(
        {'*': seat}, tokens=seat.tokens_for, missing=missing,
        ran_as=lambda task: ran_as.get(task.label.split('#')[0], task.model))
    # One process serves one run: an ingest is refused while another run is
    # attached, and the run this opens is detached again after. A consumer's
    # suite drives several of these in one process, and a server that is still
    # holding the last one refuses the next ingest rather than running it.
    attached = srv.STATE.get('run')
    opener = srv.STATE.get('opener')
    srv.STATE['run'] = None
    if offline:
        srv.STATE['opener'] = _no_network
    elif lookups is not None:
        srv.STATE['opener'] = lookups
    try:
        if problems is None:
            summary = starter.review(str(paper), str(folder), runner=runner, **plan)
        else:
            summary = starter.check_fixes(str(paper), str(folder), problems, runner=runner,
                                          **plan)
    except ValueError as refused:
        # A plan no run can be made from — a manuscript that is not there, a
        # problems file the server will not read. Nothing ran and nothing was
        # written, which is a caller's mistake and not a run that stopped.
        raise refusal('ingest', {'request_rejected': str(refused)}) from refused
    finally:
        srv.STATE['run'] = attached
        srv.STATE['opener'] = opener
    if seat.raised:
        slot, problem = seat.raised[0]
        raise problem
    stopped = str(summary.get('blocked_reason') or '')
    if summary.get('stage') == 'startup' and stopped and stopped != str(missing):
        raise refusal('ingest', {'request_rejected': stopped})
    return held(paper, folder, summary, seat)


def _prepare(paper, folder, pieces, title, supplements, references=None):
    """Convert the paper into the run's workspace, where a fixture asked for that.

    A run converts the PDF itself, and reuses a draft that is already in the
    workspace rather than converting over it — which is what lets a fixture put
    its own pieces, its own title or its own bibliography in the draft the Read
    stage then reads. A call that asks for none of that leaves the conversion
    to the run.
    """
    workspace = folder / names.MANUSCRIPT_DIRECTORY
    if (workspace / 'manifest.json').is_file():
        return  # Already sealed: this run plans no Read stage and no draft.
    if not (pieces or title or supplements or references):
        return
    draft = convert_paper(str(paper), workspace, title=title or None,
                          supplements=supplements)
    if references is not None:
        # The bibliography the citation ledger is built over. Replaced rather
        # than added to: what a fixture is about is the reference list it named,
        # and a converted list beside it would be uses of references nobody
        # wrote down.
        draft['references'] = [_reference(one, index)
                               for index, one in enumerate(references, start=1)]
    for piece in pieces:
        piece = {**PIECE, **dict(piece)}
        document = str(piece.get('document') or paper_base.MAIN_DOCUMENT)
        piece['document'] = document
        into = draft['documents'].setdefault(document, [])
        if document == paper_base.MAIN_DOCUMENT:
            at = next((index for index, one in enumerate(into)
                       if str(one.get('section')) == 'References'), len(into))
            into.insert(at, piece)
        else:
            into.append(piece)
    write(workspace / DRAFT_FILE, draft)
