"""
Tests for IPA static analysis, using synthetic IPAs and Mach-O binaries.
"""

import os
import plistlib
import struct
import sys
import zipfile

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from analyzer.ios import IPAAnalyzer, macho
from analyzer.reporter import Reporter

MH_EXECUTE = 0x2
CPU_ARM64 = 0x0100000C
CPU_X86_64 = 0x01000007


def build_macho(symbols=(), pie=True, cryptid=None, entitlements=None,
                cputype=CPU_ARM64, extra=b""):
    """Build a minimal little-endian 64-bit Mach-O executable."""
    strtab = b"\x00" + b"".join(s.encode() + b"\x00" for s in symbols)
    commands = []
    sizes = 24 + (24 if cryptid is not None else 0) + (16 if entitlements is not None else 0)
    data_start = 32 + sizes
    stroff = data_start
    commands.append(struct.pack("<IIIIII", macho.LC_SYMTAB, 24, 0, 0, stroff, len(strtab)))
    if cryptid is not None:
        commands.append(struct.pack("<IIIIII", macho.LC_ENCRYPTION_INFO_64, 24, 0, 0, cryptid, 0))
    signature = b""
    if entitlements is not None:
        xml = plistlib.dumps(entitlements)
        ent_blob = struct.pack(">II", macho.CSMAGIC_EMBEDDED_ENTITLEMENTS, 8 + len(xml)) + xml
        signature = struct.pack(">IIIII", macho.CSMAGIC_EMBEDDED_SIGNATURE,
                                20 + len(ent_blob), 1, 5, 20) + ent_blob
        commands.append(struct.pack("<IIII", macho.LC_CODE_SIGNATURE, 16,
                                    stroff + len(strtab), len(signature)))
    flags = macho.MH_PIE if pie else 0
    header = struct.pack("<IiiIIIII", macho.MH_MAGIC_64, cputype, 0, MH_EXECUTE,
                         len(commands), sizes, flags, 0)
    return header + b"".join(commands) + strtab + signature + extra


def build_fat(*slices):
    header = struct.pack(">II", macho.FAT_MAGIC, len(slices))
    offset = 8 + 20 * len(slices)
    entries, body = b"", b""
    for cputype, data in slices:
        entries += struct.pack(">iiIII", cputype, 0, offset + len(body), len(data), 0)
        body += data
    return header + entries + body


def build_ipa(path, info=None, binary=None, files=None, profile=None):
    info = {"CFBundleIdentifier": "com.example.app", "CFBundleExecutable": "App",
            "CFBundleShortVersionString": "1.0", "CFBundleVersion": "1",
            "MinimumOSVersion": "17.0", **(info or {})}
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Payload/App.app/Info.plist", plistlib.dumps(info, fmt=plistlib.FMT_BINARY))
        if binary is not None:
            zf.writestr("Payload/App.app/App", binary)
        if profile is not None:
            zf.writestr("Payload/App.app/embedded.mobileprovision",
                        b"\x30\x82CMS-HEADER" + plistlib.dumps(profile) + b"\x00SIGNATURE")
        for name, content in (files or {}).items():
            zf.writestr(f"Payload/App.app/{name}", content)
    return str(path)


def titles(results):
    return [f["title"] for f in results["findings"]]


HARDENED = ["___stack_chk_guard", "_objc_release"]


# -- Mach-O parser ---------------------------------------------------------
def test_parse_thin_reads_flags_symbols_and_entitlements():
    data = build_macho(symbols=["_CC_MD5", "___stack_chk_fail"], cryptid=1,
                       entitlements={"get-task-allow": True})
    (s,) = macho.parse(data)
    assert s.arch == "arm64" and s.is_64 and s.pie and s.is_executable
    assert s.cryptid == 1
    assert {"_CC_MD5", "___stack_chk_fail"} <= s.symbols
    assert s.entitlements == {"get-task-allow": True}


def test_parse_fat_returns_each_slice():
    fat = build_fat((CPU_X86_64, build_macho(cputype=CPU_X86_64)),
                    (CPU_ARM64, build_macho(symbols=["_NSLog"])))
    slices = macho.parse(fat)
    assert [s.arch for s in slices] == ["x86_64", "arm64"]
    assert "_NSLog" in slices[1].symbols


