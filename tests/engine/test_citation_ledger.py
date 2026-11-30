"""The citation ledger, offline: what each stage writes and what it refuses to say.

Every lookup here is answered from a table in the test. Nothing opens a socket
and nothing calls a model: stages 1 and 2 of the ledger have no model in them at
all, and stage 3's rules — a passage has to be in the source text, a row with no
source text can only be "cannot tell" — are enforced by the server rather than
asked for in a prompt, which is what makes them testable without one.

The four readings these tests pin are the four the ledger exists to keep apart:

* a reference nothing indexes is ``exists: no``,
* a reference whose printed year disagrees with the indexed record is resolved
  *and* mismatched,
* a reference whose lookups never answered is ``could not check`` — never
  ``no``, because a rate limit is not evidence about a paper,
* a use with no source text behind it can only be ``cannot tell``.
"""

from __future__ import annotations

import io
import json
import time
import urllib.error
import urllib.parse

import pytest

from manuscripts import build_base
from peerreviewagents.engine import citation_ledger as cl
from peerreviewagents.engine import external_evidence as ev

TITLE = 'Hippocampal replay during quiet rest'
FAKE_TITLE = 'Synthetic scaffolds for retinal regeneration in zebrafish'


def _body(payload):
    """A fake response body: a string as itself, anything else as JSON."""
    return (payload if isinstance(payload, str) else json.dumps(payload)).encode('utf-8')


#: What ``https://doi.org/api/handles/{doi}`` answers for a DOI the resolver has
#: no handle for: HTTP 404 with ``responseCode: 100`` in the body. This is the
#: only answer the ledger reads as "that identifier does not exist", so every
#: test that wants ``exists: no`` has to put it on the table.
NO_HANDLE = ('doi.org/api/handles', (404, {'responseCode': 100, 'handle': 'x'}))
#: And the same route for a DOI that does resolve: 1, success.
HANDLE = ('doi.org/api/handles', {'responseCode': 1, 'values': []})


class Net:
    """Every lookup answered from a table of URL fragments. No socket is opened.

    ``answers`` is checked in order, so a more specific fragment goes first.
    A payload that is an int is raised as that HTTP status with no body, a
    ``(status, payload)`` pair is raised as that status *with* the payload as
    its body — which is how the DOI handle API says "no such handle", a 404
    whose body carries ``responseCode: 100`` — and a fragment in ``fail``
    raises ``OSError``, the transport failure the ledger has to read as "could
    not check" rather than as a missing paper.
    """

    def __init__(self, answers=(), fail=()):
        self.answers = list(answers)
        self.fail = list(fail)
        self.urls: list[str] = []
        #: The timeout each request was given, so a test can hold the ledger to
        #: a bound of its own rather than to the transport's default.
        self.timeouts: list = []

    def __call__(self, request, timeout=None):
        url = request.full_url
        self.urls.append(url)
        self.timeouts.append(timeout)
        assert 'mailto' not in url.lower(), 'a lookup must not carry an address'
        for fragment in self.fail:
            if fragment in url:
                raise OSError('temporary failure in name resolution')
        for fragment, payload in self.answers:
            if fragment in url:
                if isinstance(payload, int):
                    raise urllib.error.HTTPError(url, payload, 'no', None, None)
                if isinstance(payload, tuple):
                    status, payload = payload
                    raise urllib.error.HTTPError(url, status, 'no', None,
                                                 io.BytesIO(_body(payload)))
                return io.BytesIO(_body(payload))
        raise urllib.error.HTTPError(url, 404, 'Not Found', None, None)


def crossref_work(doi, title, year, author='Lin', venue='Journal of Neuroscience',
                  abstract=None):
    """One Crossref ``/works/{doi}`` answer."""
    return {'message': {'DOI': doi, 'title': [title],
                        'author': [{'given': 'Mei', 'family': author}],
                        'issued': {'date-parts': [[int(year)]]},
                        'container-title': [venue], 'type': 'journal-article',
                        **({'abstract': abstract} if abstract else {})}}


def crossref_search(items):
    return {'message': {'items': items}}


def europepmc(hits):
    return {'hitCount': len(hits), 'resultList': {'result': hits}}


#: The reference every fixture here cites when a test does not name its own.
REPLAY = {'id': 'r1', 'label': '1', 'title': TITLE, 'year': '2019',
          'first_author': 'Lin, M.', 'doi': '10.1234/replay',
          'raw': '1. Lin M. ' + TITLE + '. Journal of Neuroscience, 2019.'}


def listed(references=None):
    """The reference list a fixture uses: the one given, or the default one."""
    return [REPLAY] if references is None else list(references)


def paper(tmp_path, references=None, text=None):
    """A manuscript with one citing paragraph, written as a workspace.

    The citing sentence is a line of ``paper.md`` here, as it is in a real
    import, because the row the fill stage writes is keyed by the line the
    sentence sits on and a dict of invented ids would not exercise that.
    """
    sentence = text or 'Replay has been reported during quiet rest [1].'
    return build_base(tmp_path / 'manuscript',
                      [{'kind': 'heading', 'text': 'Introduction',
                        'section': 'Introduction'},
                       {'kind': 'paragraph', 'section': 'Introduction', 'text': sentence}],
                      references=listed(references))


def filled(tmp_path, references=None, text=None):
    ledger = cl.Ledger(tmp_path / 'review')
    cl.build(ledger, paper(tmp_path, references, text), listed(references))
    return ledger


def lookups(tmp_path, net, limit=600):
    return cl.Lookups(tmp_path / 'review' / 'citations' / 'lookups', opener=net, limit=limit)


# -- stage 1 ----------------------------------------------------------------


def test_every_reference_gets_a_row_with_or_without_a_doi(tmp_path):
    """A reference with no DOI is still a row. Sampling is what the ledger replaces."""
    references = [{'id': 'r1', 'label': '1', 'title': TITLE, 'year': '2019',
                   'doi': '10.1234/replay', 'raw': '1. Lin M. ' + TITLE + ', 2019.'},
                  {'id': 'r2', 'label': '2', 'title': 'A book with no identifier',
                   'year': '1998', 'raw': '2. Ross P. A book with no identifier. Press, 1998.'}]
    ledger = filled(tmp_path, references,
                    'Both claims rest on earlier work [1], [2].')
    rows = {row['row_id']: row for row in ledger.rows()}
    assert 'ref:r1' in rows and 'ref:r2' in rows
    assert rows['ref:r2']['printed']['doi'] is None
    uses = [row for row in rows.values() if row['kind'] == 'use']
    assert {row['reference_id'] for row in uses} == {'r1', 'r2'}
    assert all(row['sentence'] and row['document'] == 'paper.md' and row['line'] == 3
               for row in uses)
    totals = cl.counts(ledger)
    assert (totals['references'], totals['uses']) == (2, 2)
    # Stage 1 reads the manuscript and nothing else: no model, no network.
    assert totals['lookups'] == 0
    assert ledger.state()['fill']['done'] is True


def test_filling_twice_keeps_what_later_stages_wrote(tmp_path):
    """Resumable: a second fill adds the new rows and overwrites nothing."""
    ledger = filled(tmp_path)
    net = Net([('/works/', crossref_work('10.1234/replay', TITLE, '2019')),
               ('DOI%3A', europepmc([]))])
    cl.resolve(ledger, lookups(tmp_path, net))
    again = cl.build(ledger, paper(tmp_path), listed())
    assert again['added'] == 0
    row = {row['row_id']: row for row in ledger.rows()}['ref:r1']
    assert row['resolution']['exists'] == 'yes', 'the fill must not erase the lookup'


# -- stage 1: the marker-to-reference links the reader hands over -----------
#
# ``rustypaper`` has the printed page in front of it — the superscript spans
# that say a bare ``3`` is a citation and not an exponent, and the
# bibliography it parsed the labels out of — so it matches each marker to the
# entry it cites and rewrites the marker as a link to that entry's anchor. The
# fill stage takes those links. The fixtures below are that markup as the
# reader emits it; nothing here re-derives a match the reader already made.


#: Three numbered references, as the reader's own labels reach ``paper.json``.
NUMBERED = [{'id': 'r1', 'label': '1', 'title': TITLE, 'year': '2019',
             'first_author': 'Lin, M.', 'doi': '10.1234/replay',
             'raw': '1. Lin M. ' + TITLE + '. Journal of Neuroscience, 2019.'},
            {'id': 'r2', 'label': '2', 'title': 'Sharp waves in the sleeping cortex',
             'year': '2015', 'first_author': 'Oyama, K.',
             'raw': '2. Oyama K. Sharp waves in the sleeping cortex. Neuron, 2015.'},
            {'id': 'r3', 'label': '3', 'title': 'CGRP receptor blockade in migraine',
             'year': '2021', 'first_author': 'Ruiz, A.',
             'raw': '3. Ruiz A. CGRP receptor blockade in migraine. Brain, 2021.'}]


def uses_of(ledger):
    """Every use row, in the order the fill stage wrote it."""
    return [row for row in ledger.rows() if row['kind'] == 'use']


def test_a_superscript_citation_the_reader_linked_becomes_a_use(tmp_path):
    """The Nature-style citation this release exists for.

    A superscript ``3`` is a citation on the page and a digit beside a word
    once the page is flattened, so the matching has to be done where the
    superscript still exists. It is: the reader links the marker to the entry
    and the fill stage reads the link, which is why a paper that cites this way
    now has use rows at all. The marker is quoted back bare, the way the paper
    prints it, and the sentence the row carries has no markup in it — a
    specialist judging the claim reads what the page says.
    """
    ledger = filled(tmp_path, NUMBERED,
                    'The receptor was blocked[3](#ref-3). The effect held for an hour.')
    uses = uses_of(ledger)
    assert len(uses) == 1, 'one citation, one row'
    assert (uses[0]['reference_id'], uses[0]['marker']) == ('r3', '3')
    assert uses[0]['derivation'] == 'reader-link'
    assert uses[0]['sentence'] == 'The receptor was blocked3.'
    assert cl.counts(ledger)['uses'] == 1


def test_a_bracketed_run_the_reader_linked_keeps_its_brackets_and_counts_once(tmp_path):
    """A linked bracketed run is read from the links, not twice.

    The reader links a bracketed run only when every part of it is a label it
    knows, and then the markup sits inside the brackets the paper printed. The
    printed brackets are the only thing left that tells this run from a
    superscript one, so they are what the marker keeps — and the digits the
    links covered are blanked out of the text the bracket scan then reads, so
    the run yields two rows and not four.
    """
    ledger = filled(tmp_path, NUMBERED,
                    'Earlier work agrees [[1](#ref-1), [2](#ref-2)].')
    uses = uses_of(ledger)
    assert [(row['reference_id'], row['marker'], row['derivation']) for row in uses] == [
        ('r1', '[1]', 'reader-link'), ('r2', '[2]', 'reader-link')]
    assert uses[0]['sentence'] == 'Earlier work agrees [1, 2].'


def test_a_run_the_reader_left_whole_is_still_read_here(tmp_path):
    """What the reader does not link, the fill stage still finds itself.

    ``[1, 42]`` arrives unlinked because ``42`` is not a label this paper's
    bibliography has, and dropping the run for that reason would hide both the
    citation that is fine and the one that is the problem. The bracket reading
    this module always did is what covers it: one matched use, one unmatched.
    """
    ledger = filled(tmp_path, NUMBERED,
                    'One of these is in the list and one is not [1, 42].')
    uses = uses_of(ledger)
    assert [(row['reference_id'], row['marker'], row['derivation']) for row in uses] == [
        ('r1', '[1]', 'marker-numeric'), (None, '[42]', 'marker-unmatched')]


def test_a_link_to_a_label_no_reference_row_carries_is_recorded(tmp_path):
    """A link whose label is in no reference row is a finding, not a dropped row.

    The reader reads its labels off this paper's own bibliography, so a link to
    ``7`` in a ledger whose reference rows stop at ``3`` means the reader and
    the reference list disagree about the list — something about the
    extraction, worth a row saying so rather than silence.
    """
    ledger = filled(tmp_path, NUMBERED, 'A claim with a stale link[7](#ref-7).')
    uses = uses_of(ledger)
    assert [(row['reference_id'], row['marker'], row['derivation']) for row in uses] == [
        (None, '7', 'reader-link-unmatched')]
    assert uses[0]['sentence'] == 'A claim with a stale link7.'


def test_author_year_citations_are_matched_as_they_always_were(tmp_path):
    """Author–year is still this module's job, markup or no markup.

    Resolving ``Lin et al., 2019`` to an entry means matching a surname and a
    year against the reference rows, which is not something the reader does,
    so the author–year reading is unchanged — and it reads the printed text,
    so a sentence that carries both forms yields one row for each.
    """
    ledger = filled(tmp_path, NUMBERED,
                    'This follows Lin et al., 2019, and the blockade[3](#ref-3).')
    uses = uses_of(ledger)
    assert {(row['reference_id'], row['derivation']) for row in uses} == {
        ('r3', 'reader-link'), ('r1', 'marker-author-year')}
    assert {row['marker'] for row in uses} == {'3', 'Lin et al., 2019'}


#: ``NUMBERED`` plus the two entries a printed range needs to reach past it.
SPANNED = NUMBERED + [
    {'id': 'r4', 'label': '4', 'title': 'Vagal tone during slow-wave sleep',
     'year': '2017', 'first_author': 'Abe, T.',
     'raw': '4. Abe T. Vagal tone during slow-wave sleep. Sleep, 2017.'},
    {'id': 'r5', 'label': '5', 'title': 'Respiratory coupling in the hippocampus',
     'year': '2022', 'first_author': 'Neves, P.',
     'raw': '5. Neves P. Respiratory coupling in the hippocampus. eLife, 2022.'}]


def test_a_superscript_range_cites_the_entries_between_its_ends(tmp_path):
    """The reader links the ends of a range; the entries inside it are cited too.

    ``respiration³⁻⁵`` is one citation of three entries, and what the reader
    hands over is a link on ``3``, the dash the paper printed, and a link on
    ``5``: ``4`` is in no link because there is nothing on the page to link.
    Two links with only a dash between them are a range, so the numbering
    fills in what it covers — and the row says the span was read here, not
    that the reader matched it.
    """
    ledger = filled(tmp_path, NUMBERED,
                    'Respiration slows[1](#ref-1)–[3](#ref-3) in the model.')
    uses = uses_of(ledger)
    assert [(row['reference_id'], row['marker'], row['derivation']) for row in uses] == [
        ('r1', '1', 'reader-link'),
        ('r2', '2', 'reader-link-range'),
        ('r3', '3', 'reader-link')]
    assert uses[0]['sentence'] == 'Respiration slows1–3 in the model.'


def test_a_bracketed_range_cites_the_entries_between_its_ends(tmp_path):
    """A range printed inside brackets is the same citation, marked as printed.

    The reader links the two ends inside the brackets the paper printed, so the
    inferred entry keeps those brackets as well: the marker is what a reader of
    the page would point at, whichever form the range came in.
    """
    ledger = filled(tmp_path, NUMBERED, 'Earlier work agrees [[1](#ref-1)–[3](#ref-3)].')
    uses = uses_of(ledger)
    assert [(row['reference_id'], row['marker'], row['derivation']) for row in uses] == [
        ('r1', '[1]', 'reader-link'),
        ('r2', '[2]', 'reader-link-range'),
        ('r3', '[3]', 'reader-link')]
    assert uses[0]['sentence'] == 'Earlier work agrees [1–3].'


def test_a_citation_list_mixing_singles_and_a_range_reads_both(tmp_path):
    """``[1, 3–5]`` is one single citation and one range, not four links.

    The comma between ``1`` and ``3`` is the paper saying these are separate
    citations, and only a dash says the labels run from one to the other — so
    nothing is inferred across the comma and ``4`` is inferred across the dash.
    """
    ledger = filled(tmp_path, SPANNED,
                    'Both lines of work [[1](#ref-1), [3](#ref-3)–[5](#ref-5)] converge.')
    uses = uses_of(ledger)
    assert [(row['reference_id'], row['marker'], row['derivation']) for row in uses] == [
        ('r1', '[1]', 'reader-link'),
        ('r3', '[3]', 'reader-link'),
        ('r4', '[4]', 'reader-link-range'),
        ('r5', '[5]', 'reader-link')]
    assert uses[0]['sentence'] == 'Both lines of work [1, 3–5] converge.'


def test_a_backwards_or_overlong_range_is_not_expanded(tmp_path):
    """A range that cannot be read as one gives its ends and nothing between.

    Two things can print as a range and not be one: a pair that counts
    backwards, and a span too wide to have been a citation — a flattened
    subscript or a misprint. Both are left as the two uses the reader did link,
    because minting a few hundred rows nobody can check would be a worse answer
    than the one the page supports.
    """
    backwards = filled(tmp_path / 'back', SPANNED,
                       'A flattened subscript[5](#ref-5)–[3](#ref-3) proves nothing.')
    assert [(row['reference_id'], row['marker'], row['derivation'])
            for row in uses_of(backwards)] == [
        ('r5', '5', 'reader-link'), ('r3', '3', 'reader-link')]
    overlong = filled(tmp_path / 'wide', SPANNED,
                      'A misread span[3](#ref-3)–[300](#ref-300) proves nothing.')
    assert [(row['reference_id'], row['marker'], row['derivation'])
            for row in uses_of(overlong)] == [
        ('r3', '3', 'reader-link'), (None, '300', 'reader-link-unmatched')]


