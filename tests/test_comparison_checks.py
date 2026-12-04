"""Check fix observations and abstentions with controlled saved evidence."""

import copy
from types import SimpleNamespace
import unittest

from test_access_rules import BASE, ORIGIN, page

import comparison_checks as checks
import compare_runs
import run


def audit():
    evidence = copy.deepcopy(BASE)
    url = ORIGIN + "/news/entry"
    article = page("/news/entry")
    article.update(content_type="text/html", page_type_confidence=0.9, lang="en")
    evidence["pages"] = [article]
    return SimpleNamespace(evidence=evidence, pages={url: (0, article)}, truncated=set(),
                           indexing={}, identity={}, rendering={}, location=lambda section: "#/" + section), article


class TestComparisonObservations(unittest.TestCase):
    def test_every_defined_rule_has_a_comparison_or_a_reason_for_manual_review(self):
        defined = {rule for skill in run.assemble_report.DIAGNOSTIC_SKILLS for rule in run.rule_ids(skill)}
        defined.update(("PRO-001", "PRO-002", "PRO-003", "PRO-004"))
        self.assertEqual(defined, checks.SUPPORTED | set(checks.MANUAL))
        self.assertFalse(checks.SUPPORTED & set(checks.MANUAL))

    def test_page_checks_use_positive_evidence_and_reject_truncated_pages(self):
        before, old = audit()
        after, new = audit()
        url = old["url"]
        before.indexing[url] = {"snippet_eligible": True, "snippet_directives": ["nosnippet"]}
        after.indexing[url] = {"snippet_eligible": True, "snippet_directives": []}
        old.update(canonical=ORIGIN + "/", canonical_self=False)
        new.update(canonical=url, canonical_self=True)
        old["text"]["word_count"] = new["text"]["word_count"] = 1600
        old["raw"]["headings"] = []
        new["raw"]["headings"] = [{"level": 2, "text": heading} for heading in ("One", "Two", "Three")]
        old["dates"].update(visible_dates=[], schema_date_published=None, schema_date_modified=None)
        new["dates"].update(visible_dates=["2026-06-01"], schema_date_published="2026-06-01")
        old["jsonld"] = [{"valid": False, "type": "", "fields_present": []}]
        new["jsonld"] = [{"valid": True, "type": "Article", "fields_present": []}]
        before.identity[url] = {"organization": True, "invalid_same_as": True, "same_as_declared": True}
        after.identity[url] = {"organization": True, "invalid_same_as": False, "same_as_declared": False}
        before.rendering[url] = {"raw_text_available": False}
        after.rendering[url] = {"raw_text_available": True}
        for rule in ("ACC-004", "ACC-005", "ANS-001", "FRC-001", "IDM-002", "IDM-003", "RND-002"):
            with self.subTest(rule=rule):
                observed = [checks.observation(item, rule, url, "") for item in (before, after)]
                self.assertEqual(compare_runs.result(*observed, None)[0], "verified_resolved")
        after.truncated.add(url)
        latest = checks.observation(after, "ACC-004", url, "")
        self.assertIsNone(latest["present"])

    def test_render_comparison_requires_real_rendered_coverage(self):
        before, old = audit()
        after, new = audit()
        url = old["url"]
        for run_audit, observation in ((before, old), (after, new)):
            observation["rendered"]["available"] = True
            run_audit.evidence["run_context"]["capabilities"]["renderer"] = "fixture-browser"
        before.rendering[url] = {"js_dependent": True, "raw_text_available": False, "rendered_price": True,
                                 "server_price": False}
        after.rendering[url] = {"js_dependent": False, "raw_text_available": True, "has_rendered_content": True,
                                "rendered_price": True, "server_price": True}
        for rule in ("RND-001", "RND-003"):
            with self.subTest(rule=rule):
                baseline, latest = (checks.observation(item, rule, url, "") for item in (before, after))
                self.assertEqual(compare_runs.result(baseline, latest, None)[0], "verified_resolved")
                after.evidence["run_context"]["capabilities"]["renderer"] = "other-browser"
                latest = checks.observation(after, rule, url, "")
                self.assertEqual(compare_runs.result(baseline, latest, None)[0], "unverified")
                after.evidence["run_context"]["capabilities"]["renderer"] = "fixture-browser"

    def test_robots_and_sitemap_need_the_same_observed_resource(self):
        before, _ = audit()
        after, _ = audit()
        robots_url, sitemap_url = ORIGIN + "/robots.txt", ORIGIN + "/sitemap.xml"
        before.evidence["robots"].update(url=robots_url, status=503, parse_ok=False)
        after.evidence["robots"].update(url=robots_url, status=200, parse_ok=True)
        for item, status in ((before, 404), (after, 200)):
            item.evidence["sitemaps"] = [{"url": sitemap_url, "status": status, "parse_ok": status == 200}]
        observed = [checks.observation(item, "ACC-002", robots_url, "") for item in (before, after)]
        self.assertEqual(compare_runs.result(*observed, None)[0], "verified_resolved")
        before.evidence["robots"]["parse_ok"] = True
        for item, verdict in ((before, "disallowed"), (after, "allowed")):
            item.evidence["robots"]["ai_agents"]["OAI-SearchBot"] = verdict
            item.evidence["robots"]["sitemaps"] = [sitemap_url]
        for rule, url, agent in (("ACC-001", robots_url, "OAI-SearchBot"), ("ACC-009", sitemap_url, "")):
            observed = [checks.observation(item, rule, url, agent) for item in (before, after)]
            self.assertEqual(compare_runs.result(*observed, None)[0], "verified_resolved")
        after.evidence["robots"]["sitemaps"] = []
        self.assertIsNone(checks.observation(after, "ACC-009", sitemap_url, ""))

    def test_latency_compares_the_same_cohort(self):
        before, _ = audit()
        after, _ = audit()
        for item, response_ms in ((before, 2400), (after, 600)):
            item.pages = {}
            for i in range(5):
                member = page("/docs/%d" % i, page_type="doc")
                member["timing"].update(ttfb_ms=response_ms, connect_ms=20)
                item.pages[member["url"]] = (i, member)
        old, new = (checks.latency_observation(item) for item in (before, after))
        self.assertEqual(compare_runs.result(old, new, None)[0], "verified_resolved")
        new["cohort"] = new["cohort"][:-1]
        self.assertEqual(compare_runs.result(old, new, None)[0], "unverified")
