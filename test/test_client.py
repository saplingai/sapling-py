import json
from email import policy
from email.parser import BytesParser

import pytest
import responses

from sapling import SaplingClient, SaplingError

API_KEY = 'a' * 32
BASE = 'https://api.sapling.ai/api/v1/'


@pytest.fixture
def client():
    return SaplingClient(api_key=API_KEY)


def _last_request_body():
    '''Return the JSON body of the most recent mocked request.'''
    return json.loads(responses.calls[-1].request.body)


@responses.activate
def test_edits_returns_json_and_sends_key(client):
    responses.add(
        responses.POST,
        BASE + 'edits',
        json={'edits': [{'replacement': "Let's"}]},
        status=200,
    )
    result = client.edits('Lets go', session_id='s1')
    assert result == {'edits': [{'replacement': "Let's"}]}
    body = _last_request_body()
    assert body['key'] == API_KEY
    assert body['text'] == 'Lets go'
    assert body['session_id'] == 's1'


@responses.activate
def test_spellcheck_returns_json_and_sends_body(client):
    responses.add(
        responses.POST,
        BASE + 'spellcheck',
        json={'edits': [{'replacement': 'hello'}]},
        status=200,
    )
    result = client.spellcheck('helo', session_id='s1')
    assert result == {'edits': [{'replacement': 'hello'}]}
    assert _last_request_body() == {
        'key': API_KEY,
        'text': 'helo',
        'session_id': 's1',
        'auto_apply': False,
    }


@responses.activate
def test_spellcheck_sends_optional_fields(client):
    responses.add(responses.POST, BASE + 'spellcheck', json={'edits': []}, status=200)
    client.spellcheck(
        'helo',
        session_id='s1',
        min_length=2,
        multiple_edits=True,
        lang='de',
        variety='gb-variety',
        user_data={'dictionary': ['Sapling']},
        user_id='u1',
        is_anon_user=False,
    )
    body = _last_request_body()
    assert body['min_length'] == 2
    assert body['multiple_edits'] is True
    assert body['lang'] == 'de'
    assert body['variety'] == 'gb-variety'
    assert body['user_data'] == {'dictionary': ['Sapling']}
    assert body['user_id'] == 'u1'
    assert body['is_anon_user'] is False
    assert 'include_error_categories' not in body
    assert 'operations' not in body
    assert 'ignore_edit_types' not in body


@responses.activate
def test_edits_uses_default_session_id(client):
    responses.add(responses.POST, BASE + 'edits', json={'edits': []}, status=200)
    client.edits('hi')
    assert _last_request_body()['session_id'] == client.default_session_id


@responses.activate
def test_optional_params_only_sent_when_provided(client):
    responses.add(responses.POST, BASE + 'edits', json={'edits': []}, status=200)
    client.edits('hi')
    body = _last_request_body()
    for absent in (
        'lang',
        'variety',
        'medical',
        'advanced_edits',
        'user_id',
        'is_anon_user',
        'include_error_categories',
        'operations',
        'ignore_edit_types',
        'include_banned_phrases',
    ):
        assert absent not in body
    # auto_apply defaults to False and is always included
    assert body['auto_apply'] is False


@pytest.mark.parametrize('flag', [True, False])
@responses.activate
def test_edits_banned_phrases(client, flag):
    edit = {'replacement': None, 'style_rule': {'type': 'banned', 'source': 'team'}}
    response = {'edits': [edit] if flag else [], 'applied_text': 'Guaranteed.'}
    responses.add(responses.POST, BASE + 'edits', json=response)
    assert client.edits('Guaranteed.', include_banned_phrases=flag, auto_apply=True) == response
    assert _last_request_body()['include_banned_phrases'] is flag


@responses.activate
def test_error_response_raises_saplingerror_with_body(client):
    responses.add(
        responses.POST,
        BASE + 'edits',
        json={'msg': 'Invalid text.'},
        status=400,
    )
    with pytest.raises(SaplingError) as exc_info:
        client.edits('hi')
    err = exc_info.value
    assert err.status_code == 400
    # Regression test: the response body must be interpolated into the message.
    assert 'Invalid text.' in str(err)
    assert 'Invalid text.' in err.body
    assert err.code is None


@responses.activate
def test_coded_api_error_preserves_status_and_raw_body(client):
    body = {'msg': 'Quota used.', 'code': 'monthly_quota_exceeded', 'retry_after': 3600}
    responses.add(responses.POST, BASE + 'edits', json=body, status=429)

    with pytest.raises(SaplingError) as exc_info:
        client.edits('hi')

    err = exc_info.value
    assert err.status_code == 429
    assert err.code == 'monthly_quota_exceeded'
    assert isinstance(err.body, str)
    assert json.loads(err.body) == body
    assert str(err) == f'HTTP 429: {err.body}'


@pytest.mark.parametrize('body', [None, 'not JSON', '[1]', '{"code": 42}'])
def test_saplingerror_code_is_none_without_a_string_code(body):
    assert SaplingError(400, body).code is None


@responses.activate
def test_accept_edit_error_includes_body(client):
    '''Regression: accept_edit previously never interpolated resp.text.'''
    responses.add(
        responses.POST,
        BASE + 'edits/some-uuid/accept',
        json={'msg': 'Not found'},
        status=404,
    )
    with pytest.raises(SaplingError) as exc_info:
        client.accept_edit('some-uuid', session_id='s1')
    assert 'Not found' in str(exc_info.value)


@responses.activate
def test_accept_edit_success_returns_none(client):
    responses.add(responses.POST, BASE + 'edits/some-uuid/accept', body='', status=200)
    assert client.accept_edit('some-uuid') is None


@responses.activate
def test_reject_edit_success_returns_none(client):
    responses.add(responses.POST, BASE + 'edits/some-uuid/reject', body='', status=200)
    assert client.reject_edit('some-uuid') is None


