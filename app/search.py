"""A3 字符 TF-IDF 搜索：后台构建只读快照，返回前重新核对当前文件与正文。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import threading
from types import MappingProxyType
from typing import TYPE_CHECKING
from uuid import uuid4

from app.chunks import normalize_text
from app.config import Settings
from app.db import StaleReference, current_named_file, get_registered_root, read_database, read_file_evidence, root_binding
from app.parse import PARSER_VERSION
from app.platform_ops import file_metadata, public_chunk
from app.schemas import SearchRequest


# 只供编辑器识别成员类型；运行时仍在实际构建时加载数值库，避免拖慢解析子进程。
if TYPE_CHECKING:
    from scipy.sparse import csr_matrix
    from sklearn.feature_extraction.text import TfidfVectorizer


@dataclass(frozen=True)
class SearchSnapshot:
    root_id: str
    generation: int
    blocks: tuple
    vectorizer: TfidfVectorizer | None
    matrix: csr_matrix | None


class SearchNotReady(Exception):
    pass


class SearchIndex:
    # 快照只由后台 worker 发布；查询仅取得引用，不修改词表或矩阵。
    def __init__(self, configuration: Settings):
        self.configuration = configuration
        self._snapshot: SearchSnapshot | None = None
        self._lock = threading.Lock()
        self._build_lock = threading.Lock()
        self._source_versions = None
        self._snapshots = {}
        self._versions = {}
        self._root_states = {}
        self.state = 'building'

    # 仅移除当前根的派生引用，其他根仍可用；已取得旧引用的查询由绑定版本复核拒绝。
    def discard(self, root_id):
        with self._lock:
            self._snapshots.pop(root_id, None)
            self._versions.pop(root_id, None)
            self._root_states.pop(root_id, None)
            if self._snapshot is not None and self._snapshot.root_id == root_id:
                self._snapshot = None
                self._source_versions = None
                self.state = 'building'

    # 每根独立公开索引状态，避免另一个根重建时把健康根也标成更新中。
    def state_for(self, root_id):
        with self._lock:
            return self._root_states.get(root_id, 'building')

    # 只比较本次只读轮询看到的正文版本集合与已发布快照，不构建索引或持锁查询。
    def matches_source(self, root_id, versions):
        with self._lock:
            return (self._root_states.get(root_id, self.state) == 'ready'
                    and root_id in self._snapshots and self._versions.get(root_id) == versions)

    # 后台先构建完整新快照，成功后短锁交换；异常保留旧快照并公开失败状态。
    def rebuild(self, root_id: str) -> None:
        with self._build_lock:
            get_registered_root(self.configuration, root_id)
            binding = root_binding(self.configuration.DATA_DIR, root_id)
            with read_database(self.configuration.DATA_DIR) as db:
                versions = tuple(tuple(row) for row in db.execute('''SELECT c.id,c.indexed_at,c.parser_version
                    FROM chunks c JOIN files f ON f.id=c.file_id WHERE f.root_id=? AND f.status='ready'
                    AND c.content_rev=f.content_rev AND c.parser_version=? ORDER BY c.file_id,c.seq''',
                    (root_id, PARSER_VERSION)))
            # 正文未变的完整校验和仅改名不重新拟合 TF-IDF；文件名/路径始终从当前数据库取。
            with self._lock:
                if self._root_states.get(root_id) == 'ready' and root_id in self._snapshots and versions == self._versions.get(root_id):
                    return
            with self._lock:
                self.state = 'building'
                self._root_states[root_id] = 'building'
                previous = self._snapshots.get(root_id)
                generation = previous.generation + 1 if previous else 1
            try:
                snapshot = self._build(root_id, generation)
            except Exception:
                with self._lock:
                    self.state = 'failed'
                    self._root_states[root_id] = 'failed'
                raise
            if root_binding(self.configuration.DATA_DIR, root_id) != binding:
                raise StaleReference('root_binding_changed')
            with self._lock:
                self._snapshot = snapshot
                self._source_versions = versions
                self.state = 'ready'
                self._snapshots[root_id] = snapshot
                self._versions[root_id] = versions
                self._root_states[root_id] = 'ready'

    # 从同一条 JOIN 查询读取当前 ready/解析规则匹配的块，仅在内存计算派生索引。
    # 空库或全文不足两个字符时不用拟合空词表；正文原文不存进快照。
    def _build(self, root_id: str, generation: int) -> SearchSnapshot:
        from sklearn.feature_extraction.text import TfidfVectorizer
        get_registered_root(self.configuration, root_id)
        with read_database(self.configuration.DATA_DIR) as db:
            rows = db.execute('''SELECT c.id,c.file_id,c.content_rev,c.normalized_text
                FROM chunks c JOIN files f ON f.id=c.file_id
                WHERE f.root_id=? AND f.status='ready' AND c.content_rev=f.content_rev
                AND c.parser_version=? ORDER BY c.file_id,c.seq''', (root_id, PARSER_VERSION)).fetchall()
        vectorizer = TfidfVectorizer(analyzer='char', ngram_range=(2, 4), max_features=50000)
        texts = [row['normalized_text'] for row in rows]
        # 使用同一 analyzer 判断空词表，避免把其他 ValueError 吞成正常空库。
        analyzer = vectorizer.build_analyzer()
        if any(analyzer(text) for text in texts):
            matrix = vectorizer.fit_transform(texts).tocsr()
            for array in (matrix.data, matrix.indices, matrix.indptr):
                array.flags.writeable = False
        else:
            vectorizer, matrix = None, None
        blocks = tuple(MappingProxyType({'id': row['id'], 'file_id': row['file_id'],
                                         'content_rev': row['content_rev']}) for row in rows)
        get_registered_root(self.configuration, root_id)
        return SearchSnapshot(root_id, generation, blocks, vectorizer, matrix)

    # 两端均为 L2 归一化 TF-IDF，稀疏点积即余弦；不展开 N×词表矩阵。
    # 只计算已通过文件筛选的行，沿用全库词表/权重；仍不截断块级 top30。
    def _rank(self, snapshot: SearchSnapshot, query: str, allowed_file_ids: set[str]) -> dict:
        import numpy as np
        ranked = {}
        vectorizer = snapshot.vectorizer
        matrix = snapshot.matrix
        if vectorizer is None or matrix is None:
            return ranked
        # 1. 保留原行号对应关系；全量通过时复用原矩阵，没有候选时跳过数值计算。
        row_indices = [index for index, block in enumerate(snapshot.blocks)
                       if block['file_id'] in allowed_file_ids]
        if not row_indices:
            return ranked
        scoring_matrix = matrix if len(row_indices) == matrix.shape[0] else matrix[row_indices]
        # 2. 只转换查询而不重新拟合；子矩阵的局部行号须映射回原快照的块身份。
        query_vector = vectorizer.transform([query])
        scores = (scoring_matrix @ query_vector.T).tocoo()
        for position in np.argsort(-scores.data, kind='stable'):
            score = float(scores.data[position])
            if score <= 0:
                continue
            block = snapshot.blocks[row_indices[int(scores.row[position])]]
            group = ranked.setdefault(block['file_id'], [])
            if len(group) < 2:
                group.append((block, score))
        return ranked

    # 在当前授权范围搜索，先筛选/排名，再复核来源和版本；仅返回原文，不写数据库。
    def search(self, request: SearchRequest) -> dict:
        get_registered_root(self.configuration, request.root_id)
        binding = root_binding(self.configuration.DATA_DIR, request.root_id)
        with self._lock:
            snapshot = self._snapshots.get(request.root_id, self._snapshot)
            state = self._root_states.get(request.root_id, 'building')
        if snapshot is None or snapshot.root_id != request.root_id:
            raise SearchNotReady('index_' + state)
        query = normalize_text(request.query).casefold()
        with read_database(self.configuration.DATA_DIR) as db:
            records = [dict(row) for row in db.execute('SELECT * FROM files WHERE root_id=?', (request.root_id,))]
            indexed_times = dict(db.execute('''SELECT c.file_id,MAX(c.indexed_at)
                FROM chunks c JOIN files f ON f.id=c.file_id WHERE f.root_id=?
                AND f.status='ready' AND c.content_rev=f.content_rev AND c.parser_version=?
                GROUP BY c.file_id''', (request.root_id, PARSER_VERSION)).fetchall())
        # 1. 先按类型和时间筛选；名称候选不依赖旧正文状态，最后以实际位置核验为准。
        after = request.filters.modified_after
        after_ns = None
        if after is not None:
            delta = after.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
            after_ns = (delta.days * 86400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1000
        filtered_records = []
        for record in records:
            path = Path(record['relpath'])
            if request.filters.extensions and path.suffix.lower() not in request.filters.extensions:
                continue
            if after_ns is not None and record['mtime_ns'] <= after_ns:
                continue
            filtered_records.append(record)
        # 2. 只有当前 ready 的文件参与正文打分；名称检索沿用类型/时间范围，top_k 最后执行。
        allowed_file_ids = {record['id'] for record in filtered_records if record['status'] == 'ready'}
        ranked = self._rank(snapshot, query, allowed_file_ids)
        hits = []
        bindings = {}
        skipped = 0
        for record in filtered_records:
            name = normalize_text(Path(record['relpath']).name).casefold()
            filename_match = query in name
            candidates = ranked.get(record['id'], [])
            if not filename_match and not candidates:
                continue
            try:
                # 3. 正文仍严格绑定版本；文件名命中可在丢弃失效正文后独立核对原位置。
                candidate_scores = {block['id']: score for block, score in candidates}
                chunks = []
                if candidate_scores:
                    try:
                        _, blocks = read_file_evidence(self.configuration, record['id'], expected=record,
                                                       chunk_ids=list(candidate_scores))
                    except StaleReference:
                        if not filename_match:
                            raise
                        record = current_named_file(self.configuration, record['id'], expected=record)
                        blocks = []
                    chunks = [public_chunk(block) for block in blocks]
                    chunks.sort(key=lambda block: (-candidate_scores[block['chunk_id']], block['chunk_id']))
                else:
                    record = current_named_file(self.configuration, record['id'], expected=record)
                if not filename_match and not chunks:
                    skipped += 1
                    continue
                kind = 'filename_exact' if query == name else 'filename_contains' if filename_match else 'content'
                score = max((candidate_scores[block['chunk_id']] for block in chunks), default=0.0)
            except (StaleReference, FileNotFoundError, OSError, ValueError):
                skipped += 1
                continue
            # 4. 同一身份只输出一张卡；同内容副本有不同身份，不按哈希合并。
            hits.append({**file_metadata(record), 'binding_rev': binding[-1], 'score': score, 'retrieval_mode': 'sparse',
                         'degraded': False, 'match_kind': kind, 'chunks': chunks,
                         'indexed_at': max((c['indexed_at'] for c in chunks),
                                           default=indexed_times.get(record['id']))})
            bindings[record['id']] = record
        # 整批返回前再核对数据库绑定，防止处理后续候选时较早的候选已被后台置 stale。
        # 正常路径不再次打开源文件；名称回退仅在记录确实改变时执行独立位置核验。
        with read_database(self.configuration.DATA_DIR) as db:
            latest = {row['id']: dict(row) for row in db.execute('SELECT * FROM files WHERE root_id=?', (request.root_id,))}
        valid = []
        for hit in hits:
            bound = bindings[hit['file_id']]
            if latest.get(hit['file_id']) == bound:
                valid.append(hit)
                continue
            if hit['match_kind'] != 'content':
                try:
                    current = current_named_file(self.configuration, hit['file_id'], expected=bound)
                    valid.append({**hit, **file_metadata(current), 'chunks': [], 'score': 0.0, 'indexed_at': None})
                except (OSError, ValueError, StaleReference):
                    skipped += 1
            else:
                skipped += 1
        hits = valid
        order = {'filename_exact': 0, 'filename_contains': 1, 'content': 2}
        hits.sort(key=lambda hit: (order[hit['match_kind']], -hit['score'], hit['file_id']))
        get_registered_root(self.configuration, request.root_id)
        if root_binding(self.configuration.DATA_DIR, request.root_id) != binding:
            raise StaleReference('root_binding_changed')
        total = len(hits)
        reason = None
        if not total:
            reason = ('stale_results' if skipped else 'empty_library' if not records
                      else 'query_too_short_for_content' if len(query) < 2 else 'no_matches')
        return {'query_id': str(uuid4()), 'index_generation': snapshot.generation, 'binding_rev': binding[-1],
                'index_state': state, 'total': total, 'hits': hits[:request.top_k],
                'reason': reason, 'skipped_stale': skipped}
