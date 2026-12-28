# Usage


(installation)=
Installation
--------

Install the `sapling-py` package from [PyPI](https://pypi.org/project/sapling-py/)
with [pip](https://pip.pypa.io/en/stable/installation/):

```sh
python -m pip install sapling-py
```

Or add it to a [uv](https://docs.astral.sh/uv/) project:

```sh
uv add sapling-py
```

(quickstart)=
Quickstart
-----------

- Register for an account at [Sapling.ai](https://sapling.ai).
- After registering and signing in, generate a development API key in your [dashboard](https://sapling.ai/user_settings).
- Install the Python client by following the installation steps above.

```python
from sapling import SaplingClient

API_KEY = '<YOUR_API_KEY>'
client = SaplingClient(api_key=API_KEY)
edits = client.edits('Lets get started!', session_id='test_session')
```


- The result should be an array of edits of this form:

```json
[{
  "id": "aa5ee291-a073-5146-8ebc-c9c899d01278",
  "sentence": "Lets get started!",
  "sentence_start": 0,
  "start": 0
  "end": 4,
  "replacement": "Let's",
  "error_type": "R:OTHER",
  "general_error_type": "Other",
}]
```

- More information on [request options and response structure](https://sapling.ai/docs/api/edits-overview).
- Get a production key by following [this documentation](https://sapling.ai/docs/api/api-access).

### Text analysis and usage

```python
stats = client.statistics('How are you?', lang='auto')
print(stats['words'], stats['reading_time_sec'])
print(client.thesaurus('pet')['synonyms'])

# Today and the six preceding days. Omit both arguments for month to date.
usage = client.api_usage(start_days_back=6, end_days_back=0)
print(usage['total_characters'], usage['by_endpoint'])
```

### Monitor throttling

```python
def report(sample):
    print(sample['endpoint'], sample['used'], sample['remaining'], sample['reset_seconds'])

client = SaplingClient(api_key=API_KEY, on_rate_limit=report)
client.statistics('How are you?')
```

The callback runs when a response has valid [rate-limit headers](https://sapling.ai/docs/rate_limits/#rate-limit-headers),
including before a 429 raises `SaplingError`. It receives the endpoint, HTTP `status`,
character `limit`, `remaining`, `used` and seconds until full refill. Repeated requests
can consume capacity even when billing deduplicates them. Capacity refills continuously,
so `used` is a snapshot for this key and endpoint. Never sum these readings to estimate a bill.

(batch-requests)=
Batch requests
--------------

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

(cli)=
Command-line interface
----------------------

Installing `sapling-py` installs the `sapling` command (also available via `python -m sapling`):

```sh
export SAPLING_API_KEY=<YOUR_API_KEY>

sapling edits "Lets get started!" --auto-apply
sapling detect --file essay.txt --fail-above 0.8
sapling eval-detect dataset.jsonl --threshold 0.5 --json
sapling pii "Email jane@example.com" --redact --fail-on-pii
sapling chunk --file long-doc.txt --max-length 500
sapling models
```

CI guard flags (`--fail-above`, `--fail-on-pii`, `--fail-on-edits`, `--fail-on-plagiarism`)
exit with status `2` when triggered.


(plagiarism)=
Web plagiarism detection
------------------------

Check text against the public web for exact copies and lightly edited passages:

```python
report = client.plagiarism(
    article_text,
    exclude_quotes=True,
    exclude_urls=['example.com'],
)
```

