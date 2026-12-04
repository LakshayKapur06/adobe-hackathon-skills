# Validation

The audit tests the facts it collected and the conclusions drawn from those facts. The fixture suite covers storefronts, documentation and publishing, JavaScript shells, minimal sites, and sites with crawler restrictions. The check gate runs those fixtures beside the focused rule and schema tests.

During the original review, a person checked eleven findings from six sampled sites using saved source, rendered DOM and crawler responses. Two conclusions required rule changes. A self-declared crawler user agent alone could not establish that verified crawler traffic was blocked (ACC-006). The absence of organization markup on a documentation subdomain could not establish that the organization lacked it on the main domain (IDM-001). Both patterns have regression coverage. The sample was used for tuning and its results apply to the reviewed pages and findings.

## Release validation

A follow-up evaluation froze expected outcomes before diagnosing saved
responses from a storefront, a documentation host, and a publisher. Twelve
scored outcomes agreed with the reference, including four expected
abstentions. The rule sample contained no labeled positive findings.
Review of page types found three classification errors. Regression checks
now cover support indexes, redirected entry pages, and versioned documentation.

The positive-control suite in `tests/test_release_known_defects.py` exercises
three fresh loopback sites with known defects: unwanted indexing exclusions,
products sharing the home-page canonical, and missing or invalid article
dates. The three rules cited all six labeled affected URLs and excluded the
four controls from their findings. Those counts apply to the controlled sites.

An opt-in Playwright experiment used the collector's request policy on six
trusted loopback guides. All six exposed the delayed content. The trial
followed an allowed same-origin redirect, kept a robots-excluded path and a
second origin outside collection, and took 10.8 seconds of the 60-second
rendering budget. The shipped renderer uses the current Chromium runner
for trusted local fixtures.
