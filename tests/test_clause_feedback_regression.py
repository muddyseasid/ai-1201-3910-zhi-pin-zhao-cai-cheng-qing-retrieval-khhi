"""条款级误答反馈：反馈落实到片段后的拦截、跨改版继承与幂等回归。"""

from concurrent.futures import ThreadPoolExecutor
import copy
import json
import threading
from urllib.error import HTTPError
from urllib.request import Request as Call, urlopen

from tenderloom.http_api import Server
from tenderloom.model import ContractError
from tests.fixture import Base, QUERY, REGISTRY, SAMPLE


BAD_TEXT = '对色样必须在指定光源下与封存色卡逐片比对。'
CHANGED_TEXT = '对色样应在标准光源下与封存色卡逐片比对。'


def clause_ref(citation):
    return {name: citation[name] for name in ('document', 'revision', 'start', 'end', 'digest', 'quote')}


def feedback_payload(citation, *, run='day-shift', epoch=1, at=12100, event='clause-misanswer', **extra):
    payload = {'event': event, 'run': run, 'epoch': epoch, 'at': at, 'failed': True,
               'clause': citation}
    payload.update(extra)
    return payload


def citation_keys(decision):
    return {(c['document'], c['revision'], c['start'], c['end']) for c in decision.get('citations', [])}


