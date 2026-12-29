import io
import json

import pytest
import responses

from sapling.cli import EXIT_CHECK_FAILED, EXIT_ERROR, EXIT_OK, main

API_KEY = 'a' * 32
BASE = 'https://api.sapling.ai/api/v1/'
DETECTOR_BILLING = 'https://sapling.ai/api_settings?tool=detector&input=text&tab=billing#billing'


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


@pytest.mark.parametrize('edits,flag,expected', [
    ([], '--fail-on-edits', EXIT_OK),
    ([{'replacement': ''}], '--fail-on-style', EXIT_OK),
    ([{'replacement': 'a'}], '--fail-on-edits', EXIT_CHECK_FAILED),
    ([{'replacement': None}], '--fail-on-style', EXIT_CHECK_FAILED),
    ([{'replacement': 'iPhone', 'style_rule': {'type': 'capitalization'}}],
     '--fail-on-style', EXIT_CHECK_FAILED),
])
@responses.activate
def test_review_default_only_checks_edits(edits, flag, expected):
    responses.add(responses.POST, BASE + 'edits', json={'edits': edits})
    code, out, err = _run(['review', '--lang', 'en', flag, '--api-key', API_KEY],
                          stdin_text='Private text')
    assert code == expected and not err
    assert len(responses.calls) == 1
    request = json.loads(responses.calls[0].request.body)
    assert request['include_banned_phrases'] is True and request['auto_apply'] is False
    assert request['text'] == 'Private text' and request['lang'] == 'en'
    assert 'Private text' not in out and 'iPhone' not in out
    assert f'edits={len(edits)}' in out


@pytest.mark.parametrize('minimum,failed', [(4, ['style']), (5, ['style', 'rubric'])])
@responses.activate
def test_review_explicit_checks(tmp_path, minimum, failed):
    file = tmp_path / 'draft.txt'
    file.write_text('🚲 A draft.', encoding='utf8')
    grammar = {'edits': []}
    guide = {'compliant': False, 'violations': [{'text': 'draft', 'start': 4, 'end': 9}]}
    quality = {'score': 2.1, 'rubric': {'overall': 4, 'dimensions': {
        'clarity': 5, 'coherence': 4, 'correctness': 4, 'concision': 4,
    }}}
    for path, response in [('edits', grammar), ('styleguide', guide), ('quality', quality)]:
        responses.add(responses.POST, BASE + path, json=response)
    code, out, err = _run(['review', '--file', str(file), '--ruleset', '  House \t Editorial  ',
                           '--fail-on-style', '--rubric', '--min-score', str(minimum),
                           '--json', '--api-key', API_KEY])
    assert code == EXIT_CHECK_FAILED and not err
    assert json.loads(out) == {'grammar': grammar, 'styleguide': guide, 'quality': quality,
                               'failed_checks': failed}
    calls = [json.loads(call.request.body) for call in responses.calls]
    assert len(calls) == 3
    assert calls[1] == {'key': API_KEY, 'text': '🚲 A draft.', 'ruleset': 'House Editorial'}
    assert calls[2] == {'key': API_KEY, 'text': '🚲 A draft.', 'rubric': True}
    assert file.read_text(encoding='utf8') == '🚲 A draft.'


@pytest.mark.parametrize('compliant,violations', [
    (1, []), (0, [{}]), (None, []), (True, [{}]), (False, []), (True, {}),
])
@responses.activate
def test_review_requires_boolean_compliance_consistent_with_violations(compliant, violations):
    responses.add(responses.POST, BASE + 'edits', json={'edits': []})
    responses.add(responses.POST, BASE + 'styleguide',
                  json={'compliant': compliant, 'violations': violations})
    code, out, err = _run(['review', 'Draft.', '--ruleset', 'House', '--api-key', API_KEY])
    assert code == EXIT_ERROR and not out and 'styleguide' in err


@pytest.mark.parametrize('field,value', [('overall', True), ('overall', 3.0),
                                         ('clarity', False), ('clarity', 4.0)])
