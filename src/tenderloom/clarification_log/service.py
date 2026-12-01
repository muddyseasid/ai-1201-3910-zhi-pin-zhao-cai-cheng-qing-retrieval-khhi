from collections import Counter
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3

from ..model import Conflict, ContractError, Missing, encoded
from ..clause_feedback.contracts import (ClauseMark, FEEDBACK_BLOCKED, anchor_reference,
                                          marker_identity, parse_clause_references,
                                          question_key_from_text)
from .contracts import Exposure


SETUP = '''
CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY, release_clock INTEGER NOT NULL, nonce TEXT NOT NULL,
    observed_at INTEGER NOT NULL, lane TEXT NOT NULL, integrity TEXT NOT NULL, content TEXT NOT NULL,
    UNIQUE(release_clock, nonce)
);
CREATE TABLE IF NOT EXISTS followup (
    receipt INTEGER PRIMARY KEY REFERENCES receipts(id), name TEXT UNIQUE NOT NULL,
    observed INTEGER NOT NULL, failure INTEGER NOT NULL CHECK(failure BETWEEN 0 AND 1)
);
CREATE INDEX IF NOT EXISTS followup_times ON followup(observed);
CREATE TABLE IF NOT EXISTS clause_marks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marker_key TEXT NOT NULL UNIQUE,
    question_key TEXT NOT NULL,
    question TEXT NOT NULL DEFAULT '',
    document TEXT NOT NULL,
    revision INTEGER NOT NULL,
    start INTEGER NOT NULL,
    end INTEGER NOT NULL,
    digest TEXT NOT NULL,
    quote TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT 'FEEDBACK_BLOCKED',
    event TEXT NOT NULL,
    run TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    observed_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS clause_marks_question ON clause_marks(question_key);
CREATE INDEX IF NOT EXISTS clause_marks_document ON clause_marks(document);
'''


class ReceiptStore:
    def __init__(self, source):
        self.file = Path(source)
        self.file.parent.mkdir(exist_ok=True,parents=True)
        with self.cursor() as database:
            database.execute('PRAGMA journal_mode=WAL')
            database.executescript(SETUP)

    @contextmanager
    def cursor(self, update=False):
        db = sqlite3.connect(self.file, timeout=6)
        try:
            db.execute('PRAGMA foreign_keys=ON')
            with db:
                if update:
                    db.execute('BEGIN IMMEDIATE')
                yield db
        finally:
            db.close()


def prior(database, release, nonce):
    sql = 'SELECT id,observed_at,lane,integrity,content FROM receipts WHERE release_clock=? AND nonce=?'
    return database.execute(sql,(release,nonce)).fetchone()


def read_previous(old, candidate):
    if old is None:
        return None
    if old[3] != candidate.request_hash:
        raise Conflict('REUSED_REQUEST_ID')
    return json.loads(old[4])


