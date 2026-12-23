from dataclasses import replace
import os
import threading

import pytest
from scipy.sparse import issparse

from app.config import Settings
from app.db import database_session, initialize_database, read_file_records
from app.scan import scan_root
from app.schemas import SearchRequest
from app.search import SearchIndex


pytestmark = pytest.mark.usefixtures('parse_temp_dir')


# 创建临时授权资料及空库，测试只处理自己生成的文本。
@pytest.fixture
def library(tmp_path):
    root = tmp_path / 'documents'
    root.mkdir()
    settings = Settings(DATA_DIR=tmp_path / 'data', ROOT_PATH=root)
    initialize_database(settings, root_id='demo')
    return settings, root


# 通过正式扫描生成正文并构建搜索快照，不手工伪造正常索引。
def build(settings):
    scan_root(settings, 'demo', verify_content=True)
    index = SearchIndex(settings)
    index.rebuild('demo')
    return index


# 执行同根查询，默认请求全部，便于检查有没有被块级或文件级固定上限截断。
def search(index, query, **kwargs):
    return index.search(SearchRequest(root_id='demo', query=query, top_k=None, **kwargs))


# 验证中文、英文、文件名排序、同内容不同身份、零命中及稀疏存储。
def test_languages_filename_order_and_sparse_storage(library):
    settings, root = library
    (root / '特征值.txt').write_text('其他主题', encoding='utf-8')
    (root / 'a.txt').write_text('特征值.txt 特征向量', encoding='utf-8')
    (root / 'copy.txt').write_text('特征值 特征向量', encoding='utf-8')
    (root / '特征值补充.txt').write_text('设备连接', encoding='utf-8')
    (root / 'english.md').write_text('Eigenvalues and eigenvectors', encoding='utf-8')
    index = build(settings)
    hits = search(index, '特征值.txt')['hits']
    assert hits[0]['display_name'] == '特征值.txt' and hits[0]['match_kind'] == 'filename_exact'
    assert hits[-1]['match_kind'] == 'content'
    hits = search(index, '特征值')['hits']
    assert {h['display_name'] for h in hits[:2]} == {'特征值.txt', '特征值补充.txt'}
    assert len({h['file_id'] for h in hits}) == 4
    assert all(h['match_kind'] == 'content' for h in hits[2:])
    assert index.search(SearchRequest(root_id='demo', query='特征值', top_k=1))['hits'][0]['match_kind'] == 'filename_contains'
    assert search(index, 'EIGENVALUES')['hits'][0]['display_name'] == 'english.md'
    assert search(index, '不存在的保修期限')['hits'] == []
    assert issparse(index._snapshot.matrix)


# 验证超过 30 个相关文件能全部返回，自定义数量无固定上限，默认仍为十份。
def test_all_results_limits_and_filters(library):
    settings, root = library
    for number in range(35):
        (root / f'file-{number:02}.txt').write_text('共同关键词', encoding='utf-8')
    (root / 'other.md').write_text('共同关键词', encoding='utf-8')
    index = build(settings)
    assert len(index.search(SearchRequest(root_id='demo', query='共同关键词'))['hits']) == 10
    all_results = search(index, '共同关键词')
    assert all_results['total'] == len(all_results['hits']) == 36
    assert index.search(SearchRequest(root_id='demo', query='共同关键词', top_k=10**30))['total'] == 36
    assert len(index.search(SearchRequest(root_id='demo', query='共同关键词', top_k=32))['hits']) == 32
    filtered = index.search(SearchRequest(root_id='demo', query='共同关键词', top_k=1,
                                         filters={'extensions': ['.md']}))
    assert filtered['hits'][0]['display_name'] == 'other.md'
    assert search(index, '共同关键词', filters={'modified_after': '2100-01-01T00:00:00Z'})['hits'] == []
    assert [h['file_id'] for h in all_results['hits']] == [h['file_id'] for h in search(index, '共同关键词')['hits']]


# 验证长文件多块只占一个文件位置，最多两个片段且原文、版本和定位完整。
def test_chunks_grouped_and_current(library):
    settings, root = library
    (root / 'long.txt').write_text('特征值推导 ' * 600, encoding='utf-8')
    index = build(settings)
    result = search(index, '特征值')
    assert len(result['hits']) == 1
    hit = result['hits'][0]
    assert len(hit['chunks']) == 2
    assert hit['indexed_at'] and hit['content_rev'] == 1
    assert all(c['text'] and c['locator']['kind'] == 'text' and c['content_rev'] == 1 for c in hit['chunks'])


# 验证未扫描的修改、删除及链接替换立即隐藏旧正文，查询不触发扫描或数据库更新。
@pytest.mark.parametrize('change', ['modify', 'delete', 'symlink'])
def test_source_changes_reject_old_snapshot_without_writes(library, change):
    settings, root = library
    source = root / 'receipt.txt'
    source.write_text('退货30天', encoding='utf-8')
    index = build(settings)
    before = read_file_records(settings.DATA_DIR, 'demo')
    if change == 'modify':
        source.write_text('退货14天且条款已更新', encoding='utf-8')
    else:
        source.unlink()
        if change == 'symlink':
            outside = root.parent / 'outside.txt'
            outside.write_text('退货30天 根外秘密', encoding='utf-8')
            source.symlink_to(outside)
    assert search(index, '退货30天')['hits'] == []
    assert read_file_records(settings.DATA_DIR, 'demo') == before


