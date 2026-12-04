"""Versioned run metadata outside the evidence and report contracts."""

import hashlib
import json
from pathlib import Path

VERSION = 1
EVIDENCE = "evidence/evidence.json"
REPORT = "report.json"
INDEXING = "index-observations.json"
COLLECTION = "evidence/collection.json"
VERIFICATION = {
    "access-and-indexability": INDEXING,
    "identity-and-markup": "identity-observations.json",
    "render-and-extraction": "render-observations.json",
}
SAVED_ARTIFACTS = (EVIDENCE, REPORT, COLLECTION, *VERIFICATION.values())


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def digest(path):
    return sha256_bytes(path.read_bytes())


def revisions(root):
    root = Path(root)
    collector = root / "skills" / "site-evidence-collector" / "scripts"
    access = root / "skills" / "access-and-indexability"
    versions = {
        "collector": sha256_bytes("".join(digest(p) for p in sorted(collector.glob("*.py"))).encode()),
        "ACC-003": sha256_bytes((digest(access / "scripts" / "diagnose.py") +
                                digest(access / "references" / "rules.md")).encode()),
    }
    for script in (root / "skills").glob("*/scripts/diagnose.py"):
        skill = script.parent.parent
        versions[skill.name] = sha256_bytes((digest(script) + digest(skill / "references" / "rules.md")).encode())
    orchestrator = root / "skills" / "audit-orchestrator"
    versions[orchestrator.name] = sha256_bytes((digest(orchestrator / "scripts" / "proactive.py") +
                                               digest(orchestrator / "references" / "proactive.md")).encode())
    return versions


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def read_artifact(directory, record, name, optional=False):
    expected = record["artifacts"].get(name)
    if not expected and optional:
        return None
    path = Path(directory) / name
    raw = path.read_bytes()
    if not expected or sha256_bytes(raw) != expected:
        raise ValueError("artifact does not match its saved run: %s" % path)
    return json.loads(raw)


def describe(workdir, evidence_file):
    """Summarize the evidence retained by this run and identify its artifacts."""
    workdir = Path(workdir)
    artifacts = {name: digest(workdir / name) for name in SAVED_ARTIFACTS if (workdir / name).is_file()}
    if not evidence_file or not Path(evidence_file).is_file():
        return artifacts, {}
    evidence = read_json(evidence_file)
    coverage = {
        "discovered": evidence["crawl"]["discovered"], "retained": len(evidence["pages"]),
        "pages": [{"url": p["url"], "page_type": p["page_type"], "status": p["status"],
                   "rendered": p["rendered"]["available"]} for p in evidence["pages"]],
    }
    return artifacts, coverage