class Receipts:
    def __init__(self, path):
        self.storage = ReceiptStore(path)

    def replay(self, expected):
        with self.storage.cursor() as database:
            existing = prior(database,expected.epoch,expected.request_id)
        return read_previous(existing,expected)

    def save(self, token, route, result):
        sealed = dict(result, run=token.request_id, epoch=token.epoch, version=token.version)
        with self.storage.cursor(update=True) as database:
            sql = '''INSERT INTO receipts(release_clock,nonce,observed_at,lane,integrity,content)
                     VALUES (?,?,?,?,?,?) ON CONFLICT(release_clock, nonce) DO NOTHING'''
            state = (token.epoch,token.request_id,token.at,route,token.request_hash,encoded(sealed))
            written = database.execute(sql,state).rowcount
            if not written:
                return read_previous(prior(database,token.epoch,token.request_id), token)
        return sealed

    def record_outcome(self, payload):
        observation = Exposure.parse(payload)
        references = parse_clause_references(payload) if observation.failed else ()
        with self.storage.cursor(update=True) as database:
            data = prior(database, observation.epoch, observation.run)
            if data is None:
                raise Missing('EXPOSURE_NOT_FOUND')
            identity, produced, lane, _integrity, content = data
            if produced > observation.at:
                raise ContractError('OUTCOME_PRECEDES_REQUEST')
            required = (identity, observation.event, observation.at, int(observation.failed))
            inserted = database.execute('INSERT OR IGNORE INTO followup VALUES (?,?,?,?)',required).rowcount
            if not inserted:
                former = database.execute('SELECT * FROM followup WHERE receipt=?',(identity,)).fetchone()
                if required != former:
                    raise Conflict('OUTCOME_ALREADY_RECORDED')
                # 相同反馈的重试：标记随首次反馈原子落库，这里绝不新增拦截。
                return {'event':observation.event,'route':lane,'duplicate':True,'clause_marks':0}
            marks_written = self._attach_clause_marks(database, payload, observation, content, references)
        return {'event':observation.event,'route':lane,'duplicate':False,'clause_marks':marks_written}

    @staticmethod
    def _attach_clause_marks(database, payload, observation, content, references):
        if not references:
            return 0
        decision = json.loads(content)
        scope = decision.get('question_scope') or {}
        question_text = payload.get('query') or payload.get('question') or scope.get('query') or ''
        follow_up = payload.get('follow_up') or scope.get('follow_up') or ''
        question_key_value = (payload.get('question_key') or scope.get('key')
                              or question_key_from_text(question_text, follow_up))
        written = 0
        for ref in references:
            citation = anchor_reference(ref, decision.get('citations') or [])
            if citation is None:
                raise ContractError('CLAUSE_NOT_IN_DECISION')
            key = marker_identity(question_key_value, citation['document'], citation['digest'])
            state = database.execute(
                '''INSERT INTO clause_marks(marker_key,question_key,question,document,revision,start,end,
                                             digest,quote,reason,event,run,epoch,observed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(marker_key) DO NOTHING''',
                (key, question_key_value, str(question_text)[:256], citation['document'], citation['revision'],
                 citation['start'], citation['end'], citation['digest'], citation.get('quote',''),
                 FEEDBACK_BLOCKED, observation.event, observation.run, observation.epoch, observation.at))
            written += state.rowcount
        return written

    @staticmethod
    def _mark_from_row(row):
        return ClauseMark(id=row[0], marker_key=row[1], question_key=row[2], question=row[3],
                          document=row[4], revision=row[5], start=row[6], end=row[7],
                          digest=row[8], quote=row[9], reason=row[10], event=row[11],
                          run=row[12], epoch=row[13], observed_at=row[14])

    MARK_COLUMNS = ('id,marker_key,question_key,question,document,revision,start,end,digest,'
                    'quote,reason,event,run,epoch,observed_at')

    def marks_for_question(self, question_key_value):
        with self.storage.cursor() as database:
            rows = database.execute(
                f'SELECT {self.MARK_COLUMNS} FROM clause_marks WHERE question_key=? ORDER BY id',
                (question_key_value,)).fetchall()
        return [self._mark_from_row(row) for row in rows]

    def all_marks(self, question=None):
        with self.storage.cursor() as database:
            if question:
                key = question if len(question) == 64 and all(ch in '0123456789abcdef' for ch in question) else None
                if key:
                    rows = database.execute(
                        f'SELECT {self.MARK_COLUMNS} FROM clause_marks WHERE question_key=? ORDER BY id', (key,)).fetchall()
                else:
                    rows = database.execute(
                        f'SELECT {self.MARK_COLUMNS} FROM clause_marks WHERE question LIKE ? ORDER BY id',
                        (f'%{question}%',)).fetchall()
            else:
                rows = database.execute(f'SELECT {self.MARK_COLUMNS} FROM clause_marks ORDER BY id').fetchall()
        return [self._mark_from_row(row) for row in rows]

    def count_marks(self):
        with self.storage.cursor() as database:
            return database.execute('SELECT COUNT(*) FROM clause_marks').fetchone()[0]

    def insert_clause_marks(self, states):
        """在一个写事务中插入直接登记的标记；确定性 marker_key 冲突时跳过。"""
        sql = '''INSERT INTO clause_marks(marker_key,question_key,question,document,revision,start,end,
                                          digest,quote,reason,event,run,epoch,observed_at)
                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(marker_key) DO NOTHING'''
        with self.storage.cursor(update=True) as database:
            written = 0
            for state in states:
                written += database.execute(sql, state).rowcount
        return written

    def observations(self, release, begin, end):
        query = '''SELECT r.lane, COUNT(f.receipt), SUM(f.failure) FROM followup f JOIN receipts r ON r.id=f.receipt
                   WHERE r.release_clock=? AND f.observed>=? AND f.observed<? GROUP BY r.lane'''
        with self.storage.cursor() as database:
            found = database.execute(query,(release,begin,end)).fetchall()
        return {key:dict(total=size,failed=bad) for key,size,bad in found}

    def summary(self, release):
        with self.storage.cursor() as database:
            lanes = dict(database.execute('SELECT lane,count(*) FROM receipts WHERE release_clock=? GROUP BY lane',(release,)))
            clauses = '''SELECT j.key, sum(j.value) FROM receipts r, json_each(r.content,'$.filtered') j
                         WHERE release_clock=? GROUP BY j.key'''
            blocked = dict(database.execute(clauses,(release,)))
            return dict(requests=sum(lanes.values()),filtered=blocked,routes=lanes)

    def recall_decision(self, era, token):
        with self.storage.cursor() as database:
            info = prior(database,era,token)
            if info is None:
                raise Missing('RUN_NOT_FOUND')
            _, seen, label, _, payload = info
            return {'run':token,'epoch':era,'at':seen,'route':label,'response':json.loads(payload)}

    def timeline(self, era, after, size):
        with self.storage.cursor() as database:
            sql = 'SELECT nonce,observed_at,lane FROM receipts WHERE release_clock=? AND observed_at>=? ORDER BY observed_at,nonce LIMIT ?'
            return [dict(run=key,at=stamp,route=channel) for key,stamp,channel in database.execute(sql,(era,after,size))]