# 验证版本或状态在排名完成之后变化，旧快照仍不能越过返回前检查。
@pytest.mark.parametrize('update', ["status='unavailable'", "status='missing'", 'content_rev=content_rev+1'])
def test_change_during_query_is_rechecked(library, monkeypatch, update):
    settings, root = library
    (root / 'receipt.txt').write_text('退货30天', encoding='utf-8')
    index = build(settings)
    original = index._rank
    # 在计算候选后改变数据库，模拟扫描与查询交错，不依赖睡眠制造竞态。
    def changed(*args):
        result = original(*args)
        with database_session(settings.DATA_DIR) as db:
            db.execute('UPDATE files SET ' + update)
        return result
    monkeypatch.setattr(index, '_rank', changed)
    assert search(index, '退货30天')['hits'] == []


# 验证成功扫描后重建得到新正文，旧快照在重建前也不能泄露旧版本。
def test_rebuild_after_changed_content_and_parser_version(library):
    settings, root = library
    source = root / 'receipt.txt'
    source.write_text('退货30天', encoding='utf-8')
    index = build(settings)
    source.write_text('退货14天', encoding='utf-8')
    scan_root(settings, 'demo', verify_content=True)
    assert search(index, '30天')['hits'] == []
    index.rebuild('demo')
    assert search(index, '14天')['hits'][0]['content_rev'] == 2
    with database_session(settings.DATA_DIR) as db:
        db.execute("UPDATE chunks SET parser_version='obsolete'")
    assert search(index, '14天')['hits'] == []


# 验证重建尚未完成时旧快照保持完整，完成后才整体切换。
def test_snapshot_swapped_only_when_complete(library, monkeypatch):
    settings, root = library
    (root / 'receipt.txt').write_text('退货30天', encoding='utf-8')
    index = build(settings)
    old = index._snapshot
    (root / 'new.txt').write_text('新增索引主题', encoding='utf-8')
    scan_root(settings, 'demo', verify_content=True)
    entered, release = threading.Event(), threading.Event()
    original = index._build
    # 在新快照发布之前暂停，验证并行查询不会看到半份数据。
    def blocked(*args):
        value = original(*args)
        entered.set()
        assert release.wait(5)
        return value
    monkeypatch.setattr(index, '_build', blocked)
    worker = threading.Thread(target=index.rebuild, args=('demo',))
    worker.start()
    try:
        assert entered.wait(5)
        assert index._snapshot is old
        assert search(index, '30天')['hits']
    finally:
        release.set()
        worker.join(5)
    assert index._snapshot is not old and index._snapshot.generation == old.generation + 1


# 验证空库、单字正文及根授权变化有明确行为，不会构造空词表崩溃或扩大授权。
def test_empty_vocabulary_and_authorization(library):
    settings, root = library
    index = build(settings)
    assert search(index, '测试')['reason'] == 'empty_library'
    (root / '字.txt').write_text('字', encoding='utf-8')
    scan_root(settings, 'demo', verify_content=True)
    index.rebuild('demo')
    assert search(index, '字')['hits'][0]['match_kind'] == 'filename_contains'
    assert search(index, '别')['reason'] == 'query_too_short_for_content'
    other = root.parent / 'other'
    other.mkdir()
    index.configuration = replace(settings, ROOT_PATH=other)
    with pytest.raises(PermissionError):
        search(index, '字')


# 验证首次未建成索引不伪装为空库；重建失败保留完整旧快照并明确标记状态。
def test_build_failure_preserves_previous_snapshot(library, monkeypatch):
    from app.search import SearchNotReady
    settings, root = library
    (root / 'receipt.txt').write_text('退货30天', encoding='utf-8')
    index = SearchIndex(settings)
    with pytest.raises(SearchNotReady):
        search(index, '退货')
    scan_root(settings, 'demo', verify_content=True)
    index.rebuild('demo')
    previous = index._snapshot
    (root / 'new.txt').write_text('新增索引主题', encoding='utf-8')
    scan_root(settings, 'demo', verify_content=True)
    # 新增正文真正触发构建后模拟异常；原文件的旧快照仍必须通过当前来源检查。
    def failed(*args):
        raise RuntimeError('simulated build failure')
    monkeypatch.setattr(index, '_build', failed)
    with pytest.raises(RuntimeError):
        index.rebuild('demo')
    assert index._snapshot is previous
    response = search(index, '退货')
    assert response['index_state'] == 'failed' and response['hits']


