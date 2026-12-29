'''Command-line interface for the Sapling API.

Installed as the ``sapling`` console script (or invoked via ``python -m sapling``).
Uses only the Python standard library and ``SaplingClient`` (no extra runtime
dependencies).
'''
import argparse
import csv
import json
import os
import sys
import time

from .client import SaplingClient, SaplingError
from .version import __version__

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CHECK_FAILED = 2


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


def _make_client(args, require_key=True):
    api_key = args.api_key or os.environ.get('SAPLING_API_KEY', '')
    if require_key and not api_key:
        raise ValueError(
            'API key required: set SAPLING_API_KEY or pass --api-key. '
            'Get a key at https://sapling.ai/api_settings.'
        )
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
    val = str(raw).strip().lower()
    if val in ('ai', 'generated', 'machine', '1', 'true', 'yes'):
        return True
    if val in ('human', 'real', '0', 'false', 'no'):
        return False
    return None


def _load_eval_rows(path, text_col, label_col, limit):
    rows = []
    lower = path.lower()
    with open(path, 'r', encoding='utf-8') as handle:
        if lower.endswith('.csv'):
            reader = csv.DictReader(handle)
            for idx, row in enumerate(reader):
                if limit is not None and len(rows) >= limit:
                    break
                text = (row.get(text_col) or '').strip()
                if not text:
                    continue
                rows.append({
                    'index': idx,
                    'text': text,
                    'label': _parse_bool_label(row.get(label_col)),
                })
        else:
            for idx, line in enumerate(handle):
                if limit is not None and len(rows) >= limit:
                    break
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if not isinstance(obj, dict):
                    raise ValueError(f'line {idx + 1}: expected JSON object')
                text = str(obj.get(text_col) or '').strip()
                if not text:
                    continue
                rows.append({
                    'index': idx,
                    'text': text,
                    'label': _parse_bool_label(obj.get(label_col)),
                })
    return rows


# The AI detector accepts at most this many characters per request, summed over
# a batch's texts.
AIDETECT_MAX_REQUEST_CHARS = 200000


def _eval_batches(rows, batch_size, max_chars=AIDETECT_MAX_REQUEST_CHARS):
    '''Split rows into consecutive batches of at most batch_size rows whose texts
    total at most max_chars. A row longer than max_chars goes alone.'''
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