@responses.activate
def test_review_requires_integer_rubric_scores(field, value):
    rubric = {'overall': 4, 'dimensions': {
        'clarity': 5, 'coherence': 4, 'correctness': 4, 'concision': 4,
    }}
    target = rubric if field == 'overall' else rubric['dimensions']
    target[field] = value
    responses.add(responses.POST, BASE + 'edits', json={'edits': []})
    responses.add(responses.POST, BASE + 'quality', json={'rubric': rubric})
    code, out, err = _run(['review', 'Draft.', '--rubric', '--api-key', API_KEY])
    assert code == EXIT_ERROR and not out and 'rubric' in err


@pytest.mark.parametrize('args', [
    ['--min-score', '4'], ['--min-score', '6', '--rubric'], ['--ruleset', '  '],
    ['--ruleset', 'House style', 'x' * 10001], ['--rubric', 'x' * 20001],
], ids=['implicit-billing', 'range', 'empty-name', 'style-length', 'rubric-length'])
@responses.activate
def test_review_invalid_options_do_not_make_calls(args):
    code, out, err = _run(['review', '--api-key', API_KEY] + args, stdin_text='Draft.')
    assert code == EXIT_ERROR and err and not out
    assert not responses.calls


@pytest.mark.parametrize('grammar', [
    {'edits': [], 'degraded': {'sentences_degraded': 1}},
    {'edits': [], 'ignored-sentences': [{'sentence': 'Skipped'}]},
    {'edits': [{}]}, {},
])
@responses.activate
def test_review_refuses_incomplete_checks_before_followup_calls(grammar):
    responses.add(responses.POST, BASE + 'edits', json=grammar)
    code, out, err = _run(['review', 'Draft.', '--rubric', '--api-key', API_KEY])
    assert code == EXIT_ERROR and err and not out
    assert len(responses.calls) == 1


@responses.activate
def test_review_summary_uses_full_rubric_and_omits_passages():
    responses.add(responses.POST, BASE + 'edits', json={'edits': []})
    responses.add(responses.POST, BASE + 'quality', json={
        'score': 1.5, 'rubric': {'overall': 4, 'summary': 'private passage', 'dimensions': {
            'clarity': 5, 'coherence': 4, 'correctness': 4, 'concision': 4,
        }},
    })
    code, out, err = _run(['review', 'Draft.', '--rubric', '--min-score', '4',
                           '--api-key', API_KEY])
    assert code == EXIT_OK and not err
    assert 'rubric=4/5 clarity=5 coherence=4 correctness=4 concision=4' in out
    assert 'private passage' not in out


@responses.activate
def test_review_rejects_missing_rubric_and_hides_service_error_body():
    responses.add(responses.POST, BASE + 'edits', json={'edits': []})
    responses.add(responses.POST, BASE + 'quality', json={'score': 5})
    code, out, err = _run(['review', 'Draft.', '--rubric', '--min-score', '3',
                           '--api-key', API_KEY])
    assert code == EXIT_ERROR and not out and 'rubric' in err

    responses.add(responses.POST, BASE + 'styleguide', status=404,
                  json={'msg': 'Missing ruleset Private'})
    code, out, err = _run(['review', 'Draft.', '--ruleset', 'Private', '--api-key', API_KEY])
    assert code == EXIT_ERROR and not out and '404' in err and 'Private' not in err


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
def test_eval_detect_strict_verifies_batches_and_last_single(tmp_path):
    dataset = tmp_path / 'drafts.csv'
    dataset.write_text('text\nFirst\nSecond\nThird\n', encoding='utf-8')
    result = {'score': 0.25, 'version': 'v1', 'language_supported': False}
    responses.add(responses.GET, BASE + 'aidetect/models', json={'supports_strict_version': True})
    responses.add(responses.POST, BASE + 'aidetect', json={'results': [result, result]})
    responses.add(responses.POST, BASE + 'aidetect', json=result)
    args = ['eval-detect', str(dataset), '--model-version', 'v1', '--strict-version',
            '--batch-size', '2', '--json', '--api-key', API_KEY]
    code, out, err = _run(args)
    assert code == EXIT_OK and not err
    summary = json.loads(out)
    assert summary['count'] == 3 and summary['strict_version'] and summary['version'] == 'v1'
    assert summary['requested_version'] == 'v1' and summary['version_fallback'] is False
    assert 'metrics' not in summary and 'eligible_metrics' not in summary
    assert all(row['language_supported'] is False for row in summary['results'])
    assert [call.request.method for call in responses.calls] == ['GET', 'POST'] * 2
    assert all(json.loads(call.request.body)['strict_version'] is True
               for call in list(responses.calls)[1::2])

    responses.replace(responses.POST, BASE + 'aidetect', json={'results': [result, result]})
    responses.add(responses.POST, BASE + 'aidetect', json={'score': 0.3, 'version': 'v2'})
    code, out, err = _run(args)
    assert code == EXIT_ERROR and not out and 'strict_version' in err


