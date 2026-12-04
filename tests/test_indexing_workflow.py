"""Exercise collection, assessment, and fix verification independently."""

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import urlsplit
from unittest import mock

from test_access_rules import ORIGIN, bundle, diagnose, home, page as rule_page
from test_collector import Server, collect

import compare_runs
import run as pipeline
import run_record

ROOT = pathlib.Path(__file__).resolve().parents[1]
CASES = json.loads((ROOT / "tests" / "fixtures" / "evaluation" / "indexing.json").read_text(encoding="utf-8"))
FLAGS = {"no_render": True, "no_egress": True, "allow_local": True}


def response_for(case, path):
    if path == "/robots.txt":
        return case.get("robots_status", 200), "text/plain", case.get("robots", "User-agent: *\nAllow: /\n").encode()
    if path == "/":
        links = "".join('<a href="%s">Page</a>' % url for url in case["pages"])
        return 200, "text/html", ("<html><body><h1>Home</h1>" + links + "</body></html>").encode()
    if path == "/llms.txt" and case.get("llms"):
        return 200, "text/plain", b"# Fixture catalog\n\n- Product details and policies"
    if path in case["pages"]:
        return 200, "text/html; charset=utf-8", case["pages"][path].encode("utf-8")
    return 404, "text/html", b"<html><body>Missing</body></html>"


def assert_outcome(test, report, case):
    findings = [entry for entry in report["findings"] if entry["rule_id"] == "ACC-003"]
    passed = any(entry["rule_id"] == "ACC-003" for entry in report["checks_passed"])
    unassessed = any(entry["rule_id"] == "ACC-003" for entry in report["not_assessed"])
    test.assertEqual((bool(findings), passed, unassessed),
                     tuple(case["outcome"] == key for key in ("finding", "passed", "not_assessed")))
    affected = sorted(urlsplit(ref["url"]).path for finding in findings for ref in finding["evidence_refs"])
    test.assertEqual(affected, case["affected"])


class TestIndexingEvaluation(unittest.TestCase):
    def test_collection_and_rule_are_scored_separately(self):
        for case in CASES:
            with self.subTest(case=case["name"]), tempfile.TemporaryDirectory() as directory:
                work = pathlib.Path(directory)
                with Server(lambda path, _: response_for(case, path)) as site:
                    self.assertEqual(pipeline.run(site.base, work, **FLAGS), 0)
                evidence = run_record.read_json(work / run_record.EVIDENCE)
                report = run_record.read_json(work / run_record.REPORT)
                record = run_record.read_json(work / "run.json")
                observed = {urlsplit(page["url"]).path: page for page in evidence["pages"]}

                with self.subTest(layer="observation"):
                    self.assertEqual(set(observed) - {"/"}, set(case["observations"]))
                    for path, expected in case["observations"].items():
                        for field, value in expected.items():
                            actual = observed[path]
                            for key in field.split("."):
                                actual = actual[key]
                            if field == "canonical":
                                actual = urlsplit(actual).path
                            self.assertEqual(actual, value, "%s %s" % (path, field))
                    if case.get("robots"):
                        self.assertEqual(observed, {})
                        self.assertEqual(record["coverage"]["attempt_outcomes"], {"blocked_by_robots": 1})
                        self.assertEqual(site.requested, ["/robots.txt"])

                with self.subTest(layer="conclusion from known evidence"):
                    reference_pages = [] if case.get("robots") else [home()]
                    for path, expected in case["observations"].items():
                        canonical = expected.get("canonical")
                        reference_pages.append(rule_page(path, expected["page_type"], meta=expected["meta_robots"],
                                                         canonical=ORIGIN + canonical if canonical else None))
                    assert_outcome(self, diagnose.diagnose(bundle(reference_pages)), case)

                with self.subTest(layer="end to end"):
                    assert_outcome(self, report, case)
                print("%s: %s, retained %d/%d, %.3fs" %
                      (case["name"], case["outcome"], record["coverage"]["retained"],
                       record["coverage"]["discovered"], record["stages_seconds"]["total"]))