# 验证修改时间按带时区的瞬间比较，恰好相等不满足“晚于”，不受浮点纳秒误差影响。
def test_modified_after_exact_boundary(library):
    settings, root = library
    path = root / 'receipt.txt'
    path.write_text('退货30天', encoding='utf-8')
    timestamp = 1_767_225_600_123456000
    os.utime(path, ns=(timestamp, timestamp))
    index = build(settings)
    exact = {'modified_after': '2026-01-01T00:00:00.123456Z'}
    before = {'modified_after': '2026-01-01T00:00:00.123455Z'}
    assert search(index, '退货', filters=exact)['hits'] == []
    assert search(index, '退货', filters=before)['hits']


# 记录实际参与点积的稀疏矩阵，证明过滤减少了计算行数而非只隐藏输出。
def observe_scoring_matrices(index, monkeypatch):
    matrix_type = type(index._snapshot.matrix)
    original = matrix_type.__matmul__
    seen = []
    # 只记录点积左侧矩阵，不改变 SciPy 的实际计算及返回值。
    def multiply(matrix, other):
        seen.append(matrix)
        return original(matrix, other)
    monkeypatch.setattr(matrix_type, '__matmul__', multiply)
    return seen


# 验证类型与时间条件在点积之前生效，原全库权重、得分和快照均不改变。
def test_filters_are_applied_before_sparse_scoring(library, monkeypatch):
    settings, root = library
    for name, modified in [('old.md', 1_577_836_800), ('chosen.md', 1_893_456_000),
                           ('excluded.txt', 1_893_456_000)]:
        path = root / name
        path.write_text('共同关键词 ' + name, encoding='utf-8')
        os.utime(path, ns=(modified * 10**9, modified * 10**9))
    index = build(settings)
    baseline = {hit['file_id']: hit for hit in search(index, '共同关键词')['hits']}
    snapshot = index._snapshot
    seen = observe_scoring_matrices(index, monkeypatch)
    # 查询只能转换向量，禁止为筛选后的文件重新拟合词表及 IDF。
    def forbid_refit(*args, **kwargs):
        pytest.fail('Query refitted TF-IDF instead of reusing the snapshot')
    monkeypatch.setattr(snapshot.vectorizer, 'fit_transform', forbid_refit)
    result = index.search(SearchRequest(root_id='demo', query='共同关键词', top_k=1,
                                       filters={'extensions': ['.md'],
                                                'modified_after': '2026-01-01T00:00:00Z'}))
    assert [matrix.shape[0] for matrix in seen] == [1]
    assert all(issparse(matrix) for matrix in seen)
    assert result['total'] == 1 and result['hits'][0]['display_name'] == 'chosen.md'
    hit = result['hits'][0]
    assert hit['score'] == baseline[hit['file_id']]['score']
    assert hit['chunks'] == baseline[hit['file_id']]['chunks']
    assert index._snapshot is snapshot and snapshot.matrix.shape[0] == 3
    assert snapshot.matrix.data.flags.writeable is False


# 验证没有符合条件的文件时，不转换查询、不执行点积，也不读取候选来源。
def test_no_eligible_files_skip_scoring_and_source_checks(library, monkeypatch):
    from app import search as search_module
    settings, root = library
    (root / 'notes.txt').write_text('共同关键词', encoding='utf-8')
    index = build(settings)
    # 任何数值计算或来源复核都说明无关文件没有被提前筛掉。
    def forbidden(*args, **kwargs):
        pytest.fail('An excluded file reached scoring or source validation')
    monkeypatch.setattr(index._snapshot.vectorizer, 'transform', forbidden)
    monkeypatch.setattr(search_module, 'current_named_file', forbidden)
    monkeypatch.setattr(search_module, 'read_file_evidence', forbidden)
    result = search(index, '共同关键词', filters={'extensions': ['.pdf']})
    assert result['total'] == 0 and result['hits'] == [] and result['reason'] == 'no_matches'


# 验证选取不连续矩阵行后仍映射到正确原块，且子集排名和全库对应文件得分一致。
def test_filtered_matrix_rows_keep_original_block_identity(library):
    settings, root = library
    for number in range(4):
        (root / f'file-{number}.txt').write_text(f'共同关键词 独立编号{number}', encoding='utf-8')
    index = build(settings)
    snapshot = index._snapshot
    all_ids = {block['file_id'] for block in snapshot.blocks}
    allowed = {snapshot.blocks[position]['file_id'] for position in (1, 3)}
    baseline = index._rank(snapshot, '共同关键词', all_ids)
    filtered = index._rank(snapshot, '共同关键词', allowed)
    assert set(filtered) == allowed
    assert filtered == {file_id: baseline[file_id] for file_id in allowed}
    assert all(block['file_id'] == file_id for file_id, group in filtered.items() for block, _ in group)


# 验证全量文件都允许时直接复用原矩阵，避免没有筛选收益时仍复制全部行。
def test_all_eligible_rows_reuse_original_matrix(library, monkeypatch):
    settings, root = library
    (root / 'notes.txt').write_text('共同关键词', encoding='utf-8')
    index = build(settings)
    seen = observe_scoring_matrices(index, monkeypatch)
    assert search(index, '共同关键词')['hits']
    assert len(seen) == 1 and seen[0] is index._snapshot.matrix
