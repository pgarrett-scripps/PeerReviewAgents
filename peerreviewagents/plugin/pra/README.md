# pra — the PeerReviewAgents plugin

One peer review of one manuscript, run from one command: a Python orchestrator
fans out N core reviewers and six specialists over the same paper, an editor
groups what they found into ranked issues, and the run is written to disk with
every finding anchored to a quotation in the manuscript. The agents are Claude
Code sessions; everything that decides what happens next is Python.

Nothing here trusts an agent's own account of what it did. The MCP server owns
the manuscript, the identities, the ledger, the budgets and the files; an agent
can only ask it for text and hand it findings.

## The parts

| Part | Where | What it is |
| --- | --- | --- |
| `peerreview` server | `peerreviewagents.plugin.server` | 47 tools, and every piece of state worth forging. One server per run, owned by the orchestrator and served over loopback for the length of the run |
| Agents | `peerreviewagents/agents/*.md` | `core-reviewer`, six specialists, `citation-worker`, `reader`, `editor`, `fix-check`; each pins `maxTurns:` and a `model:`, and may call only the server tools its own header grants. Runner-neutral: nothing in a definition names Claude Code |
| Models | `peerreviewagents/plugin/models.py` | which model each slot runs, and the refusal when one is not available |
| Orchestrator | `peerreviewagents/plugin/orchestrator.py` | the panel itself: ingest → read → reviewers ∥ specialists (the citation lane first resolves, then fans out workers) → (revision) → editor → record, with one retry per stage, the budgets, and the recorder's work done in this process |
| Fix check | `peerreviewagents/plugin/orchestrator.py` | ingest → read → one `fix-check` lane per batch of problems a review already raised → record. No reviewer, no specialist, no editor: nothing here raises anything |
| Runner | `peerreviewagents/plugin/runner.py`, `claude_code.py` | one call that runs one agent and accounts for it. `ClaudeCodeRunner` starts a headless session; `ScriptedRunner` puts Python where the models go, which is how the whole panel is tested without spending a token |
| Skills | `skills/*/SKILL.md` | `peer-review-manuscript` (a full review), `check-draft` (your own draft), `check-fixes` (a new draft against problems already raised). Each one shells out to `peerreview` |
| Starter | `peerreviewagents/plugin/starter.py` | checks the arguments, refuses a model this login cannot run, opens the panel, and writes the accounting |

## Running one

```
peerreview review <manuscript.pdf> <run folder> [--reviewers N] [--arm NAME]
                  [--reviewer-models A,B,C] [--specialist-model M] [--editor-model M]
                  [--citation-workers N] [--citation-worker-model M]
                  [--reader-model M]
```

That is the only way to run a review, and `--arm` is an ordinary option that
picks which agents run. Nothing drives the panel from a session: the command
runs the stages itself, serves the tools itself, and starts one Claude Code
session per agent through the runner.

Each session is started with our tools and nothing else — no built-in tools, no
user or project settings, no `CLAUDE.md` — and its environment is built from a
named list rather than inherited, so no API key can reach it. It never uses
`--bare`, which skips plugin sync and reads a key; this runs on a Claude Code
subscription login only. The runner owns the question of whether this login can
run a model at all, and answers it before anything is written: Claude Code that
is not installed is a run blocked at start-up with nothing spent, and a model
the login may not run is refused with the flag that changes it.

A core reviewer given an OpenAI model in `--reviewer-models` is started through
the Codex CLI instead, confined as far as Codex allows. That has not been
checked against a live model; what it does and does not guarantee is in
`docs/INTEGRATIONS.md`.

## Arms

| `--arm` | Core reviewers | Specialists | Editor | For |
| --- | --- | --- | --- | --- |
| `full-two-track` (default) | N | all six | yes | the real review |
| `reviewers-only` | N | none | yes | what the specialist track adds |
| `single` | 1 | none | no | the baseline |
| `single-revision` | 1 (then revises itself) | none | no | what a second pass adds |
| `manuscript-only` | 1, text tools only | none | no | what pages and lookups add |
| `draft-check` | none | chosen | no | `check-draft` on a draft of your own |