# -- stage 2 ----------------------------------------------------------------


def test_a_fabricated_reference_is_recorded_as_not_existing(tmp_path):
    """A DOI no agency registered is the one thing that earns ``exists: no``.

    This is the strongest thing the ledger ever says about a reference, and it
    is a claim about the identifier: Crossref does not hold it, no registration
    agency claims it, and neither index lists the title. Everything weaker than
    that is ``not located`` or ``could not check``.
    """
    references = [{'id': 'r1', 'label': '1', 'title': FAKE_TITLE, 'year': '2021',
                   'first_author': 'Soto, J.', 'doi': '10.9999/not-a-paper',
                   'raw': '1. Soto J. ' + FAKE_TITLE + '. Nature, 2021.'}]
    ledger = filled(tmp_path, references, 'Scaffolds restore vision in zebrafish [1].')
    net = Net([NO_HANDLE,
               ('/works/10.9999', 404),
               ('/works?', crossref_search([{'DOI': '10.1/other',
                                             'title': ['An unrelated paper about enzymes'],
                                             'issued': {'date-parts': [[2021]]}}])),
               ('/search?', europepmc([]))])
    answer = cl.resolve(ledger, lookups(tmp_path, net))
    assert answer['remaining'] == 0
    row = {row['row_id']: row for row in ledger.rows()}['ref:r1']
    resolution = row['resolution']
    assert resolution['exists'] == 'no'
    assert resolution['method'] == 'doi-unregistered'
    assert resolution['printed_doi_registered'] is False
    assert ('The DOI resolver has no handle for the DOI the reference list gives'
            in resolution['note'])
    # Two routes were asked, and only both together turn the Crossref 404 into
    # a claim about the identifier: no agency claims it, and the DOI system's
    # own resolver has no handle for it.
    assert any(url.endswith('/agency') for url in net.urls)
    assert any('doi.org/api/handles' in url for url in net.urls)

    totals = cl.counts(ledger)
    assert (totals['not_found'], totals['resolved'], totals['could_not_check']) == (1, 0, 0)
    assert totals['not_located'] == 0
    # Stage 4 reads this as a problem row; nothing else in the table is one.
    flagged = cl.problem_rows(ledger)
    assert [one['reference_id'] for one in flagged['references']] == ['r1']
    assert 'no' == flagged['references'][0]['exists']


def test_a_datacite_doi_is_a_reference_that_exists_and_a_made_up_one_is_not(tmp_path):
    """A DOI Crossref does not hold is not a DOI that does not exist.

    arXiv preprints, Zenodo deposits, datasets, theses and most research
    software register with DataCite and have never been in Crossref's index.
    Reading Crossref's 404 as "not registered" called every one of them
    fabricated. The agency route separates the two cases, and only the DOI no
    agency claims comes out as ``no``.
    """
    references = [{'id': 'r1', 'label': '1', 'title': 'Attention is all you need',
                   'year': '2017', 'first_author': 'Vaswani, A.',
                   'doi': '10.48550/arxiv.1706.03762',
                   'raw': '1. Vaswani A. Attention is all you need. arXiv, 2017.'},
                  {'id': 'r2', 'label': '2', 'title': FAKE_TITLE, 'year': '2021',
                   'first_author': 'Soto, J.', 'doi': '10.9999/not-a-paper',
                   'raw': '2. Soto J. ' + FAKE_TITLE + '. Nature, 2021.'}]
    ledger = filled(tmp_path, references, 'Earlier work differs [1], [2].')
    net = Net([NO_HANDLE,
               ('/works/10.48550/arxiv.1706.03762/agency',
                {'message': {'DOI': '10.48550/arxiv.1706.03762', 'agency': {'id': 'datacite'}}}),
               ('/works/10.48550', 404),
               ('api.datacite.org/dois/10.48550', {'data': {'attributes': {
                   'doi': '10.48550/arxiv.1706.03762',
                   'titles': [{'title': 'Attention is all you need'}],
                   'creators': [{'familyName': 'Vaswani', 'givenName': 'Ashish'}],
                   'publicationYear': 2017, 'publisher': 'arXiv',
                   'types': {'resourceTypeGeneral': 'Preprint'},
                   'descriptions': [{'descriptionType': 'Abstract',
                                     'description': 'The dominant sequence transduction models '
                                                    'use recurrence.'}]}}}),
               ('/works/10.9999', 404),
               ('/works?', crossref_search([])),
               ('/search?', europepmc([]))])
    cl.resolve(ledger, lookups(tmp_path, net))
    rows = {row['row_id']: row for row in ledger.rows()}
    preprint = rows['ref:r1']['resolution']
    assert preprint['exists'] == 'yes'
    assert preprint['method'] == 'doi-datacite'
    assert preprint['registered_with'] == 'datacite'
    assert preprint['record']['year'] == '2017'
    assert preprint['mismatched'] == []
    assert 'recurrence' in preprint['abstract']
    assert rows['ref:r2']['resolution']['exists'] == 'no'
    totals = cl.counts(ledger)
    assert (totals['resolved'], totals['not_found']) == (1, 1)


def test_a_near_neighbour_title_is_a_candidate_and_never_the_resolved_work(tmp_path):
    """An index answers every query with its nearest neighbours.

    A title that scores above the search bar with nothing else agreeing is a
    different paper, and treating it as the reference meant the stored abstract
    — the text every verdict in the table was judged against — belonged to
    someone else's work. It is kept as a candidate, named to the specialist,
    and compared against nothing.
    """
    ledger = filled(tmp_path, [{'id': 'r1', 'label': '1',
                                'title': 'Hippocampal replay during quiet rest',
                                'year': '2019', 'first_author': 'Lin, M.',
                                'raw': '1. Lin M. Hippocampal replay during quiet rest, 2019.'}],
                    'Replay has been reported during quiet rest [1].')
    neighbour = {'DOI': '10.1/neighbour',
                 'title': ['Hippocampal replay during quiet waking'],
                 'author': [{'given': 'Ana', 'family': 'Ferreira'}],
                 'issued': {'date-parts': [[2004]]},
                 'container-title': ['Journal of Neuroscience'],
                 'abstract': 'We recorded replay during quiet waking in six rats.'}
    net = Net([('/works?', crossref_search([neighbour])), ('/search?', europepmc([]))])
    cl.resolve(ledger, lookups(tmp_path, net))
    resolution = {row['row_id']: row for row in ledger.rows()}['ref:r1']['resolution']
    assert resolution['exists'] == 'not located'
    assert resolution.get('record') is None
    assert resolution['mismatched'] == []
    assert resolution['candidate']['title'] == 'Hippocampal replay during quiet waking'
    assert resolution['candidate']['corroborated_by'] is None
    assert resolution.get('abstract') is None, 'a stranger\'s abstract is not this source'
    flagged = cl.problem_rows(ledger)['references']
    assert 'nothing corroborates it as this one' in flagged[0]['problem']
    # And a hit the year or the author corroborates *is* the work.
    second = cl.Ledger(tmp_path / 'second')
    cl.build(second, paper(tmp_path), listed())
    agreeing = {**neighbour, 'title': ['Hippocampal replay during quiet resting'],
                'author': [{'given': 'Mei', 'family': 'Lin'}],
                'issued': {'date-parts': [[2019]]}}
    cl.resolve(second, cl.Lookups(tmp_path / 'second' / 'citations' / 'lookups',
                                  opener=Net([('/works/10.1234', 404),
                                              ('/works/10.1234/replay/agency', 404),
                                              ('/works?', crossref_search([agreeing])),
                                              ('/search?', europepmc([]))])))
    resolution = {row['row_id']: row for row in second.rows()}['ref:r1']['resolution']
    assert resolution['exists'] == 'yes' and resolution['method'] == 'crossref-title'
    assert resolution['record']['first_author'] == 'lin'


def test_an_abbreviated_venue_is_the_same_venue(tmp_path):
    """``J Biol Chem`` is the Journal of Biological Chemistry.

    A reference list prints whichever form its style asks for. String
    similarity scores the two at about 0.4, so every reference in an
    abbreviating style used to raise a venue mismatch against its own correct
    record.
    """
    references = [{'id': 'r1', 'label': '1', 'title': TITLE, 'year': '2019',
                   'first_author': 'Lin, M.', 'doi': '10.1234/replay',
                   'journal': 'J Neurosci',
                   'raw': '1. Lin M. ' + TITLE + '. J Neurosci, 2019.'}]
    ledger = filled(tmp_path, references)
    net = Net([('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2019')),
               ('DOI%3A', europepmc([]))])
    cl.resolve(ledger, lookups(tmp_path, net))
    resolution = {row['row_id']: row for row in ledger.rows()}['ref:r1']['resolution']
    assert resolution['matches']['venue'] is True
    assert resolution['mismatched'] == []
    assert cl._venue_same('Proc. Natl. Acad. Sci. U.S.A.',
                          'Proceedings of the National Academy of Sciences') is True
    assert cl._venue_same('Nature Methods', 'Nature Neuroscience') is not True


def test_a_wrong_shaped_200_is_could_not_check_and_never_a_finding(tmp_path):
    """A 200 whose body is not the documented shape has answered nothing.

    Both indexes answer 200 with a body saying something went wrong. Reading
    one as a record, or as a search that found nothing, turned a working
    reference into a finding about the paper. The row is left open for another
    pass instead, and the request is still on the receipt.
    """
    ledger = filled(tmp_path)
    net = Net([('/works/10.1234/replay/agency', {'status': 'failed', 'message': None}),
               ('/works/10.1234', {'status': 'failed', 'message-type': 'nothing'}),
               ('/works?', {'status': 'failed'}),
               ('/search?', {'errCode': 500, 'errMsg': 'server error'})])
    cl.resolve(ledger, lookups(tmp_path, net))
    resolution = {row['row_id']: row for row in ledger.rows()}['ref:r1']['resolution']
    assert resolution['exists'] == 'could not check'
    assert resolution['exists'] != 'no' and resolution['exists'] != 'not located'
    assert all(one['status'] == 'ok' for one in resolution['requests'])
    assert resolution['attempts'] == 1
    # The row is still open, so the next pass takes it up again. (The bodies
    # themselves are cached for the run, as every 200 is; a pass that follows
    # a recovered service is the one that gets a different answer. `wait=0`
    # because a real pass waits RETRY_WAIT_SECONDS between attempts on one row
    # and a test cannot.)
    cl.resolve(ledger, lookups(tmp_path, net), wait=0)
    again = {row['row_id']: row for row in ledger.rows()}['ref:r1']['resolution']
    assert again['attempts'] == 2 and again['exists'] == 'could not check'


def test_a_rate_limited_or_broken_lookup_is_retried_but_not_for_ever(tmp_path):
    """429 and 503 pass. A row left at 'could not check' is taken up again.

    The stage used to skip any row that had a resolution at all, so one
    rate-limited minute left a reference permanently unchecked while the stage
    reported itself done — the table claiming to have checked what it had not.
    """
    ledger = filled(tmp_path)
    limited = Net([('/works/', 429), ('/works?', 503), ('/search?', 503)])
    cl.resolve(ledger, lookups(tmp_path, limited))
    row = {row['row_id']: row for row in ledger.rows()}['ref:r1']
    assert row['resolution']['exists'] == 'could not check'
    assert row['resolution']['attempts'] == 1

    net = Net([('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2019')),
               ('DOI%3A', europepmc([]))])
    answer = cl.resolve(ledger, lookups(tmp_path, net), wait=0)
    assert answer['resolved_now'] == 1
    row = {row['row_id']: row for row in ledger.rows()}['ref:r1']
    assert row['resolution']['exists'] == 'yes'
    assert row['resolution']['attempts'] == 2

    # And a host that stays down is not retried for ever.
    third = cl.Ledger(tmp_path / 'third')
    cl.build(third, paper(tmp_path), listed())
    for attempt in range(cl.RESOLVE_ATTEMPTS + 2):
        cl.resolve(third, cl.Lookups(tmp_path / 'third' / 'citations' / 'lookups',
                                     opener=Net([('/works/', 429), ('/works?', 503),
                                                 ('/search?', 503)])), wait=0)
    row = {row['row_id']: row for row in third.rows()}['ref:r1']
    assert row['resolution']['attempts'] == cl.RESOLVE_ATTEMPTS
    assert cl.resolve(third, cl.Lookups(tmp_path / 'third' / 'citations' / 'lookups',
                                        opener=Net()), wait=0)['resolved_now'] == 0


def test_every_lookup_carries_a_timeout_of_its_own(tmp_path):
    """A host that accepts the connection and says nothing costs seconds, not minutes.

    The transport's own default is twenty seconds, and the ledger used to take
    it: a firewalled index — a request that is accepted and then never answered
    — cost twenty seconds *per reference*, so a thirty-reference list spent ten
    minutes of the run finding out that one of its two indexes was unreachable.
    The bound is this module's, it is short, and a caller may make it shorter.
    """
    net = Net([('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2019')),
               ('DOI%3A', europepmc([]))])
    ledger = filled(tmp_path)
    cl.resolve(ledger, lookups(tmp_path, net))
    assert net.timeouts and set(net.timeouts) == {cl.LOOKUP_TIMEOUT_SECONDS}
    assert 0 < cl.LOOKUP_TIMEOUT_SECONDS <= 15

    second = Net([('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2019')),
                  ('DOI%3A', europepmc([]))])
    cl.resolve(filled(tmp_path / 'again'),
               cl.Lookups(tmp_path / 'again' / 'review' / 'citations' / 'lookups',
                          opener=second, timeout=3))
    assert set(second.timeouts) == {3.0}

    for refused in (0, -1, 121, 'soon'):
        with pytest.raises((ValueError, TypeError)):
            cl.Lookups(tmp_path / 'bounds', opener=net, timeout=refused)


def test_no_host_that_can_be_reached_is_not_a_retry_case(tmp_path):
    """Offline, the stage ends in seconds and says the lookups were unreachable.

    Every request failing to connect is not a rate limit: waiting five minutes
    changes nothing about a machine with no route out, and the retry gaps used
    to be waited out all the same — over three hundred seconds of a run, three
    times, before the rows were reported unchecked. A user offline or behind a
    firewall meets this on an ordinary run, so the lane ends on the first pass
    with the reason in the ledger, where the folder and the problem lines carry
    it.
    """
    slept = []
    # The present, because the rows this decides the due times of carry real
    # ``checked_at`` stamps: a clock starting at zero makes every gap long past.
    now = [time.time()]

    def sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    ledger = filled(tmp_path)
    offline = Net(fail=('doi.org', 'crossref.org', 'ebi.ac.uk'))
    patience = cl.Patience(deadline=now[0] + 5400, clock=lambda: now[0], sleep=sleep)
    answer = cl.resolve(ledger, lookups(tmp_path, offline), patience=patience)

    assert slept == [] and answer['waited'] == 0.0
    assert answer['remaining'] == 1
    assert answer['counts']['could_not_check'] == 1 and answer['counts']['resolved'] == 0
    assert answer['hosts_reached'] is False
    assert answer['unchecked_reason'] == cl.NO_NETWORK_REASON
    assert offline.urls, 'the hosts were asked before the stage gave up on them'

    stage = answer['counts']['stages']['resolve']
    assert stage['hosts_reached'] is False
    assert stage['unchecked_reason'] == cl.NO_NETWORK_REASON
    assert any('no lookup host could be reached' in line
               for line in cl.problems(cl.counts(ledger)))
    row = {row['row_id']: row for row in ledger.rows()}['ref:r1']
    assert row['resolution']['exists'] == 'could not check'


def test_a_host_that_answers_at_all_is_still_waited_out(tmp_path):
    """429 is a host asking for the request again later, and it gets waited out.

    The counterpart to the test above, and the line between them: a status code
    came back, so there is a route to the index and a retry can work. Ending
    this one early would turn every rate limit into an unchecked reference.
    """
    waits = []
    now = [time.time()]

    def sleep(seconds):
        waits.append(seconds)
        now[0] += seconds

    ledger = filled(tmp_path)
    limited = Net([('/works/', 429), ('/works?', 503), ('/search?', 503),
                   ('doi.org/api/handles', 429)])
    patience = cl.Patience(deadline=now[0] + 5400, clock=lambda: now[0], sleep=sleep,
                           slice_seconds=cl.RETRY_WAIT_SECONDS)
    answer = cl.resolve(ledger, lookups(tmp_path, limited), patience=patience)
    assert waits, 'a host that answered is a host worth asking again'
    assert answer['hosts_reached'] is True
    assert answer['unchecked_reason'] != cl.NO_NETWORK_REASON