def _cmd_eval_detect(args, out, stdin):
    del stdin
    client = _make_client(args)
    rows = _load_eval_rows(args.dataset, args.text_col, args.label_col, args.limit)
    if not rows:
        raise ValueError(f'no non-empty rows found in {args.dataset}')

    batch_size = max(1, min(args.batch_size, 10))
    scored = []
    latencies_ms = []

    for chunk in _eval_batches(rows, batch_size):
        texts = [item['text'] for item in chunk]
        kwargs = {'sent_scores': False}
        if args.lang:
            kwargs['lang'] = args.lang
        if args.model_version:
            kwargs['version'] = args.model_version
        if args.strict_version:
            kwargs['strict_version'] = True
        if args.zero_retention:
            kwargs['zero_retention'] = True

        t0 = time.monotonic()
        if len(texts) == 1:
            resp = client.aidetect(texts[0], **kwargs)
            results = [resp]
        else:
            resp = client.aidetect(texts, **kwargs)
            results = resp.get('results') if isinstance(resp, dict) else []
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        per_item_ms = elapsed_ms / max(1, len(chunk))

        for item, res in zip(chunk, results):
            score = res.get('score') if isinstance(res, dict) else None
            if args.strict_version and (type(score) not in (int, float) or not 0 <= score <= 1):
                raise ValueError('missing or invalid detector score in strict evaluation')
            latencies_ms.append(per_item_ms)
            scored.append({
                'index': item['index'],
                'chars': len(item['text']),
                'label': item['label'],
                'score': score,
                'predicted_ai': (isinstance(score, (int, float)) and score >= args.threshold),
                'verdict': res.get('verdict') if isinstance(res, dict) else None,
            })
            if args.strict_version and 'language_supported' in res:
                scored[-1]['language_supported'] = res['language_supported']

    summary = {
        'dataset': args.dataset,
        'count': len(scored),
        'threshold': args.threshold,
        'avg_latency_ms': round(sum(latencies_ms) / max(1, len(latencies_ms)), 1),
        'total_chars': sum(r['chars'] for r in scored),
    }
    if args.strict_version:
        # The client has checked every result against this exact version.
        summary.update(strict_version=True, version=args.model_version)

    labeled = [r for r in scored if r['label'] is not None and isinstance(r['score'], (int, float))]
    if labeled:
        tp = sum(1 for r in labeled if r['label'] and r['predicted_ai'])
        fp = sum(1 for r in labeled if not r['label'] and r['predicted_ai'])
        tn = sum(1 for r in labeled if not r['label'] and not r['predicted_ai'])
        fn = sum(1 for r in labeled if r['label'] and not r['predicted_ai'])
        total = len(labeled)
        summary['metrics'] = {
            'labeled': total,
            'tp': tp,
            'fp': fp,
            'tn': tn,
            'fn': fn,
            'accuracy': round((tp + tn) / total, 4) if total else None,
            'precision': round(tp / (tp + fp), 4) if (tp + fp) else None,
            'recall': round(tp / (tp + fn), 4) if (tp + fn) else None,
            'fpr': round(fp / (fp + tn), 4) if (fp + tn) else None,
        }
    summary['results'] = scored

    if args.json:
        _print_json(summary, out)
    else:
        out.write(
            f"Evaluated {summary['count']} rows ({summary['total_chars']} chars, "
            f"avg {summary['avg_latency_ms']} ms/item, threshold={args.threshold})\n"
        )
        if args.strict_version:
            out.write(f'verified detector version={args.model_version}\n')
            unsupported = sum(row.get('language_supported') is False for row in scored)
            if unsupported:
                out.write(f'warning: rows with unsupported language={unsupported}\n')
        metrics = summary.get('metrics')
        if metrics:
            out.write(
                f"accuracy={metrics['accuracy']} precision={metrics['precision']} "
                f"recall={metrics['recall']} fpr={metrics['fpr']} "
                f"(tp={metrics['tp']} fp={metrics['fp']} tn={metrics['tn']} fn={metrics['fn']})\n"
            )
        else:
            flagged = sum(1 for r in scored if r['predicted_ai'])
            out.write(f'flagged_ai={flagged}/{len(scored)} (no ground-truth labels found)\n')
        out.write('Note: evaluate on a held-out split to avoid threshold selection bias.\n')
    return EXIT_OK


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
        if not isinstance(violations, list) or guide.get('compliant') is not (violations == []):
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
                type(value) is not int or not 1 <= value <= 5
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


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--api-key', help='Sapling API key (defaults to SAPLING_API_KEY env var).')
    common.add_argument('--hostname', help='Custom API hostname (e.g. for self-hosted deployments).')
    common.add_argument('--timeout', type=int, default=120, help='Request timeout in seconds.')
    common.add_argument('--json', action='store_true', help='Print raw JSON response.')

    parser = argparse.ArgumentParser(
        prog='sapling',
        description='Command-line interface for the Sapling.ai API.',
    )
    parser.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
    sub = parser.add_subparsers(dest='command', required=True)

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
        help='Evaluate AI detection over a JSONL or CSV file (with optional labels).',
    )
    p_eval.add_argument('dataset', help='Path to a .jsonl or .csv file.')
    p_eval.add_argument('--text-col', default='text', help='Column/key containing document text.')
    p_eval.add_argument('--label-col', default='label', help='Optional column/key with ai/human label.')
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
        code = f' ({exc.code})' if exc.code else ''
        detail = '' if args.command == 'review' else f': {exc.body}'
        err.write(f'Sapling API error HTTP {exc.status_code}{code}{detail}\n')
        return EXIT_ERROR
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        err.write(f'Error: {exc}\n')
        return EXIT_ERROR


if __name__ == '__main__':
    sys.exit(main())
