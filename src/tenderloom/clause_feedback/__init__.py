"""条款级误答反馈：把窗口反馈落实为片段拦截标记。"""

from .contracts import (FEEDBACK_BLOCKED, ClauseMark, ClauseReference,
                         anchor_reference, marker_identity, parse_clause_references,
                         question_key, question_scope)
from .projection import project_feedback_blocks

__all__ = [
    'FEEDBACK_BLOCKED', 'ClauseMark', 'ClauseReference', 'anchor_reference',
    'marker_identity', 'parse_clause_references', 'question_key', 'question_scope',
    'project_feedback_blocks',
]