@responses.activate
def test_strict_eval_stops_before_second_batch_if_support_disappears(tmp_path):
    dataset = tmp_path / 'private.csv'
    dataset.write_text('text\n' + 'private\n' * 11, encoding='utf-8')
    catalog = BASE + 'aidetect/models'
    responses.add(responses.GET, catalog, json={'supports_strict_version': True})
    responses.add(responses.GET, catalog, json={})
    responses.add(responses.POST, BASE + 'aidetect',
                  json={'results': [{'score': 0.1, 'version': 'v1'}] * 10})
    code, out, err = _run(['eval-detect', str(dataset), '--model-version', 'v1',
                           '--strict-version', '--json'], env={'SAPLING_API_KEY': API_KEY})
    assert code == EXIT_ERROR and not out and 'support' in err
    assert 'private' not in err and API_KEY not in err
    assert [call.request.method for call in responses.calls] == ['GET', 'POST', 'GET']
    assert len(json.loads(responses.calls[1].request.body)['texts']) == 10
    for call in list(responses.calls)[::2]:
        assert call.request.body is None and 'Authorization' not in call.request.headers


@pytest.mark.parametrize('args,path', [
    (['Example.'], 'aidetect'), (['--url', 'https://example.org'], 'url-aidetect'),
])
@responses.activate
def test_detect_requires_model_version_and_verifies_strict_pin(args, path):
    cmd = ['detect', '--strict-version', '--api-key', API_KEY] + args
    code, out, err = _run(cmd)
    assert code == EXIT_ERROR and not out and 'version' in err and not responses.calls
    responses.add(responses.GET, BASE + 'aidetect/models', json={'supports_strict_version': True})
    responses.add(responses.POST, BASE + path,
                  json={'score': 0.19, 'version': 'v1', 'language_supported': False})
    code, out, err = _run(cmd + ['--model-version', 'v1'])
    assert code == EXIT_OK and not err and 'version=v1' in out
    assert 'does not support the detected language' in out
    assert json.loads(responses.calls[-1].request.body)['strict_version'] is True


