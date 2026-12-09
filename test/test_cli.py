import io
import json

import responses

from sapling.cli import EXIT_CHECK_FAILED, EXIT_ERROR, EXIT_OK, main

API_KEY = 'a' * 32
BASE = 'https://api.sapling.ai/api/v1/'


def _run(argv, env=None, stdin_text=None):
    out = io.StringIO()
    err = io.StringIO()
    stdin = io.StringIO(stdin_text) if stdin_text is not None else io.StringIO('')
    stdin.isatty = lambda: stdin_text is None
    if env is not None:
        import os
        old = {k: os.environ.get(k) for k in env}
        try:
            for k, v in env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            code = main(argv, stdout=out, stderr=err, stdin=stdin)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
    else:
        code = main(argv, stdout=out, stderr=err, stdin=stdin)
    return code, out.getvalue(), err.getvalue()


@responses.activate
def test_edits_auto_apply_and_fail_on_edits():
    responses.add(
        responses.POST,
        BASE + 'edits',
        json={
            'edits': [{'sentence': 'Lets go', 'start': 0, 'end': 4, 'replacement': "Let's"}],
            'applied_text': "Let's go",
        },
        status=200,
    )
    code, out, err = _run(
        ['edits', 'Lets go', '--auto-apply', '--fail-on-edits', '--api-key', API_KEY]
    )
    assert code == EXIT_CHECK_FAILED
    assert out.strip() == "Let's go"
    assert err == ''


@responses.activate
def test_detect_text_url_and_fail_above():
    responses.add(
        responses.POST,
        BASE + 'aidetect',
        json={'score': 0.92, 'verdict': 'ai', 'ai_fraction': 0.95, 'version': '20261202'},
        status=200,
    )
    code, out, err = _run(
        ['detect', 'Sample prose.', '--fail-above', '0.8', '--api-key', API_KEY]
    )
    assert code == EXIT_CHECK_FAILED
    assert 'verdict=ai' in out
    assert 'score=0.9200' in out
    assert err == ''

    responses.add(
        responses.POST,
        BASE + 'url-aidetect',
        json={'score': 0.10, 'verdict': 'human'},
        status=200,
    )
    code, out, _ = _run(
        ['detect', '--url', 'https://example.com/post', '--json', '--api-key', API_KEY]
    )
    assert code == EXIT_OK
    assert json.loads(out)['verdict'] == 'human'


@responses.activate
def test_eval_detect_jsonl_and_csv(tmp_path):
    jsonl = tmp_path / 'sample.jsonl'
    jsonl.write_text(
        '\n'.join([
            json.dumps({'text': 'AI text one', 'label': 'ai'}),
            json.dumps({'text': 'Human text one', 'label': 'human'}),
            json.dumps({'text': 'Human text two', 'label': '0'}),
        ]),
        encoding='utf-8',
    )
    responses.add(
        responses.POST,
        BASE + 'aidetect',
        json={
            'results': [
                {'score': 0.91, 'verdict': 'ai'},
                {'score': 0.08, 'verdict': 'human'},
                {'score': 0.72, 'verdict': 'ai'},
            ]
        },
        status=200,
    )
    code, out, err = _run(
        ['eval-detect', str(jsonl), '--threshold', '0.5', '--json', '--api-key', API_KEY]
    )
    assert code == EXIT_OK
    assert err == ''
    report = json.loads(out)
    assert report['count'] == 3
    assert report['metrics']['tp'] == 1
    assert report['metrics']['fp'] == 1
    assert report['metrics']['tn'] == 1
    assert report['metrics']['fn'] == 0
    assert report['metrics']['fpr'] == 0.5

    csv_file = tmp_path / 'sample.csv'
    csv_file.write_text('body,is_ai\nHello world,human\n', encoding='utf-8')
    responses.add(
        responses.POST,
        BASE + 'aidetect',
        json={'score': 0.05, 'verdict': 'human'},
        status=200,
    )
    code, out, _ = _run([
        'eval-detect',
        str(csv_file),
        '--text-col', 'body',
        '--label-col', 'is_ai',
        '--api-key', API_KEY,
    ])
    assert code == EXIT_OK
    assert 'accuracy=1.0' in out


@responses.activate
def test_eval_detect_splits_batches_at_the_request_character_limit(tmp_path):
    # Ten 25,000-character rows are 250,000 characters: over the API's
    # 200,000-character limit for one request, so they must not share one.
    jsonl = tmp_path / 'long.jsonl'
    jsonl.write_text(
        '\n'.join(
            json.dumps({'text': 'x' * 25000, 'label': 'human'}) for _ in range(10)
        ),
        encoding='utf-8',
    )

    def score_batch(request):
        texts = json.loads(request.body)['texts']
        if sum(len(t) for t in texts) > 200000:
            return (400, {}, json.dumps({'msg': 'Texts too long'}))
        return (200, {}, json.dumps({'results': [{'score': 0.1, 'verdict': 'human'}] * len(texts)}))

    responses.add_callback(responses.POST, BASE + 'aidetect', callback=score_batch,
                           content_type='application/json')
    code, out, err = _run(['eval-detect', str(jsonl), '--json', '--api-key', API_KEY])
    assert code == EXIT_OK, err
    assert json.loads(out)['count'] == 10
    sent = [json.loads(call.request.body)['texts'] for call in responses.calls]
    assert len(sent) == 2
    assert all(sum(len(t) for t in texts) <= 200000 for texts in sent)


