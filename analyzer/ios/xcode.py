"""
Static security analysis of Xcode projects (source tree).

Accepts a project directory, a .xcodeproj, or a .xcworkspace and checks:
  - release build settings (ARC, stack protection, PIE, DEBUG flags,
    testability, optimization), resolved through .xcconfig layering
  - each app target's Info.plist (file or INFOPLIST_KEY_* settings) and
    entitlements file, using the same checks as IPA analysis
  - Swift Package references pinned to branches or fetched over HTTP
  - Swift/Objective-C/C source for insecure API usage and hardcoded secrets
  - config files (.xcconfig, .plist, .json, .env, ...) for secrets

Dependency and test directories (Pods, Carthage, .build, *Tests, ...) are
skipped so findings point at the project's own code.
"""

import os
import re
from collections import namedtuple
from typing import Any, Dict, List, Optional

from ..dynamic.patterns import redact, scan_text
from ..owasp import label
from .checks import (
    HIGH_CONFIDENCE_SECRET_CATEGORIES, REQUIRED_REASON_CATEGORIES, TEXT_EXTENSIONS, IOSChecks,
    parse_plist, secret_hits, usage_permissions,
)
from .pbxproj import XcodeProject, as_text, as_tokens, expand

MAX_SOURCE_BYTES = 2 * 1024 * 1024
MAX_PLIST_BYTES = 8 * 1024 * 1024
MAX_FILES = 20000
MAX_LOCATIONS_SHOWN = 10
PROJECT_SEARCH_DEPTH = 3

SOURCE_EXTENSIONS = {".swift", ".m", ".mm", ".h", ".c", ".cc", ".cpp", ".hpp"}
CONFIG_EXTENSIONS = (TEXT_EXTENSIONS - {".strings", ".html", ".htm"}) | {".xcconfig"}
EXCLUDED_DIRS = {
    "Pods", "Carthage", ".build", "build", "DerivedData", "node_modules",
    "SourcePackages", "vendor", "Vendor", "ThirdParty", "Third-Party", "third_party",
    "3rdParty", "__pycache__",
}
EXCLUDED_DIR_SUFFIXES = (
    "Tests", ".xcodeproj", ".xcworkspace", ".xcassets", ".app", ".framework",
    ".xcframework", ".bundle", ".lproj",
)
APP_PRODUCT_MARKERS = ("application", "app-extension", "extensionkit-extension", "watchkit")
TEST_PRODUCT_MARKERS = ("unit-test", "ui-testing")

# (OWASP Mobile Top 10 2024 category, MASVS v2 group) pairs used by the rules.
CRYPTO = ("M10", "MASVS-CRYPTO")
NETWORK = ("M5", "MASVS-NETWORK")
STORAGE = ("M9", "MASVS-STORAGE")
INPUT = ("M4", "MASVS-CODE")
PLATFORM = ("M8", "MASVS-PLATFORM")
PRIVACY_PLATFORM = ("M6", "MASVS-PLATFORM")
HARDENING = ("M7", "MASVS-CODE")
OBFUSCATION = ("M7", "MASVS-RESILIENCE")
MISCONFIG = ("M8", "MASVS-CODE")
DEBUGGABLE = ("M8", "MASVS-RESILIENCE")
AUTH = ("M3", "MASVS-AUTH")
DEEP_LINK = ("M4", "MASVS-PLATFORM")

# code_only rules match against the line with string-literal text removed
# (interpolations kept), so words inside messages don't count; exclude skips
# lines that match a second pattern.
Rule = namedtuple("Rule", "id pattern severity title owasp cwe recommendation code_only exclude",
                  defaults=(False, None))

_SENSITIVE = r"(?:password|passwd|token|secret|api_?key|credential|session_?(?:id|token|key))|\bpin\b"
_LOG_CALL = re.compile(r"\b\w*[Ll]og\w*\s*\(|\bprint\s*\(")
_STRING_LITERAL = re.compile(r'"(?:[^"\\]|\\.)*"')
_INTERPOLATION = re.compile(r"\\\(([^)]*)\)")