def test_a_finished_pass_that_reached_no_host_still_says_so(tmp_path):
    """A pass with nothing left owed is not a pass that asked an index anything.

    ``retry=False`` takes every reference once and leaves nothing owed another
    attempt, so the stage records itself done. Offline, that was the one shape
    where the folder said *done* with ``hosts_reached: True`` and the problem
    lines said nothing about the network at all: a reader of the written review
    saw a reference table of "could not check" states and no reason for them,
    which reads as the indexes having answered.
    """
    ledger = filled(tmp_path)
    offline = Net(fail=('doi.org', 'crossref.org', 'ebi.ac.uk'))
    answer = cl.resolve(ledger, lookups(tmp_path, offline), retry=False)

    assert answer['remaining'] == 0
    assert answer['hosts_reached'] is False
    stage = answer['counts']['stages']['resolve']
    assert stage['done'] is True and stage['hosts_reached'] is False
    lines = cl.problems(cl.counts(ledger))
    assert any('no lookup host could be reached' in line for line in lines)
    assert not any('still owed an attempt' in line for line in lines)


def test_a_pass_that_reached_an_index_says_nothing_about_the_network(tmp_path):
    """The other arm: a host answered, so no line claims the run missed the network."""
    net = Net([('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2019')),
               ('DOI%3A', europepmc([]))])
    ledger = filled(tmp_path)
    answer = cl.resolve(ledger, lookups(tmp_path, net), retry=False)

    assert answer['hosts_reached'] is True
    assert not any('no lookup host could be reached' in line
                   for line in cl.problems(cl.counts(ledger)))


def test_canned_lookups_are_answers_and_not_a_network_that_is_missing(tmp_path):
    """The public fixture opener, against this module's own resolver.

    :class:`peerreviewagents.CannedLookups` is the supported way for a
    consumer to give this lane answers, and the line it has to hold is the one
    this file's own table holds: an index that has nothing answers *404*, not a
    connection error. A fixture whose misses were ``OSError`` would leave the
    pass reading as a machine with no route out — ``hosts_reached: False``,
    every reference "could not check" — which is the opposite of what a table
    of answers is for.
    """
    from peerreviewagents.scripted import CannedLookups

    canned = CannedLookups().unregistered('10.1234/replay')
    store = lookups(tmp_path, canned)
    answer = cl.resolve(filled(tmp_path), store, retry=False)

    assert answer['hosts_reached'] is True
    assert store.unreachable() is False
    assert answer['counts']['not_found'] == 1
    assert canned.urls and all(url.startswith('https://') for url in canned.urls)


def test_canned_lookups_with_nothing_on_them_are_every_index_answering(tmp_path):
    """A table with no entry for a work is "nobody lists it", not "no such work".

    The default matters: a fixture that forgets to put a work on the table gets
    ``not located``, which is a real work outside these indexes, and never the
    much stronger ``exists: no``. Only the DOI resolver having no handle for a
    printed DOI says that, which is :meth:`CannedLookups.unregistered`.
    """
    from peerreviewagents.scripted import CannedLookups

    answer = cl.resolve(filled(tmp_path), lookups(tmp_path, CannedLookups()), retry=False)

    assert answer['hosts_reached'] is True
    assert (answer['counts']['not_located'], answer['counts']['not_found']) == (1, 0)
    assert answer['counts']['could_not_check'] == 0


def test_one_reference_that_raises_does_not_end_the_stage(tmp_path):
    """A row that throws is a row that could not be checked, not a dead stage.

    One unparseable record used to abort the whole resolve pass, leaving every
    reference after it unlooked-at with no record of why.
    """
    references = [{'id': 'r1', 'label': '1', 'title': 'The first one', 'year': '2019',
                   'doi': '10.1234/first', 'raw': '1. The first one, 2019.'},
                  {'id': 'r2', 'label': '2', 'title': TITLE, 'year': '2019',
                   'doi': '10.1234/replay', 'raw': '2. Lin M. ' + TITLE + ', 2019.'}]
    ledger = filled(tmp_path, references, 'Both of these [1], [2].')
    net = Net([('/works/10.1234/first', crossref_work('10.1234/first', 'The first one', '2019')),
               ('/works/10.1234/replay', crossref_work('10.1234/replay', TITLE, '2019')),
               ('DOI%3A', europepmc([]))])

    broken = {'count': 0}
    real = cl._crossref_record

    def explode(message):
        broken['count'] += 1
        if broken['count'] == 1:
            raise RuntimeError('a record this version cannot read')
        return real(message)

    cl._crossref_record = explode
    try:
        answer = cl.resolve(ledger, lookups(tmp_path, net))
    finally:
        cl._crossref_record = real
    assert answer['resolved_now'] == 2, 'the second row was still looked up'
    rows = {row['row_id']: row for row in ledger.rows()}
    first = rows['ref:r1']['resolution']
    assert first['exists'] == 'could not check'
    assert 'RuntimeError' in first['error']
    assert rows['ref:r2']['resolution']['exists'] == 'yes'
    totals = cl.counts(ledger)
    assert totals['errors'] == 1
    assert any('failed inside the ledger' in line for line in cl.problems(totals))


def test_a_real_doi_with_the_wrong_year_resolves_and_mismatches(tmp_path):
    """The work exists, the paper printed it wrong, and those are two answers."""
    ledger = filled(tmp_path)
    net = Net([('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2017')),
               ('DOI%3A', europepmc([]))])
    cl.resolve(ledger, lookups(tmp_path, net))
    resolution = {row['row_id']: row for row in ledger.rows()}['ref:r1']['resolution']
    assert resolution['exists'] == 'yes' and resolution['method'] == 'doi'
    assert resolution['mismatched'] == ['year']
    assert resolution['matches']['title'] is True
    assert resolution['matches']['year'] is False
    assert resolution['record']['year'] == '2017'

    totals = cl.counts(ledger)
    assert (totals['resolved'], totals['mismatched'], totals['not_found']) == (1, 1, 0)
    flagged = cl.problem_rows(ledger)
    assert 'year' in flagged['references'][0]['mismatched']


def test_the_year_the_page_prints_is_compared_not_the_one_the_reader_filed(tmp_path):
    """A reader that filed a DOI's digits as the year is not the paper's error.

    ``10.1016/j.aanat.2021.151882`` ends in an article number, and the reader
    that cut ``240:151882`` out of this entry filed 1882 as the year. The entry
    itself prints ``(2022)``, the record says 2021, and those are the same
    publication year to within the online-first gap — so the row is not a
    finding, and the reader's 1882 stays beside the printed year instead of
    being asserted against the authors.
    """
    reference = {'id': 'r1', 'label': '1', 'title': TITLE, 'year': '1882',
                 'first_author': 'Lin, M.', 'doi': '10.1234/replay',
                 'venue': 'Journal of Neuroscience',
                 'raw': '1. Lin M (2022) ' + TITLE + '. Ann Anat Anz 240:151882. '
                        'https://doi.org/10.1016/j.aanat.2021.151882'}
    ledger = filled(tmp_path, [reference])
    printed = {row['row_id']: row for row in ledger.rows()}['ref:r1']['printed']
    assert (printed['year'], printed['reader_year']) == ('2022', '1882')
    assert printed['extracted']['year'] == 'raw'
    net = Net([('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2021')),
               ('DOI%3A', europepmc([]))])
    cl.resolve(ledger, lookups(tmp_path, net))
    row = {one['row_id']: one for one in ledger.rows()}['ref:r1']
    assert row['resolution']['matches']['year'] is True
    assert row['resolution']['mismatched'] == []
    assert cl.reference_problem(row) == ''


def test_a_year_the_text_layer_broke_reads_and_a_running_footer_does_not(tmp_path):
    """The leftmost year of the two unambiguous shapes, space inside it or not.

    This is a reference as a two-column PDF hands it over: the year printed in
    front of the volume with a space dropped into it, and a page footer from
    the citing paper swept up behind it. The reader filed the footer's year.
    """
    reference = {'id': 'r1', 'label': '27', 'title': TITLE, 'year': '2024',
                 'first_author': 'Lin, M.',
                 'raw': '27. Lin M, et al. ' + TITLE + '. Science. 201 7;356(6340):eaal3321 . '
                        'H amoud et al. Cell Communication and Signaling (2024) 22:501'}
    ledger = filled(tmp_path, [reference])
    printed = {row['row_id']: row for row in ledger.rows()}['ref:r1']['printed']
    assert (printed['year'], printed['reader_year']) == ('2017', '2024')
    assert printed['extracted']['year'] == 'raw'


def test_a_doi_is_never_read_as_the_year_and_a_bare_year_is_not_one_either():
    """What the page-year reader refuses to read, which is most of a reference.

    A DOI, a URL, a volume, an issue and a page range all carry four digits,
    and a year printed bare at the end of an entry cannot be told from any of
    them — so only brackets and the volume's punctuation count, and a reference
    whose printed year the reader cannot place keeps the ingest's own field.
    """
    assert cl.page_year('J. Chem. Pharmacol. Res. 8 (2), 1-6. '
                        'https://doi.org/10.1016/j.crgsc.2021.100195 (2016).') == '2016'
    assert cl.page_year('S. Afr. J. Chem. Eng. 47 (1), 136-141. '
                        'https://doi.org/10.1016/j.jallcom.2022.164300') is None
    assert cl.page_year('1. Lin M. ' + TITLE + '. Journal of Neuroscience, 2019.') is None
    # The page prints what the field says: nothing changes, and the row still
    # says the year is the paper's own rather than this module's reading.
    agreeing = {'year': '2016', 'raw': '54. Jain P. Phytochemical analysis. J. Chem. 8 (2), '
                                       '1-6. https://doi.org/10.1016/j.crgsc.2021.100195 (2016).'}
    assert cl._printed_year(agreeing) == ('2016', None, 'reference', None)
    # And the letter that tells 2022a from 2022b is read off the year the page
    # prints, not off the one the reader filed.
    lettered = {'year': '1882', 'raw': 'Lin M (2022a) ' + TITLE + '. Ann Anat Anz 240:151882.'}
    assert cl._printed_year(lettered) == ('2022', 'a', 'raw', '1882')


def test_an_online_first_year_is_named_where_the_record_is_the_earlier_one(tmp_path):
    """The one-year tolerance does not stretch, so the wider gap says its cause.

    A record year earlier than the printed year is what a work cited by its
    issue year and indexed by its online-first year looks like. Three years of
    it is still a finding — the tolerance stays at one — but the row has to
    name the cause a specialist must rule out before writing anything.
    """
    earlier = filled(tmp_path / 'earlier')
    cl.resolve(earlier, lookups(tmp_path / 'earlier', Net(
        [('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2015')),
         ('DOI%3A', europepmc([]))])))
    row = {one['row_id']: one for one in earlier.rows()}['ref:r1']
    assert row['resolution']['mismatched'] == ['year']
    assert 'online-first year' in cl.reference_problem(row)

    later = filled(tmp_path / 'later')
    cl.resolve(later, lookups(tmp_path / 'later', Net(
        [('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2023')),
         ('DOI%3A', europepmc([]))])))
    row = {one['row_id']: one for one in later.rows()}['ref:r1']
    assert row['resolution']['mismatched'] == ['year']
    assert 'online-first' not in cl.reference_problem(row)


def test_the_reader_s_year_is_named_on_a_row_that_is_a_problem_anyway(tmp_path):
    """Which of the two years was compared is part of reading a flagged row.

    The page prints 2022, the reader filed 1882, and the record says 2015: the
    row is a finding on the page's own year, and it says so rather than leaving
    a specialist to wonder which year the table compared.
    """
    reference = {'id': 'r1', 'label': '1', 'title': TITLE, 'year': '1882',
                 'first_author': 'Lin, M.', 'doi': '10.1234/replay',
                 'raw': '1. Lin M (2022) ' + TITLE + '. Ann Anat Anz 240:151882.'}
    ledger = filled(tmp_path, [reference])
    cl.resolve(ledger, lookups(tmp_path, Net(
        [('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2015')),
         ('DOI%3A', europepmc([]))])))
    row = {one['row_id']: one for one in ledger.rows()}['ref:r1']
    problem = cl.reference_problem(row)
    assert 'the year in the reference row, 1882, is not the year the reference text prints' \
        in problem
    assert '2022: the printed year is the one compared' in problem


def test_a_lookup_that_never_answered_is_could_not_check_and_never_not_found(tmp_path):
    """A failed lookup says nothing about whether a paper exists.

    Every request fails at the transport. The row has to come out
    ``could not check``, the counts have to say so, and the problem line has to
    say plainly that it is not a claim about the reference.
    """
    ledger = filled(tmp_path)
    net = Net(fail=['api.crossref.org', 'ebi.ac.uk'])
    answer = cl.resolve(ledger, lookups(tmp_path, net))
    assert answer['lookups_now'] >= 2, 'the DOI and the title search were both tried'
    resolution = {row['row_id']: row for row in ledger.rows()}['ref:r1']['resolution']
    assert resolution['exists'] == 'could not check'
    assert resolution['exists'] != 'no'
    assert resolution['printed_doi_registered'] is None
    assert 'did not answer' in resolution['note']

    totals = cl.counts(ledger)
    assert (totals['could_not_check'], totals['not_found'], totals['resolved']) == (1, 0, 0)
    lines = ' '.join(cl.problems(totals))
    assert 'could not be checked' in lines
    assert 'says nothing about whether they exist' in lines
    assert cl.summary_line(totals).count('could not be checked') == 1
    # The specialist is given the row to try again itself, and it is labelled
    # "could not be checked" — never as a reference that does not exist.
    flagged = cl.problem_rows(ledger)['references']
    assert [one['problem'] for one in flagged] == ['could not be checked']
    assert flagged[0]['exists'] == 'could not check'
    assert 'not indexed' not in flagged[0]['problem']


def test_resolve_is_resumable_and_reports_what_is_left(tmp_path):
    """A limit resolves that many rows and says how many remain, cache included."""
    references = [{'id': f'r{index}', 'label': str(index), 'title': f'{TITLE} {index}',
                   'year': '2019', 'doi': f'10.1234/replay-{index}',
                   'raw': f'{index}. Lin M. {TITLE} {index}, 2019.'}
                  for index in (1, 2, 3)]
    ledger = filled(tmp_path, references, 'Earlier work agrees [1], [2], [3].')
    net = Net([('/works/10.1234/replay-1', crossref_work('10.1234/replay-1', TITLE + ' 1', '2019')),
               ('/works/10.1234/replay-2', crossref_work('10.1234/replay-2', TITLE + ' 2', '2019')),
               ('/works/10.1234/replay-3', crossref_work('10.1234/replay-3', TITLE + ' 3', '2019')),
               ('DOI%3A', europepmc([]))])
    first = cl.resolve(ledger, lookups(tmp_path, net), limit=2)
    assert (first['resolved_now'], first['remaining']) == (2, 1)
    assert ledger.state()['resolve']['done'] is False
    spent = len(net.urls)
    second = cl.resolve(ledger, lookups(tmp_path, net), limit=2)
    assert (second['resolved_now'], second['remaining']) == (1, 0)
    assert ledger.state()['resolve']['done'] is True
    assert len(net.urls) > spent, 'the third row was looked up in the second call'
    # Nothing is looked up twice: a third call resolves nothing and sends nothing.
    third = cl.resolve(ledger, lookups(tmp_path, net), limit=2)
    assert (third['resolved_now'], third['lookups_now']) == (0, 0)


def test_the_lookup_count_per_stage_is_recorded_and_the_allowance_holds(tmp_path):
    """What stage 2 cost, in requests, is in the ledger's own stage record."""
    ledger = filled(tmp_path)
    net = Net([('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2019')),
               ('DOI%3A', europepmc([]))])
    answer = cl.resolve(ledger, lookups(tmp_path, net))
    totals = cl.counts(ledger)
    assert totals['lookups'] == answer['lookups_total'] == len(net.urls)
    assert ledger.state()['resolve']['lookups'] == totals['lookups']
    assert ledger.state()['fill']['references'] == 1

    # The allowance is the ceiling, and a reference past it is "could not
    # check" rather than a reference the run quietly skipped.
    second = cl.Ledger(tmp_path / 'other')
    cl.build(second, paper(tmp_path), listed())
    stingy = cl.Lookups(tmp_path / 'other' / 'citations' / 'lookups', opener=net, limit=0)
    cl.resolve(second, stingy)
    resolution = {row['row_id']: row for row in second.rows()}['ref:r1']['resolution']
    assert resolution['exists'] == 'could not check'
    assert [one['status'] for one in resolution['requests']] == ['budget_exhausted'] * len(
        resolution['requests'])


def test_nothing_in_a_lookup_identifies_the_user(tmp_path):
    """The client name is the software's, with no address and no owner in it."""
    from peerreviewagents.engine.external_evidence import USER_AGENT

    assert '@' not in USER_AGENT and 'mailto' not in USER_AGENT.lower()
    seen = {}

    class Recording(Net):
        def __call__(self, request, timeout=None):
            seen.update(request.headers)
            return super().__call__(request, timeout)

    ledger = filled(tmp_path)
    net = Recording([('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2019')),
                     ('DOI%3A', europepmc([]))])
    cl.resolve(ledger, lookups(tmp_path, net))
    assert seen['User-agent'] == USER_AGENT
    assert not any('mail' in str(key).lower() for key in seen)


