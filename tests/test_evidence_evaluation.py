"""Controlled evaluation cases with separate observation and rule expectations."""

import copy
import json
import pathlib
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlsplit

import test_answerability_rules as answerability
import test_freshness_rules as freshness
import test_identity_rules as identity
import test_render_rules as rendering
from test_indexing_workflow import FLAGS, Server, collect, pipeline, response_for, run_record


def html_page(body, markup=None):
    script = '<script type="application/ld+json">%s</script>' % json.dumps(markup) if markup else ""
    return '<html lang="en"><head>%s</head><body>%s</body></html>' % (script, body)


class Evaluation(unittest.TestCase):
    def assert_outcome(self, result, rule, expected, affected=()):
        findings = [row for row in result["findings"] if row["rule_id"] == rule]
        present = {
            "finding": bool(findings),
            "passed": any(row["rule_id"] == rule for row in result.get("checks_passed", result.get("passed", []))),
            "not_assessed": any(row["rule_id"] == rule for row in result["not_assessed"]),
        }
        self.assertEqual([verdict for verdict, found in present.items() if found], [expected])
        paths = {urlsplit(ref["url"]).path for item in findings for ref in item["evidence_refs"]}
        self.assertEqual(paths, set(affected))

    def audit(self, work, pages, homepage=None, renderer=None, provider=None):
        """Run the same CLI pipeline with local HTML and optional controlled responses."""
        def respond(path, _):
            if path == "/" and homepage is not None:
                links = "".join('<a href="%s">Read</a>' % target for target in pages)
                return 200, "text/html", homepage.replace("</body>", links + "</body>").encode()
            return response_for({"pages": pages}, path)

        real_run = subprocess.run

        def run_with_test_inputs(command, **kwargs):
            if command[1] == pipeline.COLLECTOR:
                if "--corroborate" in command and provider:
                    with mock.patch.object(collect, "_probe_egress", return_value=(True, None)), \
                         mock.patch.object(collect.fetch.Fetcher, "get", side_effect=provider):
                        collect.corroborate(work)
                    return subprocess.CompletedProcess(command, 0)
                if "--corroborate" not in command and renderer:
                    collect.collect(site.base, work, **dict(FLAGS, no_render=False), renderer=renderer)
                    return subprocess.CompletedProcess(command, 0)
            return real_run(command, **kwargs)

        with Server(respond) as site, mock.patch.object(pipeline.subprocess, "run", side_effect=run_with_test_inputs):
            # The fixture fabricates provider responses in process. Normal subprocesses stay in no-egress mode.
            self.assertEqual(pipeline.run(site.base, work, **dict(FLAGS, no_render=renderer is None)), 0)
        evidence = run_record.read_json(work / run_record.EVIDENCE)
        report = run_record.read_json(work / run_record.REPORT)
        return evidence, report

    def test_identity_distinguishes_local_business_from_a_personal_site(self):
        for types, expected in ((["WebSite"], "finding"), (["Person", "ProfilePage"], "passed"),
                                (["LocalBusiness", "Thing"], "passed")):
            with self.subTest(types=types), tempfile.TemporaryDirectory() as tmp:
                declared = ["https://schema.org/" + types[-1], *types[:-1]]
                homepage = html_page("<h1>North Pier</h1>", {"@type": declared, "name": "North Pier"})
                evidence, report = self.audit(pathlib.Path(tmp), {}, homepage)
                affected = ["/"] if expected == "finding" else []
                with self.subTest(layer="observation"):
                    self.assertEqual(evidence["pages"][0]["jsonld"][0]["types"], types)
                with self.subTest(layer="rule with hand-written evidence"):
                    node = identity.node(types[0], {"name": "North Pier"})
                    node["types"] = types
                    reference = identity.bundle([identity.page("/", "home", [node])])
                    reference["schema_version"] = "2.0.0"
                    self.assert_outcome(identity.diagnose.diagnose(reference), "IDM-001", expected, affected)
                with self.subTest(layer="end to end"):
                    self.assert_outcome(report, "IDM-001", expected, affected)

    def test_answerability_distinguishes_guides_from_news_reporting(self):
        text = "Check your settings before applying this update. " * 220
        cases = (("docs", None, 1, "finding"), ("docs", None, 4, "passed"),
                 ("news", ["Article", "NewsArticle"], 1, "not_assessed"))
        for section, types, headings, expected in cases:
            with self.subTest(section=section, headings=headings), tempfile.TemporaryDirectory() as tmp:
                paths = ["/%s/%s" % (section, slug) for slug in ("switching-environments", "restoring-a-backup")]
                markup = {"@type": types} if types else None
                heading_html = "".join("<h2>Step %d</h2>" % i for i in range(headings))
                pages = {path: html_page("<main>%s<p>%s</p></main>" % (heading_html, text), markup)
                         for path in paths}
                evidence, report = self.audit(pathlib.Path(tmp), pages)
                kind = "article" if types else "doc"
                affected = paths if expected == "finding" else []
                with self.subTest(layer="observation"):
                    observed = [p for p in evidence["pages"] if urlsplit(p["url"]).path in paths]
                    self.assertEqual(len(observed), 2)
                    for page in observed:
                        self.assertEqual(page["page_type"], kind)
                        self.assertGreaterEqual(page["text"]["word_count"], 1500)
                        self.assertEqual(len(page["raw"]["headings"]), headings)
                        self.assertEqual([n["types"] for n in page["jsonld"]], [types] if types else [])
                with self.subTest(layer="rule with hand-written evidence"):
                    reference = copy.deepcopy(answerability.BASE)
                    reference["schema_version"] = "2.0.0"
                    reference["pages"] = [answerability.page(path, kind, 1548, headings,
                                                            jsonld_type=types[0] if types else None) for path in paths]
                    if types:
                        for page in reference["pages"]:
                            page["jsonld"][0]["types"] = types
                    self.assert_outcome(answerability.diagnose.diagnose(reference), "ANS-001", expected, affected)
                with self.subTest(layer="end to end"):
                    self.assert_outcome(report, "ANS-001", expected, affected)

    def test_rendering_separates_client_only_prices_from_missing_browser_evidence(self):
        class FixtureRenderer:
            label = "evaluation-dom-fixture"
            available = True

            def render(self, url):
                path = urlsplit(url).path
                return dom.get(path, html_page("<h1>Home</h1>")), None, 1

        for server_price, browser, expected in ((False, True, "finding"), (True, True, "passed"),
                                                (False, False, "not_assessed")):
            with self.subTest(server_price=server_price, browser=browser), tempfile.TemporaryDirectory() as tmp:
                work = pathlib.Path(tmp)
                descriptions = {"/products/desk-%d" % i: "Desk %d. " % i +
                                "Solid wood top with adjustable feet and a cable tray. " * 8 for i in range(5)}
                pages = {path: html_page("<main>%s%s</main>" % (description, "USD 120" if server_price else ""))
                         for path, description in descriptions.items()}
                dom = {path: html_page("<main>%sUSD 120</main>" % description)
                       for path, description in descriptions.items()}
                evidence, report = self.audit(work, pages, renderer=FixtureRenderer() if browser else None)
                affected = descriptions if expected == "finding" else []
                with self.subTest(layer="observation"):
                    products = [p for p in evidence["pages"] if p["page_type"] == "product"]
                    self.assertEqual(len(products), 5)
                    for page in products:
                        raw = (work / page["raw"]["text_path"]).read_text(encoding="utf-8")
                        self.assertIn("adjustable feet", raw)
                        self.assertEqual("USD 120" in raw, server_price)
                        self.assertEqual(page["rendered"]["available"], browser)
                        if browser:
                            rendered = (work / page["rendered"]["text_path"]).read_text(encoding="utf-8")
                            self.assertIn("USD 120", rendered)
                with self.subTest(layer="rule with hand-written evidence"):
                    reference = rendering.Workdir()
                    with reference.tmp:
                        raw = "A wooden desk. USD 120" if server_price else "A wooden desk."
                        known = [reference.product(path, raw, "A wooden desk. USD 120", rendered=browser)
                                 for path in descriptions]
                        result = rendering.diagnose.diagnose(rendering.bundle(known, js_render=browser), reference.root)
                        self.assert_outcome(result, "RND-003", expected, affected)
                with self.subTest(layer="end to end"):
                    self.assert_outcome(report, "RND-003", expected, affected)
                if expected == "finding":
                    with self.subTest(layer="replay with one changed file"):
                        product = products[0]
                        sidecar = work / product["rendered"]["text_path"]
                        sidecar.write_bytes(sidecar.read_bytes().replace(b"120", b"130"))
                        source = work / run_record.EVIDENCE
                        original_bundle = source.read_bytes()
                        replay = work / "replay"
                        self.assertEqual(pipeline.run(None, replay, evidence_file=source), 0)
                        replay_report = run_record.read_json(replay / run_record.REPORT)
                        self.assertEqual(source.read_bytes(), original_bundle)
                        self.assert_outcome(replay_report, "RND-003", "not_assessed")
                        self.assertTrue(any(d["what"] == "text evidence"
                                            for d in replay_report["run_context"]["degradations"]))
                        for rule in ("RND-001", "RND-002", "IDM-001"):
                            for key in ("findings", "not_assessed", "checks_passed"):
                                old = [row for row in report[key] if row["rule_id"] == rule]
                                new = [row for row in replay_report[key] if row["rule_id"] == rule]
                                self.assertEqual(bool(old), bool(new), rule)

    def test_corroboration_distinguishes_verified_disagreement_agreement_and_namesakes(self):
        for year, matches_site, expected in ((1997, True, "finding"), (1998, True, "passed"),
                                              (1997, False, "not_assessed")):
            with self.subTest(year=year, matches_site=matches_site), tempfile.TemporaryDirectory() as tmp:
                name = "Copperleaf Instrument Works"
                company = {"@type": "Organization", "name": name, "foundingDate": "1998"}
                homepage = html_page("<h1>%s</h1><p>Founded in 1998.</p>" % name, company)

                def provider(url, **_):
                    # All bodies are synthetic, including robots and the external record.
                    responses = {
                        "/robots.txt": "User-agent: *\nAllow: /\n",
                        "/core/v1/wikipedia/en/search/page": json.dumps({"pages": [{"key": "Copperleaf_fixture"}]}),
                        "/wiki/Copperleaf_fixture": '<script>var x = {"wgWikibaseItemId":"Q123456"}</script>',
                        "/wiki/Special:EntityData/Q123456.json": json.dumps({"entities": {"Q123456": {"claims": {
                            "P856": [{"mainsnak": {"datavalue": {"value":
                                     "http://127.0.0.1" if matches_site else "https://namesake.example"}}}],
                            "P571": [{"mainsnak": {"datavalue": {"value": {"time": "+%d-00-00T00:00:00Z" % year}}}}],
                        }}}}),
                        "/cdx/search/cdx": "[]",
                    }
                    path = urlsplit(url).path
                    self.assertIn(path, responses, url)
                    return SimpleNamespace(ok=True, status=200, text=responses[path], content_type="text/plain")

                evidence, report = self.audit(pathlib.Path(tmp), {"/about": homepage}, homepage, provider=provider)
                source = "https://www.wikidata.org/wiki/Q123456"
                with self.subTest(layer="observation"):
                    first_party = [c for c in evidence["canonical_claims"] if c["kind"] == "founded_year"]
                    self.assertEqual([(c["value_normalized"], c["first_party_confidence"]) for c in first_party],
                                     [("1998", "high")])
                    hits = [(h["asserted_value"], h["matches_current"]) for h in evidence["external"]["hits"]
                            if h["url"] == source and h["claim_id"] == first_party[0]["id"]]
                    self.assertEqual(hits, [("inception %d" % year, year == 1998)] if matches_site else [])
                affected = [urlsplit(source).path] if expected == "finding" else []
                with self.subTest(layer="rule with hand-written evidence"):
                    known = [freshness.hit("wikidata.org", "inception %d" % year, year == 1998, source)] \
                        if matches_site else []
                    reference = freshness.bundle(claims=[freshness.claim(value="1998")], hits=known)
                    self.assert_outcome(freshness.diagnose.diagnose(reference), "FRC-002", expected, affected)
                with self.subTest(layer="end to end"):
                    self.assert_outcome(report, "FRC-002", expected, affected)