@responses.activate
def test_accept_complete_sends_string_session_id(client):
    '''Regression: session_id fallback must be a str, not a uuid.UUID.'''
    responses.add(responses.POST, BASE + 'complete/c-uuid/accept', body='', status=200)
    client.accept_complete('c-uuid', 'the query', 'the completion')
    body = _last_request_body()
    assert isinstance(body['session_id'], str)
    assert body['session_id'] == client.default_session_id
    assert body['context'] == {'query': 'the query', 'completion': 'the completion'}


@responses.activate
def test_strict_detector_checks_support_before_every_request(client):
    models = BASE + 'aidetect/models'
    responses.add(responses.GET, models, json={'supports_strict_version': True})
    result = {'score': 0.17, 'version': 'model-a', 'language_supported': False}
    responses.add(responses.POST, BASE + 'aidetect', json={'results': [result] * 2})
    responses.add(responses.POST, BASE + 'url-aidetect', json=result)
    assert client.aidetect(('A', 'B'), version='model-a', strict_version=True,
                           zero_retention=True) == {'results': [result] * 2}
    assert _last_request_body() == {
        'key': API_KEY, 'texts': ['A', 'B'], 'version': 'model-a', 'strict_version': True,
        'zero_retention': True,
    }
    url = 'https://example.org/post'
    assert client.url_aidetect(url, version='model-a', strict_version=True) == result
    assert _last_request_body() == {
        'key': API_KEY, 'url': url, 'version': 'model-a', 'strict_version': True,
    }
    assert [call.request.method for call in responses.calls] == ['GET', 'POST'] * 2
    responses.replace(responses.GET, models, json={'supports_strict_version': False})
    with pytest.raises(ValueError, match='support'):
        client.aidetect('A', version='model-a', strict_version=True)
    assert [call.request.method for call in responses.calls] == ['GET', 'POST'] * 2 + ['GET']


@pytest.mark.parametrize('catalog', [{}, {'supports_strict_version': 'true'}])
@responses.activate
def test_strict_detector_requires_compatible_server_before_sending_input(catalog):
    client = SaplingClient(API_KEY, hostname='https://example.org/', pathname='custom')
    models = 'https://example.org/custom/aidetect/models'
    responses.add(responses.GET, models, json=catalog)
    with pytest.raises(ValueError, match='support'):
        client.url_aidetect('https://example.org/post', version='v1', strict_version=True)
    assert len(responses.calls) == 1
    req = responses.calls[0].request
    assert req.url == models and req.body is None and 'Authorization' not in req.headers


@responses.activate
def test_strict_detector_validates_arguments_before_network(client):
    for version in (None, '   ', ' v1', 123):
        with pytest.raises(ValueError, match='version'):
            client.aidetect('A', version=version, strict_version=True)
    with pytest.raises(TypeError, match='boolean'):
        client.aidetect('A', version='v1', strict_version='false')
    assert not responses.calls


@pytest.mark.parametrize('text,reply', [
    ('A', {'version': 'another'}),
    ('A', {'score': 0.25}),
    (['A', 'B'], {'results': [{'version': 'v1'}, {'version': 'v2'}]}),
    (['A', 'B'], {'results': [{'version': 'v1'}]}),
    (['A', 'B'], {}),
])
@responses.activate
def test_strict_detector_rejects_unverified_results(client, text, reply):
    responses.add(responses.GET, BASE + 'aidetect/models', json={'supports_strict_version': True})
    responses.add(responses.POST, BASE + 'aidetect', json=reply)
    with pytest.raises(ValueError, match='strict_version'):
        client.aidetect(text, version='v1', strict_version=True)
    assert len(responses.calls) == 2


@responses.activate
def test_strict_detector_preserves_api_error_and_default_fallback(client):
    fallback = {'version': 'v2', 'score': 0.8, 'warning': 'retired version'}
    responses.add(responses.POST, BASE + 'aidetect', json=fallback)
    responses.add(responses.POST, BASE + 'aidetect', json=fallback)
    assert client.aidetect('A', version='v1') == fallback
    assert _last_request_body() == {'key': API_KEY, 'text': 'A', 'version': 'v1'}
    assert client.aidetect('A', version='v1', strict_version=False) == fallback
    assert _last_request_body()['strict_version'] is False

    responses.add(responses.GET, BASE + 'aidetect/models', json={'supports_strict_version': True})
    responses.add(responses.POST, BASE + 'aidetect', status=400,
                  json={'code': 'aidetect_version_unavailable'})
    with pytest.raises(SaplingError) as exc:
        client.aidetect('A', version='v1', strict_version=True)
    assert exc.value.code == 'aidetect_version_unavailable'
    assert len(responses.calls) == 4


@responses.activate
def test_aidetect_error_includes_body(client):
    '''Regression: aidetect previously never interpolated resp.text.'''
    responses.add(responses.POST, BASE + 'aidetect', json={'msg': 'boom'}, status=500)
    with pytest.raises(SaplingError) as exc_info:
        client.aidetect('some text')
    assert 'boom' in str(exc_info.value)


@responses.activate
def test_rephrase_sends_expected_params(client):
    responses.add(responses.POST, BASE + 'rephrase', json={'results': []}, status=200)
    client.rephrase('hey wuts up', mapping='informal_to_formal', num_results=3)
    body = _last_request_body()
    assert body['text'] == 'hey wuts up'
    assert body['mapping'] == 'informal_to_formal'
    assert body['num_results'] == 3
    assert 'session_id' in body
    # Unset optional params should be omitted.
    assert 'tone_mapping' not in body
    assert 'tense_mapping' not in body