# -- stage 3 ----------------------------------------------------------------


def judging_ledger(tmp_path, abstract='Replay was observed during quiet rest in all animals.'):
    """A ledger filled and resolved, with or without an abstract to judge against."""
    ledger = filled(tmp_path)
    net = Net([('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2019',
                                                abstract=abstract)),
               ('DOI%3A', europepmc([]))])
    cl.resolve(ledger, lookups(tmp_path, net))
    return ledger


def test_a_worker_claims_a_batch_with_the_source_text_and_no_manuscript(tmp_path):
    """One row is a citing sentence and the source the server already fetched."""
    ledger = judging_ledger(tmp_path)
    rows = cl.batch(ledger, 'cite-1', size=5)
    assert len(rows) == 1
    row = rows[0]
    assert row['sentence'].endswith('[1].')
    assert 'quiet rest' in row['source_text'] and row['source_kind'] == 'abstract'
    assert row['reference']['printed_year'] == '2019'
    # Where the sentence is, and not the manuscript around it: a worker judging
    # one citation is handed the line it sits on, not the paper to read.
    assert (row['document'], row['line']) == ('paper.md', 3)
    assert 'manuscript' not in row and 'source_lines' not in row
    # The claim is on the row, so a second worker is handed something else.
    assert cl.batch(ledger, 'cite-2', size=5) == []
    assert cl.batch(ledger, 'cite-1', size=5)[0]['row_id'] == row['row_id']


def test_a_stale_claim_is_open_again_so_a_dead_worker_blocks_nothing(tmp_path):
    ledger = judging_ledger(tmp_path)
    claimed = cl.batch(ledger, 'cite-1', size=5)[0]
    assert cl.batch(ledger, 'cite-2', size=5, stale_seconds=0)[0]['row_id'] == claimed['row_id']


def test_a_verdict_must_quote_the_source_it_relied_on(tmp_path):
    """A passage reassembled from memory is refused, so the quote is the source's."""
    ledger = judging_ledger(tmp_path)
    row = cl.batch(ledger, 'cite-1')[0]
    stored, why = cl.verdict(ledger, 'cite-1', row['row_id'], 'supports',
                             'Replay was seen in every animal during rest')
    assert stored is None and 'not in the source text' in why
    stored, why = cl.verdict(ledger, 'cite-1', row['row_id'], 'supports', '')
    assert stored is None and 'Quote the passage' in why
    # A handful of words appear in almost any abstract, so a quote that short
    # is not evidence that this source says anything.
    stored, why = cl.verdict(ledger, 'cite-1', row['row_id'], 'supports', 'Replay was')
    assert stored is None and 'at least %d characters' % cl.MIN_PASSAGE in why
    stored, why = cl.verdict(ledger, 'cite-1', row['row_id'], 'supports',
                             'Replay was observed during quiet rest in all animals.')
    assert why is None and stored['verdict'] == 'supports'
    assert stored['source_url'] and stored['judged_by'] == 'cite-1'

    totals = cl.counts(ledger)
    assert (totals['uses_judged'], totals['supported'], totals['uses_unjudged']) == (1, 1, 0)
    assert totals['complete'] is True


def test_a_row_with_no_source_text_can_only_be_cannot_tell(tmp_path):
    """Nothing to read is not a judgement, and the ledger will not record one."""
    ledger = judging_ledger(tmp_path, abstract=None)
    row = cl.batch(ledger, 'cite-1')[0]
    # `None`, not the string 'none': a worker shown nothing has no source kind,
    # and a page that printed the string had a row claiming a kind called none.
    assert row['source_text'] == '' and row['source_kind'] is None
    for answer in ('supports', 'partly supports', 'does not support'):
        stored, why = cl.verdict(ledger, 'cite-1', row['row_id'], answer, 'anything at all')
        assert stored is None and 'cannot tell' in why

    stored, why = cl.verdict(ledger, 'cite-1', row['row_id'], 'cannot tell')
    assert why is None and stored['passage'] is None

    totals = cl.counts(ledger)
    assert (totals['cannot_tell'], totals['uses_judged']) == (1, 1)
    assert totals['with_source_text'] == 0
    # A "cannot tell" is the part of the list this run could not check, and it
    # is reported as that rather than as something wrong with the paper.
    assert cl.problem_rows(ledger)['uses'] == []
    unverified = cl.unverified_rows(ledger)
    assert [one['row_id'] for one in unverified['uses']] == [row['row_id']]


def test_a_verdict_is_refused_for_an_unknown_row_or_an_unknown_answer(tmp_path):
    ledger = judging_ledger(tmp_path)
    row = cl.batch(ledger, 'cite-1')[0]
    assert cl.verdict(ledger, 'cite-1', 'use:nope', 'supports', 'x')[1].startswith(
        'There is no citation use row')
    stored, why = cl.verdict(ledger, 'cite-1', row['row_id'], 'looks fine', 'Replay was observed')
    assert stored is None and 'A verdict is one of' in why


def test_a_verdict_is_refused_on_a_row_the_worker_does_not_hold(tmp_path):
    """The judge of a row is the worker that claimed it, and only that worker.

    Without this a worker could answer the whole table from one tool call
    without ever being handed the rows — and, worse, overwrite another
    worker's finding, leaving the ledger recording the last writer as the
    judge of work it never did.
    """
    ledger = judging_ledger(tmp_path)
    quote = 'Replay was observed during quiet rest in all animals.'
    rows = {row['row_id']: row for row in ledger.rows()}
    unclaimed = next(row for row in rows.values() if row['kind'] == 'use')
    stored, why = cl.verdict(ledger, 'cite-1', unclaimed['row_id'], 'supports', quote)
    assert stored is None and 'is not claimed' in why

    claimed = cl.batch(ledger, 'cite-1')[0]
    stored, why = cl.verdict(ledger, 'cite-2', claimed['row_id'], 'supports', quote)
    assert stored is None and 'still working' in why
    # The worker holding it can judge it, and nobody can judge it twice.
    stored, why = cl.verdict(ledger, 'cite-1', claimed['row_id'], 'supports', quote)
    assert why is None and stored['judged_by'] == 'cite-1'
    stored, why = cl.verdict(ledger, 'cite-1', claimed['row_id'], 'does not support', quote)
    assert stored is None and 'already judged by cite-1' in why
    assert cl.row_detail(ledger, claimed['row_id'])['row']['verdict'] == 'supports'
    # A judged row stays judged however stale the claim on it has gone.
    stored, why = cl.verdict(ledger, 'cite-2', claimed['row_id'], 'does not support', quote,
                             stale_seconds=0)
    assert stored is None and 'already judged by cite-1' in why


def test_the_source_text_a_worker_is_handed_is_bounded(tmp_path):
    """Stage 3 is many small calls, so the text per call is what bounds the run.

    An open-access full text runs to tens of thousands of characters. Handing
    one to a worker whole is the difference between a citation pass that costs
    what it was budgeted and one that does not, so the window is cut to
    ``SOURCE_TEXT_LIMIT`` with the abstract kept first.
    """
    ledger = judging_ledger(tmp_path, abstract='Replay was observed during quiet rest. '
                                               + 'Filler sentence about rats. ' * 4_000)
    row = cl.batch(ledger, 'cite-1')[0]
    assert len(row['source_text']) <= cl.SOURCE_TEXT_LIMIT
    assert row['source_text'].startswith('ABSTRACT')
    assert 'Replay was observed during quiet rest.' in row['source_text']
    # The stored record keeps more than the window shows, so a later pass can
    # cut it differently without fetching again.
    reference = {one['row_id']: one for one in ledger.rows()}['ref:r1']
    assert len(reference['resolution']['abstract']) > cl.SOURCE_TEXT_LIMIT


def test_no_lookup_says_anything_about_whose_manuscript_this_is(tmp_path):
    """Every reference in a private draft is a public query, so it carries nothing.

    Crossref and Europe PMC both invite a ``mailto`` to get the polite pool,
    and taking that invitation would publish the owner's address alongside the
    reference list of an unpublished paper. The client names the software and
    stops there — in the query string as well as in the headers.
    """
    seen = []

    class Recording(Net):
        def __call__(self, request, timeout=None):
            seen.append((request.full_url, dict(request.headers)))
            return super().__call__(request, timeout=timeout)

    net = Recording([('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2019')),
                     ('DOI%3A', europepmc([]))])
    cl.resolve(filled(tmp_path), lookups(tmp_path, net))
    assert seen, 'the stage made no request at all'
    for url, headers in seen:
        assert '@' not in url and 'mailto' not in url.lower()
        assert 'garrett' not in url.lower() and 'peerreview' not in url.lower()
        assert urllib.parse.urlsplit(url).hostname in ev.HOSTS
        assert headers.get('User-agent') == ev.USER_AGENT
        assert '@' not in json.dumps(headers)
    # The receipt kept beside the cache is the same URL, so what was sent is
    # auditable after the run without re-deriving it.
    receipts = json.loads((tmp_path / 'review' / 'citations' / 'lookups'
                           / 'requests.json').read_text())['requests']
    assert [one['source_url'] for one in receipts] == [url for url, _ in seen]
    assert not any('@' in one['source_url'] for one in receipts)


def test_a_body_that_is_not_json_at_all_is_could_not_check_and_is_not_cached(tmp_path):
    """An HTML error page with a 200 on it is not an answer about a paper.

    Caching one made a single bad minute permanent: every later pass read the
    broken copy off disk, spent no lookup, and answered "could not check" for
    the rest of the run.
    """
    net = Net([('/works/', '<html><body>Service Unavailable</body></html>'),
               ('/works?', 'not json either'),
               ('/search?', '<html>nope</html>')])
    ledger = filled(tmp_path)
    cl.resolve(ledger, lookups(tmp_path, net))
    resolution = {row['row_id']: row for row in ledger.rows()}['ref:r1']['resolution']
    assert resolution['exists'] == 'could not check'
    assert cl.counts(ledger)['could_not_check'] == 1

    working = Net([('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2019')),
                   ('DOI%3A', europepmc([]))])
    cl.resolve(ledger, lookups(tmp_path, working), wait=0)
    assert working.urls, 'the broken body was cached and the retry read it back'
    again = {row['row_id']: row for row in ledger.rows()}['ref:r1']['resolution']
    assert again['exists'] == 'yes'


def test_a_not_supported_verdict_is_a_problem_row_and_carries_its_passage(tmp_path):
    """What stage 4 re-checks: the verdict, the passage, and the row behind it."""
    ledger = judging_ledger(tmp_path)
    row = cl.batch(ledger, 'cite-1')[0]
    cl.verdict(ledger, 'cite-1', row['row_id'], 'does not support',
               'Replay was observed during quiet rest in all animals.',
               note='The sentence claims sleep.')
    flagged = cl.problem_rows(ledger)
    assert [one['row_id'] for one in flagged['uses']] == [row['row_id']]
    assert flagged['uses'][0]['verdict'] == 'does not support'
    detail = cl.row_detail(ledger, row['row_id'])
    assert detail['row']['passage'] == 'Replay was observed during quiet rest in all animals.'
    assert detail['row']['note'] == 'The sentence claims sleep.'
    assert detail['source_text'].startswith('ABSTRACT')
    assert detail['reference']['exists'] == 'yes'


# -- the counts a report prints ---------------------------------------------


def test_an_unfinished_ledger_is_reported_and_is_not_a_clean_bill_of_health(tmp_path):
    ledger = filled(tmp_path)
    totals = cl.counts(ledger)
    assert totals['complete'] is False
    lines = cl.problems(totals)
    assert any('never looked up' in line for line in lines)
    assert any('never judged' in line for line in lines)


def test_no_ledger_at_all_says_so_rather_than_reporting_zero_problems(tmp_path):
    empty = cl.Ledger(tmp_path / 'review')
    assert empty.exists() is False
    totals = cl.counts(empty)
    assert totals['references'] == 0 and cl.problems(totals) == []
    assert cl.summary_line(totals) == 'No citation ledger was filled for this run.'


def test_a_paper_whose_reference_list_was_not_read_says_so_instead_of_nothing(tmp_path):
    """Markers in the text and no reference rows: the loudest silence of the lot.

    A manuscript whose reference list this version could not extract fills a
    table of in-text uses that point at nothing. Every other count is zero and
    every stage is trivially done, so the old reading was a ledger with no
    problems in it — a clean bill of health for a paper where not one citation
    was checked.
    """
    ledger = filled(tmp_path, references=[],
                    text='Replay has been reported during quiet rest [1], [2].')
    totals = cl.counts(ledger)
    assert (totals['references'], totals['uses']) == (0, 2)
    assert totals['uses_unmatched'] == 2
    assert totals['complete'] is False, 'nothing was checked, so nothing is complete'
    lines = cl.problems(totals)
    assert len(lines) == 1
    assert '2 in-text citation marker(s) and no reference list' in lines[0]
    assert 'not one citation was checked' in lines[0]
    assert 'No citation was checked' in cl.summary_line(totals)
    assert '2 in-text citation marker(s)' in cl.summary_line(totals)

    # A table that was filled from a paper with neither references nor markers
    # is a different sentence, and still not silence.
    bare = cl.problems({'references': 0, 'uses': 0, 'stages': {'fill': {'done': True}}})
    assert bare == ['the citation ledger holds no references, so not one citation was checked']


def test_an_unreadable_line_is_counted_and_does_not_hide_the_others(tmp_path):
    ledger = judging_ledger(tmp_path)
    with ledger.path.open('a', encoding='utf-8') as stream:
        stream.write('{not json at all\n')
    totals = cl.counts(ledger)
    assert totals['unreadable_rows'] == 1 and totals['references'] == 1
    assert any('could not be read' in line for line in cl.problems(totals))


def test_the_lookup_allowance_is_bounded_and_refuses_a_silly_limit(tmp_path):
    with pytest.raises(ValueError):
        cl.Lookups(tmp_path / 'lookups', limit=10_000)
    with pytest.raises(ValueError):
        cl.Lookups(tmp_path / 'lookups', limit=-1)


# -- what a second review of this table reproduced --------------------------
#
# Each test below is one bug an independent review reproduced offline against
# the first fix set, and each fails without its fix.


def test_only_the_doi_resolver_can_make_a_doi_not_exist(tmp_path):
    """Crossref's agency route answering 404 is not the DOI system saying no.

    The agency index does not carry every registered DOI: the arXiv DOI
    ``10.48550/arxiv.1706.03762`` resolves perfectly well and that route can
    still answer 404 for a DOI like it, after which nothing asked DataCite or
    anything else — ``exists: no``, on one index's silence. ``no`` now needs
    ``https://doi.org/api/handles/{doi}`` to say the handle does not exist.
    """
    references = [{'id': 'r1', 'label': '1', 'title': 'Attention is all you need',
                   'year': '2017', 'first_author': 'Vaswani, A.',
                   'doi': '10.48550/arxiv.1706.03762',
                   'raw': '1. Vaswani A. Attention is all you need. arXiv, 2017.'}]
    ledger = filled(tmp_path, references, 'Earlier work differs [1].')
    net = Net([('/works/10.48550/arxiv.1706.03762/agency', 404),
               ('/works/10.48550', 404),
               HANDLE,
               ('/works?', crossref_search([])),
               ('/search?', europepmc([]))])
    cl.resolve(ledger, lookups(tmp_path, net))
    resolution = {row['row_id']: row for row in ledger.rows()}['ref:r1']['resolution']
    assert any('doi.org/api/handles' in url for url in net.urls)
    assert resolution['exists'] == 'not located'
    assert resolution['exists'] != 'no'
    assert resolution['printed_doi_registered'] is True

    # And the resolver not answering is could not check, never no: a route that
    # is down says nothing about an identifier.
    quiet = cl.Ledger(tmp_path / 'quiet')
    cl.build(quiet, paper(tmp_path, references, 'Earlier work differs [1].'), references)
    broken = Net([('/works/10.48550/arxiv.1706.03762/agency', 404),
                  ('/works/10.48550', 404),
                  ('/works?', crossref_search([])),
                  ('/search?', europepmc([]))],
                 fail=['doi.org/api/handles'])
    cl.resolve(quiet, cl.Lookups(tmp_path / 'quiet' / 'citations' / 'lookups', opener=broken))
    resolution = {row['row_id']: row for row in quiet.rows()}['ref:r1']['resolution']
    assert resolution['exists'] == 'could not check'
    assert 'the DOI resolver did not answer' in resolution['note']

    # A 200 whose body is not the documented shape is the same: no code, no
    # claim. (The handle API answers its own status in the body, so a 404 there
    # is read for its `responseCode` and nothing else is.)
    odd = cl.Ledger(tmp_path / 'odd')
    cl.build(odd, paper(tmp_path, references, 'Earlier work differs [1].'), references)
    shapeless = Net([('/works/10.48550/arxiv.1706.03762/agency', 404),
                     ('/works/10.48550', 404),
                     ('doi.org/api/handles', {'values': []}),
                     ('/works?', crossref_search([])),
                     ('/search?', europepmc([]))])
    cl.resolve(odd, cl.Lookups(tmp_path / 'odd' / 'citations' / 'lookups', opener=shapeless))
    assert {row['row_id']: row for row in odd.rows()}['ref:r1'][
        'resolution']['exists'] == 'could not check'