@responses.activate
def test_strict_eval_warnings_and_missing_score(tmp_path):
    dataset = tmp_path / 'drafts.csv'
    dataset.write_text('text\nExample.\n', encoding='utf-8')
    responses.add(responses.GET, BASE + 'aidetect/models', json={'supports_strict_version': True})
    responses.add(responses.POST, BASE + 'aidetect',
                  json={'version': 'v1', 'score': 0.12, 'language_supported': False})
    responses.add(responses.POST, BASE + 'aidetect', json={'version': 'v1'})
    args = ['eval-detect', str(dataset), '--model-version', 'v1', '--strict-version',
            '--api-key', API_KEY]
    code, out, err = _run(args)
    assert code == EXIT_OK and not err
    assert 'verified detector version=v1' in out and 'unsupported language' in out
    assert 'eligible=0' in out and 'Raw scores include' in out
    code, out, err = _run(args)
    assert code == EXIT_ERROR and not out and 'score' in err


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
    assert 'usage' not in report
    assert 'return_usage' not in json.loads(responses.calls[0].request.body)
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
def test_eval_return_usage_counts_each_scoring_response_once(tmp_path):
    dataset = tmp_path / 'drafts.csv'
    dataset.write_text('text\n same \nsame\n你好\n', encoding='utf-8')
    args = ['eval-detect', str(dataset), '--batch-size', '2', '--return-usage', '--json',
            '--strict-version', '--model-version', 'v1']
    code, out, err = _run(args + ['--dry-run'], env={'SAPLING_API_KEY': None})
    assert code == EXIT_OK and not err and not responses.calls
    plan = json.loads(out)
    assert plan['total_chars'] == 10 and plan['batches'] == 2 and 'usage' not in plan

    row = {'score': 0.2, 'version': 'v1', 'usage': {'characters': 100}}
    responses.add(responses.GET, BASE + 'aidetect/models',
                  json={'supports_strict_version': True, 'usage': {'characters': 100}})
    responses.add(responses.POST, BASE + 'aidetect',
                  json={'results': [row, row], 'usage': {'characters': 4, 'detail': 'private'}})
    responses.add(responses.POST, BASE + 'aidetect', json=dict(row, usage={'characters': 5}))
    code, out, err = _run(args, env={'SAPLING_API_KEY': API_KEY})
    assert code == EXIT_OK and not err and 'private' not in out
    report = json.loads(out)
    assert report['total_chars'] == 10 and report['usage'] == {'characters': 9}
    assert all('usage' not in result for result in report['results'])
    assert [call.request.method for call in responses.calls] == ['GET', 'POST'] * 2
    assert all(json.loads(c.request.body)['return_usage'] is True
               for c in list(responses.calls)[1::2])


@pytest.mark.parametrize('extra,expected', [
    ({'usage': {'characters': 0}}, 0), ({}, None), ({'usage': None}, None),
    ({'usage': []}, None), ({'usage': {}}, None), ({'usage': {'characters': -1}}, None),
    ({'usage': {'characters': False}}, None), ({'usage': {'characters': 1.5}}, None),
    ({'usage': {'characters': 'private'}}, None),
])
@responses.activate
def test_eval_return_usage_zero_and_incomplete_totals(tmp_path, extra, expected):
    dataset = tmp_path / 'drafts.csv'
    dataset.write_text('text\nOne\nTwo\nThree\n', encoding='utf-8')
    args = ['eval-detect', str(dataset), '--batch-size', '1', '--return-usage']
    valid = {'score': 0.2, 'usage': {'characters': 0 if expected == 0 else 5}}
    for flags in (['--json'], []):
        responses.reset()
        for result in (valid, dict(score=0.2, **extra), valid):
            responses.add(responses.POST, BASE + 'aidetect', json=result)
        code, out, err = _run(args + flags, env={'SAPLING_API_KEY': API_KEY})
        assert code == EXIT_OK and not err and len(responses.calls) == 3
        assert 'private' not in out
        if flags:
            assert json.loads(out)['usage'] == {'characters': expected}
        else:
            value = 'unknown' if expected is None else '0'
            assert f'usage.characters={value}' in out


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


@pytest.mark.parametrize('mode', ['text', 'url', 'eval'])
@responses.activate
def test_detector_payment_required_gives_safe_hosted_guidance(tmp_path, mode):
    dataset = tmp_path / 'private.csv'
    dataset.write_text('text\nprivate\n', encoding='utf-8')
    args = {
        'text': ['detect', 'private'],
        'url': ['detect', '--url', 'https://example.org/private'],
        'eval': ['eval-detect', str(dataset)],
    }[mode]
    path = 'url-aidetect' if mode == 'url' else 'aidetect'
    responses.add(responses.POST, BASE + path, status=402, headers={'Retry-After': '3600'},
                  json={'code': 'payment_required', 'msg': 'private ' + API_KEY,
                        'billing_url': 'https://example.org/private'})
    code, out, err = _run(args + ['--json'], env={'SAPLING_API_KEY': API_KEY})
    assert code == EXIT_ERROR and not out and len(responses.calls) == 1
    assert 'HTTP 402 (payment_required)' in err
    assert 'free trial' in err and 'prepaid credits' in err and 'subscribe' in err
    assert 'unexpired key' in err and err.rstrip().endswith(DETECTOR_BILLING)
    assert API_KEY not in err and 'private' not in err and 'example.org' not in err


