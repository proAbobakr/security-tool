"""
Checks shared by the IPA and Xcode project analyzers.

Both inputs describe the same app at different stages (shipped archive vs.
source tree), so Info.plist, entitlements, and secret checks are identical.
"""

import json
import plistlib
from typing import Any, Dict, List, Optional, Set

from ..dynamic.patterns import scan_text
from ..owasp import label

MAX_SECRET_FINDINGS = 50
MIN_RECOMMENDED_IOS = (16, 0)

TEXT_EXTENSIONS = {
    ".plist", ".json", ".js", ".xml", ".strings", ".txt", ".config", ".cfg",
    ".conf", ".env", ".html", ".htm", ".yaml", ".yml", ".properties", ".pem", ".ini",
}

# Secret categories precise enough to trust inside code or compiled strings;
# looser patterns (emails, card-like numbers) are too noisy there.
HIGH_CONFIDENCE_SECRET_CATEGORIES = {"AWS Access Key ID", "Google API Key", "Private Key Block", "JWT"}
SKIPPED_SECRET_CATEGORIES = {"Email Address"}

_MAX_FLATTEN_DEPTH = 32


def flatten(obj: Any, key: str = "", depth: int = 0) -> List[str]:
    """Render nested plist/JSON data as `key = value` lines."""
    if depth > _MAX_FLATTEN_DEPTH:
        return []
    if isinstance(obj, dict):
        return [line for k, v in obj.items() for line in flatten(v, str(k), depth + 1)]
    if isinstance(obj, list):
        return [line for v in obj for line in flatten(v, key, depth + 1)]
    if isinstance(obj, (bytes, bytearray)):
        return []
    return [f"{key} = {obj}" if key else str(obj)]


def parse_plist(data: bytes) -> Optional[Any]:
    try:
        return plistlib.loads(data)
    except Exception:  # untrusted input: any malformed plist is just skipped
        return None


def secret_hits(data: bytes, ext: str) -> List[Dict[str, str]]:
    """Find secrets in a config/resource file, at most one hit per category."""
    parsed = None
    if ext == ".plist":
        parsed = parse_plist(data)
    elif ext == ".json":
        try:
            parsed = json.loads(data)
        except ValueError:
            parsed = None
    # Flatten structured files to `key = value` lines so key-based secret
    # patterns match regardless of the file's quoting style.
    text = "\n".join(flatten(parsed)) if parsed is not None else data.decode("utf-8", errors="replace")

    hits, seen = [], set()
    for hit in scan_text(text):
        if hit["category"] in SKIPPED_SECRET_CATEGORIES or hit["category"] in seen:
            continue
        seen.add(hit["category"])
        hits.append(hit)
    return hits


# Apple's "required reason" API categories that must be declared, with a
# reason, in the app's privacy manifest (PrivacyInfo.xcprivacy).
REQUIRED_REASON_CATEGORIES = {
    "NSPrivacyAccessedAPICategoryUserDefaults": "UserDefaults",
    "NSPrivacyAccessedAPICategoryFileTimestamp": "file timestamps",
    "NSPrivacyAccessedAPICategorySystemBootTime": "system boot time",
    "NSPrivacyAccessedAPICategoryDiskSpace": "disk space",
    "NSPrivacyAccessedAPICategoryActiveKeyboards": "active keyboards",
}


def usage_permissions(info: Dict[str, Any]) -> List[str]:
    return sorted(str(k) for k in info if str(k).endswith("UsageDescription"))


