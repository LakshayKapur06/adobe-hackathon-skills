"""render-and-extraction: the three rules in ../references/rules.md, as code.

Reads evidence/evidence.json and the extracted-text sidecars it names, and
writes one findings file holding ``findings``, ``not_assessed`` and
``checks_passed``. Every rule ends in exactly one of those outcomes, and a rule
that needed a rendered comparison it did not get says so rather than passing.

Each function implements the rule block of the same id; the block holds the
reasons for every number used here. ``severity`` and
``suggested_action.priority`` are never set; the orchestrator derives them.

Standard library only. No imports from any other skill.
"""

import argparse
import hashlib
import json
import os
import re
import stat
import urllib.parse

SKILL = "render-and-extraction"
SUPPORTED_SCHEMA_MAJORS = ("1", "2")

PRIMARY_TYPES = ("home", "product", "article", "doc", "about")
JS_DELTA = 0.8
JS_MIN_GAIN = 200
EMPTY_TEXT = 200
PRICE_SHARE = 0.6
PRICE_MIN_PAGES = 5
PRICE_HIGH_PAGES = 8
PRICE_TOKEN = re.compile(r"(?:₹|\$|€|£|¥|\bRs\.?|\bINR\b|\bUSD\b|\bEUR\b|\bGBP\b|\bJPY\b)\s?\d[\d,]*(?:\.\d+)?")
# A price written with the currency after the amount, as much of Europe writes it
# ("1.499,00 €", "29,95 EUR"). It counts only as evidence that the server
# response already carries a price, so it can silence the rule, never fire it.
PRICE_AFTER = re.compile(r"\d[\d.,]*\s?(?:€|£|₹|\$|\bEUR\b|\bUSD\b|\bGBP\b|\bINR\b|\bCHF\b|\bkr\b|zł)")
PRICE_FIELDS = ("offers.price", "offers.lowPrice")
SIDECAR_PATH = re.compile(r"evidence/pages/[0-9a-f]{8,64}\.txt")


def is_2xx(status):
    return isinstance(status, int) and 200 <= status <= 299


def is_html(page):
    return "html" in (page["content_type"] or "").lower()


def comparable(page):
    return is_2xx(page["status"]) and is_html(page) and page["rendered"]["available"]


def server_text(page):
    """Visible plus hidden server text: what a fetcher that ignores CSS extracts."""
    return page["raw"]["text_len"] + page["raw"]["hidden_text_len"]


def js_dependent(page):
    rendered = page["rendered"]
    rendered_len = rendered["text_len"] or 0
    return (rendered["delta_ratio"] is not None and rendered["delta_ratio"] >= JS_DELTA
            and rendered_len - page["raw"]["text_len"] >= JS_MIN_GAIN
            and server_text(page) <= (1 - JS_DELTA) * rendered_len)


def ref(page, observation):
    return {"url": page["url"], "observation": observation, "layer": page["provenance"]["layer"],
            "method": page["provenance"]["method"], "retrieved_at": page["fetched_at"]}


def plural(n, word):
    return "%d %s%s" % (n, word, "" if n == 1 else "s")


def finding(rule_id, title, evidence, action, *, confidence, impact, scope, refs, controls, exceptions, symptom):
    return {"id": "F-001", "title": title, "evidence": evidence, "suggested_action": action, "skill": SKILL,
            "rule_id": rule_id, "status": "found", "category": "discoverability", "symptom": list(symptom),
            "confidence": confidence, "impact": impact, "scope": scope, "evidence_refs": refs,
            "false_positive_controls_applied": list(controls), "exceptions_checked": list(exceptions)}


def action(summary, what, where, why, how, mechanism, success, effort):
    return {"summary": summary, "what": what, "where": where, "why": why, "how": how,
            "mechanism": mechanism, "success_criteria": success, "effort": effort}


NO_BROWSER = {"reason": "no browser was available, so no page could be rendered and compared with its server response",
              "enable_hint": "replay a bundle with approved rendered evidence, or use Chromium with a trusted loopback fixture"}