@pytest.mark.parametrize('status,reason', [
    (402, 'monthly_billing_limit'), (402, 'credits_depleted'), (402, 'private'),
    (400, 'private'), (401, 'invalid_api_key'), (429, 'rate_limited'),
])
@responses.activate
def test_detector_other_failures_do_not_imply_trial_access(status, reason):
    responses.add(responses.POST, BASE + 'aidetect', status=status,
                  json={'code': reason, 'msg': 'private ' + API_KEY})
    code, out, err = _run(['detect', 'private'], env={'SAPLING_API_KEY': API_KEY})
    assert code == EXIT_ERROR and not out and f'HTTP {status}' in err
    assert 'private' not in err and API_KEY not in err
    assert 'trial' not in err and 'subscribe' not in err
    if reason != 'private':
        assert reason in err
    if reason == 'monthly_billing_limit':
        assert 'monthly billing limit' in err
    assert (DETECTOR_BILLING in err) == (status == 402)


@responses.activate
def test_detector_custom_server_errors_stay_local(tmp_path):
    host = 'https://api.sapling.ai.example.org'
    dataset = tmp_path / 'private.csv'
    dataset.write_text('text\nprivate\n', encoding='utf-8')
    for args in (['detect', 'private'], ['eval-detect', str(dataset)]):
        args += ['--hostname', host]
        responses.add(responses.POST, host + '/api/v1/aidetect', status=402,
                      json={'code': 'payment_required', 'msg': 'private https://example.org'})
        code, out, err = _run(args, env={'SAPLING_API_KEY': API_KEY})
        assert code == EXIT_ERROR and not out and 'HTTP 402 (payment_required)' in err
        assert 'administrator' in err and 'subscribe' not in err
        assert 'https://' not in err and 'private' not in err
        code, out, err = _run(args, env={'SAPLING_API_KEY': None})
        assert code == EXIT_ERROR and not out and 'SAPLING_API_KEY' in err and 'https://' not in err


@responses.activate
def test_detector_omits_input_path_and_transport_details(tmp_path):
    responses.add(responses.POST, BASE + 'aidetect', body=OSError('private ' + API_KEY))
    for args in (['private'], ['--file', str(tmp_path / 'private.txt')]):
        code, out, err = _run(['detect'] + args, env={'SAPLING_API_KEY': API_KEY})
        assert code == EXIT_ERROR and not out and err
        assert 'private' not in err and API_KEY not in err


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
    code, out, err = _run([
        'eval-detect', str(jsonl),
        '--lang', 'fr',
        '--model-version', '20261123',
        '--zero-retention',
        '--json',
        '--api-key', API_KEY,
    ])
    assert code == EXIT_OK, err
    assert json.loads(out)['version_fallback'] is None
    body = json.loads(responses.calls[0].request.body)
    assert body['texts'] == ['AI text one', 'Human text one']
    assert body['lang'] == 'fr'
    assert body['version'] == '20261123'
    assert body['zero_retention'] is True
    assert 'min_words' not in body and 'strict_version' not in body


@responses.activate
def test_eval_dry_run_is_keyless_even_with_strict_version(tmp_path, monkeypatch):
    dataset = tmp_path / 'private-name.jsonl'
    dataset.write_text(
        '\n'.join(json.dumps(row) for row in [
            {'body': '  private  ', 'source': 'ai'}, {'body': 'é', 'source': 0},
            {'body': 'abc'}, {'body': None},
        ]), encoding='utf-8-sig')
    args = ['eval-detect', str(dataset), '--dry-run', '--strict-version', '--model-version', 'v1',
            '--batch-size', '2', '--limit', '3', '--text-col', 'body', '--label-col', 'source']
    monkeypatch.setattr('sapling.cli._make_client', lambda *_: pytest.fail('created a client'))
    code, out, err = _run(args + ['--json'], env={'SAPLING_API_KEY': None})
    assert code == EXIT_OK and not err
    assert json.loads(out) == {
        'dry_run': True, 'count': 3, 'total_chars': 11, 'batches': 2,
        'labeled': 2, 'ai': 1, 'human': 1, 'unlabeled': 1,
    }
    code, out, err = _run(args, env={'SAPLING_API_KEY': API_KEY})
    assert code == EXIT_OK and not err and 'no API calls' in out and 'batches=2' in out
    assert 'private' not in out and not responses.calls