class IOSChecks:
    """Finding collection plus the Info.plist/entitlement checks."""

    def _init_checks(self) -> None:
        self.findings: List[Dict[str, Any]] = []
        self._secret_findings = 0
        self._secret_truncated = False

    def add_finding(self, severity: str, title: str, description: str,
                    owasp_category: Optional[str] = None,
                    cwe: Optional[str] = None,
                    recommendation: Optional[str] = None,
                    masvs: Optional[str] = None):
        finding = {"severity": severity, "title": title, "description": description}
        if owasp_category:
            finding["owasp_category"] = owasp_category
        if masvs:
            finding["masvs"] = masvs
        if cwe:
            finding["cwe"] = cwe
        if recommendation:
            finding["recommendation"] = recommendation
        self.findings.append(finding)

    def add_secret(self, hit: Dict[str, str], location: str) -> None:
        if self._secret_findings >= MAX_SECRET_FINDINGS:
            self._secret_truncated = True
            return
        self._secret_findings += 1
        self.add_finding(
            hit["severity"], f"Potential Hardcoded Secret ({hit['category']})",
            f"{location}: {hit['excerpt']}",
            owasp_category=label("M1"), masvs="MASVS-CRYPTO", cwe="CWE-798",
            recommendation="Never ship secrets with the app; fetch them from a "
                           "backend or store them in the Keychain at runtime.",
        )

    def finish_secrets(self) -> None:
        if self._secret_truncated:
            self.add_finding(
                "INFO", "Additional Secret Matches Not Shown",
                f"More than {MAX_SECRET_FINDINGS} potential secrets were found; "
                f"only the first {MAX_SECRET_FINDINGS} are reported.",
            )

    def check_ats(self, info: Dict[str, Any]) -> None:
        ats = info.get("NSAppTransportSecurity")
        if not isinstance(ats, dict):
            return
        owasp, masvs = label("M5"), "MASVS-NETWORK"

        if ats.get("NSAllowsArbitraryLoads") is True:
            self.add_finding(
                "HIGH", "App Transport Security Disabled Globally",
                "NSAllowsArbitraryLoads is true, allowing cleartext HTTP and weak "
                "TLS to any domain.",
                owasp_category=owasp, masvs=masvs, cwe="CWE-319",
                recommendation="Remove NSAllowsArbitraryLoads; add narrowly scoped "
                               "NSExceptionDomains only where unavoidable.",
            )
        if ats.get("NSAllowsArbitraryLoadsInWebContent") is True:
            self.add_finding(
                "MEDIUM", "ATS Disabled for Web Content",
                "NSAllowsArbitraryLoadsInWebContent is true, so web views may load "
                "insecure content.",
                owasp_category=owasp, masvs=masvs, cwe="CWE-319",
                recommendation="Load only HTTPS content in web views.",
            )
        if ats.get("NSAllowsArbitraryLoadsForMedia") is True:
            self.add_finding(
                "LOW", "ATS Disabled for Media",
                "NSAllowsArbitraryLoadsForMedia is true, so AV media may be loaded "
                "over insecure connections.",
                owasp_category=owasp, masvs=masvs, cwe="CWE-319",
            )

        domains = ats.get("NSExceptionDomains")
        if not isinstance(domains, dict):
            return
        for domain, cfg in domains.items():
            if not isinstance(cfg, dict):
                continue
            scope = f"{domain} and its subdomains" if cfg.get("NSIncludesSubdomains") is True else str(domain)
            if (cfg.get("NSExceptionAllowsInsecureHTTPLoads") is True
                    or cfg.get("NSTemporaryExceptionAllowsInsecureHTTPLoads") is True):
                self.add_finding(
                    "MEDIUM", f"Cleartext HTTP Allowed for {domain}",
                    f"An ATS exception allows insecure HTTP loads for {scope}.",
                    owasp_category=owasp, masvs=masvs, cwe="CWE-319",
                    recommendation="Serve this domain over HTTPS and remove the exception.",
                )
            tls = cfg.get("NSExceptionMinimumTLSVersion") or cfg.get("NSTemporaryExceptionMinimumTLSVersion")
            if tls in ("TLSv1.0", "TLSv1.1"):
                self.add_finding(
                    "MEDIUM", f"Outdated TLS Version Allowed for {domain}",
                    f"The ATS exception for {scope} permits {tls}, which is deprecated.",
                    owasp_category=owasp, masvs=masvs, cwe="CWE-326",
                    recommendation="Require TLS 1.2 or later.",
                )
            if (cfg.get("NSExceptionRequiresForwardSecrecy") is False
                    or cfg.get("NSTemporaryExceptionRequiresForwardSecrecy") is False):
                self.add_finding(
                    "LOW", f"Forward Secrecy Not Required for {domain}",
                    f"The ATS exception for {scope} accepts cipher suites without "
                    f"forward secrecy.",
                    owasp_category=owasp, masvs=masvs,
                )

    def check_url_schemes(self, info: Dict[str, Any]) -> List[str]:
        schemes: List[str] = []
        url_types = info.get("CFBundleURLTypes")
        for entry in url_types if isinstance(url_types, list) else []:
            values = entry.get("CFBundleURLSchemes") if isinstance(entry, dict) else None
            if isinstance(values, list):
                schemes.extend(s for s in values if isinstance(s, str))
        if schemes:
            self.add_finding(
                "INFO", "Custom URL Schemes Registered",
                f"The app handles these URL schemes: {', '.join(schemes)}. Any app "
                f"can register the same scheme and any website can invoke it.",
                owasp_category=label("M4"), masvs="MASVS-PLATFORM", cwe="CWE-939",
                recommendation="Validate all URL parameters and never trigger "
                               "sensitive actions from a URL alone; prefer Universal Links.",
            )
        return schemes

    def check_permissions(self, permissions: List[str]) -> None:
        if permissions:
            self.add_finding(
                "INFO", "Privacy-Sensitive Permissions Requested",
                f"The app declares {len(permissions)} privacy usage description(s): "
                f"{', '.join(permissions)}.",
                owasp_category=label("M6"), masvs="MASVS-PRIVACY",
                recommendation="Request only the permissions the app needs, at the "
                               "point of use.",
            )

    def check_min_os(self, version: Any) -> None:
        try:
            parts = tuple(int(p) for p in str(version).split(".")[:2])
        except ValueError:
            return
        if parts and parts < MIN_RECOMMENDED_IOS:
            self.add_finding(
                "LOW", "Supports Outdated iOS Versions",
                f"The minimum supported version is iOS {version}; older iOS releases "
                f"no longer receive security updates.",
                owasp_category=label("M8"), masvs="MASVS-CODE",
                recommendation=f"Raise the deployment target to iOS "
                               f"{MIN_RECOMMENDED_IOS[0]} or later where possible.",
            )

    def check_file_sharing(self, info: Dict[str, Any]) -> None:
        if info.get("UIFileSharingEnabled") is True:
            in_place = info.get("LSSupportsOpeningDocumentsInPlace") is True
            self.add_finding(
                "LOW", "Documents Directory Exposed via File Sharing",
                "UIFileSharingEnabled is true, so the Documents directory is readable "
                "through Finder/the Files app" + (" and editable in place." if in_place else "."),
                owasp_category=label("M9"), masvs="MASVS-STORAGE", cwe="CWE-200",
                recommendation="Keep sensitive files out of Documents, or disable file sharing.",
            )

    def check_entitlements(self, entitlements: Dict[str, Any]) -> None:
        if entitlements.get("get-task-allow") is True:
            self.add_finding(
                "HIGH", "Debugging Entitlement Enabled (get-task-allow)",
                "The app is signed with get-task-allow, so debuggers can attach to it. "
                "This marks a development build.",
                owasp_category=label("M8"), masvs="MASVS-RESILIENCE", cwe="CWE-489",
                recommendation="Sign release builds with a distribution profile.",
            )
        if entitlements.get("aps-environment") == "development":
            self.add_finding(
                "LOW", "Development Push Notification Environment",
                "aps-environment is 'development'; release builds should use production.",
                owasp_category=label("M8"), masvs="MASVS-CODE",
            )

    def tag_findings_since(self, start: int, context: str) -> None:
        """Append a context label (e.g. the target name) to recent findings."""
        for finding in self.findings[start:]:
            finding["description"] += f" ({context})"

    # -- privacy (M6) -----------------------------------------------------
    def check_privacy_manifest(self, manifest: Optional[Any], used: Set[str],
                               requests_tracking: bool) -> None:
        privacy = {"owasp_category": label("M6"), "masvs": "MASVS-PRIVACY"}
        used_names = ", ".join(REQUIRED_REASON_CATEGORIES[c] for c in sorted(used))
        if not isinstance(manifest, dict):
            self.add_finding(
                "MEDIUM" if used else "LOW", "Privacy Manifest Missing",
                "No PrivacyInfo.xcprivacy was found. Apple requires it to declare data "
                "collection, tracking, and use of required-reason APIs."
                + (f" The app uses required-reason APIs ({used_names}), so App Store "
                   f"Connect rejects uploads without a manifest." if used else ""),
                recommendation="Add a PrivacyInfo.xcprivacy file to the app target.",
                **privacy,
            )
            return

        declared, missing_reason = set(), []
        entries = manifest.get("NSPrivacyAccessedAPITypes")
        for entry in entries if isinstance(entries, list) else []:
            if not isinstance(entry, dict) or not isinstance(entry.get("NSPrivacyAccessedAPIType"), str):
                continue
            declared.add(entry["NSPrivacyAccessedAPIType"])
            if not entry.get("NSPrivacyAccessedAPITypeReasons"):
                missing_reason.append(entry["NSPrivacyAccessedAPIType"])

        undeclared = sorted(used - declared)
        if undeclared:
            self.add_finding(
                "MEDIUM", "Required-Reason APIs Not Declared in Privacy Manifest",
                "The app uses these APIs without declaring them: "
                + ", ".join(f"{REQUIRED_REASON_CATEGORIES[c]} ({c})" for c in undeclared) + ".",
                recommendation="Add an NSPrivacyAccessedAPITypes entry with an approved "
                               "reason code for each category.",
                **privacy,
            )
        if missing_reason:
            self.add_finding(
                "LOW", "Privacy Manifest Entry Without Reason",
                "These declared API categories list no reason codes: "
                + ", ".join(sorted(missing_reason)) + ".",
                recommendation="Add the approved reason code(s) to NSPrivacyAccessedAPITypeReasons.",
                **privacy,
            )
        tracking = manifest.get("NSPrivacyTracking") is True
        if tracking and not manifest.get("NSPrivacyTrackingDomains"):
            self.add_finding(
                "LOW", "Tracking Declared Without Tracking Domains",
                "NSPrivacyTracking is true but NSPrivacyTrackingDomains is empty, so iOS "
                "cannot block tracking connections when the user declines tracking.",
                recommendation="List every domain used for tracking in NSPrivacyTrackingDomains.",
                **privacy,
            )
        if requests_tracking and not tracking:
            self.add_finding(
                "LOW", "Tracking Permission Requested but Not Declared",
                "Info.plist has NSUserTrackingUsageDescription, but the privacy manifest "
                "does not set NSPrivacyTracking.",
                recommendation="Set NSPrivacyTracking and list tracking domains, or remove "
                               "the tracking prompt if the app does not track.",
                **privacy,
            )

    # -- authentication (M3) ----------------------------------------------
    def check_biometrics(self, where: str) -> None:
        self.add_finding(
            "MEDIUM", "Biometric Check Not Bound to the Keychain",
            "Face ID/Touch ID is used through LAContext.evaluatePolicy, but no Keychain "
            "item is protected with SecAccessControl. evaluatePolicy only returns a "
            "Boolean, which runtime hooking can flip on a jailbroken device." + where,
            owasp_category=label("M3"), masvs="MASVS-AUTH", cwe="CWE-287",
            recommendation="Store the secret in the Keychain with "
                           "SecAccessControlCreateWithFlags(.biometryCurrentSet) so it is "
                           "only released after a successful biometric match.",
        )

    # -- resilience (M7) --------------------------------------------------
    def check_resilience(self, jailbreak: Optional[bool], anti_debug: Optional[bool],
                         attestation: Optional[bool]) -> None:
        resilience = {"owasp_category": label("M7"), "masvs": "MASVS-RESILIENCE"}
        if jailbreak is None:
            self.add_finding(
                "INFO", "Resilience Not Assessed",
                "The binary is FairPlay-encrypted, so jailbreak and anti-debugging "
                "checks could not be detected. Analyze a development or ad-hoc build.",
                **resilience,
            )
            return
        if not jailbreak:
            self.add_finding(
                "LOW", "No Jailbreak Detection Found",
                "No jailbreak checks (Cydia/Sileo paths, MobileSubstrate, sandbox escape "
                "tests, or libraries such as IOSSecuritySuite) were found.",
                recommendation="For apps handling sensitive data (finance, health, "
                               "identity), detect jailbroken devices as defense in depth "
                               "and respond (warn, limit features, or report server-side).",
                **resilience,
            )
        if anti_debug is False:
            self.add_finding(
                "INFO", "No Anti-Debugging Detected",
                "No ptrace(PT_DENY_ATTACH) or sysctl P_TRACED debugger checks were found.",
                recommendation="High-risk apps can add debugger detection to slow down "
                               "runtime tampering.",
                **resilience,
            )
        if attestation is False:
            self.add_finding(
                "INFO", "App Attest Not Used",
                "DeviceCheck/App Attest is not used, so the backend cannot verify that "
                "requests come from a genuine, unmodified copy of the app.",
                recommendation="Use DCAppAttestService to attest the app instance to your server.",
                **resilience,
            )
