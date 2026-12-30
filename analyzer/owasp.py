"""
OWASP classification for findings: Mobile Top 10 (2024) and MASVS v2.

iOS checks set both labels directly. Older checks (Android static, dynamic)
still use 2016 Top 10 labels; normalize() maps those to 2024 + MASVS so every
report speaks the same taxonomy. summarize() builds the per-category table
shown in reports, including which categories the analyzer actually checks for
each input type, so "no findings" can be told apart from "not checked".
"""

from typing import Any, Dict, List, Optional, Tuple

TOP10_YEAR = 2024
TOP10 = {
    "M1": "Improper Credential Usage",
    "M2": "Inadequate Supply Chain Security",
    "M3": "Insecure Authentication/Authorization",
    "M4": "Insufficient Input/Output Validation",
    "M5": "Insecure Communication",
    "M6": "Inadequate Privacy Controls",
    "M7": "Insufficient Binary Protections",
    "M8": "Security Misconfiguration",
    "M9": "Insecure Data Storage",
    "M10": "Insufficient Cryptography",
}

MASVS = {
    "MASVS-STORAGE": "Secure storage of sensitive data",
    "MASVS-CRYPTO": "Cryptography and key management",
    "MASVS-AUTH": "Authentication and authorization",
    "MASVS-NETWORK": "Secure network communication",
    "MASVS-PLATFORM": "Secure interaction with the platform and other apps",
    "MASVS-CODE": "Code quality, dependencies, and input handling",
    "MASVS-RESILIENCE": "Resilience against reverse engineering and tampering",
    "MASVS-PRIVACY": "Privacy and data minimization",
}


def label(mid: str) -> str:
    """Full Top 10 label, e.g. label("M5") -> "M5: Insecure Communication"."""
    return f"{mid}: {TOP10[mid]}"


# 2016 Top 10 label -> (2024 category, MASVS group).
_LEGACY_2016 = {
    "M1: Improper Platform Usage": ("M8", "MASVS-PLATFORM"),
    "M2: Insecure Data Storage": ("M9", "MASVS-STORAGE"),
    "M3: Insecure Communication": ("M5", "MASVS-NETWORK"),
    "M4: Insecure Authentication": ("M3", "MASVS-AUTH"),
    "M5: Insufficient Cryptography": ("M10", "MASVS-CRYPTO"),
    "M6: Insecure Authorization": ("M3", "MASVS-PLATFORM"),
    "M7: Client Code Quality": ("M4", "MASVS-CODE"),
    "M8: Code Tampering": ("M7", "MASVS-RESILIENCE"),
    "M9: Reverse Engineering": ("M7", "MASVS-RESILIENCE"),
    "M10: Extraneous Functionality": ("M8", "MASVS-CODE"),
}

# A CWE pins the category more precisely than the old label does.
_CWE_OVERRIDES = {
    "CWE-798": ("M1", "MASVS-CRYPTO"),
    "CWE-532": ("M9", "MASVS-STORAGE"),
    "CWE-489": ("M8", "MASVS-RESILIENCE"),
    "CWE-89": ("M4", "MASVS-CODE"),
    "CWE-319": ("M5", "MASVS-NETWORK"),
    "CWE-295": ("M5", "MASVS-NETWORK"),
    "CWE-926": ("M8", "MASVS-PLATFORM"),
    "CWE-927": ("M3", "MASVS-PLATFORM"),
}

# Top 10 categories with at least one check, per analyzed input type.
COVERAGE = {
    "IPA": {"M1", "M3", "M4", "M5", "M6", "M7", "M8", "M9", "M10"},
    "XCODE": set(TOP10),
    "APK": {"M1", "M3", "M4", "M5", "M7", "M8", "M9", "M10"},
    "AAR": set(),
    "JAR": set(),
    "LIVE": {"M1", "M4", "M5", "M8", "M9", "M10"},
}

_SEVERITY_RANK = {"CRITICAL": 4, "HIGH": 3, "MEDIUM": 2, "LOW": 1, "INFO": 0}


def classify(finding: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """Return (Top 10 2024 id, MASVS group) for a finding, or None if unmapped."""
    category = finding.get("owasp_category") or ""
    masvs = finding.get("masvs")
    mid = category.split(":", 1)[0].strip()
    if masvs and mid in TOP10:
        return mid, masvs
    if finding.get("cwe") in _CWE_OVERRIDES:
        return _CWE_OVERRIDES[finding["cwe"]]
    return _LEGACY_2016.get(category)


def normalize(findings: List[Dict[str, Any]]) -> None:
    """Relabel findings in place with 2024 Top 10 and MASVS v2 categories."""
    for finding in findings:
        if finding.get("masvs"):
            continue
        mapped = classify(finding)
        if mapped is None:
            continue
        legacy = finding.get("owasp_category")
        if legacy:
            finding["owasp_2016"] = legacy
        finding["owasp_category"] = label(mapped[0])
        finding["masvs"] = mapped[1]


def summarize(findings: List[Dict[str, Any]], file_type: str) -> Dict[str, Any]:
    """Per-category status table for reports."""
    covered = COVERAGE.get(file_type, set())
    categories = []
    for mid, name in TOP10.items():
        hits = [f for f in findings if (classify(f) or ("",))[0] == mid]
        counts: Dict[str, int] = {}
        for f in hits:
            counts[f.get("severity", "INFO")] = counts.get(f.get("severity", "INFO"), 0) + 1
        actionable = [f for f in hits if f.get("severity") != "INFO"]
        if actionable:
            status = "FAIL"
        elif hits:
            status = "REVIEW"
        elif mid in covered:
            status = "PASS"
        else:
            status = "NOT CHECKED"
        worst = max(hits, key=lambda f: _SEVERITY_RANK.get(f.get("severity"), 0))["severity"] if hits else None
        categories.append({
            "id": mid, "name": name, "status": status, "findings": len(hits),
            "worst_severity": worst, "counts": counts,
            "masvs": sorted({c[1] for c in (classify(f) for f in hits) if c}),
        })
    return {"standard": f"OWASP Mobile Top 10 ({TOP10_YEAR}) + MASVS v2", "categories": categories}


def annotate(results: Dict[str, Any]) -> None:
    """Normalize labels and attach the OWASP summary to a results dict."""
    findings = results.get("findings", [])
    normalize(findings)
    results["owasp_summary"] = summarize(findings, results.get("file_type", ""))