class TestIndexingComparison(unittest.TestCase):
    def test_canonical_and_sitemap_repairs_are_verified_from_the_original_sources(self):
        products = ("/products/oak", "/products/elm")
        case = {"pages": {
            path: '<html><head><link rel="canonical" href="/"></head><body><h1>%s</h1></body></html>' % path
            for path in products
        }}
        declared = True
        sitemap_ready = False

        def respond(path, base):
            if path == "/robots.txt":
                text = "User-agent: *\nAllow: /\n"
                if declared:
                    text += "Sitemap: %s/sitemap.xml\n" % base
                return 200, "text/plain", text.encode()
            if path == "/sitemap.xml" and sitemap_ready:
                urls = "".join("<url><loc>%s%s</loc></url>" % (base, p) for p in products)
                xml = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">%s</urlset>' % urls
                return 200, "application/xml", xml.encode()
            return response_for(case, path)

        with Server(respond) as site, tempfile.TemporaryDirectory() as directory:
            baseline, mixed, fixed, missing = (pathlib.Path(directory) / name
                                                for name in ("baseline", "mixed", "fixed", "missing"))
            self.assertEqual(pipeline.run(site.base, baseline, **FLAGS), 0)
            case["pages"][products[0]] = case["pages"][products[0]].replace('href="/"', 'href="%s"' % products[0])
            self.assertEqual(pipeline.run(site.base, mixed, **FLAGS), 0)
            case["pages"][products[1]] = case["pages"][products[1]].replace('href="/"', 'href="%s"' % products[1])
            sitemap_ready = True
            self.assertEqual(pipeline.run(site.base, fixed, **FLAGS), 0)
            del case["pages"][products[1]]
            sitemap_ready = False
            declared = False
            self.assertEqual(pipeline.run(site.base, missing, **FLAGS), 0)

            def changes(latest):
                return {(row["rule_id"], urlsplit(row["url"]).path): row["status"]
                        for row in compare_runs.compare(baseline, latest)["results"]
                        if row["rule_id"] in ("ACC-005", "ACC-009")}

            self.assertEqual(changes(mixed), {
                ("ACC-005", products[0]): "verified_resolved",
                ("ACC-005", products[1]): "still_present",
                ("ACC-009", "/sitemap.xml"): "still_present",
            })
            self.assertEqual(set(changes(fixed).values()), {"verified_resolved"})
            self.assertEqual(changes(missing), {
                ("ACC-005", products[0]): "verified_resolved",
                ("ACC-005", products[1]): "unverified",
                ("ACC-009", "/sitemap.xml"): "unverified",
            })

    def test_render_comparison_depends_on_observed_dom_even_when_raw_page_is_fixed(self):
        paths = ("/docs/installation", "/docs/updates")
        article = "<p>" + "Read these release and installation instructions carefully. " * 12 + "</p>"
        case = {"pages": {path: "<html><body><h1>%s</h1></body></html>" % path for path in paths}}

        class FixtureRenderer:
            label = "controlled-renderer"
            available = True

            def render(self, url):
                path = urlsplit(url).path
                if path in paths and fail_to_render:
                    return None, "fixture browser failed to render", None
                html = case["pages"][path] if path in paths else "<html><body><h1>Home</h1></body></html>"
                if path in paths and article not in html:
                    html = html.replace("</body>", article + "</body>")
                return html, None, 1

        fail_to_render = False
        real_run = subprocess.run

        def inject_render_evidence(command, **kwargs):
            if command[1] != pipeline.COLLECTOR or "--corroborate" in command:
                return real_run(command, **kwargs)
            collect.collect(site.base, command[command.index("--workdir") + 1],
                            renderer=FixtureRenderer(), no_render=False, no_egress=True, allow_local=True)
            return subprocess.CompletedProcess(command, 0)

        with Server(lambda p, _: response_for(case, p)) as site, tempfile.TemporaryDirectory() as directory:
            baseline, unchanged, lost, fixed = (pathlib.Path(directory) / name
                                                for name in ("baseline", "unchanged", "lost", "fixed"))
            flags = dict(FLAGS, no_render=False)
            with mock.patch.object(pipeline.subprocess, "run", side_effect=inject_render_evidence):
                self.assertEqual(pipeline.run(site.base, baseline, **flags), 0)
                self.assertEqual(pipeline.run(site.base, unchanged, **flags), 0)
                for path in paths:
                    case["pages"][path] = case["pages"][path].replace("</body>", article + "</body>")
                fail_to_render = True
                self.assertEqual(pipeline.run(site.base, lost, **flags), 0)
                fail_to_render = False
                self.assertEqual(pipeline.run(site.base, fixed, **flags), 0)
            for run, expected in ((unchanged, "still_present"), (lost, "unverified"), (fixed, "verified_resolved")):
                with self.subTest(run=run.name):
                    results = compare_runs.compare(baseline, run)["results"]
                    observed = {urlsplit(row["url"]).path: row["status"]
                                for row in results if row["rule_id"] == "RND-001"}
                    self.assertEqual(observed, {path: expected for path in paths})

    def test_robots_recovery_can_be_verified_after_home_was_never_fetched(self):
        case = {"pages": {}, "robots_status": 503}
        with Server(lambda p, _: response_for(case, p)) as site, tempfile.TemporaryDirectory() as directory:
            baseline, latest = (pathlib.Path(directory) / name for name in ("baseline", "latest"))
            self.assertEqual(pipeline.run(site.base, baseline, **FLAGS), 0)
            self.assertIsNone(run_record.read_json(baseline / run_record.EVIDENCE)["site"]["resolved_origin"])
            case["robots_status"] = 200
            self.assertEqual(pipeline.run(site.base, latest, **FLAGS), 0)
            result = compare_runs.compare(baseline, latest)
            checked = [item for item in result["results"] if item["rule_id"] == "ACC-002"]
            self.assertEqual([(item["url"], item["status"]) for item in checked],
                             [(site.base + "/robots.txt", "verified_resolved")])

    def test_comparison_rechecks_the_original_pages_on_the_same_site(self):
        case = {"pages": dict(CASES[0]["pages"])}
        oak = "/products/oak"
        elm = "/products/elm"
        case["pages"][oak] = case["pages"][oak].replace(
            "</head>", '<script type="application/ld+json">{"@type":</script></head>',
        )
        with Server(lambda path, _: response_for(case, path)) as site, tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            baseline, mixed, fixed, blocked = (root / name for name in ("baseline", "mixed", "fixed", "blocked"))
            self.assertEqual(pipeline.run(site.base, baseline, **FLAGS), 0)
            case["pages"][oak] = case["pages"][oak].replace("noindex, follow", "index, follow")
            self.assertEqual(pipeline.run(site.base, mixed, **FLAGS), 0)
            case["pages"][elm] = case["pages"][elm].replace("noindex", "index")
            case["pages"][oak] = case["pages"][oak].replace(
                '{"@type":</script>', '{"@type":"Product","name":"Oak table"}</script>',
            )
            case["llms"] = True
            self.assertEqual(pipeline.run(site.base, fixed, **FLAGS), 0)
            case["robots"] = "User-agent: *\nDisallow: /products/\n"
            self.assertEqual(pipeline.run(site.base, blocked, **FLAGS), 0)

            def statuses(older, newer):
                result = compare_runs.compare(older, newer)
                return {urlsplit(entry["url"]).path: entry["status"] for entry in result["pages"]}

            self.assertEqual(statuses(baseline, mixed), {elm: "still_present", oak: "verified_resolved"})
            self.assertEqual(statuses(fixed, baseline), {elm: "new", oak: "new"})
            self.assertEqual(statuses(baseline, blocked), {elm: "unverified", oak: "unverified"})
            cli = subprocess.run(
                [sys.executable, "-B", str(ROOT / "scripts" / "run_audit.py"),
                 "compare", str(baseline), str(fixed), "--json"],
                capture_output=True, text=True, encoding="utf-8", check=True,
            )
            compared = json.loads(cli.stdout)
            self.assertEqual({entry["status"] for entry in compared["pages"]}, {"verified_resolved"})
            self.assertTrue(all(entry["before"]["directives"] == ["noindex"] for entry in compared["pages"]))
            statuses_by_rule = {entry["rule_id"]: entry["status"] for entry in compared["results"]}
            self.assertEqual(statuses_by_rule["IDM-003"], "verified_resolved")
            self.assertEqual(statuses_by_rule["PRO-001"], "verified_resolved")
            report = fixed / run_record.REPORT
            report.write_text(report.read_text(encoding="utf-8") + " ", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "does not match"):
                compare_runs.compare(baseline, fixed)

    def test_a_collection_timeout_recovers_the_saved_home_page(self):
        case = {"pages": CASES[0]["pages"]}
        real_run = subprocess.run

        def interrupt_after_home(command, **kwargs):
            if command[1] != pipeline.COLLECTOR or "--corroborate" in command:
                return real_run(command, **kwargs)
            workdir = command[command.index("--workdir") + 1]
            with mock.patch.object(collect, "_probe_egress", side_effect=subprocess.TimeoutExpired(command, 1)):
                collect.collect(command[command.index("--url") + 1], workdir, **FLAGS)

        with tempfile.TemporaryDirectory() as directory, Server(lambda p, _: response_for(case, p)) as site:
            work = pathlib.Path(directory)
            with mock.patch.object(pipeline.subprocess, "run", side_effect=interrupt_after_home), \
                 mock.patch.object(pipeline, "_record_stage", wraps=pipeline._record_stage) as recorded:
                self.assertEqual(pipeline.run(site.base, work, **FLAGS), 0)
            stages = [call.args[1] for call in recorded.call_args_list]
            self.assertLess(stages.index("collection"), stages.index("diagnosis"))
            record = run_record.read_json(work / "run.json")
            evidence = run_record.read_json(work / run_record.EVIDENCE)
            report = run_record.read_json(work / run_record.REPORT)
            self.assertEqual(record["status"], "partial")
            self.assertEqual(record["coverage"]["retained"], 1)
            self.assertEqual([page["url"] for page in evidence["pages"]], [site.base + "/"])
            self.assertTrue(any("collector exceeded" in item["reason"]
                                for item in report["run_context"]["degradations"]))
            self.assertNotIn("corroboration", record["stages_seconds"])
            self.assertFalse((work / "evidence" / "checkpoint.json").exists())

    def test_follow_up_prioritizes_original_pages_and_respects_new_robots_rules(self):
        original = dict(CASES[0]["pages"])
        case = {"pages": original.copy()}
        hidden = {}

        def respond(path, _):
            if path in hidden:
                return 200, "text/html", hidden[path].encode()
            return response_for(case, path)

        with Server(respond) as site, tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            baseline, ordinary, follow_up, blocked = (root / name for name in
                                                      ("baseline", "ordinary", "follow-up", "blocked"))
            flags = dict(FLAGS, max_pages=3)
            self.assertEqual(pipeline.run(site.base, baseline, **flags), 0)
            case["pages"] = {"/products/ash": "<h1>Ash chair</h1>",
                             "/products/fir": "<h1>Fir desk</h1>"}
            hidden.update({path: body.replace("noindex", "index") for path, body in original.items()})
            self.assertEqual(pipeline.run(site.base, ordinary, **flags), 0)

            result = subprocess.run(
                [sys.executable, "-B", str(ROOT / "scripts" / "run_audit.py"), "--url", site.base,
                 "--out", str(follow_up), "--recheck-from", str(baseline), "--max-pages", "3",
                 "--no-render", "--no-egress", "--allow-local"],
                capture_output=True, text=True, encoding="utf-8", timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

            def states(latest):
                return {urlsplit(row["url"]).path: row["status"]
                        for row in compare_runs.compare(baseline, latest)["pages"]}

            self.assertEqual(states(ordinary), dict.fromkeys(original, "unverified"))
            self.assertEqual(states(follow_up), dict.fromkeys(original, "verified_resolved"))
            record = run_record.read_json(follow_up / "run.json")
            self.assertEqual({urlsplit(url).path for url in record["recheck"]["urls"]}, set(original))
            self.assertEqual(record["coverage"]["retained"], 3)

            case["robots"] = "User-agent: *\nDisallow: /products/oak\n"
            site.requested.clear()
            self.assertEqual(pipeline.run(site.base, blocked, recheck_from=baseline, **flags), 0)
            self.assertNotIn("/products/oak", site.requested)
            self.assertEqual(states(blocked), {"/products/elm": "verified_resolved", "/products/oak": "unverified"})

            site.requested.clear()
            with mock.patch.object(pipeline, "_fail", wraps=pipeline._fail) as failure:
                self.assertEqual(pipeline.run(site.base, root / "different-setup", recheck_from=baseline,
                                              **dict(flags, max_pages=4)), 1)
                self.assertIn("same URL and crawl settings", failure.call_args.args[1][0])
                report_path = baseline / run_record.REPORT
                report_path.write_bytes(report_path.read_bytes() + b" ")
                self.assertEqual(pipeline.run(site.base, root / "tampered-baseline", recheck_from=baseline, **flags), 1)
                self.assertIn("does not match its saved run", failure.call_args.args[1][0])
            self.assertEqual(site.requested, [])

    def test_follow_up_reserves_frontier_capacity_for_previous_pages(self):
        old_path = "/products/retired-desk"
        case = {"pages": {"/products/current-desk": "<h1>Current desk</h1>"}}

        def respond(path, _):
            if path == old_path:
                return 200, "text/html", b"<h1>Retired desk</h1>"
            return response_for(case, path)

        with Server(respond) as site, tempfile.TemporaryDirectory() as directory:
            frontier = collect.discover.Frontier
            with mock.patch.object(collect.discover, "Frontier", side_effect=lambda origin: frontier(origin, cap=2)):
                evidence = collect.collect(site.base, directory, max_pages=2, recheck_plan={
                    "origin": site.base, "urls": [site.base + old_path],
                }, **FLAGS)
            self.assertEqual([urlsplit(page["url"]).path for page in evidence["pages"]], ["/", old_path])
            self.assertNotIn("/products/current-desk", site.requested)
