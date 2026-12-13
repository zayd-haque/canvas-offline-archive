"""Compare Keyword Heuristics, Gemini Flash-Lite and the Gemini Decisions hybrid.

Uses the synthetic labelled fixtures in tests/organization_benchmark.py (tune
and held-out splits) and tests/organization_challenge.py. Live API calls need
a Gemini key in the normal places (GEMINI_API_KEY, .secrets/credentials.json
or ~/.canvas_credentials.json). Raw answers are cached so the threshold sweep
and reruns cost nothing extra. The report holds ids, labels and predictions
only, never document text.

Run: python3 tools/benchmark_gemini_decisions.py --cache /tmp/decisions-cache.json
"""
import argparse
import contextlib
import io
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'Canvas Module Downloader'))

import organizer  # noqa: E402
import decisions_classifier as dc  # noqa: E402
from llm_client import ProviderError, query_gemini_decisions  # noqa: E402
from tests import organization_benchmark as bench  # noqa: E402
from tests import organization_challenge as challenge  # noqa: E402

NO_CONTEXT = "No course knowledge guide available."
THRESHOLDS = [0.0, 0.5, 0.6, 0.7, 0.75, 0.8, 0.85, 0.9, 0.95, 1.01]


def rows():
    for split in ('tune', 'heldout'):
        for row in bench.cases(split):
            yield {**row, 'split': split}
    for index, (role, filename, title, content) in enumerate(challenge.ROWS):
        yield {'id': f'challenge-{index:03}', 'split': 'challenge', 'filename': filename, 'title': title,
               'module_name': '', 'content': content, 'config': {}, 'expected': bench.FOLDERS[role]}


def flash_lite(row, model):
    config = {'llm_provider': 'gemini', 'gemini_classifier': 'flash-lite', 'gemini_tier': 'paid', **row['config']}
    if model:
        config['gemini_model'] = model
    with contextlib.redirect_stdout(io.StringIO()):
        return organizer.categorize_with_ai(row['filename'], row['title'], '/nonexistent-benchmark', config,
                                            'TEST_COURSE', [], row['module_name'], extracted_content=row['content'])


def decisions(row):
    text = dc.build_input(row['filename'], row['title'], row['module_name'], (row['content'] or 'No text extracted.')[:3500],
                          NO_CONTEXT, row['config'].get('course_term', ''))
    with contextlib.redirect_stdout(io.StringIO()):
        return query_gemini_decisions(text, dc.QUESTIONS, {'gemini_tier': 'paid'})


def collect(cache_path, model):
    cache = json.loads(cache_path.read_text()) if cache_path and cache_path.exists() else {}
    for row in rows():
        entry = cache.setdefault(row['id'], {})
        entry['expected'] = row['expected']
        entry['split'] = row['split']
        entry['rules'] = organizer.classify_document(row['filename'], row['title'], row['module_name'],
                                                     row['content'], row['config'])
        for name, call in (('flash_lite', lambda: flash_lite(row, model)), ('decisions', lambda: decisions(row))):
            if name not in entry:
                try:
                    entry[name] = call()
                except ProviderError as exc:
                    entry[name] = None
                    entry[name + '_error'] = str(exc)[:300]
        if cache_path:
            cache_path.write_text(json.dumps(cache, indent=1))
    return cache


def hybrid(entry, threshold):
    """Folder the hybrid would pick, and whether it asked Flash-Lite."""
    answers = entry.get('decisions')
    if not answers:
        return None, True
    identity = entry.get('identity', '')
    result = dc.decide(answers, organizer.DEFAULT_FOLDERS, {'gemini_decisions_threshold': threshold}, identity)
    if result['escalate']:
        return entry.get('flash_lite'), True
    return result['folder'], False


def score(entries, pick):
    total = len(entries)
    correct = sum(1 for e in entries if pick(e) == e['expected'])
    return {'correct': correct, 'total': total, 'accuracy': round(correct / total, 4) if total else None}


def report(cache):
    groups = {'tune': [], 'heldout': [], 'challenge': []}
    for entry in cache.values():
        groups[entry['split']].append(entry)
    groups['all'] = [e for g in ('tune', 'heldout', 'challenge') for e in groups[g]]
    out = {'methods': {}, 'hybrid_sweep': {}, 'errors': {}}
    for split, entries in groups.items():
        out['methods'][split] = {
            'rules': score(entries, lambda e: e['rules']),
            'flash_lite': score(entries, lambda e: e.get('flash_lite')),
            'decisions_only': score(entries, lambda e: dc.decide(e['decisions'], organizer.DEFAULT_FOLDERS,
                                                                 {'gemini_decisions_threshold': 0}, '')['folder']
                                    if e.get('decisions') else None),
        }
        sweep = {}
        for threshold in THRESHOLDS:
            picks = [hybrid(e, threshold) for e in entries]
            correct = sum(1 for e, (folder, _) in zip(entries, picks) if folder == e['expected'])
            asked = sum(1 for _, escalated in picks if escalated)
            sweep[str(threshold)] = {'accuracy': round(correct / len(entries), 4) if entries else None,
                                     'correct': correct, 'sent_to_flash_lite': asked}
        out['hybrid_sweep'][split] = sweep
    out['errors'] = {k: {m: v.get(m + '_error') for m in ('flash_lite', 'decisions') if v.get(m + '_error')}
                     for k, v in cache.items() if v.get('flash_lite_error') or v.get('decisions_error')}
    out['mistakes'] = {
        k: {'expected': v['expected'], 'rules': v['rules'], 'flash_lite': v.get('flash_lite'),
            'decisions_role': (v.get('decisions') or {}).get('role', {}).get('choice'),
            'decisions_confidence': (v.get('decisions') or {}).get('role', {}).get('confidence')}
        for k, v in cache.items()
        if len({v['rules'], v.get('flash_lite'), v['expected']}) > 1 or (
            v.get('decisions') and hybrid(v, 0)[0] != v['expected'])}
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--cache', type=Path, help='JSON file for raw answers; reruns reuse it')
    parser.add_argument('--model', help='Flash-Lite model id (default: app default)')
    parser.add_argument('--report-only', action='store_true', help='Do not call any API; report from --cache')
    args = parser.parse_args(argv)
    if args.report_only:
        cache = json.loads(args.cache.read_text())
    else:
        cache = collect(args.cache, args.model)
    print(json.dumps(report(cache), indent=1))
    return 0


if __name__ == '__main__':
    sys.exit(main())