SOURCE_RULES = [
    Rule("weak_hash", re.compile(r"\bCC_(?:MD2|MD4|MD5|SHA1)\s*\(|\bInsecure\.(?:MD5|SHA1)\b"),
         "MEDIUM", "Weak Hash Algorithm Used", CRYPTO, "CWE-328",
         "Use SHA-256 or stronger (CryptoKit SHA256); use a key-derivation function for passwords."),
    Rule("weak_cipher", re.compile(r"\bkCCAlgorithm(?:DES|3DES|RC4|RC2|Blowfish|CAST)\b|\bkCCOptionECBMode\b"),
         "HIGH", "Weak Cipher or ECB Mode Used", CRYPTO, "CWE-327",
         "Use AES-GCM (CryptoKit AES.GCM) or ChaChaPoly."),
    Rule("insecure_random", re.compile(r"(?<![\w.])(?:s?rand|s?random|drand48)\s*\("),
         "LOW", "Insecure Random Number Generator Used", CRYPTO, "CWE-338",
         "Use SecRandomCopyBytes or SystemRandomNumberGenerator for security-sensitive values."),
    Rule("tls_disabled", re.compile(
        r"allowsAnyHTTPSCertificate|allowInvalidCertificates\s*=\s*(?:YES|true)"
        r"|validatesDomainName\s*=\s*(?:NO|false)|kCFStreamSSLValidatesCertificateChain"
        r"|\bDisabled(?:Trust)?Evaluator\b|\.disableEvaluation\b"),
         "HIGH", "TLS Certificate Validation Disabled", NETWORK, "CWE-295",
         "Keep the system's default trust evaluation. For pinning, evaluate the trust "
         "(SecTrustEvaluateWithError) before comparing keys."),
    Rule("userdefaults_secret", re.compile(r"(?i)\b(?:NS)?UserDefaults\b.*(?:" + _SENSITIVE + ")"),
         "MEDIUM", "Sensitive Data in UserDefaults", STORAGE, "CWE-312",
         "UserDefaults is an unencrypted plist; store secrets in the Keychain."),
    Rule("keychain_always", re.compile(r"\bkSecAttrAccessibleAlways(?:ThisDeviceOnly)?\b"),
         "MEDIUM", "Keychain Items Accessible While Locked", STORAGE, "CWE-312",
         "Use kSecAttrAccessibleWhenUnlockedThisDeviceOnly or stricter."),
    Rule("no_file_protection", re.compile(
        r"\bNSFileProtectionNone\b|\.noFileProtection\b|FileProtectionType\.none\b"
        r"|\bNSDataWritingFileProtectionNone\b"),
         "MEDIUM", "File Protection Disabled", STORAGE, "CWE-311",
         "Write sensitive files with .completeFileProtection."),
    Rule("sensitive_log", re.compile(
        r"(?i)\b(?:print|debugPrint|NSLog|os_log|logger\.\w+|log\.\w+)\s*\(.*(?:" + _SENSITIVE + ")"),
         "MEDIUM", "Sensitive Data Logged", STORAGE, "CWE-532",
         "Never log credentials or tokens; device logs can be read off the device.",
         code_only=True),
    Rule("cleartext_url", re.compile(
        r'"http://(?!localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]|www\.w3\.org|schemas\.'
        r'|ns\.adobe\.com|www\.apple\.com/DTDs)[^"\s]+'),
         "LOW", "Cleartext HTTP URL in Source", NETWORK, "CWE-319", "Use HTTPS."),
    Rule("uiwebview", re.compile(r"\bUIWebView\b"),
         "MEDIUM", "Deprecated UIWebView in Use", PLATFORM, None, "Migrate to WKWebView."),
    Rule("webview_file_access", re.compile(r"allow(?:File|Universal)AccessFromFileURLs"),
         "MEDIUM", "WKWebView File URL Access Enabled", PLATFORM, "CWE-200",
         "Do not let web content loaded from file URLs read other local files."),
    Rule("sql_injection", re.compile(
        r'(?i)"(?:SELECT\b[^"]*\bFROM|INSERT\s+(?:OR\s+\w+\s+)?INTO|UPDATE\s+\S+\s+SET|DELETE\s+FROM'
        r'|REPLACE\s+INTO)\b[^"]*(?:\\\(|%@|%s|"\s*\+)'),
         "MEDIUM", "SQL Query Built with String Interpolation", INPUT, "CWE-89",
         "Use parameterized statements (sqlite3_bind_* or your ORM's bindings).",
         exclude=_LOG_CALL),
    Rule("biometry_any", re.compile(r"\.biometryAny\b|kSecAccessControl(?:BiometryAny|TouchIDAny)\b"),
         "LOW", "Biometric Keychain Item Accepts New Enrollments", AUTH, "CWE-287",
         "Use .biometryCurrentSet so enrolling a new face or fingerprint invalidates the item."),
    Rule("insecure_deserialization", re.compile(
        r"\bunarchiveObject\s*\(\s*with|\bunarchiveObjectWith(?:Data|File)\b"
        r"|\bunarchiveTopLevelObjectWithData\b|requiresSecureCoding\s*=\s*(?:false|NO)\b"),
         "MEDIUM", "Insecure Deserialization", INPUT, "CWE-502",
         "Use unarchivedObject(ofClass:from:) with NSSecureCoding classes."),
    Rule("js_injection", re.compile(
        r'evaluateJavaScript\s*\(\s*"[^"]*\\\(|(?:stringByEvaluatingJavaScriptFromString|evaluateJavaScript):'
        r'\s*\[NSString\s+stringWithFormat'),
         "MEDIUM", "JavaScript Built with String Interpolation", INPUT, "CWE-79",
         "Pass data to web content with callAsyncJavaScript(_:arguments:) or JSON-encode it."),
    Rule("predicate_injection", re.compile(
        r'NSPredicate\s*\(\s*format\s*:\s*"[^"]*\\\(|predicateWithFormat:\s*\[NSString\s+stringWithFormat'),
         "MEDIUM", "NSPredicate Built with String Interpolation", INPUT, "CWE-943",
         "Pass values as format arguments (%@, %K) instead of interpolating them."),
    Rule("deep_link_handler", re.compile(
        r"func\s+application\s*\(.*\bopen\s+url\s*:|\.onOpenURL\s*[({]|openURLContexts"
        r"|func\s+application\s*\(.*\bcontinue\s+userActivity\s*:|\)\s*\w+\s+openURL:\s*\(NSURL"
        r"|continueUserActivity:"),
         "INFO", "Deep Link Entry Points", DEEP_LINK, "CWE-939",
         "Validate the scheme, host, path, and every parameter in each handler, and never "
         "perform a sensitive action from a link without user confirmation."),
    Rule("pasteboard", re.compile(r"\bUIPasteboard\.general\b|\[UIPasteboard generalPasteboard\]"),
         "INFO", "General Pasteboard Used", PRIVACY_PLATFORM, "CWE-200",
         "Keep sensitive data off the general pasteboard, or set localOnly and an expiration."),
]

