# Release Watch

Watches vendor release notes and new product versions for the DocExtractor catalog and posts a daily digest to a
Teams chat through Power Automate. Commands, schedules, Secret keys and Power Automate setup: `README.md`. Why it
works this way: `docs/superpowers/specs/`. DocExtractor's API and vendor quirks: `docs/reference/docextractor-briefing.md`.

**This repo is public.** No secrets, account details, home-network details or private decisions in commits; those go in
Claude's private memory.

## Owner's rules

- **Harm order:** false positives in Teams (worst), missed updates, news more than 7 days late. When unsure, hold the
  item in "Needs a look".
- **The digest exists for DocExtractor's upkeep.** Version and page lines appear only if the owner must act there: a
  version newer than it tracks, or a page of its own that moved or is gone. Never the watch's own housekeeping.
- **Edits are sent only for real impact:** capabilities, licensing, terms, release or availability dates, supported
  platforms. Bug fixes, renames and rewording are noise. API changelogs count only when they show a new product capability.
- No pre-GA builds (alpha, beta, RC). Superseded versions stop being tracked automatically. Veeam core products are out
  of scope; Kasten, Veeam Data Cloud and Securiti.ai (all under vendor "Veeam") are in.
- **Plain, visible output:** say in words what happened, show the content, offer the fix. No reason codes. If the tool
  can find the answer itself (a moved URL), it should.
- **UTC everywhere:** schedules, UI, docs, chat.
- **Git:** commit to `main` and push, no PRs until the owner calls the product stable. Deploys, helm upgrades and
  migrations are authorized; ask before any other outward-facing action.
- **No DB backups** before changes; the owner has their own.
- Fix bugs test-first, and find the cause before changing anything.

## Never

- Print, log or commit a secret: `.secrets`, API keys, vendor credentials or cookies, the Teams webhook URL (it is
  signed), the Browserless token (Authorization header only, never in a URL). Don't dump Deployment or Secret YAML:
  Browserless' probe headers contain its token.
- Send DocExtractor anything but GET, or edit its repo (`../doc-extractor`; reading is fine). Report what needs fixing.
- Log in to Rubrik or Cohesity; public sources only. AvePoint and Securiti get ONE login visit a week; any extra login
  needs the owner's OK.
- Get around a CAPTCHA or bot check without the owner's permission for that vendor. Keep request rates low. Browserless
  is shared with DocExtractor.
- Recreate the cluster DB. It holds the owner's reviewed source list and is the source of truth.

## Test, lint, deploy

```bash
docker start rw-test-pg      # first-time creation: README
RW_TEST_DATABASE_URL=postgresql+psycopg://postgres:rw@localhost:55432/rw_test uv run pytest -q
uv run ruff check src tests  # --fix for import order; CI runs both
```

- Don't export `RW_DATABASE_URL` in the test shell: `test_config` fails. Many connection errors mean the DB is stopped.
- After a push: wait for CI (`gh run watch`), then
  `kubectl -n release-watch rollout restart deploy/release-watch-web`. CronJobs pull `:latest` themselves.
- If `seeds/sources.yaml` changed, then (after the restart; the image contains the seeds):

```bash
RW="kubectl -n release-watch exec deploy/release-watch-web -c web -- release-watch"
$RW seed seeds/sources.yaml
$RW watch --only <vendor or URL text>   # reads for real; 10-minute confirmation wait if something is new
$RW watch --only <text> --dry-run       # read and print, write nothing
$RW digest --dry-run                    # preview the next digest, send nothing
```

## Looking inside

- SQL: `kubectl -n release-watch exec release-watch-postgres-0 -- psql -U release_watch -d release_watch -c "…"`.
  Check column names first (`\d watched_source`); guessing them fails often. `watched_source` has `vendor_name` and
  `state`; `entry_event` has `status` (queued, needs_look, sent, dismissed); `catalog_source` joins through
  `product_de_id`. Enum values may need a cast (`'queued'::event_status`).
- Securiti sources are under vendor "Veeam": filter by URL, not vendor.
- Python in the cluster: `kubectl -n release-watch exec -i deploy/release-watch-web -c web -- python - < script.py`,
  with `get_settings()` from `release_watch.config` and `make_fetcher`, `_session_factory` from `release_watch.cli`.