def first_segment(url):
    segments = [s for s in urllib.parse.urlsplit(url).path.split("/") if s]
    return segments[0].lower() if segments else ""


def inner_segments(url):
    """The path segments between the first and the last: a template's fixed parts."""
    segments = [s.lower() for s in urllib.parse.urlsplit(url).path.split("/") if s]
    return segments[1:-1]


def shared_path(pages):
    """The deepest directory every URL sits under, such as "/cli/", or None.

    Page types are inferred from URLs, so one client-side application can be
    filed under several types; naming the path it shares says what the fix
    covers more precisely than the type does."""
    if len(pages) < 2:
        return None
    dirs = [[part for part in urllib.parse.urlsplit(page["url"]).path.split("/") if part][:-1] for page in pages]
    common = []
    for parts in zip(*dirs):
        if len(set(parts)) != 1:
            break
        common.append(parts[0])
    return "/" + "/".join(common) + "/" if common else None


def rnd_001(evidence, workdir, out):
    pages = [p for p in evidence["pages"] if comparable(p)]
    if not evidence["run_context"]["capabilities"]["js_render"]:
        out["not_assessed"].append(dict(NO_BROWSER, rule_id="RND-001"))
        return
    if len(pages) < 2:
        out["not_assessed"].append({"rule_id": "RND-001", "reason":
                                    "only %s had both a server response and a rendered DOM to compare"
                                    % plural(len(pages), "page"),
                                    "enable_hint": "raise the render budget or sample size; pages outside the render "
                                                   "budget are fetch-only"})
        return
    dependent = [p for p in pages if js_dependent(p)]
    groups = []
    spans_site = (any(p["page_type"] == "home" for p in dependent)
                  or len({p["page_type"] for p in dependent}) >= 2)
    if len(dependent) >= 2 and len(dependent) * 2 >= len(pages) and spans_site:
        groups.append(("site", dependent, pages, None))
    else:
        # A client-side application is mounted under a path, and the URL-based
        # page-type guess can file its pages under several types (/cli/post read
        # as an article, /cli/projects/catalog as a category). So dependent pages
        # are grouped by first path segment as well as by type, under the same
        # threshold, and a page reported with its section is not reported again
        # with its type.
        covered = set()
        for segment in sorted({first_segment(p["url"]) for p in dependent} - {""}):
            in_segment = [p for p in dependent if first_segment(p["url"]) == segment]
            # Narrow to the inner segments every dependent page shares, so a
            # video template under /local/ is judged against other pages of that
            # template, not against the section's server-rendered articles.
            shared = set.intersection(*(set(inner_segments(p["url"])) for p in in_segment))
            members = [p for p in pages if first_segment(p["url"]) == segment
                       and shared <= set(inner_segments(p["url"]))]
            hit = [p for p in in_segment if p in members]
            if len(hit) >= 2 and len(hit) * 2 >= len(members):
                order = [s for s in inner_segments(in_segment[0]["url"]) if s in shared]
                label = "/%s/" % segment + ("…/%s/" % "/".join(order) if order else "")
                groups.append(("section", hit, members, label))
                covered.update(p["url"] for p in hit)
        for page_type in PRIMARY_TYPES:
            members = [p for p in pages if p["page_type"] == page_type]
            hit = [p for p in dependent if p["page_type"] == page_type and p["url"] not in covered]
            if not hit:
                continue
            if page_type == "home" or (len(hit) >= 2 and len(hit) * 2 >= len(members)):
                groups.append(("section", hit, members, shared_path(hit)))
    if not groups:
        out["passed"].append({"rule_id": "RND-001", "summary":
                              "No template depends on JavaScript for its text: %d of %s compared are "
                              "JavaScript-dependent, below the template threshold"
                              % (len(dependent), plural(len(pages), "rendered page"))})
        return
    unrendered = sum(1 for p in evidence["pages"]
                     if is_2xx(p["status"]) and is_html(p) and not p["rendered"]["available"])
    for breadth, hit, members, under in groups:
        types = sorted({p["page_type"] for p in hit})
        empty_server = all(p["raw"]["text_len"] < EMPTY_TEXT for p in hit)
        primary = any(t in PRIMARY_TYPES for t in types)
        where = "across the site" if breadth == "site" else "on %s pages" % " and ".join(types)
        if under:
            where += " under %s" % under
        out["findings"].append(finding(
            "RND-001", "Page content exists only after JavaScript runs (%s)" % (
                "site-wide" if breadth == "site" else ("pages under %s" % under if under else types[0])),
            "%d of %s compared %s are JavaScript-dependent: at least 80%% of their rendered text is missing from the "
            "server response. Examples: %s. %s"
            % (len(hit), plural(len(members), "rendered page"), where,
               "; ".join("%s (server response %d characters, rendered page %d)"
                         % (p["url"], p["raw"]["text_len"], p["rendered"]["text_len"])
                         for p in hit[:5]),
               ("%s were not rendered within budget and are not counted." % plural(unrendered, "HTML page"))
               if unrendered else "Every sampled HTML page was rendered."),
            action("Server-render, statically generate or prerender these routes so their text is in the server "
                   "response.",
                   "Put the page's substance in the server response for the templates %s." % where,
                   ("The routes under %s and the rendering configuration of the application serving them."
                    % under) if under else "The routes cited and the rendering configuration of their templates.",
                   "Text assembled in the browser does not exist for a fetcher that does not run scripts.",
                   "Enable the framework's server rendering or static generation for these routes, or put a "
                   "prerendering step in front of them serving the rendered HTML to every client alike; then "
                   "confirm with a plain fetch that headings and body text are present.",
                   "Extraction of the page's text from the fetched response.",
                   "A plain fetch with no JavaScript of every cited URL returns the main headings and body text, so "
                   "that at least a fifth of what the rendered page shows is already in the server response.", "high"),
            confidence="high" if empty_server else "medium",
            impact={"blocking": True, "breadth": breadth,
                    "content_importance": "primary" if primary else "secondary"},
            scope={"pages_affected": len(hit), "pages_examined": len(members), "page_types": types},
            refs=[ref(p, "server text %d chars, rendered %d chars, delta_ratio %.3f"
                      % (p["raw"]["text_len"], p["rendered"]["text_len"], p["rendered"]["delta_ratio"])) for p in hit],
            controls=["only 2xx HTML pages with a rendered DOM compared",
                      "server text hidden with CSS counts as present in the server response",
                      "delta_ratio >= 0.8 and >= 200 characters gained, above the measured hydrated-widget band",
                      "pages outside the render budget excluded from numerator and denominator",
                      "each comparison uses the fetched and rendered evidence for the same page"],
            exceptions=["single dependent page on a server-rendered site: template share of 50% required",
                        "dynamic rendering for crawlers: undetectable, confidence medium unless the server text is empty"],
            symptom=("invisible", "misrepresented")))


