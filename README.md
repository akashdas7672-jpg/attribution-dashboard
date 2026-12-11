# Pulse — Content Attribution & Performance Dashboard

**Which editor's cut actually drove the views?**

An internal tool I designed, built and ran in production for a founder-led media team: it tracked how ~600–700 posts a week performed across 7 platforms, and credited each one to the editor and the edit behind it.

> **Sanitised portfolio copy.** Every person, brand, handle, link and ID has been replaced with a fictional one; real data, fixtures, internal docs and git history are removed. Pulse ran in production from **June to October 2026**, when it was retired and the features the team still used moved into another internal tool.

---

## The problem

The team's editors worked from tickets in ClickUp, and the social platforms reported how every post performed — but nothing connected the two. A ticket knew *who* made a piece; the analytics knew *how it did*; and the link between them (the live post URL on the ticket) was often missing. So the questions the team actually cared about had no answer:

- Which editors' cuts consistently outperform — and on which platforms and formats?
- Which completed tickets never got linked to the post they became?
- Which posts under-performed but deserve a second swing?

## What it does

| Area | What it answers |
|---|---|
| **Overview** | What's working right now: new top performers, newly attributed edits, posts climbing, main handles vs the alt/clipping network |
| **Editor Impact Tracker / Editors** | Every post credited to the editor (and repurposer, ideator, filmer) behind it, across 24 editors |
| **Review queue** | Completed tickets with no live link, each with ranked candidate posts and the evidence for each — a human confirms, and the link is written back to the ticket |
| **Second Chances** | Under-performers worth re-cutting, measured against platform targets |
| **Weekly decks** | The team's Monday performance deck, generated into Google Slides in ~20–40 seconds |
| **Channels, Trends, Sync** | Ownership of every handle over time, trend tracking, and data freshness |

## How it works

```
Work tickets (ClickUp) ──┐
Clip tool (alt network) ─┤─► ingest ─► SQLite ─► FastAPI ─► React dashboard
Metrics (Sprout, Meta,  ─┘     │                    │
 Publer, YouTube)              └─► matcher ─► review queue ─► link written back
                                                               to the ticket
```

- **Attribution:** the editor is the owner of the ticket's final Drive asset, falling back to the ticket creator; extra roles (ideator, filmer, repurposer) are credited alongside.
- **Matcher:** links "orphan" tickets to the posts they became using three signals — perceptual image hashing, multimodal embeddings (Vertex AI) and an LLM adjudicator (Gemini). In the pilot, the two-signal agreement gate had **precision 1.0** on real pairs plus 40 decoy thumbnails. Matches are **never auto-confirmed**: a human approves each one, and the write-back is verified by reading it back.
- **Safety:** read-only against every external system by default; the only write (a link back to a ticket) sits behind admin access and a kill switch.
- **Production:** Docker on Railway, behind Cloudflare Access + Google sign-in, daily syncs, nightly off-site backups, and a canary that checks the system isn't just *running* but *right*.

**Stack:** Python · FastAPI · SQLite · React · Vite · Docker · Railway · Cloudflare · GitHub Actions · ClickUp, Google Drive/Slides, Sprout Social, Meta Graph, YouTube APIs · Vertex AI · Gemini. Built with Claude Code as a pair programmer.

---

## Three problems I'm proud of solving

### 1. One failure rate was really four different problems
**The number:** the matcher's backtest reported **343 of 907 tickets missed (37.8%)** — one figure.
**Why that wasn't enough:** a miss because the post wasn't in the search pool and a miss because it *was* there but ranked too low look identical in that number, yet they need opposite fixes.
**What I did:** classified every miss by cause — *no candidates in scope*, *pool cut off by a cap*, *scored but nothing passed the threshold*, *genuinely not in the data* — so each could be sent to the right fix instead of "tuning the matcher" blindly.

### 2. The slow screen wasn't a slow query
**Symptom:** the review queue took **17.8 seconds** to load cold (231 ms warm).
**What was actually happening:** no index matched how the query filtered, so the database read all **188,932** content rows off a 2.9 GB file to find the **2,218** it needed.
**Fix:** one index (3.4 MB, built in 126 ms). Cold load dropped to **3.0 seconds**.
Same habit elsewhere: a sidebar "last updated" stamp turned out to be **99.6% of the dashboard's entire request load**, scanning a **7.67M-row** table ~199 times in 22 minutes to redraw a value that changes once a day. Cached until the next sync.

### 3. A report that refuses to lie
The weekly deck replaced a deck the team built by hand every Monday. In the audit week it matched the manual deck **digit-for-digit**. Before writing anything, the generator independently recounts the key figures; if any disagree it **refuses to generate** and says which number drifted — because a wrong number in front of the team is worse than no deck.

---

## Outcomes

- **In production June–October 2026**, syncing daily across 7 platforms and ~600–700 posts a week
- **Weekly performance deck automated** — from a manual Monday task to a 20–40 second generate, matched to the manual numbers
- **2,017 completed tickets found with no live link** across 24 editors — work that was invisible in every editor's numbers until it was surfaced
- **Retired in October 2026**; the parts the team still needed carried on in another internal tool

## Running it

The full app needs the original data sources, which aren't included. To see the interface with sample data:

```bash
cd web/ui-next
npm install
npm run dev
```

Then open `/design-reference/index.html` at the address it prints.

Tests are plain Python (no pytest): `python tests/run_all.py`. **185 of 210 test files pass** — exactly the same set as the original codebase. The other 25 read fixture files (real thumbnails, transcripts, trend exports) that were removed because they contained real data.

---

Built by **Akash Das** · [LinkedIn / email]