@responses.activate
def test_pii_redact_stdin_and_fail_flag():
    responses.add(
        responses.POST,
        BASE + 'pii',
        json={
            'flagged': True,
            'entities': [{'type': 'email', 'start': 6, 'end': 22, 'replacement': '[EMAIL]'}],
            'redacted_text': 'Email [EMAIL]',
        },
        status=200,
    )
    code, out, err = _run(
        ['pii', '--redact', '--fail-on-pii', '--api-key', API_KEY],
        stdin_text='Email jane@example.com',
    )
    assert code == EXIT_CHECK_FAILED
    assert out.strip() == 'Email [EMAIL]'
    assert err == ''


@responses.activate
def test_chunk_classify_ner_plagiarism_status_and_models(tmp_path):
    doc = tmp_path / 'doc.txt'
    doc.write_text('Paragraph one.\n\nParagraph two.', encoding='utf-8')

    responses.add(
        responses.POST,
        BASE + 'ingest/chunk_text',
        json={'chunks': ['Paragraph one.\n\n', 'Paragraph two.']},
        status=200,
    )
    code, out, _ = _run(['chunk', '--file', str(doc), '--max-length', '20', '--json', '--api-key', API_KEY])
    assert code == EXIT_OK
    assert len(json.loads(out)['chunks']) == 2

    responses.add(
        responses.POST,
        BASE + 'classify',
        json={'label': 'Billing', 'labels': ['Billing'], 'rationale': 'Mentions invoice.'},
        status=200,
    )
    code, out, _ = _run(['classify', 'Double charge', '--labels', 'Billing,Shipping', '--api-key', API_KEY])
    assert code == EXIT_OK
    assert 'label=Billing' in out

    responses.add(
        responses.POST,
        BASE + 'ner',
        json={'entities': [{'type': 'organization', 'text': 'Sapling', 'start': 0, 'end': 7}]},
        status=200,
    )
    code, out, _ = _run(['ner', 'Sapling API', '--api-key', API_KEY])
    assert code == EXIT_OK
    assert '[organization]' in out

    responses.add(
        responses.POST,
        BASE + 'plagiarism',
        json={'plagiarism_detected': True, 'similarity': 0.42, 'sources': [{'url': 'https://example.com'}]},
        status=200,
    )
    code, out, _ = _run(['plagiarism', 'Copied text', '--fail-on-plagiarism', '--api-key', API_KEY])
    assert code == EXIT_CHECK_FAILED
    assert 'plagiarism_detected=True' in out

    responses.add(responses.POST, BASE + 'account/status', json={'allowed': True}, status=200)
    responses.add(responses.POST, BASE + 'account/limits', json={'monthly_quota': None}, status=200)
    code, out, _ = _run(['status', '--json', '--api-key', API_KEY])
    assert code == EXIT_OK
    assert json.loads(out)['status']['allowed'] is True

    # Public endpoint: works even without SAPLING_API_KEY
    responses.add(
        responses.GET,
        BASE + 'aidetect/models',
        json={'default': '20261202', 'models': [{'version': '20261202', 'family': 'english', 'status': 'default'}]},
        status=200,
    )
    code, out, err = _run(['models'], env={'SAPLING_API_KEY': None})
    assert code == EXIT_OK
    assert 'default=20261202' in out
    assert err == ''


@responses.activate
def test_missing_api_key_and_api_error():
    code, _, err = _run(['edits', 'Hello'], env={'SAPLING_API_KEY': None})
    assert code == EXIT_ERROR
    assert 'SAPLING_API_KEY' in err

    responses.add(
        responses.POST,
        BASE + 'edits',
        json={'msg': 'Rate limit exceeded', 'code': 'rate_limited'},
        status=429,
    )
    code, _, err = _run(['edits', 'Hello', '--api-key', API_KEY])
    assert code == EXIT_ERROR
    assert 'HTTP 429 (rate_limited)' in err


@responses.activate
def test_detect_text_sends_lang_version_and_zero_retention():
    responses.add(
        responses.POST,
        BASE + 'aidetect',
        json={'score': 0.2, 'verdict': 'human'},
        status=200,
    )
    code, out, err = _run([
        'detect', 'Sample prose.',
        '--lang', 'de',
        '--model-version', '20261202',
        '--zero-retention',
        '--api-key', API_KEY,
    ])
    assert code == EXIT_OK, err
    body = json.loads(responses.calls[0].request.body)
    assert body['text'] == 'Sample prose.'
    assert body['lang'] == 'de'
    assert body['version'] == '20261202'
    assert body['zero_retention'] is True


@responses.activate
def test_eval_detect_sends_lang_version_and_zero_retention(tmp_path):
    jsonl = tmp_path / 'sample.jsonl'
    jsonl.write_text(
        '\n'.join([
            json.dumps({'text': 'AI text one', 'label': 'ai'}),
            json.dumps({'text': 'Human text one', 'label': 'human'}),
        ]),
        encoding='utf-8',
    )
    responses.add(
        responses.POST,
        BASE + 'aidetect',
        json={'results': [{'score': 0.9}, {'score': 0.1}]},
        status=200,
    )
    code, _, err = _run([
        'eval-detect', str(jsonl),
        '--lang', 'fr',
        '--model-version', '20261123',
        '--zero-retention',
        '--json',
        '--api-key', API_KEY,
    ])
    assert code == EXIT_OK, err
    body = json.loads(responses.calls[0].request.body)
    assert body['texts'] == ['AI text one', 'Human text one']
    assert body['lang'] == 'fr'
    assert body['version'] == '20261123'
    assert body['zero_retention'] is True
