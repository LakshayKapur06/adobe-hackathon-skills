"""Direct evidence of a change. A missing record always leaves the result unknown."""

import re
import statistics
from urllib.parse import urlsplit

HTML_TYPES = {"text/html", "application/xhtml+xml"}

SKILLS = {
    "ACC": "access-and-indexability", "IDM": "identity-and-markup",
    "RND": "render-and-extraction", "FRC": "freshness-and-corroboration",
    "ANS": "answerability", "ARR": "arrival-and-engagement", "PRO": "audit-orchestrator",
}

MANUAL = {
    "ACC-006": "real crawler access needs independently verified server or CDN logs",
    "IDM-004": "the current price evidence cannot verify a visible price for the same product variant and currency",
    "PRO-002": "running the suggested assistant prompt panel needs separately collected answers",
    "PRO-003": "the audit cannot independently confirm that a profile belongs to the organization",
}

PAGE_RULES = {
    "ACC-003", "ACC-004", "ACC-005", "ACC-007", "IDM-001", "IDM-002", "IDM-003",
    "RND-001", "RND-002", "RND-003", "ANS-001", "FRC-001", "PRO-004",
}
ROBOTS_RULES = {"ACC-001", "ACC-002", "ACC-008"}
SUPPORTED = PAGE_RULES | ROBOTS_RULES | {"ACC-009", "ARR-001", "FRC-002", "PRO-001"}


def state(present, location, **facts):
    return {"present": present, "location": location, **facts}


def ok(status):
    return isinstance(status, int) and 200 <= status <= 299


def error_status(status):
    return status in (404, 410) or isinstance(status, int) and 500 <= status <= 599


def page_identity(page):
    return [page["final_url"], page["page_type"], page["lang"]]


def page_observation(audit, rule, url):
    if url not in audit.pages:
        return None
    position, page = audit.pages[url]
    location = audit.location("pages/%d" % position)
    status = page["status"]
    if rule == "ACC-007":
        # An advertised URL may be repaired by redirecting to a working page.
        present = True if error_status(status) else False if status == 200 and page["raw"]["bytes"] > 0 else None
        return state(present, location, status=status, final_url=page["final_url"])
    mime = (page["content_type"] or "").split(";", 1)[0].strip().lower()
    if status != 200 or mime not in HTML_TYPES or any(u in audit.truncated for u in (url, page["final_url"])):
        return state(None, location, status=status, final_url=page["final_url"])
    present, facts = page_signal(audit, rule, page)
    return state(present, location, identity=page_identity(page), status=status, **facts)


def page_signal(audit, rule, page):
    url = page["url"]
    if rule in ("ACC-003", "ACC-004"):
        row = audit.indexing.get(url, {})
        eligible, field = ("eligible", "directives") if rule == "ACC-003" else ("snippet_eligible", "snippet_directives")
        tokens = row.get(field)
        return (bool(tokens) if row.get(eligible) and tokens is not None else None, {"directives": tokens})
    if rule == "ACC-005":
        canonical = page["canonical"]
        if page["canonical_self"]:
            return False, {"canonical": canonical}
        domain = audit.evidence["site"]["registrable_domain"] or ""
        target = urlsplit(canonical or "")
        root = bool(domain and target.hostname and
                    (target.hostname == domain or target.hostname.endswith("." + domain)) and
                    (target.path or "/") == "/")
        return (True if root else None), {"canonical": canonical}
    if rule in ("IDM-001", "IDM-002"):
        identity = audit.identity.get(url, {})
        proof = {}
        if rule == "IDM-001":
            found = identity.get("organization")
            present = None if page["page_type"] != "home" or page["microdata_or_rdfa"] or found is None else not found
            if present:
                for about_url, (index, about) in audit.pages.items():
                    if (about["page_type"] == "about" and about_url not in audit.truncated
                            and about["final_url"] not in audit.truncated
                            and audit.identity.get(about_url, {}).get("organization")):
                        present = False
                        proof["organization_source"] = audit.location("pages/%d" % index)
                        break
        else:
            present = identity.get("invalid_same_as")
        return present, {"organization": identity.get("organization"),
                         "same_as_declared": identity.get("same_as_declared"), **proof}
    if rule == "IDM-003":
        nodes = page["jsonld"]
        failures = sum(not n["valid"] and not any(n.get("types", [n["type"]])) and not n["fields_present"]
                       for n in nodes)
        present = True if failures else False if any(n["valid"] for n in nodes) else None
        return present, {"jsonld_nodes": len(nodes), "parse_failures": failures}
    if rule.startswith("RND-"):
        return render_signal(audit, rule, page)
    if rule == "ANS-001":
        words, headings = page["text"]["word_count"], len(page["raw"]["headings"])
        news = {"NewsArticle", "ReportageNewsArticle", "LiveBlogPosting"}
        eligible = words >= 1500 and page["page_type"] in ("article", "doc") and not any(
            t in news for node in page["jsonld"] for t in node.get("types", [node["type"]])
        )
        return (headings < 3 if eligible else None), {"words": words, "headings": headings}
    dates = page["dates"]
    visible = bool(dates["visible_dates"])
    structured = bool(dates["schema_date_published"] or dates["schema_date_modified"])
    language = re.split(r"[-_]", (page["lang"] or "").strip().lower())[0]
    present = None
    if page["page_type"] == "article" and (page["page_type_confidence"] or 0) >= 0.8 and language in ("", "en"):
        if visible and structured:
            present = False
        elif not structured and (visible if rule == "PRO-004" else not visible):
            present = True
    return present, {"dates": dates}