@pytest.mark.parametrize(
    'method,path,payload',
    [
        ('summarize', 'summarize', {'result': 'short'}),
        ('tone', 'tone', {'overall': [], 'results': [], 'sents': []}),
        ('sentiment', 'sentiment', {'overall': [], 'results': [], 'sents': []}),
        ('quality', 'quality', {'score': 3.5}),
        ('langdetect', 'langdetect', {'lang': 'en', 'conf': 0.99}),
        ('profanity', 'profanity', {'toks': ['a'], 'labels': [0]}),
        ('safety', 'safety', {
            'scores': {'toxicity': 0.9}, 'flagged': True,
            'flagged_categories': ['toxicity'], 'threshold': 0.5,
        }),
        ('plagiarism', 'plagiarism', {
            'plagiarism_detected': False, 'similarity': 0.0, 'sources': [],
        }),
    ],
)
@responses.activate
def test_single_text_endpoints(client, method, path, payload):
    responses.add(responses.POST, BASE + path, json=payload, status=200)
    result = getattr(client, method)('some text')
    assert result == payload
    body = _last_request_body()
    assert body == {'key': API_KEY, 'text': 'some text'}


@responses.activate
def test_langdetect_options(client):
    payload = {
        'lang': 'en', 'name': 'English', 'conf': 0.6,
        'candidates': [{'lang': 'en', 'name': 'English', 'conf': 0.6}],
        'segments': [{'start': 0, 'end': 5, 'text': 'Hello', 'lang': 'en', 'name': 'English',
                      'conf': 0.9, 'candidates': [{'lang': 'en', 'name': 'English', 'conf': 0.9}]}],
    }
    responses.add(responses.POST, BASE + 'langdetect', json=payload, status=200)
    result = client.langdetect('Hello', top_k=1, segments=True)
    assert result == payload
    assert _last_request_body() == {'key': API_KEY, 'text': 'Hello', 'top_k': 1, 'segments': True}


@responses.activate
def test_langdetect_batch_list_sent_as_texts(client):
    # A list of texts is the batch form (SAP-397): sent as `texts`, no `text`
    # key, and the {'results': [...]} body comes back untouched.
    batch_response = {'results': [
        {'lang': 'en', 'name': 'English', 'conf': 0.99, 'candidates': []},
        {'lang': 'es', 'name': 'Spanish', 'conf': 0.97, 'candidates': []},
    ]}
    responses.add(responses.POST, BASE + 'langdetect', json=batch_response, status=200)
    result = client.langdetect(['Hello there.', 'Hola.'], top_k=1)
    assert result == batch_response
    assert _last_request_body() == {'key': API_KEY, 'texts': ['Hello there.', 'Hola.'],
                                    'top_k': 1}


@responses.activate
def test_langdetect_batch_tuple_sent_as_list(client):
    responses.add(responses.POST, BASE + 'langdetect',
                  json={'results': [{'lang': 'en'}]}, status=200)
    client.langdetect(('Hello there.',))
    body = _last_request_body()
    assert body['texts'] == ['Hello there.']
    assert 'text' not in body


@responses.activate
def test_hostname_and_pathname_override():
    client = SaplingClient(api_key=API_KEY, hostname='http://localhost:5000', pathname='/api/v1/')
    responses.add(responses.POST, 'http://localhost:5000/api/v1/edits', json={'edits': []}, status=200)
    client.edits('hi')
    assert responses.calls[-1].request.url == 'http://localhost:5000/api/v1/edits'


@pytest.mark.parametrize('hostname,pathname,expected', [
    (None, None, 'https://api.sapling.ai/api/v1/edits'),
    (None, '/api/v2', 'https://api.sapling.ai/api/v2/edits'),
    (None, 'api/v2/', 'https://api.sapling.ai/api/v2/edits'),
    (None, 'api/v2', 'https://api.sapling.ai/api/v2/edits'),
    ('https://host/', None, 'https://host/api/v1/edits'),
    ('https://host/', '/x/', 'https://host/x/edits'),
    ('https://host/prefix/', '/api/v1', 'https://host/prefix/api/v1/edits'),
    ('https://host', '/', 'https://host/edits'),
    ('https://host/', '/', 'https://host/edits'),
])
@responses.activate
def test_hostname_and_pathname_slashes_are_normalized(hostname, pathname, expected):
    client = SaplingClient(api_key=API_KEY, hostname=hostname, pathname=pathname)
    responses.add(responses.POST, expected, json={'edits': []}, status=200)
    client.edits('hi')
    assert responses.calls[-1].request.url == expected


@responses.activate
def test_quality_options(client):
    payload = {
        'score': 3.4,
        'sentences': [{'start': 0, 'end': 5, 'text': 'Hello', 'score': 4.1}],
        'rubric': {
            'overall': 3,
            'dimensions': {'clarity': 4, 'coherence': 3, 'correctness': 3, 'concision': 2},
            'summary': 'Fine.',
            'issues': [{'quote': 'Hello', 'dimension': 'clarity', 'note': 'n',
                        'suggestion': 'Hi', 'start': 0, 'end': 5}],
        },
    }
    responses.add(responses.POST, BASE + 'quality', json=payload, status=200)
    result = client.quality('Hello', sentence_scores=True, rubric=True)
    assert result == payload
    assert _last_request_body() == {'key': API_KEY, 'text': 'Hello',
                                    'sentence_scores': True, 'rubric': True}


@responses.activate
def test_quality_batch_list_sent_as_texts(client):
    # A list of texts is the batch form (SAP-400): sent as `texts`, no `text`
    # key, the same options applied to every item, and the {'results': [...]}
    # body comes back untouched.
    batch_response = {'results': [
        {'score': 4.1},
        {'score': 2.3},
    ]}
    responses.add(responses.POST, BASE + 'quality', json=batch_response, status=200)
    result = client.quality(['First document.', 'Second document.'],
                            sentence_scores=True)
    assert result == batch_response
    assert _last_request_body() == {'key': API_KEY,
                                    'texts': ['First document.', 'Second document.'],
                                    'sentence_scores': True}


