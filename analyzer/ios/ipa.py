"""
Static security analysis of iOS application archives (.ipa).

Checks follow the OWASP Mobile Top 10 and MASVS: App Transport Security
configuration, URL schemes, privacy permissions, entitlements and provisioning
profile, Mach-O binary hardening, risky API usage, and hardcoded secrets in the
bundle. The archive is untrusted input: members are read in memory with size
limits and never extracted to disk.
"""

import hashlib
import os
import posixpath
import re
import zipfile
from typing import Any, Dict, List, Optional

from ..dynamic.patterns import scan_text
from ..owasp import label
from . import macho
from .checks import (
    HIGH_CONFIDENCE_SECRET_CATEGORIES, TEXT_EXTENSIONS, IOSChecks, parse_plist,
    secret_hits, usage_permissions,
)

MAX_PLIST_BYTES = 8 * 1024 * 1024
MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_BINARY_BYTES = 512 * 1024 * 1024
MAX_BINARY_SCAN_BYTES = 64 * 1024 * 1024
MAX_RESOURCE_FILES = 5000

KEY_BUNDLE_EXTENSIONS = {".p12", ".pfx"}
DATABASE_EXTENSIONS = {".sqlite", ".sqlite3", ".db", ".realm"}

STACK_CANARY_SYMBOLS = {"___stack_chk_guard", "___stack_chk_fail"}
ARC_SYMBOLS = {"_objc_release", "_objc_storeStrong", "_objc_retainAutoreleasedReturnValue"}
SWIFT_SYMBOLS = {"_swift_release", "_swift_retain"}
WEAK_HASH_SYMBOLS = {"_CC_MD2": "MD2", "_CC_MD4": "MD4", "_CC_MD5": "MD5", "_CC_SHA1": "SHA-1"}
INSECURE_RANDOM_SYMBOLS = {"_rand", "_srand", "_random", "_srandom"}
BANNED_C_SYMBOLS = {"_strcpy", "_strcat", "_sprintf", "_vsprintf", "_gets"}
LOGGING_SYMBOLS = {"_NSLog"}
UIWEBVIEW_SYMBOLS = {"_OBJC_CLASS_$_UIWebView"}
WEAK_KEYCHAIN_SYMBOLS = {"_kSecAttrAccessibleAlways", "_kSecAttrAccessibleAlwaysThisDeviceOnly"}

LACONTEXT_SYMBOLS = {"_OBJC_CLASS_$_LAContext"}
ACCESS_CONTROL_SYMBOLS = {"_SecAccessControlCreateWithFlags"}
ANTI_DEBUG_SYMBOLS = {"_ptrace"}
ATTESTATION_SYMBOLS = {"_OBJC_CLASS_$_DCAppAttestService", "_OBJC_CLASS_$_DCDevice"}

# Imported symbols that put an app in each required-reason API category.
REQUIRED_REASON_SYMBOLS = {
    "NSPrivacyAccessedAPICategoryUserDefaults": {"_OBJC_CLASS_$_NSUserDefaults"},
    "NSPrivacyAccessedAPICategoryFileTimestamp": {
        "_stat", "_fstat", "_lstat", "_fstatat", "_getattrlist", "_getattrlistbulk",
        "_NSFileCreationDate", "_NSFileModificationDate", "_NSURLCreationDateKey",
        "_NSURLContentModificationDateKey",
    },
    "NSPrivacyAccessedAPICategorySystemBootTime": {"_mach_absolute_time"},
    "NSPrivacyAccessedAPICategoryDiskSpace": {
        "_statfs", "_fstatfs", "_statvfs", "_fstatvfs", "_NSFileSystemFreeSize",
        "_NSFileSystemSize", "_NSURLVolumeAvailableCapacityKey",
        "_NSURLVolumeAvailableCapacityForImportantUsageKey",
        "_NSURLVolumeAvailableCapacityForOpportunisticUsageKey", "_NSURLVolumeTotalCapacityKey",
    },
}
# Objective-C selectors for the same categories; only readable when unencrypted.
REQUIRED_REASON_STRINGS = {
    "NSPrivacyAccessedAPICategorySystemBootTime": (b"systemUptime",),
    "NSPrivacyAccessedAPICategoryActiveKeyboards": (b"activeInputModes",),
}
JAILBREAK_MARKERS = (
    b"/Applications/Cydia.app", b"cydia://", b"sileo://", b"/Library/MobileSubstrate",
    b"/usr/sbin/sshd", b"/etc/apt", b"/private/var/lib/apt", b"/var/jb",
    b"/usr/lib/libsubstitute", b"frida-server", b"/private/jailbreak",
)
DESERIALIZATION_SELECTORS = (
    b"unarchiveObjectWithData:", b"unarchiveObjectWithFile:", b"unarchiveTopLevelObjectWithData:",
)

