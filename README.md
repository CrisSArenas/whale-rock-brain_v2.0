# Whale Rock Brain Portal

One private link that opens both versions of the research dashboard, so you can sign
in once and compare the initial submission against the improved build, side by side.

You enter your email, land on a page with two cards (Version 1 and Version 2), and
open either one. Each card leads to a full, live dashboard: you pick a ticker, the
system pulls fresh material from the places Wall Street reads last, has Claude read
every item, and writes a short, cited note on what is actually going on.

This README is the plain-English tour, written for a portfolio manager. For the
engineering reasoning behind every choice, see [DESIGN.md](DESIGN.md). Everything you
need to understand and use the tool is in these two files. You do not need to read
anything from the individual versions.

![Python](https://img.shields.io/badge/python-3.11+-blue.svg)
![FastAPI](https://img.shields.io/badge/FastAPI-0.110+-009688.svg)
![Anthropic](https://img.shields.io/badge/Claude-Sonnet%204.6-D97757.svg)

---

## Contents

1. [What this is, in one paragraph](#what-this-is-in-one-paragraph)
2. [Why it exists](#why-it-exists)
3. [The two versions, and why you can compare them](#the-two-versions-and-why-you-can-compare-them)
4. [How you get in](#how-you-get-in)
5. [Who can sign in, and how the list stays private](#who-can-sign-in-and-how-the-list-stays-private)
6. [Reading Version 1](#reading-version-1)
7. [Reading Version 2](#reading-version-2)
8. [Comparing the two versions](#comparing-the-two-versions)
9. [The sources, plainly](#the-sources-plainly)
10. [Why you can trust it](#why-you-can-trust-it)
11. [The tickers included](#the-tickers-included)
12. [Building a ticker from scratch](#building-a-ticker-from-scratch)
13. [What it costs to run](#what-it-costs-to-run)
14. [What it will not do, on purpose](#what-it-will-not-do-on-purpose)
15. [Running the portal yourself](#running-the-portal-yourself)
16. [Common questions](#common-questions)

---

## What this is, in one paragraph

Sell-side notes are a commodity. Every fund reads the same things. The edge is in
what sits outside that loop: the social thread where users are quietly leaving a
product, the GitHub issue where a named customer flags a real problem, the
trade-press article that names an account the company has not disclosed. This tool
pulls those scattered signals together for one ticker at a time, has Claude read
them, then writes a short note that says what the data is actually saying. It cites
every claim. It tells you when the data is thin. It gives you the next questions to
ask management. This portal hosts two builds of that tool, the original and an
improved one, behind a single login, so they can be opened and compared from one
link.

---

## Why it exists

If you run a long/short book, the question you ask every day is "what does the Street
not see yet?" That signal is real, but it is spread across dozens of places, most of
which are noise. Reading them all costs hours. Reading the right ones, and noticing
where two of them point at the same thing, costs more.

The Brain does that first read for you. You give it a ticker. It pulls the freshest
material from several sources, has Claude read every item, then writes a synthesis
that connects the dots. You read it for five minutes, decide whether you trust it,
and either go deeper or move on. The point is to compress the first pass of alt-data
research from half a day to a coffee.

The portal exists for a narrower reason. The case study produced two builds, and the
clearest way to show the progress is to let you open both from one link and judge the
difference directly.

---

## The two versions, and why you can compare them

After you log in, you choose between two cards. They are the same idea at two stages
of maturity, and putting them side by side is the point.

### Version 1, the initial submission

The original build. One page. You pick a ticker, it pulls six sources, summarizes
every item, writes a synthesized Brain Summary with clickable citations, and surfaces
cross-source Connections. It has a chat box and a print-to-PDF button. This is the
alt-data brain in its first, focused form: read the chatter, read the filings, write
one cited note.

### Version 2, the improved build

The same brain, now wrapped in a four-tab research terminal that lets you check the
alt-data read against hard numbers:

* A Summary tab that reads across everything in 30 seconds and flags where the signals
  agree or diverge.
* The original Alternative Data brain, now the second tab.
* A Fundamentals tab built straight from SEC filings.
* A Momentum tab built from price action.
* Chat that reasons across all four tabs, and a print button that exports all of them.

Version 2 also swapped one data source for reliability (it uses Bluesky where Version
1 used Reddit, explained below), tightened the news and social filters so off-topic
posts do not show, and rewrote the analytical writing to a stricter standard.

Why two cards instead of just shipping the latest? Because the case study is about
judgment and iteration, not just a final artifact. Opening Version 1 and Version 2 on
the same ticker shows exactly what got better: the same core read, now cross-checked
against fundamentals and the tape, with cleaner inputs.

---

## How you get in

```
1. Open the link.                  ->  a login page: "enter your email for access"
2. Type an authorized email.       ->  a landing page with two cards
3. Click Version 1 or Version 2.   ->  that version's full dashboard opens
```

One sign-in covers both versions and stays valid for eight hours. You can move
between Version 1 and Version 2 freely without logging in again. There is a logout
control, and closing the browser ends the session.

The very first page you open after a quiet spell can take a few extra seconds while
the service wakes up. That is normal, and it only happens once.

---

## Who can sign in, and how the list stays private

Access is an email allowlist: a short list of approved addresses. If your email is on
it, you are in. If it is not, you get a generic "this email is not authorized"
message.

Three things make this safe to put on a public link:

* The list is never sent to your browser. It lives only on the server, so it cannot be
  viewed from the page source or guessed by reading the site.
* A wrong email reveals nothing. The failure message is identical for any address, so
  nobody can probe the site to learn who is on the list.
* The session is a signed, secure cookie. It cannot be forged, it is invisible to page
  scripts, and it is only sent over HTTPS.

It is, by design, a low-friction gate. Anyone who knows the link and an approved
address can enter, so keep the link and the address private. The design doc describes
the one-time-code upgrade if stronger assurance is ever needed.

---

## Reading Version 1

After you pick a ticker and click Refresh data, the page has five things on it. Read
them in this order.

1. **The metrics strip.** Four small cards showing how long the refresh took, what it
   cost in tokens, and the input and output token counts, so you always know the unit
   economics of what you are looking at.
2. **The Brain Summary.** The answer, in a navy block. In order: a one-sentence
   headline; a position read (what the data argues for or against, with a Low, Medium,
   or High confidence pill, which is analyst commentary, not a buy/sell rating); a
   narrative that synthesizes across sources; what's changing; what to watch; a
   non-consensus bear and bull; and questions for the next management call. The number
   of questions scales with how much real signal there is. Every little chip like
   `[R-7f3a]` is clickable and jumps you to the source.
3. **The source feeds.** Six columns (Reddit, Industry News, GitHub, Hacker News, X,
   SEC EDGAR) showing every item pulled, each with a one-line summary, a sentiment
   chip, a 1 to 10 relevance score, and its id. Each column's status row tells you how
   that source did ("ok: 18 items", "rate-limited", "skipped").
4. **The Connections.** Cross-source links the system found, each with a theme, a
   short rationale, the two clickable source ids, and a confidence rating.
5. **The chat box, bottom right.** Ask anything about what is on screen. It answers
   only from the items you can see, with citations, and says so plainly when the answer
   is not in the data.

The top-right corner has a print button (a clean PDF of the Brain Summary), a cost
button (every LLM call from the last refresh, with per-call cost), and a help button.

---

## Reading Version 2

Version 2 puts the same ticker selector and chat box around four tabs. Read them left
to right.

### Tab 1, Summary, the 30-second read

The cross-tab read, and the first thing to look at. It is anchored on the alt-data
(the edge) and then judges whether the Fundamentals and the Momentum confirm or
contradict that read. The divergence is the point: when the ground-level signal says
one thing and the reported numbers or the tape say another, that gap is where the
alpha is. Every sentence cites the tab it came from.

### Tab 2, Alternative Data, the Brain

This is Version 1's brain, intact: six sources, each item summarized, a synthesized
Brain Summary, and a Connections panel. The only change from Version 1 here is that
the social source is Bluesky rather than Reddit, and the news and social columns are
filtered harder so only company-relevant items appear. A clean, sparse column beats a
full one with a stranger's personal post in it.

### Tab 3, Fundamentals, what the filings say

The company's reported financials, pulled straight from its SEC filings: revenue,
margins, EPS, cash flow, and balance sheet over time, plus valuation multiples (P/E,
P/S, P/FCF, EV/EBITDA) off the live price and key ratios against their own trailing
multi-year averages. Every number traces back to the filing. A missing figure is shown
as missing, never invented.

### Tab 4, Momentum, what the tape says

Quantitative momentum, not chart-reading: returns from one week to one year, return in
excess of the Nasdaq-100, the 12-1 momentum factor, relative strength against a peer
set, volatility, drawdown, and beta, with a plain-English read up top. Every figure
carries its as-of date.

Version 2's print button exports all four tabs as one report, and its help button
explains the four-tab workflow.

---

## Comparing the two versions

Open the same ticker in both cards and look for:

* **Same core, deeper check.** The Version 1 Brain Summary and the Version 2
  Alternative Data tab are the same engine. Version 2 then lets you ask, on the Summary
  tab, whether the reported numbers and the price action back up this read, a question
  Version 1 could not answer.
* **Cleaner inputs.** Compare the social column. Version 1's Reddit column can be empty
  when accessed from a server (Reddit blocks datacenter traffic), while Version 2's
  Bluesky column is reliable, and its news and social filtering drops off-topic items.
* **Tighter writing.** Version 2's notes follow a stricter house style (no filler,
  everything cited, thin data admitted), so the prose reads more like a desk note.

---

## The sources, plainly

Both versions read six sources. Each one catches something the others miss. The only
difference is the social one (Reddit in V1, Bluesky in V2).

* **Reddit (Version 1) and Bluesky (Version 2).** Public chatter from retail
  investors, operators, and product users, where the "users are quietly unhappy"
  signal shows up first. Version 2 moved to Bluesky because Reddit's API blocks server
  traffic, so on a live site the Reddit column would come back empty. Bluesky needs no
  key and works from the cloud.
* **Industry News.** Trade and niche coverage through Google News' free RSS. In Version
  2 an article only passes if the company is the headline subject, so sector roundups
  and competitor pieces are filtered out.
* **GitHub.** Issues and releases for the company's repos, plus product mentions in
  third-party code. The operational signal that is hardest to fake. An optional free
  token raises the rate limit.
* **Hacker News.** Where developer and infrastructure narratives form early, often
  quarters before the Street picks them up. Strongest for the dev-tooling names.
* **X (Twitter).** Real-time financial commentary, follower-weighted, with pump and
  FOMO spam filtered out. This is the one source that needs a paid API key. The
  dashboard works fine without it.
* **SEC EDGAR.** The grounding source: the latest 8-K, 10-Q, 10-K, Form 4, and 13F.
  Every other source is opinion. This is what the company told the SEC. It always
  returns the most recent filings regardless of the time window.

What I left out, and why. Glassdoor and Levels.fyi would be excellent for catching
layoffs and sales reorganizations early, but they have no free API and need a licensed
vendor feed. App-store reviews and podcast transcripts are the same story. Stack
Overflow I tried and dropped: its volume has fallen as developers moved to AI
assistants, and what remains mostly duplicates GitHub.

---

## Why you can trust it

* **Every claim is cited.** Click the chip, read the original, decide for yourself.
* **It admits thin data.** When the signal is weak, the headline says so and the
  confidence pill goes Low. It does not pad a summary to feel productive.
* **It will not invent a connection.** A fast math pass finds candidate links, then
  Claude judges each one and drops anything that is only keyword overlap.
* **It will not fabricate a citation.** The dashboard cross-checks every chip against
  the real item list, so a made-up id renders as plain text, not a link.
* **It will not answer from outside the data.** Ask the chat something the items do not
  cover and it tells you so, rather than guessing.
* **No buy/sell rating.** The position read prepares your thinking. The call is yours.

---

## The tickers included

Case-study names: AMD (Advanced Micro Devices), SNDK (Sandisk), FROG (JFrog), APP
(AppLovin), KVYO (Klaviyo).

Larger examples, so you can see the system work on names you already know: MDB
(MongoDB), NVDA (NVIDIA), META (Meta Platforms), MSFT (Microsoft).

Adding your own is a one-file change: copy an entry in a version's
`data/tickers.json`, edit the names and context, restart. No code change.

---

## Building a ticker from scratch

The hosted dashboard starts empty on purpose, so you watch it work rather than
inheriting pre-baked results. Pick a ticker, click Refresh data (Version 1) or Refresh
(Version 2), and the system pulls live data and reads every item in front of you. A
cold build takes about 60 to 90 seconds. Run it again on the same ticker and it is
faster, because it reuses what it already read.

Freshness is whatever time window you pick (default one month, with one week to one
year available). EDGAR ignores the window and always shows the most recent filings,
because those are the authoritative anchor.

---

## What it costs to run

The dashboard shows the real cost of every refresh. For planning:

| What | Cost |
|---|---|
| One refresh, cold | about 12 cents |
| One refresh, warm (reuses cached reads) | about 4 cents |
| One chat question | about 2 cents |
| All nine tickers, refreshed daily for a month (warm) | about 12 dollars |

Pricing is at Claude Sonnet 4.6 list rates ($3 per million input tokens, $15 per
million output). The cost button in the top right breaks down the exact figure for the
last refresh.

---

## What it will not do, on purpose

* **The chat will not answer from outside knowledge.** Ask it to compare a ticker to
  one the items do not mention and it says "the items don't show that." A confident
  wrong answer costs far more than an honest "I don't know."
* **It will not give a buy/sell rating.** It sees alt-data only, not your model or
  position sizing, so a rating would be wrong by construction.
* **It will not connect items just because they share words.** The connection judge
  drops topical-adjacency matches before you see them.
* **It will not fabricate a source id.** A made-up citation renders as plain text,
  never a clickable link.

---

## Running the portal yourself

You need Python 3.11 or newer and an Anthropic API key.

```powershell
copy .env.example .env        # then edit .env (see below)
python -m venv venv
.\venv\Scripts\pip install -r requirements.txt
.\venv\Scripts\python run_all.py
# open http://localhost:8000
```

Set these in `.env`:

| Setting | What it does |
|---|---|
| `SESSION_SECRET` | Any long random string. Signs the login cookie. |
| `ALLOWED_EMAILS` | Comma-separated approved emails, no spaces. Server-side only. |
| `ANTHROPIC_API_KEY` | Required for refresh and chat in both versions. |
| `COOKIE_SECURE` | Set to `false` for local `http://` testing. It defaults to secure (HTTPS). |
| `EDGAR_CONTACT_EMAIL` | A real email of yours. The SEC asks for one. |
| `X_BEARER_TOKEN` | Optional. Enables the X column (paid X tier). |
| `GITHUB_TOKEN` | Optional. Raises the GitHub rate limit. Free, no scopes. |

`run_all.py` starts Version 1 and Version 2 as separate internal services and serves
the login portal on port 8000 in front of them. The whole thing also runs as a single
Docker container, which is how it is hosted: one image, one public HTTPS URL, scaled
to zero when idle. The Deployment section of [DESIGN.md](DESIGN.md) covers that path.

---

## Common questions

**Do I need two logins for the two versions?** No. One sign-in covers both for eight
hours. Switch between the cards freely.

**Why is Version 1's Reddit column sometimes empty but Version 2's social column is
not?** Reddit blocks server traffic, so on a hosted site Reddit returns nothing. That
is exactly why Version 2 moved to Bluesky, which works from the cloud. Seeing this
difference is part of the comparison.

**How fresh is the data?** Whatever window you pick (default one month). EDGAR always
shows the most recent filings.

**What if a source is down?** The other sources keep working and the column shows a
status. One source never breaks the dashboard.

**Why does a ticker start empty?** The hosted portal ships with no pre-loaded data, so
you see it build live. Click Refresh and it assembles the ticker in about 60 to 90
seconds.

**Can I point it at my own tickers?** Yes. Add them to a version's `data/tickers.json`.
Nothing in the pipeline cares which names are in the file.

**What if the Brain finds nothing interesting?** It says so plainly and marks the
confidence Low. It is built to admit thin data, not to manufacture a story.

**Is it secure to share the link?** It is gated by the email allowlist described above.
Keep the link and the approved addresses private. Anyone holding both can enter.