class TestClauseFeedback(Base):
    def setUp(self):
        super().setUp()
        self.publish()
        self.decision = self.desk.find(QUERY)
        self.bad = next(c for c in self.decision['citations']
                        if c['document'] == 'first' and c['start'] == 12)
        self.title = next(c for c in self.decision['citations']
                          if c['document'] == 'first' and c['start'] == 0)

    def test_identified_fragment_leaves_memo_but_siblings_remain(self):
        recorded = self.desk.receipts.record_outcome(feedback_payload(self.bad))
        self.assertFalse(recorded['duplicate'])
        self.assertEqual(recorded['clause_marks'], 1)

        again = self.desk.find(QUERY | {'request_id': 'reask-core'})
        keys = citation_keys(again)
        # 被指认的片段不再进入便笺。
        self.assertNotIn(('first', self.bad['revision'], self.bad['start'], self.bad['end']), keys)
        self.assertNotIn(self.bad['quote'], again['answer'])
        # 同篇其他正确片段照常。
        self.assertIn(('first', 1, 0, 12), keys)
        self.assertIn(self.title['quote'], again['answer'])
        # 别的文档/主题照常可用。
        self.assertIn(('backup', 1, 0, 11), keys)
        self.assertEqual({item['key'] for item in again['items']}, {'first', 'backup'})
        self.assertEqual(again['status'], 'ready')

        blocked = again['blocked_clauses']
        self.assertEqual(len(blocked), 1)
        report = blocked[0]
        self.assertEqual(report['document'], 'first')
        self.assertEqual(report['revision'], 1)
        self.assertEqual((report['start'], report['end']), (12, 33))
        self.assertEqual(report['digest'], self.bad['digest'])
        self.assertEqual(report['reason'], 'FEEDBACK_BLOCKED')
        self.assertEqual(report['code'], 'FEEDBACK_BLOCKED')
        self.assertFalse(report['carried_across_revision'])
        self.assertEqual(again['blocked_count'], 1)
        self.assertEqual(again['blocked_reasons'], {'FEEDBACK_BLOCKED': 1})
        self.assertEqual(self.desk.blocks()['count'], 1)

    def test_retrying_feedback_and_request_adds_no_blocks(self):
        payload = feedback_payload(self.bad)
        self.assertEqual(self.desk.receipts.record_outcome(payload)['clause_marks'], 1)
        for _ in range(2):
            retry = self.desk.receipts.record_outcome(payload)
            self.assertTrue(retry['duplicate'])
            self.assertEqual(retry['clause_marks'], 0)
        self.assertEqual(self.desk.receipts.count_marks(), 1)

        first_reask = self.desk.find(QUERY | {'request_id': 'reask-idem'})
        second_reask = self.desk.find(QUERY | {'request_id': 'reask-idem'})
        self.assertEqual(first_reask, second_reask)
        self.assertEqual(self.desk.receipts.count_marks(), 1)
        self.assertEqual(len(first_reask['blocked_clauses']), 1)

        # 同一原始请求（同 request_id）重试时，回执重放也会应用当前标记且不新增。
        same_request = self.desk.find(QUERY)
        self.assertEqual(len(same_request['blocked_clauses']), 1)
        self.assertEqual(self.desk.receipts.count_marks(), 1)

    def test_concurrent_identical_feedback_writes_single_mark(self):
        payload = feedback_payload(self.bad)
        with ThreadPoolExecutor(2) as workers:
            outcomes = list(workers.map(lambda _: self.desk.receipts.record_outcome(payload), (0, 1)))
        self.assertEqual(sum(not item['duplicate'] for item in outcomes), 1)
        self.assertEqual(self.desk.receipts.count_marks(), 1)

    def test_unknown_clause_is_rejected_atomically(self):
        ghost = {'document': 'first', 'revision': 1, 'start': 900, 'end': 950, 'digest': 'f' * 64}
        with self.assertRaisesRegex(ContractError, 'CLAUSE_NOT_IN_DECISION'):
            self.desk.receipts.record_outcome(feedback_payload(ghost, event='ghost-feedback'))
        self.assertEqual(self.desk.receipts.count_marks(), 0)
        # 失败的反馈连同 followup 一起回滚，同一事件稍后可正常记录。
        recovered = self.desk.receipts.record_outcome(
            feedback_payload(self.bad, event='ghost-feedback'))
        self.assertFalse(recovered['duplicate'])
        self.assertEqual(self.desk.receipts.count_marks(), 1)

    def test_malformed_clause_reference_rejected(self):
        with self.assertRaisesRegex(ContractError, 'CLAUSE_IDENTITY_REQUIRED'):
            self.desk.receipts.record_outcome(
                {'event': 'bad-ref', 'run': 'day-shift', 'epoch': 1, 'at': 12100,
                 'failed': True, 'clause': {'unrelated': True}})

    def test_block_is_scoped_to_same_question(self):
        self.desk.receipts.record_outcome(feedback_payload(self.bad))
        # 换一种问法（别名目标词）属于另一个问题作用域，同文条款不受此标记影响。
        other = self.desk.find({'query': '布面色差', 'actor': 'desk', 'at': 12000,
                                'limit': 4, 'request_id': 'other-question'})
        self.assertIn(('first', 1, 12, 33), citation_keys(other))
        self.assertEqual(other.get('blocked_clauses', []), [])
        # 别的主题照常检索。
        topic = self.desk.find({'query': '外箱标签邮寄要求', 'actor': 'desk', 'at': 12000,
                                'limit': 4, 'request_id': 'topic-delivery'})
        self.assertIn('unrelated', [c['document'] for c in topic['citations']])
        self.assertEqual(topic.get('blocked_clauses', []), [])

    def test_multiple_clauses_in_one_feedback_all_marked(self):
        payload = {'event': 'multi-marks', 'run': 'day-shift', 'epoch': 1, 'at': 12100,
                   'failed': True, 'clauses': [clause_ref(self.bad), clause_ref(self.title)]}
        recorded = self.desk.receipts.record_outcome(payload)
        self.assertEqual(recorded['clause_marks'], 2)
        again = self.desk.find(QUERY | {'request_id': 'multi'})
        blocked_spans = {(b['document'], b['start']) for b in again['blocked_clauses']}
        self.assertEqual(blocked_spans, {('first', 12), ('first', 0)})
        self.assertEqual([item['key'] for item in again['items']], ['backup'])
        self.assertNotIn('first', [c['document'] for c in again['citations']])
        self.assertEqual(self.desk.receipts.count_marks(), 2)

    def test_coordinates_only_reference_and_alias_keys_work(self):
        minimal = {'fragment': {'document': 'first', 'start': 12, 'end': 33}}
        payload = {'event': 'coord-ref', 'run': 'day-shift', 'epoch': 1, 'at': 12100,
                   'failed': True, **minimal}
        recorded = self.desk.receipts.record_outcome(payload)
        self.assertEqual(recorded['clause_marks'], 1)
        again = self.desk.find(QUERY | {'request_id': 'coord'})
        self.assertEqual([b['start'] for b in again['blocked_clauses']], [12])

    def test_success_outcome_creates_no_marks(self):
        recorded = self.desk.receipts.record_outcome(
            {'event': 'visit-ok', 'run': 'day-shift', 'epoch': 1, 'at': 12100, 'failed': False})
        self.assertFalse(recorded['duplicate'])
        self.assertEqual(self.desk.receipts.count_marks(), 0)
        again = self.desk.find(QUERY | {'request_id': 'no-mark'})
        self.assertNotIn('blocked_clauses', again)
        self.assertIn(('first', 1, 12, 33), citation_keys(again))

    def test_marks_persist_across_process_restart(self):
        self.desk.receipts.record_outcome(feedback_payload(self.bad))
        renewed = self.restart()
        self.assertEqual(renewed.receipts.count_marks(), 1)
        again = renewed.find(QUERY | {'request_id': 'after-restart'})
        self.assertEqual([(b['document'], b['start']) for b in again['blocked_clauses']], [('first', 12)])

    def publish_first_revision(self, rev, *, sentence=None, clearance_code=None, expected_epoch):
        policy = copy.deepcopy(REGISTRY['policy'])
        if clearance_code:
            policy['guard']['clearances'][clearance_code] = {
                'revision': rev, 'release_at': 11700, 'lead': 60}
        row = copy.deepcopy(SAMPLE)
        row['revision'] = rev
        if clearance_code:
            row['attributes']['clearance'] = clearance_code
        else:
            row['attributes'].pop('clearance', None)
        # 去掉补遗链门控，使改版行按公开基础条款参与检索，聚焦文字继承语义。
        row['attributes'].pop('amendment', None)
        if sentence is not None:
            row['body'] = row['body'].replace(BAD_TEXT, sentence)
        payload = {'expected_epoch': expected_epoch, 'operator': 'evening-desk',
                   'records': [row], 'policy': policy}
        return self.desk.catalog.promote(payload)

    def test_unchanged_text_carries_mark_to_new_revision_but_changed_text_does_not(self):
        self.desk.receipts.record_outcome(feedback_payload(self.bad))

        # 补遗改版：first 修订到 2，被指认的错误文字逐字未改。
        published = self.publish_first_revision(2, clearance_code='release-main-r2', expected_epoch=1)
        self.assertEqual((published['epoch'], published['version']), (2, 2))
        carry = self.desk.find(QUERY | {'request_id': 'carry-revision'})
        keys = citation_keys(carry)
        self.assertNotIn(('first', 2, 12, 33), keys)
        self.assertIn(('first', 2, 0, 12), keys)
        blocked = carry['blocked_clauses']
        self.assertEqual(len(blocked), 1)
        report = blocked[0]
        self.assertEqual((report['document'], report['revision']), ('first', 2))
        self.assertTrue(report['carried_across_revision'])
        self.assertEqual(report['flagged_revision'], 1)
        status = next(m for m in carry['feedback_markers'] if m['document'] == 'first')
        self.assertEqual(status['status'], 'BLOCKED')
        self.assertEqual(status['current_revision'], 2)
        self.assertEqual(status['matching_spans'], [{'start': 12, 'end': 33}])
        self.assertEqual(self.desk.receipts.count_marks(), 1)

        # 再次改版：错误文字已被改写，旧标记不得一概继承。
        self.publish_first_revision(3, sentence=CHANGED_TEXT, clearance_code='release-main-r3',
                                    expected_epoch=2)
        changed = self.desk.find(QUERY | {'request_id': 'changed-text'})
        first_citations = [c for c in changed['citations'] if c['document'] == 'first']
        self.assertIn(CHANGED_TEXT, [c['quote'] for c in first_citations])
        self.assertNotIn(self.bad['digest'], [c['digest'] for c in first_citations])
        self.assertEqual(changed['blocked_clauses'], [])
        status = next(m for m in changed['feedback_markers'] if m['document'] == 'first')
        self.assertEqual(status['status'], 'TEXT_CHANGED')
        self.assertEqual(status['matching_spans'], [])
        # 重查与重试都没有新增拦截。
        self.desk.find(QUERY | {'request_id': 'changed-text'})
        self.assertEqual(self.desk.receipts.count_marks(), 1)

    def test_direct_block_registration_by_coordinates_is_idempotent(self):
        payload = {'query': '对色容差', 'at': 12100, 'event': 'desk-flag',
                   'clause': {'document': 'first', 'start': 12, 'end': 33}}
        registered = self.desk.record_block(payload)
        self.assertEqual(registered['clause_marks'], 1)
        retry = self.desk.record_block(payload)
        self.assertTrue(retry['duplicate'])
        self.assertEqual(retry['clause_marks'], 0)
        self.assertEqual(self.desk.receipts.count_marks(), 1)
        again = self.desk.find(QUERY | {'request_id': 'direct-reask'})
        self.assertEqual([(b['document'], b['start']) for b in again['blocked_clauses']],
                         [('first', 12)])

    def test_direct_block_unknown_content_rejected(self):
        with self.assertRaisesRegex(ContractError, 'CLAUSE_NOT_IN_CURRENT_CONTENT'):
            self.desk.record_block({'query': '对色容差', 'at': 12100,
                                    'clause': {'document': 'first', 'start': 900, 'end': 950}})
        self.assertEqual(self.desk.receipts.count_marks(), 0)

    def test_removed_document_reports_marker_document_gone(self):
        self.desk.receipts.record_outcome(feedback_payload(self.bad))
        removed = {'expected_epoch': 1, 'remove': [{'key': 'first', 'revision': 2}]}
        self.desk.catalog.promote(removed)
        result = self.desk.find(QUERY | {'request_id': 'doc-removed'})
        status = next(m for m in result['feedback_markers'] if m['document'] == 'first')
        self.assertEqual(status['status'], 'DOCUMENT_REMOVED')
        self.assertEqual(result['blocked_clauses'], [])
        self.assertEqual(self.desk.receipts.count_marks(), 1)


