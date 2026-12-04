"""The audit pipeline: observe, validate, diagnose, assemble, validate, write.

This is the entrypoint's Procedure (../SKILL.md, steps 2 to 8) as code. It is
the only thing that composes the other skills, and it composes them through
files: the collector writes evidence/, each diagnostic writes one file in
findings/, and this script turns those into report.json.

An invalid evidence bundle stops the run before any diagnostic reads it, and an
invalid report is never written. A diagnostic that has no rules yet is recorded
as a degradation, so an empty findings array can never be read as a clean site.

Standard library only.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
sys.path.insert(0, HERE)

import assemble_report  # noqa: E402
from comparison_checks import PAGE_RULES  # noqa: E402
import render_report  # noqa: E402
import run_record  # noqa: E402
from jsonschema_lite import Validator  # noqa: E402

SCHEMAS = os.path.join(ROOT, "schemas")
COLLECTOR = os.path.join(ROOT, "skills", "site-evidence-collector", "scripts", "collect.py")
PROMOTER = os.path.join(ROOT, "skills", "identity-and-markup", "scripts", "promote.py")
GLOBAL_DEADLINE_S = 300
DIAGNOSIS_RESERVE_S = 25       # the diagnosis-and-synthesis stage budget, CONTRACTS section 4


def rule_ids(skill):
    """The rule ids a diagnostic defines, read from its own rules.md."""
    path = os.path.join(ROOT, "skills", skill, "references", "rules.md")
    with open(path, encoding="utf-8") as handle:
        return re.findall(r"^### ([A-Z]{3}-\d{3}) ", handle.read(), re.M)


def _registry():
    registry = {}
    for name in ("evidence.schema.json", "finding.schema.json", "report.schema.json"):
        with open(os.path.join(SCHEMAS, name), encoding="utf-8") as handle:
            registry[name] = json.load(handle)
    return registry


def _validate(instance, schema_name, registry):
    return Validator(registry[schema_name], registry).errors(instance)


def _fail(message, details=()):
    sys.stderr.write("audit-orchestrator: %s\n" % message)
    for line in list(details)[:20]:
        sys.stderr.write("  %s\n" % line)
    return 1


def _diagnostic_output(doc, skill, expected, registry):
    """Check shape, ownership and coverage before accepting a producer's output."""
    keys = ("findings", "not_assessed", "checks_passed")
    if not isinstance(doc, dict) or set(doc) != set(keys):
        raise ValueError("invalid diagnostic envelope")
    outcomes = {}
    report_fields = registry["report.schema.json"]["properties"]
    for key in keys:
        if not isinstance(doc[key], list):
            raise ValueError("diagnostic outputs must be arrays")
        if key != "findings" and Validator(report_fields[key], registry).errors(doc[key]):
            raise ValueError("invalid diagnostic outcome")
        for item in doc[key]:
            if not isinstance(item, dict):
                raise ValueError("invalid diagnostic item")
            rule = item.get("rule_id")
            if not isinstance(rule, str) or rule not in expected or (
                    rule in outcomes and (key != "findings" or outcomes[rule] != key)):
                raise ValueError("unexpected or conflicting diagnostic outcome")
            if key == "findings":
                if item.get("skill") != skill or item.get("status") not in ("found", "risk", "proactive"):
                    raise ValueError("invalid finding owner or status")
                action = item.get("suggested_action")
                if "severity" in item or not isinstance(action, dict) or "priority" in action:
                    raise ValueError("diagnostic cannot assign derived fields")
                candidate = dict(item, suggested_action=dict(action))
                try:
                    assemble_report.sev_mod.derive(candidate)
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError("invalid finding inputs") from exc
                if _validate(candidate, "finding.schema.json", registry):
                    raise ValueError("invalid diagnostic finding")
            outcomes[rule] = key
    if set(outcomes) != set(expected):
        raise ValueError("diagnostic omitted expected rule outcomes")


