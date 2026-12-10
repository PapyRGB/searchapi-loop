# searchapi-loop

A daily loop that checks that the SearchApi API still returns well-formed JSON (Google, Bing, Amazon, YouTube).
When it detects an anomaly, it asks Claude Code, running headless and read-only, for a diagnosis, then opens
a GitHub issue. A human's verdict on that issue becomes an eval case.

**At a glance**

- **It found a real defect on its first day live.** SearchApi decodes Amazon *sponsored* links twice. For any
  query containing a `+`, the search keyword those links carry is corrupted: `c++ programming book` reads back as
  `c   programming book` on 12/12 sponsored links, while 48/48 organic links (the control) stay correct. The origin
  is proven from the HTML SearchApi stored, not guessed (see *Link provenance* below). Reported to SearchApi
  support on 2026-12-10.
- **Deterministic detection, LLM diagnosis only.** Rules decide whether there is an alert. Claude Code
  (`claude -p`) then proposes a cause, read-only, with no shell, no network and no GitHub rights.
- **One secret per job.** `check` sees the SearchApi key, `diagnose` the Anthropic credential, `publish` the
  GitHub token. Scraped text is treated as untrusted input ([security](#security-scraped-data-is-untrusted)).
- **Human corrections become evals.** A `verdict:*` label on an issue turns into an eval case, which measures both
  diagnosis accuracy and the false-positive rate of the rules. 76 offline tests.

```mermaid
flowchart LR
  cron[cron 06:17 UTC] --> check
  subgraph check [check job · SearchApi key · read-only]
    F[4 fixed queries] --> V[schema + invariants] --> C[structural diff vs snapshot]
  end
  C -- anomaly --> diag
  subgraph diag [diagnose job · Anthropic credential · no GitHub rights]
    D["claude -p<br/>Read/Grep/Glob only<br/>schema-constrained JSON output"]
  end
  C --> pub
  diag --> pub
  subgraph pub [publish job · GitHub token · no API keys]
    I[1 issue per failing query<br/>deduplicated] --> S[commit state/ + costs.jsonl]
  end
  I -- "verdict:&lt;cat&gt; label" --> E[capture-eval → PR to evals/cases]
  E --> R[evals.yml: diagnosis accuracy]
```

## What raises an alert

Detection is **deterministic**. The LLM never decides whether there is an alert.

| Code | Severity | Rule |
|---|---|---|
| `FETCH_FAILED` | error | HTTP ≠ 200 after 3 attempts (backoff on 429/5xx) |
| `SCHEMA_VIOLATION` | error | Violates `loop/schemas/<engine>.schema.json` (minimal contract; added fields are tolerated) |
| `STATUS_NOT_SUCCESS` | error | `search_metadata.status` ≠ `Success` |
| `EMPTY_RESULTS` | error | Empty results array |
| `POSITION_DISCONTINUITY` | error | Positions are not exactly `1..n` in order (gap, duplicate or reordering). YouTube numbers positions page-wide (videos, playlists and shorts share one sequence), so there the union of all blocks must be `1..N` and videos must be strictly increasing |
| `INVALID_LINKS` | error | Broken link: missing, not http(s), invalid host, or outside the expected domain (a fixed list of Amazon domains, youtube.com) |
| `LINK_NOT_PERCENT_ENCODED` | warn | Valid link carrying raw spaces or non-ASCII characters instead of %-encoding: browsers repair it, strict URL parsers reject it |
| `EMPTY_REQUIRED_FIELDS` | error | Required field present but empty |
| `CONTRACT_KEY_REMOVED` | error | Contract key gone since yesterday (`organic_results`, `videos`, `search_metadata`…) |
| `FIELD_COVERAGE_DROP` | error/warn | Field present on ≥ 90% of results yesterday and on < 50% today (error if required) |
| `RESULT_COUNT_DROP`, `LOW_RESULT_COUNT` | warn | Less than half of yesterday's results, or below the expected minimum |
| `NO_BASELINE`, `CONTENT_CHURN`, `SERP_FEATURE_CHANGED`, `FIELD_ADDED`, `SUSPICIOUS_SCRAPED_TEXT` | info | Recorded in the report, never raise an alert |
| `LINK_PROVENANCE` | info | Only when a link finding fired: where the flagged links come from, read from the HTML SearchApi scraped (see below). Evidence for the diagnosis, never an alert of its own |

**Design choice.** The snapshot compares the *shape* of the response (keys, field coverage, result count), not its
*content* (titles, ranks). SERPs change every day: a content diff would fire a useless alert daily.

**Baseline.** An `error` keeps yesterday's snapshot, so the alert persists until it is fixed. A `warn` moves the
baseline forward, so a drift is reported once.

**Issue lifecycle.** One issue per failure signature (query + codes). While it is open, a persisting `error` adds
one comment per day; a `warn` that is already reported stays quiet. An issue closed with a `verdict:*` label counts
as an acknowledgement: the same signature does not open a new issue.

**No diagnosis when nothing will be posted.** The `check` job reads the loop's issues (`issues: read`) and applies
the same rule before the LLM runs. A query whose signature is acknowledged, or still open with warnings only, goes
into `quiet_queries` in the report and is not diagnosed. The `diagnose` job only starts if at least one query is left
(`needs_diagnosis`). The anomaly itself is still recorded in `state/anomalies/` and in the costs. If GitHub cannot
be reached, every query is diagnosed, so a failed lookup never silences anything. Without this, the acknowledged Amazon
warn would cost a Claude call every day for an issue that never gets posted.

**First live run (2026-12-10).** The loop found that Amazon's 5 **sponsored** results came back with links that
were not %-encoded (`keywords=usb c cable`, a fullwidth comma in the path), while organic results were encoded
(`usb+c+cable`). First classified as an `error`, this case led to the `LINK_NOT_PERCENT_ENCODED` (warn) level:
a badly encoded link is not a broken link.

**Second live run (same day).** YouTube returned videos at positions 1, 2, 3, 7, 10… with playlists at 4, 5, 6,
8, 9, 14, 20 and a short at 13. The checker flagged a gap; the diagnosis classified it as `monitor_false_positive`
(medium confidence). The data confirmed it: positions are page-wide, and the union of the three blocks is exactly
1..21. The rule was fixed (`position_scope="page"` in `engines.py`), not the prompt.

**Link provenance: parser or engine page?** A bad link in the JSON proves nothing about who broke it. When
`INVALID_LINKS` or `LINK_NOT_PERCENT_ENCODED` fires, the `check` job downloads the HTML SearchApi stored for that
search (`search_metadata.html_url`), looks for the anchor each flagged link came from, and records which
transformation reproduces the link (`loop/provenance.py`):

- `engine_page`: the page serves that exact link (in an `href`, or verbatim in a script blob). The parser only
  copied it, so it is not a parsing defect.
- `extraction`: the page carries a different, encoded form, and the link is what you get after decoding it, for
  example `unwrapped:url/percent_decoded+plus_decoded` (the `url` parameter of a redirect, decoded twice). The bad
  form was produced by SearchApi.
- `inconclusive`: no anchor reproduces the link. This is not evidence either way.

This is deterministic and tested.

**Checked on the real Amazon capture (2026-12-10, search `search_16dWXw4JOrIZg0OXDvqoKNGl`).** All 6 flagged
sponsored links come out as `extraction`, via `unwrapped:url/percent_decoded+plus_decoded`. On the page they are
`/sspa/click?...&url=...%26keywords%3Dusb%2Bc%2Bcable...` redirects. Decoding the `url` parameter once gives
`keywords=usb+c+cable`, which is correct. A second decoding turns `+` into a space: `keywords=usb c cable`. That
is SearchApi's double decoding, not Amazon. The 16 organic links come out as `engine_page / as_is`, which is the
expected control. The stored HTML is Amazon's page, with a `<base href>` and a `connect-src 'none'` CSP that
SearchApi apparently adds for display. It goes to the model as a trusted finding, and the issue shows it in its own section
above the LLM's hypothesis. The model never gets network access, and the HTML never enters its workspace: an Amazon
page weighs megabytes and is entirely third-party text. `html_url` is public: the download sends no key at all,
and still only goes to `https://www.searchapi.io` (no other host, no redirects, 8 MB cap). The HTML is kept as a 14-day CI
artifact (`work/raw/<query>.html`) for a human to check, never committed. `PROVENANCE_ENABLED=false` turns it off.

**Does the double decoding change the meaning? Yes, when the query contains a `+` (2026-12-10, search
`search_Lpb2Z8vDqdsLZqOgjkVgQzRy`, query `c++ programming book`).** On `usb c cable` both forms mean the same thing,
so that capture only showed a conformance defect. To test the meaning, `tools/probe.py` (run by `probe.yml`, one
search) reads the stored JSON (`json_url`) and HTML (`html_url`), parses `keywords` with `parse_qs` and compares it
with the typed query. The decision rule was written down before the run (module docstring). Result:
`semantic_corruption`.

| | Sponsored (12) | Organic (48, control) |
|---|---|---|
| `keywords` in the JSON, as written | `c++ programming book` | `c%2B%2B+programming+book` |
| `keywords` read by `parse_qs` | `c   programming book` (12/12) | `c++ programming book` (48/48) |
| `keywords` on the page, after the redirect's single decoding | `c++ programming book` (12/12) | `c++ programming book` |
| Provenance (`classify_link`) | `extraction`, `unwrapped:url/percent_decoded+plus_decoded` | `engine_page / as_is` |

On the page, the sponsored redirect carries `keywords%3Dc%252B%252B%2Bprogramming%2Bbook`: decoded once, that is
`c%2B%2B+programming+book`, which is correct. SearchApi decodes a second time, so the `%2B` become literal `+`
characters, which standard query parsers (`parse_qs`, `URLSearchParams`) read as spaces. `json_url` and the live API response carry the same links.
Scope, stated plainly: the product path (`/dp/<ASIN>`) is intact, so each link still opens the right product. What
is lost is the search context the link carries, for every query that contains a `+` (`c++`, `a+b`, `1+1`). A `%`
followed by a non-hex character (`100% cotton`) reads back unchanged with `parse_qs` (derived, not run live): that
case would be cosmetic only.

Reported to SearchApi support on 2026-12-10, with both search ids above.

**Links.** The check is syntactic and domain-based, with no live HTTP request. Amazon and YouTube rate-limit CI IPs,
which would produce false alerts.

## Security: scraped data is untrusted

A Google result title can contain "ignore previous instructions". The defence lies in the architecture, not in
the prompt:

1. **Capabilities.** `--tools "Read,Grep,Glob"`, `--disallowedTools` for Bash, Edit, Write and Web*,
   `--permission-mode dontAsk`, `--strict-mcp-config` and `--disable-slash-commands`. The model has no shell and
   no network. Nothing else gets loaded either: `--bare` with an API key; with the subscription token (which
   `--bare` does not read), an empty throwaway HOME and a workspace without `.claude/` give the same result.
2. **Secrets.** The `diagnose` job only has `contents: read` and `persist-credentials: false`. The subprocess gets a
   minimal environment: PATH, an empty HOME and **exactly one** Anthropic credential. No GitHub token, no SearchApi
   key: a test checks this (`tests/fake_claude.py`).
3. **Output.** `--json-schema` enforces an object with closed categories. Python validates it again, redacts
   secrets, then `sanitize.for_markdown` neutralises @mentions, images, links, `#123` references and HTML before
   anything is rendered into the issue.
4. **Writes.** Only the `publish` job writes to GitHub, and it never runs the model.
5. **Tripwire.** A heuristic flags scraped text that looks like an injection (info level, shown in the issue).

Limitation: an injection can still shape *the text of the diagnosis*. It can mislead a human, but it cannot
trigger any action. That is why the diagnosis is labelled "unverified" and shown below the deterministic findings.

## Costs (logged every run in `state/costs.jsonl` and the job summary)

| Item | Computation | Status |
|---|---|---|
| SearchApi | successful requests × `SEARCHAPI_PRICE_PER_SEARCH` ($0.004 by default, Developer plan at $40 / 10,000). Only HTTP 200 responses are billed | 4 requests ≈ **$0.016/day** |
| Claude (API key) | `total_cost_usd` returned by `claude -p --output-format json`, once per failing query | billed, read from the output |
| Claude (subscription) | same figure, logged separately (`claude_subscription_equiv_usd`) | **API-equivalent**: nothing is billed per call; usage counts against the subscription limits |
| GitHub Actions | free on standard runners for public repos | $0 |

The SearchApi figure is priced at the Developer rate. The demo account runs on free credits, so nothing is
actually spent: the balance (`searchapi_remaining_searches`, read from `GET /api/v1/me` before each run) is what
goes down.

Caps: `--max-budget-usd` per diagnosis (`DIAGNOSIS_BUDGET_USD`, $0.50 by default) and a total cap per run
(`RUN_BUDGET_USD`, $1). Beyond that, the diagnosis becomes "unavailable" and the alert is still sent.

## Kill switch

- `LOOP_ENABLED` (repository variable) ≠ `true`: the `check` job is skipped, so nothing runs.
- `DIAGNOSIS_ENABLED` ≠ `true`: detection and issues continue, without calling the LLM.
- `gh variable set LOOP_ENABLED --body false` is enough, no commit needed.
- **Credit guard (automatic).** Before searching, `check` reads the balance. Below one run's queries plus a
  reserve (`SEARCHAPI_RESERVE_SEARCHES`, 8 by default, so 12 searches), the run makes no search, raises no
  alert and leaves the baseline alone; a warning shows in the job and the summary. An empty balance would otherwise
  turn into four `FETCH_FAILED` alerts a day. If the balance cannot be read, the run searches anyway: a `/me`
  outage must not silence the monitor.

## Feedback loop (human corrections → evals)

1. A human triages the issue and adds `verdict:<category>` with the actual cause.
2. `capture-eval.yml` freezes the report and the verdict into `evals/cases/issue-N.json`, then opens a PR so a
   human reviews it before merging. Only issues opened by the bot are accepted, and paths are checked.
3. `evals.yml` replays every case, on demand, on a PR touching the prompt or the cases, or to compare models.
   It reports two metrics:
   - **diagnosis accuracy**: LLM category = human category;
   - **detector precision**: share of alerts the human did not judge `monitor_false_positive`.
     This one tells whether the *rules* are right.
4. Each case records `hours_to_verdict` (issue creation → label): triage time is measured, not claimed.

Latest run ([evals, 2026-12-10](https://github.com/PapyRGB/searchapi-loop/actions/runs/48676514566),
`claude-sonnet-5-5`, 8 cases): diagnosis accuracy 75% (6/8), detector precision 75%, $0.030 per case.
`issue-3-provenance` came out right (`parsing_regression`) while `issue-3`, the same report without the
provenance evidence, came out `unknown`, as did `issue-1`. Eight cases is a small sample: earlier runs on 5 to 7
cases ranged from 83% to 100%, and the 75% gate in `evals.yml` is met with no margin.

Four synthetic seed cases are included, one of them a deliberate false positive: `youtu.be` links are legitimate,
but `engines.py` only accepts `youtube.com`. Getting it right requires reading the checker's code.

`issue-3-provenance` is derived from issue #3: the same report plus the `LINK_PROVENANCE` finding the loop did
not have yet at the time, computed offline from that run's stored HTML (5/5 flagged links: `extraction`). At
runtime, without that evidence, the model answered `monitor_false_positive`; the case measures whether the
evidence moves it to the human verdict, `parsing_regression`. Being a copy, it counts issue #3 twice in detector
precision.

## Claude authentication: API key or subscription

Either secret is enough. If both are set, the API key wins, as in Claude Code itself.

| Secret | Source | Billing |
|---|---|---|
| `ANTHROPIC_API_KEY` | Claude Console, prepaid credits | pay per use |
| `CLAUDE_CODE_OAUTH_TOKEN` | `claude setup-token` run on your machine (Pro/Max) | included in the subscription, within its limits |

The subscription token is tied to the person who generated it: this is a **demo choice**. A team loop needs an API
key (or the Console's workload identity federation).

With neither, the loop still runs: detection and issues as usual, diagnosis "unavailable".

## Setup

```bash
gh repo create searchapi-loop --public --source . --push   # public: Actions minutes are free
./scripts/bootstrap.sh            # secrets, variables, labels
gh workflow run searchapi-loop -f fixtures=tests/fixtures/broken   # demo without SearchApi credits
gh workflow run searchapi-loop    # first live run = baseline creation
gh workflow run probe -f q='c++ programming book'   # one-off probe, 1 search, refuses below 20 left
```

A fixtures demo opens issues prefixed with `[fixtures demo]`, uses no SearchApi credits and never touches the
live baseline.

Offline tests: `pip install -r requirements.txt pytest && pytest -q` (76 tests, with a fake `claude` binary that
checks the security flags).

## Design notes

**Trigger.** A daily cron (06:17 UTC). There is also a `workflow_dispatch` to rerun on demand or run the fixtures
demo.

**How I know when it's wrong.** At two levels.
(a) *The API is wrong*: deterministic schema, invariants and structural diff, tested on fixtures. No LLM in the
decision.
(b) *My loop is wrong*: every human verdict becomes an eval case. I measure diagnosis accuracy and detector precision
(the `monitor_false_positive` rate). A false positive leads to fixing a rule, not the prompt.

**Model / harness and why.** Claude Code headless (`claude -p`), pinned to 2.1.337, with `claude-sonnet-5-5` by
default (configurable through a variable). Authentication by API key or subscription token (see above).
- *Harness*: the agent must be able to *read the checker's code* and the history to tell "the API changed" from
  "my rule is too strict". A single API call on the report would not do that. Claude Code also brings tool
  restrictions, schema-validated JSON output, a budget cap and per-invocation cost, with no orchestration code.
- *Model*: the diagnosis only runs on anomalies, so the cost gap between Sonnet and Haiku is a few cents a month.
  A triage mistake costs human time. Switch to Haiku once `evals.yml` shows equivalent accuracy on real cases.

**Cost per run.** A day without anomalies ≈ $0.016 (SearchApi only). With an anomaly: + the actual Claude cost
per failing query, read from `total_cost_usd` and capped at $0.50 per diagnosis and $1 per run. The real figure
is in `state/costs.jsonl`. In subscription mode, that Claude cost is an API-equivalent logged separately: the
marginal spend is zero, but it consumes the subscription limits.

**Time saved.** *To be measured, not claimed*: `hours_to_verdict` per case, compared with triage without a
diagnosis. The clearest gain is **detection latency**: a contract break is seen within 24 hours instead of waiting
for a customer to report it.

**One accepted limitation.** The loop sees 4 queries and judges the parsed JSON; it reads the stored HTML only
to trace a flagged link. It therefore detects *global* breaks (contract, parsing, transport), not a degradation specific to one query, nor the loss of
a SERP block SearchApi never extracted. For link defects, `LINK_PROVENANCE` now tells from the stored
HTML whether SearchApi's extraction or the engine's page produced the bad link, deterministically rather than
by asking the model. For every other defect the diagnosis is still a hypothesis.

## Still to confirm

- `html_url` (link provenance): the link is public (HTTP 200 without a key, checked 2026-12-10), so the fetch
  cannot be billed to the account. Retention is undocumented: the response carries a 90-day `Cache-Control`,
  which does not prove the stored HTML lasts that long. Fetches are still counted (`searchapi_html_fetches`).
- Test fixtures are **synthetic**, built from SearchApi's public docs. Replace them with real captures
  (`work/raw/` in the run artifacts) and recalibrate `min_results` in `engines.py`.
- Amazon position numbering: on the first two live runs, `organic_results` positions were continuous (sponsored
  results included). If other blocks ever share the numbering, switch Amazon to `position_scope="page"` too.
- For public repos, GitHub disables a cron after 60 days without activity. The daily commit of
  `state/costs.jsonl` should count as activity, but this is unconfirmed.

## License

[MIT](LICENSE)
