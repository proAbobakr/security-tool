"""
Static security analysis of iOS application archives (.ipa).

Checks follow the OWASP Mobile Top 10 and MASVS: App Transport Security
configuration, URL schemes, privacy permissions, entitlements and provisioning
profile, Mach-O binary hardening, risky API usage, and hardcoded secrets in the
bundle. The archive is untrusted input: members are read in memory with size
limits and never extracted to disk.
"""

import hashlib
import json
import os
import plistlib
import posixpath
import re
import zipfile
from typing import Any, Dict, List, Optional

from ..dynamic.patterns import scan_text
from . import macho

MAX_PLIST_BYTES = 8 * 1024 * 1024
MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_BINARY_BYTES = 512 * 1024 * 1024
MAX_BINARY_SCAN_BYTES = 64 * 1024 * 1024
MAX_RESOURCE_FILES = 5000
MAX_SECRET_FINDINGS = 50
MIN_RECOMMENDED_IOS = (16, 0)

TEXT_EXTENSIONS = {
    ".plist", ".json", ".js", ".xml", ".strings", ".txt", ".config", ".cfg",
    ".conf", ".env", ".html", ".htm", ".yaml", ".yml", ".properties", ".pem", ".ini",
}
KEY_BUNDLE_EXTENSIONS = {".p12", ".pfx"}
DATABASE_EXTENSIONS = {".sqlite", ".sqlite3", ".db", ".realm"}

# Secret categories trusted when found in raw binary strings; looser
# patterns (emails, card-like numbers) are too noisy in compiled code.
BINARY_SECRET_CATEGORIES = {"AWS Access Key ID", "Google API Key", "Private Key Block", "JWT"}
RESOURCE_SKIP_CATEGORIES = {"Email Address"}

STACK_CANARY_SYMBOLS = {"___stack_chk_guard", "___stack_chk_fail"}
ARC_SYMBOLS = {"_objc_release", "_objc_storeStrong", "_objc_retainAutoreleasedReturnValue"}
SWIFT_SYMBOLS = {"_swift_release", "_swift_retain"}
WEAK_HASH_SYMBOLS = {"_CC_MD2": "MD2", "_CC_MD4": "MD4", "_CC_MD5": "MD5", "_CC_SHA1": "SHA-1"}
INSECURE_RANDOM_SYMBOLS = {"_rand", "_srand", "_random", "_srandom"}
BANNED_C_SYMBOLS = {"_strcpy", "_strcat", "_sprintf", "_vsprintf", "_gets"}
LOGGING_SYMBOLS = {"_NSLog"}
UIWEBVIEW_SYMBOLS = {"_OBJC_CLASS_$_UIWebView"}
WEAK_KEYCHAIN_SYMBOLS = {"_kSecAttrAccessibleAlways", "_kSecAttrAccessibleAlwaysThisDeviceOnly"}

PROBE_SYMBOLS = (
    STACK_CANARY_SYMBOLS | ARC_SYMBOLS | SWIFT_SYMBOLS | set(WEAK_HASH_SYMBOLS)
    | INSECURE_RANDOM_SYMBOLS | BANNED_C_SYMBOLS | LOGGING_SYMBOLS
    | UIWEBVIEW_SYMBOLS | WEAK_KEYCHAIN_SYMBOLS
)

_APP_INFO_PLIST = re.compile(r"^Payload/[^/]+\.app/Info\.plist$")
_MAX_FLATTEN_DEPTH = 32


def _flatten(obj: Any, key: str = "", depth: int = 0) -> List[str]:
    """Render nested plist/JSON data as `key = value` lines."""
    if depth > _MAX_FLATTEN_DEPTH:
        return []
    if isinstance(obj, dict):
        return [line for k, v in obj.items() for line in _flatten(v, str(k), depth + 1)]
    if isinstance(obj, list):
        return [line for v in obj for line in _flatten(v, key, depth + 1)]
    if isinstance(obj, (bytes, bytearray)):
        return []
    return [f"{key} = {obj}" if key else str(obj)]