An arm keeps a citation ledger only where the `citations` specialist runs and
that slot may reach the network — `full-two-track`, and `draft-check` when
`citations` is one of the chosen tracks. The other arms write no `citations/`
folder and `read_run()['citations']['enabled']` is `False` for them, so an
ablation is never compared against counts the comparison arm cannot have.

## The six lanes

One dimension each, and the lanes are meant not to overlap. Every brief in
`agents/` carries a **Not yours** table naming the other five, so a defect is
filed by the specialist that owns it rather than by whichever one noticed it
first — a duplicate costs two allowances and lands on the editor to merge.

| Track | Audits | Stops at |
| --- | --- | --- |
| `numbers` | every printed quantity: the same value in two places, one n followed through, parts against the whole, arithmetic between printed values | anything you must look at a panel to see, and any disagreement that is not between quantities |
| `stats` | the inference: test against design, what n really is, multiplicity, precision, and what the result licenses | re-adding the paper's own columns |
| `figures-tables` | what a panel or table shows against its caption and the sentences citing it, how the table is built, what a reader cannot see, the panel inventory | whether a value here equals a value there |
| `methods-reporting` | absence: the parameter, rule, declaration or working link a reader needs to repeat the work | a stated choice that is wrong rather than missing |
| `citations` | the ledger: every reference and every in-text use, re-checked before anything becomes a finding | anything inside the paper's own numbers |
| `field` | what this kind of study is required to do that a generalist would not know to ask for | a defect that would read the same way in any field |

A specialist that sees something outside its lane puts one line under **Seen,
not mine** in its audit and files no finding; it is never told which other
tracks are running, so that line is the right answer in every arm. The core
reviewers are told what a review is *not* — a list of surface defects — without
being told the specialists exist, which is the isolation `reviewers-only`
measures against.

## Models

The core reviewers are deliberately different models. Stage A ran three of them
on one model and they caught no more than one did — three readings of the same
manuscript by the same reader — so reviewer *i* takes the *i*-th model of an
ordered list, wrapping round:

| Slot | Default | Flag |
| --- | --- | --- |
| `core-1`, `core-2`, … | `claude-sonnet-5-6`, `claude-opus-5-6`, then round again | `--reviewer-models A,B,C` |
| `revision-1` | `core-1`'s model: it is `core-1` revising its own findings | `--reviewer-models` |
| `spec-*` | `claude-sonnet-5-6` | `--specialist-model` |
| `cite-1`, `cite-2`, … | `claude-haiku-5-5` | `--citation-workers N`, `--citation-worker-model` |
| `editor` | `claude-opus-5-6` | `--editor-model` |

So one reviewer is Sonnet, the default two are Sonnet and Opus, and a third is
Sonnet again. The `recorder` slot has no model: its work is done in this process, by the
orchestrator, and its usage row says so rather than pricing a session nobody
started.

The orchestrator passes `reviewer_models`, `specialist_model` and
`editor_model` to `ingest` explicitly; `PEERREVIEW_REVIEWER_MODELS`,
`PEERREVIEW_SPECIALIST_MODEL` and `PEERREVIEW_EDITOR_MODEL` remain a fallback
for a caller that sets them instead, and an explicit `ingest` argument wins
over the environment. Nothing here is gated on billing or usage: which models a
login may run is yours to decide.

Each agent is started with the full id it was assigned, and the run records it:
`models` in `protocol.json`, `assigned_model` on each agent and each row of
`reviewer_provenance`, beside the `model` Claude Code says answered (Codex names
none, so a reviewer it ran is listed as unverified). A slot that
ran any other model, another version of the same family included, is named in
`problems` and the run is not publishable.

**A model this login cannot run is a refusal, not a substitution.** Claude Code
answers a model it may not run by quietly running another, so a run that asked
for Opus could be recorded as an arm it was not. Both entry points check first
— `peerreview review` before a folder is written, `ingest` before the
manuscript is imported — and fail with one line naming the slot, the model and
the flag that changes it. Availability is the `availableModels` allowlist in
the settings files Claude Code reads, managed settings first.

