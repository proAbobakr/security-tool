"""
Tests for OWASP 2024 / MASVS v2 classification, the report summary, and the
privacy, authentication, input-validation, and resilience checks.
"""

import os
import plistlib
import sys

sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from test_ios import HARDENED, build_ipa, build_macho
from test_xcode import project, write  # noqa: F401  (pytest fixture)

from analyzer import owasp
from analyzer.ios import IPAAnalyzer, XcodeProjectAnalyzer
from analyzer.reporter import Reporter

USERDEFAULTS = "NSPrivacyAccessedAPICategoryUserDefaults"
TOP10_LABELS = {owasp.label(m) for m in owasp.TOP10}


def titles(results):
    return [f["title"] for f in results["findings"]]


def manifest(**overrides):
    data = {"NSPrivacyAccessedAPITypes": [
        {"NSPrivacyAccessedAPIType": USERDEFAULTS, "NSPrivacyAccessedAPITypeReasons": ["CA92.1"]}]}
    data.update(overrides)
    return plistlib.dumps(data)


def ipa(tmp_path, name="a.ipa", symbols=(), cryptid=0, extra=b"", files=None, info=None):
    binary = build_macho(list(HARDENED) + list(symbols), cryptid=cryptid, extra=extra)
    return IPAAnalyzer(build_ipa(tmp_path / name, binary=binary, files=files, info=info)).analyze()


# -- classification --------------------------------------------------------
def test_normalize_maps_legacy_labels_and_cwe_overrides():
    findings = [
        {"severity": "HIGH", "title": "a", "description": "", "owasp_category": "M3: Insecure Communication"},
        {"severity": "HIGH", "title": "b", "description": "", "owasp_category": "M5: Insufficient Cryptography",
         "cwe": "CWE-798"},
        {"severity": "LOW", "title": "c", "description": "", "owasp_category": "M10: Insufficient Cryptography",
         "masvs": "MASVS-CRYPTO"},
        {"severity": "INFO", "title": "d", "description": ""},
    ]
    owasp.normalize(findings)
    assert findings[0]["owasp_category"] == "M5: Insecure Communication"
    assert findings[0]["masvs"] == "MASVS-NETWORK"
    assert findings[0]["owasp_2016"] == "M3: Insecure Communication"
    assert findings[1]["owasp_category"] == "M1: Improper Credential Usage"
    assert findings[2]["owasp_category"] == "M10: Insufficient Cryptography" and "owasp_2016" not in findings[2]
    assert "owasp_category" not in findings[3]


def test_summary_statuses():
    findings = [
        {"severity": "HIGH", "owasp_category": owasp.label("M5"), "masvs": "MASVS-NETWORK"},
        {"severity": "INFO", "owasp_category": owasp.label("M4"), "masvs": "MASVS-PLATFORM"},
    ]
    rows = {r["id"]: r for r in owasp.summarize(findings, "IPA")["categories"]}
    assert rows["M5"]["status"] == "FAIL" and rows["M5"]["worst_severity"] == "HIGH"
    assert rows["M4"]["status"] == "REVIEW"
    assert rows["M9"]["status"] == "PASS"
    assert rows["M2"]["status"] == "NOT CHECKED"  # IPA analysis has no supply-chain checks


def test_every_ios_finding_has_2024_label_and_masvs(tmp_path, project):
    results = [
        ipa(tmp_path, symbols=["_CC_MD5", "_NSLog", "_OBJC_CLASS_$_LAContext"],
            info={"NSAppTransportSecurity": {"NSAllowsArbitraryLoads": True}}),
        XcodeProjectAnalyzer(str(project)).analyze(),
    ]
    for result in results:
        for finding in result["findings"]:
            if "owasp_category" in finding:
                assert finding["owasp_category"] in TOP10_LABELS, finding
                assert finding["masvs"] in owasp.MASVS, finding


