"""The reference lookups side by side: what may overlap, and what may not.

The transport here answers from a table after a delay, and keeps count of what
was in flight at the same time. Nothing opens a socket, and no test waits out a
real pause.
"""

from __future__ import annotations

import collections
import datetime
import email.utils
import io
import json
import threading
import time
import urllib.error
import urllib.parse

import pytest

from manuscripts import build_base
from peerreviewagents.engine import citation_ledger as cl
from peerreviewagents.engine import external_evidence as ev
from peerreviewagents.engine import host_gates as hg

CROSSREF = 'https://api.crossref.org/works/10.1234/'
EUROPE_PMC = 'https://www.ebi.ac.uk/europepmc/webservices/rest/search?query='
COUNT = 12


def title(index):
    return f'Observation {index} of replay during quiet rest'


def references(count=COUNT):
    return [{'id': f'r{index}', 'label': str(index), 'title': title(index), 'year': '2019',
             'first_author': 'Lin, M.', 'doi': f'10.1234/{index}.x',
             'raw': f'{index}. Lin M. {title(index)}. Journal of Neuroscience, 2019.'}
            for index in range(1, count + 1)]


class SlowNet:
    """A transport that takes its time and remembers what overlapped.

    ``delay`` is seconds, or a function of the URL. ``answer`` is a function of
    the URL returning a payload, an HTTP status, a ``(status, headers)`` pair,
    or an exception to raise; the default knows every reference above.
    """

    def __init__(self, delay=0.02, answer=None):
        self.delay = delay
        self.answer = answer or self.found
        self.urls = []
        self.flying = collections.Counter()
        self.most = collections.Counter()
        self.together = set()
        self.lock = threading.Lock()

    @staticmethod
    def found(url):
        if url.startswith(CROSSREF):
            index = url.removeprefix(CROSSREF).split('.')[0]
            return {'message': {'DOI': f'10.1234/{index}.x', 'title': [title(index)],
                                'author': [{'given': 'Mei', 'family': 'Lin'}],
                                'issued': {'date-parts': [[2019]]},
                                'container-title': ['Journal of Neuroscience'],
                                'type': 'journal-article'}}
        if 'www.ebi.ac.uk' in url:
            return {'hitCount': 0, 'resultList': {'result': []}}
        return 404

    def __call__(self, request, timeout=None):
        url = request.full_url
        host = urllib.parse.urlsplit(url).hostname
        with self.lock:
            self.urls.append(url)
            self.flying[host] += 1
            self.most[host] = max(self.most[host], self.flying[host])
            self.together |= {frozenset((host, other)) for other, many in self.flying.items()
                              if many and other != host}
        try:
            time.sleep(self.delay(url) if callable(self.delay) else self.delay)
            answer = self.answer(url)
        finally:
            with self.lock:
                self.flying[host] -= 1
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            answer = (answer, {})
        if isinstance(answer, tuple):
            raise urllib.error.HTTPError(url, answer[0], 'no', answer[1], None)
        return io.BytesIO(json.dumps(answer).encode('utf-8'))

    def sent(self, host):
        return [url for url in self.urls if urllib.parse.urlsplit(url).hostname == host]


def ledger_of(folder, count=COUNT):
    listed = references(count)
    text = 'Replay has been reported ' + ', '.join(f'[{one["label"]}]' for one in listed) + '.'
    base = build_base(folder / 'manuscript',
                      [{'kind': 'heading', 'text': 'Introduction', 'section': 'Introduction'},
                       {'kind': 'paragraph', 'section': 'Introduction', 'text': text}],
                      references=listed)
    ledger = cl.Ledger(folder / 'review')
    cl.build(ledger, base, listed)
    return ledger


def lookups(folder, net, limit=600):
    return cl.Lookups(folder / 'review' / 'citations' / 'lookups', opener=net, limit=limit)


