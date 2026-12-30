# Sapling Python Client

Use the [Sapling API](https://sapling.ai/docs/) from Python or the command line.
[Try the detector tools without a key](#quickstart).
For larger workloads, [plan jobs offline](#plan-large-detector-datasets-offline)
or [submit and resume a bulk job](#submit-and-resume-a-bulk-detection-job).

**The free API trial includes Edits but excludes AI Detector and Plagiarism.**
Both require [paid API access](https://sapling.ai/docs/api/pricing/) even for
testing. You can still list detector models and validate a dataset without a key.

## Installation

Install the `sapling-py` package from PyPI with
[pip](https://pip.pypa.io/en/stable/installation/):

```sh
python -m pip install sapling-py
```

Or add it to a [uv](https://docs.astral.sh/uv/) project:

```sh
uv add sapling-py
```

## Documentation
Documentation for the client is available at [Read the Docs](https://sapling.readthedocs.io/) and
documentation for the HTTP API is available at [Sapling.ai](https://sapling.ai/docs).

## Quickstart

### Try AI detector tools without a key

`sapling models --json` reads the public model catalog over the network.
It sends no API key or document. The second example checks a dataset
entirely offline. Run these commands in an empty directory.

```sh
sapling models --json
printf '%s\n' '{"text":"A sample sentence."}' > example.jsonl
sapling eval-detect example.jsonl --dry-run --json
```

The dry run reports one row and one planned batch. Neither command scores
the sample or incurs a charge.

### Use a private key on your server

[Register](https://sapling.ai/user/register) and create a private key in
[API settings](https://sapling.ai/api_settings) if you need one. Set
`SAPLING_API_KEY` through your server's secret manager. For a Bash session,
read it without displaying the key or saving it in shell history.

```bash
read -rsp "Private API key: " SAPLING_API_KEY && export SAPLING_API_KEY
```

### Check a document with paid API access

The hosted free trial excludes AI Detector and Plagiarism, even for testing.
To use AI Detector,
[add prepaid credits](https://sapling.ai/api_settings?tool=detector&input=text&tab=billing#billing)
or [subscribe](https://sapling.ai/api-checkout). If you already
have a valid, unexpired key for that account, keep using it.

The next command sends one UTF-8 document for [paid scoring](https://sapling.ai/docs/api/pricing/).
With `--zero-retention`, repeat checks can incur another charge.

```sh
sapling detect --file draft.txt --zero-retention
```

Use results to guide human review. A score cannot establish authorship.
Keep `detect --json` output private because it can include the original text.

If `detect` or `eval-detect` exits 1 with HTTP 402, check the code before retrying.
`payment_required` means the hosted trial excludes this request.
For `monthly_billing_limit` or `credits_depleted`, review the limit or balance in
[Billing](https://sapling.ai/api_settings?tool=detector&input=text&tab=billing#billing).
A key past its selected
[expiration date](https://sapling.ai/docs/api/api-access/#key-expiration)
returns HTTP 401 and needs replacement.

### Try Edits on the free trial

```python
import os

from sapling import SaplingClient

client = SaplingClient(api_key=os.environ['SAPLING_API_KEY'])
edits = client.edits('Lets get started!', session_id='test_session')['edits']
```

A suggested correction looks like this.

```json
[{
  "id": "aa5ee291-a073-5146-8ebc-c9c899d01278",
  "sentence": "Lets get started!",
  "sentence_start": 0,
  "start": 0,
  "end": 4,
  "replacement": "Let's",
  "error_type": "R:OTHER",
  "general_error_type": "Other"
}]
```

### Review team terminology

Use `include_banned_phrases=True` to include banned phrases in the same
[edits request](https://sapling.ai/docs/api/edits-overview/). The returned
`style_rule` identifies the rule type and its team or personal source.

```python
result = client.edits('Guaranteed delivery tomorrow.', include_banned_phrases=True)
for edit in result['edits']:
    if edit['replacement'] is None:
        print('Flag for review', edit['style_rule']['source'])
```

Leave banned phrases unchanged. Only an empty string means deletion.

For editorial guidelines, manage [saved rulesets](https://sapling.ai/docs/api/styleguide/#saved-rulesets)
with a private key. Saving replaces all rules under the same case-insensitive name.
Team keys share the ruleset across the team.

```python
name = 'Editorial example'
saved = client.styleguide_rulesets()['rulesets']
if not any(item['name'].casefold() == name.casefold() for item in saved):
    client.save_styleguide_ruleset(name, ['Use active voice', 'Avoid jargon'])
check = client.styleguide('The order was shipped.', ruleset=name)
print(check['compliant'])
```

`client.delete_styleguide_ruleset(name)` removes a ruleset. Listing, saving and
deleting are unbilled. Checking a draft with `styleguide` is billed separately.

### Text analysis and usage

```python
stats = client.statistics('How are you?', lang='auto')
print(stats['words'], stats['reading_time_sec'])
print(client.thesaurus('pet')['synonyms'])

# Today and the six preceding days. Omit both arguments for month to date.
usage = client.api_usage(start_days_back=6, end_days_back=0)
print(usage['total_characters'], usage['by_endpoint'])
```

### Upload a document for AI detection

The [file endpoint](https://sapling.ai/docs/api/detector/#checking-files)
requires paid access. Pass the document's bytes and a filename with the correct
extension. The client sends the basename and never opens a local file. Use a
generic filename to avoid sharing sensitive names.

```python
result = client.file_aidetect(
    document_bytes, 'draft.pdf', zero_retention=True, return_usage=True,
)
source = result.get('source') or {}
if source.get('truncated') is True:
    print('Review the remainder of the document separately.')
```

Uploads support PDF, DOCX, PPTX, ODT, TXT, MD, HTML and HTM up to 30 MiB.
Use documents with selectable text. When present, `source.characters` counts
Unicode code points scored after extraction and normalization. The scoring
limit is 200,000. A false `source.truncated` means the limit did not cut the
text. Extraction can still miss content. Older servers may omit both fields.

Use `version` only with `strict_version=True` to verify a model pin. The client
checks server support before uploading. A shareable report retains text, so
`create_report=True` and `zero_retention=True` cannot be combined. Keep results
private and use them for human review. Repeating a request can incur a charge.

### Monitor throttling

```python
def report(sample):
    print(sample['endpoint'], sample['used'], sample['remaining'], sample['reset_seconds'])

client = SaplingClient(api_key=os.environ['SAPLING_API_KEY'], on_rate_limit=report)
client.statistics('How are you?')
```

The callback runs when a response has valid [rate-limit headers](https://sapling.ai/docs/rate_limits/#rate-limit-headers),
including before a 429 raises `SaplingError`. It receives the endpoint, HTTP `status`,
character `limit`, `remaining`, `used` and seconds until full refill. Repeated requests
can consume capacity even when billing deduplicates them. Capacity refills continuously,
so `used` is a snapshot for this key and endpoint. Never sum these readings to estimate a bill.

Here's some more information on [request options and response structure](https://sapling.ai/docs/api/edits-overview).

## Batch requests

The analysis endpoints — `classify`, `extract`, `ner`, `styleguide`, `inclusive`,
`safety`, `langdetect`, `translate`, `summarize`, `quality` and `aidetect` — also
accept a list of 1-10 texts in
place of a single string. The batch is sent as one request (the same options
apply to every item) and returns `{'results': [...]}` with one
single-response-shaped dict per input, in order:

```python
scores = client.quality(['First draft.', 'Second draft.'], sentence_scores=True)
langs = client.langdetect(['Bonjour le monde', 'Hello world'])
```

## Cleaning text

`clean_text()` cleans text before you store it, index it or send it to an LLM. It removes
invisible characters, normalizes unusual spaces and line endings, folds look-alike letters
and ligatures, and reports each change. It also removes hidden payloads that an LLM reads but
a person can't ("ASCII smuggling" in Unicode tag characters, or bytes in variation selectors
after an emoji) and returns what they said in `hidden_messages`. Treat that text as untrusted.
Unbilled and deterministic.

```python
result = client.clean_text('Pay\u200bPal p\u0430yment', punctuation=True)
print(result['text'], result['counts'], result['hidden_messages'])
```

The options `invisible`, `whitespace`, `homoglyphs` and `ligatures` default to `True`, and
`punctuation` (curly quotes, dashes and the ellipsis to ASCII) defaults to `False`. `start` in
`hidden_messages` is an offset into your input in code points, the same as Python string
indexes. See [Clean Text](https://sapling.ai/docs/api/clean-text/).

## Web plagiarism detection

Check text against the public web for exact copies and lightly edited passages:

```python
report = client.plagiarism(
    article_text,
    exclude_quotes=True,
    exclude_urls=['example.com'],
)
```

## Handling API errors

`SaplingError.code` exposes the API's machine-readable error code when present.
It is `None` for responses without a string code. `SaplingError.status_code` and
`SaplingError.body` still contain the HTTP status and raw response body.
Log the status and a known code only. The exception and its body can contain private input.

## Command-line interface

Installing `sapling-py` installs the `sapling` command, also available as
`python -m sapling`. These examples use `SAPLING_API_KEY` and send text to the API.

```sh
sapling edits "Lets get started!" --auto-apply
sapling pii "Email jane@example.com" --redact --fail-on-pii
sapling chunk --file long-doc.txt --max-length 500
```

Flags like `--fail-above`, `--fail-on-pii`, `--fail-on-edits`, and `--fail-on-plagiarism`
exit with status `2` when triggered, making the CLI easy to wire into CI checks.

### Plan large detector datasets offline

With `sapling-py` 4.20+, check a UTF-8 JSONL file of any number of documents
without a key. Use one object per line with `text` and an optional `id`. Omit
blank lines and keep IDs unique across the entire file. The default command
only prints counts. It writes no files and makes no API requests.

```sh
sapling bulk-detect plan documents.jsonl --json
```

For 1,000 articles of 6,000 Unicode characters each, the result is
`{"total_items": 1000, "total_chars": 6000000, "total_jobs": 7}`.
Six jobs hold 166 articles each and the last holds four. The planner keeps
input order, starting a new job before exceeding 1,000 items or 1,000,000
characters. It rejects a document over 200,000 characters without splitting it.
Counts describe the input. They do not estimate cost.

**To save local copies**, choose a new directory in a trusted, writable parent
on a POSIX filesystem. The planner refuses to overwrite existing paths. It writes
owner-only files and publishes the directory after validating every row.

```sh
sapling bulk-detect plan documents.jsonl --output-dir private-plan
sapling bulk-detect submit private-plan/job-000001.jsonl --dry-run --json
```

Protect the job files, which contain the original text and IDs. The private
`manifest.json` contains counts and a `jobs` list. Each entry gives the
`file`, zero-based `start_index`, `total_items`, `total_chars` and a fresh
`idempotency_key` UUID. The planner reads one row at a time, retaining IDs
for duplicate checks and one manifest entry per saved job. Allow disk space
for another copy of the input. A forced shutdown can leave private staging
files in the parent.

**Only when ready to pay**, submit one reviewed file at a time. Live jobs store
text temporarily. Set `SAPLING_API_KEY` on your server and set
`SAPLING_IDEMPOTENCY_KEY` to the saved UUID for that exact file. Keep the UUID
out of logs. For the first file, run the following command.

```sh
sapling bulk-detect submit private-plan/job-000001.jsonl --live --json
```

Save the returned `bulk_id` with that job. Resume status and results by ID as
shown below. If the receipt is lost, only retry with the same API credential,
saved UUID, file and options while the job exists. Replanning generates new
UUIDs and can cause another paid submission.

Add the job's `start_index` to each result's `index`, including failures.
For example, index 2 in a job starting at 166 maps to row 168 (line 169).
Resume that job with `--offset 3` after processing that row.

### Submit and resume a bulk detection job

Use [asynchronous detection](https://sapling.ai/docs/api/detector/#asynchronous-bulk-ai-detection)
for up to 1,000 text documents, 200,000 characters per item and 1,000,000 in total.
**Live jobs require paid access and temporarily store text.** For zero retention,
use synchronous `client.aidetect(..., zero_retention=True)`.

In `sapling-py` 4.19+, validate a UTF-8 JSONL file locally without a key.
Use one object per line with `text` and an optional unique `id` of 1–128 characters.
Choose opaque IDs. Preserve the original file and order so you can match results.
Try this in an empty directory.

```sh
printf '%s\n' '{"id":"doc-1","text":"A sample document."}' > documents.jsonl
sapling bulk-detect submit documents.jsonl --dry-run --json
```

The CLI defaults to this offline check. Review the item and character counts.
Use your real input when ready to pay for scoring.
Before a paid submission, set `SAPLING_API_KEY` on your server. Generate a UUID
once and save it with your input and options as `SAPLING_IDEMPOTENCY_KEY`. Keep
it separate from your API credential. Submit once and save the returned `bulk_id`.

```sh
sapling bulk-detect submit documents.jsonl --live --json
```

Set `BULK_ID` to the saved UUID from the receipt. After a timeout, restart
from the status check. These commands only read the existing job.

```sh
sapling bulk-detect status "$BULK_ID" --wait 300 --json
sapling bulk-detect results "$BULK_ID" --page-size 100 --offset 0
```

Results stream as JSONL in input order. Match each row by its zero-based `index`,
including failures. Resume with `--offset` set to the next unprocessed index.
The CLI omits IDs, text and raw errors. It withholds scores when language,
confidence or verdict information is missing or unsuitable. Use results for human
review, including mixed verdicts. A score cannot establish authorship.

A job summary exits 2 for a partial or failed job. Results exit 2 if the rows
read include failures. Exit 1 means the command could not finish. Previously
emitted rows remain available. Without `--wait`, status reports one snapshot.

In Python, save the job ID before polling. Keep raw responses private. The SDK
preserves the original IDs, detailed results and item errors.

```python
import json
import os
from sapling import SaplingClient

client = SaplingClient(os.environ['SAPLING_API_KEY'])
with open('documents.jsonl', encoding='utf-8') as source:
    items = [json.loads(line) for line in source]
job = client.aidetect_bulk(
    items, idempotency_key=os.environ['SAPLING_IDEMPOTENCY_KEY'],
)
bulk_id = job['bulk_id']  # Save this with the input records before waiting.
```

```python
status = client.wait_for_aidetect_bulk(bulk_id, timeout=300, poll_interval=5)
for row in client.iter_aidetect_bulk_results(bulk_id, offset=0, page_size=100):
    print(row['index'], row['status'])
```

For single reads, use `client.aidetect_bulk_status(bulk_id)` and
`client.aidetect_bulk_results(bulk_id, offset=0, limit=100)`. Polling stops
on HTTP errors or raises `TimeoutError` when the wait expires. This also bounds
slow status responses. A blocked GET can finish in the background after timeout.
Resume polling with the saved ID. The job continues on the server.

**If the submit response is lost**, a job may already exist. The client never
retries automatically. While the job exists, repeat the identical keyed request
using the same API credential. A replay returns the original `bulk_id` and
`idempotency_replayed: true`. Changes to the input, order, IDs or options can
return HTTP 409. Changing keys or retrying after purge can start another paid job.
Results expire 48 hours after completion. Stalled jobs can expire after seven days.

The CLI requires a submission key for `--live`. Python also accepts unkeyed
submissions, which have no replay protection. Keyed requests require
`supports_bulk_idempotency: true` in the model catalog. A single catalog GET
also checks strict support if you set `version` and `strict_version=True`
(`--model-version` and `--strict-version`). On resumed reads, pass
`expected_version` or `--expected-version` to check a known pin even when
a page omits pin metadata. A failed row has no score to verify.

### Validate a detector dataset offline

Run `sapling eval-detect dataset.jsonl --dry-run --json` before a paid evaluation.
No API key or network is needed, even with a strict version. Use one JSON object
per line or a UTF-8 `.csv` file with a header. Supply nonblank `text` and an
optional `label` (`ai`, `human`, or blank for unlabeled). To change the column
names, use `--text-col` and `--label-col`. Select a smaller run with `--limit`.

```json
{
  "dry_run": true, "count": 3, "labeled": 2, "ai": 1, "human": 1,
  "unlabeled": 1, "total_chars": 840, "batches": 1
}
```

The plan counts trimmed input characters and planned scoring requests without
printing the dataset path or text. Each request fits at most 200,000 characters
and `--batch-size` items (1–10, default 10). Both modes validate all selected
rows and the threshold (0–1, default 0.5) before any API calls. Invalid data
exits 1. A dry run does not check model availability or estimate charges.

### Reproduce a detector evaluation

Omitting `--dry-run` sends your text for [paid scoring](https://sapling.ai/docs/api/pricing/).
Use `--min-words` (1–1000) to request abstention on short or list-like text.
Abstentions are still billed. A failed or incomplete batch stops the run
without a partial report or an automatic retry. Completed requests can still incur charges.

Run `sapling models --json` and look for `supports_strict_version: true`. Choose a
`pinnable` model appropriate for your data and record its exact version alongside
your dataset and threshold. Reuse that value when you repeat the evaluation.

```sh
sapling eval-detect dataset.jsonl --model-version "$MODEL_VERSION" --strict-version --json
```

The same option works with `sapling detect`. In Python, use
`client.aidetect(text, version=model_version, strict_version=True)` for one text
or a batch, or `client.url_aidetect(url, version=model_version, strict_version=True)`.

Strict mode makes one unbilled catalog GET before each scoring request,
including each batch. The dry run counts scoring batches only and makes no
requests. If the catalog omits strict support, the client raises `ValueError`
before submitting that batch. A server that supports strict pins rejects an
unavailable version with `SaplingError.code == 'aidetect_version_unavailable'`.

Wait for a rollout to finish before relying on strict pins. Shared HTTP caches
can serve the hosted catalog for up to five minutes. The client also checks
every returned version and raises `ValueError` on a mismatch. Scoring may
already have incurred a charge. The CLI exits 1 without a partial evaluation.
A pin overrides automatic language routing. Check `language_supported` on each
result. A value of `false` means the pin is unsuitable for the detected language.
Omit strict mode to keep normal routing and fallback behavior.

### Compare input length with submitted usage

Add `--return-usage` to a paid evaluation to compare the local `total_chars`
with the characters the API submitted for metering.

```sh
sapling eval-detect dataset.jsonl --return-usage --json
```

The report sums each scoring response's `usage.characters` once, including
batches. If any count is missing or invalid, the total is `null` in JSON and
`unknown` in text output. A reported zero stays zero. Dry runs omit `usage`
and make no requests. In Python, `client.aidetect(text, return_usage=True)`
returns the same top-level field for one text or a batch.

The API counts distinct texts within a batch and adjusts for Chinese, Japanese
and Korean. The count precedes repeat-request deduplication. For billed totals,
check your receipt or [API reporting](https://sapling.ai/docs/api/api-reporting/#per-request-usage).

### Read the evaluation report

In live JSON, `metrics` uses all labeled scores at or above the threshold as
positive predictions, including abstentions. `eligible_metrics` applies the same
threshold only to labeled rows with a recognized verdict, a detected and supported
language, and `low_confidence: false`. Each block gives its denominator in
`labeled`. Undefined rates are null. Both blocks are omitted without labels.

`review_counts` counts every row, including unlabeled ones, once. The first
applicable status wins, starting with `insufficient_text`, `unsupported_language`,
`low_confidence`, `unknown` (missing or invalid metadata), then `eligible`.
Each row includes `review_status` and the served `version` when recognized.
For a `requested_version`, `version_fallback` is true if a different version
was observed, false if every version matched, and null if unverifiable. The
report includes the dataset path and per-row scores and labels. It omits input
text and raw API messages.

### Review writing in CI

```sh
sapling review --file draft.txt --fail-on-style
sapling review --file draft.txt --ruleset "Editorial example" --fail-on-style --rubric --min-score 4
```

The first command makes one edits request, including banned phrases. The second
adds two [separately billed checks](https://sapling.ai/docs/api/pricing/).
`--ruleset` checks a saved style guide (up to 10,000 characters) and `--rubric`
scores clarity, coherence, correctness and concision (up to 20,000 characters).
Each check receives the original text. The command leaves the file unchanged.

- `--fail-on-style` flags personal and team style edits, bans and saved ruleset violations.
- `--fail-on-edits` flags any edit, including grammar and spelling.
- `--min-score` requires `--rubric` and flags an overall rubric score below the threshold (1–5).

The default output shows counts and requested scores. Use `--json` for full responses
under `grammar`, optional `styleguide` and `quality`, and a `failed_checks` list.
The JSON may contain source text and suggested rewrites. Keep it out of shared logs.
A completed review exits 0 on success or 2 when a check fails. Incomplete checks
and API errors exit 1. Earlier successful calls can still be billed when a later check fails.

## Overview

Try out a [grammar check demo](https://sapling.ai/grammar-check) or an [AI detection demo](https://sapling.ai/ai-content-detector). The [SDK demo](https://sapling.ai/sdk-textarea-demo) shows both running live in a textarea through Sapling's browser SDK.
Compare against grammar checking tools and APIs like Grammarly (Grammerly), LanguageTool, ProWritingAid and Ginger.

Sapling is a toolkit for helping developers build language model-powered applications.
The API provides spelling and grammar checking, autocomplete, tone detection, rephrasing, AI detection
(text and URL), plagiarism and source matching, zero-shot text classification, structured data extraction,
named entity recognition, style guide and inclusive language checking, translation, PII detection
and redaction, content safety scoring, plain-language simplification, SEO analysis, text chunking, and more.

Key Features:
- **60% More Corrections**: Outperforms [competing solutions](https://sapling.ai/comparison/api#sapling) at similar accuracy levels using state-of-the-art generative AI models.
- **Real-Time Performance**: Experience the same low-latency corrections as Sapling's native integrations.
- **Comprehensive Error Detection**: Identifies over 20 error types including prepositions, noun forms, verb tense, with both high-level and fine-grained error information.
- **Domain-Specific Models**: Get corrections optimized for your content type, from academic writing, to doctors notes, to user-generated reviews.
- **Enterprise-Grade Security**: Features include no data retention policies, [self-hosted/on-premises](https://sapling.ai/onprem) deployment options, and enterprise-grade [security policies and procedures](https://sapling.ai/security).
- **Rich Text Editor Integration**: Supports TinyMCE, CKEditor, QuillJS, Trix, ProseMirror, WordPress, Draft.js, Froala, Lexical and more. For web-based editors, consider using our [JavaScript SDK](https://sapling.ai/docs/sdk/JavaScript/quickstart) for display UI components.

## License

Copyright 2024--present Sapling Intelligence, Inc.

Licensed under the Apache License, Version 2.0.
