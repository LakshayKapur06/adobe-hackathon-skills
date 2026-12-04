"""Render report.json as report.md: the same audit, written for the person who fixes it.

report.json is the contract; this is a view of it. Every sentence here comes from
a field of the report, rendered in a fixed order, so the Markdown is as
deterministic as the JSON and says nothing the JSON does not. It is written for a
non-expert: problems first, in the order to act on them, each with what was seen,
why it matters, what to do, where, how, and how to tell it worked; then the
improvements that go beyond the problems; then what was checked and passed, what
could not be checked and how to make it checkable, and how the audit was run.

Observed content is rendered as text. Fields are collapsed onto one line and
Markdown and HTML syntax in them is escaped before layout is added.

Standard library only.
"""

import argparse
import json
import os
import re

PRIORITY_MEANING = {
    "P0": "fix first: it blocks a stage of being found or used",
    "P1": "fix next",
    "P2": "plan it in",
    "P3": "when convenient",
}
CATEGORY = {"discoverability": "Being found and cited by AI assistants", "engagement": "Keeping visitors who arrive"}
TEXT_ENTITIES = str.maketrans({char: "&#%d;" % ord(char) for char in "&<>\\`*_[]#~|@"})

# Plain definitions of the technical terms findings use, so a reader who is not a
# web developer can act on the report. Only terms that appear in a report are
# listed with it. The patterns match whole words, case-insensitively.
TERMS = (
    ("2xx", r"\b2xx\b", "a page that loaded successfully: the server answered with a status code from 200 to 299."),
    ("robots.txt", r"robots\.txt", "a file at the root of a site telling automated crawlers which pages they may fetch."),
    ("noindex", r"\bnoindex\b", "an instruction, in a page's robots meta tag or its X-Robots-Tag header, telling search "
                               "engines to leave the page out of their index."),
    ("nosnippet", r"\bnosnippet\b|max-snippet", "an instruction telling search engines not to quote the page's text."),
    ("X-Robots-Tag", r"X-Robots-Tag", "an HTTP header that carries the same instructions as the robots meta tag."),
    ("canonical", r"\bcanonical\b", "a tag naming the address search engines should treat as a page's main URL."),
    ("JSON-LD", r"JSON-LD", "structured data in a page's code describing the organization, a product or an article in "
                            "a form machines read directly."),
    ("sameAs", r"\bsameAs\b", "a JSON-LD property listing the organization's profiles elsewhere, such as Wikipedia or "
                              "LinkedIn, so a machine can tell which organization this is."),
    ("server response", r"server response", "the HTML a site sends before any JavaScript runs. Many crawlers and AI "
                                             "fetchers read only this."),
    ("rendered", r"\brender(ed|ing)?\b", "what a page contains after a browser has run its JavaScript."),
    ("user agent", r"user[- ]agent", "the name a client sends with each request; crawlers identify themselves with names "
                                     "such as GPTBot or PerplexityBot."),
    ("sitemap", r"\bsitemaps?\b", "a file listing a site's pages for crawlers."),
    ("time to first byte", r"time to first byte", "how long the server takes to start sending a page."),
)


def _line(text):
    escaped = " ".join(str(text).split()).translate(TEXT_ENTITIES)
    # Prevent bare URL autolinks in Markdown dialects that support them.
    escaped = escaped.replace("://", "&#58;//")
    return re.sub(r"\b(www)\.", r"\1&#46;", escaped, flags=re.IGNORECASE)


def _count(n, singular, plural):
    return "%d %s" % (n, singular if n == 1 else plural)


def _finding(number, finding):
    action = finding["suggested_action"]
    out = ["### %d. %s" % (number, _line(finding["title"])), "",
           "**%s** · priority **%s** (%s) · %s · confidence %s · effort %s" % (
               finding["severity"].capitalize(), action["priority"], PRIORITY_MEANING[action["priority"]],
               CATEGORY[finding["category"]], finding["confidence"], action["effort"]), ""]
    for condition in finding.get("conditional_on", []):
        out += ["> **Fix %s first.** %s" % (_line(condition["rule_id"]), _line(condition["reason"])), ""]
    out += ["- **What we saw:** %s" % _line(finding["evidence"]),
            "- **Why it matters:** %s" % _line(action["why"]),
            "- **What improves:** %s" % _line(action["mechanism"]),
            "- **What to do:** %s" % _line(action["what"]),
            "- **Where:** %s" % _line(action["where"]),
            "- **How:** %s" % _line(action["how"]),
            "- **How you will know it worked:** %s" % _line(action["success_criteria"])]
    urls = sorted({ref["url"] for ref in finding["evidence_refs"]})
    shown = ", ".join(_line(url) for url in urls[:5]) + (" and %d more" % (len(urls) - 5) if len(urls) > 5 else "")
    scope = finding["scope"]
    counted = (" (%s of %s examined)" % (scope["pages_affected"], scope["pages_examined"])
               if scope["pages_examined"] else "")
    out += ["- **Pages behind this:** %s%s · rule %s" % (shown, counted, _line(finding["rule_id"])), ""]
    return out