def rnd_002(evidence, workdir, out):
    pages = evidence["pages"]
    if any(comparable(p) for p in pages):
        out["not_assessed"].append({"rule_id": "RND-002", "reason":
                                    "rendered pages were available, so RND-001 made the stronger raw-versus-rendered "
                                    "comparison instead",
                                    "enable_hint": "none needed: this rule covers only runs with no rendered page"})
        return
    html = [p for p in pages if is_2xx(p["status"]) and is_html(p)]
    if not any(p["page_type"] == "home" for p in html):
        out["not_assessed"].append({"rule_id": "RND-002", "reason":
                                    "no 2xx HTML home page was observed, so the server response of the site's front "
                                    "door is unknown",
                                    "enable_hint": "the home page must answer this client with 2xx"})
        return
    thin = [p for p in html if server_text(p) < EMPTY_TEXT]
    if len(thin) < len(html):
        out["passed"].append({"rule_id": "RND-002", "summary":
                              "%d of %s carry at least %d characters of text in the server response"
                              % (len(html) - len(thin), plural(len(html), "2xx HTML page"), EMPTY_TEXT)})
        return
    soft = evidence["discovery"]["soft_404"]
    shell = bool(soft["detected"] and soft["baseline_text_hash"]
                 and all(p["raw"]["text_hash"] == soft["baseline_text_hash"] for p in html))
    collapsed = evidence["discovery"]["collapsed_duplicate_text"]
    no_browser = not evidence["run_context"]["capabilities"]["js_render"]
    out["findings"].append(finding(
        "RND-002", "The server response carries no text on any sampled page",
        "%s returned fewer than %d characters of text in the server response (%s).%s%s No page was "
        "rendered%s, so what a browser would add is not measured here; what a fetcher that does not execute "
        "JavaScript receives is observed directly."
        % ("The only 2xx HTML page sampled" if len(html) == 1 else "All %d 2xx HTML pages sampled" % len(html),
           EMPTY_TEXT,
           ", ".join("%s: %d" % (p["url"], p["raw"]["text_len"]) for p in html[:5]),
           " The site answered two paths that cannot exist with the identical response, so every URL serves one "
           "empty application shell." if shell else "",
           (" %s with identical text were collapsed before sampling." % plural(collapsed, "further URL"))
           if collapsed else "",
           " because no browser was available" if no_browser else " because every render attempt failed"),
        action("Serve the site's content in the server response rather than only through client-side scripts.",
               "Serve content in the server response instead of only through client-side scripts.",
               "The application shell served at the URLs cited.",
               "The server response is all a non-rendering fetcher ever reads.",
               "First open a cited URL in a normal browser with JavaScript disabled: if it shows a bot check or an "
               "'enable JavaScript to continue' page rather than the site's application, the empty response comes "
               "from bot protection, and the fix is to admit verified crawlers there, not to change rendering. "
               "Otherwise adopt server-side rendering or static generation for the site's routes, or place a "
               "prerendering step in front of them serving the same rendered HTML to every client; re-run this "
               "audit with a browser available to measure the gap per template.",
               "Any text at all reaching a fetcher that does not execute scripts.",
               "A plain fetch of the home page and each cited URL returns at least the page's main heading and body "
               "text in the server response.", "high"),
        confidence="high" if shell else "medium",
        impact={"blocking": True, "breadth": "site", "content_importance": "primary"},
        scope={"pages_affected": len(html), "pages_examined": len(html),
               "page_types": sorted({p["page_type"] for p in html})},
        refs=[ref(p, "server response text %d characters" % p["raw"]["text_len"]) for p in html],
        controls=["only 2xx HTML pages counted, so a refused home page cannot fire this",
                  "non-HTML resources excluded", "every page must be under the threshold, not a share",
                  "soft-404 baseline compared to establish a single shell"],
        exceptions=["a site that genuinely has no content yet: indistinguishable without rendering, confidence medium "
                    "unless a single shell answers every path"],
        symptom=("invisible",)))