@responses.activate
def test_quality_batch_tuple_sent_as_list(client):
    responses.add(responses.POST, BASE + 'quality',
                  json={'results': [{'score': 3.0}]}, status=200)
    client.quality(('First document.',))
    body = _last_request_body()
    assert body['texts'] == ['First document.']
    assert 'text' not in body


@responses.activate
def test_summarize_length_sent_only_when_given(client):
    payload = {'result': 'Short.', 'summary': 'Short.', 'key_points': ['One.'],
               'length': 'short'}
    responses.add(responses.POST, BASE + 'summarize', json=payload, status=200)
    result = client.summarize('A long document.', length='short')
    assert result == payload
    assert _last_request_body() == {'key': API_KEY, 'text': 'A long document.',
                                    'length': 'short'}

    responses.add(responses.POST, BASE + 'summarize', json=payload, status=200)
    client.summarize('A long document.')
    assert 'length' not in _last_request_body()


@responses.activate
def test_summarize_batch_list_sent_as_texts(client):
    # A list of texts is the batch form (SAP-399): sent as `texts`, no `text`
    # key, and the {'results': [...]} body comes back untouched.
    batch_response = {'results': [
        {'result': 'One.', 'summary': 'One.', 'key_points': ['A.'], 'length': 'medium'},
        {'result': 'Two.', 'summary': 'Two.', 'key_points': ['B.'], 'length': 'medium'},
    ]}
    responses.add(responses.POST, BASE + 'summarize', json=batch_response, status=200)
    result = client.summarize(['First document.', 'Second document.'])
    assert result == batch_response
    assert _last_request_body() == {'key': API_KEY,
                                    'texts': ['First document.', 'Second document.']}


@responses.activate
def test_summarize_batch_tuple_sent_as_list(client):
    responses.add(responses.POST, BASE + 'summarize',
                  json={'results': [{'result': 'One.'}]}, status=200)
    client.summarize(('First document.',), length='long')
    body = _last_request_body()
    assert body['texts'] == ['First document.']
    assert body['length'] == 'long'
    assert 'text' not in body


@responses.activate
def test_aidetect_batch_list_sent_as_texts(client):
    # A list of texts is the batch form (SAP-403): sent as `texts`, no `text`
    # key, and the {'results': [...]} body comes back untouched.
    batch_response = {'results': [
        {'score': 0.91, 'text': 'Almost certainly generated.'},
        {'score': 0.08, 'text': 'Plainly human prose.'},
    ]}
    responses.add(responses.POST, BASE + 'aidetect', json=batch_response, status=200)
    result = client.aidetect(['Almost certainly generated.', 'Plainly human prose.'],
                             sent_scores=False)
    assert result == batch_response
    assert _last_request_body() == {'key': API_KEY,
                                    'texts': ['Almost certainly generated.',
                                              'Plainly human prose.'],
                                    'sent_scores': False}


@responses.activate
def test_aidetect_batch_tuple_sent_as_list(client):
    responses.add(responses.POST, BASE + 'aidetect',
                  json={'results': [{'score': 0.5}]}, status=200)
    client.aidetect(('One draft.',))
    body = _last_request_body()
    assert body['texts'] == ['One draft.']
    assert 'text' not in body


@responses.activate
def test_aidetect_optional_params_omitted_by_default(client):
    responses.add(responses.POST, BASE + 'aidetect', json={'score': 0.5}, status=200)
    client.aidetect('Some prose.')
    assert _last_request_body() == {'key': API_KEY, 'text': 'Some prose.'}


@pytest.mark.parametrize('batch,enabled', [(False, True), (True, True), (False, False)])
@responses.activate
def test_aidetect_return_usage(client, batch, enabled):
    text = ['One.', 'Two.'] if batch else 'One.'
    result = {'score': 0.5}
    payload = {'results': [result, result]} if batch else result
    if enabled:
        payload['usage'] = {'characters': 8 if batch else 4}
    responses.add(responses.POST, BASE + 'aidetect', json=payload)
    assert client.aidetect(text, return_usage=enabled) == payload
    assert _last_request_body() == {
        'key': API_KEY, 'texts' if batch else 'text': text, 'return_usage': enabled,
    }


@responses.activate
def test_aidetect_lang_version_zero_retention_sent_when_provided(client):
    responses.add(responses.POST, BASE + 'aidetect', json={'score': 0.5}, status=200)
    client.aidetect('Some prose.', lang='de', version='20261202', zero_retention=True)
    assert _last_request_body() == {'key': API_KEY, 'text': 'Some prose.', 'lang': 'de',
                                    'version': '20261202', 'zero_retention': True}


@responses.activate
def test_aidetect_zero_retention_false_still_sent(client):
    responses.add(responses.POST, BASE + 'aidetect', json={'score': 0.5}, status=200)
    client.aidetect(['One.', 'Two.'], zero_retention=False)
    body = _last_request_body()
    assert body['texts'] == ['One.', 'Two.']
    assert body['zero_retention'] is False


@responses.activate
def test_plagiarism_options(client):
    payload = {
        'plagiarism_detected': True,
        'similarity': 0.567,
        'exact_similarity': 0.567,
        'minor_changes_similarity': 0.0,
        'sources': [],
    }
    responses.add(responses.POST, BASE + 'plagiarism', json=payload, status=200)
    result = client.plagiarism(
        'Sample text to check.',
        min_words=10,
        include_minor_changes=False,
        exclude_quotes=True,
        exclude_bibliography=True,
        exclude_urls=('example.com',),
        max_queries=6,
        zero_retention=True,
    )
    assert result == payload
    assert _last_request_body() == {
        'key': API_KEY,
        'text': 'Sample text to check.',
        'min_words': 10,
        'include_minor_changes': False,
        'exclude_quotes': True,
        'exclude_bibliography': True,
        'exclude_urls': ['example.com'],
        'max_queries': 6,
        'zero_retention': True,
    }