def test_a_doi_is_checked_the_same_way_whatever_printed_it(tmp_path):
    """A DOI the extractor handed over gets the checks a raw string gets.

    ``doi_in`` refuses a DOI broken over a line or cut off mid-suffix, and
    nothing applied those checks to the ``doi`` field ``ingest`` filled: the
    truncated ``10.1016/j.cell.2020.01.`` went to Crossref as printed, 404, and
    the reference read as a DOI nobody registered. And a DOI holding a dot
    segment is a path traversal, not an identifier.
    """
    cut = {'id': 'r1', 'label': '1', 'title': TITLE, 'year': '2020',
           'first_author': 'Lin, M.', 'doi': '10.1016/j.cell.2020.01.',
           'raw': '1. Lin M. ' + TITLE + '. Cell, 2020.'}
    rows = cl.reference_rows([cut])
    assert rows[0]['printed']['doi'] is None, 'a truncated DOI is not a DOI to look up'

    # Nothing with a dot segment reaches a URL, whichever URL it would have
    # been: `10.1234/../../members/98` became `api.crossref.org/members/98`,
    # a 200 about a publisher read as the record for a reference.
    assert cl.clean_doi('10.1234/../../members/98') is None
    assert cl.doi_in('see 10.1234/../../members/98 for this') is None
    for url_of in (cl.crossref_work_url, cl.datacite_url, cl.doi_handle_url):
        with pytest.raises(ValueError):
            url_of('10.1234/../../members/98')

    # End to end: the truncated DOI is never looked up, so the row is decided
    # on the title search alone and is never `no`.
    ledger = filled(tmp_path, [cut], 'Replay has been reported during quiet rest [1].')
    net = Net([('/works?', crossref_search([])), ('/search?', europepmc([]))])
    cl.resolve(ledger, lookups(tmp_path, net))
    resolution = {row['row_id']: row for row in ledger.rows()}['ref:r1']['resolution']
    assert not any('/works/10.1016' in url for url in net.urls)
    assert resolution['exists'] == 'not located'
    assert resolution['printed_doi'] is None


def test_a_hit_by_other_authors_is_not_the_work_even_in_the_same_year(tmp_path):
    """The year cannot corroborate a title hit, because the query is filtered to it.

    Printed: *…the Reynolds Risk Score for women*, Ridker 2005. Returned: the
    same score *for men*, Hennekens 2006 — a different paper by different
    authors, which scored above the search bar and agreed on the year because
    :func:`crossref_search_url` had already filtered the query to that year
    plus or minus one. The row resolved to it, its abstract became the source
    text every verdict about that reference was judged against, and the
    mismatch that came out of it reported the citing paper for printing the
    wrong first author.
    """
    women = ('C-reactive protein and parental history improve global cardiovascular risk '
             'prediction: the Reynolds Risk Score for women')
    men = ('C-reactive protein and parental history improve global cardiovascular risk '
           'prediction: the Reynolds Risk Score for men')
    references = [{'id': 'r1', 'label': '1', 'title': women, 'year': '2005',
                   'first_author': 'Ridker, P. M.',
                   'raw': '1. Ridker PM, et al. ' + women + '. Circulation, 2007.'}]
    ledger = filled(tmp_path, references, 'Risk scores of this kind are established [1].')
    net = Net([('/works?', crossref_search([
                   {'DOI': '10.1001/jama.297.6.611', 'title': [men],
                    'author': [{'given': 'Charles', 'family': 'Hennekens'}],
                    'issued': {'date-parts': [[2006]]},
                    'container-title': ['JAMA'], 'type': 'journal-article',
                    'abstract': 'A risk score for men.'}])),
               ('/search?', europepmc([]))])
    cl.resolve(ledger, lookups(tmp_path, net))
    resolution = {row['row_id']: row for row in ledger.rows()}['ref:r1']['resolution']
    assert resolution['exists'] == 'not located'
    assert resolution['mismatched'] == [], 'no field of another paper is a finding'
    assert resolution.get('abstract') is None
    # The hit is kept, named to the specialist, and never the reference.
    assert cl.surname(resolution['candidate']['first_author']) == 'hennekens'
    assert resolution['candidate']['corroborated_by'] is None
    assert resolution['candidate']['title_similarity'] >= cl.SEARCH_MATCH


def test_a_notice_about_a_work_is_never_the_work(tmp_path):
    """A correction's title is the work's title with a few words round it.

    So it scores at the top of a title search for the work it is about. Only a
    notice word at the very start was matched, and ``Author Correction: …``,
    ``Publisher Correction: …``, ``Addendum: …`` and ``<title>: a comment`` all
    passed as the cited work — with the notice's abstract handed to the workers
    as the source text for it.
    """
    for title in ('Author Correction: ' + TITLE,
                  'Publisher Correction: ' + TITLE,
                  'Addendum: ' + TITLE,
                  'Notice of retraction: ' + TITLE,
                  'RETRACTED ARTICLE: ' + TITLE,
                  TITLE + ': a comment',
                  TITLE + ' — reply',
                  'Retraction of ' + TITLE):
        assert cl.notice_title(title) is True, title
    # A paper about corrections is a paper. The label is read only while it is
    # short enough to be a label.
    assert cl.notice_title('A study of retraction rates in cardiology: evidence from '
                           'PubMed') is False
    assert cl.notice_title(TITLE) is False

    # End to end, both ways a hit can say it is a notice: the title, and the
    # record's own update-pointing field.
    net = Net([('/works?', crossref_search([
                   {'DOI': '10.1234/correction', 'title': ['Author Correction: ' + TITLE],
                    'author': [{'given': 'Mei', 'family': 'Lin'}],
                    'issued': {'date-parts': [[2019]]}, 'type': 'journal-article',
                    'abstract': 'The author list was wrong.'},
                   {'DOI': '10.1234/typed', 'title': [TITLE],
                    'author': [{'given': 'Mei', 'family': 'Lin'}],
                    'issued': {'date-parts': [[2019]]}, 'type': 'journal-article',
                    'update-to': [{'DOI': '10.1234/replay', 'type': 'correction'}],
                    'abstract': 'A correction whose title is the original title.'}])),
               ('/search?', europepmc([]))])
    # No DOI printed, so the title search is the whole lookup.
    bare = [{'id': 'r1', 'label': '1', 'title': TITLE, 'year': '2019',
             'first_author': 'Lin, M.', 'raw': '1. Lin M. ' + TITLE + '. J Neurosci, 2019.'}]
    ledger = filled(tmp_path, bare, 'Replay has been reported during quiet rest [1].')
    cl.resolve(ledger, lookups(tmp_path, net))
    resolution = {row['row_id']: row for row in ledger.rows()}['ref:r1']['resolution']
    assert resolution['exists'] == 'not located'
    assert resolution['candidate'] is None, 'a notice is not even the nearest thing to the work'
    assert resolution.get('abstract') is None


def test_every_rate_limited_row_is_still_owed_its_retries(tmp_path):
    """``remaining`` counts rows owed a lookup, not rows this call did not reach.

    Three references, both indexes rate-limiting, one call: every row was
    attempted once, the queue this call built was empty, so ``remaining: 0``
    and the stage reported itself done — and the two further attempts
    :data:`cl.RESOLVE_ATTEMPTS` promises never happened in any real run. The
    recorder's loop stops on ``remaining``, so the retry existed only in tests
    that called ``resolve`` again by hand.
    """
    references = [{'id': 'r%d' % n, 'label': str(n), 'title': TITLE + ' part %d' % n,
                   'year': '2019', 'first_author': 'Lin, M.', 'doi': '10.1234/replay-%d' % n,
                   'raw': '%d. Lin M. %s part %d. J Neurosci, 2019.' % (n, TITLE, n)}
                  for n in (1, 2, 3)]
    ledger = filled(tmp_path, references, 'Three earlier reports [1], [2], [3].')
    limited = Net([('/works/', 429), ('/works?', 503), ('/search?', 503)])
    answer = cl.resolve(ledger, lookups(tmp_path, limited))
    assert answer['resolved_now'] == 3
    assert answer['remaining'] == 3, 'a row that could not be checked is owed another attempt'
    assert ledger.state()['resolve']['done'] is False
    # And the caller is told to wait rather than spend its turns on rows that
    # are not due: the wait is minutes, because a 429 is a minutes-long state.
    assert answer['retry_wait'] == cl.RETRY_WAIT_SECONDS >= 60
    assert 0 < answer['retry_after'] <= cl.RETRY_WAIT_SECONDS
    assert cl.resolve(ledger, lookups(tmp_path, limited))['resolved_now'] == 0

    # Once the wait has passed, the attempts happen — and the stage is done
    # only when no row is owed one.
    for _ in range(cl.RESOLVE_ATTEMPTS):
        answer = cl.resolve(ledger, lookups(tmp_path, limited), wait=0)
    assert answer['remaining'] == 0 and answer['retry_after'] == 0
    assert ledger.state()['resolve']['done'] is True
    attempts = [row['resolution']['attempts'] for row in ledger.rows('reference')]
    assert attempts == [cl.RESOLVE_ATTEMPTS] * 3


def test_a_line_torn_inside_a_character_is_one_bad_row_not_a_dead_table(tmp_path):
    """A run killed mid-write can cut a line inside a multi-byte character.

    A text stream decodes while it iterates, so one torn ``ö`` raised
    ``UnicodeDecodeError`` out of :meth:`cl.Ledger.load` and every row in the
    file was lost — and the newline repair on the next append wrote a newline
    after the broken bytes and made it permanent. One torn line is one skipped,
    counted row, which is what the rest of the class already promised.
    """
    ledger = filled(tmp_path)
    row = ledger.rows('reference')[0]
    torn = json.dumps({**row, 'row_id': 'ref:r2',
                       'printed': {**row['printed'], 'title': 'Über die Größe'}},
                      ensure_ascii=False).encode('utf-8')
    cut = torn.index('Größe'.encode('utf-8')) + 3  # one byte into the ö
    with ledger.path.open('ab') as stream:
        stream.write(torn[:cut])
    # The append repairs the missing newline, which is what used to make the
    # tear permanent, and the row written after it is readable.
    ledger.append({**row, 'row_id': 'ref:r3'})

    rows, broken = ledger.load()
    assert broken == 1
    assert 'ref:r1' in rows and 'ref:r3' in rows, 'one torn line lost the whole table'
    assert 'ref:r2' not in rows
    totals = cl.counts(ledger)
    assert totals['unreadable_rows'] == 1
    assert any('could not be read' in line for line in cl.problems(totals))


def test_a_row_id_that_cannot_key_the_table_is_an_unreadable_row(tmp_path):
    """Readable JSON is not the same as a row this file can be indexed on.

    ``row_id`` is the key every stage replays on and every view sorts by. A
    line carrying a list or an object under it raised ``TypeError`` — an
    unhashable key — out of :meth:`cl.Ledger.load`, where a torn line a byte
    away is skipped and counted; a number raised nothing here and then raised
    out of whatever sorted the rows afterwards, somewhere with no idea what it
    was holding. Both are damage of the same kind as a torn line.
    """
    ledger = filled(tmp_path)
    sound = set(ledger.load()[0])
    good = ledger.rows('reference')[0]
    for row_id in (['ref', 'r2'], {'id': 'ref:r2'}, 7, '', '   ', None):
        with ledger.path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({**good, 'row_id': row_id}) + '\n')

    rows, broken = ledger.load()
    assert broken == 6
    assert sound == set(rows), 'the rows with a usable key are still the table'
    totals = cl.counts(ledger)
    assert totals['unreadable_rows'] == 6
    assert totals['references'] == 1 and totals['uses'] == 1
    assert any('could not be read' in line for line in cl.problems(totals))
    # The views every consumer and the specialist read sort these rows.
    assert sorted(rows) == sorted(sound)
    cl.problem_rows(ledger)


def test_a_row_shaped_so_this_module_cannot_hold_it_is_an_unreadable_row(tmp_path):
    """The shape check is the fields this module dereferences, and only those.

    ``kind`` is what every reading filters on, and ``resolution`` and
    ``printed`` are read with ``.get`` wherever a reference is counted or
    printed, so a line carrying a list under ``kind`` or a string under
    ``resolution`` raised out of the counting — which is the reading
    :func:`peerreviewagents.read_run` does on every consumer page. A row the
    table cannot hold is counted where a torn line is counted.
    """
    ledger = filled(tmp_path)
    sound = set(ledger.load()[0])
    reference, use = ledger.rows('reference')[0], ledger.rows('use')[0]
    damaged = [{**use, 'row_id': 'use:b9:1:r1', 'kind': ['use']},
               {**use, 'row_id': 'use:b9:2:r1', 'kind': {'kind': 'use'}},
               {**use, 'row_id': 'use:b9:3:r1', 'kind': 3},
               {**use, 'row_id': 'use:b9:4:r1', 'kind': 'verdict'},
               {**reference, 'row_id': 'ref:r9', 'resolution': 'exists: yes'},
               {**reference, 'row_id': 'ref:r8', 'resolution': ['yes']},
               {**reference, 'row_id': 'ref:r7', 'printed': 'A title, 2020'}]
    for row in damaged:
        with ledger.path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(row) + '\n')

    rows, broken = ledger.load()
    assert broken == len(damaged) and sound == set(rows)
    totals = cl.counts(ledger)
    assert totals['unreadable_rows'] == len(damaged) and totals['references'] == 1
    assert cl.summary_line(totals) and cl.problem_rows(ledger)

    # A field the module only compares or prints cannot crash it, and a row is
    # not thrown away over one: the specialist can still be shown that row.
    for field, value in (('exists', ['yes']), ('verdict', {'v': 'supports'}),
                         ('stage', ['verdict']), ('reference_id', ['r1'])):
        with ledger.path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({**use, 'row_id': f'use:b8:1:{field}',
                                     field: value}) + '\n')
    rows, broken = ledger.load()
    assert broken == len(damaged), 'only the shapes the code dereferences are rejected'
    assert len(rows) == len(sound) + 4


def test_every_row_the_server_writes_is_a_row_the_table_can_hold(tmp_path):
    """The shape check must not reject anything the one writer produces.

    The server is the only process that appends to this file, through
    :func:`build`, the resolve pass and the verdict tool. A check that turned
    one of their rows into an unreadable row would silently drop real
    citations, which is worse than the crashes it was added to stop.
    """
    ledger = judging_ledger(tmp_path)
    written = [json.loads(line) for line in
               ledger.path.read_text(encoding='utf-8').splitlines() if line.strip()]
    rows, broken = ledger.load()
    assert written and broken == 0
    assert {row['row_id'] for row in written} == set(rows)
    for row in written:
        assert cl._readable(row), row['row_id']
        assert row['kind'] in cl.ROW_KINDS


def test_a_batch_is_not_lost_to_a_row_whose_join_key_is_damaged(tmp_path):
    """``reference_id`` is the other field this file is indexed on.

    A row carrying a list under it raised ``TypeError`` on an unhashable key
    where the batch is assembled, and a sentence index stored as text sorted
    against one stored as a number raised there too. A row the table cannot
    join or order is left out rather than allowed to take the batch with it.
    """
    ledger = judging_ledger(tmp_path)
    use = next(row for row in ledger.rows('use'))
    ledger.append({**use, 'row_id': 'use:b1:9:junk', 'reference_id': ['r1'],
                   'verdict': None, 'claimed_by': None})
    ledger.append({**use, 'row_id': 'use:b1:x:r1', 'sentence_index': '3',
                   'verdict': None, 'claimed_by': None})
    reference = ledger.rows('reference')[0]
    ledger.append({**reference, 'row_id': 'ref:junk', 'reference_id': {'id': 'r1'}})

    rows = cl.batch(ledger, 'cite-1', size=5)
    # A sentence index that is not a number sorts as 0 rather than against one.
    assert [row['row_id'] for row in rows] == ['use:b1:x:r1', use['row_id']]
    assert all(row.get('reference') for row in rows), 'the sound rows still join'


def test_a_journal_is_not_its_own_family(tmp_path):
    """Containment read *Nature* and *Nature Methods* as one venue.

    The family name is a prefix of every journal in the family, so the venue
    mismatch that matters most in a reference list was the one comparison that
    could not raise it. Tokens in place instead, with abbreviation per token.
    """
    for printed, record in (('Nature', 'Nature Methods'),
                            ('Science', 'Science Advances'),
                            ('Cell', 'Cell Reports'),
                            ('Nature Methods', 'Nature Neuroscience'),
                            ('Journal of Neuroscience', 'Journal of Neurochemistry')):
        assert cl._venue_same(printed, record) is False, (printed, record)
    # And what the token comparison exists for keeps working: a style's
    # abbreviation is the same venue, country and edition leftovers included.
    for printed, record in (('J Biol Chem', 'Journal of Biological Chemistry'),
                            ('Proc. Natl. Acad. Sci. U.S.A.',
                             'Proceedings of the National Academy of Sciences'),
                            ('Nat. Methods', 'Nature Methods'),
                            ('J Neurosci', 'Journal of Neuroscience')):
        assert cl._venue_same(printed, record) is True, (printed, record)

    # End to end on the DOI path, where a venue mismatch can be raised: the
    # paper printed the family, the record is one journal in it.
    references = [{'id': 'r1', 'label': '1', 'title': TITLE, 'year': '2019',
                   'first_author': 'Lin, M.', 'doi': '10.1234/replay',
                   'venue': 'Nature',
                   'raw': '1. Lin M. ' + TITLE + '. Nature, 2019.'}]
    ledger = filled(tmp_path, references, 'Replay has been reported during quiet rest [1].')
    net = Net([('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2019',
                                                venue='Nature Methods')),
               ('DOI%3A', europepmc([]))])
    cl.resolve(ledger, lookups(tmp_path, net))
    resolution = {row['row_id']: row for row in ledger.rows()}['ref:r1']['resolution']
    assert resolution['exists'] == 'yes'
    assert resolution['mismatched'] == ['venue']