TRUST_RULE = Rule(
    "trust_without_evaluation", None, "HIGH", "Server Trust Accepted Without Evaluation",
    NETWORK, "CWE-295",
    "Call SecTrustEvaluateWithError (or use performDefaultHandling) before creating "
    "URLCredential(trust:).")
_TRUST_CREDENTIAL = re.compile(r"URLCredential\s*\(\s*trust\s*:|credentialForTrust\s*:")
_TRUST_EVALUATION = re.compile(r"SecTrustEvaluate|performDefaultHandling")

# Project-wide signals: whether a control or API appears anywhere in the code.
SIGNALS = {
    "jailbreak": re.compile(r"(?i)cydia://|/Applications/Cydia\.app|sileo://|MobileSubstrate"
                            r"|IOSSecuritySuite|jailbr[eo]"),
    "anti_debug": re.compile(r"\bptrace\b|PT_DENY_ATTACH|P_TRACED|amIDebugged|isDebuggerAttached"),
    "attestation": re.compile(r"\bDCAppAttestService\b|\bDCDevice\b"),
    "lacontext": re.compile(r"\bevaluatePolicy\b"),
    "access_control": re.compile(r"\bSecAccessControlCreateWithFlags\b|\.biometryCurrentSet\b"
                                 r"|\.biometryAny\b|\.userPresence\b|\bkSecAccessControl"),
    "NSPrivacyAccessedAPICategoryUserDefaults": re.compile(r"\b(?:NS)?UserDefaults\b|@AppStorage\b"),
    "NSPrivacyAccessedAPICategoryFileTimestamp": re.compile(
        r"\b(?:creationDate|modificationDate|contentModificationDate(?:Key)?|creationDateKey"
        r"|fileModificationDate|NSFileCreationDate|NSFileModificationDate)\b"
        r"|\b[fl]?stat\s*\(|\bgetattrlist(?:bulk)?\s*\("),
    "NSPrivacyAccessedAPICategorySystemBootTime": re.compile(r"\bsystemUptime\b|\bmach_absolute_time\s*\("),
    "NSPrivacyAccessedAPICategoryDiskSpace": re.compile(
        r"\bvolume(?:Available|Total)Capacity\w*|\bNSFileSystem(?:Free)?Size\b|\.systemFreeSize\b"
        r"|\.systemSize\b|\bf?statv?fs\s*\("),
    "NSPrivacyAccessedAPICategoryActiveKeyboards": re.compile(r"\bactiveInputModes\b"),
}
MAX_SIGNAL_LOCATIONS = 5
PRIVACY_MANIFEST = "PrivacyInfo.xcprivacy"

