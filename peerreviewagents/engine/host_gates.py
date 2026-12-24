"""How fast, and how many at a time, each public index may be asked.

The reference lookups run side by side, and every index has its own idea of how
hard one address may lean on it. So each host has a gate: a number of requests
that may be in flight at once, and a shortest gap between the starts of two.
Different hosts have different gates, which is what lets them overlap.

There is one set of gates for the process (:data:`GATES`), and it sits under
:func:`~peerreviewagents.engine.external_evidence.retrieve`, the one place every
public lookup goes through. The hosts count by address, not by which part of a
review is asking, so a reviewer's own lookup and the reference lane have to
share a gate or "one Crossref request at a time" is true of neither.
"""

import contextlib
import dataclasses
import threading
import time
import urllib.parse


@dataclasses.dataclass(frozen=True)
class Rule:
    """``concurrency`` requests in flight, their starts ``gap`` seconds apart."""

    concurrency: int
    gap: float


#: Crossref's public pool, which is where a client that sends no email address
#: is served: one request at a time, five a second for a single record and
#: **one** a second for a search. Two requests sent exactly a second apart need
#: not arrive a second apart, so both gaps are a touch over.
#: https://www.crossref.org/documentation/retrieve-metadata/rest-api/access-and-authentication/
CROSSREF = 'api.crossref.org'
CROSSREF_RECORD = Rule(concurrency=1, gap=0.21)
CROSSREF_SEARCH = Rule(concurrency=1, gap=1.05)

RULES = {
    CROSSREF: CROSSREF_RECORD,
    # Ten a second or 500 a minute, per address, and 500 a minute is the tighter
    # of the two. The limit is stated by the service's own forum and not in its
    # documentation, and no limit on concurrency is stated: four is ours.
    # https://groups.google.com/a/ebi.ac.uk/g/epmc-webservices/c/x3PLL09mels
    'www.ebi.ac.uk': Rule(concurrency=4, gap=0.125),
    # Three a second without a key. No concurrency limit is stated: two is ours.
    # https://support.nlm.nih.gov/kbArticle/?pn=KA-05317
    'eutils.ncbi.nlm.nih.gov': Rule(concurrency=2, gap=0.35),
    # One request every three seconds, over a single connection.
    # https://info.arxiv.org/help/api/tou.html
    'export.arxiv.org': Rule(concurrency=1, gap=3.05),
    # 500 in five minutes for a client that does not identify itself. No
    # concurrency limit is stated: two is ours.
    # https://support.datacite.org/docs/rate-limit
    'api.datacite.org': Rule(concurrency=2, gap=0.61),
}
#: Every other host, the DOI handle resolver included. Its documentation states
#: no limit (https://www.doi.org/the-identifier/resources/factsheets/doi-resolution-documentation),
#: so this is a modest number of our own and not a published one.
DEFAULT = Rule(concurrency=2, gap=0.2)


def rule_for(url):
    """The rule one URL is asked under, and the name of the queue it spaces.

    Crossref counts searches apart from records, so the two are spaced apart;
    they still share the one connection, which belongs to the host.
    """
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ''
    if host == CROSSREF and parsed.query:
        return CROSSREF_SEARCH, host + '?'
    return RULES.get(host, DEFAULT), host


@dataclasses.dataclass
class _Host:
    """``free`` places, and how many requests wait ``ahead`` of the background."""

    free: int
    ahead: int = 0


class Gates:
    """The gates themselves: one per host, made the first time it is asked.

    ``clock`` and ``sleep`` are injectable so that a test can prove the spacing
    without living through it.
    """

    def __init__(self, clock=time.monotonic, sleep=time.sleep):
        self.clock, self.sleep = clock, sleep
        self._changed = threading.Condition()
        self._hosts, self._next = {}, {}

    @contextlib.contextmanager
    def slot(self, url, spaced=True, background=False):
        """Hold one of the host's places for the length of one request.

        ``background`` is for the reference lane, which has a whole list to get
        through: it takes a place only while nobody else is waiting for one. A
        reviewer's lookup runs on the server's event loop and stops every agent
        while it waits, so it goes ahead of every reference lookup still in the
        queue. It waits for a request already in flight and for the gap, both
        of which hold for the two kinds together.

        ``spaced=False`` keeps the concurrency and drops the gap. It is for a
        request that never leaves this machine — canned answers, a test's
        transport — where there is no host to be polite to.
        """
        rule, queue = rule_for(url)
        name = urllib.parse.urlsplit(url).hostname or ''
        with self._changed:
            host = self._hosts.setdefault(name, _Host(free=rule.concurrency))
            if background:
                self._changed.wait_for(lambda: host.free and not host.ahead)
            else:
                host.ahead += 1
                try:
                    self._changed.wait_for(lambda: host.free)
                finally:
                    host.ahead -= 1
                    # A background request may have been held back only by this
                    # one, with a place still free.
                    self._changed.notify_all()
            host.free -= 1
        try:
            if spaced:
                with self._changed:
                    at = self.clock()
                    start = max(at, self._next.get(queue, at))
                    self._next[queue] = start + rule.gap
                if start > at:
                    self.sleep(start - at)
            yield
        finally:
            with self._changed:
                host.free += 1
                self._changed.notify_all()


#: The process's gates. One address, one set.
GATES = Gates()
