from dataclasses import asdict, replace
from pathlib import Path

from .model import Candidate, Conflict, ContractError, Missing, Request, identifier, integer, mapping
from .addendum_editions.service import Catalog
from .tender_passages.service import compile_index, inspect_query
from .notice_freshness.service import distribution, epoch_horizon, validate as signal_policy
from .disclosure_windows.service import available, eligible_revision, validate as guard_policy
from .addendum_citations.service import choose_with_metrics, validate as selection_policy
from .amendment_chain.service import assess, validate as operation_policy
from .clarification_log.contracts import RunKey, rolling_funnel
from .clarification_log.service import Receipts
from .clause_feedback import project_feedback_blocks, question_key, question_scope
from .clause_feedback.contracts import (FEEDBACK_BLOCKED, fragment_digest, marker_identity,
                                        parse_clause_references, question_key_from_text)
from .clause_feedback.projection import section_digests


class Desk:
    def __init__(self, home):
        path = Path(home)
        self.catalog = Catalog(path / 'catalog.sqlite3', self._compile)
        self.receipts = Receipts(path / 'activity.sqlite3')

    @staticmethod
    def _compile(rows, policy, previous, changed):
        signal_policy(policy)
        guard_policy(policy)
        selection_policy(policy)
        operation_policy(policy)
        return compile_index(rows, policy, previous, changed)

    def find(self, payload):
        request = Request.parse(payload)
        for _ in range(3):
            snapshot = self.catalog.read()
            key = RunKey.build(request, snapshot)
            answer = self.receipts.replay(key)
            if answer is None:
                answer = self._decide(snapshot, request, key)
            if self.catalog.read().epoch == snapshot.epoch:
                return self._apply_clause_feedback(snapshot, request, answer)
        raise Conflict('CATALOG_MOVED_DURING_REQUEST')

    def _apply_clause_feedback(self, snapshot, request, answer):
        marks = self.receipts.marks_for_question(question_key(request))
        return project_feedback_blocks(answer, snapshot, request, marks)

    def blocks(self, question=''):
        marks = self.receipts.all_marks(question or None)
        return {'count': len(marks), 'marks': [mark.as_dict() for mark in marks]}

    def record_block(self, payload):
        """登记条款拦截标记。

        带 ``run/epoch`` 的反馈式载荷走 ``/outcomes`` 契约（回锚决定引文）；
        否则按当前登记内容把片段坐标/摘要解析为内容身份后直接落标记。
        """
        mapping(payload, 'block request')
        if payload.get('run') is not None and payload.get('epoch') is not None:
            return self.receipts.record_outcome(payload)
        references = parse_clause_references(payload)
        if not references:
            raise ContractError('clause: CLAUSE_IDENTITY_REQUIRED')
        snapshot = self.catalog.read()
        at = integer(payload.get('at'), 'at')
        question_text = payload.get('query') or payload.get('question') or ''
        follow_up = payload.get('follow_up') or ''
        question_key_value = (payload.get('question_key')
                              or question_key_from_text(question_text, follow_up))
        event = identifier(payload.get('event') or 'operator-block', 'event')
        run = identifier(payload.get('run') or 'direct-block', 'run')
        reason = payload.get('reason') or FEEDBACK_BLOCKED
        states = []
        for ref in references:
            anchor = self._resolve_mark_reference(ref, snapshot)
            key = marker_identity(question_key_value, anchor['document'], anchor['digest'])
            states.append((key, question_key_value, str(question_text)[:256], anchor['document'],
                           anchor['revision'], anchor['start'], anchor['end'], anchor['digest'],
                           anchor['quote'], reason, event, run, snapshot.epoch, at))
        written = self.receipts.insert_clause_marks(states)
        return {'event': event, 'duplicate': written == 0, 'clause_marks': written,
                'marker_keys': [state[0] for state in states]}

    @staticmethod
    def _resolve_mark_reference(ref, snapshot):
        indexed = []
        for document, row in snapshot.rows.items():
            for digest, (start, end, text) in section_digests(row).items():
                indexed.append((document, row['revision'], start, end, text, digest))
        for document, revision, start, end, text, digest in indexed:
            if ref.digest and digest == ref.digest and (ref.document is None or document == ref.document):
                return {'document': document, 'revision': revision, 'start': start, 'end': end,
                        'quote': text, 'digest': digest}
        if ref.document is not None and ref.start is not None and ref.end is not None:
            row = snapshot.rows.get(ref.document)
            if row is not None and 0 <= ref.start < ref.end <= len(row.get('body', '')):
                text = row['body'][ref.start:ref.end]
                return {'document': ref.document, 'revision': row['revision'],
                        'start': ref.start, 'end': ref.end, 'quote': text,
                        'digest': fragment_digest(text)}
        if ref.quote:
            for document, revision, start, end, text, digest in indexed:
                if text == ref.quote and (ref.document is None or document == ref.document):
                    return {'document': document, 'revision': revision, 'start': start, 'end': end,
                            'quote': text, 'digest': digest}
        raise ContractError('CLAUSE_NOT_IN_CURRENT_CONTENT')

    def _decide(self, snapshot, request, key):
        visible, denied = available(snapshot, request)
        eligible_snapshot = replace(snapshot, rows=visible)
        recalled, channels = inspect_query(eligible_snapshot, request)
        window = epoch_horizon(snapshot, request.at)
        observations = self.receipts.observations(snapshot.epoch, window['first_observation'], window['before'])
        cohort, scored, provenance = distribution(snapshot, request, recalled, observations)
        checked, declined = assess(snapshot, request, scored, cohort)
        for reason, count in declined.items():
            denied[reason] = denied.get(reason, 0)+count
        result = choose_with_metrics(snapshot, request, cohort, checked)
        result.update(filtered=denied, signals=asdict(provenance), recalled=len(recalled), search=channels, route=cohort.lane,
                      route_reason=cohort.reason, experiment=cohort.experiment, bucket=cohort.bucket,
                      digest=snapshot.digest, at=request.at, question_scope=question_scope(request))
        result['observation_window'] = window
        return self.receipts.save(key, cohort.lane, result)

    def status(self):
        latest = self.catalog.read()
        return {'status': 'ok', 'epoch': latest.epoch, 'version': latest.version, 'digest': latest.digest}

    def activity(self, after=0):
        anchor = self.catalog.read()
        return {'head': self.status(), 'history': self.catalog.history(after),
                'observations': self.receipts.summary(anchor.epoch), 'generation': self.catalog.release_info(anchor.version),
                'clause_marks': self.receipts.count_marks(),
                'recent': self.receipts.timeline(anchor.epoch, 0, 20)}

    def funnel(self, request):
        latest = self.catalog.read()
        timestamp = integer(request.get('at'),'report cutoff')
        active = integer(request.get('epoch',latest.epoch),'activation')
        return {'epoch':active,'at':timestamp,'windows':rolling_funnel(self.receipts,active,timestamp)}

    def citation(self, payload):
        from .model import identifier
        query = mapping(payload, 'citation request')
        request = Request.parse({**query, 'query': ''})
        latest = self.catalog.read()
        expected = integer(query.get('version'), 'version', 1)
        if latest.version != expected:
            raise Conflict('CITATION_GENERATION_EXPIRED')
        key = identifier(query.get('document'), 'document')
        row = eligible_revision(latest, request, key, integer(query.get('revision'), 'revision', 1))
        if row is None:
            raise Missing('NO_CURRENT_CITATION')
        checked, _ = assess(latest,request,[Candidate(key,row,1)],None)
        if not checked:
            raise Missing('NO_CURRENT_CITATION')
        begin = integer(query.get('start'), 'start', 0, len(row['body']))
        end = integer(query.get('end'), 'end', begin+1, len(row['body']))
        if self.catalog.read().epoch != latest.epoch:
            raise Conflict('CATALOG_MOVED_DURING_REQUEST')
        return {'document': key, 'revision': row['revision'], 'version': latest.version,
                'quote': row['body'][begin:end]}
