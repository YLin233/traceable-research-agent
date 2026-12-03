from gpt_researcher.context.lexical import LexicalContextCompressor, bm25_scores, tokenize


def test_chinese_query_matches_phrase_inside_sentence():
    scores = bm25_scores('量子网络研究', ['欢迎访问研究院网站。', '该团队研究量子网络中的纠缠分发。', '今年发布了汽车产业报告。'])
    assert scores[1] > scores[0] > scores[2]


def test_mixed_language_separates_han_and_latin():
    tokens = tokenize('使用SQLite缓存并降低costs')
    assert 'sqlite' in tokens and 'cost' in tokens and '缓存' in tokens


def test_no_bigrams_across_punctuation():
    assert '子网' not in tokenize('量子，网络')


def test_english_behavior_unchanged():
    assert tokenize('The costs of the batteries') == ['cost', 'battery']


def test_chinese_relevant_source_beats_first_irrelevant_page():
    pages = [
        {'url':'https://example.org/noise','raw_content':'汽车工厂生产设备维护指南。'},
        {'url':'https://example.org/evidence','raw_content':'团队利用量子网络实现远距离纠缠分发。'},
    ]
    selected = LexicalContextCompressor(pages).select('量子网络研究', max_results=1)
    assert selected[0].metadata['source'] == 'https://example.org/evidence'
