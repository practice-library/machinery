# machinery

Shared automation for the practice library: fact refresh and verification, run on public Actions.

## fact-refresh

Keeps the facts in [practice-library/graphs](https://github.com/practice-library/graphs) honest without anyone fetching by hand. It has two halves, as `spec/README.md` of that repository lays out:

- **The refresh** (`.github/workflows/fact-refresh.yml`), weekly and on demand. It checks out the graphs repository (input `ref`: a branch, tag or commit; `main` on the schedule), re-reads the source of every due fact, and uploads one report per graph it read a host for, `<domain>/<vendor>.json`, as the artifact `refresh-report`. A graph with nothing due, or that the run-wide cap did not reach, gets no report and is named in the step summary. Each report is validated against `spec/refresh-report/schema.json` of the same checkout before upload. The workflow holds no secret and pushes nothing.
- **The opener** (`bin/fact-refresh open`), run by a maintainer as the organisation's app. It reads reports and opens pull requests and issues in the graphs repository. It never fetches a source and never merges.

Nothing here names a vendor, a host or a fact. Graphs are every `<domain>/<vendor>` whose `check.json` names `graph/nodes`; hosts, caps, the user agent and the issue threshold come from `policy/sources.json` of the checkout.

### What the refresh does

For each graph, facts are due when their `measuredAt` is at least the host's `minIntervalDays` old, oldest first. Then:

1. **robots.txt first.** It reads robots.txt of every host it would fetch from (RFC 9309: our product token's group, or `*`; `*` and `$` in patterns; the longest rule wins). If a rule disallows a path it would fetch, or robots.txt answers 5xx, 429 or nothing, or is longer than the host's `maxBytes` (a later rule could be cut off), the graph's run is `aborted` before any page is read. A 4xx is `absent`.
2. **Only listed hosts.** A source whose host is not listed for the graph's vendor is reported and never fetched. A source the report's url definition rejects (a port, userinfo, upper case, a trailing newline, more than 2000 characters) is never fetched either. The report's schema would reject it, so it is left out of the report and listed in the run's summary under "Left out of the reports". Redirects are followed only to listed hosts whose robots.txt was read and allows the target.
3. **Paced and capped.** Requests are sequential, so there is one connection per host. Two requests to one host are at least 2 seconds apart (`--pace`), and every request sends the listed user agent. The run-wide `maxRequestsPerRun` (robots.txt included, shared by every graph) and each host's own cap, `maxBytes` and `timeoutSeconds` apply. `timeoutSeconds` is a total wall-clock budget per request: every read of the status line, the headers and the body waits at most for the time left, so a server dripping header lines or bytes cannot stretch it. Connecting and the TLS handshake keep the per-operation timeout. A 2xx body that ends before its `Content-Length` is a cut-off page: `unreachable`, never `changed`. `Content-Length` may be repeated or a comma-separated list when every member is the same number (`5, 5`, `05`); on a 2xx, members that disagree, or one that is not plain ASCII digits, are `unreachable` too, rather than a reason to skip the check. Numbers are compared as digit strings, so no length of header can crash the run. Exempt from the check: any status other than 2xx (its body is returned as it is), 204 and 205 (no content by definition), a chunked body (`Transfer-Encoding` exactly `chunked`, as http.client decides; read by its chunks, whatever `Content-Length` says), and a body longer than `maxBytes` (we cut it ourselves; it is reported as larger than `maxBytes`). Facts sharing a source share one request. Facts not reached wait for the next run.
4. **429 and 503.** When `Retry-After` is at most `retryAfterMaxSeconds`, the run waits and retries once. Otherwise, or when the retry fails, the host is stopped for the run and its remaining facts are `unreadable`.
5. **Outcomes.** The quote is matched exactly in the page's visible text, with whitespace runs collapsed, and only as a whole. A letter or digit at either edge of the quote must not continue into the page text, so `$10` is not found in `$100` and `000 per month` is not found in `1,000 per month`. A quote stored as a markdown table row (`| a | b |`) never appears in a page's text, so it is matched as consecutive whole cells of one table row instead. The outcome is `unchanged` when the quote is there, `changed` when the page was read and it is not, and `unreadable` otherwise. An empty or blank stored quote is `unreadable`. A 429 or 5xx is never a verdict. A host with format `pdf` must answer `application/pdf` (or no content type), and its page text is the text pypdf extracts from the PDF. Extraction can split a word (`CERT -In`), so a quote for a PDF page is copied from the extracted text. An encrypted, cut-off or malformed PDF (the body must end with `%%EOF`), one with no text layer, and a quote stored as table cells on a PDF page are `unreadable`. A PDF that is only partly text (one scanned page among others) can still give `changed` for a quote on the scanned page. A pypdf version bump can change extracted text, so it is reviewed as a change of behaviour, not a routine bump. The sources contract allowing `pdf` is practice-library/.github#46.
For `format: json`, text quotes also match decoded string values, including escaped line breaks, quotes and backslashes. Each value is searched separately; a quote cannot join two values or a key and value. Quotes recorded against the raw response still match, and the report hash still covers the normalised raw text. A JSON source that cannot be parsed, has duplicate keys or uses non-JSON constants such as `NaN` is `unreadable`.

6. **Distrusted hosts.** When at least two pages from one host were read and none of their quotes was found, the host is most likely serving a challenge or error page. Its facts become `unreadable` (`blocked:`) rather than one `changed` pull request each.

`reason` starts with a finer category:

| `reason` prefix | outcome | meaning |
|---|---|---|
| `quote-moved:` | unchanged | the source redirects; the quote is on the page it ends at |
| `quote-gone:` | changed | the page was read; the quote is not in its text |
| `unreachable:` | unreadable | HTTP error, 429/503, timeout or network error |
| `blocked:` | unreadable, or `aborted` | host not listed, redirect off the list, robots.txt disallows, or no quote found on any page of the host |
| `unreadable:` | unreadable | larger than `maxBytes`, not text, or the stored quote is empty |

With the same checkout and the same responses the report is the same, byte for byte (results sorted by node).

**Re-reading every fact once.** `refresh --ignore-interval` makes every fact due whatever its host's `minIntervalDays`, for example to check a graph that was just built. Nothing else changes: the run-wide and per-host request caps, robots.txt, the pace between requests and the refusal of unlisted or non-https sources all apply as above, so facts the caps do not reach still wait for the next run. To run it from Actions, dispatch the workflow with the boolean input `ignore-interval` ticked (default false); the scheduled run never passes it. The refresh-report schema has no place for run options, so the report does not record it; the run's step summary starts with a `Run option: --ignore-interval` line instead. The plugin's `plan` takes the same option as the optional input field `ignoreInterval` (false when absent).

### Running the opener

As the organisation's app, with `GH_TOKEN` set to an installation token, from a clone of this repository:

```sh
bin/fact-refresh download --runs-repo practice-library/machinery --out reports
bin/fact-refresh open --reports reports --graphs ../graphs --graphs-repo practice-library/graphs --dry-run
bin/fact-refresh open --reports reports --graphs ../graphs --graphs-repo practice-library/graphs
```

`--graphs` is a local clone of the graphs repository; the opener fetches its `main` and only reads from it. It needs the [sourcemeta `jsonschema`](https://github.com/sourcemeta/jsonschema) CLI on `PATH` (or `FACTREFRESH_JSONSCHEMA`). It refuses a report that does not match `spec/refresh-report` on `main`, or whose commit is not on `main`. Then, from the newest report of each graph:

- **`unchanged`**: one pull request bumping `measuredAt` and `attrs.fetched_at` of those facts, and only those two lines. That is the one kind the graphs repository's `bump-only` check lets auto-merge. A fact edited on `main` since the report's commit is left out, and `fetched_at` never goes backwards. The body lists each fact with its old and new `fetched_at`.
- **`changed`**: one pull request per fact, adding a line to `<domain>/<vendor>/CHANGES.md` and not touching the node, so a maintainer reviews it.
- **`unreadable`**: an issue labelled `unreadable-source` once the fact is unreadable in each of the last `unreadableRunsBeforeIssue` reports; if one is already open, it gets a comment instead.
- **`aborted`**: an issue labelled `robots` naming the host and the reason; if one is already open, it gets a comment instead.

At most three `fact-refresh/` pull requests are open at once; the rest wait for a later run. Report text (reasons, URLs, hosts) is fenced in code spans in every body, and any other `@` is escaped, so no body mentions anyone.

Reruns do not duplicate anything. A branch is named after the run (`fact-refresh/<domain>-<vendor>/bump-<run>`, `.../changed-<node>-<run>`). No pull request is opened while one for the same graph's bump, or the same fact, is open, or once one was opened from that branch. An issue gets at most one comment per run.

### The schedule

GitHub disables the schedule of a public repository after 60 days without activity. Each scheduled run has a `heartbeat` job that re-enables its own workflow through the API, with the run's own token and `actions: write`. GitHub does not document whether that call resets the inactivity timer, so `download` also warns when no run has succeeded in 14 days.

## Contract v0: the job as a plugin

The same job also runs as a plugin of the machinery contract (`contract/README.md`): `bin/fact-refresh-plugin` takes one JSON request on stdin and writes one JSON envelope on stdout. It answers `describe`, `plan` (a graph to one work unit per source host, with the request cap split between them), `run-unit` (one host's facts to a partial result) and `merge` (the partial results to one refresh report). `conformance/` is the black-box suite every plugin must pass; CI runs it against this one. The scheduled workflow above still runs the job in one process. The next step is the gateway: a reusable workflow in practice-library/.github that runs `plan`, one `run-unit` job per host (at most 3 at once), and `merge`.

## Development

```sh
python3 -m pip install --require-hashes --only-binary :all: -r requirements.txt   # pypdf, for format pdf
python3 -m unittest discover -s tests -t .   # no network: tests/__init__.py refuses every connection
python3 tests/guards.py                      # removes each guard in turn; its test must then fail
```

Python 3.10 or later. The one dependency is pypdf, pinned by hash in `requirements.txt` and used only for hosts with format `pdf`. HTTP responses are recorded under `tests/fixtures/http`, against example hosts. `tests/fixtures/graphs` is a small graphs checkout. Its `spec/refresh-report/schema.json` is a copy of `spec/refresh-report/schema.json` from practice-library/.github at the commit in `contract/pins.json`; CI checks that it is identical to that pinned file, and validates the recorded report `tests/fixtures/expect/vendors-example.json` against it. The live workflow validates every report against the schema of the checkout it read.

## Checks

`.github/workflows/checks.yml` runs `unit`, `conformance` and `proto` (buf format, lint and build of `proto/`, with buf fetched and pinned by sha256, `proto/check.jq` on the built image, and the generated code in `gen/` regenerated and compared, built, and packaged as a reproducible wheel; see `gen/README.md`), `js` (`lib/js/quote-one-line.mjs` against `conformance/quote-one-line.json` and every code point's category on a pinned Node, its guard rows, and the sha256 in `lib/js/README.md`), the organisation's `schema-check` (the contract schemas against 2020-12, and the recorded report against the report schema), `leak-scan` and the four review guards (`denylist`, `removed-paths`, `release-note`, `schema-loosening`), and ends in the `gate` that the ruleset requires (`gate / gate`). The reusable workflows come from practice-library/.github at release v4.0.1, pinned by full commit; `.github/denylist.json` is the organisation's list, copied from practice-library/.github at that release. `.github/required-checks.json` lists exactly the gate's needs. Every path is owned by the maintainers (`.github/CODEOWNERS`), so every pull request needs a maintainer's review.