def test_plagiarism_rejects_non_list_exclude_urls(client):
    with pytest.raises(TypeError):
        client.plagiarism('Sample text.', exclude_urls='example.com')
    with pytest.raises(TypeError):
        client.plagiarism('Sample text.', exclude_urls={'host': 'example.com'})


@responses.activate
def test_ner_single_and_batch(client):
    responses.add(responses.POST, BASE + 'ner', json={'entities': [], 'types': []}, status=200)
    assert client.ner('Ada works at Acme.', types=['person', 'organization']) == {
        'entities': [], 'types': [],
    }
    assert _last_request_body() == {
        'key': API_KEY,
        'text': 'Ada works at Acme.',
        'types': ['person', 'organization'],
    }
    client.ner(['First.', 'Second.'])
    assert _last_request_body() == {'key': API_KEY, 'texts': ['First.', 'Second.']}
    with pytest.raises(TypeError):
        client.ner('Ada', types='person')


@responses.activate
def test_styleguide_rules_ruleset_and_batch(client):
    responses.add(responses.POST, BASE + 'styleguide',
                  json={'compliant': True, 'violations': []}, status=200)
    client.styleguide('Click submit.', rules=['Use active voice'])
    assert _last_request_body() == {
        'key': API_KEY, 'text': 'Click submit.', 'rules': ['Use active voice'],
    }
    client.styleguide(['One.', 'Two.'], ruleset='brand-voice')
    assert _last_request_body() == {
        'key': API_KEY, 'texts': ['One.', 'Two.'], 'ruleset': 'brand-voice',
    }
    with pytest.raises(ValueError):
        client.styleguide('Hello')
    with pytest.raises(ValueError):
        client.styleguide('Hello', rules=['r1'], ruleset='rs')
    with pytest.raises(TypeError):
        client.styleguide('Hello', rules='not-a-list')


@responses.activate
def test_manage_styleguide_rulesets():
    samples = []
    client = SaplingClient(API_KEY, hostname='https://example.org/', pathname='/custom',
                           on_rate_limit=samples.append)
    url = 'https://example.org/custom/styleguide/rulesets'
    rules = ['Active voice', {'name': 'Terms', 'description': 'Use plain words.'}]
    saved = {'name': 'House style', 'rules': rules}
    response = {'ruleset': saved, 'created': False}
    responses.add(responses.POST, url, json=response)
    assert client.save_styleguide_ruleset('House style', iter(rules)) == response
    assert _last_request_body() == {'key': API_KEY, **saved}
    with pytest.raises(TypeError):
        client.save_styleguide_ruleset('House style', 'one string')

    responses.add(responses.GET, url, json={'rulesets': [saved]}, headers=LIMIT_HEADERS)
    assert client.styleguide_rulesets() == {'rulesets': [saved]}
    req = responses.calls[-1].request
    assert req.url == url and req.body is None
    assert req.headers['Authorization'] == f'Bearer {API_KEY}'

    responses.add(responses.DELETE, url, json={'deleted': 'House style'}, headers=LIMIT_HEADERS)
    assert client.delete_styleguide_ruleset('House style') == {'deleted': 'House style'}
    assert _last_request_body() == {'key': API_KEY, 'name': 'House style'}
    assert [s['endpoint'] for s in samples] == ['styleguide/rulesets'] * 2
    assert all(call.request.url == url for call in responses.calls)


@responses.activate
def test_ruleset_listing_uses_key_without_authorizing_public_catalog(client, monkeypatch):
    monkeypatch.setattr('requests.sessions.get_netrc_auth', lambda url: ('user', 'example'))
    responses.add(responses.GET, BASE + 'styleguide/rulesets', json={'rulesets': []})
    client.styleguide_rulesets()
    req = responses.calls[-1].request
    assert req.headers['Authorization'] == 'Bearer ' + API_KEY
    assert API_KEY not in req.url and not req.body
    monkeypatch.setattr('requests.sessions.get_netrc_auth', lambda url: None)
    responses.add(responses.GET, BASE + 'aidetect/models', json={'models': []})
    client.aidetect_models()
    assert 'Authorization' not in responses.calls[-1].request.headers
    with pytest.raises(ValueError, match='API key') as exc:
        SaplingClient(API_KEY + '\n').styleguide_rulesets()
    assert API_KEY not in str(exc.value) and len(responses.calls) == 2


@responses.activate
def test_styleguide_ruleset_errors(client):
    url = BASE + 'styleguide/rulesets'
    responses.add(responses.GET, url, status=403)
    with pytest.raises(SaplingError) as err:
        client.styleguide_rulesets()
    assert err.value.status_code == 403
    responses.add(responses.DELETE, url, status=404)
    with pytest.raises(SaplingError) as err:
        client.delete_styleguide_ruleset('Missing')
    assert err.value.status_code == 404


@responses.activate
def test_inclusive_single_and_batch(client):
    responses.add(responses.POST, BASE + 'inclusive',
                  json={'inclusive': True, 'issues': []}, status=200)
    client.inclusive('Each member brings their laptop.', categories=['gender'])
    assert _last_request_body() == {
        'key': API_KEY,
        'text': 'Each member brings their laptop.',
        'categories': ['gender'],
    }
    client.inclusive(('One.', 'Two.'))
    assert _last_request_body() == {'key': API_KEY, 'texts': ['One.', 'Two.']}
    with pytest.raises(TypeError):
        client.inclusive('Hello', categories='gender')