def test_probe_finds_symbols_outside_symtab():
    data = build_macho(extra=b"\x00_OBJC_CLASS_$_UIWebView\x00")
    (s,) = macho.parse(data, probe=["_OBJC_CLASS_$_UIWebView"])
    assert "_OBJC_CLASS_$_UIWebView" in s.symbols


@pytest.mark.parametrize("data", [
    b"",
    b"not a mach-o binary at all",
    build_macho()[:40],
    struct.pack(">II", macho.FAT_MAGIC, 1) + struct.pack(">iiIII", CPU_ARM64, 0, 9999, 10, 0),
])
def test_malformed_binaries_raise_macho_error(data):
    with pytest.raises(macho.MachOError):
        macho.parse(data)


# -- IPA analysis ----------------------------------------------------------
def test_ats_and_plist_checks(tmp_path):
    info = {
        "NSAppTransportSecurity": {
            "NSAllowsArbitraryLoads": True,
            "NSExceptionDomains": {"legacy.example.com": {
                "NSExceptionAllowsInsecureHTTPLoads": True,
                "NSExceptionMinimumTLSVersion": "TLSv1.0",
                "NSIncludesSubdomains": True,
            }},
        },
        "CFBundleURLTypes": [{"CFBundleURLSchemes": ["exampleapp"]}],
        "NSCameraUsageDescription": "Scan documents",
        "MinimumOSVersion": "12.0",
        "UIFileSharingEnabled": True,
    }
    results = IPAAnalyzer(build_ipa(tmp_path / "a.ipa", info=info,
                                    binary=build_macho(HARDENED))).analyze()
    t = titles(results)
    assert "App Transport Security Disabled Globally" in t
    assert "Cleartext HTTP Allowed for legacy.example.com" in t
    assert "Outdated TLS Version Allowed for legacy.example.com" in t
    assert "Custom URL Schemes Registered" in t
    assert "Supports Outdated iOS Versions" in t
    assert "Documents Directory Exposed via File Sharing" in t
    md = results["metadata"]
    assert md["bundle_id"] == "com.example.app" and md["url_schemes"] == ["exampleapp"]
    assert md["permissions"] == ["NSCameraUsageDescription"]
    assert results["file_type"] == "IPA" and len(results["file_hash"]["sha256"]) == 64


def test_hardened_binary_has_no_hardening_findings(tmp_path):
    results = IPAAnalyzer(build_ipa(tmp_path / "h.ipa", binary=build_macho(HARDENED, cryptid=1))).analyze()
    t = titles(results)
    assert not any(x in t for x in ("Binary Not Built as PIE", "Stack Canaries Not Detected",
                                    "Automatic Reference Counting Not Detected"))
    assert results["metadata"]["encrypted"] is True


def test_binary_hardening_and_risky_symbols(tmp_path):
    binary = build_macho(["_CC_MD5", "_CC_SHA1", "_rand", "_strcpy", "_NSLog",
                          "_OBJC_CLASS_$_UIWebView", "_kSecAttrAccessibleAlways"],
                         pie=False, cryptid=0)
    results = IPAAnalyzer(build_ipa(tmp_path / "b.ipa", binary=binary)).analyze()
    t = titles(results)
    for expected in ("Binary Not Built as PIE", "Stack Canaries Not Detected",
                     "Automatic Reference Counting Not Detected", "Binary Not FairPlay-Encrypted",
                     "Weak Hash Algorithms Referenced", "Insecure Random Number Generator Referenced",
                     "Unsafe C Functions Referenced", "NSLog Usage Detected",
                     "Deprecated UIWebView in Use", "Keychain Items Accessible While Locked"):
        assert expected in t
    weak = next(f for f in results["findings"] if f["title"] == "Weak Hash Algorithms Referenced")
    assert "MD5" in weak["description"] and "SHA-1" in weak["description"]


def test_swift_binary_downgrades_missing_canary(tmp_path):
    results = IPAAnalyzer(build_ipa(tmp_path / "s.ipa", binary=build_macho(["_swift_release"]))).analyze()
    canary = next(f for f in results["findings"] if f["title"] == "Stack Canaries Not Detected")
    assert canary["severity"] == "LOW"
    assert "Automatic Reference Counting Not Detected" not in titles(results)