class TestClauseFeedbackHttp(Base):
    def test_http_feedback_then_reask_and_blocks_view(self):
        with Server(('127.0.0.1', 0), self.home) as server:
            runner = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02})
            runner.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}'

                def call(path, payload=None, method=None):
                    data = json.dumps(payload).encode() if payload is not None else None
                    req = Call(base + path, data=data, headers={'Content-Type': 'application/json'},
                               method=method or ('POST' if payload is not None else 'GET'))
                    with urlopen(req, timeout=3) as response:
                        self.assertEqual(response.status, 200)
                        return json.load(response)

                call('/releases', REGISTRY)
                first = call('/answer-tender', QUERY)
                bad = next(c for c in first['citations'] if c['document'] == 'first' and c['start'] == 12)
                feedback = {'event': 'clause-misanswer', 'run': 'day-shift', 'epoch': 1, 'at': 12100,
                            'failed': True, 'clause': clause_ref(bad)}
                recorded = call('/outcomes', feedback)
                self.assertFalse(recorded['duplicate'])
                self.assertEqual(recorded['clause_marks'], 1)

                again = call('/answer-tender', QUERY | {'request_id': 'http-reask'})
                self.assertNotIn(('first', 1, 12, 33), citation_keys(again))
                self.assertEqual(again['blocked_clauses'][0]['reason'], 'FEEDBACK_BLOCKED')
                self.assertIn(('first', 1, 0, 12), citation_keys(again))

                blocks = call('/blocks')
                self.assertEqual(blocks['count'], 1)
                self.assertEqual(blocks['marks'][0]['document'], 'first')

                # 别名路由与相同反馈重试均幂等。
                alias_retry = call('/clause-feedback', feedback)
                self.assertTrue(alias_retry['duplicate'])
                self.assertEqual(call('/blocks')['count'], 1)

                # 直接登记接口按当前内容锚定坐标片段，同样落入同一标记库且幂等。
                direct = call('/blocks', {'query': '对色容差', 'at': 12200,
                                          'clause': {'document': 'backup', 'start': 0, 'end': 11}})
                self.assertEqual(direct['clause_marks'], 1)
                self.assertTrue(call('/blocks', {'query': '对色容差', 'at': 12200,
                                                  'clause': {'document': 'backup', 'start': 0, 'end': 11}})['duplicate'])
                self.assertEqual(call('/blocks')['count'], 2)

                with self.assertRaises(HTTPError) as error:
                    call('/outcomes', {'event': 'ghost', 'run': 'http-reask', 'epoch': 1, 'at': 12100,
                                       'failed': True,
                                       'clause': {'document': 'first', 'start': 900, 'end': 950}})
                self.assertEqual(error.exception.code, 422)
                error.exception.close()
            finally:
                server.shutdown()
                runner.join(timeout=3)