def read_sidecar(workdir, layer):
    """Read one UTF-8 observation only if its file agrees with the evidence."""
    path = layer["text_path"]
    if path is None:
        return None, "no text file is recorded"
    if not SIDECAR_PATH.fullmatch(path):
        return None, "text file path is outside the bundle"
    full = os.path.join(os.path.realpath(workdir), *path.split("/"))
    if os.path.normcase(os.path.realpath(full)) != os.path.normcase(full):
        return None, "text file path is redirected"
    length = layer["text_len"]
    if length is None:
        return None, "no text length is recorded"
    try:
        info = os.stat(full)
        if not stat.S_ISREG(info.st_mode):
            return None, "text file is not a regular file"
        # One UTF-8 character occupies at most four bytes. Bound the read even
        # when an imported bundle points to a file that is larger than claimed.
        if info.st_size > length * 4:
            return None, "text length differs from the saved observation"
        with open(full, "rb") as handle:
            data = handle.read(info.st_size + 1)
        if "sha256:" + hashlib.sha256(data).hexdigest() != layer["text_hash"]:
            return None, "text hash differs from the saved observation"
        text = data.decode("utf-8")
        if len(text) != length:
            return None, "text length differs from the saved observation"
        return text, None
    except FileNotFoundError:
        return None, "text file is missing"
    except UnicodeDecodeError:
        return None, "text file is not valid UTF-8"
    except OSError:
        return None, "text file could not be read"