# -- IPA checks ------------------------------------------------------------
def test_ipa_biometrics_binding(tmp_path):
    unbound = ipa(tmp_path, "u.ipa", symbols=["_OBJC_CLASS_$_LAContext"])
    assert "Biometric Check Not Bound to the Keychain" in titles(unbound)
    bound = ipa(tmp_path, "b.ipa", symbols=["_OBJC_CLASS_$_LAContext", "_SecAccessControlCreateWithFlags"])
    assert "Biometric Check Not Bound to the Keychain" not in titles(bound)


def test_ipa_resilience(tmp_path):
    bare = titles(ipa(tmp_path, "bare.ipa"))
    assert {"No Jailbreak Detection Found", "No Anti-Debugging Detected", "App Attest Not Used"} <= set(bare)

    protected = titles(ipa(tmp_path, "p.ipa", symbols=["_ptrace", "_OBJC_CLASS_$_DCAppAttestService"],
                           extra=b"\x00/Applications/Cydia.app\x00"))
    assert not {"No Jailbreak Detection Found", "No Anti-Debugging Detected", "App Attest Not Used"} & set(protected)

    encrypted = titles(ipa(tmp_path, "e.ipa", cryptid=1))
    assert "Resilience Not Assessed" in encrypted and "No Jailbreak Detection Found" not in encrypted


def test_ipa_insecure_deserialization(tmp_path):
    results = ipa(tmp_path, extra=b"\x00unarchiveObjectWithData:\x00")
    assert "Insecure Deserialization API Used" in titles(results)


def test_ipa_privacy_manifest(tmp_path):
    missing = ipa(tmp_path, "m.ipa", symbols=["_OBJC_CLASS_$_NSUserDefaults"])
    finding = next(f for f in missing["findings"] if f["title"] == "Privacy Manifest Missing")
    assert finding["severity"] == "MEDIUM" and "UserDefaults" in finding["description"]

    declared = ipa(tmp_path, "d.ipa", symbols=["_OBJC_CLASS_$_NSUserDefaults"],
                   files={"PrivacyInfo.xcprivacy": manifest()})
    assert not any("Privacy Manifest" in t or "Required-Reason" in t for t in titles(declared))
    assert declared["metadata"]["privacy_manifest"] is True

    undeclared = ipa(tmp_path, "x.ipa", symbols=["_OBJC_CLASS_$_NSUserDefaults", "_mach_absolute_time"],
                     files={"PrivacyInfo.xcprivacy": manifest(NSPrivacyTracking=True)},
                     info={"NSUserTrackingUsageDescription": "Ads"})
    t = titles(undeclared)
    assert "Required-Reason APIs Not Declared in Privacy Manifest" in t
    assert "Tracking Declared Without Tracking Domains" in t
    detail = next(f for f in undeclared["findings"] if f["title"].startswith("Required-Reason"))["description"]
    assert "system boot time" in detail and "UserDefaults" not in detail

    no_reason = ipa(tmp_path, "r.ipa", files={"PrivacyInfo.xcprivacy": plistlib.dumps(
        {"NSPrivacyAccessedAPITypes": [{"NSPrivacyAccessedAPIType": USERDEFAULTS}]})},
        info={"NSUserTrackingUsageDescription": "Ads"})
    assert {"Privacy Manifest Entry Without Reason", "Tracking Permission Requested but Not Declared"} <= set(
        titles(no_reason))


# -- Xcode checks ----------------------------------------------------------
OWASP_SWIFT = r'''import LocalAuthentication
func unlock() {
    LAContext().evaluatePolicy(.deviceOwnerAuthenticationWithBiometrics, localizedReason: "Unlock") { ok, _ in }
}
let access = SecAccessControlCreateWithFlags(nil, kSecAttrAccessibleWhenUnlocked, .biometryAny, nil)
let obj = NSKeyedUnarchiver.unarchiveObject(with: data)
webView.evaluateJavaScript("render('\(userInput)')")
let p = NSPredicate(format: "name == '\(query)'")
let safe = NSPredicate(format: "name == %@", query)
func application(_ app: UIApplication, open url: URL, options: [UIApplication.OpenURLOptionsKey: Any] = [:]) -> Bool { true }
let defaults = UserDefaults.standard
let up = ProcessInfo.processInfo.systemUptime
func isJailbroken() -> Bool { FileManager.default.fileExists(atPath: "/Applications/Cydia.app") }
'''


