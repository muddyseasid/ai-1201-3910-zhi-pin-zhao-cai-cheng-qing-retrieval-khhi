"""把持久化的条款拦截标记投影到一次查询决定上。

投影是只读的：无论决定是当场计算还是来自回执重放，返回给调用方的便笺都只保留
可用引文；被拦片段连同原因进入 ``blocked_clauses``。标记本身只由反馈写入，
重查与重试都不会新增标记。
"""

from collections import Counter
from hashlib import sha256

from ..addendum_citations.quotes import citation_focus, source_coverage
from ..tender_passages.extract import sections
from .contracts import (FEEDBACK_BLOCKED, MARKER_BLOCKED, MARKER_DOCUMENT_REMOVED,
                         MARKER_PRESENT_NOT_RETURNED, MARKER_TEXT_CHANGED, ClauseMark,
                         question_key)


def section_digests(row: dict) -> dict:
    """当前行所有检索句段的文本摘要 -> (start, end, text)。"""
    found = {}
    body = row.get('body', '') if isinstance(row, dict) else ''
    for start, end, _terms in sections(body):
        text = body[start:end]
        found[sha256(text.encode('utf-8')).hexdigest()] = (start, end, text)
    return found


def _block_record(citation: dict, mark: ClauseMark) -> dict:
    return {
        'document': citation.get('document'),
        'revision': citation.get('revision'),
        'version': citation.get('version'),
        'start': citation.get('start'),
        'end': citation.get('end'),
        'digest': citation.get('digest'),
        'quote': citation.get('quote'),
        'reason': FEEDBACK_BLOCKED,
        'code': FEEDBACK_BLOCKED,
        'match_basis': 'CONTENT_DIGEST',
        'marker_id': mark.id,
        'marker_key': mark.marker_key,
        'source_run': mark.run,
        'source_event': mark.event,
        'flagged_revision': mark.revision,
        'carried_across_revision': citation.get('revision') != mark.revision,
    }


def marker_statuses(marks, snapshot, blocked_marker_keys: set) -> list:
    rows = getattr(snapshot, 'rows', {}) or {}
    statuses = []
    for mark in marks:
        row = rows.get(mark.document)
        entry = {
            'marker_id': mark.id,
            'marker_key': mark.marker_key,
            'document': mark.document,
            'flagged_revision': mark.revision,
            'digest': mark.digest,
            'reason': mark.reason,
            'source_run': mark.run,
            'status': MARKER_BLOCKED if mark.marker_key in blocked_marker_keys else None,
            'current_revision': None,
            'matching_spans': [],
        }
        if row is None:
            entry['status'] = entry['status'] or MARKER_DOCUMENT_REMOVED
            statuses.append(entry)
            continue
        entry['current_revision'] = row.get('revision')
        digests = section_digests(row)
        for digest, (start, end, _text) in digests.items():
            if digest == mark.digest:
                entry['matching_spans'].append({'start': start, 'end': end})
        if entry['status'] is None:
            entry['status'] = MARKER_PRESENT_NOT_RETURNED if entry['matching_spans'] else MARKER_TEXT_CHANGED
        statuses.append(entry)
    return statuses


def _recompute_metrics(previous: dict | None, items: list) -> dict:
    metrics = dict(previous or {})
    metrics['shown'] = len(items)
    metrics['groups_shown'] = len({item.get('group') for item in items if isinstance(item, dict)})
    scores = [item.get('score') for item in items if isinstance(item, dict) and isinstance(item.get('score'), (int, float))]
    metrics['mean_score'] = round(sum(scores) / len(scores), 7) if scores else None
    return metrics


def project_feedback_blocks(answer: dict, snapshot, request, marks) -> dict:
    """返回应用当前问题作用域内标记后的决定视图。

    没有命中任何标记时原样返回 ``answer``（保证无反馈场景的重试逐字一致）。
    """
    marks = tuple(marks or ())
    scope_key = question_key(request)
    relevant = [mark for mark in marks if mark.question_key == scope_key]
    if not relevant:
        return answer

    index = {}
    for mark in relevant:
        index.setdefault((mark.document, mark.digest), mark)

    citations = list(answer.get('citations') or ())
    kept, blocked, removed_length = [], [], 0
    blocked_marker_keys = set()
    for citation in citations:
        mark = index.get((citation.get('document'), citation.get('digest')))
        if mark is None:
            kept.append(citation)
            continue
        blocked.append(_block_record(citation, mark))
        blocked_marker_keys.add(mark.marker_key)
        try:
            removed_length += len(citation.get('quote') or '')
        except TypeError:
            removed_length += citation.get('end', 0) - citation.get('start', 0)

    if not blocked:
        # 标记存在但本次便笺没有对应引文（例如改版后文字已变）：仍给出空拦截清单与标记状态。
        projected = dict(answer)
        projected['blocked_clauses'] = []
        projected['blocked'] = []
        projected['blocked_count'] = 0
        projected['blocked_reasons'] = {}
        projected['feedback_markers'] = marker_statuses(relevant, snapshot, blocked_marker_keys)
        return projected

    kept_documents = {citation.get('document') for citation in kept}
    items = [item for item in answer.get('items') or ()
             if not isinstance(item, dict) or item.get('key') in kept_documents]

    projected = dict(answer)
    projected['citations'] = kept
    projected['items'] = items
    projected['blocked_clauses'] = blocked
    projected['blocked'] = blocked
    projected['blocked_count'] = len(blocked)
    reason_counts = dict(Counter(record['reason'] for record in blocked))
    projected['blocked_reasons'] = reason_counts
    merged_filtered = dict(answer.get('filtered') or {})
    for reason, count in reason_counts.items():
        merged_filtered[reason] = merged_filtered.get(reason, 0) + count
    projected['filtered'] = merged_filtered
    projected['feedback_markers'] = marker_statuses(relevant, snapshot, blocked_marker_keys)
    projected['answer'] = '\n'.join(citation.get('quote', '') for citation in kept)
    projected['source_coverage'] = source_coverage(kept)
    projected['focus'] = citation_focus(kept)
    projected['unused_characters'] = answer.get('unused_characters', 0) + removed_length
    projected['decision'] = 'EXTRACTED_WITH_CITATIONS' if kept else 'NO_VISIBLE_SUPPORT'
    projected['status'] = 'ready' if items else 'no_match'
    projected['selection_metrics'] = _recompute_metrics(answer.get('selection_metrics'), items)
    return projected