def render_signal(audit, rule, page):
    rendered = audit.rendering.get(page["url"], {})
    if rule == "RND-002":
        available = rendered.get("raw_text_available")
        return (not available if available is not None else None), {"raw_text_available": available}
    renderer = audit.evidence["run_context"]["capabilities"]["renderer"]
    if not renderer or not page["rendered"]["available"]:
        return None, {}
    facts = {"renderer": renderer, **rendered}
    if rule == "RND-001":
        dependent = rendered.get("js_dependent")
        present = True if dependent else False if (
            dependent is False and rendered["raw_text_available"] and rendered["has_rendered_content"]
        ) else None
        return present, facts
    if (rendered.get("rendered_price") is True and "server_price" in rendered and
            not rendered.get("unverified_price_markup")):
        return not rendered["server_price"], facts
    return None, facts


def robots_observation(audit, rule, url, agent):
    robots = audit.evidence["robots"]
    if robots["url"] != url or robots["status"] is None:
        return None
    status = robots["status"]
    healthy = status == 404 or ok(status) and robots["parse_ok"]
    if rule == "ACC-002":
        present = True if status == 429 or status >= 500 else False if healthy else None
        return state(present, audit.location("robots"), status=status)
    verdict = robots["ai_agents"].get(agent) if robots["parse_ok"] else None
    present = True if verdict == "disallowed" else False if healthy and (status == 404 or verdict == "allowed") else None
    return state(present, audit.location("robots"), agent=agent, verdict=verdict, status=status)


def sitemap_observation(audit, url):
    robots = audit.evidence["robots"]
    if not robots["parse_ok"] or url not in robots["sitemaps"]:
        return None
    for i, sitemap in enumerate(audit.evidence["sitemaps"]):
        if sitemap["url"] != url:
            continue
        status = sitemap["status"]
        incomplete = any(e["url"] == url and "truncat" in e["message"].lower() for e in audit.evidence["errors"])
        present = (True if error_status(status) or (ok(status) and not sitemap["parse_ok"])
                   else False if ok(status) and sitemap["parse_ok"] and not incomplete else None)
        return state(present, audit.location("sitemaps/%d" % i), sitemap=sitemap)
    return None


def wikidata_observation(audit, url):
    external = audit.evidence["external"]
    claims = {c["id"]: c for c in audit.evidence["canonical_claims"] if c["kind"] == "founded_year"
              and c["first_party_confidence"] in ("medium", "high") and c["entity_ambiguity"] != "high"}
    matches = [hit for hit in external["hits"]
               if hit["origin"] == "wikidata.org" and hit["url"] == url and hit["claim_id"] in claims]
    if not audit.evidence["run_context"]["capabilities"]["egress"] or not external["attempted"] or external["truncated"] or not matches:
        return None
    return state(any(not h["matches_current"] for h in matches), audit.location("external/hits"),
                 years=[{"site": claims[h["claim_id"]]["value_normalized"], "record": h["asserted_value"]}
                        for h in matches])


def latency_observation(audit):
    pages = [(url, page) for url, (_, page) in audit.pages.items()
             if ok(page["status"]) and page["timing"]["ttfb_ms"] is not None]
    if len(pages) < 5 or any(p["timing"]["connect_ms"] is None for _, p in pages):
        return None
    median = statistics.median(p["timing"]["ttfb_ms"] - p["timing"]["connect_ms"] for _, p in pages)
    cohort = [[url, *page_identity(p)] for url, p in sorted(pages)]
    return state(median > 1800, audit.location("pages"), median_server_ms=median, cohort=cohort)


def llms_observation(audit):
    for i, item in enumerate(audit.evidence["well_known"]):
        if item["path"] == "/llms.txt" and item["status"] is not None:
            present = False if item["present"] and item["status"] == 200 else (
                True if item["status"] in (200, 404, 410) and not item["present"] else None)
            return state(present, audit.location("well_known/%d" % i), observation=item)
    return None


def observation(audit, rule, url, agent):
    if rule in PAGE_RULES:
        return page_observation(audit, rule, url)
    if rule in ROBOTS_RULES:
        return robots_observation(audit, rule, url, agent)
    if rule == "ACC-009":
        return sitemap_observation(audit, url)
    if rule == "FRC-002":
        return wikidata_observation(audit, url)
    if rule == "ARR-001":
        return latency_observation(audit)
    if rule == "PRO-001":
        return llms_observation(audit)
    return None
