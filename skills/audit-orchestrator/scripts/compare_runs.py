"""Compare the evidence behind findings from two saved audits, entirely offline."""

import argparse
import json
import sys
from pathlib import Path

import run_record
import comparison_checks as checks
from run import ROOT, _registry, _validate


class Audit:
    def __init__(self, directory, registry):
        self.root = Path(directory).resolve()
        self.record = run_record.read_json(self.root / "run.json")
        if not isinstance(self.record, dict) or self.record.get("version") != run_record.VERSION:
            raise ValueError("unsupported run record version")
        self.evidence = self._read(run_record.EVIDENCE)
        self.report = self._read(run_record.REPORT)
        for name, data in (("evidence.schema.json", self.evidence), ("report.schema.json", self.report)):
            problems = _validate(data, name, registry)
            if problems:
                raise ValueError("%s: %s" % (self.root / name, problems[0]))
        indexing = self._read(run_record.INDEXING, optional=True)
        self.agents = indexing.get("retrieval_agents", {}) if isinstance(indexing, dict) else {}
        index_pages = indexing.get("pages") if isinstance(indexing, dict) else indexing
        self.indexing = {page["url"]: page for page in index_pages or []}
        self.identity = self._by_url("identity-and-markup")
        self.rendering = self._by_url("render-and-extraction")
        self.collection = self._read(run_record.COLLECTION, optional=True)
        self.truncated = {key for page in (self.collection or {}).get("page_attempts", []) if page["truncated"]
                          for key in (page["url"], page["final_url"])}
        self.pages = {page["url"]: (i, page) for i, page in enumerate(self.evidence["pages"])}

    def _by_url(self, skill):
        entries = self._read(run_record.VERIFICATION[skill], optional=True)
        return {item["url"]: item for item in entries or []}

    def _read(self, name, optional=False):
        return run_record.read_artifact(self.root, self.record, name, optional)

    def location(self, pointer):
        return "%s#/%s" % (self.root / run_record.EVIDENCE, pointer)

    def targets(self):
        for finding in self.report["findings"]:
            rule = finding["rule_id"]
            if rule == "ARR-001":
                yield rule, self.evidence["site"]["resolved_origin"], ""
                continue
            for ref in finding["evidence_refs"]:
                url = ref["url"]
                agents = []
                if rule in ("ACC-001", "ACC-008"):
                    verdicts = self.evidence["robots"]["ai_agents"]
                    agents = [agent for agent, named in self.agents.items()
                              if named == (rule == "ACC-008") and verdicts.get(agent) == "disallowed"]
                for agent in agents or [""]:
                    yield rule, url, agent


def run_difference(before, after):
    if any(a.record["mode"] != "live" or a.record["status"] != "complete" for a in (before, after)):
        return "both runs must be complete live audits"
    if before.record["settings"] != after.record["settings"]:
        return "crawl settings changed"
    if before.record["revisions"].get("collector") != after.record["revisions"].get("collector"):
        return "collector revision changed"
    origins = [audit.evidence["site"]["resolved_origin"] for audit in (before, after)]
    if all(origins) and origins[0] != origins[1]:
        return "resolved site origin changed"
    if before.collection is None or after.collection is None:
        return "collection records are missing"
    return None


def rule_difference(rule, before, after, revisions):
    if rule not in checks.SUPPORTED:
        return checks.MANUAL.get(rule, "this recommendation has no direct verification check")
    if rule not in checks.ROBOTS_RULES and any(
            not audit.evidence["site"]["resolved_origin"] for audit in (before, after)):
        return "a run could not establish the site origin"
    key = "ACC-003" if rule == "ACC-003" else checks.SKILLS[rule[:3]]
    version = revisions[key]
    if any(audit.record["revisions"].get(key) != version for audit in (before, after)):
        return "rule revision differs from the verification implementation"
    for audit in (before, after):
        if any(item["rule_id"] == rule and ("did not complete" in item["reason"] or
                                           item["reason"] == "budget_exhausted")
               for item in audit.report["not_assessed"]):
            return "the rule's diagnostic did not finish in at least one run"
    return None


def result(before, after, reason):
    if reason:
        return "unverified", reason
    if before is None or after is None:
        return "unverified", "the original evidence source was not observed in both runs"
    if before["present"] is None or after["present"] is None:
        return "unverified", "at least one run lacks the specific evidence needed to verify a change"
    if any(before.get(key) != after.get(key) for key in ("identity", "renderer", "cohort")):
        return "unverified", "the page identity, renderer, or timed page set changed"
    if before["present"] and after["present"]:
        return "still_present", "the same measured condition remains in the latest run"
    if before["present"] and not after["present"]:
        return "verified_resolved", "the same evidence source was checked and shows the measured condition cleared"
    if not before["present"] and after["present"]:
        return "new", "the same evidence source now shows the measured condition"
    return "unverified", "the saved observations do not establish a change"


def compare(before_dir, after_dir):
    registry = _registry()
    before, after = Audit(before_dir, registry), Audit(after_dir, registry)
    reason = run_difference(before, after)
    revisions = run_record.revisions(ROOT)
    results = []
    for rule, url, agent in sorted(set(before.targets()) | set(after.targets())):
        old = checks.observation(before, rule, url, agent)
        new = checks.observation(after, rule, url, agent)
        status, detail = result(old, new, reason or rule_difference(rule, before, after, revisions))
        results.append({"rule_id": rule, "url": url, "agent": agent or None, "status": status,
                        "reason": detail, "before": old, "after": new})
    return {"version": 2, "baseline": str(before.root), "latest": str(after.root),
            "comparable_runs": reason is None, "reason": reason, "results": results,
            "pages": [item for item in results if item["rule_id"] == "ACC-003"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Compare verifiable findings from two saved audit directories.")
    parser.add_argument("baseline")
    parser.add_argument("latest")
    parser.add_argument("--json", action="store_true", help="emit structured comparison evidence")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        result = compare(args.baseline, args.latest)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print("compare: %s" % exc, file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print("Audit comparison")
        if result["reason"]:
            print("Runs cannot verify a change: " + result["reason"])
        if not result["results"]:
            print("Neither report recorded a finding.")
        for entry in result["results"]:
            source = entry["url"] + (" (%s)" % entry["agent"] if entry["agent"] else "")
            print("%s  %s  %s  %s" % (entry["rule_id"], entry["status"].replace("_", " "), source, entry["reason"]))
            for label in ("before", "after"):
                observation = entry[label]
                if observation is not None:
                    print("  %s: %s" % (label, observation["location"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