@responses.activate
def test_eval_dry_run_matches_live_csv_batches_at_character_limit(tmp_path):
    dataset = tmp_path / 'sample.csv'
    dataset.write_text('text,label\n' + 'a' * 200000 + ',ai\n"b\nc",\nd,human\n',
                       encoding='utf-8-sig')
    args = ['eval-detect', str(dataset), '--json', '--api-key', API_KEY]
    code, out, err = _run(args + ['--dry-run'])
    assert code == EXIT_OK and not err and not responses.calls
    plan = json.loads(out)
    assert plan.pop('dry_run') and plan['total_chars'] == 200004 and plan['batches'] == 2
    responses.add(responses.POST, BASE + 'aidetect', json={'score': 0.9})
    responses.add(responses.POST, BASE + 'aidetect', json={'results': [{'score': 0.2}] * 2})
    code, out, err = _run(args)
    assert code == EXIT_OK and not err and len(responses.calls) == 2
    report = json.loads(out)
    assert all(report[key] == value for key, value in plan.items())
    assert report['eligible_metrics']['labeled'] == 0
    assert report['eligible_metrics']['accuracy'] is None
    assert report['review_counts']['unknown'] == 3


@pytest.mark.parametrize('options', [
    ['--threshold', 'nan'], ['--threshold', 'inf'], ['--threshold', '-0.1'],
    ['--threshold', '1.1'], ['--batch-size', '0'], ['--batch-size', '11'], ['--limit', '0'],
    ['--min-words', '0'], ['--min-words', '1001'], ['--strict-version'],
    ['--label-col', 'typo'], ['--label-col', 'text'], ['--model-version', ' '],
])
@responses.activate
def test_eval_rejects_invalid_options_before_scoring(tmp_path, options):
    dataset = tmp_path / 'sample.csv'
    dataset.write_text('text,label\nprivate,human\n', encoding='utf-8')
    for mode in ([], ['--dry-run']):
        code, out, err = _run(['eval-detect', str(dataset), '--api-key', API_KEY] + mode + options)
        assert code == EXIT_ERROR and not out and err and 'private' not in err
        assert not responses.calls


@pytest.mark.parametrize('bad_row', [
    '{', '[]', '{}', '{"text": "x", "text": "private"}', '{"text": "x", "label": "private"}',
    *[json.dumps({'text': value}) for value in (
        None, {}, ['private'], 3, ' ', '\u200b\u2060\ufeff\u00ad', 'x\0', '\ud800', 'x' * 200001,
    )],
], ids=lambda val: val[:35])
@responses.activate
def test_eval_bad_later_row_stops_before_catalog_or_first_batch(tmp_path, bad_row):
    dataset = tmp_path / 'private.jsonl'
    dataset.write_text('{"text":"private"}\n' + bad_row, encoding='utf-8')
    args = ['eval-detect', str(dataset), '--api-key', API_KEY, '--batch-size', '1',
            '--strict-version', '--model-version', 'v1']
    for mode in ([], ['--dry-run']):
        code, out, err = _run(args + mode)
        assert code == EXIT_ERROR and not out and '2' in err and 'private' not in err
        assert not responses.calls


@pytest.mark.parametrize('data', [
    b'', b'text\n\xff', b'text,text\nprivate,private', b'text\n"private',
    b'text,label\nprivate', b'text\nprivate,ai', b'text\nprivate\n' + b'a' * 200001,
], ids=lambda val: str(val[:25]))
@responses.activate
def test_eval_rejects_invalid_csv(tmp_path, data):
    dataset = tmp_path / 'private.csv'
    dataset.write_bytes(data)
    code, out, err = _run(['eval-detect', str(dataset), '--api-key', API_KEY])
    assert code == EXIT_ERROR and not out and err and 'private' not in err and not responses.calls


