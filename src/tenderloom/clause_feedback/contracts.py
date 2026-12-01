"""条款级误答反馈的领域契约。

反馈以“决定回执中的某条引文片段”为锚点落库为拦截标记：

- 标记按“同一问题”划界（规范化后的提问与承接词），不跨问题生效；
- 片段身份以 ``(业务键, 片段文本摘要)`` 为准，补遗换版后只要原文未改，
  新修订号下的同文片段仍会被拦截；文本一旦改动，旧标记不再继承；
- 标记写入使用确定性键去重，同一反馈重试不会新增拦截。
"""

from dataclasses import dataclass
import hashlib

from ..model import ContractError, fingerprint, identifier, integer, text
from ..tender_passages.contracts import normalized

FEEDBACK_BLOCKED = 'FEEDBACK_BLOCKED'

# 标记在当前代际内容上的解析状态。
MARKER_BLOCKED = 'BLOCKED'                # 本次重查中确实拦下了引文
MARKER_PRESENT_NOT_RETURNED = 'PRESENT_NOT_RETURNED'  # 原文仍在，但未进入本次便笺
MARKER_TEXT_CHANGED = 'TEXT_CHANGED'      # 改版后文字已变，旧标记不能继承
MARKER_DOCUMENT_REMOVED = 'DOCUMENT_REMOVED'  # 所属条款已被撤回/删除

# 反馈载荷里可能用来指名片段的字段（兼容不同调用方的写法）。
SINGLE_CLAUSE_KEYS = ('clause', 'fragment', 'target', 'citation', 'passage', 'marked_clause')
LIST_CLAUSE_KEYS = ('clauses', 'clause_refs', 'fragments', 'feedback_clauses', 'marks')
DOCUMENT_KEYS = ('document', 'key', 'doc', 'document_key')
REVISION_KEYS = ('revision', 'rev')
START_KEYS = ('start', 'begin', 'offset_start')
END_KEYS = ('end', 'finish', 'offset_end')
DIGEST_KEYS = ('digest', 'hash', 'quote_digest', 'sha256')
QUOTE_KEYS = ('quote', 'text', 'fragment_text', 'body_excerpt')


def question_key(request) -> str:
    """同一问题的稳定作用域键：只看提问文本与承接上下文，不含时钟/角色/幂等键。"""
    query = normalized(getattr(request, 'query', '') or '')
    follow_up = normalized(getattr(request, 'follow_up', '') or '')
    return fingerprint({'q': query, 'follow_up': follow_up})


def question_scope(request) -> dict:
    return {'key': question_key(request), 'query': getattr(request, 'query', '') or '',
            'follow_up': getattr(request, 'follow_up', '') or ''}


def question_key_from_text(query, follow_up='') -> str:
    return fingerprint({'q': normalized(query or ''), 'follow_up': normalized(follow_up or '')})


def fragment_digest(value: str) -> str:
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class ClauseReference:
    """反馈指认的片段坐标；任意一种身份组合都可以用于回指决定中的引文。"""

    document: str | None = None
    revision: int | None = None
    start: int | None = None
    end: int | None = None
    digest: str | None = None
    quote: str | None = None

    def identity(self):
        return (self.document, self.revision, self.start, self.end, self.digest)


@dataclass(frozen=True)
class ClauseMark:
    id: int | None
    marker_key: str
    question_key: str
    question: str
    document: str
    revision: int
    start: int
    end: int
    digest: str
    quote: str
    reason: str
    event: str
    run: str
    epoch: int
    observed_at: int

    def as_dict(self) -> dict:
        return {
            'id': self.id, 'marker_key': self.marker_key, 'question_key': self.question_key,
            'question': self.question, 'document': self.document, 'revision': self.revision,
            'start': self.start, 'end': self.end, 'digest': self.digest, 'quote': self.quote,
            'reason': self.reason, 'event': self.event, 'run': self.run, 'epoch': self.epoch,
            'observed_at': self.observed_at,
        }


def _first(mapping_body, keys):
    for key in keys:
        if key in mapping_body and mapping_body[key] is not None:
            return mapping_body[key]
    return None