_SECRET_LITERAL = re.compile(
    r"(?i)\b(\w*(?:password|passwd|secret|api_?key|access_?token|auth_?token|private_?key)\w*)"
    r"\s*(?::\s*[\w.]+[?!]?\s*)?=\s*@?\"([^\"\\\s]{6,})\"")
_IDENTIFIER_SUFFIXES = ("name", "field", "label", "title", "placeholder", "identifier",
                        "url", "endpoint", "path", "prompt", "message", "text", "hint", "key")
_REVERSE_DNS = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)+")
_SECRET_PREFILTER = ("AKIA", "AIza", "eyJ", "PRIVATE KEY")

SETTING_RULES = {
    "pie_disabled": ("HIGH", "PIE Disabled in Linker Flags", HARDENING, None,
                     "Remove -no_pie so the app can use ASLR."),
    "arc_disabled": ("MEDIUM", "ARC Disabled", HARDENING, "CWE-416",
                     "Set CLANG_ENABLE_OBJC_ARC = YES."),
    "stack_protector_disabled": ("MEDIUM", "Stack Protection Disabled", HARDENING, "CWE-121",
                                 "Remove -fno-stack-protector from compiler flags."),
    "debug_flag": ("MEDIUM", "DEBUG Compilation Flag in Release Configuration", MISCONFIG, "CWE-489",
                   "Remove DEBUG from release flags; otherwise #if DEBUG code ships to users."),
    "testability": ("LOW", "Testability Enabled in Release Configuration", DEBUGGABLE, None,
                    "Set ENABLE_TESTABILITY = NO for release builds."),
    "unoptimized": ("LOW", "Release Configuration Built Without Optimization", OBFUSCATION, None,
                    "Unoptimized release builds suggest a debug build is shipped; enable optimization."),
}


def _release_configs(names: List[str]) -> List[str]:
    release = [n for n in names if re.search(r"(?i)release|prod|appstore|distribution", n)]
    return release or [n for n in names if "debug" not in n.lower()]


