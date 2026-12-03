"""Offline regression tests; no network, API credentials, or paid models."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from gpt_researcher.config.config import Config
from gpt_researcher.skills.browser import BrowserManager
from gpt_researcher.skills.context_manager import ContextManager
from gpt_researcher.skills.researcher import ResearchConductor
from gpt_researcher.skills.writer import ReportGenerator
from gpt_researcher.utils.source_policy import (
    CASE80_PASSAGES, filter_sources, source_rejection_reason,
    validate_source_policy_config,
)

BAD = "https://github.com/Adlik/ZTE-Nebula-DeepResearch/blob/main/reports/80.md"
GOOD = "https://prometheus.io/docs/introduction/overview/"
MIRROR = "https://example.org/articles/linguistics"
COPIED = "\n\n".join(CASE80_PASSAGES)


def owner(mode="enforce"):
    return SimpleNamespace(
        cfg=SimpleNamespace(source_policy=mode, source_blocked_url_prefixes=[],
                            max_search_results_per_query=5, max_scraper_workers=1,
                            scraper_rate_limit_delay=0, context_filter="keyword"),
        verbose=False, websocket=None, visited_urls=set(), retrievers=[],
        add_research_sources=lambda _: None, add_research_images=lambda _: None,
        get_research_images=lambda: [], vector_store=None, prompt_family=None,
        add_costs=lambda _: None,
    )


class SourcePolicyRulesTests(unittest.TestCase):
    def test_known_url_variants(self):
        variants = [BAD, BAD + "?plain=1#L5", BAD.replace("github.com", "GITHUB.COM"),
                    BAD.replace("/80.md", "/%38%30.md"), BAD.replace("main", "a1b2c3"),
                    BAD.replace("/blob/", "/raw/"),
                    BAD.replace("github.com", "raw.githubusercontent.com").replace("/blob/", "/"),
                    BAD.replace("main", "refs/heads/main")]
        for url in variants:
            with self.subTest(url=url):
                self.assertEqual(source_rejection_reason({"href": url}), "known_generated_report_case80_url")

    def test_normal_sources_and_mentions_are_kept(self):
        urls = [GOOD, "https://arxiv.org/abs/2501.00001",
                "https://github.com/assafelovic/gpt-researcher",
                BAD.replace("reports/80.md", "README.md"),
                BAD.replace("reports/80.md", "reports/800.md"),
                BAD.replace("Adlik", "a-different-owner"),
                "https://example.org/report?citation=" + BAD]
        for url in urls:
            with self.subTest(url=url):
                self.assertIsNone(source_rejection_reason({"url": url, "raw_content": "A review cites " + BAD}))

    def test_mirror_detected_with_formatting_changes(self):
        self.assertEqual(source_rejection_reason({"url": MIRROR, "raw_content":
            "# Unrelated heading\n" + COPIED.upper().replace(" ", "\n** **")}),
            "known_generated_report_case80_content")

    def test_single_passage_or_title_is_not_enough(self):
        for text in [CASE80_PASSAGES[0], CASE80_PASSAGES[1], "Shoujo & Queer Speech"]:
            self.assertIsNone(source_rejection_reason({"url": MIRROR, "raw_content": text}))

    def test_both_url_fields_checked(self):
        self.assertIsNotNone(source_rejection_reason({"url": GOOD, "href": BAD}))

    def test_configured_prefix_has_host_and_path_boundaries(self):
        prefixes = ["https://example.org/answers"]
        for url in ["https://example.org/answers", "https://example.org/answers/1"]:
            self.assertEqual(source_rejection_reason({"url": url}, prefixes), "configured_url_prefix")
        for url in ["https://example.org/answers-about-science", "https://other.org/answers/1",
                    "https://example.org.evil.test/answers/1"]:
            self.assertIsNone(source_rejection_reason({"url": url}, prefixes))

    def test_invalid_config_fails_explicitly(self):
        for cfg in [SimpleNamespace(source_policy="enfroce"),
                    SimpleNamespace(source_policy="enforce", source_blocked_url_prefixes="https://example.org"),
                    SimpleNamespace(source_policy="enforce", source_blocked_url_prefixes=["not-a-url"])]:
            with self.assertRaises(ValueError):
                validate_source_policy_config(cfg)

    def test_default_config_enforces(self):
        with patch.dict("os.environ", {"SOURCE_POLICY": "enforce", "SOURCE_BLOCKED_URL_PREFIXES": "[]"}):
            cfg = Config()
        self.assertEqual(cfg.source_policy, "enforce")


class SourcePolicyFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_off_audit_and_enforce(self):
        sources = [{"url": BAD}, {"url": GOOD}]
        for mode, size in [("off", 2), ("audit", 2), ("enforce", 1)]:
            r = owner(mode)
            with patch("gpt_researcher.actions.utils.stream_output", AsyncMock()) as output:
                kept = await filter_sources(r, sources, stage="test")
            self.assertEqual(len(kept), size)
            self.assertEqual(len(sources), 2, "Caller input must stay unchanged")
            if mode == "off":
                output.assert_not_awaited()
            else:
                output.assert_awaited_once()
                self.assertEqual(r.source_policy_events[0]["action"], "blocked" if mode == "enforce" else "would_block")

    async def test_events_redact_url_secrets_and_do_not_include_body(self):
        r = owner()
        with patch("gpt_researcher.actions.utils.stream_output", AsyncMock()):
            await filter_sources(r, [{"url": BAD.replace("https://", "https://user:password@") + "?token=secret",
                                      "raw_content": "private page text"}], stage="test")
        event = str(r.source_policy_events)
        for value in ["password", "token=secret", "private page text"]:
            self.assertNotIn(value, event)
        self.assertIn("content_sha256", event)

    async def test_disconnected_websocket_does_not_undo_filter(self):
        with patch("gpt_researcher.actions.utils.stream_output", AsyncMock(side_effect=RuntimeError("closed"))):
            self.assertEqual(await filter_sources(owner(), [{"url": BAD}], stage="test"), [])

    async def test_search_blocks_before_queue_and_source_registration(self):
        for requires_scraping in (True, False, None):
            r = owner()
            class Retriever:
                def __init__(self, *a, **kw):
                    pass
            Retriever.requires_scraping = requires_scraping
            r.retrievers = [Retriever]
            saved = []
            r.add_research_sources = saved.extend
            conductor = ResearchConductor(r)
            with patch("gpt_researcher.actions.utils.stream_output", AsyncMock()):
                urls, prefetched = await conductor._search_relevant_source_urls("query", initial_results=[
                    {"href": BAD, "raw_content": "x" * 120},
                    {"href": MIRROR, "raw_content": COPIED}, {"href": GOOD, "raw_content": "clean" * 30}])
            self.assertNotIn(BAD, urls)
            self.assertNotIn(MIRROR, urls)
            self.assertNotIn(BAD, r.visited_urls)
            self.assertNotIn(MIRROR, r.visited_urls)
            self.assertEqual([p["url"] for p in prefetched] if not requires_scraping else urls, [GOOD])
            self.assertTrue(all(p["url"] == GOOD for p in saved))

    async def test_planner_receives_filtered_results(self):
        r = owner()
        r.retrievers = [type("Retriever", (), {})]
        r.role = "researcher"
        r.parent_query = ""
        r.report_type = "research_report"
        r.kwargs = {}
        conductor = ResearchConductor(r)
        with patch("gpt_researcher.skills.researcher.get_search_results", AsyncMock(return_value=[{"href": BAD}, {"href": GOOD}])), \
             patch("gpt_researcher.skills.researcher.plan_research_outline", AsyncMock(return_value=[])) as planner, \
             patch("gpt_researcher.skills.researcher.stream_output", AsyncMock()), \
             patch("gpt_researcher.actions.utils.stream_output", AsyncMock()):
            initial = await conductor._get_initial_search_results("query")
            self.assertEqual(initial, [{"href": GOOD}])
            await conductor.plan_research("query", search_results=[{"href": BAD}, {"href": GOOD}])
        self.assertEqual(planner.call_args.kwargs["search_results"], [{"href": GOOD}])

    async def test_explicit_url_is_not_marked_visited(self):
        r = owner()
        with patch("gpt_researcher.actions.utils.stream_output", AsyncMock()):
            urls = await ResearchConductor(r)._get_new_urls([BAD, GOOD])
        self.assertEqual(urls, [GOOD])
        self.assertEqual(r.visited_urls, {GOOD})

    async def test_browser_checks_before_fetch_and_before_saving_body(self):
        r = owner()
        saved = []
        r.add_research_sources = saved.extend
        browser = BrowserManager(r)
        try:
            with patch("gpt_researcher.skills.browser.scrape_urls", AsyncMock(return_value=([
                    {"url": MIRROR, "raw_content": COPIED}, {"url": GOOD, "raw_content": "clean"}], []))) as scrape, \
                 patch("gpt_researcher.actions.utils.stream_output", AsyncMock()):
                result = await browser.browse_urls([BAD, MIRROR, GOOD])
            self.assertEqual(scrape.call_args.args[0], [MIRROR, GOOD])
            self.assertEqual(result, [{"url": GOOD, "raw_content": "clean"}])
            self.assertEqual(saved, result)
            self.assertEqual([e["stage"] for e in r.source_policy_events], ["before_scrape", "after_scrape"])
        finally:
            browser.worker_pool.executor.shutdown(wait=False)

    async def test_all_blocked_does_not_fetch_or_compress(self):
        r = owner()
        browser = BrowserManager(r)
        try:
            with patch("gpt_researcher.skills.browser.scrape_urls", AsyncMock()) as scrape, \
                 patch("gpt_researcher.skills.context_manager.select_context", AsyncMock()) as select, \
                 patch("gpt_researcher.actions.utils.stream_output", AsyncMock()):
                self.assertEqual(await browser.browse_urls([BAD]), [])
                self.assertEqual(await ContextManager(r).get_similar_content_by_query("query", [{"url": BAD}]), "")
            scrape.assert_not_awaited()
            select.assert_not_awaited()
        finally:
            browser.worker_pool.executor.shutdown(wait=False)

    async def test_context_guard_applies_even_with_ranking_disabled(self):
        r = owner()
        r.cfg.context_filter = "none"
        with patch("gpt_researcher.actions.utils.stream_output", AsyncMock()):
            context = await ContextManager(r).get_similar_content_by_query("query", [
                {"url": MIRROR, "raw_content": COPIED}, {"url": GOOD, "raw_content": "CLEAN_EVIDENCE"}])
        self.assertIn("CLEAN_EVIDENCE", context)
        self.assertNotIn(MIRROR, context)
        self.assertNotIn(CASE80_PASSAGES[0], context)

    async def test_empty_filtered_context_does_not_generate_a_report(self):
        r = owner()
        r.cfg.agent_role = None
        r.query, r.role = "question", "researcher"
        r.report_type, r.report_source = "research_report", "web"
        r.tone, r.headers, r.kwargs = None, {}, {}
        with patch("gpt_researcher.actions.utils.stream_output", AsyncMock()), \
             patch("gpt_researcher.skills.writer.generate_report", AsyncMock()) as generate:
            r.context = await ContextManager(r).get_similar_content_by_query("query", [{"url": BAD}])
            report = await ReportGenerator(r).write_report()
        generate.assert_not_awaited()
        self.assertIn("could not gather any source material", report)


if __name__ == "__main__":
    unittest.main()
