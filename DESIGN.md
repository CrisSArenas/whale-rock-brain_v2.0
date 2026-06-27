# Whale Rock Brain Portal, Design Document

This is the engineering write-up, for a technical reviewer. It is self-contained: it
describes the whole system, the original build (Version 1), the improved build
(Version 2), and the portal that hosts and gates both, so you do not need to read any
other design document. It covers what the system does, how data flows through it, the
choices I made and the ones I rejected, and how I keep the language model from making
things up. I have tried to be honest about the limits: where the data is thin, where a
source is fragile, and what I would do next with more time.

The product is an alt-data research dashboard for one ticker at a time. It pulls fresh
material from six public sources, has Claude read every item, and writes a short cited
note on what the data says. Version 2 adds three more tabs around that note (reported
fundamentals, quantitative momentum, and a cross-tab read), swaps one fragile source,
and tightens the inputs. The portal, the V3 layer, puts a single email-gated front
door in front of both versions so a reviewer can open one URL, sign in, and compare
them.

---

## Table of contents

1. [Version 1 versus Version 2: what changed](#1-version-1-versus-version-2-what-changed)
2. [Portal architecture: hosting two versions behind one door](#2-portal-architecture-hosting-two-versions-behind-one-door)
3. [Why three processes instead of one](#3-why-three-processes-instead-of-one)
4. [The frontend path-prefix patch](#4-the-frontend-path-prefix-patch)
5. [The access model](#5-the-access-model)
6. [End-to-end data flow, the dashboard pipeline](#6-end-to-end-data-flow-the-dashboard-pipeline)
7. [Source selection](#7-source-selection)
8. [Storage and state](#8-storage-and-state)
9. [The Brain Summary](#9-the-brain-summary)
10. [How I know it is not making things up](#10-how-i-know-it-is-not-making-things-up)
11. [The Connections engine](#11-the-connections-engine)
12. [The Version 2 quantitative tabs](#12-the-version-2-quantitative-tabs)
13. [Concurrency, rate limits, failure modes](#13-concurrency-rate-limits-failure-modes)
14. [Cost and latency](#14-cost-and-latency)
15. [Scaling from nine to two hundred](#15-scaling-from-nine-to-two-hundred)
16. [What I considered and rejected](#16-what-i-considered-and-rejected)
17. [Deployment](#17-deployment)
18. [Risks and limitations](#18-risks-and-limitations)

---

## 1. Version 1 versus Version 2: what changed

Version 1 is the alt-data brain on a single page. You pick a ticker, it ingests six
sources concurrently, summarizes each item, writes a synthesized Brain Summary with
citations, and surfaces cross-source Connections. It has a closed-world chat and a
print-to-PDF report. That core is intact and is still the heart of the product. In
Version 2 it is the "Alternative Data" tab.

Version 2 wraps that brain in a four-tab research terminal and adds the modules that
let a PM check the alt-data read against hard numbers:

* **Fundamentals tab** (`fundamentals.py`): SEC XBRL financials, valuation multiples
  off the live price, and key ratios with trailing multi-year averages.
* **Momentum tab** (`quant.py`, `prices.py`): quantitative momentum factors, returns,
  excess return versus the index, and risk metrics, computed from prices, not
  chart-read.
* **Summary tab** (`summary.py`): a 30-second cross-tab read that treats the alt-data
  as the anchor and judges whether fundamentals and momentum confirm or diverge from
  it. The divergence is the alpha.
* **Attention signals** (`attention.py`, `sources/wikipedia_source.py`,
  `sources/trends_source.py`): Wikipedia pageviews and Google Trends.
* **Chat across all four tabs**, answering only from the saved snapshot.

Two input-quality changes also landed in Version 2. The social source changed from
Reddit to Bluesky, for an operational reason (Section 7). And the news and social
filters were tightened: a headline subject-gate on news, and a relevance pass that
drops off-topic social posts so a stranger's personal post never reaches the feed.

The portal (V3) is not a new analytical system. It is a thin access layer that serves
Version 1 and Version 2 as they were built, behind one login. The originals are
vendored as untouched copies. The portal never edits their application code.

---

## 2. Portal architecture: hosting two versions behind one door

Three processes, one container, one public port.

```
                 Browser (one HTTPS domain)
                          |
          +---------------v----------------+
          |   Gateway (FastAPI, :8000)      |  <- the only public ingress
          |   • GET  /            login     |
          |   • POST /auth/login  allowlist |  signed HttpOnly cookie
          |   • GET  /home        two cards |
          |   • /v1/*  /v2/*  reverse proxy |  (auth-gated)
          +-----+-------------------+-------+
                | httpx forward      | httpx forward
        +-------v------+     +-------v------+
        | V1 dashboard |     | V2 dashboard |   child uvicorn processes,
        |127.0.0.1:8001|     |127.0.0.1:8002|   not publicly reachable
        +--------------+     +--------------+
```

* **`gateway/app.py`** is the whole portal: the login page, the two-card landing page,
  and a reverse proxy. The proxy uses one shared `httpx.AsyncClient` with a 600-second
  timeout, because `/api/refresh` runs the full LLM pipeline and can take 60 to 90
  seconds. It forwards every method the dashboards use (GET, POST, PUT, PATCH, DELETE,
  OPTIONS), strips hop-by-hop headers, and lets `httpx` transparently decode upstream
  gzip.
* **`run_all.py`** is the container entrypoint. It loads `.env`, launches Version 1 on
  8001 and Version 2 on 8002 as separate uvicorn subprocesses (each with its own
  `PYTHONPATH` pointing at its vendored `src/`), waits for both `/health` endpoints to
  go green, then serves the gateway on 8000 in the foreground. It traps `SIGINT` and
  `SIGTERM` and terminates the children cleanly.
* **`apps/v1` and `apps/v2`** are vendored copies of the two builds. Because all three
  processes sit behind one domain, a single session cookie set by the gateway
  authorizes every request, including the proxied API calls the dashboards make.

---

## 3. Why three processes instead of one

The obvious design is to mount both dashboards into the gateway process with
`app.mount("/v1", v1_app)`. It does not work here: Version 1 and Version 2 both define
a top-level package named `whale_rock_brain`. Importing both into one interpreter is a
module-name collision. Whichever is imported second silently shadows the first, and the
two apps' config, storage, and data paths would cross-contaminate.

Running each dashboard as its own OS process gives each one its own `sys.modules`, its
own `PYTHONPATH`, and its own working directory. The collision disappears, the
dashboards run byte-for-byte as written, and the only thing bridging them is HTTP,
which is exactly the boundary a reverse proxy is built to cross. The cost is two extra
uvicorn processes (a few hundred MB of RAM and a couple of seconds of cold start),
which the Azure sizing (1.5 vCPU, 3 GiB) accounts for.

---

## 4. The frontend path-prefix patch

Each dashboard's `frontend/index.html` calls its API with absolute paths:
`fetch("/api/tickers")`, `fetch("/api/refresh/...")`, `fetch("/api/chat")`. Served
behind `/v1/`, an absolute `/api/...` would escape the prefix and hit the gateway
instead of the dashboard.

The fix is two small, mechanical edits to each copied file (never the original):

1. Add `<base href="/v1/">` (or `/v2/`) in `<head>`, so the browser resolves all
   relative URLs against that prefix.
2. Make the API calls relative: `fetch("api/tickers")` instead of
   `fetch("/api/tickers")`. With the base tag, `api/tickers` resolves to
   `/v1/api/tickers`, which the gateway proxies to the V1 child's `/api/tickers`.

Nothing else needs changing. The pages are single self-contained files with no other
absolute same-origin references (the one external asset, chart.js, loads from a CDN
over an absolute `https://` URL and is unaffected). No backend code in either dashboard
changes. The prefix lives entirely in the gateway and the base tag.

---

## 5. The access model

The brief was an email allowlist: type an authorized email, get in. No password, no
verification code. The portal implements exactly that, hardened so it cannot be
trivially bypassed or enumerated.

* **The allowlist is server-side only.** It is read from the `ALLOWED_EMAILS`
  environment variable (comma-separated) into a set at startup, compared
  case-insensitively, and never sent to the browser. The real list lives in `.env`
  locally (gitignored) and in an Azure secret in production, never in the frontend,
  never in committed docs.
* **Failures are generic.** A non-listed email gets "This email is not authorized for
  access" with no hint about who is on the list, so it cannot be enumerated.
* **The session is a signed cookie.** Starlette's `SessionMiddleware` signs the cookie
  with `SESSION_SECRET` (tamper-proof), marks it `HttpOnly` (invisible to JS),
  `SameSite=Lax`, and `Secure` in production (`COOKIE_SECURE=true`, set to `false` only
  for local `http://`). It expires after 8 hours.
* **Everything sensitive is gated.** `/home`, `/v1/*`, and `/v2/*` all check the
  session. An unauthenticated document request redirects to the login page. An
  unauthenticated `/v1/api/...` call gets a `401`, so a stale XHR fails cleanly instead
  of silently receiving the login HTML. Hitting `/v1` directly without a cookie never
  reaches the dashboard.

This is deliberately a low-friction gate, and I state its limit honestly: anyone who
knows an allowed address can enter. The URL and the address list are the secrets. The
one-time-code upgrade (Section 16) slots in without re-architecting.

---

## 6. End-to-end data flow, the dashboard pipeline

Both versions share one entry point: `orchestrator.refresh_ticker(ticker,
time_window)`. It is a pure async function with no shared state between tickers, so it
runs from the Refresh button, a CLI, or a scheduled job without change. A refresh moves
through these stages. Version 1 runs stages 1 to 4 and 6; Version 2 adds the
quantitative builds and stage 5.

1. **Ingest** (`sources/*.py`). Six source modules each expose
   `async fetch(...) -> (items, status)` and run concurrently under `asyncio.gather`.
   Each is wrapped in `_safe_fetch`, which converts any exception into an empty list
   plus an error status, so one source going down never breaks the others. Every source
   except EDGAR honors the requested time window. EDGAR always returns the latest
   filings, because the analyst always wants the current authoritative anchor. Items are
   normalized into one `SourceItem` shape and capped per source so a noisy source cannot
   dominate the token budget.

2. **De-duplicate, then summarize** (`llm.py`). Two layers of dedup. First, a content
   fingerprint removes the same post reshared by different accounts and the same wire
   story echoed by multiple publishers, so each item appears once. Second, the
   orchestrator loads the previous snapshot and reuses the summary, sentiment,
   relevance, and themes for any item whose id it has already seen. Only genuinely new
   items go to the per-item summarizer. This is the biggest steady-state cost lever: a
   warm refresh re-reads almost nothing.

3. **Filter noise.** Items the summarizer tagged `promotional` (pure marketing) or
   `tangential` (off-subject), and that scored relevance 2 or below, are dropped before
   synthesis. For social feeds this also drops a relevance-1 floor, so a personal post
   that merely name-drops the company never surfaces. The relevance gate keeps a press
   release that actually carries a named customer or a dollar figure.

4. **Synthesize** (`brain.py`, `connections.py`). The Brain Summary is one Claude call
   over the surviving items, validated and repaired (Section 10). Connections run a
   TF-IDF candidate pass and then an LLM judge per candidate pair. In Version 2 these
   run concurrently with the fundamentals and momentum builds, which are independent of
   the alt-data items.

5. **Cross-tab Summary** (`summary.py`, Version 2 only). One Claude call over the
   assembled tabs, validated and repaired exactly like the Brain.

6. **Persist** (`storage.py`). The whole thing is written as one JSON snapshot per
   ticker. The dashboard read path does nothing but open that file.

The dashboard never calls a source or the LLM on a page load. Ingestion and synthesis
happen only on a Refresh. Reads are O(open one file).

---

## 7. Source selection

The brief is explicit that three sources done well beats eight done badly. Both
versions run six, each chosen to see something the others cannot, with explicit
rejections for everything else.

**Social: Reddit (Version 1) to Bluesky (Version 2).** Public social chatter from
retail traders, operators, and practitioners. The swap is worth explaining, because it
is the kind of operational call a reviewer should see. Reddit's public `.json`
endpoints now return `403` from datacenter IP ranges, and its OAuth path needs a
registered app credential. On a laptop Reddit sometimes works. On the deployed site it
returns an empty column every time. Bluesky's AT Protocol search needs no auth and runs
from cloud IPs. Two facts I learned by testing the live API and encoded in
`bluesky_source.py`: the host matters (`public.api.bsky.app` blocks search at the edge
with an HTML 403, but `api.bsky.app` serves it unauthenticated), and the `OR` operator
is unreliable (`"JFrog OR Artifactory"` returns fewer hits than either term alone, the
same trap the HN Algolia API has). So the source does not build one OR-query. It issues
one request per distinctive term (`bluesky_terms` in `data/tickers.json`, falling back
to aliases) and merges. To keep the feed company-relevant, those terms favor the
cashtag and a distinctive business phrase (for example `$AMD` and `Advanced Micro
Devices`, not a bare consumer product name), and posts with zero engagement and a short
body are dropped at the source.

**Industry News** (`sources/news_source.py`). Trade and niche coverage through Google
News' free RSS, which aggregates the small publishers the brief calls out. The query is
per-ticker. The change in Version 2 is a subject gate. Google News matches anything that
mentions the company anywhere, which pulls sector roundups and competitor pieces where
the name is one line deep. The gate requires a company name, ticker, or alias to appear
in the headline before an item is stored, and reports how many it dropped in the status
string. The summarizer then tags anything that slips through as `tangential` and the
orchestrator drops it. The result is a news column about the company, not its sector.

**GitHub** (`sources/github_source.py`). Issues and releases for the company's repos,
plus a global search for product mentions in third-party code. The operational signal
that is hardest to fake: release cadence, public bug reports, and the fact that a named
customer just filed an issue. An optional token raises the rate limit from 60 per hour
to 5,000 per hour.

**Hacker News** (`sources/hn_source.py`). Full-text Algolia search across stories and
comments. HN is where TMT narratives form early, often two or three quarters before the
same view reaches a sell-side note. Algolia's `query` does not support boolean OR, so
the module passes the single most distinctive term and uses `optionalWords` for the
rest.

**X / Twitter** (`sources/x_source.py`). The v2 recent-search endpoint, the one paid
source. Real-time, follower-weighted sentiment. A regex pre-filter drops pump and FOMO
content before any LLM call. Verified or large accounts bypass the filter, because a
real analyst's price target can share vocabulary with retail noise. The Basic tier caps
search to 7 days, which the status string surfaces honestly.

**SEC EDGAR** (`sources/edgar_source.py`). The submissions API: recent 8-K, 10-Q, 10-K,
Form 4, and 13F. The authoritative anchor. Every other source is opinion from someone
with an agenda. EDGAR is what the company told the SEC. The CIK is resolved
dynamically, so no CIKs are hardcoded.

Rejected, and why. Glassdoor and Levels.fyi catch sales reorgs and layoffs early, but
have no public API and need a licensed feed (Revelio, Thinknum). I list it as the top
roadmap item, because the alpha is real. App-store reviews need licensed wrappers.
Podcast transcripts need an offline Whisper pipeline, which the architecture supports
but I did not build. Stack Overflow I built, tested, and dropped: its volume has fallen
as developers moved to AI assistants, and the remaining signal duplicates GitHub.
Stocktwits gates its public stream behind 403s now, and X covers the same population
with more reach.

---

## 8. Storage and state

State is one JSON file per ticker at `data/snapshots/{TICKER}.json`, modeled by the
`TickerSnapshot` Pydantic type. I chose flat files over a database for three reasons:
the access pattern is per-ticker (every read is "everything for one ticker," every
write rewrites one ticker), there is no schema to migrate because the Pydantic model is
the schema, and the shape ports directly to object storage by changing one function in
`storage.py`. Writes are atomic (write-temp-then-rename), so a reader always sees a
complete old or new snapshot, never a torn one.

I would move to a real database at three triggers: cross-ticker queries ("every name
where Bluesky sentiment turned negative this week"), a high concurrent write rate from a
200-ticker scheduled refresh, or a need for full audit history. For nine tickers in a
case study, files are the right call.

Each `SourceItem` carries a short, stable, citable id: a source-letter prefix (`B-`
Bluesky or `R-` Reddit, `H-` Hacker News, `G-` GitHub, `N-` news, `X-` X, plus EDGAR)
and a hash of the source-stable identifier. The same post produces the same id on every
refresh, which is what makes cross-refresh dedup work.

The hosted portal ships with no snapshots, on purpose, so a reviewer sees the pipeline
build a ticker live rather than inheriting pre-baked results. A snapshot is created the
first time someone clicks Refresh.

---

## 9. The Brain Summary

The summary is structured around the decision a PM makes (add, hold, or trim), not as a
topic-by-topic recap. A generic LLM summary lists what happened. This one takes a
position and grounds it. The fields, in reading order: headline, position read (with a
confidence pill and rationale), narrative, what's changing, what to watch,
non-consensus bear, non-consensus bull, and questions for management.

Two choices a reviewer usually asks about:

**No buy/sell rating.** The system sees alt-data only. It does not see the PM's model,
position sizing, or portfolio fit, so a "buy" label would be wrong by construction. The
position read says what the data argues for or against, with citations, and leaves the
call to the PM. A confident wrong rating costs far more than a useful read with no
rating.

**Management questions scale to data depth.** A fixed count of five forces filler on
thin names and shallowness on rich ones. The prompt calibrates the count to the
evidence (one or two for thin coverage, four or five for rich), and requires each
question to name the specific source observation that motivates it and cite its id. A
question with no citation is invalid. The bad-examples list in the prompt rejects
generic "what is your strategy going forward" filler explicitly.

---

## 10. How I know it is not making things up

This is the central risk: a confident, wrong synthesis is worse than no synthesis.
There are four layers against it, plus a house writing standard.

**Closed-world prompts.** Every synthesis prompt states that the model may assert only
what is in the supplied items, and must say "evidence is thin" rather than infer. The
chat is told to answer "the current data doesn't show that" when the snapshot does not
cover a question, instead of falling back on training knowledge.

**Citation validator with a repair loop** (`brain.py`, `summary.py`). Every claim
sentence in the narrative, the bear and bull cases, the position read, and the
what's-changing bullets must carry at least one `[id]`. After generation I extract
every cited id and cross-check it against the real item list. A cited id that does not
exist is a hallucination. The validator returns the specific error and the orchestrator
runs one repair pass with that error fed back. If the repair still fails, I keep the
original and log it rather than ship something worse. The cross-tab Summary uses the
same machinery with `[A:]`, `[F:]`, and `[Q:]` tokens for the three tabs.

**The connection judge.** TF-IDF similarity is good at finding items that share words
and bad at telling a real connection from topical adjacency. So similarity is only a
candidate generator. Each candidate pair goes to Claude with both items and a prompt
that explicitly distinguishes "shares keywords" from "same underlying story," and
returns a confidence. Anything judged not-connected or low-confidence is dropped before
the analyst sees it.

**A UI cross-check.** Even after the validator, the frontend re-checks every citation
chip against the valid id set. An id in the set renders as a clickable chip. Anything
else renders as plain text, so a missed hallucination cannot become a misleading link.

**The writing standard** (`HOUSE_STYLE` in `llm.py`). One shared block, imported by
every analytical prompt, enforces three things for a senior buy-side reader: assume
nothing (state what the evidence shows, never fabricate a number or name), no AI slop (a
banned list of filler words, and no em-dashes), and a measured, concrete tone that leads
with the point. Keeping it in one place means the prompts cannot drift apart.

**Noise, separately from hallucination.** A summary can be accurate and still useless if
it is built on press releases or personal chatter. The summarizer tags pure marketing
`promotional` and off-subject items `tangential` and caps them at relevance 2. The
orchestrator drops those, and drops the relevance-1 floor on social feeds. The X source
filters pump and FOMO content with regex before the LLM. The point is to hand the Brain
signal-rich items so it is not synthesizing from noise.

---

## 11. The Connections engine

Two passes. Pass one builds a TF-IDF matrix over each item's title, summary, and themes
and takes the top candidate pairs above a similarity threshold, with cross-source pairs
preferred over same-source. This is deterministic and effectively free. Pass two sends
each candidate to Claude as an LLM judge with only those two items and a focused
question, returning `is_connected`, a one-line theme, a rationale, and a confidence. I
drop not-connected and low-confidence results.

Two passes instead of one for three reasons: cost (pairwise judging of 30 items is 435
calls, the candidate filter caps it near 12 to 14), quality (two items with a focused
question produces a sharp judgment where 30-at-once produces vague hedging), and
composability (the TF-IDF stage is swappable for embeddings without touching the judge).
I held off on embeddings only to avoid a second mandatory credential or a downloaded
model. In production Voyage embeddings are the right upgrade and would catch links
TF-IDF misses, like "platform feels slower" paired with "perf regression in commit X."

---

## 12. The Version 2 quantitative tabs

**Fundamentals** (`fundamentals.py`). I parse SEC XBRL company-facts directly rather
than trusting a data vendor. The correctness work is in the details: picking the right
unit and the right fiscal frame for each concept, preferring the latest amended value,
and handling concepts that companies report under different tags. I compute valuation
multiples off the live price and show key ratios against their own trailing 1, 3, 5,
and 10-year averages, so a number has context. Missing figures are shown as missing.
Nothing is back-filled with an estimate.

**Momentum** (`quant.py`, `prices.py`). This is factor momentum, not technical
analysis: trailing returns from one week to one year, return in excess of the
Nasdaq-100, the 12-1 momentum factor, relative strength against a peer set,
risk-adjusted return, volatility, drawdown, and beta. Prices come from a keyless chart
API with a cache. Every figure carries its source, as-of date, and the formula that
produced it.

**Cross-tab Summary** (`summary.py`). The anchor is the alt-data. Fundamentals and
momentum are checks on it. The prompt states the alt-data read and then says where the
reported numbers and the tape confirm or diverge from it, because the divergence between
ground-level signal and reported fundamentals is the alpha. It is closed-world, cited
into all three tabs, and validated like the Brain. Tabs with no data are declared thin
rather than faked.

**Attention** (`attention.py`). Wikipedia pageviews (reliable, with a spike flag) and
Google Trends (best-effort, it rate-limits from cloud IPs and degrades to an
"unavailable" badge rather than breaking).

---

## 13. Concurrency, rate limits, failure modes

Within a refresh, the six sources fetch concurrently. Per-item summarization and the
connection judges run concurrently under a semaphore that holds the LLM call count
inside the Anthropic tier-1 rate limit. Across refreshes, tickers are independent and
share no state, so a scheduler can fan out across all nine in parallel and the rate
limit, not the architecture, is the bottleneck.

Every Claude call is wrapped in `tenacity` retries with exponential backoff. If a
per-item summary exhausts retries, the item gets a safe fallback (its title at relevance
1) so the dashboard still shows it. If the Brain call fails, the snapshot saves with
`brain=None` and the UI shows an honest empty state. If a connection judge fails, that
one connection is dropped and the rest survive. Each source's status string ("ok: 18
items", "rate-limited", "failed: HTTP 503") reaches the dashboard, so the analyst can
see exactly how each source did.

In the portal, the same robustness extends to the proxy. If a child dashboard is slow to
boot, the gateway returns a clean `502` ("Upstream v2 unavailable") rather than hanging,
and a refresh resolves once the child is up.

---

## 14. Cost and latency

At Sonnet 4.6 list rates, a cold refresh is roughly 12 cents and 60 to 90 seconds. A
warm refresh, where dedup reuses most summaries, is roughly 4 cents and faster. A chat
turn is about 2 cents. The dominant latency contributions are the per-item
summarization (bounded by the semaphore) and the two long synthesis calls (Brain and
Summary). The dashboard surfaces the real cost and token counts for every refresh, so
the unit economics are never hidden.

The biggest lever past warm dedup is a mixed-model mode: route per-item summarization to
a cheaper model and reserve Sonnet 4.6 for the Brain, the Summary, and the judge. I did
not ship it because the case study set Sonnet 4.6 as the default, but it is a clean
addition.

---

## 15. Scaling from nine to two hundred

Nothing in the architecture blocks it. The changes are operational. Refresh moves from
the UI button to a scheduled job calling the same `refresh_ticker`. Snapshots move from
local files to object storage by swapping the read and write functions in `storage.py`.
The signatures and the Pydantic shape do not change. Cross-refresh dedup extends from
per-id to a global content hash, so a post quoted under three tickers is summarized
once. The real pressure points at that scale are the Anthropic rate tier and the
per-source limits (Bluesky and X pacing, GitHub's hourly cap with a token), all
addressable with configuration rather than a rewrite.

---

## 16. What I considered and rejected

**In-process mounting (`app.mount`).** Rejected. The `whale_rock_brain` package-name
collision (Section 3) makes it unsafe. Separate processes are the clean fix.

**Rewriting the dashboards to use relative paths or a configurable API base.** Would
also work, but it means editing the dashboards' application code. The base-tag patch
(Section 4) achieves the same result with two lines per file and zero backend change,
which keeps the copies as close to the originals as possible.

**One subdomain per version (v1.example.com, v2.example.com).** Cleaner isolation, but a
shared login cookie across subdomains needs careful domain-scoping and multiplies the
TLS, DNS, and ingress setup. A single domain with path prefixes keeps one cookie and one
certificate.

**A dedicated reverse proxy (nginx or Caddy) in front of an auth service.** More moving
parts and a second runtime in the image. A single 200-line FastAPI gateway does the
routing and the auth in one place, in the same language and dependency set as the
dashboards.

**Email one-time passcode (magic link or 6-digit code).** Stronger than a bare
allowlist, but it requires wiring an email sender (SMTP or Resend) and a code store,
which the brief did not ask for. The design leaves room for it: `POST /auth/login`
already normalizes and validates the email, so adding a code step is an extra route and
a short-lived store, not a redesign.

**Making Version 1 read-only to save cost.** Considered, since V1 is the older build.
The decision (confirmed with the owner) was to keep both fully functional, including
live Refresh, so the reviewer sees each version exactly as built.

**Embeddings for the connection candidates.** Deferred, to avoid a second mandatory
credential. TF-IDF plus the LLM judge is enough at nine tickers, and the stage is
swappable.

---

## 17. Deployment

One Docker image, one Azure Container App, one HTTPS URL. The Dockerfile installs the
union of both dashboards' requirements plus the gateway's extras (`jinja2`,
`python-multipart`, `itsdangerous`), copies the gateway and both vendored apps, and
runs `run_all.py`. Secrets (`SESSION_SECRET`, `ALLOWED_EMAILS`, `ANTHROPIC_API_KEY`, and
the source tokens) are injected as environment secrets at runtime, never baked into the
image.

The hosted build ships storage-light: local filesystem, no Blob, no daily cron, and no
pre-built snapshots, so a reviewer always sees the pipeline build a ticker live.
Snapshots created with Refresh live on the container's local disk and are lost on a
scale-to-zero restart, which is acceptable for a review portal and keeps every visit
honestly from-scratch. The path to persistent, shared snapshots is to port the cloud
storage backend (`STORAGE_BACKEND=blob`), which changes only `storage.py`.

---

## 18. Risks and limitations

* **Hallucinated connections.** The number-one risk, mitigated by the four layers in
  Section 10 but not zero. Production hardening is an eval harness with human-graded
  golden connections per ticker.
* **Allowlist-only auth.** No identity verification (Section 5). Acceptable for a
  private review link. The one-time-code upgrade is the mitigation if needed.
* **Runtime refreshes are ephemeral.** Snapshots built with Refresh live on the
  container's local disk and do not survive a scale-to-zero restart. Blob storage is the
  fix if persistence matters.
* **Source bias.** Bluesky and X skew retail and short-horizon. GitHub skews developer,
  not buyer. EDGAR is the counterweight but lags. The help text flags this so each
  column is read with the right lens.
* **Social depth on consumer names.** The dev-tooling names return rich social data. A
  pure consumer name can be thinner and noisier, which the promotional and tangential
  filters and the engagement floor demote but do not fully remove.
* **Closed-world chat is conservative.** It refuses questions the snapshot cannot
  support. That is the right default for an alt-data tool, and it makes the chat less
  useful for open-ended comparison than a free Claude session.
* **Cold start.** With scale-to-zero, the first request after idle waits a few seconds
  while the gateway and both child dashboards boot. A minimum of one replica removes it
  at a higher cost.
* **Vendor concentration.** The pipeline is bound to Anthropic. A thin abstraction in
  `llm.py` would make the model swappable. I did not build it under YAGNI.