def _setting_issues(settings: Dict[str, Any]) -> List[str]:
    issues = []
    if any("no_pie" in tok for tok in as_tokens(settings.get("OTHER_LDFLAGS"))):
        issues.append("pie_disabled")
    if as_text(settings.get("CLANG_ENABLE_OBJC_ARC")) == "NO":
        issues.append("arc_disabled")
    cflags = as_tokens(settings.get("OTHER_CFLAGS")) + as_tokens(settings.get("OTHER_CPLUSPLUSFLAGS"))
    if "-fno-stack-protector" in cflags:
        issues.append("stack_protector_disabled")
    defines = as_tokens(settings.get("GCC_PREPROCESSOR_DEFINITIONS"))
    conditions = as_tokens(settings.get("SWIFT_ACTIVE_COMPILATION_CONDITIONS"))
    if ("DEBUG" in conditions
            or any(d == "DEBUG" or (d.startswith("DEBUG=") and d != "DEBUG=0") for d in defines)):
        issues.append("debug_flag")
    if as_text(settings.get("ENABLE_TESTABILITY")) == "YES":
        issues.append("testability")
    if (as_text(settings.get("SWIFT_OPTIMIZATION_LEVEL")) == "-Onone"
            or as_text(settings.get("GCC_OPTIMIZATION_LEVEL")) == "0"):
        issues.append("unoptimized")
    return issues


def _yes_no(value: Any) -> Any:
    return {"YES": True, "NO": False}.get(value, value) if isinstance(value, str) else value


def _excluded_dir(name: str) -> bool:
    return name in EXCLUDED_DIRS or name.startswith(".") or name.endswith(EXCLUDED_DIR_SUFFIXES)


def _version_key(version: Any):
    try:
        return tuple(int(p) for p in str(version).split("."))
    except ValueError:
        return None