def at_once(calls):
    """Run every call on a thread of its own, let go together."""
    barrier = threading.Barrier(len(calls))
    answers = [None] * len(calls)

    def run(place, call):
        barrier.wait(10)
        answers[place] = call()

    threads = [threading.Thread(target=run, args=pair) for pair in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not any(thread.is_alive() for thread in threads)
    return answers


# -- the gates --------------------------------------------------------------


def test_no_host_is_asked_more_at_once_than_its_gate_allows_and_hosts_overlap(tmp_path):
    # The second Crossref request and the first Europe PMC one each wait for the
    # other to be in flight, so a stage that asked one host at a time would
    # break the barrier rather than pass on a fast machine.
    meeting, asked, counting = threading.Barrier(2), collections.Counter(), threading.Lock()

    def meet(url):
        host = urllib.parse.urlsplit(url).hostname
        with counting:
            asked[host] += 1
            turn = asked[host]
        if (host, turn) in (('api.crossref.org', 2), ('www.ebi.ac.uk', 1)):
            meeting.wait(20)
        return 0.01

    net = SlowNet(delay=meet)
    answer = cl.resolve(ledger_of(tmp_path), lookups(tmp_path, net))
    assert not meeting.broken
    assert answer['remaining'] == 0 and answer['counts']['resolved'] == COUNT
    assert net.most['api.crossref.org'] == 1
    for host, most in net.most.items():
        assert most <= hg.RULES.get(host, hg.DEFAULT).concurrency, host
    assert frozenset(('api.crossref.org', 'www.ebi.ac.uk')) in net.together


def test_the_gate_holds_when_far_more_threads_ask_than_it_has_places():
    """One set of gates for the process, whichever client is asking."""
    net = SlowNet(answer=lambda url: {})
    at_once([lambda url=url: ev.retrieve(url, opener=net)
             for index in range(10)
             for url in (CROSSREF + str(index), EUROPE_PMC + str(index))])
    assert len(net.urls) == 20
    assert net.most['api.crossref.org'] == 1
    assert net.most['www.ebi.ac.uk'] == hg.RULES['www.ebi.ac.uk'].concurrency


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        assert seconds > 0
        self.now += seconds


def test_requests_to_one_host_start_a_gap_apart_and_searches_have_their_own():
    clock = Clock()
    gates = hg.Gates(clock=clock, sleep=clock.sleep)

    def starts(url, times=3):
        out = []
        for _ in range(times):
            with gates.slot(url):
                out.append(clock.now)
        return [round(later - earlier, 3) for earlier, later in zip(out, out[1:])]

    assert starts(CROSSREF + '1') == [hg.CROSSREF_RECORD.gap] * 2
    assert starts('https://api.crossref.org/works?query=replay') == [hg.CROSSREF_SEARCH.gap] * 2
    assert starts(EUROPE_PMC + 'replay') == [hg.RULES['www.ebi.ac.uk'].gap] * 2
    # A different host does not wait for this one, and an injected opener,
    # which reaches no host, does not wait at all.
    before = clock.now
    with gates.slot('https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi'):
        assert clock.now == before
    with gates.slot(EUROPE_PMC + 'replay', spaced=False):
        assert clock.now == before


def test_a_request_that_fails_gives_its_place_back():
    gates = hg.Gates()
    for _ in range(3):
        with pytest.raises(RuntimeError), gates.slot(CROSSREF + '1', spaced=False):
            raise RuntimeError('the request failed')
    with gates.slot(CROSSREF + '1', spaced=False):
        pass


# -- a reviewer's lookup goes first -----------------------------------------


def until(true, seconds=10):
    end = time.monotonic() + seconds
    while not true():
        assert time.monotonic() < end, 'it never happened'
        time.sleep(0.005)


def test_a_reviewer_s_lookup_is_the_next_one_sent(tmp_path):
    """The reference lane holds Crossref's one place, with a queue behind it."""
    release = threading.Event()
    net = SlowNet(delay=lambda url: 0 if release.wait(20) else 0,
                  answer=lambda url: {'message': {}} if url.endswith('/asked') else
                  SlowNet.found(url))
    ledger, client = ledger_of(tmp_path), lookups(tmp_path, net)
    lane = threading.Thread(target=cl.resolve, args=(ledger, client),
                            kwargs={'sleep': lambda seconds: None})
    reviewer = ev.SourceClient(tmp_path / 'state', tmp_path / 'cache', opener=net)
    answers = []
    asking = threading.Thread(target=lambda: answers.append(reviewer.fetch(CROSSREF + 'asked')))
    lane.start()
    try:
        until(lambda: net.urls)
        time.sleep(0.2)  # the other workers reach the gate
        asking.start()
        until(lambda: hg.GATES._hosts['api.crossref.org'].ahead == 1)
        assert len(net.urls) == 1, 'nothing gets past the request in flight'
    finally:
        release.set()
        lane.join(30)
    asking.join(30)
    sent = net.sent('api.crossref.org')
    assert sent[1] == CROSSREF + 'asked'
    assert len(sent) > cl.RESOLVE_WORKERS and net.most['api.crossref.org'] == 1
    assert answers[0]['status'] == 'ok'


def test_the_limits_hold_for_both_kinds_together():
    net = SlowNet(answer=lambda url: {})
    at_once([lambda index=index, base=base: ev.retrieve(base + str(index), opener=net,
                                                        background=index % 2 == 0)
             for index in range(12) for base in (CROSSREF, EUROPE_PMC)])
    assert len(net.urls) == 24
    assert net.most['api.crossref.org'] == 1
    assert net.most['www.ebi.ac.uk'] == hg.RULES['www.ebi.ac.uk'].concurrency


def test_a_search_waiting_out_its_gap_lets_only_the_reviewer_in_next():
    """The clock moves only when the holder of the one place sleeps out the gap."""
    clock, starts = Clock(), []
    asleep, wake = threading.Event(), threading.Event()

    def sleep(seconds):
        asleep.set()
        assert wake.wait(20)
        clock.sleep(seconds)

    gates = hg.Gates(clock=clock, sleep=sleep)

    def search(name, background):
        with gates.slot('https://api.crossref.org/works?query=' + name, background=background):
            starts.append((name, clock.now))

    search('first', True)
    threads = [threading.Thread(target=search, args=('lane', True)) for _ in range(6)]
    for thread in threads:
        thread.start()
    assert asleep.wait(10)
    threads.append(threading.Thread(target=search, args=('reviewer', False)))
    threads[-1].start()
    until(lambda: gates._hosts['api.crossref.org'].ahead == 1)
    wake.set()
    for thread in threads:
        thread.join(30)
    assert [name for name, _ in starts] == ['first', 'lane', 'reviewer'] + ['lane'] * 5
    times = [at for _, at in starts]
    assert [round(later - earlier, 3) for earlier, later in zip(times, times[1:])] == [
        hg.CROSSREF_SEARCH.gap] * 7


def test_a_reviewer_s_lookup_that_fails_gives_its_place_back():
    def fail(request, timeout=None):
        raise OSError('dropped')

    assert ev.retrieve(CROSSREF + '1', opener=fail)['status'] == 'unavailable'
    gates = hg.Gates()
    with pytest.raises(RuntimeError), gates.slot(CROSSREF + '1', spaced=False):
        raise RuntimeError('the request failed')
    assert gates._hosts['api.crossref.org'] == hg._Host(free=1, ahead=0)
    net = SlowNet(answer=lambda url: {})
    # In a thread, so that a place never given back fails rather than hangs.
    assert at_once([lambda: ev.retrieve(CROSSREF + '2', opener=net,
                                        background=True)])[0]['status'] == 'ok'


# -- the allowance and the receipts -----------------------------------------


def test_the_allowance_is_never_passed_however_many_threads_ask(tmp_path):
    net = SlowNet(answer=lambda url: {})
    # Two clients on one folder, because the allowance belongs to the run.
    clients = [lookups(tmp_path, net, limit=7), lookups(tmp_path, net, limit=7)]
    answers = at_once([lambda client=client, url=url: client.fetch(url)
                       for index in range(6)
                       for client, url in ((clients[0], CROSSREF + str(index)),
                                           (clients[1], EUROPE_PMC + str(index)),
                                           (clients[1], CROSSREF + 'b' + str(index)))])
    assert len(net.urls) == 7
    made = clients[0].receipts()['requests']
    assert [one['status'] for one in made] == ['ok'] * 7
    assert sorted(one['source_url'] for one in made) == sorted(net.urls)
    said = collections.Counter(answer['status'] for answer in answers)
    assert said == {'ok': 7, 'budget_exhausted': 11}


def test_one_url_asked_for_by_many_at_once_is_sent_once(tmp_path):
    net = SlowNet(delay=0.2, answer=lambda url: {'an': ['answer']})
    client = lookups(tmp_path, net)
    answers = at_once([lambda: client.fetch(EUROPE_PMC + 'replay')] * 8)
    assert len(net.urls) == 1 == client.count()
    assert all(answer['data'] == {'an': ['answer']} for answer in answers)
    # Each asker has a copy of its own to do what it likes with.
    answers[0]['data']['an'].append('edit')
    assert all(answer['data'] == {'an': ['answer']} for answer in answers[1:])


def test_a_row_the_allowance_did_not_reach_says_so(tmp_path):
    slept = []
    answer = cl.resolve(ledger_of(tmp_path), lookups(tmp_path, SlowNet(delay=0), limit=5),
                        sleep=slept.append)
    assert answer['lookups_total'] == 5
    assert slept == [], 'waiting does not refill an allowance'
    assert answer['remaining'] == 0 and answer['counts']['could_not_check'] > 0


# -- the retries ------------------------------------------------------------


def limited(headers):
    """Every host rate-limiting, with the headers given."""
    return SlowNet(delay=0, answer=lambda url: (429, headers))


def test_a_rate_limited_row_is_retried_and_then_reported_as_not_checked(tmp_path):
    slept = []
    ledger = ledger_of(tmp_path, 3)
    answer = cl.resolve(ledger, lookups(tmp_path, limited({})), sleep=slept.append)
    assert sum(slept) == answer['waited'] == 2 * cl.RETRY_PAUSE_SECONDS
    assert answer['remaining'] == 0 and answer['hosts_reached'] is True
    for row in ledger.rows('reference'):
        resolution = row['resolution']
        assert resolution['exists'] == 'could not check'
        assert resolution['attempts'] == cl.RESOLVE_ATTEMPTS
        assert {one['status'] for one in resolution['requests']} == {'rate_limited'}
    assert any('could not be checked' in line for line in cl.problems(answer['counts']))


def test_only_the_rows_that_got_no_answer_are_asked_for_again(tmp_path):
    state = {'limited': True}

    def answer(url):
        # Reference 2 is refused everywhere until the pause has passed.
        if state['limited'] and ('/2.x' in url or '2.x' in urllib.parse.unquote(url)
                                 or 'Observation 2 ' in urllib.parse.unquote_plus(url)):
            return 429
        return SlowNet.found(url)

    net = SlowNet(delay=0, answer=answer)
    ledger = ledger_of(tmp_path, 3)
    outcome = cl.resolve(ledger, lookups(tmp_path, net),
                         sleep=lambda seconds: state.update(limited=False))
    assert outcome['waited'] == cl.RETRY_PAUSE_SECONDS
    rows = {row['row_id']: row['resolution'] for row in ledger.rows('reference')}
    assert {name: one['exists'] for name, one in rows.items()} == {
        'ref:r1': 'yes', 'ref:r2': 'yes', 'ref:r3': 'yes'}
    assert {name: one['attempts'] for name, one in rows.items()} == {
        'ref:r1': 1, 'ref:r2': 2, 'ref:r3': 1}
    assert net.urls.count(CROSSREF + '1.x') == 1


@pytest.mark.parametrize(('said', 'waited'), [('7', 14), ('600', 60)])
def test_a_host_s_own_retry_after_is_honoured_up_to_a_cap(tmp_path, said, waited):
    slept = []
    answer = cl.resolve(ledger_of(tmp_path, 2), lookups(tmp_path, limited({'Retry-After': said})),
                        sleep=slept.append)
    assert sum(slept) == answer['waited'] == waited
    assert waited <= 60, 'the ceiling on what the retries may add'


def test_retry_after_is_read_as_seconds_or_as_a_date():
    assert ev.retry_after({'Retry-After': '12'}) == 12
    assert ev.retry_after({}) is None and ev.retry_after(None) is None
    assert ev.retry_after({'Retry-After': 'soon'}) is None
    now = datetime.datetime.now(datetime.timezone.utc)

    def date(seconds):
        return email.utils.format_datetime(now + datetime.timedelta(seconds=seconds), usegmt=True)

    assert 50 <= ev.retry_after({'Retry-After': date(60)}) <= 60
    assert ev.retry_after({'Retry-After': date(-60)}) == 0


def test_no_network_at_all_returns_at_once(tmp_path):
    slept = []
    net = SlowNet(delay=0, answer=lambda url: OSError('no route to host'))
    answer = cl.resolve(ledger_of(tmp_path), lookups(tmp_path, net), sleep=slept.append)
    assert slept == [] and answer['waited'] == 0
    assert answer['hosts_reached'] is False
    assert answer['remaining'] == COUNT
    assert answer['unchecked_reason'] == cl.NO_NETWORK_REASON
    assert answer['counts']['could_not_check'] == COUNT


def test_a_host_that_answers_nothing_is_dropped_for_the_pass(tmp_path):
    """Crossref takes one request at a time, so a silent one holds up every row.

    Rows already standing at its gate give up as well, or eight workers would
    each wait out a timeout. The next one in line may go out while the last of
    :data:`cl.HOST_DOWN_AFTER` is being counted, and no more than that one.
    """
    def answer(url):
        return OSError('timed out') if 'crossref' in url else SlowNet.found(url)

    net = SlowNet(answer=answer)
    outcome = cl.resolve(ledger_of(tmp_path), lookups(tmp_path, net), sleep=lambda seconds: None)
    sent = len(net.sent('api.crossref.org'))
    assert sent <= (cl.HOST_DOWN_AFTER + 1) * cl.RESOLVE_ATTEMPTS
    assert outcome['hosts_reached'] is True
    assert outcome['counts']['could_not_check'] == COUNT
    assert outcome['counts']['not_found'] == 0


# -- the table --------------------------------------------------------------


def without_times(value):
    if isinstance(value, dict):
        return {key: without_times(one) for key, one in value.items()
                if key not in ('filled_at', 'checked_at', 'retrieved_at')}
    if isinstance(value, list):
        return [without_times(one) for one in value]
    return value


def test_the_table_is_the_same_whatever_order_the_answers_arrive_in(tmp_path):
    def number(url):
        digits = ''.join(letter for letter in url.split('1234')[-1] if letter.isdigit())
        return int(digits or 0) % (COUNT + 1)

    tables, orders = [], []
    for name, delay in (('early', lambda url: 0.004 * number(url)),
                        ('late', lambda url: 0.004 * (COUNT - number(url)))):
        net = SlowNet(delay=delay)
        ledger = ledger_of(tmp_path / name)
        written = []
        append = ledger.append
        ledger.append = lambda row, keep=written, put=append: (keep.append(row['row_id']),
                                                               put(row))[1]
        cl.resolve(ledger, lookups(tmp_path / name, net))
        orders.append(written)
        tables.append(without_times(ledger.rows('reference')))
    assert orders[0] != orders[1], 'the answers did arrive in two different orders'
    assert tables[0] == tables[1]
    assert [row['row_id'] for row in tables[0]] == [f'ref:r{n}' for n in range(1, COUNT + 1)]