def test_a_table_of_nothing_but_could_not_check_is_not_complete(tmp_path):
    """``complete`` means answered, not attempted.

    Every reference had a resolution and every use had a verdict, so a run
    whose lookups never answered reported ``complete: True`` — and that one
    number is what a reader uses to decide how much of the reference list was
    checked.
    """
    ledger = filled(tmp_path)
    down = Net(fail=['api.crossref.org', 'www.ebi.ac.uk', 'api.datacite.org', 'doi.org'])
    for _ in range(cl.RESOLVE_ATTEMPTS):
        cl.resolve(ledger, lookups(tmp_path, down), wait=0)
    # Nothing is owed another attempt, so the stage is done: the stage finished
    # and the table still checked nothing.
    assert ledger.state()['resolve']['done'] is True
    row = cl.batch(ledger, 'cite-1')[0]
    stored, why = cl.verdict(ledger, 'cite-1', row['row_id'], 'cannot tell')
    assert why is None and stored['verdict'] == 'cannot tell'

    totals = cl.counts(ledger)
    assert (totals['could_not_check'], totals['uses_unjudged']) == (1, 0)
    assert totals['stages_done'] is True
    assert totals['complete'] is False
    assert any('could not be checked' in line for line in cl.problems(totals))


def test_a_doi_broken_across_a_line_is_not_a_doi_at_all(tmp_path):
    """A two-column PDF breaks a DOI mid-suffix, and the fragment is not one.

    ``doi:10.1007/s00134-020-\\n05991-x`` was read as
    ``10.1007/s00134-020-``, the handle API truthfully said no such handle, and
    the row accused the paper of printing a DOI that was never registered. The
    four ways a line break lands — after a hyphen, after the prefix slash,
    after a dot, after an underscore — all end the fragment on punctuation, so
    a trimmed DOI that does not end on a letter or a digit is not a DOI.
    """
    for text in ('doi:10.1007/s00134-020-\n05991-x',
                 'https://doi.org/10.1093/bioinformatics/\nbtz123',
                 '10.1016/j.cell.2020.01.\n001',
                 'doi: 10.1186/s12859-019-\n2778-5',
                 'Available at 10.5281/zenodo.\n1234567'):
        assert cl.doi_in(text) is None, text

    # The two shapes that are *not* breaks and were being thrown away with
    # them: a DOI at the end of a sentence, and the bracketed suffix every
    # Lancet DOI has. Both are the real identifier.
    assert cl.doi_in('doi:10.1016/j.cell.2020.01.001.') == '10.1016/j.cell.2020.01.001'
    assert cl.doi_in('10.1016/S0140-6736(20)30183-5.') == '10.1016/s0140-6736(20)30183-5'
    assert cl.doi_in('10.1093/nar/gkh103 (2004)') == '10.1093/nar/gkh103'

    # And the two it still refuses: a suffix cut off before its last segment
    # (a one- or two-digit tail before the dot is a number, not a sentence),
    # and a SICI, whose angle brackets make the half that was extracted look
    # like a whole identifier.
    assert cl.doi_in('10.1016/j.cell.2020.01.') is None
    assert cl.doi_in('see 10.1002/(SICI)1097-0258(19980815)17:15<1623::AID-SIM871>'
                     '3.0.CO;2-S here') is None


def test_only_a_doi_the_reference_list_gives_can_be_a_doi_that_does_not_exist(tmp_path):
    """Where the DOI was read decides what an unregistered DOI is allowed to mean.

    ``10.1038/nature12373Published online…`` extracts as a clean-shaped DOI
    with a word stuck on the end, so no shape check can catch it; the handle
    API says no such handle and the row read "the printed DOI is not registered
    with any agency" about a DOI the paper never printed. A truncated
    extraction and a wrong printed DOI look the same from here, so only a DOI
    the reference list hands over as its own field may be ``no``.
    """
    run_on = '1. Lin M. ' + TITLE + '. Nature 2013;499:295. 10.1038/nature12373Published online'
    scraped = [{'id': 'r1', 'label': '1', 'title': TITLE, 'year': '2013',
                'first_author': 'Lin, M.', 'raw': run_on}]
    rows = cl.reference_rows(scraped)
    assert rows[0]['printed']['doi'] == '10.1038/nature12373published'
    assert rows[0]['printed']['extracted']['doi'] == 'raw', 'nobody handed this over'

    # Nothing indexes it and the resolver has no handle for it: still not `no`.
    ledger = filled(tmp_path, scraped, 'Replay has been reported during quiet rest [1].')
    net = Net([NO_HANDLE, ('/works/10.1038', 404), ('/works?', crossref_search([])),
               ('/search?', europepmc([]))])
    cl.resolve(ledger, lookups(tmp_path, net))
    row = {r['row_id']: r for r in ledger.rows()}['ref:r1']
    resolution = row['resolution']
    assert resolution['exists'] == 'not located'
    assert resolution['printed_doi_registered'] is False
    assert resolution['printed_doi_source'] == 'raw'
    assert 'check the DOI in the PDF' in resolution['note']
    assert 'check the PDF' in cl.reference_problem(row)

    # The same DOI as the field `ingest` filled is the paper's own claim about
    # its own reference, and that one the resolver may contradict.
    given = [dict(scraped[0], doi='10.1038/nature12373published')]
    field = cl.Ledger(tmp_path / 'field')
    cl.build(field, paper(tmp_path / 'field', given,
                          'Replay has been reported during quiet rest [1].'), given)
    cl.resolve(field, cl.Lookups(tmp_path / 'field' / 'citations' / 'lookups', opener=Net(
        [NO_HANDLE, ('/works/10.1038', 404), ('/works?', crossref_search([])),
         ('/search?', europepmc([]))])))
    decided = {r['row_id']: r for r in field.rows()}['ref:r1']['resolution']
    assert decided['exists'] == 'no'
    assert decided['printed_doi_source'] == 'reference'
    assert 'check the DOI in the PDF' not in (decided['note'] or '')

    # And when the title search does find the work, the row is the work: the
    # DOI read off the text is not a mismatch against the record's DOI, it is
    # a line break to go and look at.
    hit = {'DOI': '10.1038/nature12373', 'title': [TITLE],
           'author': [{'given': 'Mei', 'family': 'Lin'}],
           'issued': {'date-parts': [[2013]]}, 'container-title': ['Nature'],
           'type': 'journal-article', 'abstract': 'Replay during quiet rest.'}
    found = cl.Ledger(tmp_path / 'found')
    cl.build(found, paper(tmp_path / 'found', scraped,
                          'Replay has been reported during quiet rest [1].'), scraped)
    cl.resolve(found, cl.Lookups(tmp_path / 'found' / 'citations' / 'lookups', opener=Net(
        [NO_HANDLE, ('/works/10.1038', 404), ('/works?', crossref_search([hit])),
         ('/search?', europepmc([]))])))
    resolved = {r['row_id']: r for r in found.rows()}['ref:r1']['resolution']
    assert resolved['exists'] == 'yes'
    assert 'doi' not in resolved['mismatched']
    assert 'check the PDF' in resolved['note']


def test_a_throttled_doi_resolver_is_could_not_check_whatever_its_body_says(tmp_path):
    """``responseCode: 100`` only means "no such handle" in an answer about one.

    A proxy in front of doi.org answers 429 and 503 with whatever body it
    likes, and the handle leg read the code out of the body without looking at
    the status it came with — so a throttled route could make a registered DOI
    ``no``. ``no`` now needs the 404 the API uses for a handle it does not
    have.
    """
    references = [{'id': 'r1', 'label': '1', 'title': TITLE, 'year': '2019',
                   'first_author': 'Lin, M.', 'doi': '10.1234/replay',
                   'raw': '1. Lin M. ' + TITLE + '. J Neurosci, 2019.'}]
    for status in (429, 503):
        run = tmp_path / str(status)
        ledger = cl.Ledger(run)
        cl.build(ledger, paper(run, references,
                               'Replay has been reported during quiet rest [1].'), references)
        net = Net([('doi.org/api/handles', (status, {'responseCode': 100, 'handle': 'x'})),
                   ('/works/10.1234', 404), ('/works?', crossref_search([])),
                   ('/search?', europepmc([]))])
        for _ in range(cl.RESOLVE_ATTEMPTS):
            cl.resolve(ledger, cl.Lookups(run / 'citations' / 'lookups', opener=net), wait=0)
        resolution = {r['row_id']: r for r in ledger.rows()}['ref:r1']['resolution']
        assert resolution['exists'] != 'no', status
        assert resolution['printed_doi_registered'] is None, status


def test_an_acronym_is_not_a_different_venue(tmp_path):
    """The reference list prints *PNAS*; the index holds the words it stands for.

    A token comparison has nothing to compare a one-token acronym against, so
    every reference printed in the style most journals ask for raised "printed
    venue differs from the indexed record" — a mismatch the specialist then
    spent a re-check on. One token is read as an initialism of the other
    side's significant words, a parenthetical edition is dropped before the
    comparison, and anything still unclear is not compared rather than wrong.
    """
    for printed, record in (('PNAS', 'Proceedings of the National Academy of Sciences'),
                            ('NEJM', 'The New England Journal of Medicine'),
                            ('JAMA', 'Journal of the American Medical Association'),
                            ('BMJ', 'British Medical Journal'),
                            ('JACS', 'Journal of the American Chemical Society'),
                            ('NeurIPS', 'Advances in Neural Information Processing Systems'),
                            ('PNAS', 'Proc Natl Acad Sci U S A')):
        assert cl._venue_same(printed, record) is True, (printed, record)

    # A parenthetical is an index's own edition note, not part of the name.
    for printed, record in (('Science (80-. )', 'Science'),
                            ('Bioinformatics', 'Bioinformatics (Oxford, England)'),
                            ('Science', 'Science (80-. )')):
        assert cl._venue_same(printed, record) is True, (printed, record)

    # None of which weakens the comparison that matters: a family name is
    # still not one journal in the family.
    for printed, record in (('Nature', 'Nature Methods'),
                            ('Cell', 'Cell Reports'),
                            ('Science', 'Science Advances')):
        assert cl._venue_same(printed, record) is False, (printed, record)

    # And a one-token name that is neither an initialism nor a prefix is not
    # compared, because this cannot tell which it is.
    assert cl._venue_same('Methods', 'Nature Methods') is None

    # End to end on the DOI path, the one path a venue mismatch can be raised
    # from: printed PNAS, indexed in full, and no problem to re-check.
    references = [{'id': 'r1', 'label': '1', 'title': TITLE, 'year': '2019',
                   'first_author': 'Lin, M.', 'doi': '10.1234/replay', 'venue': 'PNAS',
                   'raw': '1. Lin M. ' + TITLE + '. PNAS, 2019.'}]
    ledger = filled(tmp_path, references, 'Replay has been reported during quiet rest [1].')
    net = Net([('/works/10.1234', crossref_work(
                   '10.1234/replay', TITLE, '2019',
                   venue='Proceedings of the National Academy of Sciences')),
               ('DOI%3A', europepmc([]))])
    cl.resolve(ledger, lookups(tmp_path, net))
    row = {r['row_id']: r for r in ledger.rows()}['ref:r1']
    assert row['resolution']['exists'] == 'yes'
    assert row['resolution']['mismatched'] == []
    assert not cl.reference_problem(row)


# -- a DOI the reader broke, and what may never follow from one -------------
#
# The 0.9.0 corpus had eight references called non-existent. Every one of them
# is the same accident: the PDF text layer prints the DOI with a space inside
# it (``https://doi.org/10.4049/jimmunol. 1203102``), the reader handed over
# the half before the break as the reference's own ``doi`` field, Crossref and
# the handle API truthfully said they had never heard of that half, and —
# because those references print no title to search for — the row concluded
# that the work does not exist. None of the eight is fabricated; all eight are
# real papers whose DOIs are on their pages. The tests below are those eight
# shapes.


#: One of the eight, as the reader handed it over: the printed DOI cut at the
#: space, and no title, which is what let the old `no` fire on a handle 404.
SPLIT = [{'id': 'r1', 'label': '1', 'first_author': 'Mikami, N.', 'year': '2013',
          'doi': '10.4049/jimmunol',
          'raw': '1. Mikami N, Watanabe K, Yoshikawa N, et al. Calcitonin gene-related '
                 'peptide regulates type IV hypersensitivity. J Immunol 2013;190(8):4046-4055. '
                 'https://doi.org/10.4049/jimmunol. 1203102'}]

#: What the repaired DOI is: the identifier the page prints.
WHOLE = '10.4049/jimmunol.1203102'

#: The same reference with nothing title-shaped in its raw string, so no title
#: search can run and the repair leg is the only leg left. Seven of the eight
#: 0.9.0 rows gave no title field; this is the stronger version of that shape.
UNTITLED = [{**SPLIT[0], 'raw': '1. Mikami N, Watanabe K, Yoshikawa N, et al. '
                                'https://doi.org/10.4049/jimmunol. 1203102'}]


def split_doi_row(tmp_path, net, references=None, name='review'):
    """Resolve one broken-DOI reference and hand back its resolution row."""
    ledger = cl.Ledger(tmp_path / name)
    chosen = SPLIT if references is None else references
    cl.build(ledger, paper(tmp_path / name, chosen,
                           'Neuropeptide signalling shapes the response [1].'), chosen)
    cl.resolve(ledger, cl.Lookups(tmp_path / name / 'citations' / 'lookups', opener=net))
    return {row['row_id']: row for row in ledger.rows()}['ref:r1']


def test_a_doi_the_reader_split_across_a_space_is_rejoined_and_resolves(tmp_path):
    """The half-DOI resolves nowhere; the DOI the page prints resolves fine.

    This is the whole of the 0.9.0 ``exists: no`` list. The row is not evidence
    about the paper at all: joining the printed DOI back across the space the
    reader lost gives a real Crossref record whose first author is the one the
    reference prints, so the reference exists, the DOI it prints is right, and
    the only thing wrong is the text layer it was read out of. The repaired DOI
    must never be raised as the paper printing a DOI that disagrees with the
    record — that mismatch was the reader's space.
    """
    net = Net([('/works/' + WHOLE, crossref_work(
                   WHOLE, 'Calcitonin gene-related peptide regulates type IV hypersensitivity',
                   '2013', author='Mikami', venue='Journal of Immunology')),
               ('/works/10.4049/jimmunol', 404), NO_HANDLE])
    row = split_doi_row(tmp_path, net)
    resolution = row['resolution']
    assert resolution['exists'] == 'yes'
    assert resolution['method'] == 'doi-repaired'
    assert resolution['repaired_doi'] == WHOLE
    assert resolution['printed_doi_damaged'] is True
    assert resolution['repaired_dois'] == [WHOLE]
    assert resolution['printed_doi_registered'] is False
    assert 'doi' not in resolution['mismatched'], 'the reader lost the space, not the paper'
    assert 'about the reader, not about the paper' in resolution['note']

    # The row is still worth a human eye — the PDF is where the DOI can be
    # confirmed — but the reason says which side the fault is on.
    reason = cl.reference_problem(row)
    assert 'cut short' in reason and 'the reader and not the paper' in reason
    assert 'does not exist' not in reason


def test_a_rejoined_doi_by_other_authors_is_refused_rather_than_resolved(tmp_path):
    """Joining a DOI across a space can land on a real record of someone else's paper.

    ``10.4049/jimmunol.1203102`` is a guess about the reader, so the record it
    returns has to be corroborated before it is taken: a wrong record here is
    worse than no record, because its abstract becomes the source text every
    verdict about that reference is judged against. The row keeps the candidate
    it refused, and it still may not be called non-existent.
    """
    net = Net([('/works/' + WHOLE, crossref_work(
                   WHOLE, 'An unrelated study of mast cells', '2013', author='Okada')),
               ('/works/10.4049/jimmunol', 404), NO_HANDLE])
    resolution = split_doi_row(tmp_path, net, UNTITLED)['resolution']
    assert resolution['exists'] == 'not located'
    assert resolution['method'] == 'doi-repair'
    assert resolution['repairs_refused'] == [WHOLE]
    assert resolution.get('repaired_doi') is None
    assert resolution.get('record') is None, 'a refused candidate is not the work'
    assert WHOLE in resolution['note'] and 'check the DOI in the PDF' in resolution['note']


