'''Command-line interface for the Sapling API.

Installed as the ``sapling`` console script (or invoked via ``python -m sapling``).
Uses only the Python standard library and ``SaplingClient`` (no extra runtime
dependencies).
'''
import argparse
import csv
import json
import os
import re
import sys
import time

from . import _bulk, _bulk_plan
from .client import SaplingClient, SaplingError
from .version import __version__

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CHECK_FAILED = 2
_DETECTOR_BILLING = 'https://sapling.ai/api_settings?tool=detector&input=text&tab=billing#billing'


def _read_text(args, stdin=None):
    stream = sys.stdin if stdin is None else stdin
    file_path = getattr(args, 'file', None)
    text_arg = getattr(args, 'text', None)
    if file_path and text_arg and text_arg != '-':
        raise ValueError('provide either positional text or --file, not both')
    if file_path:
        with open(file_path, 'r', encoding='utf-8') as handle:
            return handle.read()
    if text_arg == '-' or (text_arg is None and not stream.isatty()):
        return stream.read()
    if text_arg is not None:
        return text_arg
    raise ValueError('no input text provided (pass text, --file PATH, or pipe via stdin)')


def _hosted_api(hostname):
    return not hostname or hostname.rstrip('/').lower() == 'https://api.sapling.ai'


def _missing_key_message(hostname):
    message = 'API key required. Set SAPLING_API_KEY in your server environment.'
    if _hosted_api(hostname):
        message += ' Manage API keys at https://sapling.ai/api_settings.'
    return message


def _make_client(args, require_key=True):
    api_key = args.api_key or os.environ.get('SAPLING_API_KEY', '')
    if require_key and not api_key:
        raise ValueError(_missing_key_message(args.hostname))
    return SaplingClient(
        api_key=api_key,
        timeout=args.timeout,
        hostname=args.hostname,
    )


def _split_csv_arg(value):
    if not value:
        return None
    items = [part.strip() for part in value.split(',') if part.strip()]
    return items or None


def _print_json(data, out):
    out.write(json.dumps(data, indent=2, ensure_ascii=False) + '\n')


def _detector_error(error, hostname):
    # Responses can echo private text and URLs. Only use known codes and fixed links.
    message = f'Sapling API error HTTP {error.status_code}'
    code = error.code
    if error.status_code == 409 and code == 'idempotency_conflict':
        return (message + ' (idempotency_conflict). The key already identifies another request. '
                'Check the original items, order and options before retrying.')
    if code in ('aidetect_version_unavailable', 'invalid_request', 'invalid_api_key',
                'rate_limited', 'payment_required', 'credits_depleted', 'monthly_billing_limit',
                'key_expired', 'subscription_expired', 'trial_daily_limit'):
        message += f' ({code})'
    if error.status_code != 402:
        return message
    if not _hosted_api(hostname):
        return message + '. Check access with your server administrator before retrying.'
    if code == 'payment_required':
        hint = ('The free trial excludes AI detection. Add prepaid credits or subscribe, '
                'then retry with the same unexpired key.')
    elif code == 'monthly_billing_limit':
        hint = 'Review your monthly billing limit before retrying.'
    elif code == 'credits_depleted':
        hint = 'Check your prepaid credit balance before retrying.'
    elif code == 'trial_daily_limit':
        return message + '. The daily allowance resets at UTC midnight.'
    else:
        hint = 'Check your API plan or credit balance before retrying.'
    return f'{message}. {hint} {_DETECTOR_BILLING}'


def _cmd_detect(args, out, stdin):
    client = _make_client(args)
    if args.url:
        result = client.url_aidetect(
            args.url,
            sent_scores=not args.no_sentences,
            version=args.model_version,
            strict_version=args.strict_version,
            lang=args.lang,
            zero_retention=True if args.zero_retention else None,
        )
    else:
        text = _read_text(args, stdin=stdin)
        kwargs = {
            'sent_scores': not args.no_sentences,
        }
        if args.lang:
            kwargs['lang'] = args.lang
        if args.model_version:
            kwargs['version'] = args.model_version
        if args.strict_version:
            kwargs['strict_version'] = True
        if args.zero_retention:
            kwargs['zero_retention'] = True
        result = client.aidetect(text, **kwargs)

    if args.json:
        _print_json(result, out)
    else:
        score = result.get('score')
        verdict = result.get('verdict', 'unknown')
        score_str = f'{score:.4f}' if isinstance(score, (int, float)) else 'n/a'
        line = f'verdict={verdict} score={score_str}'
        if 'ai_fraction' in result and isinstance(result['ai_fraction'], (int, float)):
            line += f" ai_fraction={result['ai_fraction']:.4f}"
        if result.get('version'):
            line += f" version={result['version']}"
        out.write(line + '\n')
        if result.get('low_confidence'):
            reasons = ', '.join(result.get('low_confidence_reasons') or [])
            out.write(f'warning: low confidence ({reasons or "short/structured input"})\n')
        if args.strict_version and result.get('language_supported') is False:
            out.write('warning: pinned detector does not support the detected language\n')

    if args.fail_above is not None:
        score = result.get('score')
        if isinstance(score, (int, float)) and score >= args.fail_above:
            return EXIT_CHECK_FAILED
    return EXIT_OK


def _parse_bool_label(raw):
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        if raw in (0, 1):
            return bool(raw)
        return None
    if not isinstance(raw, str):
        return None
    val = raw.strip().lower()
    if val in ('ai', 'generated', 'machine', '1', 'true', 'yes'):
        return True
    if val in ('human', 'real', '0', 'false', 'no'):
        return False
    return None