class XcodeProjectAnalyzer(IOSChecks):
    """Static analyzer for Xcode project directories."""

    file_type = "XCODE"

    def __init__(self, path: str):
        self.path = os.path.abspath(path.rstrip(os.sep))
        self._init_checks()
        self._seen_secrets = set()
        self._signals: Dict[str, List[str]] = {}
        self._manifests: List[Dict[str, Any]] = []

    def analyze(self) -> Dict[str, Any]:
        if self.path.endswith((".xcodeproj", ".xcworkspace")):
            root = os.path.dirname(self.path)
        else:
            root = self.path
        if not os.path.isdir(root):
            raise ValueError(f"{self.path} is not an Xcode project or directory")

        projects = self._find_projects(root)
        if not projects:
            raise ValueError(f"no .xcodeproj found in {root}")

        metadata: Dict[str, Any] = {
            "platform": "iOS", "projects": [], "targets": [], "swift_packages": [],
            "permissions": [], "excluded_dirs": sorted(EXCLUDED_DIRS) + ["*Tests"],
        }
        setting_hits: Dict[str, List[str]] = {}
        for project_path in projects:
            try:
                project = XcodeProject(project_path)
            except (OSError, ValueError) as exc:
                self.add_finding("INFO", "Xcode Project Not Parsed",
                                 f"{os.path.relpath(project_path, root)}: {exc}")
                continue
            metadata["projects"].append(os.path.relpath(project_path, root))
            self._analyze_project(project, metadata, setting_hits)

        for rule_id, contexts in setting_hits.items():
            severity, title, owasp, cwe, recommendation = SETTING_RULES[rule_id]
            self.add_finding(severity, title, "Affected build configurations: " + ", ".join(contexts) + ".",
                             owasp_category=label(owasp[0]), masvs=owasp[1], cwe=cwe,
                             recommendation=recommendation)

        total_bytes = self._scan_tree(root, metadata)
        apps = [t for t in metadata["targets"] if t.get("is_app")]
        if apps:
            self._check_app_controls(metadata)
        self.finish_secrets()

        primary = apps[0] if apps else (metadata["targets"][0] if metadata["targets"] else {})
        versions = [t["deployment_target"] for t in apps if _version_key(t.get("deployment_target"))]
        metadata.update({
            "package_name": primary.get("bundle_id"),
            "bundle_id": primary.get("bundle_id"),
            "app_name": primary.get("name"),
            "version_name": primary.get("version"),
            "version_code": primary.get("build"),
            "min_os_version": min(versions, key=_version_key) if versions else None,
            "permissions": sorted(set(metadata["permissions"])),
        })
        return {
            "file_path": self.path,
            "file_type": self.file_type,
            "file_hash": {},
            "file_size": total_bytes,
            "findings": self.findings,
            "metadata": metadata,
        }

    # -- project discovery ------------------------------------------------
    def _find_projects(self, root: str) -> List[str]:
        if self.path.endswith(".xcodeproj"):
            return [self.path]
        found = []
        base_depth = root.rstrip(os.sep).count(os.sep)
        for dirpath, dirnames, _ in os.walk(root):
            depth = dirpath.rstrip(os.sep).count(os.sep) - base_depth
            keep = []
            for d in dirnames:
                if d.endswith(".xcodeproj"):
                    found.append(os.path.join(dirpath, d))
                elif depth < PROJECT_SEARCH_DEPTH and not _excluded_dir(d):
                    keep.append(d)
            dirnames[:] = keep
        return sorted(found)

    # -- project settings -------------------------------------------------
    def _analyze_project(self, project: XcodeProject, metadata: Dict[str, Any],
                         setting_hits: Dict[str, List[str]]) -> None:
        for target in project.native_targets():
            product_type = str(target.get("productType") or "")
            if any(m in product_type for m in TEST_PRODUCT_MARKERS):
                continue
            name = str(target.get("name") or "?")
            configs = project.target_settings(target)
            if not configs:
                continue
            release = _release_configs(list(configs))
            for config_name in release:
                for issue in _setting_issues(configs[config_name]):
                    setting_hits.setdefault(issue, []).append(f"{name} ({config_name})")

            settings = configs[release[0]] if release else next(iter(configs.values()))
            variables = project.path_variables(target, settings)
            is_app = any(m in product_type for m in APP_PRODUCT_MARKERS)
            info: Dict[str, Any] = {}
            if is_app:
                info = self._target_info(project, target, settings)
                start = len(self.findings)
                self.check_ats(info)
                self.check_url_schemes(info)
                permissions = usage_permissions(info)
                metadata["permissions"].extend(permissions)
                self.check_permissions(permissions)
                self.check_file_sharing(info)
                self.check_min_os(settings.get("IPHONEOS_DEPLOYMENT_TARGET"))
                entitlements = self._load_plist(project.setting_path(target, settings, "CODE_SIGN_ENTITLEMENTS"))
                if isinstance(entitlements, dict):
                    self.check_entitlements(entitlements)
                self.tag_findings_since(start, f"target {name}")

            metadata["targets"].append({
                "name": name,
                "product_type": product_type,
                "is_app": is_app,
                "bundle_id": expand(settings.get("PRODUCT_BUNDLE_IDENTIFIER", ""), settings, variables) or None,
                "version": as_text(settings.get("MARKETING_VERSION")) or info.get("CFBundleShortVersionString"),
                "build": as_text(settings.get("CURRENT_PROJECT_VERSION")) or info.get("CFBundleVersion"),
                "deployment_target": as_text(settings.get("IPHONEOS_DEPLOYMENT_TARGET")) or None,
                "configurations_checked": release,
            })

        self._check_packages(project, metadata)

    def _target_info(self, project: XcodeProject, target: Dict[str, Any],
                     settings: Dict[str, Any]) -> Dict[str, Any]:
        """Merge the target's Info.plist file with its INFOPLIST_KEY_* settings."""
        info: Dict[str, Any] = {}
        plist = self._load_plist(project.setting_path(target, settings, "INFOPLIST_FILE"))
        if isinstance(plist, dict):
            info.update(plist)
        for key, value in settings.items():
            if key.startswith("INFOPLIST_KEY_"):
                info.setdefault(key[len("INFOPLIST_KEY_"):], _yes_no(value))
        return info

    @staticmethod
    def _load_plist(path: Optional[str]) -> Optional[Any]:
        if not path or not os.path.isfile(path) or os.path.getsize(path) > MAX_PLIST_BYTES:
            return None
        with open(path, "rb") as fh:
            return parse_plist(fh.read())

    def _check_packages(self, project: XcodeProject, metadata: Dict[str, Any]) -> None:
        branch_pinned, cleartext = [], []
        for package in project.swift_packages():
            url = str(package.get("repositoryURL") or "")
            requirement = package.get("requirement") if isinstance(package.get("requirement"), dict) else {}
            kind = requirement.get("kind")
            metadata["swift_packages"].append({"url": url, "requirement": kind,
                                               "version": requirement.get("version")
                                               or requirement.get("minimumVersion")
                                               or requirement.get("branch")
                                               or requirement.get("revision")})
            if kind == "branch":
                branch_pinned.append(f"{url} ({requirement.get('branch')})")
            if url.startswith("http://"):
                cleartext.append(url)
        if branch_pinned:
            self.add_finding(
                "LOW", "Swift Package Tracks a Branch",
                "These packages follow a branch, so any new commit is pulled into the "
                "next build unreviewed: " + ", ".join(branch_pinned) + ".",
                owasp_category=label("M2"), masvs="MASVS-CODE", cwe="CWE-1357",
                recommendation="Pin packages to a version or exact revision.",
            )
        if cleartext:
            self.add_finding(
                "MEDIUM", "Swift Package Fetched over HTTP",
                "These package URLs use cleartext HTTP and can be tampered with in "
                "transit: " + ", ".join(cleartext) + ".",
                owasp_category=label("M2"), masvs="MASVS-CODE", cwe="CWE-494",
                recommendation="Use HTTPS or SSH repository URLs.",
            )

    # -- source and config scanning ----------------------------------------
    def _scan_tree(self, root: str, metadata: Dict[str, Any]) -> int:
        locations: Dict[str, List[str]] = {}
        scanned = skipped_large = total_bytes = 0
        truncated = False
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not _excluded_dir(d))
            for filename in sorted(filenames):
                full = os.path.join(dirpath, filename)
                if os.path.islink(full):
                    continue
                if filename == PRIVACY_MANIFEST:
                    manifest = self._load_plist(full)
                    if isinstance(manifest, dict):
                        self._manifests.append({"path": os.path.relpath(full, root), "data": manifest})
                    continue
                ext = os.path.splitext(filename.lower())[1]
                is_env = filename == ".env" or filename.startswith(".env.")
                if ext in SOURCE_EXTENSIONS:
                    kind = "source"
                elif ext in CONFIG_EXTENSIONS or is_env:
                    kind = "config"
                else:
                    continue
                size = os.path.getsize(full)
                if size > MAX_SOURCE_BYTES:
                    skipped_large += 1
                    continue
                if scanned >= MAX_FILES:
                    truncated = True
                    break
                scanned += 1
                total_bytes += size
                with open(full, "rb") as fh:
                    data = fh.read()
                relative = os.path.relpath(full, root)
                if kind == "source":
                    self._scan_source(data.decode("utf-8", errors="replace"), relative, locations)
                else:
                    for hit in secret_hits(data, ext):
                        self._add_secret_once(hit, relative, relative)
            if truncated:
                break

        for rule in SOURCE_RULES + [TRUST_RULE]:
            found = locations.get(rule.id)
            if not found:
                continue
            shown = ", ".join(found[:MAX_LOCATIONS_SHOWN])
            more = f", and {len(found) - MAX_LOCATIONS_SHOWN} more" if len(found) > MAX_LOCATIONS_SHOWN else ""
            self.add_finding(rule.severity, rule.title,
                             f"Found {len(found)} occurrence(s): {shown}{more}.",
                             owasp_category=label(rule.owasp[0]), masvs=rule.owasp[1], cwe=rule.cwe,
                             recommendation=rule.recommendation)

        metadata.update({"files_scanned": scanned, "files_skipped_too_large": skipped_large,
                         "file_limit_reached": truncated})
        return total_bytes

    def _scan_source(self, text: str, relative: str, locations: Dict[str, List[str]]) -> None:
        for number, line in enumerate(text.splitlines(), 1):
            stripped = line.lstrip()
            if stripped.startswith(("//", "/*", "*")):
                continue
            code = None
            for rule in SOURCE_RULES:
                if rule.code_only:
                    code = code if code is not None else _strip_literals(line)
                    target = code
                else:
                    target = line
                if rule.pattern.search(target) and not (rule.exclude and rule.exclude.search(line)):
                    locations.setdefault(rule.id, []).append(f"{relative}:{number}")
            for hit in self._source_secrets(line):
                self._add_secret_once(hit, relative, f"{relative}:{number}")
            for name, pattern in SIGNALS.items():
                if pattern.search(line):
                    found = self._signals.setdefault(name, [])
                    if len(found) < MAX_SIGNAL_LOCATIONS:
                        found.append(f"{relative}:{number}")

        credential = _TRUST_CREDENTIAL.search(text)
        if credential and not _TRUST_EVALUATION.search(text):
            number = text.count("\n", 0, credential.start()) + 1
            locations.setdefault(TRUST_RULE.id, []).append(f"{relative}:{number}")

    def _check_app_controls(self, metadata: Dict[str, Any]) -> None:
        """Project-wide privacy, authentication, and resilience checks."""
        signals = self._signals
        used = {cat for cat in REQUIRED_REASON_CATEGORIES if cat in signals}
        metadata["privacy_manifests"] = [m["path"] for m in self._manifests]
        self.check_privacy_manifest(self._merged_manifest(), used,
                                    "NSUserTrackingUsageDescription" in metadata["permissions"])
        if "lacontext" in signals and "access_control" not in signals:
            self.check_biometrics(" Used at: " + ", ".join(signals["lacontext"]) + ".")
        self.check_resilience("jailbreak" in signals, "anti_debug" in signals,
                              "attestation" in signals)

    def _merged_manifest(self) -> Optional[Dict[str, Any]]:
        """Combine the project's privacy manifests (one per target is common)."""
        if not self._manifests:
            return None
        merged: Dict[str, Any] = {"NSPrivacyAccessedAPITypes": [], "NSPrivacyTrackingDomains": []}
        for manifest in (m["data"] for m in self._manifests):
            for key in ("NSPrivacyAccessedAPITypes", "NSPrivacyTrackingDomains"):
                if isinstance(manifest.get(key), list):
                    merged[key].extend(manifest[key])
            if manifest.get("NSPrivacyTracking") is True:
                merged["NSPrivacyTracking"] = True
        return merged

    @staticmethod
    def _source_secrets(line: str) -> List[Dict[str, str]]:
        hits = []
        match = _SECRET_LITERAL.search(line)
        if match and not _looks_like_placeholder(match.group(1), match.group(2)):
            hits.append({"category": "Hardcoded Credential", "severity": "HIGH",
                         "match_type": "key-value",
                         "excerpt": f"{match.group(1)} = {redact(match.group(2))}"})
        if any(marker in line for marker in _SECRET_PREFILTER):
            hits.extend(h for h in scan_text(line)
                        if h["match_type"] == "value" and h["category"] in HIGH_CONFIDENCE_SECRET_CATEGORIES)
        return hits

    def _add_secret_once(self, hit: Dict[str, str], file_key: str, location: str) -> None:
        key = (hit["category"], file_key)
        if key not in self._seen_secrets:
            self._seen_secrets.add(key)
            self.add_secret(hit, location)


def _strip_literals(line: str) -> str:
    """Drop string-literal text but keep interpolated expressions."""
    return _STRING_LITERAL.sub(
        lambda m: " " + " ".join(_INTERPOLATION.findall(m.group(0))) + " ", line)


def _looks_like_placeholder(identifier: str, value: str) -> bool:
    ident, low = identifier.lower(), value.lower()
    if ident.endswith(_IDENTIFIER_SUFFIXES) and not re.search(r"(api|private|secret)_?key$", ident):
        return True
    return (low.startswith("$(") or any(w in low for w in ("your", "example", "placeholder", "changeme"))
            or set(low) <= set("x*-_.") or low in {"password", "secret", "token", "apikey", "api_key"}
            or bool(_REVERSE_DNS.fullmatch(low)))