- Python locally: `RW_DATABASE_URL=postgresql://x/y uv run python script.py` from the repo root; `.secrets` supplies the
  rest. The Browserless token and vendor logins exist only in the cluster; run there instead of copying them.
- Vendor credentials reach only the `watch-login` job. For a one-off script that needs them, create a Job from that
  CronJob with `--dry-run=client -o json`, replace the command, set `backoffLimit: 0`, and delete it after reading its logs.
- Unexpected digest or error: start with `fetch_attempt` (outcome, http_status, detail), `job_run`, then the live page.

## How the watch behaves

- Flow (`watch/run.py`): read, split into entries, compare (body hash first, then key), re-read about 10 minutes later,
  gates (`watch/compare.py`), LLM judge for edits, event, digest.
- Edits wait for the next daily run (20 h). More than 3 new entries, more than 5 edits, or an edit changing over half
  the text goes to Needs a look. Three suspect runs in a row = "broken"; a page refused that long (401/403) is retried weekly.
- **Silent baseline:** a source with no stored entries records what it finds and reports nothing. Deleting a source's
  entries therefore re-baselines it, and hides anything published since the last read; queue that by hand if it matters.
- After changing comparison or noise rules, run `release-watch rehash`, or the new rules read as edits.
- New seeds load as `candidate`; the owner reviews them. Rejected ones are never reopened.
- To send a held or missed item, set its event to `queued` with `decided_at`; the digest fills a missing summary.
- `moved` and `version` events are silently dismissed when DocExtractor already tracks that version. Entries that copy
  one sent in the last 14 days are folded.
- Teams handles each request in parallel, so posts are paced and the summary card goes first. A new webhook URL needs a
  web pod restart. Webhook fields `category`, `tier`, `vendor` drive the owner's routing: don't rename them.
- DocExtractor's read-only key can't read `/tiers`, so new tiers go in `src/release_watch/tiers.py`.

## `seeds/sources.yaml`

- `source_config` entries match by URL. When DocExtractor moves a page, discovery rewrites the row and the old URL in
  the YAML then **fails the whole seed**: update the URL.
- Changing `selector`, `split_rule`, `follow` or `kind` deletes that source's entries (silent baseline).
- Entry-mode `follow` needs `kind: index_page`. Version-pinned URLs use `follow.pin` (version, signal, successor).
- If a page moved, DocExtractor's address must change too. The 08:30 discovery puts DocExtractor's address back
  unless that address reads as gone (then the digest names it for the owner).
- Vendor and product names must match DocExtractor's exactly. Find a stable feed or API before scraping a page.

## Vendor quirks

- **IBM:** needs the `curl/8.5.0` user agent. A missing topic redirects to the doc index instead of 404, and topic names
  change between versions: open the page before trusting a successor. 8.2.2 merged several What's new pages.
- **Red Hat docs:** Akamai; read through Browserless after a visit to the site root. OADP is one page per topic since
  December 2026, and its URL is still pinned to OCP 5.0. Chapter numbers in headings are not versions.
- **Browserless:** use the browser's own user agent; a fixed one that disagrees with its client hints is refused.
- **Dell:** KB pages (`/support/kbdoc`) return 403 on and off to automated browsers; cause unproven. Weekly retry.
- **N-able status:** challenges clients claiming to be Chrome; read as curl.
- **Zerto:** help.zerto.com is gone; use HPE's public document API (`support.hpe.com/hpesc/public/api/document/…`).
- **Quest:** its sites show a CAPTCHA; versions come from the public S3 listing of its documents bucket.
- **Arctera:** renames document folders, which reads as "gone".
- **Securiti:** the help pane is slow, worst just after their upgrades ("stopped at help pane"). Check for a maintenance
  window before changing the login script.
- **AvePoint:** single-release pages are overwritten; keyed by release date so a new release is a new entry.
- **DocExtractor:** `/articles?q=` can be very slow and still returns removed articles (exports don't); use
  `/articles/toc/{id}`. A source's error text can be left over from an old run: check `/extraction/runs?source_id=`.

## Working habits

- Check dates and run history before explaining a failure; several first explanations here were wrong.
- Compare normalized text (as `body_hash` does), not raw HTML, when hunting for what changed.
- Prove a fix on the live source (`watch --only`), not only in tests. Say what is unproven.
- `pkill -f "port-forward …"` can kill its own shell (exit 144): run it as a separate call.