def render(report):
    summary = report["summary"]
    run = report["run_context"]
    problems = [f for f in report["findings"] if f["status"] != "proactive"]
    proactive = [f for f in report["findings"] if f["status"] == "proactive"]
    capabilities = run["capabilities"]
    out = ["# AI-readiness audit: %s" % _line(report["site"]), "",
           "Audited %s. %d of %d discovered pages sampled; %s; %s; %s seconds." % (
               _line(report["audited_at"]), run["crawl"]["fetched"], run["crawl"]["discovered"],
               "a browser rendered pages" if capabilities["js_render"] else "no browser was available",
               "off-site sources were consulted" if run["corroboration"]["attempted"] else "no off-site sources were consulted",
               run["elapsed_s"]), "",
           ]
    if not run["crawl"]["fetched"]:
        causes = "; ".join(_line(d["reason"]) for d in run["degradations"] if d["what"] in ("crawl", "robots"))
        out += ["> **This site could not be audited from here.** No page was fetched%s. Nothing below is a verdict "
                "on the site: every check that needed its pages is listed as not assessed. Re-run when the site "
                "answers this client and its robots.txt admits the audit." % ((": " + causes) if causes else ""), ""]
    out += ["## At a glance", "",
           "- **%s found:** %d critical, %d high, %d medium, %d low." % (
               _count(summary["total_findings"], "problem", "problems"), summary["critical"], summary["high"],
               summary["medium"], summary["low"]),
           "- **%s** that %s beyond the problems." % (_count(summary["proactive"], "suggested improvement",
                                                            "suggested improvements"),
                                                     "goes" if summary["proactive"] == 1 else "go"),
           "- **%s passed**, and **%s** on this run (listed at the end, with what would make them checkable)." % (
               _count(len(report["checks_passed"]), "check", "checks"),
               _count(len(report["not_assessed"]), "could not be assessed", "could not be assessed")), ""]
    if run["degradations"]:
        out += ["This run had limits that narrow what it could see: %s." % "; ".join(
            "%s: %s" % (_line(d["what"]), _line(d["reason"])) for d in run["degradations"]), ""]
    out += ["## Problems, in the order to fix them", ""]
    if problems:
        for number, finding in enumerate(problems, start=1):
            out += _finding(number, finding)
    else:
        out += ["No problem was found by any check that could run. That is a statement about the checks listed "
                "below, not about checks this run could not make.", ""]
    out += ["## Suggested improvements beyond the problems", ""]
    if proactive:
        for number, finding in enumerate(proactive, start=1):
            out += _finding(number, finding)
    else:
        out += ["None for this site.", ""]
    out += ["## Checks that passed", ""]
    out += ["- **%s:** %s" % (_line(c["rule_id"]), _line(c["summary"])) for c in report["checks_passed"]] or ["None."]
    out += ["", "## What could not be checked, and how to make it checkable", ""]
    out += ["- **%s:** %s. *To enable:* %s" % (_line(n["rule_id"]), _line(n["reason"]), _line(n["enable_hint"]))
            for n in report["not_assessed"]] or ["Everything was checked."]
    body = "\n".join(out)
    used = [(term, meaning) for term, pattern, meaning in TERMS if re.search(pattern, body, re.I)]
    if used:
        out += ["", "## Terms used in this report", ""]
        out += ["- **%s:** %s" % (term, meaning) for term, meaning in used]
    out += ["", "## How this audit was run", "",
            "- Collection policy: the HTTP collector uses GET and checks robots.txt before requesting content. "
            "Browser rendering is restricted to trusted local fixtures.",
            "- Sampling: %s; %s." % (_line(run["sampling"]["strategy"]), ", ".join(
                "%s %d of %d" % (_line(s["page_type"]), s["sampled"], s["discovered"]) for s in run["sampling"]["strata"])
                or "no pages"),
            "- Off-site coverage: %s, over %d enumerable sources. This is not a search of the whole web." % (
                _line(run["corroboration"]["method"]), run["corroboration"]["frontier_size"]),
            "- Severity is computed from what was observed (whether a stage is blocked, how widely, and how "
            "central the content is), capped by confidence; it is never assigned by hand.", ""]
    return "\n".join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Render report.json as a readable report.md.")
    parser.add_argument("--report", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    with open(args.report, encoding="utf-8") as handle:
        report = json.load(handle)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(render(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