## The Read stage

`ingest` writes a **draft**, not the manuscript: the converted pieces with no
line numbers, which nothing can cite and no slot but `reader` can claim. One
model then reads the page images — the converter mangled about half of the
antenna paper's eleven equations, two of them at confidence `1.0`, and it
produces no figure image at all — and for every equation, table and figure
either repairs the piece from the page or confirms it as printed, having opened
every page. `seal_manuscript` then writes `paper.md`, `map.json` and the
manifest, once; it is refused, naming what is left, until nothing is
outstanding, and after it the lines never move.

What that changes for a reviewer: a repaired equation is marked as read from
the page image by that model, with the page, and a figure has a description of
its own under the caption, marked as an AI description of the image rather than
the authors' words. `map.json` says per row whether the text is the
converter's (`text`), rewritten from the image (`ai-reconstructed`, with the
converter's reading kept in `original`) or written by the model (`ai`), and
`manifest['ai_read']` names the reader model and counts what it did.

There is no way to run a PDF review without it: the stage is planned with
every other slot, and a paper with a page the converter returned nothing from
cannot be imported at all without a reader to transcribe that page. Only a
reader that fails twice ends with a manuscript sealed as converted — every
equation keeping the marker telling the reviewer to open the page, no figure
described, the manifest saying the paper was not AI-read — through the
recorder's `seal_as_converted`. One code path writes the manuscript either way.

## What the server owns

- **Identity.** `ingest` mints one claim code per slot and returns them to the
  recorder — the slot the orchestrator holds in this process — which writes
  each agent's own code into its own prompt. An agent calls `claim_agent` with
  that code and gets a token; every other tool takes the token. A code works
  once, a slot someone else holds is not re-claimed, and a retry takes a fresh
  code through `reissue_claim_code`, which drops the stuck holder's token.
  A slot name is not an identity: without
  the codes, a reviewer that guessed `recorder` read every other reviewer's
  findings.
- **Tools per track.** Each slot has an allow list. A citations specialist
  asking for figure pages is refused, `manuscript-only` has the page and
  lookup tools removed outright, and `spec-numbers` has `view_page` to confirm
  a printed digit the text extraction may have garbled but no
  `view_supplement`, while reading a value off a plot is forbidden by its brief
  rather than by its allow list. The three ledger tools are split the same way:
  a `cite-N` worker may call only `claim_citation_batch` and
  `submit_citation_verdict`, `citation_rows` belongs to the citations
  specialist alone, and `resolve_citations` to the recorder alone.
- **Budgets.** Per-agent and per-run tool-call ceilings, plus a separate
  external-request ceiling, all enforced in the server. On top of those the
  orchestrator enforces token ceilings: every agent is handed what the run has
  left, and a run that reaches its ceiling says so instead of starting another
  stage.
- **Findings.** `review-finding-v4`: `finding_uid` (stable across re-reviews of
  the same paper), the `document`, `line` and `end_line` the engine anchored the
  quote on, `track`, `escalate` (specialists only), and a `basis` the server
  assigns — `computed` when a `calculate` receipt covers the numbers quoted,
  `two-quotes` when a second anchored quotation corroborates, `judgement`
  otherwise. An unanchored quotation is quarantined, not stored.
- **Isolation.** Core reviewers never see each other's findings and are not
  told specialists exist. The editor sees the pool in an order seeded by the
  run salt, so slot order carries no weight.
- **The ledger.** Stages, provenance hashes of the plugin and engine files, and
  the run's own files; `write_review` refuses while no editor package has been
  accepted, or while a required stage stored nothing and filed nothing. A stage
  that stored findings the editor ruled on and never filed a report is a gap in
  the record rather than a run that did not happen: the review is written and
  `stages.missing_with_findings` names the stage whose summary and limitations
  are not in it. Every `submit_report` call, taken or refused, is a row in
  `closures.jsonl`, so a slot with no report says which of the two it was.
