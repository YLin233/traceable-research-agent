"""V2 behavior and pipeline tests using synthetic, explicitly labelled fixtures."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from unittest.mock import Mock

from gpt_researcher.sources.decision import SourcePolicyV2, SourcePolicyError
from gpt_researcher.sources.fingerprints import FingerprintIndex, tokens
from gpt_researcher.sources.provenance import github_identity
from gpt_researcher.utils.source_policy import filter_sources
from gpt_researcher.skills.researcher import ResearchConductor
from gpt_researcher.skills.context_manager import ContextManager
from gpt_researcher.skills.writer import ReportGenerator
from gpt_researcher.skills.browser import BrowserManager

TEXT = ' '.join('distinctword'+str(i) for i in range(800))
BAD = 'https://github.com/example/answers/blob/main/reports/19.md'
GOOD = 'https://example.org/normal'
MIRROR = 'https://example.org/mirror'

def make_bundle(root):
    evidence='These files are generated benchmark outputs.'
    (root/'evidence.txt').write_text(evidence,encoding='utf-8')
    (root/'reference.txt').write_text(TEXT,encoding='utf-8')
    def entry(name):
        return {'path':name,'sha256':hashlib.sha256((root/name).read_bytes()).hexdigest()}
    data={'schema_version':1,'tokenizer_version':'nfkc-word-han-v1','policy_version':'test-v2',
          'benchmark_id':'deepresearch_bench_i',
          'parameters':{'k':5,'window':160,'min_shared':50,'threshold':0.65},
          'channels':[{'channel_id':'test','status':'verified','benchmark_id':'deepresearch_bench_i',
                       'repository':'example/answers','directory':'reports',
                       'refs':['main','refs/heads/main','feature/slash'],
                       'evidence':{**entry('evidence.txt'),'excerpt':evidence}}],
          'references':[{'id':'ref','benchmark_id':'deepresearch_bench_i',**entry('reference.txt')}]}
    path=root/'bundle.json'; path.write_text(json.dumps(data),encoding='utf-8')
    return path

def owner(path,mode='enforce',engine='v2-c'):
    return SimpleNamespace(
        cfg=SimpleNamespace(source_policy=mode,source_policy_engine=engine,
            source_policy_profile='benchmark_independence',source_policy_benchmark='deepresearch_bench_i',
            source_policy_bundle=str(path),source_blocked_url_prefixes=[],context_filter='none',
            max_search_results_per_query=5,max_scraper_workers=1,scraper_rate_limit_delay=0,agent_role=None),
        verbose=False,websocket=None,visited_urls=set(),retrievers=[],vector_store=None,
        add_research_sources=lambda _:None,add_research_images=lambda _:None,get_research_images=lambda:[],
        prompt_family=None,add_costs=lambda _:None,role='researcher',query='query',
        report_type='research_report',report_source='web',tone=None,headers={},kwargs={})

class RulesTests(unittest.TestCase):
    def setUp(self):
        self.temp=TemporaryDirectory(); self.root=Path(self.temp.name); self.path=make_bundle(self.root)
        self.policy=SourcePolicyV2(self.path)
    def tearDown(self): self.temp.cleanup()
    def test_channel_new_tasks_raw_refs_and_commit(self):
        variants=[BAD,BAD.replace('/19.md','/%32%30.md'),BAD.replace('/blob/','/raw/'),
            BAD.replace('github.com','raw.githubusercontent.com').replace('/blob/','/'),
            BAD.replace('main','a'*40),BAD.replace('main','refs/heads/main'),BAD.replace('main','feature/slash')]
        for url in variants:
            self.assertEqual(self.policy.evaluate({'url':url})['decision'],'block',url)
    def test_normal_same_repo_and_host_boundaries(self):
        for url in [BAD.replace('reports/19.md','README.md'),BAD.replace('reports','reports-other'),
                    BAD.replace('github.com','github.com.evil.test'),BAD.replace('example/answers','other/answers')]:
            self.assertEqual(self.policy.evaluate({'url':url})['decision'],'allow')
    def test_redirect_identity_checked(self):
        self.assertEqual(self.policy.evaluate({'url':GOOD,'final_url':BAD})['decision'],'block')
    def test_unknown_slash_ref_is_not_guessed(self):
        self.assertIsNone(github_identity(BAD.replace('main','unknown/slash'),['main']))
    def test_local_copy_inside_long_unrelated_body(self):
        text=('unrelated narrative about oranges. '*1500)+' '.join(TEXT.split()[250:450])+(' weather today '*1500)
        self.assertEqual(self.policy.evaluate({'url':MIRROR,'raw_content':text})['decision'],'quarantine')
    def test_partial_edit_is_detected_without_exact_sentences(self):
        words=TEXT.split(); words[::10]=['changed']*len(words[::10])
        p=FingerprintIndex({'ref':TEXT},threshold=0.45)
        self.assertIsNotNone(p.compare(' '.join(words)))
    def test_short_quote_and_repetition_are_not_sufficient(self):
        for text in [' '.join(TEXT.split()[:20]),(' '.join(TEXT.split()[:10])+' ')*1000]:
            self.assertIsNone(self.policy.index.compare(text))
    def test_heading_or_quote_marker_cannot_hide_full_answer(self):
        for text in ['## References\n'+TEXT,'> '+TEXT]:
            self.assertEqual(self.policy.evaluate({'url':MIRROR,'raw_content':text})['decision'],'quarantine')
    def test_mixed_chinese_and_english_tokens(self):
        self.assertEqual(tokens('研究Python 文档'),['研','究','python','文','档'])
        text=''.join(chr(0x4e00+i) for i in range(500))
        self.assertIsNotNone(FingerprintIndex({'zh':text}).compare(text[100:300]))
    def test_empty_short_and_unrelated(self):
        for text in ['', 'a b', 'A useful independent scientific article. '*100]:
            self.assertIsNone(self.policy.index.compare(text))
    def test_checksum_failure_and_path_escape_rejected(self):
        (self.root/'reference.txt').write_text('tampered',encoding='utf-8')
        with self.assertRaises(SourcePolicyError): SourcePolicyV2(self.path)
        data=json.loads(self.path.read_text()); data['references'][0]['path']='../outside.txt'
        self.path.write_text(json.dumps(data))
        with self.assertRaises(SourcePolicyError): SourcePolicyV2(self.path)
    def test_benchmark_scope_and_unverified_channel_rejected(self):
        with self.assertRaises(SourcePolicyError): SourcePolicyV2(self.path,benchmark='another-benchmark')
        data=json.loads(self.path.read_text()); data['channels'][0]['status']='candidate'
        self.path.write_text(json.dumps(data))
        with self.assertRaises(SourcePolicyError): SourcePolicyV2(self.path)
    def test_b_only_does_not_claim_text_detection(self):
        self.assertEqual(SourcePolicyV2(self.path,engine='v2-b').evaluate({'url':MIRROR,'raw_content':TEXT})['decision'],'allow')
    def test_utf8_config_preserves_chinese_paths(self):
        from gpt_researcher.config.config import Config
        p=self.root/'config.json'
        p.write_text(json.dumps({'SOURCE_POLICY_BUNDLE':'D:/示例目录/索引.json'},ensure_ascii=False),encoding='utf-8')
        self.assertEqual(Config.load_config(str(p))['SOURCE_POLICY_BUNDLE'],'D:/示例目录/索引.json')
    def test_bs_records_actual_redirect_target(self):
        from gpt_researcher.scraper.beautiful_soup.beautiful_soup import BeautifulSoupScraper
        response=SimpleNamespace(status_code=200,headers={'Content-Type':'text/html; charset=utf-8'},
                                 encoding='utf-8',url=BAD,content=b'<html><body><p>Real article content.</p></body></html>')
        scraper=BeautifulSoupScraper(GOOD,Mock(get=Mock(return_value=response)))
        body,_,_=scraper.scrape()
        self.assertIn('Real article',body); self.assertEqual(scraper.final_url,BAD)

class FlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=TemporaryDirectory(); self.path=make_bundle(Path(self.temp.name))
        self.output=patch('gpt_researcher.actions.utils.stream_output',AsyncMock()); self.output.start()
    def tearDown(self): self.output.stop(); self.temp.cleanup()
    async def test_quarantine_is_private_and_audit_records_actual_action(self):
        for mode,size in [('enforce',0),('audit',1),('off',1)]:
            r=owner(self.path,mode)
            result=await filter_sources(r,[{'url':MIRROR,'raw_content':TEXT}],stage='test')
            self.assertEqual(len(result),size)
            if mode!='off':
                self.assertEqual(r.source_policy_events[0]['decision'],'quarantine')
                self.assertEqual(r.source_policy_events[0]['effective_action'],'exclude_from_context' if mode=='enforce' else 'keep')
                self.assertNotIn(TEXT,json.dumps(r.source_policy_events))
                self.assertTrue(r._source_policy_quarantine)
    async def test_content_update_at_same_url_is_rechecked(self):
        r=owner(self.path)
        self.assertTrue(await filter_sources(r,[{'url':MIRROR,'raw_content':'Independent text'}],stage='test'))
        self.assertFalse(await filter_sources(r,[{'url':MIRROR,'raw_content':TEXT}],stage='test'))
    async def test_broken_index_abstains_even_if_callers_catch_errors(self):
        r=owner(self.path.parent/'missing.json')
        r.context='Old clean context'
        self.assertEqual(await filter_sources(r,[{'url':GOOD}],stage='test'),[])
        with patch('gpt_researcher.skills.writer.generate_report',AsyncMock()) as generate:
            result=await ReportGenerator(r).write_report()
        generate.assert_not_awaited(); self.assertIn('来源检查失败',result)
    async def test_direct_context_protects_all_filter_modes(self):
        r=owner(self.path)
        context=await ContextManager(r).get_similar_content_by_query('query',[
            {'url':MIRROR,'raw_content':TEXT},{'url':GOOD,'raw_content':'CLEAN_EVIDENCE'}])
        self.assertIn('CLEAN_EVIDENCE',context); self.assertNotIn(MIRROR,context)
    async def test_prefetched_sources_cannot_register_or_enter_vector_store(self):
        for requires in [False,None]:
            r=owner(self.path); saved=[]; r.add_research_sources=saved.extend
            class Retriever:
                requires_scraping=requires
                def __init__(self,*a,**kw): pass
                def search(self,**kw): return [{'href':MIRROR,'raw_content':TEXT},{'href':GOOD,'raw_content':'clean '*100}]
            r.retrievers=[Retriever]; r.scraper_manager=SimpleNamespace(browse_urls=AsyncMock(return_value=[]))
            r.vector_store=SimpleNamespace(load=lambda pages:self.assertTrue(all(p['url']==GOOD for p in pages)))
            result=await ResearchConductor(r)._scrape_data_by_urls('query')
            self.assertEqual([x['url'] for x in result],[GOOD]); self.assertEqual(saved,[{'url':GOOD}])
    async def test_browser_redirect_and_mirror_not_registered(self):
        r=owner(self.path); saved=[]; r.add_research_sources=saved.extend
        browser=BrowserManager(r)
        try:
            with patch('gpt_researcher.skills.browser.scrape_urls',AsyncMock(return_value=([
                {'url':GOOD,'final_url':BAD,'raw_content':'clean looking'},
                {'url':MIRROR,'raw_content':TEXT}],[]))):
                self.assertEqual(await browser.browse_urls([GOOD,MIRROR]),[])
            self.assertEqual(saved,[])
        finally: browser.worker_pool.executor.shutdown(wait=False)

if __name__=='__main__': unittest.main()