def test_entitlements_and_profile(tmp_path):
    binary = build_macho(HARDENED, entitlements={"get-task-allow": True,
                                                 "aps-environment": "development"})
    profile = {"Name": "Dev Profile", "TeamName": "Example Team",
               "ProvisionedDevices": ["00008030-0001"], "Entitlements": {}}
    results = IPAAnalyzer(build_ipa(tmp_path / "e.ipa", binary=binary, profile=profile)).analyze()
    t = titles(results)
    assert "Debugging Entitlement Enabled (get-task-allow)" in t
    assert "Development Push Notification Environment" in t
    assert results["metadata"]["provisioning"]["type"] == "development"


def test_profile_entitlements_used_when_binary_has_none(tmp_path):
    profile = {"ProvisionsAllDevices": True, "Entitlements": {"get-task-allow": True}}
    results = IPAAnalyzer(build_ipa(tmp_path / "p.ipa", binary=build_macho(HARDENED),
                                    profile=profile)).analyze()
    t = titles(results)
    assert "Debugging Entitlement Enabled (get-task-allow)" in t
    assert "Enterprise Distribution Profile" in t


def test_resource_and_binary_secrets(tmp_path):
    files = {
        "config.json": '{"aws": "AKIAIOSFODNN7EXAMPLE", "contact": "dev@example.com"}',
        "Settings.plist": plistlib.dumps({"api_key": "sk_live_abcdef123456"}),
        "client.p12": b"\x30\x82binary",
        "seed.sqlite": b"SQLite format 3\x00",
    }
    binary = build_macho(HARDENED, cryptid=0, extra=b"\x00AIza" + b"B" * 35 + b"\x00")
    results = IPAAnalyzer(build_ipa(tmp_path / "r.ipa", binary=binary, files=files)).analyze()
    secrets = [f for f in results["findings"] if f["title"].startswith("Potential Hardcoded Secret")]
    descriptions = " ".join(f["description"] for f in secrets)
    assert "config.json" in descriptions and "Settings.plist" in descriptions
    assert "main executable" in descriptions
    assert "AKIAIOSFODNN7EXAMPLE" not in descriptions
    assert not any("Email" in f["title"] for f in secrets)
    t = titles(results)
    assert "PKCS#12 Key Bundle Shipped in App" in t
    assert "Database Files Bundled" in t


def test_encrypted_binary_skips_string_scan(tmp_path):
    binary = build_macho(HARDENED, cryptid=1, extra=b"\x00AKIAIOSFODNN7EXAMPLE\x00")
    results = IPAAnalyzer(build_ipa(tmp_path / "x.ipa", binary=binary)).analyze()
    assert not any(f["title"].startswith("Potential Hardcoded Secret") for f in results["findings"])


def test_missing_or_unparsable_binary_is_reported_not_fatal(tmp_path):
    missing = IPAAnalyzer(build_ipa(tmp_path / "m.ipa")).analyze()
    assert "Main Executable Not Analyzed" in titles(missing)
    garbage = IPAAnalyzer(build_ipa(tmp_path / "g.ipa", binary=b"garbage!" * 4)).analyze()
    assert "Main Executable Not Parsed" in titles(garbage)


def test_invalid_archives_raise_value_error(tmp_path):
    not_zip = tmp_path / "bad.ipa"
    not_zip.write_bytes(b"plain text")
    with pytest.raises(ValueError):
        IPAAnalyzer(str(not_zip)).analyze()

    no_payload = tmp_path / "empty.ipa"
    with zipfile.ZipFile(no_payload, "w") as zf:
        zf.writestr("readme.txt", "hello")
    with pytest.raises(ValueError):
        IPAAnalyzer(str(no_payload)).analyze()


def test_html_report_escapes_app_controlled_strings(tmp_path):
    info = {"CFBundleURLTypes": [{"CFBundleURLSchemes": ["<script>alert(1)</script>"]}]}
    results = IPAAnalyzer(build_ipa(tmp_path / "xss.ipa", info=info,
                                    binary=build_macho(HARDENED))).analyze()
    out = tmp_path / "report.html"
    Reporter(results).generate_html(str(out))
    html = out.read_text()
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html