def structured_price(page):
    return any(f in PRICE_FIELDS for block in page["jsonld"] for f in block["fields_present"])


def server_price(text):
    return PRICE_TOKEN.search(text) or PRICE_AFTER.search(text)


def sidecar_observations(evidence, workdir):
    observations = []
    for page in evidence["pages"]:
        raw, raw_issue = read_sidecar(workdir, page["raw"])
        rendered, rendered_issue = None, None
        if page["rendered"]["available"] or page["rendered"]["text_path"] is not None:
            rendered, rendered_issue = read_sidecar(workdir, page["rendered"])
        issues = {layer: reason for layer, reason in (("raw", raw_issue), ("rendered", rendered_issue)) if reason}
        result = {"sidecar_issues": issues}
        if (not issues and comparable(page) and page["page_type"] == "product"
                and (page["page_type_confidence"] or 0) >= 0.6):
            price_match = PRICE_TOKEN.search(rendered)
            result["server_text_price"] = bool(server_price(raw))
            result["rendered_price_token"] = price_match.group(0) if price_match else None
        observations.append(result)
    return observations


def comparison_evidence(evidence, sidecars):
    observations = []
    for page, saved in zip(evidence["pages"], sidecars):
        result = {"url": page["url"]}
        if saved["sidecar_issues"]:
            result["sidecar_issues"] = saved["sidecar_issues"]
        if is_2xx(page["status"]) and is_html(page):
            result.update(raw_text_available=server_text(page) >= EMPTY_TEXT,
                          js_dependent=js_dependent(page) if comparable(page) else None,
                          has_rendered_content=(page["rendered"]["text_len"] or 0) >= EMPTY_TEXT)
        if "server_text_price" in saved:
            priced_markup = any(
                re.fullmatch(r"\d+(?:\.\d+)?", node["values"].get(field, "")) and
                re.fullmatch(r"[A-Z]{3}", node["values"].get("offers.priceCurrency", ""))
                for node in page["jsonld"] for field in PRICE_FIELDS
            )
            result["server_price"] = bool(saved["server_text_price"] or priced_markup)
            result["unverified_price_markup"] = structured_price(page) and not result["server_price"]
            result["rendered_price"] = bool(saved["rendered_price_token"])
        if len(result) == 1:
            continue
        observations.append(result)
    return observations