# A batch has the same combined character limit as a single text.
AIDETECT_MAX_REQUEST_CHARS = 200000
_EVAL_STATUSES = ('eligible', 'insufficient_text', 'unsupported_language',
                  'low_confidence', 'unknown')


def _unique_keys(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError('duplicate JSON key')
    return record


def _eval_records(handle, is_csv):
    if is_csv:
        reader = csv.DictReader(handle, strict=True)
        headers = reader.fieldnames or []
        if len(headers) != len(set(headers)):
            raise ValueError('duplicate CSV column name')
        for index, record in enumerate(reader):
            if None in record or None in record.values():
                raise ValueError(f'row {index + 1}: wrong number of CSV fields')
            yield index, record
        return

    for index, line in enumerate(handle):
        if not line.strip():
            continue
        try:
            record = json.loads(line, object_pairs_hook=_unique_keys)
        except (ValueError, RecursionError):
            raise ValueError(f'line {index + 1}: invalid JSON') from None
        if not isinstance(record, dict):
            raise ValueError(f'line {index + 1}: expected JSON object')
        yield index, record


def _load_eval_rows(path, text_col, label_col, limit):
    rows = []
    is_csv = path.lower().endswith('.csv')
    has_label_col = False
    # Python's default CSV field limit can be lower than the detector's.
    previous_limit = csv.field_size_limit()
    if is_csv:
        csv.field_size_limit(max(previous_limit, AIDETECT_MAX_REQUEST_CHARS))
    try:
        with open(path, 'r', encoding='utf-8-sig', newline='') as handle:
            for index, record in _eval_records(handle, is_csv):
                text = record.get(text_col)
                if not isinstance(text, str) or not re.search(
                        r'[^\s\u200b\u2060\ufeff\u00ad]', text):
                    raise ValueError(f'row {index + 1}: expected nonblank text')
                text = text.strip()
                if len(text) > AIDETECT_MAX_REQUEST_CHARS:
                    raise ValueError(f'row {index + 1}: text exceeds 200,000 characters')
                if re.search(r'[\x00\ud800-\udfff]', text):
                    raise ValueError(f'row {index + 1}: invalid text character')
                has_label_col = has_label_col or label_col in record
                raw_label = record.get(label_col or 'label')
                label = _parse_bool_label(raw_label)
                if label is None and raw_label is not None and not (
                        isinstance(raw_label, str) and not raw_label.strip()):
                    raise ValueError(f'row {index + 1}: unrecognized label, use ai or human')
                rows.append({'index': index, 'text': text, 'label': label})
                if limit is not None and len(rows) >= limit:
                    break
    except csv.Error:
        raise ValueError('invalid CSV or field over the 200,000 character limit') from None
    except (OSError, UnicodeError):
        raise ValueError('could not read dataset as UTF-8') from None
    finally:
        if is_csv:
            csv.field_size_limit(previous_limit)
    if not rows:
        raise ValueError('no non-empty rows found in dataset')
    if label_col is not None and not has_label_col:
        raise ValueError('no selected row contains the requested --label-col')
    return rows


def _eval_batches(rows, batch_size, max_chars=AIDETECT_MAX_REQUEST_CHARS):
    '''Pack prevalidated rows in order, respecting both API limits.'''
    batch = []
    chars = 0
    for row in rows:
        size = len(row['text'])
        if batch and (len(batch) >= batch_size or chars + size > max_chars):
            yield batch
            batch = []
            chars = 0
        batch.append(row)
        chars += size
    if batch:
        yield batch


def _eval_plan(args):
    if not 0 <= args.threshold <= 1:
        raise ValueError('--threshold must be between 0 and 1')
    if not 1 <= args.batch_size <= 10:
        raise ValueError('--batch-size must be between 1 and 10')
    if args.limit is not None and args.limit < 1:
        raise ValueError('--limit must be positive')
    if args.min_words is not None and not 1 <= args.min_words <= 1000:
        raise ValueError('--min-words must be between 1 and 1000')
    if args.strict_version and not args.model_version:
        raise ValueError('--strict-version requires --model-version')
    if args.model_version is not None and not re.fullmatch(
            r'[a-zA-Z0-9][a-zA-Z0-9._-]{0,15}', args.model_version):
        raise ValueError('invalid --model-version')
    if not args.text_col or args.label_col == '' or args.text_col == (args.label_col or 'label'):
        raise ValueError('use distinct, nonempty --text-col and --label-col names')
    rows = _load_eval_rows(args.dataset, args.text_col, args.label_col, args.limit)
    batches = list(_eval_batches(rows, args.batch_size))
    ai = sum(item['label'] is True for item in rows)
    human = sum(item['label'] is False for item in rows)
    return batches, {
        'count': len(rows), 'labeled': ai + human, 'ai': ai, 'human': human,
        'unlabeled': len(rows) - ai - human, 'total_chars': sum(len(r['text']) for r in rows),
        'batches': len(batches),
    }


def _eval_status(result):
    '''Count each row once. Unknown metadata never implies a reliable prediction.'''
    verdict = result.get('verdict')
    if verdict == 'insufficient_text':
        return 'insufficient_text'
    if result.get('language_supported') is False:
        return 'unsupported_language'
    if result.get('low_confidence') is True:
        return 'low_confidence'
    language = result.get('language')
    code = language.get('code') if isinstance(language, dict) else None
    if (not isinstance(code, str) or not code.strip()
            or result.get('language_supported') is not True
            or result.get('low_confidence') is not False
            or verdict not in ('human', 'mixed', 'ai')):
        return 'unknown'
    return 'eligible'


def _eval_result(item, result, args):
    score = result.get('score') if isinstance(result, dict) else None
    if (not isinstance(score, (int, float)) or isinstance(score, bool) or not 0 <= score <= 1):
        raise ValueError('missing or invalid detector score in evaluation')
    # Keep free-form response fields (including deprecation warnings) out of CI logs.
    verdict = result.get('verdict')
    version = result.get('version')
    if version != args.model_version and not (
            isinstance(version, str) and re.fullmatch(r'(?:ml)?[0-9]{8}|v[0-9]{1,15}', version)):
        version = None
    row = {
        'index': item['index'], 'chars': len(item['text']), 'label': item['label'],
        'score': score, 'predicted_ai': score >= args.threshold,
        'verdict': verdict if verdict in ('human', 'mixed', 'ai', 'insufficient_text') else None,
        'version': version, 'review_status': _eval_status(result),
    }
    for field in ('language_supported', 'low_confidence'):
        if isinstance(result.get(field), bool):
            row[field] = result[field]
    return row


def _eval_metrics(labeled):
    tp = sum(1 for r in labeled if r['label'] and r['predicted_ai'])
    fp = sum(1 for r in labeled if not r['label'] and r['predicted_ai'])
    tn = sum(1 for r in labeled if not r['label'] and not r['predicted_ai'])
    fn = sum(1 for r in labeled if r['label'] and not r['predicted_ai'])
    total = len(labeled)
    return {
        'labeled': total, 'tp': tp, 'fp': fp, 'tn': tn, 'fn': fn,
        'accuracy': round((tp + tn) / total, 4) if total else None,
        'precision': round(tp / (tp + fp), 4) if (tp + fp) else None,
        'recall': round(tp / (tp + fn), 4) if (tp + fn) else None,
        'fpr': round(fp / (fp + tn), 4) if (fp + tn) else None,
    }


def _cmd_eval_detect(args, out, stdin):
    del stdin
    # Validate every selected row before creating a client or starting a metered run.
    batches, plan = _eval_plan(args)
    if args.dry_run:
        if args.json:
            _print_json(dict(plan, dry_run=True), out)
        else:
            out.write('Dry run (no API calls): ' +
                      ' '.join(f'{key}={value}' for key, value in plan.items()) + '\n')
        return EXIT_OK

    client = _make_client(args)
    kwargs = {'sent_scores': False}
    if args.lang:
        kwargs['lang'] = args.lang
    if args.model_version:
        kwargs['version'] = args.model_version
    if args.strict_version:
        kwargs['strict_version'] = True
    if args.zero_retention:
        kwargs['zero_retention'] = True
    if args.min_words is not None:
        kwargs['min_words'] = args.min_words
    if args.return_usage:
        kwargs['return_usage'] = True

    scored = []
    usage_chars = 0
    elapsed = 0.0
    fallback = False
    for chunk in batches:
        texts = [item['text'] for item in chunk]
        start = time.monotonic()
        response = client.aidetect(texts[0] if len(texts) == 1 else texts, **kwargs)
        elapsed += time.monotonic() - start
        if not isinstance(response, dict):
            raise ValueError('invalid detector response')
        results = [response] if len(texts) == 1 else response.get('results')
        if not isinstance(results, list) or len(results) != len(chunk):
            raise ValueError('incomplete detector batch')
        # A batch has one count. Never report a partial sum as the total.
        if args.return_usage and usage_chars is not None:
            usage = response.get('usage')
            chars = usage.get('characters') if isinstance(usage, dict) else None
            if type(chars) is int and chars >= 0:
                usage_chars += chars
            else:
                usage_chars = None
        for item, result in zip(chunk, results):
            row = _eval_result(item, result, args)
            if args.model_version and row['version'] and row['version'] != args.model_version:
                fallback = True
            scored.append(row)

    summary = dict(plan, dataset=args.dataset, threshold=args.threshold,
                   avg_latency_ms=round(elapsed * 1000 / len(scored), 1))
    if args.return_usage:
        summary['usage'] = {'characters': usage_chars}
    if args.model_version:
        summary['requested_version'] = args.model_version
        verified = all(r['version'] == args.model_version for r in scored)
        summary['version_fallback'] = fallback if fallback or verified else None
    if args.strict_version:
        # The client has checked every result against this exact version.
        summary.update(strict_version=True, version=args.model_version)
    if args.min_words is not None:
        summary['min_words'] = args.min_words

    counts = {status: 0 for status in _EVAL_STATUSES}
    for row in scored:
        counts[row['review_status']] += 1
    summary['review_counts'] = counts
    labeled = [r for r in scored if r['label'] is not None]
    if labeled:
        # Keep the original raw benchmark separate from the eligible subset.
        summary['metrics'] = _eval_metrics(labeled)
        summary['eligible_metrics'] = _eval_metrics(
            [r for r in labeled if r['review_status'] == 'eligible'])
    summary['results'] = scored

    if args.json:
        _print_json(summary, out)
    else:
        out.write(
            f"Evaluated {summary['count']} rows ({summary['total_chars']} chars, "
            f"avg {summary['avg_latency_ms']} ms/item, threshold={args.threshold})\n"
        )
        if args.return_usage:
            value = usage_chars if usage_chars is not None else 'unknown'
            out.write(f'usage.characters={value} (before repeat-request deduplication)\n')
        if args.strict_version:
            out.write(f'verified detector version={args.model_version}\n')
        if fallback:
            out.write('warning: requested detector version changed, check results before use\n')
        elif args.model_version and summary['version_fallback'] is None:
            out.write('warning: could not verify the served detector version\n')
        if counts['unsupported_language']:
            out.write(f"warning: rows with unsupported language={counts['unsupported_language']}\n")
        out.write(' '.join(f'{key}={value}' for key, value in counts.items()) + '\n')
        if counts['eligible'] < len(scored):
            out.write('Raw scores include rows outside the eligible subset.\n')
        if labeled:
            for key in ('metrics', 'eligible_metrics'):
                metrics = summary[key]
                out.write(
                    f"{key} labeled={metrics['labeled']} accuracy={metrics['accuracy']} "
                    f"precision={metrics['precision']} recall={metrics['recall']} "
                    f"fpr={metrics['fpr']} (tp={metrics['tp']} fp={metrics['fp']} "
                    f"tn={metrics['tn']} fn={metrics['fn']})\n"
                )
        else:
            flagged = sum(1 for r in scored if r['predicted_ai'])
            out.write(f'flagged_ai={flagged}/{len(scored)} (no ground-truth labels found)\n')
        out.write('Note: evaluate on a held-out split to avoid threshold selection bias.\n')
    return EXIT_OK


def _bulk_records(path):
    try:
        with open(path, encoding='utf-8-sig') as handle:
            for position, (line, row) in enumerate(_eval_records(handle, False)):
                if line != position:
                    raise _bulk.BulkError('remove blank lines so indexes match the input rows')
                yield row
    except FileNotFoundError:
        raise _bulk.BulkError('bulk input file not found') from None
    except PermissionError:
        raise _bulk.BulkError('permission denied reading the bulk input file') from None
    except UnicodeError:
        raise _bulk.BulkError('bulk input must be UTF-8 JSONL') from None
    except OSError:
        raise _bulk.BulkError('could not read the bulk input file') from None
    except ValueError as exc:
        # The parser reports only the line number, never a path, field or document.
        raise _bulk.BulkError(str(exc)) from None


def _bulk_result(row):
    # IDs, errors, callback metadata, sentences and text are private. Correlate by index.
    summary = {'index': row['index'], 'status': row['status']}
    if row['status'] == 'failed':
        return summary
    result = row['result']
    status = _eval_status(result)
    score = result.get('score')
    if status == 'eligible':
        if isinstance(score, (int, float)) and not isinstance(score, bool) and 0 <= score <= 1:
            summary.update(score=score, verdict=result['verdict'])
        else:
            status = 'unknown'
    summary['review_status'] = status
    version = result.get('version')
    if isinstance(version, str) and re.fullmatch(r'(?:ml)?[0-9]{8}|v[0-9]{1,15}', version):
        summary['version'] = version
    return summary


def _cmd_bulk_detect(args, out):
    if args.bulk_action == 'plan':
        summary = _bulk_plan.plan(_bulk_records(args.dataset), args.output_dir)
        if args.json:
            _print_json(summary, out)
        else:
            out.write('Offline plan (no API calls). '
                      + ' '.join(f'{k}={v}' for k, v in summary.items()) + '\n')
        return EXIT_OK
    if args.timeout <= 0:
        raise _bulk.BulkError('--timeout must be positive')
    if args.bulk_action == 'submit':
        key = args.idempotency_key
        if key is None:
            key = os.environ.get('SAPLING_IDEMPOTENCY_KEY')
        options = dict(idempotency_key=key, strict_version=args.strict_version,
                       version=args.model_version, lang=args.lang)
        records = _bulk_records(args.dataset)
        if not args.live:
            plan = _bulk.submission(records, **options)
            items = plan.get('submission', plan)['items']
            summary = dict(dry_run=True, total_items=len(items),
                           total_chars=sum(len(row['text']) for row in items),
                           items_with_id=sum('id' in row for row in items))
            if args.json:
                _print_json(summary, out)
            else:
                out.write('Dry run (no API calls). Live jobs are paid and temporarily store '
                          'text.\n' + ' '.join(f'{k}={v}' for k, v in summary.items()) + '\n')
            return EXIT_OK
        if not key:
            raise _bulk.BulkError('save a unique submission key before --live and set '
                                  'SAPLING_IDEMPOTENCY_KEY or --idempotency-key')
        job = _make_client(args).aidetect_bulk(records, **options)
    elif args.bulk_action == 'status':
        client = _make_client(args)
        if args.wait is None:
            job = client.aidetect_bulk_status(args.bulk_id)
        else:
            job = client.wait_for_aidetect_bulk(args.bulk_id, timeout=args.wait)
    else:
        failed = False
        rows = _make_client(args).iter_aidetect_bulk_results(
            args.bulk_id, offset=args.offset, page_size=args.page_size,
            expected_version=args.expected_version)
        for row in rows:
            failed |= row['status'] == 'failed'
            out.write(json.dumps(_bulk_result(row)) + '\n')
        return EXIT_CHECK_FAILED if failed else EXIT_OK

    fields = ('bulk_id', 'status', 'total_items', 'total_chars', 'succeeded', 'failed', 'pending')
    summary = {field: job[field] for field in fields}
    if isinstance(job.get('idempotency_replayed'), bool):
        summary['idempotency_replayed'] = job['idempotency_replayed']
    if isinstance(job.get('expires_at'), int) and not isinstance(job['expires_at'], bool):
        summary['expires_at'] = job['expires_at']
    if args.json:
        _print_json(summary, out)
    else:
        out.write(' '.join(f'{k}={v}' for k, v in summary.items()) + '\n')
    return EXIT_CHECK_FAILED if job['status'] in ('partial', 'failed') else EXIT_OK


def _cmd_edits(args, out, stdin, spellcheck_only=False):
    client = _make_client(args)
    text = _read_text(args, stdin=stdin)
    kwargs = {'auto_apply': args.auto_apply}
    if args.lang:
        kwargs['lang'] = args.lang
    result = client.spellcheck(text, **kwargs) if spellcheck_only else client.edits(text, **kwargs)
    edits = result.get('edits') if isinstance(result, dict) else []
    if args.json:
        _print_json(result, out)
    elif args.auto_apply and isinstance(result, dict) and 'applied_text' in result:
        out.write(result['applied_text'] + '\n')
    else:
        if not edits:
            out.write('No edits suggested.\n')
        else:
            for edit in edits:
                sent = edit.get('sentence', '')
                start = edit.get('start', 0)
                end = edit.get('end', 0)
                original = sent[start:end] if isinstance(sent, str) else ''
                replacement = edit.get('replacement', '')
                err_type = edit.get('general_error_type') or edit.get('error_type') or ''
                label = f' [{err_type}]' if err_type else ''
                out.write(f'{original!r} -> {replacement!r}{label}\n')
    if args.fail_on_edits and edits:
        return EXIT_CHECK_FAILED
    return EXIT_OK


def _cmd_review(args, out, stdin):
    client = _make_client(args)
    text = _read_text(args, stdin=stdin)
    # Validate all requested checks before making the first metered request.
    if args.min_score is not None and (not args.rubric or not 1 <= args.min_score <= 5):
        raise ValueError('--min-score requires --rubric and a score from 1 to 5')
    if args.ruleset is not None:
        name = ' '.join(args.ruleset.split())
        control_chars = any(ord(c) < 32 or ord(c) == 127 for c in name)
        if not name or len(name.casefold()) > 100 or control_chars:
            raise ValueError('--ruleset requires a saved ruleset name of 1 to 100 characters')
        args.ruleset = name
    limit = 10000 if args.ruleset else 20000 if args.rubric else 100000
    if not text.strip() or '\x00' in text or len(text) > limit:
        raise ValueError(f'review requires 1 to {limit} characters of nonblank text without NUL')

    grammar = client.edits(text, lang=args.lang, include_banned_phrases=True)
    edits = grammar.get('edits') if isinstance(grammar, dict) else None
    if not isinstance(edits, list) or any(
            not isinstance(edit, dict) or 'replacement' not in edit for edit in edits):
        raise ValueError('invalid edits response')
    if grammar.get('degraded') or grammar.get('ignored-sentences'):
        raise ValueError('incomplete edits check, some sentences were skipped or degraded')

    report = {'grammar': grammar, 'failed_checks': []}
    banned = sum(edit['replacement'] is None for edit in edits)
    style = sum('style_rule' in edit or edit['replacement'] is None for edit in edits)
    lines = [f'edits={len(edits)} style_edits={style} banned_phrases={banned}']
    if args.fail_on_edits and edits:
        report['failed_checks'].append('edits')

    if args.ruleset:
        guide = client.styleguide(text, ruleset=args.ruleset)
        violations = guide.get('violations') if isinstance(guide, dict) else None
        compliant = guide.get('compliant') if isinstance(guide, dict) else None
        if (not isinstance(violations, list) or not isinstance(compliant, bool)
                or compliant != (not violations)):
            raise ValueError('invalid styleguide response')
        report['styleguide'] = guide
        lines.append(f'ruleset_violations={len(violations)}')
        style += len(violations)
    if args.fail_on_style and style:
        report['failed_checks'].append('style')

    if args.rubric:
        quality = client.quality(text, rubric=True)
        rubric = quality.get('rubric') if isinstance(quality, dict) else None
        # Only the rubric evaluates the whole document. The base score can cover a prefix.
        overall = rubric.get('overall') if isinstance(rubric, dict) else None
        dimensions = rubric.get('dimensions') if isinstance(rubric, dict) else None
        names = ('clarity', 'coherence', 'correctness', 'concision')
        if not isinstance(dimensions, dict) or any(
                not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 5
                for value in [overall] + [dimensions.get(name) for name in names]):
            raise ValueError('missing or invalid rubric scores')
        report['quality'] = quality
        scores = ' '.join(f'{name}={dimensions[name]}' for name in names)
        lines.append(f'rubric={overall}/5 {scores}')
        if args.min_score is not None and overall < args.min_score:
            report['failed_checks'].append('rubric')

    if args.json:
        _print_json(report, out)
    else:
        # Keep passages, suggestions and team rule descriptions out of CI logs.
        if report['failed_checks']:
            lines.append('failed_checks=' + ','.join(report['failed_checks']))
        out.write('\n'.join(lines) + '\n')
    return EXIT_CHECK_FAILED if report['failed_checks'] else EXIT_OK


def _cmd_pii(args, out, stdin):
    client = _make_client(args)
    text = _read_text(args, stdin=stdin)
    result = client.pii(
        text,
        types=_split_csv_arg(args.types),
        redact=True if args.redact else None,
    )
    if args.json:
        _print_json(result, out)
    elif args.redact and isinstance(result, dict) and 'redacted_text' in result:
        out.write(result['redacted_text'] + '\n')
    else:
        entities = result.get('entities') or []
        out.write(f"flagged={bool(result.get('flagged'))} entities={len(entities)}\n")
        for ent in entities:
            out.write(
                f"  [{ent.get('type')}] {ent.get('start')}:{ent.get('end')} "
                f"-> {ent.get('replacement')}\n"
            )
    if args.fail_on_pii and result.get('flagged'):
        return EXIT_CHECK_FAILED
    return EXIT_OK


def _cmd_plagiarism(args, out, stdin):
    client = _make_client(args)
    text = _read_text(args, stdin=stdin)
    result = client.plagiarism(
        text,
        exclude_quotes=True if args.exclude_quotes else None,
        exclude_bibliography=True if args.exclude_bibliography else None,
        zero_retention=True if args.zero_retention else None,
    )
    if args.json:
        _print_json(result, out)
    else:
        detected = bool(result.get('plagiarism_detected'))
        sim = result.get('similarity')
        sim_str = f'{sim:.4f}' if isinstance(sim, (int, float)) else 'n/a'
        sources = result.get('sources') or []
        out.write(f'plagiarism_detected={detected} similarity={sim_str} sources={len(sources)}\n')
        for src in sources[:5]:
            out.write(f"  - {src.get('url') or src.get('domain')}\n")
    if args.fail_on_plagiarism and result.get('plagiarism_detected'):
        return EXIT_CHECK_FAILED
    return EXIT_OK


def _cmd_chunk(args, out, stdin):
    client = _make_client(args)
    text = _read_text(args, stdin=stdin)
    kwargs = {}
    if args.step_size is not None:
        kwargs['step_size'] = args.step_size
    if args.html:
        result = client.chunk_html(text, args.max_length, **kwargs)
    else:
        result = client.chunk_text(text, args.max_length, **kwargs)
    if args.json:
        _print_json(result, out)
    else:
        chunks = result.get('chunks') or []
        for idx, chunk in enumerate(chunks, start=1):
            out.write(f'--- chunk {idx} ({len(chunk)} chars) ---\n{chunk}\n')
    return EXIT_OK


def _cmd_classify(args, out, stdin):
    client = _make_client(args)
    text = _read_text(args, stdin=stdin)
    labels = _split_csv_arg(args.labels)
    if not labels or len(labels) < 2:
        raise ValueError('--labels requires at least 2 comma-separated labels')
    result = client.classify(
        text,
        labels=labels,
        multi_label=True if args.multi_label else None,
        threshold=args.threshold,
        context=args.context,
    )
    if args.json:
        _print_json(result, out)
    else:
        out.write(f"label={result.get('label')} labels={result.get('labels')}\n")
        if result.get('rationale'):
            out.write(f"rationale: {result['rationale']}\n")
    return EXIT_OK


def _cmd_ner(args, out, stdin):
    client = _make_client(args)
    text = _read_text(args, stdin=stdin)
    result = client.ner(text, types=_split_csv_arg(args.types))
    if args.json:
        _print_json(result, out)
    else:
        entities = result.get('entities') or []
        out.write(f'entities={len(entities)}\n')
        for ent in entities:
            out.write(
                f"  [{ent.get('type')}] {ent.get('text')!r} "
                f"({ent.get('start')}:{ent.get('end')})\n"
            )
    return EXIT_OK


def _cmd_status(args, out, stdin):
    del stdin
    client = _make_client(args)
    status = client.account_status()
    limits = client.account_limits()
    combined = {'status': status, 'limits': limits}
    if args.json:
        _print_json(combined, out)
    else:
        out.write(json.dumps(combined, indent=2) + '\n')
    return EXIT_OK


def _cmd_models(args, out, stdin):
    del stdin
    client = _make_client(args, require_key=False)
    result = client.aidetect_models()
    if args.json:
        _print_json(result, out)
    else:
        out.write(f"default={result.get('default')}\n")
        for model in result.get('models') or []:
            out.write(
                f"  {model.get('version')} ({model.get('family')}, "
                f"status={model.get('status')})\n"
            )
    return EXIT_OK


def _bulk_parser(sub, common):
    bulk = sub.add_parser('bulk-detect', help='Plan offline or submit and resume paid jobs.')
    actions = bulk.add_subparsers(dest='bulk_action', required=True)
    plan = actions.add_parser(
        'plan', allow_abbrev=False, help='Count or split a large JSONL dataset offline.',
        description='Validate and count jobs locally. No API calls, key or charges. '
                    'Only --output-dir saves job files containing source text and a separate '
                    'manifest with one retry key per job.')
    plan.add_argument('dataset', help='UTF-8 JSONL with text and optional globally unique id.')
    plan.add_argument('--json', action='store_true', help='Print only aggregate counts as JSON.')
    plan.add_argument('--output-dir', metavar='NEW_PRIVATE_DIR',
                      help='Write job files and a private manifest in a new POSIX directory.')
    submit = actions.add_parser(
        'submit', parents=[common], allow_abbrev=False, help='Validate JSONL or submit one job.',
        description='Offline by default. Live submission uses paid scoring and temporarily stores '
                    'text. For zero retention use synchronous detection.')
    submit.add_argument('dataset', help='UTF-8 JSONL with text and optional unique id per row.')
    mode = submit.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true', help='Check without API calls (default).')
    mode.add_argument('--live', action='store_true', help='Submit one paid job and print its ID.')
    submit.add_argument('--idempotency-key', help='Submission ID or SAPLING_IDEMPOTENCY_KEY.')
    submit.add_argument('--lang', help='Detector language code or auto.')
    submit.add_argument('--model-version', help='Requested detector version.')
    submit.add_argument('--strict-version', action='store_true', default=None,
                        help='Require --model-version for all successful results.')
    status = actions.add_parser('status', parents=[common], help='Check a saved job ID.')
    status.add_argument('bulk_id', help='UUID from the job receipt.')
    status.add_argument('--wait', type=int, metavar='SECONDS', help='Wait up to this many seconds.')
    results = actions.add_parser(
        'results', parents=[common], help='Stream finished results as text-free JSONL by index.')
    results.add_argument('bulk_id', help='UUID from the job receipt.')
    results.add_argument('--offset', type=int, default=0, help='First zero-based index to read.')
    results.add_argument('--page-size', type=int, default=100, help='Items per GET (1–1,000).')
    results.add_argument('--expected-version', help='Also verify each successful model version.')


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--api-key', help='Sapling API key (defaults to SAPLING_API_KEY env var).')
    common.add_argument('--hostname', help='Custom API hostname (e.g. for self-hosted deployments).')
    common.add_argument('--timeout', type=int, default=120, help='Request timeout in seconds.')
    common.add_argument('--json', action='store_true', help='Print JSON output.')

    parser = argparse.ArgumentParser(
        prog='sapling',
        description='Command-line interface for the Sapling.ai API.',
    )
    parser.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
    sub = parser.add_subparsers(dest='command', required=True)
    _bulk_parser(sub, common)

    p_detect = sub.add_parser('detect', parents=[common], help='Run AI content detection.')
    p_detect.add_argument('text', nargs='?', help='Text to check (or "-" to read stdin).')
    p_detect.add_argument('-f', '--file', help='Path to a UTF-8 text file to check.')
    p_detect.add_argument('--url', help='Public URL to fetch and score via /url-aidetect.')
    p_detect.add_argument('--lang', help='ISO 639-1 language code (or "auto").')
    p_detect.add_argument('--no-sentences', action='store_true', help='Omit per-sentence scores.')
    p_detect.add_argument('--zero-retention', action='store_true', help='Disable caching/retention.')
    p_detect.add_argument(
        '--fail-above',
        type=float,
        help='Exit with status 2 if score >= threshold (useful in CI).',
    )

    p_eval = sub.add_parser(
        'eval-detect',
        parents=[common],
        help='Validate a dataset offline or run a paid JSONL or CSV detector evaluation.',
        description='Scoring uses paid API access. Use --dry-run to check the dataset offline.',
        epilog='https://sapling.ai/docs/api/api-reporting/#per-request-usage',
    )
    p_eval.add_argument('dataset', help='Path to a .jsonl or .csv file.')
    p_eval.add_argument('--dry-run', action='store_true',
                        help='Validate locally and count scoring batches. No key or API calls.')
    p_eval.add_argument('--return-usage', action='store_true',
                        help='Show characters submitted for metering before repeat-request '
                             'deduplication. Live evaluations only.')
    p_eval.add_argument('--min-words', type=int,
                        help='Abstain on short or list-like text (1-1000). Still billed.')
    p_eval.add_argument('--text-col', default='text', help='Column/key containing document text.')
    p_eval.add_argument('--label-col', help='Column/key with ai/human labels (default: label).')
    p_eval.add_argument('--threshold', type=float, default=0.5, help='Score cut-off for AI label.')
    p_eval.add_argument('--batch-size', type=int, default=10, help='Batch size per request (1-10).')
    p_eval.add_argument('--limit', type=int, help='Evaluate at most N rows.')
    p_eval.add_argument('--lang', help='ISO 639-1 language code.')
    p_eval.add_argument('--zero-retention', action='store_true', help='Disable caching/retention.')
    for detector in (p_detect, p_eval):
        detector.add_argument('--model-version', help='Pin a specific AI detector model version.')
        detector.add_argument(
            '--strict-version', action='store_true', default=None,
            help='Require --model-version and reject unavailable or unverified versions.',
        )

    for name, help_text in (
        ('edits', 'Check grammar, spelling, and style.'),
        ('spellcheck', 'Check spelling only.'),
    ):
        p_ed = sub.add_parser(name, parents=[common], help=help_text)
        p_ed.add_argument('text', nargs='?', help='Text to check (or "-" to read stdin).')
        p_ed.add_argument('-f', '--file', help='Path to a UTF-8 text file.')
        p_ed.add_argument('--lang', help='ISO 639-1 language code.')
        p_ed.add_argument('--auto-apply', action='store_true', help='Output corrected text.')
        p_ed.add_argument(
            '--fail-on-edits',
            action='store_true',
            help='Exit with status 2 when any edits are suggested.',
        )

    review = sub.add_parser(
        'review', parents=[common], help='Review writing against team style and quality checks.',
        description='Run one edits request including banned phrases, without applying changes. '
                    'Extra checks are billed separately. JSON includes passages and suggestions.',
    )
    review.add_argument('text', nargs='?', help='Text to check (or "-" to read stdin).')
    review.add_argument('-f', '--file', help='Path to a UTF-8 text file.')
    review.add_argument('--lang', help='Language code for the edits check.')
    review.add_argument('--ruleset', help='Add a billed styleguide check by saved ruleset name.')
    review.add_argument('--rubric', action='store_true',
                        help='Add a billed quality rubric check (1-5).')
    review.add_argument('--min-score', type=int,
                        help='Exit 2 below this overall score (1-5). Requires --rubric.')
    review.add_argument('--fail-on-edits', action='store_true',
                        help='Exit 2 for any edit, including banned phrases.')
    review.add_argument('--fail-on-style', action='store_true',
                        help='Exit 2 for a style rule, banned phrase or saved ruleset violation.')

    p_pii = sub.add_parser('pii', parents=[common], help='Detect and optionally redact PII.')
    p_pii.add_argument('text', nargs='?', help='Text to scan (or "-" to read stdin).')
    p_pii.add_argument('-f', '--file', help='Path to a UTF-8 text file.')
    p_pii.add_argument('--types', help='Comma-separated PII types (e.g. email,phone,ssn).')
    p_pii.add_argument('--redact', action='store_true', help='Return redacted text.')
    p_pii.add_argument(
        '--fail-on-pii',
        action='store_true',
        help='Exit with status 2 if PII is detected.',
    )

    p_plag = sub.add_parser('plagiarism', parents=[common], help='Check text for web plagiarism.')
    p_plag.add_argument('text', nargs='?', help='Text to check (or "-" to read stdin).')
    p_plag.add_argument('-f', '--file', help='Path to a UTF-8 text file.')
    p_plag.add_argument('--exclude-quotes', action='store_true', help='Ignore quoted passages.')
    p_plag.add_argument(
        '--exclude-bibliography',
        action='store_true',
        help='Ignore trailing bibliography/references.',
    )
    p_plag.add_argument('--zero-retention', action='store_true', help='Disable caching/retention.')
    p_plag.add_argument(
        '--fail-on-plagiarism',
        action='store_true',
        help='Exit with status 2 if plagiarism is detected.',
    )

    p_chunk = sub.add_parser('chunk', parents=[common], help='Split text or HTML into chunks.')
    p_chunk.add_argument('text', nargs='?', help='Text/HTML to chunk (or "-" to read stdin).')
    p_chunk.add_argument('-f', '--file', help='Path to a UTF-8 file.')
    p_chunk.add_argument('--html', action='store_true', help='Strip HTML and chunk via chunk_html.')
    p_chunk.add_argument('--max-length', type=int, required=True, help='Max characters per chunk.')
    p_chunk.add_argument('--step-size', type=int, help='Optional split search window.')

    p_cls = sub.add_parser('classify', parents=[common], help='Zero-shot text classification.')
    p_cls.add_argument('text', nargs='?', help='Text to classify (or "-" to read stdin).')
    p_cls.add_argument('-f', '--file', help='Path to a UTF-8 text file.')
    p_cls.add_argument('--labels', required=True, help='Comma-separated candidate labels (2-20).')
    p_cls.add_argument('--multi-label', action='store_true', help='Allow multiple labels.')
    p_cls.add_argument('--threshold', type=float, help='Multi-label score threshold (0-1).')
    p_cls.add_argument('--context', help='Optional classification context.')

    p_ner = sub.add_parser('ner', parents=[common], help='Extract named entities.')
    p_ner.add_argument('text', nargs='?', help='Text to analyze (or "-" to read stdin).')
    p_ner.add_argument('-f', '--file', help='Path to a UTF-8 text file.')
    p_ner.add_argument('--types', help='Comma-separated entity types.')

    sub.add_parser('status', parents=[common], help='Show API key status and rate limits.')
    sub.add_parser('models', parents=[common], help='List available AI detector models.')

    return parser


def main(argv=None, stdout=None, stderr=None, stdin=None):
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == 'bulk-detect':
            return _cmd_bulk_detect(args, out)
        if args.command == 'detect':
            return _cmd_detect(args, out, stdin)
        if args.command == 'eval-detect':
            return _cmd_eval_detect(args, out, stdin)
        if args.command == 'edits':
            return _cmd_edits(args, out, stdin, spellcheck_only=False)
        if args.command == 'spellcheck':
            return _cmd_edits(args, out, stdin, spellcheck_only=True)
        if args.command == 'review':
            return _cmd_review(args, out, stdin)
        if args.command == 'pii':
            return _cmd_pii(args, out, stdin)
        if args.command == 'plagiarism':
            return _cmd_plagiarism(args, out, stdin)
        if args.command == 'chunk':
            return _cmd_chunk(args, out, stdin)
        if args.command == 'classify':
            return _cmd_classify(args, out, stdin)
        if args.command == 'ner':
            return _cmd_ner(args, out, stdin)
        if args.command == 'status':
            return _cmd_status(args, out, stdin)
        if args.command == 'models':
            return _cmd_models(args, out, stdin)
        raise ValueError(f'unknown command: {args.command}')
    except SaplingError as exc:
        if args.command in ('detect', 'eval-detect', 'bulk-detect'):
            message = _detector_error(exc, args.hostname)
            if (args.command == 'bulk-detect' and args.bulk_action == 'submit'
                    and exc.status_code >= 500):
                message += '. A paid job may exist. Retry only with the same key and request.'
            err.write(message + '\n')
            return EXIT_ERROR
        error_code = exc.code
        code = f' ({error_code})' if error_code else ''
        detail = '' if args.command == 'review' else f': {exc.body}'
        err.write(f'Sapling API error HTTP {exc.status_code}{code}{detail}\n')
        return EXIT_ERROR
    except _bulk.BulkError as exc:
        err.write(f'Error: {exc}\n')
        return EXIT_ERROR
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        if args.command == 'bulk-detect':
            if args.bulk_action == 'plan':
                err.write('Offline planning stopped. Check available disk space and choose '
                          'a new directory under a writable parent.\n')
            elif not (args.api_key or os.environ.get('SAPLING_API_KEY')):
                err.write(_missing_key_message(args.hostname) + '\n')
            elif args.bulk_action == 'submit':
                err.write('Submission unconfirmed. A paid job may exist. Check before retrying '
                          'with the same key, items and options.\n')
            elif isinstance(exc, TimeoutError):
                err.write('Polling timed out. Resume status with the same bulk_id.\n')
            else:
                err.write('Bulk read stopped. Check your connection and server settings. '
                          'Resume with the same bulk_id.\n')
            return EXIT_ERROR
        if args.command == 'detect' and isinstance(exc, (OSError, UnicodeError)):
            err.write('Error: check your input file and detector connection.\n')
        elif args.command == 'eval-detect' and isinstance(exc, OSError):
            err.write('Error: could not complete detector evaluation\n')
        else:
            err.write(f'Error: {exc}\n')
        return EXIT_ERROR


if __name__ == '__main__':
    sys.exit(main())
