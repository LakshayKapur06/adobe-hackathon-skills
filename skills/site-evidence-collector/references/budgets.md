# Budgets — staying under five minutes without lying about coverage

The handout requires a typical audit to finish in under five minutes. A budget
that is merely hoped for is not a budget, so every stage has an explicit
allowance and an overrun behaviour. Once first-pass evidence exists, exhausted
stages can narrow coverage and record it in the report. The figures are the `BUDGETS` table
in `scripts/collect.py` and the diagnosis reserve in the orchestrator's `run.py`.

| Stage | Budget | On overrun |
|---|---|---|
| robots.txt and sitemaps | 15s | Continue without the remaining sitemaps. Discovery falls back to navigation and links, and `crawl.sampling.strategy` records which sources were used. |
| Agent-facing files | 5s total, three paths | Paths not answered in time are recorded with `status: null`; the audit continues. |
| First-party crawl | 90s | Stop. `crawl.fetched` is reported against `crawl.discovered`, so every denominator stays honest. |
| Rendering | 60s, at most 3 pages at once | Remaining pages stay fetch-only and a `render` degradation names how many; raw-versus-rendered rules count only rendered pages. |
| User-agent probe | 15s, two URLs | Fewer identities are probed; an absent entry means unprobed, never "served nothing". |
| Off-site probe | 90s | Partial results, `external.truncated = true`, and the frontier size still reported. |
| Diagnosis and synthesis | 25s | Six diagnostics over one local file, then assembly: no network. A diagnostic that fails or times out costs only its own rules, reported as `not_assessed`. |
| **Pipeline** | **300s** for collection and diagnostic subprocesses | If the first collector process times out, the orchestrator can recover its latest valid checkpoint and label the report partial. A timeout before a valid checkpoint fails the run. The orchestrator keeps completed first-pass evidence if corroboration times out and marks diagnostics that exhaust their remaining time as `not_assessed`. Final report assembly runs after the diagnostics. |

The stage budgets sum to 300s. The orchestrator gives each subprocess only the
applicable remaining time. Process startup, cleanup and final report assembly
can add time.

The collector saves its first checkpoint after resolving the entry page or
recording why it could not do so. It refreshes that checkpoint periodically
during the crawl and once the raw sample is complete. The checkpoint records
observations available at that point and is replaced by the final bundle on a
successful collection run. Run metadata records partial recovery explicitly.

## Why the numbers are these numbers

**15s for robots.txt and sitemaps.** Small documents on the critical path of
everything else. A site that cannot serve them in fifteen seconds is telling us
something, and waiting longer buys nothing.

**5s for the agent-facing files.** Three small fixed-path requests whose only job
is to establish whether each file exists. Nothing downstream depends on them, and
no major assistant is documented to read them, so they get a hard ceiling.

**90s for the crawl.** The only stage whose cost scales with site size, so it
gets the largest single share. Requests to one host are sequential and spaced by
its `Crawl-delay`, which is what makes the audit polite and what makes this the
binding constraint on a slow site.

**60s and 3 concurrent renders.** Rendering costs an order of magnitude more per
page than fetching, and its job is a raw-versus-rendered comparison across a
sample, not a census. One page of every page type is rendered first, so the
budget buys a baseline for every template before it buys depth in any. Each page
gets a capped attempt (an 8s navigation cap under an 11s kill) and, only if that
returns under 500 characters of text, a second attempt with a 5s quiet period
under a 9s kill, for pages that assemble their content after the load event. The
reasons, measured, are D13 in `docs/DECISIONS.md`. Three concurrent renders is a
memory bound on an ordinary machine, and the renderer shares the CPU with
everything else: run one audit at a time.

**15s for the user-agent probe.** The one stage that deliberately varies the
request identity. Two URLs under seven identities (a browser user-agent and
six named crawlers) is fourteen requests, inside the schema's hard bound of
sixteen entries, and repeating it across more pages would be probing rather than
measuring.

**90s for the off-site probe.** A handful of keyless providers, queried in order
within one budget. A slow third party may cost its own hits; it cannot consume
the audit.

**25s for diagnosis.** Every diagnostic reads one local JSON file and applies
bounded arithmetic, and assembly renders two files. It does not approach the
figure.

## Sampling under the budget

Sampling is stratified by page type, not breadth-first, because a breadth-first
crawl of a 50,000-page catalogue spends the whole budget inside one template and
then reports a site-wide conclusion from it. Strata are derived from URL patterns
before fetching, because sampling has to choose what to fetch before any content
exists; each page's own `page_type` is decided from its content afterwards, and
the two can differ. Every finding counts from the pages actually fetched and
states its denominator: "12 of 12 sampled product pages" is a claim a reader can
check, and "product pages lack the fact" is not.