def test_a_doi_the_reader_broke_can_never_make_a_reference_not_exist(tmp_path):
    """The eight rows, replayed: not one of them may reach ``no`` any more.

    Nothing answers for either DOI and neither index lists the title. That is
    exactly the evidence 0.9.0 had, and it printed "this reference does not
    exist" about eight real papers. A row whose printed DOI is cut short is a
    row about a reader, so the hardest verdict available to it is "not
    located", and the sentence has to name the DOI the page prints so whoever
    reads it looks there.
    """
    titled = [dict(SPLIT[0], title='Calcitonin gene-related peptide regulates '
                                   'type IV hypersensitivity')]
    net = Net([('/works/10.4049/jimmunol', 404), NO_HANDLE,
               ('/works?', crossref_search([])), ('/search?', europepmc([]))])
    row = split_doi_row(tmp_path, net, titled)
    resolution = row['resolution']
    assert resolution['exists'] == 'not located'
    assert resolution['method'] == 'title-search'
    assert resolution['repaired_dois'] == [WHOLE]
    assert WHOLE in resolution['note']
    assert 'check the DOI in the PDF' in resolution['note']
    assert 'cut short' in cl.reference_problem(row)

    # And with no title to search for anywhere, not in the field and not in the
    # raw string either, the state is the same, by the repair leg alone.
    bare = split_doi_row(tmp_path, Net([('/works/10.4049/jimmunol', 404), NO_HANDLE]),
                         UNTITLED, name='bare')['resolution']
    assert bare['exists'] == 'not located'
    assert bare['method'] == 'doi-repair'

    # A lookup that did not answer about the repaired DOI is weaker still: the
    # index was asked and said nothing, so the row knows less, not more.
    quiet = split_doi_row(tmp_path, Net([('/works/10.4049/jimmunol', 404), NO_HANDLE],
                                        fail=['/works/' + WHOLE]), name='quiet')['resolution']
    assert quiet['exists'] == 'could not check'
    assert 'that lookup did not answer' in quiet['note']

    for state in (resolution, bare, quiet):
        assert state['exists'] != 'no'


def test_a_reference_nothing_could_be_asked_about_says_no_lookup_was_made(tmp_path):
    """"The lookups did not answer" blamed two indexes for 55 rows nobody asked.

    A reference this version read no DOI and no searchable title out of has no
    question to put to an index. That is this module's own extraction falling
    short, and the row has to say so: a reader of the report cannot tell a down
    host from an empty row, and 0.9.0's wording said the hosts were asked.
    """
    nothing = [{'id': 'r1', 'label': '1', 'title': 'Ibid.', 'year': '2016',
                'raw': '1. Ibid., p. 40.'}]
    net = Net()
    row = split_doi_row(tmp_path, net, nothing)
    resolution = row['resolution']
    assert resolution['exists'] == 'could not check'
    assert resolution['looked_up'] is False
    assert resolution['requests'] == [] and net.urls == [], 'nothing may be asked'
    assert resolution['note'].startswith('No lookup was made for this reference')
    assert 'no lookup was made' in cl.reference_problem(row)

    ledger = cl.Ledger(tmp_path / 'review')
    totals = cl.counts(ledger)
    assert (totals['could_not_check'], totals['no_lookup']) == (1, 1)
    problems = cl.problems(totals)
    assert any('never looked up at all' in line for line in problems)
    assert not any('the lookups did not answer' in line for line in problems)


def test_the_doi_a_split_page_prints_is_recovered_and_prose_is_not_absorbed(tmp_path):
    """Every one of the eight, as a string, plus the two shapes that must not grow.

    The candidates come out of the raw reference text, not out of the DOI
    field, because the field is the half that survived. A space is where the
    DOI may continue, so what follows it decides: an identifier-shaped token
    continues it, a word does not — otherwise the row would be looked up as
    ``…jpain.2016.02.011Publisher's`` and the sentence after the reference
    would become part of the identifier.
    """
    corpus = [
        ('10.1016/j.jconrel.2016.01', '10.1016/j.jconrel.2016.01.026',
         'Santiago G, Cha BH. Delivery strategies. J Controlled Release 2016;240:349-363. '
         'https://doi.org/10.1016/j.jconrel.2016.01. 026'),
        ('10.1097/ajp.0b013', '10.1097/ajp.0b013e31820e12f5',
         'Goncalves DA. Temporomandibular disorders. Clin J Pain 2011;27(7):611-615. '
         'https://doi.org/10.1097/AJP.0b013 e31820e12f5'),
        ('10.3969/j.issn', '10.3969/j.issn.1672-7347.2010.02.002',
         'Li Y. Effect of calcitonin. Zhong Nan Da Xue 2010;35(2):100-106. '
         'https://doi.org/ 10.3969/j.issn. 1672-7347.2010.02.002'),
        ('10.4049/jimmunol', '10.4049/jimmunol.1203102',
         'Mikami N. CGRP and cAMP. J Immunol 2013;190(8):4046-4055. '
         'https://doi.org/10.4049/jimmunol. 1203 102'),
        ('10.1097/bor.00000', '10.1097/bor.0000000000000354',
         'Miller RE. Nerve growth factor blockade. Curr Opin Rheumatol 2017;29(1):110-118. '
         'https://doi.org/10.1097/bor.00000 00000000354'),
        ('10.1016/j.celli', '10.1016/j.cellimm.2018.02.005',
         "T'Jonck W. Niche signals. Cell Immunol 2018;330:43-53. "
         'https://doi.org/10.1016/j.celli mm.2018.02.005'),
        ('10.1016/j.jpain.2016.02.01', '10.1016/j.jpain.2016.02.011',
         'Zhang H. Dorsal root ganglion infiltration. J Pain 2016;17(7):775-786. '
         "https://doi. org/10.1016/j.jpain.2016.02.01 1 Publisher's Note Springer Nature "
         'remains neutral with regard to jurisdictional claims'),
        ('10.1007/978-3-6', '10.1007/978-3-662-54357-3_1',
         '11. Bhushan, B. Introduction to nanotechnology. Springer handbook of '
         'nanotechnology, 1-19. (2017). https://doi.org/10.1007/978-3-6 62-54357-3_1'),
    ]
    for printed, whole, raw in corpus:
        assert whole in cl.doi_repairs(raw, printed), (printed, raw)

    # The sentence after a reference is not part of its DOI, and a DOI that is
    # whole already is not grown into the next token.
    jpain = cl.doi_repairs(corpus[6][0], corpus[6][2])
    assert all("publisher" not in candidate for candidate in jpain)
    assert cl.doi_repairs('Lin M. ' + TITLE + '. 10.1234/replay. Replay was reported',
                          '10.1234/replay') == []
    # A DOI the raw text does not contain cannot be repaired from it: the
    # hypothesis is about this page's own text layer and nothing else.
    assert cl.doi_repairs('1. Lin M. ' + TITLE + '. Neuron 2019.', '10.1234/replay') == []


# -- the reference styles the page prints -----------------------------------


def reference_row(tmp_path, references, name='review'):
    """One reference row as the build stage leaves it: what the parser read."""
    ledger = cl.Ledger(tmp_path / name)
    cl.build(ledger, paper(tmp_path / name, references), references)
    return {row['row_id']: row for row in ledger.rows()}['ref:r1']


#: The style 29 of one 0.9.0 paper's 31 references are printed in, with no
#: title field of its own: ``Authors: Title. Venue year, vol(issue):pages``.
COLON_STYLE = [{'id': 'r1', 'label': '1',
                'raw': '14. Nicholson DT, Chalk C, Funnell WRJ, Daniel SJ: Can virtual reality '
                       'improve anatomy education? A randomised controlled study of a '
                       'computer-generated three-dimensional anatomical ear model. Medical '
                       'education 2006, 40(3):1081-1087.'}]


def test_a_style_that_prints_the_title_after_the_authors_is_read_and_searched(tmp_path):
    """55 of 325 references were never asked about, because no title was read.

    A reference list that prints ``Authors: Title. Venue year, vol(issue):pages``
    and gives no title field left 0.9.0 with nothing to search for, so 29 real
    references in one paper came out "could not check" without a single lookup
    — and the write-up blamed the indexes. The style is read here, the title is
    searched, and the venue and first author are read with it, because those
    are what a mismatch is judged on.
    """
    row = reference_row(tmp_path, COLON_STYLE)
    printed = row['printed']
    assert printed['title'] == ('Can virtual reality improve anatomy education? A randomised '
                                'controlled study of a computer-generated three-dimensional '
                                'anatomical ear model.')
    assert printed['venue'] == 'Medical education', 'the volume and pages are not the journal'
    assert printed['first_author'] == 'nicholson'
    assert printed['extracted']['title'] == 'raw', 'a guess has to say it is a guess'
    assert cl.searchable(printed['title'])

    # And the title that was read is the title that gets asked about.
    ledger = cl.Ledger(tmp_path / 'review')
    hit = {'DOI': '10.1111/j.1365-2929.2006.02592.x',
           'title': ['Can virtual reality improve anatomy education? A randomised controlled '
                     'study of a computer-generated three-dimensional anatomical ear model'],
           'author': [{'given': 'Dale', 'family': 'Nicholson'}],
           'issued': {'date-parts': [[2006]]},
           'container-title': ['Medical education'],
           'abstract': 'Students using the three-dimensional model scored higher.'}
    net = Net([('/works?', crossref_search([hit])), ('/search?', europepmc([]))])
    cl.resolve(ledger, lookups(tmp_path, net))
    resolution = {row['row_id']: row for row in ledger.rows()}['ref:r1']['resolution']
    assert resolution['exists'] == 'yes' and resolution['method'] == 'crossref-title'
    assert resolution['looked_up'] is True
    assert resolution['mismatched'] == []
    assert resolution['abstract'], 'a resolved record is also a source text to judge against'


def test_a_title_a_question_mark_cuts_short_does_not_leave_its_rest_as_the_venue(tmp_path):
    """``education? A randomised controlled study …`` is one title, not a journal.

    A question mark ends a sentence, so the sentence after it is the rest of
    the title. Read as the venue it is a journal name no index can match, and
    a printed venue that disagrees with the record is a mismatch finding about
    a correctly cited paper.
    """
    printed = reference_row(tmp_path, COLON_STYLE)['printed']
    assert 'randomised controlled study' in printed['title']
    assert printed['venue'] == 'Medical education'

    # Where the sentence after the question mark is the venue — it carries the
    # volume and the year — the title stops at the question mark.
    short = [{**COLON_STYLE[0],
              'raw': '1. Nicholson DT, Chalk C: Can virtual reality improve anatomy education? '
                     'Medical education 2006, 40(3):1081-1087.'}]
    printed = reference_row(tmp_path, short, name='short')['printed']
    assert printed['title'] == 'Can virtual reality improve anatomy education?'
    assert printed['venue'] == 'Medical education'


def test_a_colon_inside_a_title_is_not_the_boundary_after_the_authors(tmp_path):
    """``Alganem K, et al. Kaleidoscope: a new bioinformatics pipeline …``.

    The colon style would read everything before the first colon as the authors
    here, which swallows the first word of the title and loses the venue. A
    full stop inside that candidate author block — ``et al.`` is not one, a
    sentence is — refuses the style, and the numbered style reads the row
    properly. The venue is spelled with a small first letter, which no sentence
    split finds on its own.
    """
    printed = reference_row(tmp_path, [{
        'id': 'r1', 'label': '1',
        'raw': '28. Alganem K, et al. Kaleidoscope: a new bioinformatics pipeline web '
               'application for in silico hypothesis exploration of omics signatures. '
               'bioRxiv, 2020:2020.05.01.070805. https://doi.org/10.1101/2020.05.01.070805.'}])[
        'printed']
    assert printed['title'] == ('Kaleidoscope: a new bioinformatics pipeline web application '
                               'for in silico hypothesis exploration of omics signatures')
    assert printed['venue'] == 'bioRxiv'
    assert printed['first_author'] == 'alganem'


def test_a_style_whose_boundary_lands_inside_the_author_list_is_refused(tmp_path):
    """Half a read style is worse than none: the half is what gets searched.

    ``Andre Tavora de A. Silva, Claudio Ferreira Dias, and Gustavo
    Fraidenraich.`` has a full stop after an initial in the middle of it, and
    the text after that stop opens with two more names. A title search for the
    rest of an author list returns an index's nearest neighbours to nothing, so
    the row is left with no title at all and says that no lookup was made.
    """
    row = reference_row(tmp_path, [{
        'id': 'r1', 'label': '1',
        'raw': '[8] Andre Tavora de A. Silva, Claudio Ferreira Dias, and Gustavo Fraidenraich. '
               'Hybrid beamforming design. IEEE Wireless Communications, 25(4):40-46, '
               'August 2018.'}])
    assert row['printed']['title'] is None
    assert row['printed']['extracted']['title'] is None

    ledger = cl.Ledger(tmp_path / 'review')
    net = Net()
    cl.resolve(ledger, lookups(tmp_path, net))
    resolution = {row['row_id']: row for row in ledger.rows()}['ref:r1']['resolution']
    assert net.urls == [], 'a name list is not a question to put to an index'
    assert resolution['exists'] == 'could not check' and resolution['looked_up'] is False


def test_a_word_ending_in_an_abbreviation_does_not_swallow_the_next_sentence():
    """``a randomized trial.`` ends in ``al.`` and ended no sentence in 0.9.0.

    The abbreviation guard matched anywhere in a word, so every sentence
    ending in *trial*, *total* or *clinical* was read joined to the one after
    it — in a reference list that put the venue inside the title, and in the
    manuscript that it read citing sentences out of.
    """
    assert cl.sentences('Anatomy by simulation: a randomized trial. Medical education 2006.') == [
        'Anatomy by simulation: a randomized trial.', 'Medical education 2006.']
    assert cl.sentences('Replay was reported in total. Six rats were used.') == [
        'Replay was reported in total.', 'Six rats were used.']
    # And the abbreviation itself still holds a sentence together.
    assert cl.sentences('Mikami N, et al. CGRP regulates hypersensitivity.') == [
        'Mikami N, et al. CGRP regulates hypersensitivity.']


def test_a_title_read_off_the_raw_string_is_never_a_mismatch_finding(tmp_path):
    """A parser's guess may not be reported as what the paper printed.

    The title here was read out of the reference text by this module, not given
    as a field by the reader, and the record the DOI resolves to is the right
    work. A disagreement between a guess and the record is this module's
    mistake; filed as a mismatch it is a finding about a reference that is
    perfectly correct.
    """
    guessed = [{'id': 'r1', 'label': '1', 'year': '2019', 'doi': '10.1234/replay',
                'raw': '1. Lin M. Replay of hippocampal sequences during quiet rest in rats. '
                       'Journal of Neuroscience 2019;39:1-10.'}]
    ledger = cl.Ledger(tmp_path / 'review')
    cl.build(ledger, paper(tmp_path, guessed), guessed)
    printed ={row['row_id']: row for row in ledger.rows()}['ref:r1']['printed']
    assert printed['extracted']['title'] == 'raw'
    assert printed['title'] != TITLE, 'the guess and the record disagree'

    net = Net([('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2019'))])
    cl.resolve(ledger, lookups(tmp_path, net))
    resolution = {row['row_id']: row for row in ledger.rows()}['ref:r1']['resolution']
    assert resolution['exists'] == 'yes' and resolution['method'] == 'doi'
    assert resolution['matches']['title'] is None, 'a guess is not compared'
    assert 'title' not in resolution['mismatched']


# -- a repaired DOI no index holds ------------------------------------------


#: The eighth of the eight broken DOIs: rejoined it is 404 at Crossref and has
#: a handle at the DOI resolver, because another agency registered it.
ELSEWHERE = '10.3969/j.issn.1672-7347.2010.02.002'
#: That reference as the reader handed it over, its DOI cut at the space.
OTHER_AGENCY = [{'id': 'r1', 'label': '1', 'first_author': 'Li, Y.', 'year': '2010',
                 'doi': '10.3969/j.issn',
                 'raw': '1. Li Y, Zhang X. Effect of calcitonin gene-related peptide on bone '
                        'marrow stromal cells. Zhong Nan Da Xue Xue Bao 2010;35(2):100-106. '
                        'https://doi.org/ 10.3969/j.issn. 1672-7347.2010.02.002'}]


