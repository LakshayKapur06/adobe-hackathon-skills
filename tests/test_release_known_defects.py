"""Fresh loopback cases with known positive and healthy control pages."""

import pathlib
import tempfile
import unittest
from urllib.parse import urlsplit

from test_indexing_workflow import FLAGS, Server, pipeline, response_for, run_record


def html(title, body, head=""):
    return ('<!doctype html><html lang="en"><head>%s</head><body>'
            '<main><h1>%s</h1><p>%s</p></main></body></html>') % (head, title, body)


def article(title, text, date=None):
    published = ',"datePublished":"%s"' % date if date else ""
    return html(title, text, '<script type="application/ld+json">'
                '{"@type":"NewsArticle"%s}</script>' % published)


class TestKnownDefects(unittest.TestCase):
    def assert_targets(self, rule, pages, defect_urls):
        with Server(lambda path, _: response_for({"pages": pages}, path)) as site, \
             tempfile.TemporaryDirectory() as directory:
            work = pathlib.Path(directory)
            self.assertEqual(pipeline.run(site.base, work, **FLAGS), 0)
            bundle = run_record.read_json(work / run_record.EVIDENCE)
            captured = {urlsplit(page["url"]).path for page in bundle["pages"] if page["status"] == 200}
            self.assertTrue(set(pages).issubset(captured), "every labeled page must be observed")
            report = run_record.read_json(work / run_record.REPORT)
            citations = {urlsplit(ref["url"]).path for finding in report["findings"] if finding["rule_id"] == rule
                         for ref in finding["evidence_refs"]}
            self.assertEqual(citations, set(defect_urls))

    def test_public_guides_inherit_an_index_exclusion(self):
        noindex = '<meta name="robots" content="noindex, follow">'
        targets = ["/docs/offline-cache", "/docs/mirroring"]
        pages = {
            targets[0]: html("Installing an offline cache", "Create the cache before disconnecting.", noindex),
            targets[1]: html("Mirroring a repository", "Synchronize the mirror after releases.", noindex),
            "/docs/quick-start": html("Quick start", "Add the registry to your settings."),
            "/docs/quick-start-print": html("Quick start for printing", "Add the registry to your settings.",
                                            noindex + '<link rel="canonical" href="/docs/quick-start">'),
        }
        self.assert_targets("ACC-003", pages, targets)

    def test_distinct_products_inherit_the_home_canonical(self):
        home = '<link rel="canonical" href="/">'
        targets = ["/products/travel-thermos", "/products/trail-kettle"]
        pages = {
            targets[0]: html("Travel thermos", "Double-walled lid with a silicone seal.", home),
            targets[1]: html("Trail kettle", "Foldable handle and a separate filter.", home),
            "/products/enamel-mug": html("Enamel mug", "Dishwasher-safe rim.",
                                         '<link rel="canonical" href="/products/enamel-mug">'),
        }
        self.assert_targets("ACC-005", pages, targets)

    def test_news_templates_have_missing_and_invalid_dates(self):
        targets = ["/news/observatory-reopening", "/news/community-radio"]
        pages = {
            targets[0]: article("The observatory reopens", "Volunteers will offer guided tours."),
            targets[1]: article("Community radio expands", "The station reaches two nearby towns.", "2026-11-31"),
            "/news/harbour-ferry": article("Ferry frequency increases", "The service adds late sailings.", "2026-11-21"),
        }
        self.assert_targets("FRC-001", pages, targets)
