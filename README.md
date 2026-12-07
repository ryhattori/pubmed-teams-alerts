# PubMed alerts to Teams

Posts new papers matching saved PubMed searches to Microsoft Teams channels.

| Search key | Teams channel |
|---|---|
| `top` | Hattori Lab / Top journals |
| `intermediate` | Hattori Lab / Intermediate journals |

The PubMed queries themselves are kept out of the repo (see *Secrets* below).

## What each post shows

- **Title** (bold)
- *Journal* and publication date
- Full author list
- Link to the journal page (via DOI; PubMed only if the paper has no DOI)
- Full abstract

## How it runs

A GitHub Actions workflow ([`.github/workflows/pubmed-alerts.yml`](.github/workflows/pubmed-alerts.yml)) checks PubMed at **8:00, 11:00, 14:00, 17:00 and 20:00 New York time** (no checks overnight). Each check:

1. Searches PubMed (E-utilities) for papers added in the last 7 days.
2. Skips papers already listed in [`state/posted.json`](state/posted.json).
3. Posts each new paper as an Adaptive Card to the channel's Teams webhook.
4. Commits the updated `state/posted.json`.

If a run is delayed or fails, the next one picks up anything missed.

## Secrets (repo Settings → Secrets and variables → Actions)

| Secret | What it is |
|---|---|
| `PUBMED_QUERY_TOP` | Full PubMed query for the `top` search |
| `PUBMED_QUERY_INTERMEDIATE` | Full PubMed query for the `intermediate` search |
| `JOURNAL_NAMES_JSON` | Optional. JSON map from PubMed journal abbreviation to the name shown in posts |
| `TEAMS_WEBHOOK_TOP` | Webhook URL of the Power Automate flow that posts to *Top journals* |
| `TEAMS_WEBHOOK_INTERMEDIATE` | Webhook URL of the flow that posts to *Intermediate journals* |
| `NCBI_API_KEY` | Optional. Raises PubMed's rate limit; not needed at this volume |

The webhook flows are Power Automate flows triggered by **"When a Teams webhook request is received"** that post the card to the channel as Flow bot. They run on the owner's Microsoft Teams connection; if that connection expires, posts fail until it is reauthenticated in Power Automate.

## Running by hand

From the **Actions** tab → *PubMed alerts to Teams* → **Run workflow**, choose:

- `run` – check now (ignores the time-of-day schedule)
- `dry-run` – list what would be posted (PMIDs only), post nothing
- `test-top` / `test-intermediate` – post one labeled test card
- `backfill-30-days` – post every match from the last 30 days (oldest first) and record them as posted

Locally (Python 3.10+, no extra packages), put the queries in `private.local.json` (gitignored):

```json
{"queries": {"top": "...", "intermediate": "..."}, "journal_names": {"J Abbrev": "Journal Display Name"}}
```

then:

```
python pubmed_alerts.py --dry-run
python pubmed_alerts.py --seed      # mark current papers as already posted
```

## Changing the searches

Test a query on [pubmed.ncbi.nlm.nih.gov](https://pubmed.ncbi.nlm.nih.gov/) first, then update the `PUBMED_QUERY_*` secret (and `private.local.json` if you run locally).