def test_xcode_new_source_rules(project):
    write(str(project / "App" / "Security.swift"), OWASP_SWIFT)
    results = XcodeProjectAnalyzer(str(project)).analyze()
    expected = {
        "Biometric Keychain Item Accepts New Enrollments": "Security.swift:5",
        "Insecure Deserialization": "Security.swift:6",
        "JavaScript Built with String Interpolation": "Security.swift:7",
        "NSPredicate Built with String Interpolation": "Security.swift:8",
        "Deep Link Entry Points": "Security.swift:10",
    }
    for title, location in expected.items():
        finding = next(f for f in results["findings"] if f["title"] == title)
        assert location in finding["description"], title
    predicate = next(f for f in results["findings"] if f["title"] == "NSPredicate Built with String Interpolation")
    assert "Found 1 occurrence" in predicate["description"]
    t = titles(results)
    # SecAccessControl is used and jailbreak detection exists in this code.
    assert "Biometric Check Not Bound to the Keychain" not in t
    assert "No Jailbreak Detection Found" not in t


def test_xcode_biometrics_resilience_and_privacy(project):
    write(str(project / "App" / "Auth.swift"),
          'func unlock() { context.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: "x") { _, _ in } }\n'
          "let d = UserDefaults.standard\nlet t = ProcessInfo.processInfo.systemUptime\n")
    results = XcodeProjectAnalyzer(str(project)).analyze()
    t = titles(results)
    biometric = next(f for f in results["findings"] if f["title"] == "Biometric Check Not Bound to the Keychain")
    assert "App/Auth.swift:1" in biometric["description"]
    assert {"No Jailbreak Detection Found", "No Anti-Debugging Detected", "App Attest Not Used"} <= set(t)
    assert "Privacy Manifest Missing" in t

    write(str(project / "App" / "PrivacyInfo.xcprivacy"), manifest())
    results = XcodeProjectAnalyzer(str(project)).analyze()
    finding = next(f for f in results["findings"] if f["title"].startswith("Required-Reason"))
    assert "system boot time" in finding["description"] and "UserDefaults (" not in finding["description"]
    assert results["metadata"]["privacy_manifests"] == [os.path.join("App", "PrivacyInfo.xcprivacy")]


# -- reports ---------------------------------------------------------------
def test_reports_include_owasp_table(tmp_path, capsys):
    results = ipa(tmp_path, info={"NSAppTransportSecurity": {"NSAllowsArbitraryLoads": True}})
    reporter = Reporter(results)
    reporter.generate_html(str(tmp_path / "r.html"))
    html = (tmp_path / "r.html").read_text()
    assert "OWASP Mobile Top 10 (2024) + MASVS v2" in html
    assert "M5: Insecure Communication" in html and "owasp-status fail" in html
    assert "<strong>MASVS:</strong> MASVS-NETWORK" in html

    reporter.generate_markdown(str(tmp_path / "r.md"))
    md = (tmp_path / "r.md").read_text()
    assert "| M5: Insecure Communication | FAIL |" in md
    assert "| M2: Inadequate Supply Chain Security | NOT CHECKED |" in md

    reporter.print_console()
    out = capsys.readouterr().out
    assert "M5:  Insecure Communication" in out and "MASVS-NETWORK" in out


def test_legacy_findings_relabeled_in_reports(tmp_path):
    results = {"file_path": "app.apk", "file_type": "APK", "findings": [
        {"severity": "HIGH", "title": "Cleartext Traffic Allowed", "description": "x",
         "owasp_category": "M3: Insecure Communication", "cwe": "CWE-319"}]}
    Reporter(results).generate_markdown(str(tmp_path / "a.md"))
    assert results["findings"][0]["owasp_category"] == "M5: Insecure Communication"
    assert "| M5: Insecure Communication | FAIL |" in (tmp_path / "a.md").read_text()