def test_a_repaired_doi_crossref_lacks_is_still_asked_of_the_doi_resolver(tmp_path):
    """Crossref not holding a DOI is not the DOI system saying there is no DOI.

    This is the eighth row of the eight: the rejoined DOI is 404 at Crossref,
    and the resolver has a handle for it, because an agency Crossref reads no
    metadata from registered it. The repair leg asked Crossref alone, so a
    correctly repaired, live DOI was left at "not located" — a real reference
    reported as one nothing indexes.

    The row says the work exists and carries no record, and the note has to say
    why: there is nothing to corroborate the printed authors against, so
    ``repaired_doi`` here does not mean the authors agree.
    """
    net = Net([('doi.org/api/handles/' + ELSEWHERE, {'responseCode': 1, 'values': []}),
               NO_HANDLE])
    row = split_doi_row(tmp_path, net, OTHER_AGENCY)
    resolution = row['resolution']
    assert resolution['exists'] == 'yes'
    assert resolution['method'] == 'doi-repaired-handle'
    assert resolution['repaired_doi'] == ELSEWHERE
    assert resolution['printed_doi_registered'] is False
    assert resolution.get('record') is None
    assert resolution['mismatched'] == [], 'no record is nothing to disagree with'
    assert not resolution.get('abstract'), 'no metadata record is no source text either'
    assert 'could not be corroborated' in resolution['note']
    assert ELSEWHERE in resolution['note']
    assert 'about the reader, not about the paper' in resolution['note']

    totals = cl.counts(cl.Ledger(tmp_path / 'review'))
    assert (totals['resolved'], totals['not_located'], totals['not_found']) == (1, 0, 0)


def test_a_repaired_doi_an_agency_registered_is_named_by_its_agency(tmp_path):
    """The agency route answers for a repaired DOI as it does for a printed one.

    Where Crossref's agency index names who registered the rejoined DOI, that
    is the stronger answer of the two and the row records it, still without a
    metadata record and still without claiming the authors were corroborated.
    """
    net = Net([('/works/' + ELSEWHERE + '/agency',
                {'message': {'DOI': ELSEWHERE, 'agency': {'id': 'mEDRA'}}}),
               NO_HANDLE])
    resolution = split_doi_row(tmp_path, net, OTHER_AGENCY)['resolution']
    assert resolution['exists'] == 'yes'
    assert resolution['method'] == 'doi-repaired-agency'
    assert resolution['registered_with'] == 'medra'
    assert resolution['repaired_doi'] == ELSEWHERE
    assert resolution.get('record') is None
    assert 'could not be corroborated' in resolution['note']

    # A candidate the resolver has no handle for is still not the work, and a
    # resolver that did not answer is weaker than one that said no.
    none = split_doi_row(tmp_path, Net([NO_HANDLE]), OTHER_AGENCY, name='none')['resolution']
    assert none['exists'] != 'yes' and none['exists'] != 'no'
    quiet = split_doi_row(tmp_path, Net([NO_HANDLE], fail=['api/handles/' + ELSEWHERE]),
                          OTHER_AGENCY, name='quiet')['resolution']
    assert quiet['exists'] == 'could not check'


def test_a_record_a_repaired_doi_resolves_to_still_has_to_be_corroborated(tmp_path):
    """The registration routes do not loosen the corroboration rule.

    A Crossref record for a rejoined DOI is still a guess about the reader, so
    a record whose authors disagree with the printed ones is refused — and the
    agency and handle routes are then asked about that same candidate, because
    "Crossref holds someone else's paper under this DOI" is not "this DOI does
    not exist".
    """
    net = Net([('/works/' + ELSEWHERE + '/agency', 404),
               ('/works/' + ELSEWHERE, crossref_work(
                   ELSEWHERE, 'An unrelated study of mast cells', '2013', author='Okada')),
               ('doi.org/api/handles/' + ELSEWHERE, {'responseCode': 1, 'values': []}),
               NO_HANDLE])
    resolution = split_doi_row(tmp_path, net, OTHER_AGENCY)['resolution']
    assert resolution['repairs_refused'] == [ELSEWHERE]
    assert resolution.get('record') is None
    assert resolution['exists'] != 'yes', 'a refused candidate is not a registration'


# -- the passage a verdict rests on -----------------------------------------
#
# A full text is twenty to a hundred times longer than the window a worker is
# shown, so which part of it is chosen decides what the worker can answer.
# These tests pin the choice: the citing sentence picks the passages, the same
# sentence always picks the same ones, a quote has to come out of a passage
# that was really shown, and a source that gave no body is not full text.

#: An open-access article as Europe PMC serves it: front matter, then a body
#: whose first paragraph is about other people's work and whose result — the
#: one the citing sentence is about — is thousands of characters in.
def jats(result, filler=120):
    padding = ('Animals were housed in groups of four under a twelve-hour cycle. '
               'Electrodes were lowered in half-millimetre steps across sessions. ') * filler
    return ('<article><front><article-meta><title-group><article-title>'
            + TITLE + '</article-title></title-group></article-meta></front>'
            '<body><sec><title>Introduction</title><p>Spatial coding in rodents has '
            'a long history, and the anatomy of the region has been described in '
            'detail elsewhere.</p></sec><sec><title>Methods</title><p>' + padding
            + '</p></sec><sec><title>Results</title><p>' + result
            + '</p></sec></body></article>')


OPEN_ACCESS_HIT = {'doi': '10.1234/replay', 'title': TITLE, 'authorString': 'Lin M, Ito K.',
                   'firstPublicationDate': '2019-04-01', 'pmcid': 'PMC12345',
                   'journalTitle': 'Journal of Neuroscience', 'isOpenAccess': 'Y'}
RESULT = ('Replay of the same place-cell sequences was seen during quiet rest in '
          'every animal, though only in the first twenty minutes after the task.')


def full_text_ledger(tmp_path, body, abstract=None, hit=None, name='review', **kwargs):
    """A ledger resolved against an open-access article, with a full text to window."""
    ledger = cl.Ledger(tmp_path / name)
    cl.build(ledger, paper(tmp_path / name, **kwargs), listed(kwargs.get('references')))
    net = Net([('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2019',
                                                abstract=abstract)),
               ('DOI%3A', europepmc([hit if hit is not None else OPEN_ACCESS_HIT])),
               ('PMC12345/fullTextXML', body)])
    cl.resolve(ledger, cl.Lookups(tmp_path / name / 'citations' / 'lookups', opener=net))
    return ledger, net


def test_the_passages_a_worker_sees_are_the_ones_the_citing_sentence_points_at(tmp_path):
    """The window is chosen by the sentence being checked, not by the file order.

    This is the fault the item exists for. The window used to be the first
    characters of the full text — the title, the authors and an introduction
    about other people's work — so a sentence citing a paper for its result was
    judged against its introduction, and `cannot tell` was the honest answer to
    a passage that never had the answer in it.
    """
    ledger, _ = full_text_ledger(tmp_path, jats(RESULT))
    row = cl.batch(ledger, 'cite-1')[0]
    assert row['source_kind'] == 'full text'
    assert 'Replay of the same place-cell sequences' in row['source_text']
    assert 'the first twenty minutes' in row['source_text'], (
        'the qualification around the result has to be inside the window, '
        'or a worker reads a finding as a flat claim')
    assert len(row['source_text']) <= cl.SOURCE_TEXT_LIMIT
    assert 'subject-matter words' in row['passage_rule']
    reference = {one['row_id']: one for one in ledger.rows()}['ref:r1']
    # The window this stage used to send, on the same row: the opening, which
    # is where the result is not.
    opening = cl.source_window(reference)
    assert 'Replay of the same place-cell sequences' not in opening['source_text']
    assert 'opening' in opening['passage_rule']
    # Where in the stored text the passages came from, so "this verdict rests
    # on full text" can be checked rather than taken on trust. The offsets are
    # the ledger's, not the worker's: it has the text and the rule.
    assert 'passages' not in row and 'source_passages' not in row
    stored = cl.squeeze(reference['resolution']['full_text'])
    spans = cl.source_window(reference, row['sentence'])['passages']
    assert spans
    for span in spans:
        assert stored[span['start']:span['end']] in row['source_text']


def test_a_citing_sentence_the_paper_shares_nothing_with_gets_the_opening(tmp_path):
    """No shared subject matter is no basis for choosing, so the opening it is.

    And the row says which of the two rules produced the window, because a
    worker reading the opening of a paper is in the position every `cannot
    tell` in 0.9.0 was in, and a reader of the table should be able to see it.
    """
    ledger, _ = full_text_ledger(
        tmp_path, jats(RESULT),
        text='Funding bodies were acknowledged by all of the authors [1].')
    row = cl.batch(ledger, 'cite-1')[0]
    assert row['source_text'].startswith('FULL TEXT (opening)')
    assert 'Spatial coding in rodents' in row['source_text']
    assert 'shares no subject-matter word' in row['passage_rule']


def test_the_same_sentence_always_chooses_the_same_passages(tmp_path):
    """A verdict is checked against the window it was judged from, so it is stable.

    :func:`check_verdict` rebuilds the window from the stored full text and the
    citing sentence to find out whether the quote was really in what the worker
    was shown. If the choice moved between the two calls, every full-text
    verdict would be a coin toss.
    """
    ledger, _ = full_text_ledger(tmp_path, jats(RESULT))
    reference = {one['row_id']: one for one in ledger.rows()}['ref:r1']
    sentence = cl.batch(ledger, 'cite-1')[0]['sentence']
    first = cl.source_window(reference, sentence)
    for _ in range(3):
        assert cl.source_window(reference, sentence) == first
    # And a different sentence is allowed to get a different window: that is
    # the whole point of choosing by sentence.
    other = cl.source_window(reference, 'Electrodes were lowered in half-millimetre steps.')
    assert other['source_text'] != first['source_text']


def test_a_quote_out_of_the_full_text_is_accepted_and_a_reassembled_one_is_not(tmp_path):
    """The passage rule does not loosen because the source got longer.

    A quote has to appear in the text the worker was shown. Two passages from
    different parts of one paper are not one sentence, so the gap between them
    stays in the text the quote is checked against and a quote spanning it is
    refused like any other reassembly.
    """
    ledger, _ = full_text_ledger(tmp_path, jats(RESULT))
    row = cl.batch(ledger, 'cite-1')[0]
    stored, why = cl.verdict(ledger, 'cite-1', row['row_id'], 'partly supports',
                             'Replay of the same place-cell sequences was seen during quiet rest')
    assert why is None and stored['verdict'] == 'partly supports'
    assert stored['source_kind'] == 'full text'
    assert stored['passage_rule'] and stored['source_passages']

    across = cl.PASSAGE_GAP.join(['Electrodes were lowered in half-millimetre steps across '
                                  'sessions.', 'Replay of the same place-cell sequences'])
    assert cl.PASSAGE_GAP in across
    second = cl.batch(ledger, 'cite-1')
    if second:
        stored, why = cl.verdict(ledger, 'cite-1', second[0]['row_id'], 'supports',
                                 across.replace(cl.PASSAGE_GAP, ' '))
        assert stored is None and 'not in the source text' in why


def test_an_archive_that_sent_no_body_is_not_a_row_resting_on_full_text(tmp_path):
    """A 200 carrying front matter only is not the paper's text, and says so.

    Europe PMC and PubMed Central both answer for an article whose licence does
    not allow redistribution: the answer is the title, the authors and
    sometimes the abstract, with no ``<body>`` at all. Reading that as full text
    would put "rests on full text" on a row whose text nobody ever got.
    """
    front = ('<article><front><article-meta><title-group><article-title>' + TITLE
             + '</article-title></title-group></article-meta></front></article>')
    ledger, net = full_text_ledger(tmp_path, front, abstract='Replay was seen during quiet rest.')
    reference = {one['row_id']: one for one in ledger.rows()}['ref:r1']
    assert reference['resolution']['full_text'] is None
    assert reference['resolution']['full_text_url'] is None
    row = cl.batch(ledger, 'cite-1')[0]
    assert row['source_kind'] == 'abstract'
    assert 'FULL TEXT' not in row['source_text']
    # Europe PMC having no usable copy is not the end of it: PubMed Central
    # holds the same archive and is asked next.
    assert any('efetch' in url for url in net.urls)


def test_pubmed_central_answers_for_an_article_europe_pmc_did_not_serve(tmp_path):
    """Two mirrors of one open-access archive, and either may be the reachable one."""
    ledger = cl.Ledger(tmp_path / 'review')
    cl.build(ledger, paper(tmp_path), listed())
    net = Net([('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2019')),
               ('DOI%3A', europepmc([OPEN_ACCESS_HIT])),
               ('PMC12345/fullTextXML', 503),
               ('efetch', jats(RESULT, filler=4))])
    cl.resolve(ledger, cl.Lookups(tmp_path / 'review' / 'citations' / 'lookups', opener=net))
    reference = {one['row_id']: one for one in ledger.rows()}['ref:r1']
    assert 'eutils.ncbi.nlm.nih.gov' in reference['resolution']['full_text_url']
    assert 'Replay of the same place-cell sequences' in reference['resolution']['full_text']
    assert cl.counts(ledger)['with_full_text'] == 1


def test_a_preprints_abstract_comes_from_arxiv_when_no_index_holds_one(tmp_path):
    """The source text of last resort, and the corroboration every hit faces.

    Crossref holds the registration of a preprint and no abstract for it, and
    Europe PMC does not hold it at all — which is most of the physics,
    mathematics and computer-science literature a paper cites. arXiv has the
    abstract, and answers a title query with its nearest neighbours like any
    other index, so the title still has to match and the first author still has
    to agree before the text is read as this reference's.
    """
    entry = ('<feed><title>ArXiv Query: ti:"a title that is not the one"</title><entry>'
             '<id>http://arxiv.org/abs/1901.00001v1</id><title>' + TITLE + '</title>'
             '<summary>Replay was decoded during quiet rest in all animals.</summary>'
             '<published>2019-01-02T00:00:00Z</published>'
             '<author><name>Mei Lin</name></author></entry></feed>')
    ledger = cl.Ledger(tmp_path / 'review')
    cl.build(ledger, paper(tmp_path), listed())
    net = Net([('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2019')),
               ('DOI%3A', europepmc([])), ('export.arxiv.org', entry)])
    cl.resolve(ledger, cl.Lookups(tmp_path / 'review' / 'citations' / 'lookups', opener=net))
    resolution = {one['row_id']: one for one in ledger.rows()}['ref:r1']['resolution']
    assert resolution['abstract'] == 'Replay was decoded during quiet rest in all animals.'
    assert 'export.arxiv.org' in resolution['abstract_url']
    # The feed's own <title> is the query echoed back, and reading it as a hit
    # matched every search against itself.
    assert 'not the one' not in str(resolution['abstract'])

    other = ('<feed><entry><id>http://arxiv.org/abs/1901.00002v1</id>'
             '<title>An unrelated study of mast cells in culture</title>'
             '<summary>Mast cells were counted.</summary>'
             '<published>2013-01-02T00:00:00Z</published>'
             '<author><name>Kenji Okada</name></author></entry></feed>')
    second = cl.Ledger(tmp_path / 'other')
    cl.build(second, paper(tmp_path), listed())
    net = Net([('/works/10.1234', crossref_work('10.1234/replay', TITLE, '2019')),
               ('DOI%3A', europepmc([])), ('export.arxiv.org', other)])
    cl.resolve(second, cl.Lookups(tmp_path / 'other' / 'citations' / 'lookups', opener=net))
    assert {one['row_id']: one for one in second.rows()}['ref:r1'][
        'resolution']['abstract'] is None


def test_an_arxiv_doi_is_asked_about_by_its_own_identifier(tmp_path):
    """arXiv's API has no DOI field, so only the DOI it registered itself can be one."""
    assert 'id_list=2301.01234' in cl.arxiv_id_url('10.48550/arXiv.2301.01234')
    assert cl.arxiv_id_url('10.1234/replay') is None
    with pytest.raises(ValueError):
        cl.arxiv_title_url('short')
    with pytest.raises(ValueError):
        cl.pmc_full_text_url('../etc/passwd')
    assert 'PMC12345' in cl.pmc_full_text_url('pmc12345')


def test_one_reference_cannot_spend_the_run_on_looking_for_its_own_abstract(tmp_path):
    """The source allowance is per reference, so a hopeless row costs a fixed amount.

    The run-wide budget cannot tell forty references asking once from one
    reference asking forty times, and the second is what a reference with no
    abstract anywhere would do if nothing stopped it.
    """
    ledger, net = full_text_ledger(tmp_path, 503, abstract=None)
    resolution = {one['row_id']: one for one in ledger.rows()}['ref:r1']['resolution']
    source_requests = [one for one in resolution['requests']
                       if 'fullTextXML' in one['url'] or 'efetch' in one['url']
                       or 'arxiv' in one['url'] or 'DOI%3A' in one['url']]
    assert len(source_requests) <= cl.SOURCE_FETCHES
    assert sum(1 for one in source_requests if one['status'] == 'source_budget') <= 1


def test_the_counts_say_how_much_of_the_list_has_text_behind_it(tmp_path):
    """Two numbers a reader needs to tell an unchecked list from a checked one."""
    ledger, _ = full_text_ledger(tmp_path, jats(RESULT),
                                 abstract='Replay was seen during quiet rest.')
    totals = cl.counts(ledger)
    assert (totals['with_abstract'], totals['with_full_text']) == (1, 1)
    # One reference with text behind it, counted once, and the two kinds
    # counted apart: a table reporting one number for both reads as if every
    # reference had been read rather than skimmed.
    assert totals['with_source_text'] == 1
    row = cl.batch(ledger, 'cite-1')[0]
    assert row['source_kind'] == 'abstract and full text'
    assert row['source_text'].startswith('ABSTRACT')