@pytest.mark.parametrize('bad', [
    None, [], {}, {'results': None}, {'results': [{'score': 1}]}, {'results': [1, 2, 3]},
    *[{'results': [{'score': 1}, {'score': value}]} for value in (
        None, 'private', False, -1, 1.1, float('inf'), float('nan'),
    )],
])
@responses.activate
def test_eval_rejects_partial_report_without_retry(tmp_path, bad):
    dataset = tmp_path / 'sample.csv'
    dataset.write_text('text,label\n' + 'private,ai\n' * 6, encoding='utf-8')
    responses.add(responses.POST, BASE + 'aidetect', json={'results': [{'score': 1}] * 2})
    responses.add(responses.POST, BASE + 'aidetect', body=json.dumps(bad))
    code, out, err = _run(['eval-detect', str(dataset), '--batch-size', '2', '--json',
                           '--api-key', API_KEY])
    assert code == EXIT_ERROR and not out and err and 'private' not in err
    assert len(responses.calls) == 2


@responses.activate
def test_eval_separates_raw_and_eligible_metrics_and_reports_fallback(tmp_path):
    dataset = tmp_path / 'sample.csv'
    labels = ['human', 'ai', 'human', 'human', 'ai', 'ai', 'ai', '']
    dataset.write_text('text,label\n' + ''.join('private,' + s + '\n' for s in labels),
                       encoding='utf-8')
    result = {'score': 0.5, 'verdict': 'mixed', 'version': 'ml20261222',
              'low_confidence': False, 'language_supported': True, 'language': {'code': 'es'}}
    results = [
        dict(result, score=0.1), result,
        dict(result, verdict='insufficient_text', low_confidence=True, language_supported=False),
        dict(result, language_supported=False, low_confidence=True),
        dict(result, low_confidence=True, low_confidence_reasons=['private'], score=0.2),
        dict(result, verdict='private', version='private', score=0.1),
        dict(result, language=None, score=0.3), result,
    ]
    responses.add(responses.POST, BASE + 'aidetect',
                  json={'results': results, 'warning': 'private'})
    code, out, err = _run(['eval-detect', str(dataset), '--json', '--model-version', '20261009',
                           '--min-words', '100', '--api-key', API_KEY])
    assert code == EXIT_OK and not err and 'private' not in out and len(responses.calls) == 1
    assert json.loads(responses.calls[0].request.body)['min_words'] == 100
    report = json.loads(out)
    assert report['metrics']['labeled'] == 7 and report['metrics']['accuracy'] == 0.2857
    assert report['eligible_metrics']['labeled'] == 2
    assert report['eligible_metrics']['accuracy'] == 1 and report['eligible_metrics']['fpr'] == 0
    assert report['review_counts'] == {
        'eligible': 3, 'insufficient_text': 1, 'unsupported_language': 1,
        'low_confidence': 1, 'unknown': 2,
    }
    assert report['min_words'] == 100 and report['requested_version'] == '20261009'
    assert report['version_fallback'] is True and report['results'][0]['version'] == 'ml20261222'
    assert report['results'][5]['version'] is None and report['results'][5]['verdict'] is None


@responses.activate
def test_eval_omits_error_bodies_and_arbitrary_codes(tmp_path):
    dataset = tmp_path / 'sample.csv'
    dataset.write_text('text\nprivate\n', encoding='utf-8')
    for error in ('aidetect_version_unavailable', 'private'):
        responses.add(responses.POST, BASE + 'aidetect', status=400,
                      json={'code': error, 'msg': 'private'})
        code, out, err = _run(['eval-detect', str(dataset), '--api-key', API_KEY])
        assert code == EXIT_ERROR and not out and 'HTTP 400' in err and 'private' not in err
        if error != 'private':
            assert error in err