@responses.activate
def test_source_match(client):
    responses.add(responses.POST, BASE + 'source-match',
                  json={'similarity': 0.5, 'matches': []}, status=200)
    sources = [{'id': 's1', 'text': 'Reference document text.'}]
    res = client.source_match('Draft text.', sources=sources, min_words=6, exclude_quotes=True)
    assert res == {'similarity': 0.5, 'matches': []}
    assert _last_request_body() == {
        'key': API_KEY,
        'text': 'Draft text.',
        'sources': sources,
        'min_words': 6,
        'exclude_quotes': True,
    }
    with pytest.raises(TypeError):
        client.source_match('Draft.', sources='not-a-list')


@responses.activate
def test_jd_match(client):
    responses.add(responses.POST, BASE + 'jd-match',
                  json={'score': 0.72, 'level': 'moderate'}, status=200)
    res = client.jd_match('Python engineer resume', 'Looking for Python engineer')
    assert res == {'score': 0.72, 'level': 'moderate'}
    assert _last_request_body() == {
        'key': API_KEY,
        'text': 'Python engineer resume',
        'job_description': 'Looking for Python engineer',
    }


@responses.activate
def test_file_aidetect_sends_bytes_and_basename_only(monkeypatch):
    # A default .netrc entry must not replace the configured API key.
    monkeypatch.setattr('requests.sessions.get_netrc_auth', lambda url: ('user', 'example'))
    samples = []
    client = SaplingClient(API_KEY, hostname='https://example.org/', pathname='custom',
                           on_rate_limit=samples.append)
    endpoint = 'https://example.org/custom/file-aidetect'
    response = {'score': 0.3}  # Older servers omit source metadata.
    responses.add(responses.POST, endpoint, json=response, headers=LIMIT_HEADERS)
    content = b'%PDF-\n\x00\xff\r\n'
    assert client.file_aidetect(content, r'C:\private\folder/draft.PDF') == response
    assert len(responses.calls) == 1 and samples[0]['endpoint'] == 'file-aidetect'
    request = responses.calls[0].request
    assert request.url == endpoint
    assert b'private' not in request.body and b'folder' not in request.body
    assert _upload_parts(request) == ('draft.PDF', content, {})


def _upload_parts(request):
    assert request.headers['Authorization'] == 'Bearer ' + API_KEY
    assert API_KEY not in request.url and API_KEY.encode() not in request.body
    content_type = request.headers['Content-Type']
    assert content_type.startswith('multipart/form-data;')
    header = f'Content-Type: {content_type}\r\n\r\n'.encode('ascii')
    message = BytesParser(policy=policy.default).parsebytes(header + request.body)
    parts = {part.get_param('name', header='Content-Disposition'): part
             for part in message.iter_parts()}
    assert set(parts) == {'file', 'jsonParams'}
    return (parts['file'].get_filename(), parts['file'].get_payload(decode=True),
            json.loads(parts['jsonParams'].get_payload(decode=True)))


@responses.activate
def test_file_aidetect_preflights_each_strict_upload_and_preserves_source(client):
    catalog = BASE + 'aidetect/models'
    responses.add(responses.GET, catalog, json={'supports_strict_version': True})
    responses.add(responses.GET, catalog, json={})
    response = {'version': 'v1', 'source': {'characters': 200000, 'truncated': True},
                'usage': {'characters': 200000}, 'score': 0.4}
    responses.add(responses.POST, BASE + 'file-aidetect', json=response)
    options = dict(strict_version=True, version='v1', zero_retention=True,
                   create_report=False, return_usage=True)
    assert client.file_aidetect(b'content', r'private\draft.docx', **options) == response
    assert _upload_parts(responses.calls[1].request) == ('draft.docx', b'content', options)
    with pytest.raises(ValueError, match='support'):
        client.file_aidetect(b'content', 'draft.docx', **options)
    assert [c.request.method for c in responses.calls] == ['GET', 'POST', 'GET']
    for call in list(responses.calls)[::2]:
        assert not call.request.body and 'Authorization' not in call.request.headers


@responses.activate
def test_file_aidetect_shareable_report_and_false_flags(client):
    response = {'score': 0.1, 'report': {'id': 'example'}}
    responses.add(responses.POST, BASE + 'file-aidetect', json=response)
    options = dict(zero_retention=False, create_report=True, return_usage=False,
                   strict_version=False)
    assert client.file_aidetect(b'content', '/private/file.txt', **options) == response
    assert _upload_parts(responses.calls[0].request) == ('file.txt', b'content', options)


@pytest.mark.parametrize('result', [{'version': 'v2'}, {'score': 0.2}])
@responses.activate
def test_file_aidetect_rejects_unverified_result(client, result):
    responses.add(responses.GET, BASE + 'aidetect/models', json={'supports_strict_version': True})
    responses.add(responses.POST, BASE + 'file-aidetect', json=result)
    with pytest.raises(ValueError, match='strict_version'):
        client.file_aidetect(b'content', 'draft.md', version='v1', strict_version=True)
    assert len(responses.calls) == 2


@pytest.mark.parametrize('status,code', [
    (400, 'aidetect_version_unavailable'), (402, 'payment_required'), (413, 'too_large'),
    (429, 'rate_limited'), (503, 'unavailable'), (307, None), (308, None),
])
@responses.activate
def test_file_aidetect_does_not_replay_uploads(client, status, code):
    responses.add(responses.GET, BASE + 'aidetect/models', json={'supports_strict_version': True})
    responses.add(responses.POST, BASE + 'file-aidetect', status=status, json={'code': code},
                  headers={'Location': 'https://example.org/redirect', 'Retry-After': '10'})
    with pytest.raises(SaplingError) as exc:
        client.file_aidetect(b'content', 'draft.odt', version='v1', strict_version=True)
    assert exc.value.status_code == status and exc.value.code == code
    assert [c.request.method for c in responses.calls] == ['GET', 'POST']