def _atomic_write(path, contents):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", delete=False,
                                     dir=os.path.dirname(path)) as handle:
        temporary = handle.name
    try:
        with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(contents)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _save_json(path, data):
    _atomic_write(path, json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


def _record_stage(record, name, started):
    record["stages_seconds"][name] = round(time.monotonic() - started, 3)


def _recover_collection(workdir, evidence_path, registry):
    """Restore one atomically saved checkpoint, or keep the complete snapshot."""
    checkpoint = os.path.join(workdir, "evidence", "checkpoint.json")
    collection_path = os.path.join(workdir, run_record.COLLECTION)
    if os.path.isfile(evidence_path) and os.path.isfile(collection_path):
        evidence = run_record.read_json(evidence_path)
    elif os.path.isfile(checkpoint):
        snapshot = run_record.read_json(checkpoint)
        evidence = snapshot["evidence"]
        if _validate(evidence, "evidence.schema.json", registry):
            return False
        collection = snapshot["collection"]
        if collection["sampling_end"] is None:
            collection["sampling_end"] = "collector_timeout"
        _save_json(collection_path, collection)
    else:
        return False
    if _validate(evidence, "evidence.schema.json", registry):
        return False
    evidence["run_context"]["degradations"].append({
        "what": "crawl", "reason": "collector exceeded its time budget",
        "impact": "the report uses only the observations that were saved",
    })
    _save_json(evidence_path, evidence)
    if os.path.isfile(checkpoint):
        os.unlink(checkpoint)
    return True


def _recheck_plan(directory, record, registry):
    baseline = run_record.read_json(os.path.join(directory, "run.json"))
    if (baseline["version"] != run_record.VERSION or baseline["mode"] != "live"
            or baseline["status"] != "complete"):
        raise ValueError("the baseline must be a complete live audit")
    if baseline["settings"] != record["settings"]:
        raise ValueError("the baseline must use the same URL and crawl settings")
    if baseline["revisions"]["collector"] != record["revisions"]["collector"]:
        raise ValueError("the baseline must use the same collector revision")
    evidence = run_record.read_artifact(directory, baseline, run_record.EVIDENCE)
    report = run_record.read_artifact(directory, baseline, run_record.REPORT)
    for schema, data in (("evidence.schema.json", evidence), ("report.schema.json", report)):
        errors = _validate(data, schema, registry)
        if errors:
            raise ValueError("%s: %s" % (schema, errors[0]))
    site = evidence["site"]
    if site["input"] != record["settings"]["url"] or not site["resolved_origin"]:
        raise ValueError("the baseline must establish the audited site's origin")
    observed = {page["url"] for page in evidence["pages"][1:]}  # the home URL is always visited first
    # Findings are already sorted by report priority. Only previously observed
    # page sources of directly comparable rules can seed the follow-up crawl.
    targets = dict.fromkeys(ref["url"] for finding in report["findings"] if finding["rule_id"] in PAGE_RULES
                            for ref in finding["evidence_refs"] if ref["url"] in observed)
    return {"origin": site["resolved_origin"], "urls": list(targets),
            "baseline_report_sha256": baseline["artifacts"][run_record.REPORT]}


def run(url, workdir, collect_only=False, no_render=False, no_egress=False, max_pages=30, evidence_file=None,
        allow_local=False, recheck_from=None):
    """Claim the output directory before doing any work, including during replay."""
    if recheck_from and (evidence_file or collect_only):
        return _fail("a follow-up crawl requires a live audit with a report")
    os.makedirs(workdir, exist_ok=True)
    marker = os.path.join(workdir, ".audit-in-progress")
    try:
        with open(marker, "x", encoding="utf-8"):
            pass
    except FileExistsError:
        return _fail("output directory is already in use; choose a fresh directory")
    try:
        allowed = {".audit-in-progress"}
        if evidence_file and os.path.realpath(os.path.dirname(evidence_file)) == os.path.realpath(
                os.path.join(workdir, "evidence")):
            allowed.add("evidence")
        if set(os.listdir(workdir)) - allowed:
            return _fail("output directory is already in use; choose a fresh directory")
        started = time.monotonic()
        record = {
            "version": run_record.VERSION, "mode": "replay" if evidence_file else "live",
            "status": "failed", "revisions": run_record.revisions(ROOT),
            "settings": None if evidence_file else {
                "url": url, "max_pages": max_pages, "no_render": no_render,
                "no_egress": no_egress, "allow_local": allow_local,
            },
            "stages_seconds": {},
        }
        status = _run(url, workdir, collect_only, no_render, no_egress, max_pages, evidence_file, allow_local,
                      record, started, recheck_from)
        if status == 0 and record["status"] != "partial":
            record["status"] = "complete"
        _record_stage(record, "total", started)
        source = evidence_file or os.path.join(workdir, run_record.EVIDENCE)
        record["artifacts"], record["coverage"] = run_record.describe(workdir, source if status == 0 else None)
        collection_path = os.path.join(workdir, run_record.COLLECTION)
        if not evidence_file and os.path.isfile(collection_path):
            collection = run_record.read_json(collection_path)
            record["collection_stages_seconds"] = collection["stages_seconds"]
            record["coverage"]["sampling_end"] = collection["sampling_end"]
            counts = record["coverage"].setdefault("attempt_outcomes", {})
            for page in collection["page_attempts"]:
                outcome = page["outcome"]
                counts[outcome] = counts.get(outcome, 0) + 1
        _save_json(os.path.join(workdir, "run.json"), record)
        return status
    finally:
        os.unlink(marker)


def _run(url, workdir, collect_only, no_render, no_egress, max_pages, evidence_file, allow_local, record, started,
         recheck_from):
    registry = _registry()
    os.makedirs(workdir, exist_ok=True)

    if evidence_file:
        # Observation already happened elsewhere: a previous run, or a host whose
        # sandbox cannot reach the network, whose agent fetched the pages with its
        # own tools and wrote the bundle. Everything after observation is the same,
        # and the bundle is validated before any diagnostic reads it.
        return _diagnose_and_report(evidence_file, workdir, started, registry, record=record)

    command = [sys.executable, COLLECTOR, "--url", url, "--workdir", workdir, "--max-pages", str(max_pages)]
    if no_render:
        command.append("--no-render")
    if no_egress:
        command.append("--no-egress")
    if allow_local:
        command.append("--allow-local")
    collector_input = {}
    if recheck_from:
        try:
            record["recheck"] = _recheck_plan(recheck_from, record, registry)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            return _fail("cannot use the baseline for a follow-up crawl", [str(exc)])
        command.append("--recheck-plan")
        collector_input["input"] = json.dumps(record["recheck"]).encode("utf-8")
    evidence_path = os.path.join(workdir, run_record.EVIDENCE)
    stage_started = time.monotonic()
    try:
        collected = subprocess.run(command, timeout=GLOBAL_DEADLINE_S - DIAGNOSIS_RESERVE_S, **collector_input)
    except subprocess.TimeoutExpired:
        collected = None
    finally:
        _record_stage(record, "collection", stage_started)
    if collected is None:
        if not _recover_collection(workdir, evidence_path, registry):
            return _fail("the collector exceeded its time budget before saving a valid checkpoint")
        record["status"] = "partial"
        if collect_only:
            return 0
        return _diagnose_and_report(evidence_path, workdir, started, registry, record=record)
    if collected.returncode != 0:
        return _fail("the collector failed with exit status %d" % collected.returncode)

    with open(evidence_path, encoding="utf-8") as handle:
        evidence = json.load(handle)
    problems = _validate(evidence, "evidence.schema.json", registry)
    if problems:
        return _fail("the evidence bundle is not schema-valid; no diagnostic will read it", problems)
    # -- pass 2 -----------------------------------------------------------------
    # D9's split, sequenced here because it is the only place that may compose
    # skills: the collector observed candidate strings, identity decides which
    # of them the site is actually asserting, and only then is there anything
    # worth asking the world about. The collector stays the single writer of
    # evidence.json; identity hands it a sidecar.
    claims_path = os.path.join(workdir, "evidence", "canonical_claims.json")
    remaining = GLOBAL_DEADLINE_S - DIAGNOSIS_RESERVE_S - (time.monotonic() - started)
    extra = []
    if remaining > 5:
        try:
            stage_started = time.monotonic()
            subprocess.run([sys.executable, PROMOTER, "--evidence", evidence_path,
                            "--out", claims_path], timeout=remaining, check=True)
            _record_stage(record, "claim_promotion", stage_started)
            remaining = GLOBAL_DEADLINE_S - DIAGNOSIS_RESERVE_S - (time.monotonic() - started)
            if remaining > 0:
                stage_started = time.monotonic()
                try:
                    subprocess.run([sys.executable, COLLECTOR, "--corroborate", "--workdir", workdir]
                                   + (["--no-egress"] if no_egress else []), timeout=remaining, check=True)
                finally:
                    _record_stage(record, "corroboration", stage_started)
            else:
                raise subprocess.TimeoutExpired(COLLECTOR, 0)
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
            # Pass 2 is corroboration, not observation. Losing it costs breadth
            # and must never cost the run: pass 1 already stands on its own.
            sys.stderr.write("audit-orchestrator: pass 2 did not complete (%s)\n" % exc)
            extra.append({"what": "external", "reason": "corroboration did not complete",
                          "impact": "first-pass evidence remains available for diagnosis"})
        with open(evidence_path, encoding="utf-8") as handle:
            evidence = json.load(handle)
        problems = _validate(evidence, "evidence.schema.json", registry)
        if problems:
            return _fail("the evidence bundle is not schema-valid after pass 2", problems)

    else:
        extra.append({"what": "external", "reason": "insufficient time left for corroboration",
                      "impact": "first-pass evidence remains available for diagnosis"})
    if collect_only:
        return 0
    return _diagnose_and_report(evidence_path, workdir, started, registry, extra, record)


def _diagnose_and_report(evidence_path, workdir, started, registry, stage_degradations=(), record=None):
    """Diagnose a validated bundle, arbitrate, and write the report."""
    if not os.path.isfile(evidence_path):
        return _fail("no evidence bundle at %s" % evidence_path)
    with open(evidence_path, encoding="utf-8") as handle:
        evidence = json.load(handle)
    problems = _validate(evidence, "evidence.schema.json", registry)
    if problems:
        return _fail("the evidence bundle is not schema-valid; no diagnostic will read it", problems)
    # Each diagnostic resolves the bundle's text sidecars from the bundle's own
    # location, so a bundle produced elsewhere needs nothing else from this run.
    findings_dir = os.path.join(workdir, "findings")
    os.makedirs(findings_dir, exist_ok=True)
    failed = []
    extra = list(stage_degradations)
    diagnosis_started = time.monotonic()
    for skill in assemble_report.DIAGNOSTIC_SKILLS:
        script = os.path.join(ROOT, "skills", skill, "scripts", "diagnose.py")
        out_path = os.path.join(findings_dir, skill + ".json")
        expected = rule_ids(skill)
        remaining = GLOBAL_DEADLINE_S - (time.monotonic() - started)
        stage_started = time.monotonic()
        comparison_file = run_record.VERIFICATION.get(skill)
        comparison_path = os.path.join(workdir, comparison_file) if comparison_file else None
        try:
            if not os.path.isfile(script):
                raise FileNotFoundError(script)
            if remaining <= 0:
                raise subprocess.TimeoutExpired(script, 0)
            command = [sys.executable, script, "--evidence", evidence_path, "--out", out_path]
            if comparison_path:
                command += ["--comparison-evidence", comparison_path]
            subprocess.run(command, timeout=remaining, check=True)
            with open(out_path, encoding="utf-8") as handle:
                _diagnostic_output(json.load(handle), skill, expected, registry)
            if skill == "render-and-extraction" and os.path.isfile(comparison_path):
                observations = run_record.read_json(comparison_path)
                affected = [item["url"] for item in observations if item.get("sidecar_issues")]
                if affected:
                    extra.append({"what": "text evidence",
                                  "reason": "saved text could not be verified on %d sampled page(s), including %s"
                                            % (len(affected), ", ".join(affected[:3])),
                                  "impact": "checks that need the affected text cannot use it; details are in "
                                            + comparison_file})
        except (subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError, ValueError) as exc:
            # One diagnostic failing must not cost the other five their report
            # (CONTRACTS section 4: never fail the whole run). Its rules are
            # reported as not assessed, by id, so nothing reads as a pass.
            failed.append((skill, exc))
            if os.path.exists(out_path):
                os.remove(out_path)
            if comparison_path and os.path.exists(comparison_path):
                os.remove(comparison_path)
        finally:
            if record is not None:
                _record_stage(record, "diagnose:" + skill, stage_started)

    if record is not None:
        _record_stage(record, "diagnosis", diagnosis_started)
    stage_started = time.monotonic()

    failed_not_assessed = []
    for skill, exc in failed:
        reason = ("budget_exhausted" if isinstance(exc, subprocess.TimeoutExpired)
                  else "the %s diagnostic did not complete (%s)" % (skill, type(exc).__name__))
        extra.append({"what": "diagnosis", "reason": "%s: %s" % (skill, reason),
                      "impact": "every %s rule is reported as not assessed" % skill})
        for rule_id in rule_ids(skill):
            failed_not_assessed.append({"rule_id": rule_id, "reason": reason,
                                        "enable_hint": "re-run the audit; if it recurs, run skills/%s/scripts/"
                                                       "diagnose.py directly to see the error" % skill})
    findings, not_assessed, checks_passed = assemble_report.read_findings(findings_dir)
    report = assemble_report.assemble(evidence, findings, not_assessed + failed_not_assessed, checks_passed, extra)
    problems = _validate(report, "report.schema.json", registry)
    if problems:
        return _fail("the assembled report is not schema-valid; nothing was written", problems)
    # Publish the canonical report last so it signals that both views are ready.
    _atomic_write(os.path.join(workdir, "report.md"), render_report.render(report))
    _save_json(os.path.join(workdir, "report.json"), report)
    if record is not None:
        _record_stage(record, "assemble_report", stage_started)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run one read-only website audit end to end.")
    parser.add_argument("--url", help="the site to audit; omit only with --evidence")
    parser.add_argument("--evidence", metavar="PATH",
                        help="diagnose an evidence bundle produced earlier, or by a host whose sandbox cannot "
                             "reach the network, instead of observing the site now")
    parser.add_argument("--workdir", default="audit-run",
                        help="where every artefact is written (default: ./audit-run)")
    parser.add_argument("--collect-only", action="store_true")
    parser.add_argument("--no-render", action="store_true")
    parser.add_argument("--no-egress", action="store_true")
    parser.add_argument("--allow-local", action="store_true", help="allow the explicit loopback fixture origin")
    parser.add_argument("--max-pages", type=int, default=30)
    parser.add_argument("--recheck-from", metavar="RUN", help="prioritize previously flagged pages from a saved audit")
    args = parser.parse_args(argv)
    if bool(args.url) == bool(args.evidence):
        parser.error("give either --url (observe the site now) or --evidence (diagnose a bundle), not both")
    if args.evidence and args.workdir == "audit-run":
        # Default the output beside the bundle, where its sidecars already are.
        args.workdir = os.path.dirname(os.path.dirname(os.path.abspath(args.evidence)))
    return run(args.url, args.workdir, collect_only=args.collect_only, no_render=args.no_render,
               no_egress=args.no_egress, max_pages=args.max_pages, evidence_file=args.evidence,
               allow_local=args.allow_local, recheck_from=args.recheck_from)


if __name__ == "__main__":
    raise SystemExit(main())
