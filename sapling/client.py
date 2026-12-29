import json
import logging
import ntpath
import time
import uuid
from collections.abc import Iterable

import requests

from . import _bulk


def _styleguide_rules(rules):
    if not isinstance(rules, Iterable) or isinstance(rules, (str, bytes, dict)):
        raise TypeError('rules must be a list of rule strings or {name, description} dicts')
    return list(rules)


class SaplingError(Exception):
    '''
    Raised when the Sapling API returns a non-2xx response.

    :ivar status_code: HTTP status code returned by the API.
    :ivar body: Raw response body returned by the API (may be empty).
    '''

    def __init__(self, status_code, body=None, *, include_body=True):
        self.status_code = status_code
        self.body = body
        super().__init__(f'HTTP {status_code}: {body}' if include_body else f'HTTP {status_code}')

    @property
    def code(self):
        '''The API's error code, or ``None`` if the response had no string code.'''
        body = self.body
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except (ValueError, RecursionError):
                return None
        code = body.get('code') if isinstance(body, dict) else None
        return code if isinstance(code, str) else None


class SaplingClient:
    '''
    Sapling client class. Provides a mapping of Python functions to Sapling HTTP REST APIs.

    :param api_key: 32-character API key
    :type api_key: str
    :param timeout: Timeout in seconds or a ``(connect, read)`` pair. Defaults to 120 seconds.
    :type timeout: float | tuple
    :param hostname: Hostname override for SDK and self-hosted deployments.
    :type hostname: str
    :param pathname: Pathname override for SDK and self-hosted deployments as well as version requirements.
        Leading and trailing slashes are optional.
    :type pathname: str
    :param on_rate_limit: Optional callback receiving a dict of per-response rate-limit
        information, including on HTTP 429. Called only when limit headers are present.
    :type on_rate_limit: callable
    '''

    def __init__(
        self,
        api_key,
        timeout=120,
        hostname=None,
        pathname=None,
        on_rate_limit=None,
    ):
        self.api_key = api_key
        self.on_rate_limit = on_rate_limit
        self.timeout = timeout
        self.hostname = (hostname or 'https://api.sapling.ai').rstrip('/')
        path = (pathname or '/api/v1/').strip('/')
        self.pathname = f'/{path}/' if path else '/'
        self.url_endpoint = self.hostname + self.pathname
        self.default_session_id = str(uuid.uuid4())
        self.session = requests.Session()

    def _report_rate_limit(self, resp, url):
        if self.on_rate_limit is None:
            return
        try:
            limit = int(resp.headers['X-RateLimit-Limit'])
            remaining = int(resp.headers['X-RateLimit-Remaining'])
            reset = int(resp.headers['X-RateLimit-Reset'])
        except (KeyError, ValueError, TypeError):
            return
        if not 0 <= remaining <= limit or reset < 0:
            return
        # Report only the route, never a request URL, feedback ID, key or text.
        route = url[len(self.url_endpoint):].split('?')[0]
        if route.startswith('aidetect/bulk/'):
            route = 'aidetect/bulk/results' if route.endswith('/results') else 'aidetect/bulk'
        if route.startswith(('edits/', 'complete/')):
            route = route.split('/')[0]
        try:
            self.on_rate_limit({
                'endpoint': route,
                'status': resp.status_code,
                'limit': limit,
                'remaining': remaining,
                'used': limit - remaining,
                'reset_seconds': reset,
            })
        except Exception:
            # An observer failure must not make a billable success look retryable.
            logging.getLogger(__name__).warning('Rate-limit callback failed')

    def _parse_response(self, resp, *, include_error_body=True, body=None):
        if not 200 <= resp.status_code < 300:
            text = resp.text if body is None else body.decode('utf-8', errors='replace')
            raise SaplingError(resp.status_code, text, include_body=include_error_body)
        try:
            if body is not None:
                return json.loads(body)
            return resp.json() if resp.content else None
        except ValueError:
            return None

    def _require_bearer_key(self):
        # Reject invalid header values here so a transport error cannot echo the key.
        if (not isinstance(self.api_key, str) or not self.api_key or not self.api_key.isascii()
                or not self.api_key.isprintable() or ' ' in self.api_key):
            raise ValueError('a valid API key is required')

    def _bearer_auth(self, request):
        # Explicit auth keeps requests from substituting credentials from .netrc.
        request.headers['Authorization'] = f'Bearer {self.api_key}'
        return request

    def _request(self, url, data, *, method='POST', upload=None, bearer=False, params=None,
                 poll_deadline=None):
        '''
        Sends JSON or a multipart upload and returns the parsed JSON body.

        :param url: Fully-qualified endpoint URL.
        :type url: str
        :param data: JSON-serializable request body.
        :type data: dict
        :param upload: Optional (filename, bytes) pair for a multipart request.
        :param bearer: Send the key as a bearer token, disable redirects and
            omit error bodies from the exception message. The body is still
            available through ``SaplingError.body`` for private inspection.
        :param params: Optional query parameters.
        :param poll_deadline: Optional monotonic deadline for a read-only status poll.
        :rtype: dict, list, or None
        :raises SaplingError: If the API responds with a non-2xx status code.
        '''
        options = {}
        if bearer or upload is not None:
            # A redirect can replay both the private key and the document.
            options.update(auth=self._bearer_auth, allow_redirects=False)
        if upload is not None:
            options.update(data={'jsonParams': json.dumps(data)}, files={'file': upload})
        elif data is not None:
            options['json'] = data
        if params is not None:
            options['params'] = params
        body = None
        if poll_deadline is None:
            resp = self.session.request(method, url, timeout=self.timeout, **options)
        else:
            def read_status():
                timeout = _bulk.poll_timeout(self.timeout, _bulk.remaining(poll_deadline))
                return self.session.request('GET', url, timeout=timeout, stream=True, **options)

            resp, body = _bulk.read_poll(poll_deadline, read_status)
        self._report_rate_limit(resp, url)
        return self._parse_response(resp, include_error_body=not bearer, body=body)

    def _get(self, url, *, auth=None):
        '''
        Issues a GET request to the Sapling API and returns the parsed JSON body.

        :param url: Fully-qualified endpoint URL.
        :type url: str
        :rtype: dict, list, or None
        :raises SaplingError: If the API responds with a non-2xx status code.
        '''
        resp = self.session.get(
            url,
            auth=auth,
            timeout=self.timeout,
        )
        self._report_rate_limit(resp, url)
        return self._parse_response(resp)

    def edits(
        self,
        text,
        session_id=None,
        lang=None,
        variety=None,
        medical=None,
        auto_apply=False,
        advanced_edits=None,
        user_id=None,
        is_anon_user=None,
        include_error_categories=None,
        operations=None,
        ignore_edit_types=None,
        include_banned_phrases=None,
    ):
        '''
        Fetches edits (including for grammar and spelling) for provided text.

        :param text: Text to process for edits.
        :type text: str
        :param session_id: Unique name or UUID of document or portion of text that is being checked
        :type session_id: str
        :param lang: 2 letter ISO 639-1 language code
        :type lang: str
        :param variety: Specifies regional English variety preference. Defaults to the configuration in the user Sapling dashboard.
        :type variety: str
        :param medical: If true, the backend will apply Sapling's medical dictionary.
        :type medical: bool
        :param auto_apply: Whether to return a field with edits applied to the text
        :type auto_apply: bool
        :param advanced_edits: Additional edit configurations
        :type advanced_edits: dict
        :param user_id: Track IDs representing your end users
        :type user_id: str
        :param is_anon_user: If user_id represents a logged-in or anonymous user
        :type is_anon_user: bool
        :param include_error_categories: If False, omit error_type, general_error_type,
            and classifier-generated descriptions (API default True).
        :type include_error_categories: bool
        :param operations: Optional extra passes such as ``['double_spaces']``
            (supported: ``capitalize``, ``punctuate``, ``fixspaces``, ``split``,
            ``double_spaces``).
        :type operations: list[str]
        :param ignore_edit_types: Optional edit categories to exclude from results
            (e.g. ``['grammar']``, ``['punctuation']``, ``['whitespace']``).
        :type ignore_edit_types: list[str]
        :param include_banned_phrases: Set to True to flag banned phrases and include
            ``style_rule`` metadata (type and source) on personal and team style edits.
            Banned phrases have ``replacement=None`` and are left intact by
            ``auto_apply``. An empty string still means a deletion.
        :type include_banned_phrases: bool
        :rtype: dict
        :return:
            - edits: List of Edits:
                - sentence: Unedited sentence
                - sentence_start: Offset of sentence from start of text
                - start: Offset of edit start relative to sentence
                - end: Offset of edit end relative to sentence
                - replacement: Suggested replacement
                - error_type: Error type
                - general_error_type: General Error type
            - applied_text: Transformed text if auto_apply is set.

        Supported languages:
            - `de`:  German (Deutsch)
            - `el`:  Greek (Ελληνικά)
            - `en`:  English (US/UK/CA/AU)
            - `es`:  Spanish (Español)
            - `fr`:  French  (Français) (`fr-fr` and `fr-ca` coming soon)
            - `it`:  Italian (Italiano)
            - `jp`:  Japanese (日本語)
            - `ko`:  Korean (한국어)
            - `nl`:  Dutch (Nederlands)
            - `pl`:  Polish (Polski)
            - `pt`:  Portuguese (Português) (`pt-pt` and `pt-br` coming soon)
            - `sv`:  Swedish (Svenska)
            - `tl`:  Tagalog
            - `zh`:  Chinese (中文)

        Supported varieties:
            - `us-variety`: American English
            - `gb-variety`: British English
            - `au-variety`: Australian English
            - `ca-variety`: Canadian English
            - `s-variety`: Simplified Chinese
            - `t-variety`: Traditional Chinese
            - `null-variety`: Don't suggest changes based on English variety

        Supported advanced_edit options:
            - advanced_edits
            - adverbs
            - simplifications
            - hard_to_read
            - qualifiers
            - voice
            - dei
            - gender
            - gender_pronoun
            - gender_noun
            - gender_id
            - sensitivity
            - disability
            - age
            - race
            - social_class
            - violence
        '''

        url = self.url_endpoint + 'edits'
        session_id = session_id or self.default_session_id
        data = {
            'key': self.api_key,
            'text': text,
            'session_id': session_id,
        }
        if lang is not None:
            data['lang'] = lang
        if variety is not None:
            data['variety'] = variety
        if medical is not None:
            data['medical'] = medical
        if auto_apply is not None:
            data['auto_apply'] = auto_apply
        if advanced_edits is not None:
            data['advanced_edits'] = advanced_edits

        if user_id is not None:
            data['user_id'] = user_id
        if is_anon_user is not None:
            data['is_anon_user'] = is_anon_user
        if include_error_categories is not None:
            data['include_error_categories'] = include_error_categories
        if include_banned_phrases is not None:
            data['include_banned_phrases'] = include_banned_phrases
        if operations is not None:
            if (not isinstance(operations, Iterable)
                    or isinstance(operations, (str, bytes, dict))):
                raise TypeError('operations must be a list of operation strings')
            data['operations'] = list(operations)
        if ignore_edit_types is not None:
            if (not isinstance(ignore_edit_types, Iterable)
                    or isinstance(ignore_edit_types, (str, bytes, dict))):
                raise TypeError('ignore_edit_types must be a list of edit type strings')
            data['ignore_edit_types'] = list(ignore_edit_types)

        return self._request(url, data)

    def accept_edit(
        self,
        edit_uuid,
        session_id=None,
        user_id=None,
    ):
        '''
        Use this API endpoint to have Sapling adapt its system over time.

        Each suggested edit has an edit UUID. You can pass this information back to Sapling to
        indicate the edit suggestion was helpful.
        For each unique edit in each document, use the accept or reject API endpoint only once in total.

        :param edit_uuid: Opaque UUID of the edit returned from the edits endpoint
        :type edit_uuid: str, uuid
        :param session_id: Unique name or UUID of text that is being processed
        :type session_id: str
        :param user_id: Track IDs representing your end users
        :type user_id: str
        '''
        url = f'{self.url_endpoint}edits/{edit_uuid}/accept'
        session_id = session_id or self.default_session_id
        data = {
            'key': self.api_key,
            'session_id': session_id,
        }

        if user_id is not None:
            data['user_id'] = user_id

        self._request(url, data)

    def reject_edit(
        self,
        edit_uuid,
        session_id=None,
        user_id=None,
    ):
        '''
        Use this API endpoint to have Sapling not recommend the same edit anymore.

        Each suggested edit has an edit UUID. You can pass this information back to Sapling to
        indicate the edit suggestion was not helpful.
        For each unique edit in each document, use the accept or reject API endpoint only once in total.

        :param edit_uuid: Opaque UUID of the edit returned from the edits endpoint
        :type edit_uuid: str, uuid
        :param session_id: Unique name or UUID of text that is being processed
        :type session_id: str
        :param user_id: Track IDs representing your end users
        :type user_id: str
        '''
        url = f'{self.url_endpoint}edits/{edit_uuid}/reject'
        session_id = session_id or self.default_session_id
        data = {
            'key': self.api_key,
            'session_id': session_id,
        }

        if user_id is not None:
            data['user_id'] = user_id

        self._request(url, data)

    def spellcheck(
        self,
        text,
        session_id=None,
        min_length=None,
        multiple_edits=None,
        lang=None,
        auto_apply=False,
        variety=None,
        user_data=None,
        user_id=None,
        is_anon_user=None
    ):
        '''
        Fetches spelling (no grammar or phrase level) edits for provided text.

        :param text: Text to process for edits.
        :type text: str
        :param session_id: Unique name or UUID of document or portion of text that is being checked
        :type session_id: str
        :param min_length: Default is 3. Minimum character length of words to suggest corrections for. Setting this too low will result in much higher false positives.
        :type min_length: int
        :param multiple_edits: Default is false. If true, will return `candidates` field containing list of other potential corrections for each error.
        :type multiple_edits: bool
        :param lang: Default is English. Specify a language to spellcheck the text against.
        :type lang: str
        :param auto_apply: Whether to return a field with edits applied to the text. Cannot be set with multiple_edits option.
        :type auto_apply: bool
        :param user_data: Optional custom data (e.g. a personal dictionary) to inform spellchecking.
        :type user_data: dict
        :param variety: Specifies regional English variety preference. Defaults to the configuration in the user Sapling dashboard.
        :type variety: str
        :param user_id: Track IDs representing your end users
        :type user_id: str
        :param is_anon_user: If user_id represents a logged-in or anonymous user
        :type is_anon_user: bool

        :rtype: list[dict]

        Supported languages:
            - `en`: English
            - `ar`: عربي
            - `bg`: български
            - `ca`: català
            - `cs`: čeština
            - `da`: dansk
            - `de`: Deutsch
            - `el`: Ελληνικά
            - `es`: español
            - `et`: eesti keel
            - `fa`: فارسی
            - `fi`: suomi
            - `fr`: français (`fr-fr` and `fr-ca` coming soon)
            - `he`: עִבְרִית
            - `hi`: हिन्दी",
            - `hr`: hrvatski,
            - `hu`: magyar nyelv
            - `id`: bahasa Indonesia
            - `is`: íslenska
            - `it`: italiano
            - `jp/ja`: 日本語
            - `ko`: 한국어
            - `lt`: lietuvių kalba
            - `lv`: latviešu valoda
            - `nl`: Nederlands
            - `no`: norsk
            - `pl`: polski
            - `pt`: português
            - `ro`: limba română
            - `ru`: русский
            - `sk`: slovenčina
            - `sq`: shqip
            - `sr`: srpski
            - `sv`: svenska
            - `th`: ภาษาไทย
            - `tl`: Tagalog / ᜆᜄᜎᜓᜄ᜔
            - `tr`: Türkçe
            - `uk`: Українська мова
            - `vi`: Tiếng Việt
            - `zh`: 中文


        Supported varieties:
            - `us-variety`: American English
            - `gb-variety`: British English
            - `au-variety`: Australian English
            - `ca-variety`: Canadian English
            - `s-variety`: Simplified Chinese
            - `t-variety`: Traditional Chinese
            - `null-variety`: Don't suggest changes based on English variety

        '''
        url = self.url_endpoint + 'spellcheck'
        session_id = session_id or self.default_session_id
        data = {
            'key': self.api_key,
            'text': text,
            'session_id': session_id,
        }

        if min_length is not None:
            data['min_length'] = min_length
        if multiple_edits is not None:
            data['multiple_edits'] = multiple_edits
        if lang is not None:
            data['lang'] = lang
        if auto_apply is not None:
            data['auto_apply'] = auto_apply
        if variety is not None:
            data['variety'] = variety
        if user_data is not None:
            data['user_data'] = user_data

        if user_id is not None:
            data['user_id'] = user_id
        if is_anon_user is not None:
            data['is_anon_user'] = is_anon_user

        return self._request(url, data)


    def complete(
        self,
        query,
        session_id=None,
    ):
        '''
        Provides predictions of the next few characters or words

        :param query: Text to get completions against.
        :type query: str
        :param session_id: Unique name or UUID of document or portion of text that is being checked
        :type session_id: str
        '''
        url = self.url_endpoint + 'complete'
        session_id = session_id or self.default_session_id
        data = {
            'key': self.api_key,
            'query': query,
            'session_id': session_id,
        }

        return self._request(url, data)

    def accept_complete(
        self,
        complete_uuid,
        query,
        completion,
        session_id=None,
    ):
        '''
        Use this API endpoint to have Sapling improve completions over time.

        Each suggested autocomplete has a UUID. You can pass this information back to Sapling to
        indicate the suggestion was helpful.

        :param complete_uuid: Opaque UUID of the edit returned from the complete endpoint.
        :type complete_uuid: str, uuid
        :param query: The query text passed to the complete endpoint.
        :type query: str
        :param completion: The suggested completion text returned from the complete endpoint.
        :type completion: str
        '''
        url = f'{self.url_endpoint}complete/{complete_uuid}/accept'
        session_id = session_id or self.default_session_id
        data = {
            'key': self.api_key,
            'session_id': session_id,
            'context': {
                'query': query,
                'completion': completion,
            }
        }
        self._request(url, data)

    def _detector_request(self, url, data, strict_version, *, upload=None):
        if strict_version is not None:
            if not isinstance(strict_version, bool):
                raise TypeError('strict_version must be a boolean')
            data['strict_version'] = strict_version
        options = {'upload': upload} if upload is not None else {}
        if not strict_version:
            return self._request(url, data, **options)

        version = data.get('version')
        if not isinstance(version, str) or not version.strip() or version != version.strip():
            raise ValueError('strict_version requires an explicit detector version')

        # A rollback between batches can leave a server that ignores strict_version.
        # Check each time. A shared HTTP cache can still serve an older catalog,
        # so also verify every returned version before passing results to the caller.
        catalog = self.aidetect_models()
        if not isinstance(catalog, dict) or catalog.get('supports_strict_version') is not True:
            raise ValueError('server does not advertise strict_version support')

        response = self._request(url, data, **options)
        if 'texts' in data:
            results = response.get('results') if isinstance(response, dict) else None
            if not isinstance(results, list) or len(results) != len(data['texts']):
                raise ValueError('strict_version cannot verify an incomplete detector batch')
        else:
            results = [response]
        if any(not isinstance(item, dict) or item.get('version') != version for item in results):
            raise ValueError('strict_version could not verify the requested detector version')
        return response

    def aidetect(
        self,
        text,
        sent_scores=None,
        version=None,
        lang=None,
        zero_retention=None,
        min_words=None,
        create_report=None,
        strict_version=None,
        return_usage=None,
    ):
        '''
        Score a piece of text on how likely it was generated by AI.

        :param text: Text to score for AI-generated content (up to 200,000
            characters). Pass a list or tuple of 1-10 strings to score a batch
            in one request (sent as the API's ``texts`` parameter; the same
            options apply to every item, and the combined length is capped at
            200,000 characters). A batch response is ``{'results': [...]}``
            with one single-response-shaped dict per input, in order.
        :type text: str | list[str]
        :param sent_scores: If true, each sentence will also be scored individually.
        :type sent_scores: bool
        :param version: Optional AI detector model version to pin (see
            :meth:`aidetect_models`).
        :type version: str
        :param strict_version: Set to True to require this exact ``version`` for
            every result. Checks server support with an unbilled catalog GET
            before each scoring request, including each batch. The server
            validates the pin on each call. Omit to keep normal model routing.
        :type strict_version: bool
        :raises ValueError: Missing pin, missing server support or unverified result.
        :raises SaplingError: API errors, including ``aidetect_version_unavailable``.
        :param lang: Optional ISO 639-1 language code (or ``auto``).
        :type lang: str
        :param zero_retention: If True, the text is not cached or retained.
        :type zero_retention: bool
        :param min_words: Optional minimum word count (1-1000). Texts below this
            threshold receive ``verdict='insufficient_text'``.
        :type min_words: int
        :param create_report: If True, save a shareable report link in ``report``
            (single-text private-key requests only; incompatible with
            ``zero_retention=True``).
        :type create_report: bool
        :param return_usage: Request the top-level ``usage.characters`` count
            submitted for metering, once per request including a batch. The
            count precedes repeat-request deduplication. See
            `per-request usage <https://sapling.ai/docs/api/api-reporting/#per-request-usage>`_.
        :type return_usage: bool

        :rtype: dict
        :return:
            - score: float between 0 and 1, probability that text is AI generated
            - sentence_scores: If sent_scores is set, will return a list of scores per sentence.
            - text: text that was processed

        '''
        url = f'{self.url_endpoint}aidetect'
        data = {
            'key': self.api_key,
        }
        # A list/tuple of texts is the batch form: one request, one result per
        # item ({'results': [...]}), same options applied to every item.
        if isinstance(text, (list, tuple)):
            data['texts'] = list(text)
        else:
            data['text'] = text
        if sent_scores is not None:
            data['sent_scores'] = sent_scores
        if version is not None:
            data['version'] = version
        if lang is not None:
            data['lang'] = lang
        if zero_retention is not None:
            data['zero_retention'] = zero_retention
        if min_words is not None:
            data['min_words'] = min_words
        if create_report is not None:
            data['create_report'] = create_report
        if return_usage is not None:
            data['return_usage'] = return_usage
        return self._detector_request(url, data, strict_version)

    def simplify(
        self,
        text,
        reading_level=None,
        preserve_terms=None,
        lang=None,
    ):
        '''
        Rewrites a text in plain language at a target reading level, keeping
        all of its content, structure and language — nothing is summarized or
        dropped. The response includes a deterministic before/after
        readability block (Flesch-Kincaid grade and reading ease) when the
        text's language supports it, so the improvement is verifiable.

        Example::

            client.simplify(
                'The party of the first part shall remit payment within '
                'thirty (30) days of receipt of the invoice.',
                reading_level='plain',
                preserve_terms=['invoice'],
            )
            # {'simplified': 'You must pay within 30 days of getting '
            #                'the invoice.',
            #  'reading_level': 'plain', 'lang': 'en',
            #  'readability': {'before': {'grade': 12.3, 'ease': 42.1},
            #                  'after': {'grade': 5.8, 'ease': 78.4}}}

        :param text: Text to simplify, up to 5,000 characters. Sent to the
            model as submitted — markup and line structure are preserved, not
            stripped.
        :type text: str
        :param reading_level: Target audience: ``'plain'`` (plain-language
            style for a general audience, the API default), ``'elementary'``
            (~US grade 3-5), ``'middle_school'`` (~grade 6-8) or
            ``'high_school'`` (~grade 9-10).
        :type reading_level: str
        :param preserve_terms: Up to 20 terms (each up to 100 characters) the
            rewrite must keep exactly as written — product names, defined
            legal terms. A rewrite that drops one is refused server-side
            rather than returned.
        :type preserve_terms: list[str]
        :param lang: ISO 639-1 code used to pick the readability formula for
            the before/after scores. Omit for auto-detection (falls back to
            ``'en'``). The rewrite itself always stays in the text's own
            language.
        :type lang: str
        :raises TypeError: If ``preserve_terms`` is a single string rather
            than a list/tuple of terms.
        :rtype: dict
        :return:
            - simplified: The rewritten text, structure preserved.
            - reading_level: The reading level that was applied.
            - lang: The language the readability scores were computed for
              (detected when not supplied).
            - readability: ``{'before': {'grade', 'ease'}, 'after': {'grade',
              'ease'}}`` Flesch-Kincaid scores, present when the language
              supports readability scoring.
        '''
        # A bare string would silently be split into one-character terms;
        # fail loudly instead (same guard as extract/classify).
        if preserve_terms is not None and (
                not isinstance(preserve_terms, Iterable)
                or isinstance(preserve_terms, (str, bytes, dict))):
            raise TypeError('preserve_terms must be a list of strings')
        url = f'{self.url_endpoint}simplify'
        data = {
            'key': self.api_key,
            'text': text,
        }
        if reading_level is not None:
            data['reading_level'] = reading_level
        if preserve_terms is not None:
            data['preserve_terms'] = list(preserve_terms)
        if lang is not None:
            data['lang'] = lang
        return self._request(url, data)
    def chunk_text(
        self,
        text,
        max_length,
        step_size=None,
    ):
        '''
        Break an input text into blocks of length of most max_length. When splitting the text, the API follows the following preference stack:

        page break > paragraph breaks > line breaks > tabs > punctuation > all other whitespace

        :param text: Text to be chunked
        :type text: str
        :param max_length: Maximum length of text segments.
        :type max_length: integer
        :param step_size: Size of window to look for split points.
        :type step_size: integer
        :rtype: dict
        :return:
            - chunks: List of resulting chunks
        '''
        url = f'{self.url_endpoint}ingest/chunk_text'
        data = {
            'key': self.api_key,
            'text': text,
            'max_length': max_length
        }
        if step_size is not None:
            data['step_size'] = step_size
        return self._request(url, data)

    def chunk_html(
        self,
        html,
        max_length,
        step_size=None,
    ):
        '''
        Break an input text into blocks of length of most max_length. When splitting the text, the API follows the following preference stack:

        page break > paragraph breaks > line breaks > tabs > punctuation > all other whitespace

        Note: This endpoint not only breaks up the HTML but also discards all HTML tags, resulting in plain text.

        :param html: HTML to be chunked
        :type html: str
        :param max_length: Maximum length of text segments.
        :type max_length: integer
        :param step_size: Size of window to look for split points.
        :type step_size: integer
        :rtype: dict
        :return:
            - chunks: List of resulting chunks representing the segmented text contained within the HTML
        '''
        url = f'{self.url_endpoint}ingest/chunk_html'
        data = {
            'key': self.api_key,
            'html': html,
            'max_length': max_length
        }
        if step_size is not None:
            data['step_size'] = step_size
        return self._request(url, data)

    def clean_text(
        self,
        text,
        invisible=None,
        whitespace=None,
        homoglyphs=None,
        ligatures=None,
        punctuation=None,
    ):
        '''
        Cleans text before you store it, index it or send it to an LLM. Removes invisible
        characters and hidden payloads ("ASCII smuggling" in Unicode tag characters, or bytes
        encoded in variation selectors after an emoji), normalizes unusual spaces and line
        endings, and folds look-alike letters and ligatures. Each change is reported, and any
        removed hidden payload is decoded into ``hidden_messages``; treat that text as
        untrusted. Deterministic and not billed.

        Each option is a boolean; leave it as None to use the API default.

        :param text: Text to clean (up to 200,000 characters)
        :type text: str
        :param invisible: Remove invisible and format characters and hidden payloads.
            Defaults to True.
        :type invisible: bool
        :param whitespace: Normalize unusual spaces, line endings and control characters.
            Defaults to True.
        :type whitespace: bool
        :param homoglyphs: Fold look-alike letters from other alphabets to ASCII.
            Defaults to True.
        :type homoglyphs: bool
        :param ligatures: Expand ligatures such as U+FB01 to their letters. Defaults to True.
        :type ligatures: bool
        :param punctuation: Straighten curly quotes, dashes and the ellipsis to ASCII.
            Defaults to False.
        :type punctuation: bool
        :rtype: dict
        :return:
            - text: Cleaned text
            - changed: Whether anything was changed
            - counts: Number of changes per category (invisible, hidden, control, whitespace,
              homoglyphs, ligatures, punctuation)
            - changes: Distinct changes, most frequent first, each with code_point, name,
              category, action, replacement and count
            - hidden_messages: Decoded hidden payloads, each with kind, start (offset into
              the input in code points) and text
        '''
        url = f'{self.url_endpoint}ingest/clean_text'
        data = {
            'key': self.api_key,
            'text': text,
        }
        options = {
            'invisible': invisible,
            'whitespace': whitespace,
            'homoglyphs': homoglyphs,
            'ligatures': ligatures,
            'punctuation': punctuation,
        }
        for name, value in options.items():
            if value is not None:
                data[name] = value
        return self._request(url, data)

    def postprocess(
        self,
        text,
        session_id,
        operations,
    ):
        '''
        Performs a variety of operations that are useful for working with the outputs of an NLP (whether human or AI) system. These include:
            - Fixing or restoring punctuation
            - Fixing capitalization
            - Fixing or restoring whitespace

        Example use cases include repairing transcriptions or captions.

        :param text: Text to postprocess
        :type text: str
        :param session_id: Unique name or UUID of document or portion of text that is being chunked
        :type text: str
        :param operations: Operations to apply. The currently accepted operations are:
            - capitalize
            - punctuate
            - fixspaces

        :type operations: list[str]
        :rtype: list[dict]
        :return:
            Same as the edits endpoint:
            - sentence: Unedited sentence
            - sentence_start: Offset of sentence from start of text
            - start: Offset of edit start relative to sentence
            - end: Offset of edit end relative to sentence
            - replacement: Suggested replacement
            - error_type: Error type
            - general_error_type: General Error type
        '''
        url = f'{self.url_endpoint}postprocess'
        data = {
            'key': self.api_key,
            'text': text,
            'session_id': session_id,
            'operations': operations,
        }
        return self._request(url, data)

    def rephrase(
        self,
        text,
        mapping=None,
        tone_mapping=None,
        tense_mapping=None,
        num_results=None,
        session_id=None,
    ):
        '''
        Rephrases the input text, optionally applying a style transformation.

        Given an input sentence, returns output sentences that preserve meaning
        but use alternative phrasings or styles.

        :param text: Text to rephrase. Current maximum length is 400 characters.
        :type text: str
        :param mapping: The transformation to apply. Defaults to `paraphrase`.
            Options include: `paraphrase`, `informal_to_formal`, `passive_to_active`,
            `active_to_passive`, `sentence_split`, `expand`, and `switch_tone`.
        :type mapping: str
        :param tone_mapping: Target tone when `mapping` is `switch_tone`. Options
            include: `straightforward`, `confident`, `friendly`, and `empathetic`.
        :type tone_mapping: str
        :param tense_mapping: Target tense transformation, when applicable.
        :type tense_mapping: str
        :param num_results: Number of results to return (currently only for
            `paraphrase`). Minimum 1, maximum 8. Defaults to 5.
        :type num_results: int
        :param session_id: Unique name or UUID of document or portion of text that is being processed
        :type session_id: str
        :rtype: dict
        :return:
            - results: List of rephrases, each with `original`, `replacement`,
              `rephrase_type`, `model_version`, and `hash`.
        '''
        url = self.url_endpoint + 'rephrase'
        session_id = session_id or self.default_session_id
        data = {
            'key': self.api_key,
            'text': text,
            'session_id': session_id,
        }
        if mapping is not None:
            data['mapping'] = mapping
        if tone_mapping is not None:
            data['tone_mapping'] = tone_mapping
        if tense_mapping is not None:
            data['tense_mapping'] = tense_mapping
        if num_results is not None:
            data['num_results'] = num_results
        return self._request(url, data)

    def summarize(
        self,
        text,
        length=None,
    ):
        '''
        Summarizes a longer document, webpage or email thread into a prose
        summary plus key points.

        Example::

            client.summarize(
                'Hi, I was charged twice for my order this month. ...',
                length='short',
            )
            # {'result': 'The customer was double-charged and wants a refund.',
            #  'summary': 'The customer was double-charged and wants a refund.',
            #  'key_points': ['Charged twice for one order.',
            #                 'Requests a refund of the duplicate.'],
            #  'length': 'short'}

        :param text: Input document to summarize, plain text or HTML (tags
            are stripped), up to 20,000 characters. Pass a list or tuple of
            1-10 strings to summarize a batch in one request (sent as the
            API's ``texts`` parameter; combined length up to 20,000
            characters, same ``length`` option applied to every item). A
            batch response is ``{'results': [...]}`` with one
            single-response-shaped dict per input, in order.
        :type text: str | list[str]
        :param length: Optional summary length: ``'short'``, ``'medium'``
            (the default) or ``'long'``.
        :type length: str
        :rtype: dict
        :return:
            - summary: The prose summary.
            - result: Mirrors ``summary`` (the endpoint's original response
              key, kept for backward compatibility).
            - key_points: List of key-point strings.
            - length: The length option the summary was generated with.
        '''
        url = self.url_endpoint + 'summarize'
        data = {
            'key': self.api_key,
        }
        # A list/tuple of texts is the batch form: one request, one result per
        # item ({'results': [...]}), same options applied to every item.
        if isinstance(text, (list, tuple)):
            data['texts'] = list(text)
        else:
            data['text'] = text
        if length is not None:
            data['length'] = length
        return self._request(url, data)

    def extract(
        self,
        text,
        fields,
        context=None,
    ):
        '''
        Extracts structured data from unstructured text: you name the fields you
        want, the API returns their values pulled from the document. Every value is
        grounded in a verbatim span of the input, so this is extraction rather than
        summarization or inference; a field the text does not state is reported
        missing rather than guessed.

        Example::

            client.extract(
                'Invoice INV-1042 for Acme Corp, total $1,299.00, due March 5, 2026.',
                fields=[
                    'invoice_number',
                    {'name': 'total', 'type': 'number', 'description': 'Amount due',
                     'required': True},
                    {'name': 'due_date', 'type': 'date'},
                    'purchase_order',
                ],
                context='A vendor invoice',
            )
            # {'data': {'invoice_number': 'INV-1042', 'total': 1299.0,
            #           'due_date': '2026-03-05', 'purchase_order': None},
            #  'fields': [{'name': 'invoice_number', 'type': 'string',
            #              'value': 'INV-1042', 'evidence': 'Invoice INV-1042',
            #              'found': True},
            #             {'name': 'total', 'type': 'number', 'value': 1299.0,
            #              'evidence': 'total $1,299.00', 'found': True},
            #             {'name': 'due_date', 'type': 'date', 'value': '2026-03-05',
            #              'evidence': 'due March 5, 2026', 'found': True},
            #             {'name': 'purchase_order', 'type': 'string', 'value': None,
            #              'evidence': '', 'found': False}],
            #  'missing': ['purchase_order']}

        :param text: Document to extract from, plain text or HTML (tags are
            stripped), up to 10,000 characters. Pass a list or tuple of 1-10
            strings to extract from a batch in one request (sent as the API's
            ``texts`` parameter; combined length up to 10,000 characters). A batch
            response is ``{'results': [...]}`` with one single-response-shaped
            dict per input, in order.
        :type text: str | list[str]
        :param fields: 1-20 fields to extract. Each entry is either a field name
            (str) or a dict ``{'name': str, 'type': str, 'description': str,
            'required': bool}`` where everything but ``name`` is optional. Names are
            up to 50 characters and must be unique (case-insensitive). ``type`` is
            one of ``'string'`` (the default), ``'number'``, ``'integer'``,
            ``'boolean'``, ``'date'`` or ``'list'``. ``description`` is up to 200
            characters and sharpens ambiguous fields. ``required`` is a hint to the
            model; a required field the text does not state is still reported
            missing, never guessed.
        :type fields: list[str | dict]
        :raises TypeError: If ``fields`` is None, a single string or a dict rather
            than a list/tuple of fields.
        :param context: Up to 500 characters describing what the document is or how
            to read ambiguous fields (e.g. ``'A vendor invoice'``).
        :type context: str
        :rtype: dict
        :return:
            - data: ``{field name: value}`` map. Every requested field is present,
              with ``None`` where the text did not state it. ``date`` values are
              ``YYYY-MM-DD`` strings and ``list`` values are lists of strings.
            - fields: One dict per requested field, in the order requested, with
              ``name``, ``type``, ``value``, the verbatim ``evidence`` span the value
              came from (``''`` when not found) and ``found``.
            - missing: Names of the fields the text did not yield, in request order.
              Finding nothing is a normal, successful response.
        '''
        # A bare string would silently be split into one-character field names,
        # a dict would be reduced to its keys, and a non-iterable (None, an int)
        # would raise an opaque "'int' object is not iterable" from list().
        # Fail loudly with a message that names the right shape instead.
        if (not isinstance(fields, Iterable)
                or isinstance(fields, (str, bytes, dict))):
            raise TypeError('fields must be a list of field names or '
                            '{name, type, description, required} dicts')
        url = self.url_endpoint + 'extract'
        data = {
            'key': self.api_key,
            'fields': list(fields),
        }
        # A list/tuple of texts is the batch form: one request, one result per
        # item ({'results': [...]}), same fields applied to every item.
        if isinstance(text, (list, tuple)):
            data['texts'] = list(text)
        else:
            data['text'] = text
        if context is not None:
            data['context'] = context
        return self._request(url, data)

    def translate(
        self,
        text,
        target_lang,
        source_lang=None,
        formality=None,
    ):
        '''
        Translates text into a target language with an LLM, preserving line
        breaks, markup and placeholders in place. The response reports the
        language the text was actually written in (detected, not assumed from
        the hint).

        Example::

            client.translate(
                'Hello world.\\nSee you at 5pm.',
                target_lang='fr',
            )
            # {'translation': 'Bonjour le monde.\\nÀ 17h.',
            #  'source_lang': 'en', 'source_lang_name': 'English',
            #  'target_lang': 'fr', 'target_lang_name': 'French'}

        :param text: Text to translate, up to 5,000 characters. Markup and
            whitespace are preserved, not stripped. Pass a list or tuple of
            1-10 strings to translate a batch in one request (sent as the
            API's ``texts`` parameter; combined length up to 5,000
            characters, same target/source/formality applied to every item).
            A batch response is ``{'results': [...]}`` with one
            single-response-shaped dict per input, in order.
        :type text: str | list[str]
        :param target_lang: Language to translate into: an ISO 639 code
            (``'fr'``, ``'zh-TW'``) or an English language name
            (``'French'``). Region variants ``zh-CN``/``zh-TW``/``zh-HK``,
            ``pt-BR``/``pt-PT``, ``en-GB``/``en-US``, ``fr-CA`` and ``es-419``
            are supported as targets.
        :type target_lang: str
        :param source_lang: Optional hint for the source language, same forms
            as ``target_lang``. The text itself wins if they disagree.
        :type source_lang: str
        :param formality: Optional register: ``'formal'`` (vous/Sie/usted) or
            ``'informal'`` (tu/du/tú). Omit for the model default.
        :type formality: str
        :rtype: dict
        :return:
            - translation: The translated text, structure preserved.
            - source_lang / source_lang_name: The detected source language
              (``'und'`` and ``None`` when undetermined).
            - target_lang / target_lang_name: The normalized target.
        '''
        url = self.url_endpoint + 'translate'
        data = {
            'key': self.api_key,
            'target_lang': target_lang,
        }
        # A list/tuple of texts is the batch form: one request, one result per
        # item ({'results': [...]}), same options applied to every item.
        if isinstance(text, (list, tuple)):
            data['texts'] = list(text)
        else:
            data['text'] = text
        if source_lang is not None:
            data['source_lang'] = source_lang
        if formality is not None:
            data['formality'] = formality
        return self._request(url, data)

    def tone(
        self,
        text,
    ):
        '''
        Detects the tone of the provided text across 28 fine-grained categories.

        The overall tone is returned along with the tone for each sentence.

        :param text: Text to analyze the tone for.
        :type text: str
        :rtype: dict
        :return:
            - sents: The sentences the text contains.
            - overall: List of ``(probability, tone, emoji)`` tuples for the whole text.
            - results: For each sentence, a list of ``(probability, tone, emoji)`` tuples.
        '''
        url = self.url_endpoint + 'tone'
        data = {
            'key': self.api_key,
            'text': text,
        }
        return self._request(url, data)

    def sentiment(
        self,
        text,
    ):
        '''
        Detects the sentiment (positive, negative, or neutral) of the provided text.

        The overall sentiment is returned along with the sentiment for each sentence.

        :param text: Text to analyze the sentiment for.
        :type text: str
        :rtype: dict
        :return:
            - sents: The sentences the text contains.
            - overall: List of ``(probability, sentiment)`` tuples for the whole text.
            - results: For each sentence, a list of ``(probability, sentiment)`` tuples.
        '''
        url = self.url_endpoint + 'sentiment'
        data = {
            'key': self.api_key,
            'text': text,
        }
        return self._request(url, data)

    def quality(
        self,
        text,
        sentence_scores=None,
        rubric=None,
    ):
        '''
        Computes a quality score for the provided text based on how "surprising"
        the text is to the model. Lower surprisal corresponds to higher scores.
        Optionally also returns a per-sentence breakdown and an LLM-judged rubric.

        :param text: Text to compute a quality score for. The base score is computed
            on the leading ~4,000 characters; the rubric evaluates the whole text
            (up to 20,000 characters). Pass a list or tuple of 1-10 strings to
            score a batch in one request (sent as the API's ``texts`` parameter;
            the same options apply to every item, and with ``rubric`` the
            combined length is capped at 20,000 characters). A batch response is
            ``{'results': [...]}`` with one single-response-shaped dict per
            input, in order.
        :type text: str | list[str]
        :param sentence_scores: If true, also return a 1-5 score for each sentence
            under `sentences`.
        :type sentence_scores: bool
        :param rubric: If true, also return an LLM-judged rubric under `rubric`
            (billed at the Tone rate).
        :type rubric: bool
        :rtype: dict
        :return:
            - score: A score from 1 (low quality) to 5 (high quality).
            - sentences: If sentence_scores is set, list of {start, end, text, score} in
              document order; start/end are character offsets into the text.
            - rubric: If rubric is set, {overall, dimensions: {clarity, coherence,
              correctness, concision}, summary, issues: [{quote, dimension, note,
              suggestion, start, end}]}; scores are integers 1-5.
        '''
        url = self.url_endpoint + 'quality'
        data = {
            'key': self.api_key,
        }
        # A list/tuple of texts is the batch form: one request, one result per
        # item ({'results': [...]}), same options applied to every item.
        if isinstance(text, (list, tuple)):
            data['texts'] = list(text)
        else:
            data['text'] = text
        if sentence_scores is not None:
            data['sentence_scores'] = sentence_scores
        if rubric is not None:
            data['rubric'] = rubric
        return self._request(url, data)

    def langdetect(
        self,
        text,
        top_k=None,
        segments=None,
    ):
        '''
        Identifies the language of the provided text, with optional runner-up
        candidates and a per-segment breakdown for mixed-language text.

        :param text: Text to identify the language for (up to 20,000 characters).
            Pass a list or tuple of 1-10 strings to detect a batch in one
            request (sent as the API's ``texts`` parameter; combined length up
            to 20,000 characters). A batch response is ``{'results': [...]}``
            with one single-response-shaped dict per input, in order.
        :type text: str | list[str]
        :param top_k: Number of language candidates to return, 1-10. Defaults to 3 server-side.
        :type top_k: int
        :param segments: If true, also detect the language of each line/sentence
            of the text and return them under `segments`.
        :type segments: bool
        :rtype: dict
        :return:
            - lang: The detected language code (mostly ISO 639-1).
            - name: English name of the detected language.
            - conf: Confidence score for the detection result.
            - candidates: List of {lang, name, conf} for the top languages, most likely first.
            - segments: If segments is set, list of {start, end, text, lang, name, conf, candidates}
              in document order; start/end are character offsets into the text.
        '''
        url = self.url_endpoint + 'langdetect'
        data = {
            'key': self.api_key,
        }
        # A list/tuple of texts is the batch form: one request, one result per
        # item ({'results': [...]}), same options applied to every item.
        if isinstance(text, (list, tuple)):
            data['texts'] = list(text)
        else:
            data['text'] = text
        if top_k is not None:
            data['top_k'] = top_k
        if segments is not None:
            data['segments'] = segments
        return self._request(url, data)

    def profanity(
        self,
        text,
    ):
        '''
        Checks the provided text for profanity, returning a 0/1 label per token.

        :param text: Text to check for profanity.
        :type text: str
        :rtype: dict
        :return:
            - toks: The tokens (words) detected in the text.
            - labels: For each token, 0 (not profanity) or 1 (profanity).
        '''
        url = self.url_endpoint + 'profanity'
        data = {
            'key': self.api_key,
            'text': text,
        }
        return self._request(url, data)

    def safety(
        self,
        text,
        threshold=None,
        spans=None,
    ):
        '''
        Scores the provided text on seven content-safety categories: toxicity,
        profanity, harassment, hate_speech, self_harm, sexual, and violence.

        :param text: Text to score, up to 20,000 characters. Pass a list or
            tuple of 1-10 strings to score a batch in one request (sent as the
            API's ``texts`` parameter; combined length up to 20,000
            characters). A batch response is ``{'results': [...]}`` with one
            single-response-shaped dict per input, in order.
        :type text: str | list[str]
        :param threshold: Score at or above which a category is flagged.
            Between 0 and 1 inclusive; the API defaults to 0.5.
        :type threshold: float
        :param spans: When True, the response also includes the offending
            passages as spans, each with its text, start/end character offsets
            into the submitted text, per-passage category scores, and
            flagged_categories. The API defaults to False.
        :type spans: bool
        :rtype: dict
        :return:
            - scores: A probability from 0 to 1 for each category.
            - flagged: True if any category scored at or above the threshold.
            - flagged_categories: Categories that scored at or above the threshold.
            - threshold: The threshold that was applied.
            - spans: Only with spans=True — the offending passages, most
              severe first, as {text, start, end, scores, flagged_categories}.
        '''
        url = self.url_endpoint + 'safety'
        data = {
            'key': self.api_key,
        }
        # A list/tuple of texts is the batch form: one request, one result per
        # item ({'results': [...]}), same options applied to every item.
        if isinstance(text, (list, tuple)):
            data['texts'] = list(text)
        else:
            data['text'] = text
        if threshold is not None:
            data['threshold'] = threshold
        if spans is not None:
            data['spans'] = spans
        return self._request(url, data)

    def pii(
        self,
        text,
        types=None,
        redact=None,
    ):
        '''
        Detects personally identifiable information (PII) in the provided text and
        optionally returns a redacted copy.

        Detection is deterministic (pattern matching plus checksum validation, no ML)
        and every entity comes with exact character offsets into ``text``, so pass
        raw text (not HTML) and apply the spans to your own copy of the document.
        Person names and street addresses are not detected.

        :param text: Text to scan for PII.
        :type text: str
        :param types: Optional list of PII types to detect. Defaults to ``email``,
            ``phone``, ``ssn``, ``credit_card``, ``ip_address``, ``iban`` and
            ``us_bank_routing``. ``secret`` (API keys, access tokens, signed JWTs and
            PEM private keys) is only detected when listed.
        :type types: list[str]
        :param redact: If True, the response also includes ``redacted_text`` with every
            detected entity replaced by a placeholder such as ``[EMAIL]``.
        :type redact: bool
        :rtype: dict
        :return:
            - entities: List of ``{type, text, start, end, replacement}`` dicts, sorted
              by ``start``; spans never overlap.
            - flagged: True if any PII was detected.
            - types: Sorted list of the PII types found.
            - redacted_text: Only present when ``redact`` is True.
        '''
        url = self.url_endpoint + 'pii'
        data = {
            'key': self.api_key,
            'text': text,
        }
        if types is not None:
            if (not isinstance(types, Iterable)
                    or isinstance(types, (str, bytes, dict))):
                raise TypeError('types must be a list of entity type names')
            data['types'] = list(types)
        if redact is not None:
            data['redact'] = redact
        return self._request(url, data)

    def seo(
        self,
        text,
        keywords=None,
        suggestions=None,
        lang=None,
    ):
        '''
        Analyzes the provided page or article text for SEO: deterministic content
        statistics and readability, target-keyword usage, the most frequent terms, and
        (optionally) LLM-generated titles, meta descriptions, a URL slug, and focus
        keywords.

        :param text: Page or article body, plain text or HTML (block tags become line
            breaks, inline tags are removed), up to 20,000 characters.
        :type text: str
        :param keywords: Optional list of up to 10 target keyword phrases, most
            important first (the first is the primary keyword). Each 1-100 characters.
            Measured in the text and steered into the suggestions.
        :type keywords: list[str]
        :param suggestions: If False, only the deterministic ``stats``, ``keywords`` and
            ``top_terms`` are returned (free); no ``suggestions`` are generated. The API
            defaults to True (billed at the Tone rate).
        :type suggestions: bool
        :param lang: ISO 639-1 language code of the text (a region subtag such as
            ``pt-BR`` is allowed, or ``auto``). The API defaults to ``en``. Only selects
            the readability formulas: ``flesch_reading_ease`` and
            ``flesch_kincaid_grade`` are computed for ``en``, ``de``, ``es``, ``fr``,
            ``it``, ``nl``, ``pl`` and ``ru`` and are None for any other language.
        :type lang: str
        :rtype: dict
        :return:
            - stats: ``{chars, words, sentences, paragraphs, reading_time_min,
              flesch_reading_ease, flesch_kincaid_grade}``; the two readability fields
              are None for languages without readability support.
            - keywords: One ``{keyword, count, density, in_first_100_words}`` dict per
              submitted target keyword, in the same order; empty when none were sent.
            - top_terms: Up to 10 most frequent content unigrams/bigrams as
              ``{term, count}`` dicts (lower-cased, English stopwords removed).
            - suggestions: Only present when ``suggestions`` is not False:
              ``{titles, meta_descriptions, slug, keywords}`` where ``titles`` and
              ``meta_descriptions`` are lists of strings, ``slug`` is a kebab-case
              string (or None when no ASCII slug could be derived, e.g. purely CJK
              content) and ``keywords`` is a list of focus-keyword phrases.
        '''
        url = self.url_endpoint + 'seo'
        data = {
            'key': self.api_key,
            'text': text,
        }
        if keywords is not None:
            if (not isinstance(keywords, Iterable)
                    or isinstance(keywords, (str, bytes, dict))):
                raise TypeError('keywords must be a list of keyword strings')
            data['keywords'] = list(keywords)
        if suggestions is not None:
            data['suggestions'] = suggestions
        if lang is not None:
            data['lang'] = lang
        return self._request(url, data)

    def classify(
        self,
        text,
        labels,
        multi_label=None,
        threshold=None,
        context=None,
    ):
        '''
        Classifies the provided text into one (or several) of the labels you supply.
        Zero-shot: no training data or setup is needed, just the label names and,
        optionally, a short description per label.

        Example::

            client.classify(
                'I was charged twice for my last invoice.',
                labels=[
                    'billing',
                    {'name': 'technical issue', 'description': 'Bugs, crashes, errors'},
                    'shipping',
                    'other',
                ],
                context='Support tickets for a SaaS billing product',
            )
            # {'label': 'billing',
            #  'labels': ['billing'],
            #  'scores': [{'label': 'billing', 'score': 0.86},
            #             {'label': 'technical issue', 'score': 0.07},
            #             {'label': 'shipping', 'score': 0.04},
            #             {'label': 'other', 'score': 0.03}],
            #  'rationale': 'The customer reports being charged twice on one invoice.',
            #  'multi_label': False}

        :param text: Text to classify, plain text or HTML (tags are stripped), up to
            10,000 characters. Pass a list or tuple of 1-10 strings to classify a
            batch in one request (sent as the API's ``texts`` parameter; combined
            length up to 10,000 characters). A batch response is
            ``{'results': [...]}`` with one single-response-shaped dict per input,
            in order.
        :type text: str | list[str]
        :param labels: 2-20 candidate labels. Each entry is either a label name (str) or
            a dict ``{'name': str, 'description': str}`` where ``description`` is
            optional. Names are up to 50 characters and must be unique
            (case-insensitive); descriptions are up to 200 characters and help the
            model with borderline decisions.
        :type labels: list[str | dict]
        :raises TypeError: If ``labels`` is None, a single string or a dict rather
            than a list/tuple of labels.
        :param multi_label: If False (the API default), exactly one label applies and
            the scores form a probability distribution over the labels. If True, zero,
            one or several labels may apply and each score is an independent 0-1
            probability.
        :type multi_label: bool
        :param threshold: Multi-label cut-off, 0-1: ``labels`` in the response contains
            every label with ``score >= threshold``. The API defaults to 0.5. Ignored in
            single-label mode.
        :type threshold: float
        :param context: Up to 500 characters describing what the texts are or how to
            decide (e.g. ``'Support tickets for a SaaS billing product'``). Guidance
            only; the model can still only answer with the labels you provide.
        :type context: str
        :rtype: dict
        :return:
            - label: Best-matching label name (always one of the input labels).
            - labels: Single-label mode: ``[label]``. Multi-label mode: every label
              with ``score >= threshold``, descending by score; may be empty when none
              of the labels apply.
            - scores: One ``{label, score}`` dict per input label, sorted descending
              by score (0-1, rounded to 4 decimals).
            - rationale: One sentence naming the evidence in the text (may be empty).
            - multi_label: The mode that was used.
        '''
        # A bare string would silently be split into one-character labels and
        # None would raise an opaque TypeError from list(); fail loudly instead.
        if (not isinstance(labels, Iterable)
                or isinstance(labels, (str, bytes, dict))):
            raise TypeError('labels must be a list of label names or '
                            '{name, description} dicts')
        url = self.url_endpoint + 'classify'
        data = {
            'key': self.api_key,
            'labels': list(labels),
        }
        # A list/tuple of texts is the batch form: one request, one result per
        # item ({'results': [...]}), same labels applied to every item.
        if isinstance(text, (list, tuple)):
            data['texts'] = list(text)
        else:
            data['text'] = text
        if multi_label is not None:
            data['multi_label'] = multi_label
        if threshold is not None:
            data['threshold'] = threshold
        if context is not None:
            data['context'] = context
        return self._request(url, data)

    def plagiarism(self, text, min_words=None, include_minor_changes=None,
                   exclude_quotes=None, exclude_bibliography=None,
                   exclude_urls=None, max_queries=None, zero_retention=None):
        '''Check text against the public web for exact copies and lightly edited
        passages.

        See https://sapling.ai/docs/api/plagiarism for full field details.

        .. code-block:: python

            client.plagiarism(
                'Chlorophyll pigments inside chloroplasts absorb mostly blue and red '
                'wavelengths while reflecting green light back toward observers.',
                exclude_quotes=True,
                exclude_urls=['example.com'],
            )

        :param text: Plain text to check for web plagiarism, up to 25,000 characters.
            Span offsets index this exact string in Unicode code points.
        :type text: str
        :param min_words: Shortest verbatim run of words reported (6-50; API default 8).
        :type min_words: int
        :param include_minor_changes: Also detect lightly edited passages alongside
            exact runs (API default True).
        :type include_minor_changes: bool
        :param exclude_quotes: Exclude words inside double quotation marks or
            Markdown block quotes (API default False).
        :type exclude_quotes: bool
        :param exclude_bibliography: Exclude a trailing References / Bibliography /
            Works Cited section (API default False).
        :type exclude_bibliography: bool
        :param exclude_urls: Up to 20 domains or http(s) URL prefixes to exclude
            from candidate sources.
        :type exclude_urls: list[str]
        :param max_queries: Cap the number of sampled web search queries (1-20).
        :type max_queries: int
        :param zero_retention: Skip reading/writing the 24-hour result cache and
            disable billing deduplication (API default False).
        :type zero_retention: bool
        :raises TypeError: If ``exclude_urls`` is a string or dict rather than a
            list/tuple of strings.
        :rtype: dict
        :return:
            - plagiarism_detected: Whether any verified web span matched.
            - similarity: Overall share of text words covered (0-1).
            - exact_similarity: Share of text words in verbatim runs (0-1).
            - minor_changes_similarity: Share of text words in lightly edited spans (0-1).
            - sources: Matched web sources with ``url``, ``title``, ``domain``,
              ``verified`` (``'page'`` or ``'snippet'``), ``matched_words``, and ``spans``.
            - sentences: Sentence-level match status and ``source_indices``.
            - search_coverage: Query, fetch, and sampling diagnostics.
        '''
        if exclude_urls is not None and (
                not isinstance(exclude_urls, Iterable)
                or isinstance(exclude_urls, (str, bytes, dict))):
            raise TypeError('exclude_urls must be a list of domains or http(s) URLs')
        url = self.url_endpoint + 'plagiarism'
        data = {
            'key': self.api_key,
            'text': text,
        }
        if min_words is not None:
            data['min_words'] = min_words
        if include_minor_changes is not None:
            data['include_minor_changes'] = include_minor_changes
        if exclude_quotes is not None:
            data['exclude_quotes'] = exclude_quotes
        if exclude_bibliography is not None:
            data['exclude_bibliography'] = exclude_bibliography
        if exclude_urls is not None:
            data['exclude_urls'] = list(exclude_urls)
        if max_queries is not None:
            data['max_queries'] = max_queries
        if zero_retention is not None:
            data['zero_retention'] = zero_retention
        return self._request(url, data)

    def ner(
        self,
        text,
        types=None,
    ):
        '''
        Extracts named entities (people, organizations, locations, dates, times,
        money, percentages, quantities, products, events) with character spans.

        :param text: Raw text to analyze (offsets index this exact string), up to
            10,000 characters. Pass a list or tuple of 1-10 strings for a batch
            request (sent as ``texts``; returns ``{'results': [...]}``).
        :type text: str | list[str]
        :param types: Optional list of entity types to recognize. Defaults to all
            supported types.
        :type types: list[str]
        :rtype: dict
        :return: Dict with ``entities`` (list of ``{text, type, start, end}``) and
            ``types`` (sorted unique types found), or ``{'results': [...]}`` for
            batch requests.
        '''
        url = self.url_endpoint + 'ner'
        data = {'key': self.api_key}
        if isinstance(text, (list, tuple)):
            data['texts'] = list(text)
        else:
            data['text'] = text
        if types is not None:
            if (not isinstance(types, Iterable)
                    or isinstance(types, (str, bytes, dict))):
                raise TypeError('types must be a list of entity type names')
            data['types'] = list(types)
        return self._request(url, data)

    def styleguide(
        self,
        text,
        rules=None,
        ruleset=None,
    ):
        '''
        Checks text for compliance with inline style rules or a saved ruleset.

        Provide exactly one of ``rules`` or ``ruleset``.

        :param text: Text to check (markup is preserved so offsets index the
            submitted text), up to 10,000 characters. Pass a list or tuple of
            1-10 strings for a batch request (``{'results': [...]}``).
        :type text: str | list[str]
        :param rules: 1-20 inline rules, each a rule name string or
            ``{'name': str, 'description': str}`` dict.
        :type rules: list[str | dict]
        :param ruleset: Name of a saved ruleset to check against in place of
            inline rules.
        :type ruleset: str
        :raises ValueError: If neither or both of ``rules`` and ``ruleset`` are
            provided.
        :raises TypeError: If ``rules`` is not a list/tuple of rules.
        :rtype: dict
        :return: Dict with ``compliant`` (bool) and ``violations`` (list of
            grounded violation dicts), or ``{'results': [...]}`` for batch
            requests.
        '''
        if (rules is None) == (ruleset is None):
            raise ValueError('provide exactly one of rules or ruleset')
        url = self.url_endpoint + 'styleguide'
        data = {'key': self.api_key}
        if isinstance(text, (list, tuple)):
            data['texts'] = list(text)
        else:
            data['text'] = text
        if rules is not None:
            data['rules'] = _styleguide_rules(rules)
        if ruleset is not None:
            data['ruleset'] = ruleset
        return self._request(url, data)

    def styleguide_rulesets(self):
        '''
        Lists saved rulesets for this account, shared across the team for team-scoped
        keys. Requires a private API key.

        :rtype: dict
        :return: A ``rulesets`` list with names, rules and timestamps.
        '''
        self._require_bearer_key()
        return self._get(self.url_endpoint + 'styleguide/rulesets', auth=self._bearer_auth)

    def save_styleguide_ruleset(self, name, rules):
        '''
        Saves a ruleset for use with ``styleguide(text, ruleset=name)``. Replaces all
        rules under an existing name, including for other callers on a team-scoped
        key. Requires a private API key.

        :param name: Case-insensitive ruleset name, up to 100 characters.
        :type name: str
        :param rules: 1-20 rule names or ``{'name': str, 'description': str}`` dicts.
        :type rules: list[str | dict]
        :rtype: dict
        :return: The saved ``ruleset`` and ``created`` (False on replacement).
        '''
        data = {'key': self.api_key, 'name': name, 'rules': _styleguide_rules(rules)}
        return self._request(self.url_endpoint + 'styleguide/rulesets', data)

    def delete_styleguide_ruleset(self, name):
        '''
        Removes a saved ruleset for the account or team. Requires a private API key.

        :param name: Case-insensitive name of the ruleset to delete.
        :type name: str
        :rtype: dict
        :return: The deleted name under ``deleted``.
        :raises SaplingError: HTTP 404 if the ruleset does not exist.
        '''
        data = {'key': self.api_key, 'name': name}
        return self._request(self.url_endpoint + 'styleguide/rulesets', data, method='DELETE')

    def inclusive(
        self,
        text,
        categories=None,
    ):
        '''
        Checks text for non-inclusive or biased wording and suggests neutral
        alternatives.

        :param text: Text to check (offsets index the exact submitted text), up
            to 10,000 characters. Pass a list or tuple of 1-10 strings for a
            batch request (``{'results': [...]}``).
        :type text: str | list[str]
        :param categories: Optional subset of categories to check
            (``gender``, ``race_ethnicity``, ``disability``, ``age``,
            ``lgbtq``, ``religion``, ``socioeconomic``, ``appearance``).
        :type categories: list[str]
        :rtype: dict
        :return: Dict with ``inclusive`` (bool) and ``issues`` (list of
            grounded issue dicts), or ``{'results': [...]}`` for batch requests.
        '''
        url = self.url_endpoint + 'inclusive'
        data = {'key': self.api_key}
        if isinstance(text, (list, tuple)):
            data['texts'] = list(text)
        else:
            data['text'] = text
        if categories is not None:
            if (not isinstance(categories, Iterable)
                    or isinstance(categories, (str, bytes, dict))):
                raise TypeError('categories must be a list of category names')
            data['categories'] = list(categories)
        return self._request(url, data)

    def source_match(
        self,
        text,
        sources,
        min_words=None,
        exclude_quotes=None,
    ):
        '''
        Compares ``text`` against caller-supplied sources (text or public URLs)
        for verbatim passage overlap. Does not search the web.

        :param text: Text to check (up to 50,000 characters). Offsets index this
            exact string.
        :type text: str
        :param sources: 1-20 source dicts, each containing ``text`` or ``url``
            and an optional ``id``.
        :type sources: list[dict]
        :param min_words: Shortest shared run of words reported (API default 8).
        :type min_words: int
        :param exclude_quotes: If True, ignore quoted passages and block quotes.
        :type exclude_quotes: bool
        :raises TypeError: If ``sources`` is not a list/tuple of source dicts.
        :rtype: dict
        :return: Dict with ``similarity`` and per-source matched spans.
        '''
        if (not isinstance(sources, Iterable)
                or isinstance(sources, (str, bytes, dict))):
            raise TypeError('sources must be a list of source dicts')
        url = self.url_endpoint + 'source-match'
        data = {
            'key': self.api_key,
            'text': text,
            'sources': list(sources),
        }
        if min_words is not None:
            data['min_words'] = min_words
        if exclude_quotes is not None:
            data['exclude_quotes'] = exclude_quotes
        return self._request(url, data)

    def jd_match(
        self,
        text,
        job_description,
    ):
        '''
        Measures keyword coverage and verbatim overlap between a resume and a
        job description.

        :param text: Resume plain text (up to 50,000 characters).
        :type text: str
        :param job_description: Job posting plain text (up to 20,000 characters).
        :type job_description: str
        :rtype: dict
        :return: Dict with ``score``, ``level``, ``keyword_coverage``,
            ``matched_keywords``, ``missing_keywords``, and ``copied_spans``.
        '''
        url = self.url_endpoint + 'jd-match'
        data = {
            'key': self.api_key,
            'text': text,
            'job_description': job_description,
        }
        return self._request(url, data)

    def file_aidetect(
        self,
        content: bytes,
        filename: str,
        *,
        zero_retention=None,
        create_report=None,
        version=None,
        strict_version=None,
        return_usage=None,
    ):
        '''
        Upload one document for AI detection. This method never opens a local file.

        :param content: Nonempty document bytes, up to 30 MiB.
        :param filename: Name ending in .pdf, .docx, .pptx, .odt, .txt, .md,
            .html or .htm. Only the basename is sent.
        :param zero_retention: Disable caching and retention of the extracted text.
        :type zero_retention: bool
        :param create_report: Save a shareable report with a private key.
            Incompatible with ``zero_retention=True``.
        :type create_report: bool
        :param version: Exact model version. Requires ``strict_version=True``.
        :type version: str
        :param strict_version: Check server support before sending the upload
            and verify the returned version as in :meth:`aidetect`.
        :type strict_version: bool
        :param return_usage: Request ``usage.characters`` as in :meth:`aidetect`.
        :type return_usage: bool
        :raises TypeError: Invalid argument type.
        :raises ValueError: Invalid file, incompatible options or unverified pin.
        :raises SaplingError: API errors or redirects. Uploads are never redirected.
        :rtype: dict
        :return: Detector response. When present, ``source.characters`` counts
            normalized, extracted Unicode code points scored. ``source.truncated``
            indicates whether the 200,000-character scoring cap cut the text.
            A false value does not guarantee complete extraction.
        '''
        if not isinstance(content, bytes):
            raise TypeError('content must be bytes')
        if not content or len(content) > 30 * 1024 * 1024:
            raise ValueError('content must be nonempty and at most 30 MiB')
        if not isinstance(filename, str):
            raise TypeError('filename must be a string')
        # Strip both Windows and POSIX directory components on any platform.
        name = ntpath.basename(filename)
        stem, extension = ntpath.splitext(name)
        if not name.isprintable() or not stem.strip() or extension.lower() not in (
                '.pdf', '.docx', '.pptx', '.odt', '.txt', '.md', '.html', '.htm'):
            raise ValueError('filename must have a supported document extension')

        self._require_bearer_key()
        data = {}
        for key, value in (('zero_retention', zero_retention), ('create_report', create_report),
                           ('return_usage', return_usage)):
            if value is not None:
                if not isinstance(value, bool):
                    raise TypeError(f'{key} must be a boolean')
                data[key] = value
        if create_report and zero_retention:
            raise ValueError('create_report and zero_retention cannot both be true')
        if version is not None:
            if strict_version is None or strict_version is False:
                raise ValueError('file detection requires strict_version=True to set version')
            data['version'] = version
        return self._detector_request(self.url_endpoint + 'file-aidetect', data,
                                      strict_version, upload=(name, content))

    def url_aidetect(
        self,
        url,
        sent_scores=None,
        score_string=None,
        version=None,
        lang=None,
        zero_retention=None,
        create_report=None,
        strict_version=None,
    ):
        '''
        Fetches a public web page (or linked PDF/DOCX/text document) and scores
        its main readable text for AI-generated content.

        :param url: Public http(s) URL to fetch and score.
        :type url: str
        :param sent_scores: Include per-sentence scores (API default True).
        :type sent_scores: bool
        :param score_string: Include HTML-highlighted ``score_string``.
        :type score_string: bool
        :param version: Optional AI detector model version to pin.
        :type version: str
        :param strict_version: Require this exact ``version`` as in :meth:`aidetect`.
        :type strict_version: bool
        :raises ValueError: Missing pin, missing server support or unverified result.
        :raises SaplingError: API errors, including ``aidetect_version_unavailable``.
        :param lang: Optional ISO 639-1 language code (or ``auto``).
        :type lang: str
        :param zero_retention: If True, do not cache or retain the fetched text.
        :type zero_retention: bool
        :param create_report: If True, save a shareable report link in ``report``
            (private-key requests only; incompatible with ``zero_retention=True``).
        :type create_report: bool
        :rtype: dict
        :return: Same fields as :meth:`aidetect` plus ``source`` metadata.
        '''
        endpoint = self.url_endpoint + 'url-aidetect'
        data = {
            'key': self.api_key,
            'url': url,
        }
        if sent_scores is not None:
            data['sent_scores'] = sent_scores
        if score_string is not None:
            data['score_string'] = score_string
        if version is not None:
            data['version'] = version
        if lang is not None:
            data['lang'] = lang
        if zero_retention is not None:
            data['zero_retention'] = zero_retention
        if create_report is not None:
            data['create_report'] = create_report
        return self._detector_request(endpoint, data, strict_version)

    def aidetect_models(self):
        '''
        Lists the AI detector model versions currently served by the API.

        :rtype: dict
        :return: Dict with ``default``, ``routes``, and ``models`` catalog. Check for
            ``supports_strict_version=True`` before relying on strict pins.
        '''
        url = self.url_endpoint + 'aidetect/models'
        return self._get(url)

    def aidetect_bulk(self, items, *, idempotency_key=None, version=None, strict_version=None,
                      lang=None, sent_scores=None, callback_url=None):
        '''
        Queue one paid asynchronous detector job. Text is temporarily stored while
        queued. For zero retention use :meth:`aidetect` instead.

        :param items: Ordered iterable of 1–1,000 dicts with nonblank ``text``
            and an optional unique ``id`` (up to 128 characters). Maximum 200,000
            characters per text and 1,000,000 total.
        :param idempotency_key: Optional opaque submission key. Save a random UUID
            before submitting. A repeat must use the same API key, items in order
            and options while the job exists. After expiry it can queue a new job.
        :type idempotency_key: str
        :param version: Detector model version.
        :type version: str
        :param strict_version: Require the exact version for every successful item.
        :type strict_version: bool
        :param lang: Language code or ``auto``.
        :type lang: str
        :param sent_scores: Include sentence scores in each result.
        :type sent_scores: bool
        :param callback_url: Optional public HTTPS completion callback. Save
            ``callback.secret`` privately from the original response. A replay
            cannot recover the secret.
        :type callback_url: str
        :raises ValueError: Invalid input, unsupported option or unverified receipt.
        :raises SaplingError: HTTP failure, including a 409 idempotency conflict.
        :return: Job status including ``bulk_id`` and, for keyed submissions,
            ``idempotency_replayed``. The client never retries submission.
        :rtype: dict
        '''
        self._require_bearer_key()
        data = _bulk.submission(items, idempotency_key=idempotency_key, version=version,
                                strict_version=strict_version, lang=lang,
                                sent_scores=sent_scores, callback_url=callback_url)
        if idempotency_key is not None or strict_version:
            # A retired pin can still recover a previous job. Check capabilities
            # here and let the server decide whether the job already exists.
            _bulk.check_capabilities(self.aidetect_models(), data)
        job = self._request(self.url_endpoint + 'aidetect/bulk', data, bearer=True)
        _bulk.check_receipt(job, data)
        return job

    def _bulk_status(self, bulk_id, deadline=None):
        self._require_bearer_key()
        identifier = _bulk.job_id(bulk_id)
        url = self.url_endpoint + 'aidetect/bulk/' + identifier
        job = self._request(url, None, method='GET', bearer=True, poll_deadline=deadline)
        _bulk.check_status(job, identifier)
        return job

    def aidetect_bulk_status(self, bulk_id):
        '''
        Read an existing job without submitting any documents.

        :param bulk_id: Job UUID from :meth:`aidetect_bulk`.
        :type bulk_id: str
        :return: Status, progress counts and expiry time.
        :rtype: dict
        '''
        return self._bulk_status(bulk_id)

    def wait_for_aidetect_bulk(self, bulk_id, *, timeout=300, poll_interval=5):
        '''
        Poll an existing job until it finishes. HTTP errors propagate immediately.
        Resume with the same job ID after a timeout. This method never submits a job.
        The deadline bounds the wait even if the server trickles a response.
        A blocked status GET may finish in the background. No further polls are sent.

        :param bulk_id: Job UUID from :meth:`aidetect_bulk`.
        :param timeout: Positive polling budget in seconds (default 300).
        :param poll_interval: Positive delay in seconds between reads (default 5).
        :raises TimeoutError: Polling budget exhausted before completion.
        :return: Final status, including ``partial`` or ``failed`` jobs.
        :rtype: dict
        '''
        _bulk.check_seconds(timeout, 'timeout')
        _bulk.check_seconds(poll_interval, 'poll_interval')
        deadline = time.monotonic() + timeout
        while True:
            job = self._bulk_status(bulk_id, deadline=deadline)
            remaining = _bulk.remaining(deadline)
            if job['status'] in _bulk.TERMINAL:
                return job
            time.sleep(min(poll_interval, remaining))

    def aidetect_bulk_results(self, bulk_id, *, offset=0, limit=100, expected_version=None):
        '''
        Fetch one page of results, including failed or still-queued items.

        :param bulk_id: Job UUID from :meth:`aidetect_bulk`.
        :param offset: Zero-based starting item index.
        :param limit: Page size from 1 to 1,000.
        :param expected_version: Additionally verify successful results against
            this pin when resuming. Strict jobs automatically verify their pin.
        :raises ValueError: Unverified page, item order or version.
        :return: Page with ordered ``items`` including the original ``index`` and ``id``.
            Results and errors can include private data.
        :rtype: dict
        '''
        self._require_bearer_key()
        identifier = _bulk.job_id(bulk_id)
        _bulk.check_page(offset, limit, expected_version)
        url = self.url_endpoint + 'aidetect/bulk/' + identifier + '/results'
        page = self._request(url, None, method='GET', bearer=True,
                             params={'offset': offset, 'limit': limit})
        _bulk.check_results(page, identifier, offset, limit, expected_version)
        return page

    def iter_aidetect_bulk_results(self, bulk_id, *, offset=0, page_size=100,
                                   expected_version=None):
        '''
        Stream a finished job one verified page at a time, including failed rows.
        Save each processed index and resume with the next offset after interruption.

        :param bulk_id: Job UUID from :meth:`aidetect_bulk`.
        :param offset: First zero-based index to read.
        :param page_size: Items per page from 1 to 1,000 (default 100).
        :param expected_version: Optional pin to verify as in :meth:`aidetect_bulk_results`.
        :raises ValueError: Job still in progress or inconsistent pages.
        :yields: Original item dicts including index, optional id, status and result or error.
        '''
        snapshot = None
        while True:
            page = self.aidetect_bulk_results(bulk_id, offset=offset, limit=page_size,
                                              expected_version=expected_version)
            if page['status'] not in _bulk.TERMINAL:
                raise _bulk.BulkError('bulk job is still processing. Resume with the same bulk_id')
            current = (page['total_items'], page['status'], page.get('strict_version'),
                       page.get('version'))
            if snapshot is not None and current != snapshot:
                raise _bulk.BulkError('bulk job changed between pages')
            snapshot = current
            yield from page['items']
            offset += len(page['items'])
            if offset >= page['total_items']:
                return

    def account_status(self, include_service_improvement=None):
        '''
        Checks whether this API key can currently make billable calls.

        :param include_service_improvement: If True, pass
            ``?include_service_improvement=true`` to include the effective
            ``training_opt_out`` preference for this key (read-only).
        :type include_service_improvement: bool
        :rtype: dict
        :return: Dict describing key status, ``blocked_reason`` (if blocked),
            and ``retry_after``.
        '''
        url = self.url_endpoint + 'account/status'
        if include_service_improvement is True:
            url += '?include_service_improvement=true'
        return self._request(url, {'key': self.api_key})

    def account_limits(self):
        '''
        Reads the rate limit, monthly quota, expiry, and spend limits for this
        API key.

        :rtype: dict
        :return: Dict with bucket capacity, quota, and spend limit details.
        '''
        url = self.url_endpoint + 'account/limits'
        return self._request(url, {'key': self.api_key})

    def statistics(self, text, lang=None):
        '''
        Counts words and sentences and estimates reading time and readability.

        :param text: Document to analyze.
        :type text: str
        :param lang: Language for readability formulas, or ``auto`` to detect it.
        :type lang: str
        :rtype: dict
        :return: Counts, reading time, language and readability scores.
        '''
        data = {'key': self.api_key, 'text': text}
        if lang is not None:
            data['lang'] = lang
        return self._request(self.url_endpoint + 'statistics', data)

    def thesaurus(self, query):
        '''
        Finds synonyms and related terms.

        :param query: Term to look up. Only the first 100 characters are used.
        :type query: str
        :rtype: dict
        :return: Synonyms and scored neighbors.
        '''
        data = {'key': self.api_key, 'query': query}
        return self._request(self.url_endpoint + 'thesaurus', data)

    def api_usage(self, start_days_back=None, end_days_back=None):
        '''
        Retrieves usage, cost and quota for an inclusive reporting window.

        :param start_days_back: Days ago to start, defaulting to the start of this month.
        :type start_days_back: int
        :param end_days_back: Days ago to end, defaulting to today (0).
        :type end_days_back: int
        :rtype: dict
        :return: Usage totals and breakdowns by endpoint, key and time period.
        '''
        data = {'key': self.api_key}
        if start_days_back is not None:
            data['start_days_back'] = start_days_back
        if end_days_back is not None:
            data['end_days_back'] = end_days_back
        return self._request(self.url_endpoint + 'reporting/api_usage', data)
