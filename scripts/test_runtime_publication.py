#!/usr/bin/env python3
"""Exercise scheduled persistence with cloud services mocked, using the real gates."""

import importlib
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "aws_runtime"), str(ROOT)]
for name in ("BEDROCK_MODEL_ID", "AURORA_RESOURCE_ARN", "AURORA_SECRET_ARN"):
    os.environ.setdefault(name, "test")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
with patch("boto3.client", return_value=Mock()):
    runtime = importlib.import_module("app")
from publication import content_identity
import evidence_followup
import web_search


def response(**values):
    return {"columnMetadata": [{"name": key} for key in values],
            "records": [[{"longValue": value} if isinstance(value, int) else {"stringValue": value}
                         for value in values.values()]]}


class RuntimePublicationTests(unittest.TestCase):
    def setUp(self):
        self.evidence = [{"publisher": f"org-{i%3}", "title": f"source-{i}",
                          "url": f"https://source-{i}.example/release", "publishedAt": "2026-09-09",
                          "retrievedAt": "2026-09-09", "sourceType": "primary",
                          "excerpt": "可核实证据", "data": {}} for i in range(5)]
        self.output = {"title": "框架增加工具执行支持", "dek": "具体版本变化", "summary": "有证据的研究",
                       "keywords": [], "authorityScore": 94, "analysisProcess": [],
                       "sections": [{"type": "analysis", "heading": "功能变化",
                                     "paragraphs": ["执行变更及其证据[S1][S2][S3][S4][S5]" * 150]}]}
        self.audit = {"status": "verified", "score": 94, "completeArticle": True,
                      "unsupportedClaims": [], "citationIssues": [], "causalityRisks": []}
        self.article = {"id": 9, "category_id": 1, "category_slug": "agent", "slug": "new-article",
                        "title": self.output["title"], "dek": self.output["dek"],
                        "summary": self.output["summary"], "keywords": "[]",
                        "body_json": json.dumps(self.output["sections"]), "status": "review",
                        "updated_at": "2026-09-09", "sources": [
                            {**e, "published_at": e["publishedAt"], "source_type": e["sourceType"]}
                            for e in self.evidence]}
        self.store = Mock()
        self.store.article.return_value = self.article
        self.store.published.return_value = []
        self.store.commit_publication.return_value = (True, "published")
        self.store.save_draft.return_value = {
            "id": 9, "slug": "new-article", "categorySlug": "agent",
            "contentHash": content_identity(self.article), "action": "created_review_draft"}

    def sql(self, statement, parameters=None, **kwargs):
        if "INSERT INTO research_runs" in statement:
            return response(id=7)
        if "SELECT id FROM categories" in statement:
            return response(id=1)
        return {"columnMetadata": [], "records": []}

    def persist(self, compare=None):
        with patch.multiple(runtime, AUTO_PUBLISH_RESEARCH=True, publication_store=self.store), \
             patch.object(runtime, "execute_sql", side_effect=self.sql), \
             patch.object(runtime, "article_update_candidate", return_value=None), \
             patch.object(runtime, "article_title_candidate", return_value=None), \
             patch.object(runtime, "generate_deep_research", return_value=(self.output, {})), \
             patch.object(runtime, "commission_research", return_value={
                 "action": "new", "question": {"en":"Execution changes", "zh":"执行变化"},
                 "evidenceIds":[1,2], "reason":{"en":"New evidence","zh":"新增证据"}}), \
             patch.object(runtime.editorial, "review_reader_value", return_value={"passed":True,"score":96}), \
             patch.object(runtime, "verify_research_output", return_value=self.audit), \
             patch.object(runtime, "compare_publication_pair", new=compare or Mock()), \
             patch.object(runtime, "prepare_english_publication", return_value={"approved": True}), \
             patch.object(runtime, "prepare_knowledge_publication", return_value={"approved": True}), \
             patch.object(runtime, "submit_indexing", return_value=True) as notify:
            result = runtime.persist_research_output(
                crawler={"id": 1, "name": "定时采集"}, job_id=1,
                profile={"category": "agent", "topic": "框架", "writingStyles": ["comparative"]},
                evidence=self.evidence, fetch_errors=[], force_analysis=False, tool_trace={})
            return result, notify

    def test_verified_independent_article_publishes_and_notifies_after_commit(self):
        result, notify = self.persist()
        self.assertEqual(result["articleStatus"], "published")
        self.assertTrue(result["indexingSubmitted"])
        self.store.commit_publication.assert_called_once()
        self.assertEqual(self.store.save_draft.call_args.args[0]["status"], "review")
        notify.assert_called_once_with("new-article", "agent", reason="scheduled_verified_unique")

    def test_held_assignment_finishes_without_creating_another_draft(self):
        with patch.multiple(runtime, AUTO_PUBLISH_RESEARCH=True, publication_store=self.store), \
             patch.object(runtime,"execute_sql",side_effect=self.sql), \
             patch.object(runtime,"commission_research",return_value={
                 "action":"hold","reason":{"en":"No new supported contribution","zh":"没有可靠的新增价值"}}), \
             patch.object(runtime,"generate_deep_research") as generate:
            result=runtime.persist_research_output(
                crawler={"id":1,"name":"Research"},job_id=1,profile={"category":"agent","topic":"Tools"},
                evidence=self.evidence,fetch_errors=[],force_analysis=False,tool_trace={})
        self.assertEqual(result["status"],"skipped")
        generate.assert_not_called()
        self.store.save_draft.assert_not_called()
        self.store.commit_publication.assert_not_called()

    def test_topic_hold_retries_with_archived_full_text_before_drafting(self):
        hold = {"action": "hold", "followUpEvidenceIds": [1],
                "reason": {"en": "Need the primary text", "zh": "需要原文"}}
        expanded = [{**self.evidence[0], "excerpt": "Full original release " * 70}, *self.evidence[1:]]
        with patch.multiple(runtime, AUTO_PUBLISH_RESEARCH=True, publication_store=self.store), \
             patch.object(runtime, "execute_sql", side_effect=self.sql), \
             patch.object(runtime, "commission_research", side_effect=[hold, hold]) as commission, \
             patch.object(runtime, "expand_evidence", return_value=(expanded, {"expanded": 1})), \
             patch.object(runtime, "archive_research_evidence") as archive, \
             patch.object(runtime, "generate_deep_research") as generate:
            result = runtime.persist_research_output(
                crawler={"id": 1, "name": "Research"}, job_id=1,
                profile={"category": "agent", "topic": "Tools", "sources": [{}]},
                evidence=self.evidence, fetch_errors=[], force_analysis=False, tool_trace={})
        self.assertEqual(result["status"], "skipped")
        self.assertTrue(result["toolTrace"]["evidenceFollowUp"]["reviewRetried"])
        self.assertEqual(commission.call_args.args[1], expanded)
        archive.assert_called_once_with(7, expanded, replace=True)
        generate.assert_not_called()
        self.store.save_draft.assert_not_called()
        self.store.commit_publication.assert_not_called()

    def test_followup_respects_robots_and_registered_origins(self):
        items = [{**self.evidence[0], "url": "https://source-0.example/report"},
                 {**self.evidence[0], "url": "https://source-0.example/private/report"},
                 {**self.evidence[0], "url": "https://other.example/leak"}]
        article = "<html><body><nav>Menu</nav><article><p>" + "Primary details " * 70 + "</p></article></body></html>"
        source = {**self.evidence[0], "accessModel": "open", "respectRobots": True}
        with patch.object(evidence_followup, "_read", side_effect=[
            "User-agent: *\nDisallow: /private/", article
        ]) as read, patch.object(evidence_followup.time, "sleep"):
            expanded, trace = evidence_followup.expand_evidence(items, [source], [1, 2, 3], "TestBot")
        self.assertEqual(trace["expanded"], 1)
        self.assertTrue(expanded[0]["data"]["fullTextFetched"])
        self.assertNotIn("Menu", expanded[0]["excerpt"])
        self.assertEqual(expanded[1:], items[1:])
        self.assertEqual([call.args[1] for call in read.call_args_list],
                         ["https://source-0.example/robots.txt", "https://source-0.example/report"])

    def test_direct_search_archives_ranked_excerpts_and_rejects_local_or_internal_results(self):
        hit = {"title": "Retail checkout report", "text": "A checkout flow uses the new fields. " * 10}
        client = Mock()
        client.invoke_web_search.return_value = {"results": [
            {**hit, "url": "https://shop.example.com/release"},
            {**hit, "url": "https://shop.example.com/release#methods"},
            {**hit, "url": "https://example.org/archive"},
            {**hit, "url": "http://127.0.0.1/"},
            {**hit, "url": "https://shop.example.com/short", "text": "Listing title"},
        ]}
        evidence, trace = web_search.collect_web_evidence(
            client, "commerce-feed-miner",
            [{"publisher": "Official store", "url": "https://shop.example.com/feed"}],
            excluded_hosts=("example.org",),
        )
        client.invoke_web_search.assert_called_once()
        self.assertEqual(client.invoke_web_search.call_args.kwargs["webSearchId"], "web-search.v1")
        self.assertEqual(client.invoke_web_search.call_args.kwargs["maxResults"], 6)
        self.assertEqual([item["url"] for item in evidence], ["https://shop.example.com/release"])
        self.assertEqual(evidence[0]["publisher"], "Official store")
        self.assertTrue(evidence[0]["data"]["indexedExcerpt"])
        self.assertEqual(trace["documents"], 1)

    def test_search_extends_crawler_evidence_and_failure_keeps_existing_results(self):
        original = {**self.evidence[0], "excerpt": "Original report and evidence. " * 20}
        duplicate = {**original, "url": original["url"] + "?utm_source=search", "title": "Same page"}
        new = {**self.evidence[1], "excerpt": "Indexed result from a different publisher. " * 10}
        profile = {"sourceRegistry": {}, "sources": [], "paidSources": []}
        crawler = {"slug": "render-scout", "kind": "Browser Tool"}
        search_trace = {"provider": "AgentCore Web Search", "status": "completed"}
        with patch.multiple(runtime, WEB_SEARCH_ENABLED=True), \
             patch.object(runtime, "load_source_profile", return_value=profile), \
             patch.object(runtime, "run_browser_crawler", return_value=([original], {"provider": "Browser"})) as browser, \
             patch.object(runtime, "collect_web_evidence", side_effect=[
                 ([duplicate, new], search_trace), TimeoutError("Search timed out")
             ]):
            _, evidence, errors, trace = runtime.collect_evidence(crawler, {"allowPayment": False})
            self.assertEqual([e["url"] for e in evidence], [original["url"], new["url"]])
            self.assertEqual(errors, [])
            self.assertEqual(trace["webSearch"]["addedDocuments"], 1)
            _, evidence, errors, trace = runtime.collect_evidence(crawler, {"allowPayment": False})
            self.assertEqual([e["url"] for e in evidence], [original["url"]])
            self.assertEqual(trace["webSearch"]["status"], "failed")
            self.assertIn("Search timed out", errors[0])
            self.assertEqual(browser.call_count, 2)

    def test_verified_label_alone_does_not_bypass_quality_gate(self):
        self.audit["score"] = 89
        result, notify = self.persist()
        self.assertEqual(result["articleStatus"], "review")
        self.assertEqual(result["verification"]["semanticDeduplication"]["reason"], "quality_gate_failed")
        self.store.commit_publication.assert_not_called()
        notify.assert_not_called()

    def test_duplicate_stays_review_and_never_notifies_search_engines(self):
        existing = {**self.article, "id": 10, "slug": "existing", "status": "published"}
        self.store.published.return_value = [existing]
        compare = Mock(return_value={"relation": "duplicate", "confidence": .99,
                                     "materialDifferences": [], "preferredArticleId": 10,
                                     "reason": "主要内容已被现有稿覆盖"})
        result, notify = self.persist(compare)
        self.assertEqual(result["articleStatus"], "review")
        self.assertEqual(result["verification"]["semanticDeduplication"]["duplicateOf"], [10])
        self.store.commit_publication.assert_not_called()
        notify.assert_not_called()

    def test_incomplete_or_untrusted_audit_never_becomes_verified(self):
        payload = {**self.audit, "status": "needs_review", "score": 99}
        with patch.object(runtime.bedrock, "converse", return_value={
            "output": {"message": {"content": [{"text": json.dumps(payload)}]}},
            "usage": {},
        }):
            self.assertEqual(runtime.verify_research_output(self.output, self.evidence)["status"], "needs_review")
        payload = {**self.audit}
        del payload["completeArticle"]
        with patch.object(runtime.bedrock, "converse", return_value={
            "output": {"message": {"content": [{"text": json.dumps(payload)}]}}, "usage": {},
        }):
            self.assertEqual(runtime.verify_research_output(self.output, self.evidence)["status"], "needs_review")

    def test_draft_audit_and_revision_can_all_read_the_archived_footnote(self):
        footnote = "The historical denominator excludes point-of-sale orders."
        evidence = [{**self.evidence[0], "excerpt": "Primary report narrative. " * 275 + footnote}]
        profile = {"category": "commerce", "topic": "Payment share", "editorialPlan": {}}
        response = {"output": {"message": {"content": [{"text": json.dumps(self.audit)}]}}, "usage": {}}
        with patch.object(runtime.bedrock, "converse", return_value=response) as model:
            runtime.verify_research_output(self.output, evidence)
            runtime.revise_research_output(profile, self.output, evidence, self.audit)
        for call in model.call_args_list:
            self.assertIn(footnote, call.kwargs["messages"][0]["content"][0]["text"])
        self.assertIn(footnote, runtime.editorial.evidence_brief(evidence)[0]["excerpt"])

    def test_unchanged_evidence_rechecks_pending_article_without_generating_another(self):
        def previous_sql(statement, parameters=None, **kwargs):
            if "WHERE agent_id" in statement or "WHERE id=:run_id" in statement:
                return response(id=5, output_article_id=9, summary="旧稿",
                                verification_status="verified", verification_json=json.dumps(self.audit))
            return self.sql(statement, parameters, **kwargs)
        self.store.article.side_effect = [
            self.article, {**self.article, "status": "published"},
        ]
        with patch.multiple(runtime, AUTO_PUBLISH_RESEARCH=True, publication_store=self.store), \
             patch.object(runtime, "execute_sql", side_effect=previous_sql), \
             patch.object(runtime, "article_update_candidate", return_value=None), \
             patch.object(runtime, "generate_deep_research") as generate, \
             patch.object(runtime, "reverify_recent_research", return_value=[{"articleId": 9}]) as recheck:
            result = runtime.persist_research_output(
                crawler={"id": 1, "name": "定时采集"}, job_id=1,
                profile={"category": "agent", "topic": "框架"},
                evidence=self.evidence, fetch_errors=[], force_analysis=False, tool_trace={})
        generate.assert_not_called()
        recheck.assert_called_once_with(7, article_id=9)
        self.assertEqual(result["status"], "skipped")
        self.assertEqual(result["articleStatus"], "published")


if __name__ == "__main__":
    unittest.main()