def parse_clause_reference(value) -> ClauseReference:
    """把一个片段指认解析为 ``ClauseReference``，接受引文对象或最小坐标。"""
    if isinstance(value, str):
        digest = value.strip()
        if not digest:
            raise ContractError('clause: TEXT_REQUIRED')
        return ClauseReference(digest=text(digest, 'clause.digest', 128))
    row = value if isinstance(value, dict) else None
    if row is None:
        raise ContractError('clause: OBJECT_REQUIRED')

    document = _first(row, DOCUMENT_KEYS)
    if document is not None:
        document = identifier(document, 'clause.document')
    revision = _first(row, REVISION_KEYS)
    if revision is not None:
        revision = integer(revision, 'clause.revision', 1)
    start = _first(row, START_KEYS)
    if start is not None:
        start = integer(start, 'clause.start', 0)
    end = _first(row, END_KEYS)
    if end is not None:
        end = integer(end, 'clause.end', 0)
    digest = _first(row, DIGEST_KEYS)
    if digest is not None:
        digest = text(digest, 'clause.digest', 128)
    quote = _first(row, QUOTE_KEYS)
    if quote is not None:
        quote = text(quote, 'clause.quote', 8000, blank=True)

    if digest is None and quote is None and not (document is not None and start is not None and end is not None):
        raise ContractError('clause: CLAUSE_IDENTITY_REQUIRED')
    if start is not None and end is not None and start >= end:
        raise ContractError('clause: INVALID_SPAN')
    return ClauseReference(document=document, revision=revision, start=start, end=end,
                          digest=digest, quote=quote)


def parse_clause_references(payload) -> tuple[ClauseReference, ...]:
    """从反馈载荷中提取全部片段指认，兼容单条/列表与多种字段命名。"""
    if not isinstance(payload, dict):
        return ()
    raw_values = []
    for key in SINGLE_CLAUSE_KEYS:
        if key in payload and payload[key] is not None:
            value = payload[key]
            if isinstance(value, list):
                raw_values.extend(value)
            else:
                raw_values.append(value)
    for key in LIST_CLAUSE_KEYS:
        value = payload.get(key)
        if isinstance(value, list):
            raw_values.extend(value)
        elif isinstance(value, dict):
            raw_values.append(value)
    # 顶层平铺的片段坐标也算一次指认。
    if not raw_values and any(key in payload for key in DOCUMENT_KEYS + START_KEYS + DIGEST_KEYS + QUOTE_KEYS):
        raw_values.append(payload)
    refs = []
    seen = set()
    for value in raw_values:
        ref = parse_clause_reference(value)
        signature = ref.identity()
        if signature not in seen:
            seen.add(signature)
            refs.append(ref)
    return tuple(refs)


def anchor_reference(ref: ClauseReference, citations) -> dict | None:
    """把反馈指认回锚到已记录决定中的真实引文，返回规范引文对象。"""
    for citation in citations or ():
        if not isinstance(citation, dict):
            continue
        if ref.digest and citation.get('digest') == ref.digest:
            return citation
    for citation in citations or ():
        if not isinstance(citation, dict):
            continue
        if (ref.document is not None and citation.get('document') == ref.document
                and ref.start is not None and citation.get('start') == ref.start
                and ref.end is not None and citation.get('end') == ref.end
                and (ref.revision is None or citation.get('revision') == ref.revision)):
            return citation
    if ref.quote:
        for citation in citations or ():
            if isinstance(citation, dict) and citation.get('quote') == ref.quote:
                return citation
    # 最后按业务键 + 摘要（坐标可能因改版漂移，但同文摘要不变）。
    if ref.document is not None and ref.digest:
        for citation in citations or ():
            if (isinstance(citation, dict) and citation.get('document') == ref.document
                    and citation.get('digest') == ref.digest):
                return citation
    return None


def marker_identity(question_key_value: str, document: str, digest: str) -> str:
    return fingerprint({'q': question_key_value, 'doc': document, 'digest': digest})