@responses.activate
def test_file_aidetect_rejects_missing_or_unsafe_key_without_echoing_it():
    for key in ('', None, API_KEY + '\r\n', 'invalid ' + API_KEY, API_KEY + '\x00'):
        with pytest.raises(ValueError, match='API key') as exc:
            SaplingClient(key).file_aidetect(b'text', 'test.txt', version='v1', strict_version=True)
        assert API_KEY not in str(exc.value)
    assert not responses.calls


@responses.activate
def test_file_aidetect_rejects_invalid_input_before_network(client):
    for content in ('private.txt', bytearray(b'text'), None):
        with pytest.raises(TypeError, match='bytes'):
            client.file_aidetect(content, 'draft.txt')
    for content in (b'', b'a' * (30 * 1024 * 1024 + 1)):
        with pytest.raises(ValueError):
            client.file_aidetect(content, 'draft.txt', strict_version=True, version='v1')
    with pytest.raises(TypeError, match='filename'):
        client.file_aidetect(b'text', None)
    for name in ('', '/path/', 'draft', '.txt', 'draft.zip', 'a\r\nb.txt', 'a\x00b.txt'):
        with pytest.raises(ValueError):
            client.file_aidetect(b'text', name)
    for field in ('zero_retention', 'create_report', 'strict_version', 'return_usage'):
        with pytest.raises(TypeError, match=field):
            client.file_aidetect(b'text', 'draft.htm', **{field: 'false'})
    for options in (dict(version='v1'), dict(version='v1', strict_version=False),
                    dict(strict_version=True), dict(strict_version=True, version=' '),
                    dict(zero_retention=True, create_report=True)):
        with pytest.raises(ValueError):
            client.file_aidetect(b'text', 'draft.html', **options)
    assert not responses.calls


@responses.activate
def test_url_aidetect(client):
    responses.add(responses.POST, BASE + 'url-aidetect',
                  json={'score': 0.12, 'verdict': 'human'}, status=200)
    res = client.url_aidetect(
        'https://example.com/post',
        sent_scores=False,
        score_string=False,
        version='20261202',
        lang='en',
        zero_retention=True,
    )
    assert res == {'score': 0.12, 'verdict': 'human'}
    assert _last_request_body() == {
        'key': API_KEY,
        'url': 'https://example.com/post',
        'sent_scores': False,
        'score_string': False,
        'version': '20261202',
        'lang': 'en',
        'zero_retention': True,
    }


@responses.activate
def test_aidetect_bulk_honors_custom_endpoint_without_exposing_key_or_job_in_callbacks():
    samples = []
    client = SaplingClient(API_KEY, hostname='https://example.org/', pathname='/custom',
                           on_rate_limit=samples.append)
    root = 'https://example.org/custom/aidetect/bulk'
    items = [{'id': 'record', 'text': 'A synthetic document.'}]
    job = {'bulk_id': 'aede9a4f-aa61-45f5-b27f-82f538d6fde7', 'status': 'queued',
           'total_items': 1, 'total_chars': 21, 'pending': 1, 'succeeded': 0, 'failed': 0}
    responses.add(responses.POST, root, json=job, status=202, headers=LIMIT_HEADERS)
    assert client.aidetect_bulk(items, lang='en', sent_scores=False) == job
    assert _last_request_body() == {'items': items, 'lang': 'en', 'sent_scores': False}
    status = root + '/' + job['bulk_id']
    page = dict(job, offset=0, limit=100, items=[{'index': 0, 'id': 'record', 'status': 'queued'}])
    responses.add(responses.GET, status, json=job, headers=LIMIT_HEADERS)
    responses.add(responses.GET, status + '/results?offset=0&limit=100', json=page,
                  headers=LIMIT_HEADERS)
    assert client.aidetect_bulk_status(job['bulk_id']) == job
    assert client.aidetect_bulk_results(job['bulk_id']) == page
    assert [c.request.method for c in responses.calls] == ['POST', 'GET', 'GET']
    for call in responses.calls:
        assert call.request.headers['Authorization'] == 'Bearer ' + API_KEY
        assert API_KEY not in call.request.url and API_KEY not in str(call.request.body)
    assert [s['endpoint'] for s in samples] == ['aidetect/bulk'] * 2 + ['aidetect/bulk/results']


@responses.activate
def test_aidetect_models_get(client):
    catalog = {'default': '20261202', 'routes': {'en': '20261202'}, 'models': []}
    responses.add(responses.GET, BASE + 'aidetect/models', json=catalog, status=200)
    assert client.aidetect_models() == catalog
    assert responses.calls[-1].request.method == 'GET'


@responses.activate
def test_account_status_and_limits(client):
    responses.add(responses.POST, BASE + 'account/status',
                  json={'allowed': True}, status=200)
    responses.add(responses.POST, BASE + 'account/limits',
                  json={'monthly_quota': None}, status=200)
    assert client.account_status() == {'allowed': True}
    assert _last_request_body() == {'key': API_KEY}
    assert client.account_limits() == {'monthly_quota': None}
    assert _last_request_body() == {'key': API_KEY}


@responses.activate
def test_clean_text_sends_only_given_options(client):
    payload = {'text': 'PayPal', 'changed': True, 'counts': {'invisible': 1},
               'changes': [], 'hidden_messages': []}
    responses.add(responses.POST, BASE + 'ingest/clean_text', json=payload, status=200)
    assert client.clean_text('Pay\u200bPal') == payload
    assert _last_request_body() == {'key': API_KEY, 'text': 'Pay\u200bPal'}

    # An explicit False is sent: it overrides a True default.
    client.clean_text('x', invisible=False, punctuation=True)
    assert _last_request_body() == {
        'key': API_KEY,
        'text': 'x',
        'invisible': False,
        'punctuation': True,
    }