def rnd_003(evidence, sidecars, out):
    if not evidence["run_context"]["capabilities"]["js_render"]:
        out["not_assessed"].append(dict(NO_BROWSER, rule_id="RND-003"))
        return
    eligible = [(p, saved) for p, saved in zip(evidence["pages"], sidecars)
                if comparable(p) and p["page_type"] == "product" and (p["page_type_confidence"] or 0) >= 0.6
                and not js_dependent(p)]
    incomplete = sum(bool(saved["sidecar_issues"]) for _, saved in eligible)
    if incomplete:
        out["not_assessed"].append({"rule_id": "RND-003", "reason":
                                    "raw or rendered text could not be verified for %s"
                                    % plural(incomplete, "eligible product page"),
                                    "enable_hint": "restore the matching text files or collect fresh evidence"})
        return
    if len(eligible) < PRICE_MIN_PAGES:
        out["not_assessed"].append({"rule_id": "RND-003", "reason":
                                    "only %s met the bar (rendered, product with classifier confidence >= 0.6, not "
                                    "already JavaScript-dependent, text sidecars present); %d are needed"
                                    % (plural(len(eligible), "product page"), PRICE_MIN_PAGES),
                                    "enable_hint": "applies to sites with at least 5 sampled, rendered product pages"})
        return

    hit = []
    for page, saved in eligible:
        price = saved["rendered_price_token"]
        if not saved["server_text_price"] and price and not structured_price(page):
            hit.append((page, price))
    if len(hit) < PRICE_SHARE * len(eligible):
        out["passed"].append({"rule_id": "RND-003", "summary":
                              "Prices are present in the server response on product pages: %d of %s show a price only "
                              "after rendering, below 60%%" % (len(hit), plural(len(eligible), "eligible product page"))})
        return
    out["findings"].append(finding(
        "RND-003", "Product prices appear only after rendering",
        "Rendered %s; a price appears in the rendered text of %d and in neither the server text nor server JSON-LD "
        "of those %d. Examples: %s."
        % (plural(len(eligible), "eligible product page"), len(hit), len(hit),
           "; ".join("%s (rendered shows %s)" % (page["url"], price) for page, price in hit[:5])),
        action("Server-render the product price, or emit Offer JSON-LD with offers.price in the server response.",
               "Include the price in the server response of the product template, as visible text or Offer JSON-LD.",
               "The product page template and its price component, on the URLs cited.",
               "The server response is what a fetcher extracts, and it holds a product without a price.",
               "Render the price component on the server, or emit Product with offers.price and "
               "offers.priceCurrency in JSON-LD generated server-side.",
               "The price becomes extractable and quotable.",
               "The price appears in the server response, as text or as offers.price JSON-LD, on every cited product "
               "URL, verifiable with a plain fetch and no JavaScript.", "medium"),
        confidence="high" if len(eligible) >= PRICE_HIGH_PAGES else "medium",
        impact={"blocking": True, "breadth": "section", "content_importance": "primary"},
        scope={"pages_affected": len(hit), "pages_examined": len(eligible), "page_types": ["product"]},
        refs=[ref(page, "no price token in server text or JSON-LD; rendered text contains %s" % price)
              for page, price in hit],
        controls=["same currency-token pattern applied to both texts",
                  "pages with any price in the server text excluded",
                  "pages exposing offers.price or offers.lowPrice in server JSON-LD excluded",
                  "JavaScript-dependent pages left to RND-001", "page_type_confidence >= 0.6"],
        exceptions=["quote-on-request pricing: no price in rendered text either, so never matches",
                    "region-selected pricing: undetectable, confidence below high under 8 pages"],
        symptom=("invisible", "misrepresented")))


def diagnose(evidence, workdir, sidecars=None):
    version = str(evidence.get("schema_version", ""))
    if version.split(".")[0] not in SUPPORTED_SCHEMA_MAJORS:
        raise ValueError("unsupported evidence schema_version %r; this skill reads 1.x and 2.x" % version)
    out = {"findings": [], "not_assessed": [], "passed": []}
    if sidecars is None:
        sidecars = sidecar_observations(evidence, workdir)
    rnd_001(evidence, workdir, out)
    rnd_002(evidence, workdir, out)
    rnd_003(evidence, sidecars, out)
    for index, item in enumerate(out["findings"], start=1):
        item["id"] = "F-%03d" % index
    return {"findings": out["findings"], "not_assessed": out["not_assessed"], "checks_passed": out["passed"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run the render-and-extraction rules over an evidence bundle.")
    parser.add_argument("--evidence", required=True, help="path to evidence/evidence.json")
    parser.add_argument("--out", required=True, help="path to write findings/render-and-extraction.json")
    parser.add_argument("--comparison-evidence", help="also save observations for rendering verification")
    args = parser.parse_args(argv)
    evidence_path = os.path.abspath(args.evidence)
    workdir = os.path.dirname(os.path.dirname(evidence_path))
    with open(evidence_path, encoding="utf-8") as handle:
        evidence = json.load(handle)
    sidecars = sidecar_observations(evidence, workdir)
    result = diagnose(evidence, workdir, sidecars)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(result, handle, indent=2, sort_keys=True, ensure_ascii=False)
        handle.write("\n")
    if args.comparison_evidence:
        with open(args.comparison_evidence, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(comparison_evidence(evidence, sidecars), handle, indent=2, sort_keys=True)
            handle.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