class IPAAnalyzer:
    """Static analyzer for .ipa archives, producing the shared results format."""

    file_type = "IPA"

    def __init__(self, file_path: str):
        self.file_path = file_path
        self.findings: List[Dict[str, Any]] = []
        self._secret_findings = 0
        self._secret_truncated = False

    def add_finding(self, severity: str, title: str, description: str,
                    owasp_category: Optional[str] = None,
                    cwe: Optional[str] = None,
                    recommendation: Optional[str] = None):
        finding = {"severity": severity, "title": title, "description": description}
        if owasp_category:
            finding["owasp_category"] = owasp_category
        if cwe:
            finding["cwe"] = cwe
        if recommendation:
            finding["recommendation"] = recommendation
        self.findings.append(finding)

    def analyze(self) -> Dict[str, Any]:
        try:
            archive = zipfile.ZipFile(self.file_path)
        except zipfile.BadZipFile as exc:
            raise ValueError(f"not a valid IPA (zip) archive: {exc}") from exc

        with archive:
            app_dir = self._find_app_dir(archive)
            info = self._load_info_plist(archive, app_dir)
            metadata = self._metadata(info)

            self._check_ats(info)
            self._check_url_schemes(info, metadata)
            self._check_permissions(info, metadata)
            self._check_min_os(metadata)
            self._check_file_sharing(info)

            profile = self._load_profile(archive, app_dir)
            target = self._analyze_binary(archive, app_dir, info, metadata)
            entitlements = (target.entitlements if target and target.entitlements
                            else (profile or {}).get("Entitlements"))
            self._check_signing(entitlements, profile, metadata)
            self._check_resources(archive, app_dir)

        if self._secret_truncated:
            self.add_finding(
                "INFO", "Additional Secret Matches Not Shown",
                f"More than {MAX_SECRET_FINDINGS} potential secrets were found; "
                f"only the first {MAX_SECRET_FINDINGS} are reported.",
            )

        return {
            "file_path": self.file_path,
            "file_type": self.file_type,
            "file_hash": self._hashes(),
            "file_size": os.path.getsize(self.file_path),
            "findings": self.findings,
            "metadata": metadata,
        }

    # -- archive helpers --------------------------------------------------
    @staticmethod
    def _find_app_dir(archive: zipfile.ZipFile) -> str:
        candidates = [n for n in archive.namelist() if _APP_INFO_PLIST.match(n)]
        if not candidates:
            raise ValueError("no Payload/<App>.app/Info.plist found; not an iOS app archive")
        return min(candidates, key=len)[: -len("Info.plist")]

    @staticmethod
    def _read(archive: zipfile.ZipFile, name: str, limit: int) -> Optional[bytes]:
        """Read a member fully, or return None if it is missing or over `limit`."""
        try:
            with archive.open(name) as fh:
                data = fh.read(limit + 1)
        except KeyError:
            return None
        return None if len(data) > limit else data

    @staticmethod
    def _parse_plist(data: bytes) -> Optional[Any]:
        try:
            return plistlib.loads(data)
        except Exception:  # untrusted input: any malformed plist is just skipped
            return None

    def _load_info_plist(self, archive: zipfile.ZipFile, app_dir: str) -> Dict[str, Any]:
        data = self._read(archive, app_dir + "Info.plist", MAX_PLIST_BYTES)
        info = self._parse_plist(data) if data is not None else None
        if not isinstance(info, dict):
            raise ValueError("Info.plist is missing, too large, or malformed")
        return info

    def _hashes(self) -> Dict[str, str]:
        digests = {name: hashlib.new(name) for name in ("md5", "sha1", "sha256")}
        with open(self.file_path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                for digest in digests.values():
                    digest.update(chunk)
        return {name: digest.hexdigest() for name, digest in digests.items()}

    # -- Info.plist checks ------------------------------------------------
    @staticmethod
    def _metadata(info: Dict[str, Any]) -> Dict[str, Any]:
        bundle_id = info.get("CFBundleIdentifier")
        return {
            "platform": "iOS",
            "bundle_id": bundle_id,
            "package_name": bundle_id,
            "app_name": info.get("CFBundleDisplayName") or info.get("CFBundleName"),
            "version_name": info.get("CFBundleShortVersionString"),
            "version_code": info.get("CFBundleVersion"),
            "min_os_version": info.get("MinimumOSVersion"),
            "sdk_version": info.get("DTPlatformVersion"),
            "executable": info.get("CFBundleExecutable"),
            "permissions": sorted(k for k in info if str(k).endswith("UsageDescription")),
        }

    def _check_ats(self, info: Dict[str, Any]) -> None:
        ats = info.get("NSAppTransportSecurity")
        if not isinstance(ats, dict):
            return
        owasp = "M3: Insecure Communication"

        if ats.get("NSAllowsArbitraryLoads") is True:
            self.add_finding(
                "HIGH", "App Transport Security Disabled Globally",
                "NSAllowsArbitraryLoads is true, allowing cleartext HTTP and weak "
                "TLS to any domain.",
                owasp_category=owasp, cwe="CWE-319",
                recommendation="Remove NSAllowsArbitraryLoads; add narrowly scoped "
                               "NSExceptionDomains only where unavoidable.",
            )
        if ats.get("NSAllowsArbitraryLoadsInWebContent") is True:
            self.add_finding(
                "MEDIUM", "ATS Disabled for Web Content",
                "NSAllowsArbitraryLoadsInWebContent is true, so web views may load "
                "insecure content.",
                owasp_category=owasp, cwe="CWE-319",
                recommendation="Load only HTTPS content in web views.",
            )
        if ats.get("NSAllowsArbitraryLoadsForMedia") is True:
            self.add_finding(
                "LOW", "ATS Disabled for Media",
                "NSAllowsArbitraryLoadsForMedia is true, so AV media may be loaded "
                "over insecure connections.",
                owasp_category=owasp, cwe="CWE-319",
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
                    owasp_category=owasp, cwe="CWE-319",
                    recommendation="Serve this domain over HTTPS and remove the exception.",
                )
            tls = cfg.get("NSExceptionMinimumTLSVersion") or cfg.get("NSTemporaryExceptionMinimumTLSVersion")
            if tls in ("TLSv1.0", "TLSv1.1"):
                self.add_finding(
                    "MEDIUM", f"Outdated TLS Version Allowed for {domain}",
                    f"The ATS exception for {scope} permits {tls}, which is deprecated.",
                    owasp_category=owasp, cwe="CWE-326",
                    recommendation="Require TLS 1.2 or later.",
                )
            if (cfg.get("NSExceptionRequiresForwardSecrecy") is False
                    or cfg.get("NSTemporaryExceptionRequiresForwardSecrecy") is False):
                self.add_finding(
                    "LOW", f"Forward Secrecy Not Required for {domain}",
                    f"The ATS exception for {scope} accepts cipher suites without "
                    f"forward secrecy.",
                    owasp_category=owasp,
                )

    def _check_url_schemes(self, info: Dict[str, Any], metadata: Dict[str, Any]) -> None:
        schemes: List[str] = []
        url_types = info.get("CFBundleURLTypes")
        for entry in url_types if isinstance(url_types, list) else []:
            values = entry.get("CFBundleURLSchemes") if isinstance(entry, dict) else None
            if isinstance(values, list):
                schemes.extend(s for s in values if isinstance(s, str))
        metadata["url_schemes"] = schemes
        if schemes:
            self.add_finding(
                "INFO", "Custom URL Schemes Registered",
                f"The app handles these URL schemes: {', '.join(schemes)}. Any app "
                f"can register the same scheme and any website can invoke it.",
                owasp_category="M1: Improper Platform Usage", cwe="CWE-939",
                recommendation="Validate all URL parameters and never trigger "
                               "sensitive actions from a URL alone; prefer Universal Links.",
            )

    def _check_permissions(self, info: Dict[str, Any], metadata: Dict[str, Any]) -> None:
        permissions = metadata["permissions"]
        if permissions:
            self.add_finding(
                "INFO", "Privacy-Sensitive Permissions Requested",
                f"The app declares {len(permissions)} privacy usage description(s): "
                f"{', '.join(permissions)}.",
                owasp_category="M1: Improper Platform Usage",
                recommendation="Request only the permissions the app needs, at the "
                               "point of use.",
            )

    def _check_min_os(self, metadata: Dict[str, Any]) -> None:
        version = metadata.get("min_os_version")
        try:
            parts = tuple(int(p) for p in str(version).split(".")[:2])
        except ValueError:
            return
        if parts and parts < MIN_RECOMMENDED_IOS:
            self.add_finding(
                "LOW", "Supports Outdated iOS Versions",
                f"MinimumOSVersion is {version}; older iOS releases no longer "
                f"receive security updates.",
                owasp_category="M1: Improper Platform Usage",
                recommendation=f"Raise the deployment target to iOS "
                               f"{MIN_RECOMMENDED_IOS[0]} or later where possible.",
            )

    def _check_file_sharing(self, info: Dict[str, Any]) -> None:
        if info.get("UIFileSharingEnabled") is True:
            in_place = info.get("LSSupportsOpeningDocumentsInPlace") is True
            self.add_finding(
                "LOW", "Documents Directory Exposed via File Sharing",
                "UIFileSharingEnabled is true, so the Documents directory is readable "
                "through Finder/the Files app" + (" and editable in place." if in_place else "."),
                owasp_category="M2: Insecure Data Storage", cwe="CWE-200",
                recommendation="Keep sensitive files out of Documents, or disable file sharing.",
            )

    # -- signing ----------------------------------------------------------
    def _load_profile(self, archive: zipfile.ZipFile, app_dir: str) -> Optional[Dict[str, Any]]:
        data = self._read(archive, app_dir + "embedded.mobileprovision", MAX_PLIST_BYTES)
        if data is None:
            return None
        start = data.find(b"<?xml")
        end = data.find(b"</plist>", start)
        if start == -1 or end == -1:
            return None
        profile = self._parse_plist(data[start:end + len(b"</plist>")])
        return profile if isinstance(profile, dict) else None

    def _check_signing(self, entitlements: Optional[Dict[str, Any]],
                       profile: Optional[Dict[str, Any]], metadata: Dict[str, Any]) -> None:
        entitlements = entitlements if isinstance(entitlements, dict) else {}
        metadata["entitlements"] = sorted(str(k) for k in entitlements)

        if entitlements.get("get-task-allow") is True:
            self.add_finding(
                "HIGH", "Debugging Entitlement Enabled (get-task-allow)",
                "The app is signed with get-task-allow, so debuggers can attach to it. "
                "This marks a development build.",
                owasp_category="M7: Client Code Quality", cwe="CWE-489",
                recommendation="Sign release builds with a distribution profile.",
            )
        if entitlements.get("aps-environment") == "development":
            self.add_finding(
                "LOW", "Development Push Notification Environment",
                "aps-environment is 'development'; release builds should use production.",
                owasp_category="M7: Client Code Quality",
            )

        if profile is None:
            metadata["provisioning"] = None
            return
        if profile.get("ProvisionsAllDevices") is True:
            kind = "enterprise"
        elif profile.get("ProvisionedDevices"):
            kind = "development" if entitlements.get("get-task-allow") is True else "ad-hoc"
        else:
            kind = "app-store"
        metadata["provisioning"] = {
            "type": kind,
            "name": profile.get("Name"),
            "team": profile.get("TeamName"),
            "expires": str(profile.get("ExpirationDate")) if profile.get("ExpirationDate") else None,
        }
        if kind == "enterprise":
            self.add_finding(
                "INFO", "Enterprise Distribution Profile",
                "The app is signed for in-house enterprise distribution and installs "
                "on any device that trusts the certificate.",
                owasp_category="M7: Client Code Quality",
            )

    # -- Mach-O binary ----------------------------------------------------
    def _analyze_binary(self, archive: zipfile.ZipFile, app_dir: str,
                        info: Dict[str, Any], metadata: Dict[str, Any]) -> Optional[macho.MachOSlice]:
        executable = info.get("CFBundleExecutable")
        data = (self._read(archive, app_dir + executable, MAX_BINARY_BYTES)
                if isinstance(executable, str) and executable else None)
        if data is None:
            self.add_finding(
                "INFO", "Main Executable Not Analyzed",
                "The executable named by CFBundleExecutable is missing or larger than "
                f"{MAX_BINARY_BYTES // (1024 * 1024)} MB.",
            )
            return None
        try:
            slices = macho.parse(data, probe=PROBE_SYMBOLS)
        except macho.MachOError as exc:
            self.add_finding("INFO", "Main Executable Not Parsed",
                             f"The executable could not be parsed as Mach-O: {exc}")
            return None

        metadata["architectures"] = [s.arch for s in slices]
        target = next((s for s in slices if s.arch == "arm64"), slices[0])
        metadata["encrypted"] = target.cryptid == 1 if target.cryptid is not None else None
        self._check_hardening(target)
        self._check_symbols(target.symbols)
        if target.cryptid != 1:
            self._scan_binary_strings(target.data)
        return target

    def _check_hardening(self, binary: macho.MachOSlice) -> None:
        symbols = binary.symbols
        swift = bool(symbols & SWIFT_SYMBOLS)

        if binary.is_executable and not binary.pie:
            self.add_finding(
                "HIGH", "Binary Not Built as PIE",
                "The executable lacks the MH_PIE flag, so ASLR cannot randomize its "
                "load address.",
                owasp_category="M7: Client Code Quality",
                recommendation="Build with -fPIE / -pie (the Xcode default).",
            )
        if not symbols & STACK_CANARY_SYMBOLS:
            self.add_finding(
                "LOW" if swift else "MEDIUM", "Stack Canaries Not Detected",
                "No __stack_chk_guard/__stack_chk_fail symbols were found."
                + (" Pure Swift code may legitimately omit them." if swift else ""),
                owasp_category="M7: Client Code Quality", cwe="CWE-121",
                recommendation="Compile C/Objective-C code with -fstack-protector-all.",
            )
        if not symbols & (ARC_SYMBOLS | SWIFT_SYMBOLS):
            self.add_finding(
                "LOW", "Automatic Reference Counting Not Detected",
                "No ARC runtime symbols were found; manual memory management is more "
                "prone to use-after-free bugs.",
                owasp_category="M7: Client Code Quality", cwe="CWE-416",
                recommendation="Enable ARC (-fobjc-arc).",
            )
        if binary.cryptid == 0:
            self.add_finding(
                "INFO", "Binary Not FairPlay-Encrypted",
                "cryptid is 0. Expected for development and ad-hoc builds; App Store "
                "builds are encrypted, and a decrypted copy is easier to reverse engineer.",
                owasp_category="M9: Reverse Engineering",
            )

    def _check_symbols(self, symbols) -> None:
        weak = sorted({WEAK_HASH_SYMBOLS[s] for s in symbols & set(WEAK_HASH_SYMBOLS)})
        if weak:
            self.add_finding(
                "MEDIUM", "Weak Hash Algorithms Referenced",
                f"The binary calls CommonCrypto {', '.join(weak)}. These are unsafe for "
                f"passwords, signatures, or integrity checks.",
                owasp_category="M5: Insufficient Cryptography", cwe="CWE-328",
                recommendation="Use SHA-256 or stronger; use a KDF for passwords.",
            )
        if symbols & INSECURE_RANDOM_SYMBOLS:
            self.add_finding(
                "LOW", "Insecure Random Number Generator Referenced",
                f"The binary uses {', '.join(sorted(s.lstrip('_') for s in symbols & INSECURE_RANDOM_SYMBOLS))}, "
                f"which is predictable.",
                owasp_category="M5: Insufficient Cryptography", cwe="CWE-338",
                recommendation="Use SecRandomCopyBytes for security-sensitive values.",
            )
        if symbols & BANNED_C_SYMBOLS:
            self.add_finding(
                "LOW", "Unsafe C Functions Referenced",
                f"The binary uses {', '.join(sorted(s.lstrip('_') for s in symbols & BANNED_C_SYMBOLS))}, "
                f"which do no bounds checking.",
                owasp_category="M7: Client Code Quality", cwe="CWE-676",
                recommendation="Use bounded alternatives such as strlcpy and snprintf.",
            )
        if symbols & LOGGING_SYMBOLS:
            self.add_finding(
                "INFO", "NSLog Usage Detected",
                "NSLog output is persisted in the device log. Make sure no sensitive "
                "data is logged in release builds.",
                owasp_category="M7: Client Code Quality", cwe="CWE-532",
            )
        if symbols & UIWEBVIEW_SYMBOLS:
            self.add_finding(
                "MEDIUM", "Deprecated UIWebView in Use",
                "UIWebView is deprecated and lacks the security controls of WKWebView.",
                owasp_category="M1: Improper Platform Usage",
                recommendation="Migrate to WKWebView.",
            )
        if symbols & WEAK_KEYCHAIN_SYMBOLS:
            self.add_finding(
                "MEDIUM", "Keychain Items Accessible While Locked",
                "kSecAttrAccessibleAlways* is referenced, making keychain items readable "
                "even when the device is locked.",
                owasp_category="M2: Insecure Data Storage", cwe="CWE-312",
                recommendation="Use kSecAttrAccessibleWhenUnlockedThisDeviceOnly or stricter.",
            )

    def _scan_binary_strings(self, data: bytes) -> None:
        strings = re.findall(rb"[\x20-\x7e]{12,}", data[:MAX_BINARY_SCAN_BYTES])
        text = b"\n".join(strings).decode("ascii")
        seen = set()
        for hit in scan_text(text):
            if (hit["match_type"] != "value" or hit["category"] not in BINARY_SECRET_CATEGORIES
                    or hit["category"] in seen):
                continue
            seen.add(hit["category"])
            self._add_secret(hit, "main executable")

    # -- bundle resources -------------------------------------------------
    def _check_resources(self, archive: zipfile.ZipFile, app_dir: str) -> None:
        key_bundles: List[str] = []
        databases: List[str] = []
        scanned = 0
        for member in archive.infolist():
            if member.is_dir() or not member.filename.startswith(app_dir):
                continue
            relative = member.filename[len(app_dir):]
            ext = posixpath.splitext(relative.lower())[1]
            if ext in KEY_BUNDLE_EXTENSIONS:
                key_bundles.append(relative)
            elif ext in DATABASE_EXTENSIONS:
                databases.append(relative)
            elif ext in TEXT_EXTENSIONS and member.file_size <= MAX_TEXT_BYTES:
                if scanned >= MAX_RESOURCE_FILES:
                    continue
                scanned += 1
                self._scan_resource(archive, member.filename, relative, ext)

        if key_bundles:
            self.add_finding(
                "MEDIUM", "PKCS#12 Key Bundle Shipped in App",
                f"Bundled key containers: {', '.join(key_bundles)}. Anything in the app "
                f"bundle can be extracted by anyone with the IPA.",
                owasp_category="M5: Insufficient Cryptography", cwe="CWE-798",
                recommendation="Do not ship private keys; provision them at runtime "
                               "into the Keychain.",
            )
        if databases:
            self.add_finding(
                "LOW", "Database Files Bundled",
                f"Bundled databases: {', '.join(databases)}. Verify they hold no "
                f"sensitive seed data.",
                owasp_category="M2: Insecure Data Storage",
            )

    def _scan_resource(self, archive: zipfile.ZipFile, name: str, relative: str, ext: str) -> None:
        data = self._read(archive, name, MAX_TEXT_BYTES)
        if data is None:
            return
        parsed = None
        if ext == ".plist":
            parsed = self._parse_plist(data)
        elif ext == ".json":
            try:
                parsed = json.loads(data)
            except ValueError:
                parsed = None
        # Flatten structured files to `key = value` lines so key-based secret
        # patterns match regardless of the file's quoting style.
        text = "\n".join(_flatten(parsed)) if parsed is not None else None
        if text is None:
            text = data.decode("utf-8", errors="replace")

        seen = set()
        for hit in scan_text(text):
            if hit["category"] in RESOURCE_SKIP_CATEGORIES or hit["category"] in seen:
                continue
            seen.add(hit["category"])
            self._add_secret(hit, relative)

    def _add_secret(self, hit: Dict[str, str], location: str) -> None:
        if self._secret_findings >= MAX_SECRET_FINDINGS:
            self._secret_truncated = True
            return
        self._secret_findings += 1
        self.add_finding(
            hit["severity"], f"Potential Hardcoded Secret ({hit['category']})",
            f"{location}: {hit['excerpt']}",
            owasp_category="M5: Insufficient Cryptography", cwe="CWE-798",
            recommendation="Never ship secrets in the app bundle; fetch them from a "
                           "backend or store them in the Keychain at runtime.",
        )