PROBE_SYMBOLS = (
    STACK_CANARY_SYMBOLS | ARC_SYMBOLS | SWIFT_SYMBOLS | set(WEAK_HASH_SYMBOLS)
    | INSECURE_RANDOM_SYMBOLS | BANNED_C_SYMBOLS | LOGGING_SYMBOLS
    | UIWEBVIEW_SYMBOLS | WEAK_KEYCHAIN_SYMBOLS | LACONTEXT_SYMBOLS
    | ACCESS_CONTROL_SYMBOLS | ANTI_DEBUG_SYMBOLS | ATTESTATION_SYMBOLS
    | set().union(*REQUIRED_REASON_SYMBOLS.values())
)

_APP_INFO_PLIST = re.compile(r"^Payload/[^/]+\.app/Info\.plist$")
class IPAAnalyzer(IOSChecks):
    """Static analyzer for .ipa archives, producing the shared results format."""

    file_type = "IPA"

    def __init__(self, file_path: str):
        self.file_path = file_path
        self._init_checks()

    def analyze(self) -> Dict[str, Any]:
        try:
            archive = zipfile.ZipFile(self.file_path)
        except zipfile.BadZipFile as exc:
            raise ValueError(f"not a valid IPA (zip) archive: {exc}") from exc

        with archive:
            app_dir = self._find_app_dir(archive)
            info = self._load_info_plist(archive, app_dir)
            metadata = self._metadata(info)

            self.check_ats(info)
            metadata["url_schemes"] = self.check_url_schemes(info)
            self.check_permissions(metadata["permissions"])
            self.check_min_os(metadata["min_os_version"])
            self.check_file_sharing(info)

            profile = self._load_profile(archive, app_dir)
            target = self._analyze_binary(archive, app_dir, info, metadata)
            entitlements = (target.entitlements if target and target.entitlements
                            else (profile or {}).get("Entitlements"))
            self._check_signing(entitlements, profile, metadata)
            self._check_resources(archive, app_dir)

            manifest = self._read(archive, app_dir + "PrivacyInfo.xcprivacy", MAX_PLIST_BYTES)
            manifest = parse_plist(manifest) if manifest is not None else None
            metadata["privacy_manifest"] = isinstance(manifest, dict)
            self.check_privacy_manifest(manifest, self._required_reason_usage(target),
                                        "NSUserTrackingUsageDescription" in info)

        self.finish_secrets()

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

    def _load_info_plist(self, archive: zipfile.ZipFile, app_dir: str) -> Dict[str, Any]:
        data = self._read(archive, app_dir + "Info.plist", MAX_PLIST_BYTES)
        info = parse_plist(data) if data is not None else None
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
            "permissions": usage_permissions(info),
        }

    # -- signing ----------------------------------------------------------
    def _load_profile(self, archive: zipfile.ZipFile, app_dir: str) -> Optional[Dict[str, Any]]:
        data = self._read(archive, app_dir + "embedded.mobileprovision", MAX_PLIST_BYTES)
        if data is None:
            return None
        start = data.find(b"<?xml")
        end = data.find(b"</plist>", start)
        if start == -1 or end == -1:
            return None
        profile = parse_plist(data[start:end + len(b"</plist>")])
        return profile if isinstance(profile, dict) else None

    def _check_signing(self, entitlements: Optional[Dict[str, Any]],
                       profile: Optional[Dict[str, Any]], metadata: Dict[str, Any]) -> None:
        entitlements = entitlements if isinstance(entitlements, dict) else {}
        metadata["entitlements"] = sorted(str(k) for k in entitlements)
        self.check_entitlements(entitlements)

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
                owasp_category=label("M8"), masvs="MASVS-CODE",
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
        self._check_owasp_controls(target)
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
                owasp_category=label("M7"), masvs="MASVS-CODE",
                recommendation="Build with -fPIE / -pie (the Xcode default).",
            )
        if not symbols & STACK_CANARY_SYMBOLS:
            self.add_finding(
                "LOW" if swift else "MEDIUM", "Stack Canaries Not Detected",
                "No __stack_chk_guard/__stack_chk_fail symbols were found."
                + (" Pure Swift code may legitimately omit them." if swift else ""),
                owasp_category=label("M7"), masvs="MASVS-CODE", cwe="CWE-121",
                recommendation="Compile C/Objective-C code with -fstack-protector-all.",
            )
        if not symbols & (ARC_SYMBOLS | SWIFT_SYMBOLS):
            self.add_finding(
                "LOW", "Automatic Reference Counting Not Detected",
                "No ARC runtime symbols were found; manual memory management is more "
                "prone to use-after-free bugs.",
                owasp_category=label("M7"), masvs="MASVS-CODE", cwe="CWE-416",
                recommendation="Enable ARC (-fobjc-arc).",
            )
        if binary.cryptid == 0:
            self.add_finding(
                "INFO", "Binary Not FairPlay-Encrypted",
                "cryptid is 0. Expected for development and ad-hoc builds; App Store "
                "builds are encrypted, and a decrypted copy is easier to reverse engineer.",
                owasp_category=label("M7"), masvs="MASVS-RESILIENCE",
            )

    def _check_symbols(self, symbols) -> None:
        weak = sorted({WEAK_HASH_SYMBOLS[s] for s in symbols & set(WEAK_HASH_SYMBOLS)})
        if weak:
            self.add_finding(
                "MEDIUM", "Weak Hash Algorithms Referenced",
                f"The binary calls CommonCrypto {', '.join(weak)}. These are unsafe for "
                f"passwords, signatures, or integrity checks.",
                owasp_category=label("M10"), masvs="MASVS-CRYPTO", cwe="CWE-328",
                recommendation="Use SHA-256 or stronger; use a KDF for passwords.",
            )
        if symbols & INSECURE_RANDOM_SYMBOLS:
            self.add_finding(
                "LOW", "Insecure Random Number Generator Referenced",
                f"The binary uses {', '.join(sorted(s.lstrip('_') for s in symbols & INSECURE_RANDOM_SYMBOLS))}, "
                f"which is predictable.",
                owasp_category=label("M10"), masvs="MASVS-CRYPTO", cwe="CWE-338",
                recommendation="Use SecRandomCopyBytes for security-sensitive values.",
            )
        if symbols & BANNED_C_SYMBOLS:
            self.add_finding(
                "LOW", "Unsafe C Functions Referenced",
                f"The binary uses {', '.join(sorted(s.lstrip('_') for s in symbols & BANNED_C_SYMBOLS))}, "
                f"which do no bounds checking.",
                owasp_category=label("M4"), masvs="MASVS-CODE", cwe="CWE-676",
                recommendation="Use bounded alternatives such as strlcpy and snprintf.",
            )
        if symbols & LOGGING_SYMBOLS:
            self.add_finding(
                "INFO", "NSLog Usage Detected",
                "NSLog output is persisted in the device log. Make sure no sensitive "
                "data is logged in release builds.",
                owasp_category=label("M9"), masvs="MASVS-STORAGE", cwe="CWE-532",
            )
        if symbols & UIWEBVIEW_SYMBOLS:
            self.add_finding(
                "MEDIUM", "Deprecated UIWebView in Use",
                "UIWebView is deprecated and lacks the security controls of WKWebView.",
                owasp_category=label("M8"), masvs="MASVS-PLATFORM",
                recommendation="Migrate to WKWebView.",
            )
        if symbols & WEAK_KEYCHAIN_SYMBOLS:
            self.add_finding(
                "MEDIUM", "Keychain Items Accessible While Locked",
                "kSecAttrAccessibleAlways* is referenced, making keychain items readable "
                "even when the device is locked.",
                owasp_category=label("M9"), masvs="MASVS-STORAGE", cwe="CWE-312",
                recommendation="Use kSecAttrAccessibleWhenUnlockedThisDeviceOnly or stricter.",
            )

    def _check_owasp_controls(self, binary: macho.MachOSlice) -> None:
        """Authentication, input handling, and resilience controls."""
        symbols, readable = binary.symbols, binary.cryptid != 1
        if symbols & LACONTEXT_SYMBOLS and not symbols & ACCESS_CONTROL_SYMBOLS:
            self.check_biometrics("")
        if readable and any(sel in binary.data for sel in DESERIALIZATION_SELECTORS):
            self.add_finding(
                "MEDIUM", "Insecure Deserialization API Used",
                "The binary calls a deprecated NSKeyedUnarchiver method that decodes any "
                "class, so crafted archives can instantiate unexpected objects.",
                owasp_category=label("M4"), masvs="MASVS-CODE", cwe="CWE-502",
                recommendation="Use unarchivedObject(ofClass:from:) with NSSecureCoding classes.",
            )
        if readable:
            jailbreak = any(marker in binary.data for marker in JAILBREAK_MARKERS)
            anti_debug = bool(symbols & ANTI_DEBUG_SYMBOLS) or b"ptrace\x00" in binary.data
        else:
            jailbreak = anti_debug = None
        self.check_resilience(jailbreak, anti_debug, bool(symbols & ATTESTATION_SYMBOLS))

    @staticmethod
    def _required_reason_usage(binary: Optional[macho.MachOSlice]) -> set:
        if binary is None:
            return set()
        used = {cat for cat, names in REQUIRED_REASON_SYMBOLS.items() if binary.symbols & names}
        if binary.cryptid != 1:
            used |= {cat for cat, markers in REQUIRED_REASON_STRINGS.items()
                     if any(m in binary.data for m in markers)}
        return used

    def _scan_binary_strings(self, data: bytes) -> None:
        strings = re.findall(rb"[\x20-\x7e]{12,}", data[:MAX_BINARY_SCAN_BYTES])
        text = b"\n".join(strings).decode("ascii")
        seen = set()
        for hit in scan_text(text):
            if (hit["match_type"] != "value" or hit["category"] not in HIGH_CONFIDENCE_SECRET_CATEGORIES
                    or hit["category"] in seen):
                continue
            seen.add(hit["category"])
            self.add_secret(hit, "main executable")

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
                owasp_category=label("M1"), masvs="MASVS-CRYPTO", cwe="CWE-798",
                recommendation="Do not ship private keys; provision them at runtime "
                               "into the Keychain.",
            )
        if databases:
            self.add_finding(
                "LOW", "Database Files Bundled",
                f"Bundled databases: {', '.join(databases)}. Verify they hold no "
                f"sensitive seed data.",
                owasp_category=label("M9"), masvs="MASVS-STORAGE",
            )

    def _scan_resource(self, archive: zipfile.ZipFile, name: str, relative: str, ext: str) -> None:
        data = self._read(archive, name, MAX_TEXT_BYTES)
        if data is None:
            return
        for hit in secret_hits(data, ext):
            self.add_secret(hit, relative)