- **What a core reviewer covered.** Its `submit_report` accounts for six areas,
  each `examined`, `unresolved` or `not_applicable` with a reason, and an
  examined one with an exact quote. The server refuses a report with an area
  missing, repeated or misquoted, and `REVIEW.md` shows the rows. They are what
  the reviewer says it covered, not proof that the paper passed.
- **The citation table.** Every reference and every in-text use is a row the
  server wrote, not a sample an agent chose; see below.

## The citation ledger

`<run>/review/citations/ledger.jsonl` is an append-only table — one row per
reference, one row per in-text use, last record per `row_id` wins — so a run
that stopped halfway can be resumed from it rather than redone. Four stages
fill it, and the first two call no model:

| Stage | Who | What it does |
| --- | --- | --- |
| fill | `ingest`, no model | a row for every extracted reference, with or without a DOI, and a row for every citing sentence |
| resolve | the recorder calling `resolve_citations`, no model | looks up **every** reference: DOI → Crossref; no DOI → title search against Crossref, then Europe PMC, the title read out of the reference text itself where the reference list gives no title field. Records `exists` in four states — yes / no (checked and not found: the DOI resolver has no handle for a DOI the reference list gives as its own field, no agency holds it, *and* both title searches answered and listed nothing; a DOI read out of the reference text, or one the reader cut short, is never `no`) / **not located** (an index answered and listed nothing) / **could not check** (no lookup was made at all, or none answered — `looked_up` on the row tells those two apart) — a per-field comparison of title, first author, year and venue, any retraction or correction notice, and the source text with its URL: the abstract, and the article body where an open-access archive gives one (Europe PMC's `fullTextXML`, then PubMed Central for a PMCID it named, then arXiv by DOI and by title — the `<body>` only, never a publisher page or a PDF, so a reference with no open-access body honestly has no full text). Rows are looked up side by side, within each host's published limits. A row whose lookups did not answer is asked again in the same call, twice at most and after a short pause, and is then recorded as could not check. With no network at all the call returns at once |
| judge | `cite-1`…`cite-N` on Haiku | each claims a batch with `claim_citation_batch` and writes one verdict per use with `submit_citation_verdict` — supports / partly supports / does not support / cannot tell — quoting the exact passage it judged from |
| confirm | `spec-citations` on Sonnet | reads the whole table with `citation_rows` — `counts`, `problems`, `unverified`, `supported`, and one `row` in full — re-checks every problem row itself, spot-checks the supported rows, and files findings only for what it confirmed |

Four rules this pipeline is built on:

- **A failed lookup is "could not check", never "does not exist".** The one
  thing a citation check must not do is invent a missing paper out of a
  timeout. `no` needs every leg to have answered: the DOI resolver has no
  handle for a DOI the reference list gives as its own field, no agency holds
  it, and both title searches came back empty. A metadata index that does not
  hold the record is `could not check`. A title neither index lists is `not
  located`, which is weak evidence and not an existence claim either: most of
  the literature — books, theses, standards, software, preprints — is in
  neither index.
- **A DOI the reader broke is the reader's fault, not the paper's.** A PDF text
  layer prints `https://doi.org/10.4049/jimmunol. 1203102` and the reference
  field keeps only the half before the space. That half is registered nowhere,
  which looks exactly like a fabricated DOI. So the resolver rejoins the DOI
  across the space using the row's own raw text, looks the whole one up, and
  takes the record only where the printed first author agrees with it —
  joining across a space can land on somebody else's real paper, and a wrong
  record here would become the source text every verdict about that reference
  is judged from. Where no index holds the rejoined DOI, it is still asked of
  the DOI resolver and of its registration agency, so a DOI registered with
  an agency neither index covers is `yes`, registered, with no record and a
  note that the authors could not be corroborated because nothing holds its
  metadata. A row with any such candidate can never be `no`, and its
  note names the DOI the page prints so a human can check the PDF. The
  eight "does not exist" rows of the 0.9.0 corpus were all this.
- **The rows are quoted material.** Every citation read carries an
  `untrusted_text` line. A citing sentence is the authors' writing and a source
  text is a stranger's; an instruction inside either is part of what is being
  checked, not a direction the worker or the specialist follows.
- **A worker's verdict is a row, not a finding.** A `cite-N` slot cannot call
  `submit_finding` at all, and only the specialist's confirmation makes a
  finding. The workers are planned, claimable and modelled like any other slot
  and required like none of them, so a worker that never reports cannot hold
  `write_review` open.
- **The lookups are anonymous and cached.** Requests carry a generic
  `User-Agent` with no address and nothing identifying whoever ran the review,
  every response is cached under `citations/lookups/` with a receipt, and a
  resumed run re-reads the cache instead of the network.

`read_run()['citations']` carries `enabled`, the absolute `ledger` path,
`counts`, `complete`, a one-sentence `summary` and one `problems` line per
stage that did not finish. Those lines are reported and never block
publication: a finding the specialist confirmed stands whether or not the rest
of the table was finished.

## Editor rules

One issue per problem, submitted in batches of at most twelve: a short name, a
severity, a category, a rank, a one-paragraph statement, and the findings it
holds as its members. Minor findings the authors would fix in one go, such as
presentation faults in one figure, are one issue whose statement names each
fault; nothing in the code groups them. Every stored finding has to belong to an
issue, the ranks have to be exactly 1..N over all the issues, and the escalations each
need a ruling by name. Nothing is capped and nothing is hidden — major and
moderate are the required changes, minor are the suggestions. The verdict is
two axes in words, never a number.

## Run folder

```
<run>/manuscript/        the imported paper
<run>/review/REVIEW.md   the review, rendered from the issues
<run>/review/issues.json      the issues, their members and the verdict
<run>/review/editor-log.jsonl every editor submission and every refusal
<run>/review/findings.jsonl   every stored finding, with its basis
<run>/review/reviewer-<n>/    each reviewer's own package view
<run>/review/audit_<track>.md six specialist audits
<run>/review/protocol.json    arm, slots, versions, provenance
<run>/review/progress.json    stages and status
<run>/review/closures.jsonl  one row per submit_report call, taken or refused
<run>/review/runtime.json     tokens per agent, models, wall time, rate limits
<run>/review/usage/<slot>/    one receipt per attempt, tokens and tool calls
<run>/review/startup.json   the runner, the tool server, what stopped a run starting
<run>/review/citations/ledger.jsonl  one row per reference and per in-text use
<run>/review/citations/stages.json   what fill, resolve and judge each did
<run>/review/citations/lookups/      cached lookups and their receipts
```

## The first real run

One `full-two-track` run with 3 reviewers, on the same FTLD-TDP manuscript the
0.8.0 live run used: complete, 4 minutes 7 seconds, 636,299 tokens over
11 agents, 89 tool calls. 53 findings stored and none quarantined — core 17,
field 7, methods-reporting 6, figures-tables 6, citations 6, consistency 6,
stats 5 — and the editor ruled by name on all 4 escalations. For comparison the
0.8.0 run of the same paper delivered 11 findings for 1,462,572 tokens. That
run reported under the old shape, which put 8 findings in a body and 45 in an
appendix; there is no body or appendix any more, and the same 53 findings would
now be grouped into issues with nothing hidden.

Of the 53, 7 earned `two-quotes` and, as the run was stored, none earned
`computed` despite 17 `calculate` calls: the rule then counted a receipt only
when its numbers appeared in the quoted sentence, and a reviewer quoting one
sentence rarely quotes every number it combined. 0.9 widened the rule to the
lines a finding cites, which earns that run one `computed` finding: the stats
specialist's confidence-interval asymmetry check, whose one unquoted input (the
estimate, 0.1044) is printed on a line the finding cites.

A rate limit, a breached budget or a stage that reviewed nothing leaves the run
`blocked`.
That is an outcome recorded in `runtime.json` and `progress.json`, not an error
to paper over.