@responses.activate
def test_clean_text_all_options(client):
    responses.add(responses.POST, BASE + 'ingest/clean_text', json={}, status=200)
    client.clean_text('x', invisible=True, whitespace=False, homoglyphs=True,
                      ligatures=False, punctuation=False)
    assert _last_request_body() == {
        'key': API_KEY,
        'text': 'x',
        'invisible': True,
        'whitespace': False,
        'homoglyphs': True,
        'ligatures': False,
        'punctuation': False,
    }


@responses.activate
def test_edits_sends_filter_and_operation_options(client):
    responses.add(responses.POST, BASE + 'edits', json={'edits': []}, status=200)
    client.edits(
        'Two  spaces here.',
        session_id='s1',
        include_error_categories=False,
        operations=('double_spaces',),
        ignore_edit_types=('grammar',),
    )
    body = _last_request_body()
    assert body['include_error_categories'] is False
    assert body['operations'] == ['double_spaces']
    assert body['ignore_edit_types'] == ['grammar']

    with pytest.raises(TypeError):
        client.edits('Two  spaces.', operations='double_spaces')
    with pytest.raises(TypeError):
        client.edits('Two  spaces.', ignore_edit_types='grammar')


@responses.activate
def test_aidetect_sends_min_words_and_create_report(client):
    responses.add(
        responses.POST,
        BASE + 'aidetect',
        json={'score': 0.2, 'verdict': 'insufficient_text', 'report': None},
        status=200,
    )
    client.aidetect('Short text.', min_words=50, create_report=True)
    assert _last_request_body() == {
        'key': API_KEY,
        'text': 'Short text.',
        'min_words': 50,
        'create_report': True,
    }

    client.aidetect('Short text.')
    body = _last_request_body()
    assert 'min_words' not in body
    assert 'create_report' not in body


@responses.activate
def test_url_aidetect_sends_create_report(client):
    responses.add(
        responses.POST,
        BASE + 'url-aidetect',
        json={'score': 0.12, 'verdict': 'human', 'report': {'url': 'https://example.com/r/1'}},
        status=200,
    )
    client.url_aidetect('https://example.com/post', create_report=True)
    assert _last_request_body() == {
        'key': API_KEY,
        'url': 'https://example.com/post',
        'create_report': True,
    }

    client.url_aidetect('https://example.com/post')
    assert 'create_report' not in _last_request_body()


@responses.activate
def test_account_status_include_service_improvement_query(client):
    responses.add(
        responses.POST,
        BASE + 'account/status',
        json={'api_access': True, 'training_opt_out': True},
        status=200,
    )
    res = client.account_status(include_service_improvement=True)
    assert res == {'api_access': True, 'training_opt_out': True}
    assert responses.calls[-1].request.url == BASE + 'account/status?include_service_improvement=true'
    assert _last_request_body() == {'key': API_KEY}

    res2 = client.account_status(include_service_improvement=False)
    assert res2 == {'api_access': True, 'training_opt_out': True}
    assert responses.calls[-1].request.url == BASE + 'account/status'
    assert _last_request_body() == {'key': API_KEY}


@pytest.mark.parametrize('method,path,params,result', [
    ('statistics', 'statistics', {'text': 'Hi'}, {'words': 1}),
    ('statistics', 'statistics', {'text': 'Bonjour', 'lang': 'auto'}, {'lang': 'fr'}),
    ('thesaurus', 'thesaurus', {'query': 'pet'}, {'neighbors': [[0.8, 'dog']]}),
    ('api_usage', 'reporting/api_usage', {}, {'total_characters': 10}),
    ('api_usage', 'reporting/api_usage', {'start_days_back': 0, 'end_days_back': 0},
     {'total_characters': 0}),
])
@responses.activate
def test_analysis_and_usage(client, method, path, params, result):
    responses.add(responses.POST, BASE + path, json=result)
    assert getattr(client, method)(**params) == result
    assert _last_request_body() == {'key': API_KEY, **params}


LIMIT_HEADERS = {
    'x-ratelimit-limit': '1000', 'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': '30',
}


@responses.activate
def test_rate_limit_reports_success_and_throttle_without_request_data():
    samples = []
    client = SaplingClient(API_KEY, on_rate_limit=samples.append)
    for status in (200, 429):
        responses.add(responses.POST, BASE + 'statistics', status=status,
                      headers=LIMIT_HEADERS, json={'status': status})
    assert client.statistics('private') == {'status': 200}
    with pytest.raises(SaplingError) as exc:
        client.statistics('private')
    assert exc.value.status_code == 429
    assert samples == [
        {'endpoint': 'statistics', 'status': status, 'limit': 1000, 'remaining': 0,
         'used': 1000, 'reset_seconds': 30}
        for status in (200, 429)
    ]


@responses.activate
def test_rate_limit_omits_missing_or_bad_headers():
    samples = []
    client = SaplingClient(API_KEY, on_rate_limit=samples.append)
    for headers in ({}, {**LIMIT_HEADERS, 'X-RateLimit-Reset': 'bad'},
                    {**LIMIT_HEADERS, 'X-RateLimit-Remaining': '1001'}):
        responses.add(responses.GET, BASE + 'aidetect/models', headers=headers, json={})
        assert client.aidetect_models() == {}
    assert not samples


@responses.activate
def test_observer_failure_preserves_response():
    def broken(sample):
        raise RuntimeError()

    client = SaplingClient(API_KEY, on_rate_limit=broken)
    responses.add(responses.GET, BASE + 'aidetect/models', headers=LIMIT_HEADERS, json={})
    assert client.aidetect_models() == {}
