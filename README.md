# Mobile Security Analyzer

A comprehensive OWASP-based security analysis tool for mobile applications. Performs **static analysis** of Android APK, AAR, and JAR files, iOS **IPA** files, and **Xcode projects**, and **dynamic (runtime) analysis** of a live Android app on a device/emulator, following the OWASP Mobile Top 10, MASVS, and the Mobile Application Security Testing Guide (MASTG).

> Intended for authorized assessment of applications you own or are explicitly permitted to test.

## Features

### 🔍 Comprehensive Security Analysis
- **OWASP Mobile Top 10** coverage
- **MASVS** compliance checking
- **Static** analysis of **APK**, **AAR**, and **JAR** files
- **Static** analysis of iOS **IPA** files: App Transport Security, entitlements, binary hardening, risky APIs, bundled secrets
- **Static** analysis of **Xcode projects**: release build settings, target plists and entitlements, Swift packages, and Swift/Objective-C source
- **Dynamic** (runtime) analysis of a live app: crypto & TLS trust handling, insecure storage, WebView config, and sensitive data in logs/network traffic
- Detailed security findings with remediation recommendations

### 📊 Multiple Report Formats
- HTML (interactive, styled reports)
- JSON (machine-readable)
- Markdown (documentation-friendly)
- Console (quick feedback)

### 🔧 Easy Integration
- Gradle plugin for Android projects
- Command-line interface
- CI/CD pipeline support
- Batch analysis capabilities

## Security Checks

Based on **OWASP Mobile Top 10**:

| Category | Checks Performed |
|----------|-----------------|
| **M1: Improper Platform Usage** | Dangerous permissions, exported components, WebView security, deep link validation |
| **M2: Insecure Data Storage** | Backup configuration, external storage usage, insecure storage patterns |
| **M3: Insecure Communication** | Network security config, cleartext traffic, certificate pinning |
| **M4: Insecure Authentication** | Authentication mechanism analysis |
| **M5: Insufficient Cryptography** | Weak algorithms, hardcoded secrets, insecure random number generation |
| **M6: Insecure Authorization** | Authorization checks, permission enforcement |
| **M7: Client Code Quality** | Debuggable flag, logging practices, SQL injection risks |
| **M8: Code Tampering** | Root detection, integrity checks |
| **M9: Reverse Engineering** | Code obfuscation, native library protection |
| **M10: Extraneous Functionality** | Test code, backdoor detection |

## Installation

### Prerequisites
- Python 3.8+
- Java 11+ (for Gradle plugin)

### Install Python Package
```bash
# Clone the repository
git clone https://github.com/yourusername/security-tool.git
cd security-tool

# Install dependencies
pip install -r requirements.txt

# Install the package
pip install -e .
```

### Build Gradle Plugin
```bash
cd gradle-plugin
./gradlew build
```

## Usage

### Command-Line Interface

#### Basic Analysis
```bash
# Analyze an APK file (HTML report)
python -m analyzer.cli analyze app.apk

# Specify output format and file
python -m analyzer.cli analyze app.apk --format json --output report.json

# Filter by severity level
python -m analyzer.cli analyze app.apk --severity HIGH

# Console output for quick feedback
python -m analyzer.cli analyze app.apk --format console
```

#### Batch Analysis
```bash
# Analyze all APKs in a directory
python -m analyzer.cli batch /path/to/apks --pattern "*.apk" --output-dir reports

# Analyze AAR files
python -m analyzer.cli batch /path/to/libraries --pattern "*.aar" --format json
```

#### Get Information
```bash
# Display analyzer capabilities
python -m analyzer.cli info
```

### Dynamic Analysis (runtime)

Observes how the app actually behaves at runtime and reports insecure patterns. See [docs/DYNAMIC_ANALYSIS.md](docs/DYNAMIC_ANALYSIS.md) for the full setup.

```bash
# Install optional runtime dependencies (Frida + mitmproxy)
pip install -r requirements-dynamic.txt      # or: pip install .[dynamic]

# Pre-compile the Frida observer agent (bundles frida-java-bridge; optional)
python -m analyzer.cli build-agent

# Analyze a running package on the connected device/emulator
python -m analyzer.cli dynamic com.example.app --duration 30 -f html -o dyn.html

# Install an APK, instrument it, and also capture live traffic via mitmdump
python -m analyzer.cli dynamic com.example.app --apk app.apk --traffic --proxy-port 8080

# No device? Analyze an existing HAR or flow capture offline
python -m analyzer.cli dynamic com.example.app --no-frida --no-logcat --har session.har -f console
```

**Requirements:** `adb` (Android platform-tools) and a `frida-server` on the device matching your Frida version; `mitmproxy` only for `--traffic`. Any unavailable component is skipped with a clear message rather than failing the run — so a partial setup (e.g. offline HAR analysis) still produces a report.

### iOS (IPA) Static Analysis

`.ipa` files go through the same `analyze` and `batch` commands. The file type is picked from the extension.

```bash
python -m analyzer.cli analyze MyApp.ipa                         # HTML report
python -m analyzer.cli analyze MyApp.ipa -f console -s MEDIUM    # quick look in the terminal
python -m analyzer.cli batch ./builds --pattern "*.ipa" -f json  # every IPA in a folder
```

| Area | Checks |
|------|--------|
| **Info.plist** | ATS disabled globally / for web content / for media, per-domain cleartext HTTP, TLS 1.0/1.1, no forward secrecy; custom URL schemes; privacy permissions; outdated `MinimumOSVersion`; `UIFileSharingEnabled` |
| **Signing** | `get-task-allow` (debuggable build) and development `aps-environment`, read from the binary's code signature or `embedded.mobileprovision`; provisioning type (development, ad-hoc, enterprise, App Store) |
| **Binary** | PIE, stack canaries, ARC, FairPlay encryption (`cryptid`); weak hashes (`CC_MD5`, `CC_SHA1`), `rand()`, unsafe C functions, `NSLog`, `UIWebView`, `kSecAttrAccessibleAlways*` |
| **Bundle** | Hardcoded secrets in plist/JSON/JS/config files and in unencrypted binary strings; bundled `.p12` keys and databases |
| **OWASP controls** | Face ID/Touch ID not bound to a Keychain item (`LAContext` without `SecAccessControl`); insecure `NSKeyedUnarchiver` APIs; privacy manifest missing, undeclared required-reason APIs, tracking without domains; jailbreak detection, anti-debugging, App Attest |

The analyzer reads the archive in memory and never extracts it, and it parses Mach-O binaries (thin or universal) with its own pure-Python reader, so it needs no Xcode tools. App Store downloads are FairPlay-encrypted: symbol checks still work, but string scanning of the binary is skipped. A development or ad-hoc build from your own pipeline gives the most complete results.

#### Running on macOS

IPA analysis only needs Python 3.8+ and `click` (`colorama` adds color). The Android dependencies are not needed:

```bash
git clone https://github.com/proAbobakr/security-tool.git
cd security-tool
git checkout claude/android-static-analysis-016e32FjzcpmpSoP8XQoqCRh   # until merged

python3 -m venv .venv
source .venv/bin/activate
pip install click colorama

python -m analyzer.cli analyze ~/Downloads/MyApp.ipa -f html -o myapp-report.html
open myapp-report.html
```

To analyze APKs on the same Mac as well, run `pip install -r requirements.txt` instead.

Exporting an IPA from Xcode: **Product → Archive**, then in the Organizer choose **Distribute App → Custom → Development** (or Ad Hoc) and export. The `.ipa` is in the exported folder.

### Xcode Project Static Analysis

Point `analyze` at a project folder, a `.xcodeproj`, or a `.xcworkspace`. No Xcode or build step is needed, so it also runs in CI on Linux.

```bash
python -m analyzer.cli analyze ~/Code/MyApp                   # folder containing MyApp.xcodeproj
python -m analyzer.cli analyze ~/Code/MyApp/MyApp.xcworkspace -f console -s MEDIUM
```

| Area | Checks |
|------|--------|
| **Release build settings** | `-no_pie`, `CLANG_ENABLE_OBJC_ARC = NO`, `-fno-stack-protector`, `DEBUG` in compilation conditions/preprocessor macros, `ENABLE_TESTABILITY = YES`, unoptimized builds. Settings are resolved the way Xcode layers them (project `.xcconfig` → project → target `.xcconfig` → target, with `#include` and `$(inherited)`), for each non-Debug configuration |
| **App targets** | Each target's `Info.plist` (the file and any `INFOPLIST_KEY_*` settings) and its `CODE_SIGN_ENTITLEMENTS` file, with the same ATS, URL scheme, permission, file sharing, minimum iOS, and entitlement checks as IPA analysis |
| **Swift packages** | Packages that track a branch, or are fetched over plain HTTP |
| **Swift / Objective-C / C source** | Weak hashes and ciphers (MD5, SHA-1, DES, RC4, ECB), `rand()`, disabled TLS validation (AFNetworking/Alamofire flags, `URLCredential(trust:)` without `SecTrustEvaluateWithError`), secrets in `UserDefaults`, `kSecAttrAccessibleAlways*`, disabled file protection, logged credentials, `http://` URLs, `UIWebView`, WKWebView file URL access, SQL built by interpolation, general pasteboard |
| **OWASP controls** | Face ID/Touch ID without Keychain binding, `.biometryAny`; insecure deserialization; JavaScript and `NSPredicate` built by interpolation; deep-link entry points to review; privacy manifest and required-reason APIs; jailbreak detection, anti-debugging, App Attest |
| **Secrets** | Hardcoded credentials in source (`let apiKey = "…"`) and in `.xcconfig`, `.plist`, `.json`, `.env`, and other config files. Values are redacted in reports |

Source findings are grouped by rule, with `file:line` locations. Comment lines are skipped. The logging rule ignores words that only appear inside a message's text, and the SQL rule skips log calls, which keeps noise down. Dependency, vendored, and test folders (`Pods`, `Carthage`, `.build`, `SourcePackages`, `ThirdParty`, `Vendor`, `*Tests`) and test targets are skipped, so findings point at your own code.

### OWASP Classification and Summary

Every finding is labeled with its **OWASP Mobile Top 10 (2024)** category and **MASVS v2** group (for example `M5: Insecure Communication` / `MASVS-NETWORK`). iOS checks set these labels directly. Android and dynamic findings still carry their original 2016 labels, which are mapped to 2024 automatically (the old label is kept in `owasp_2016` in JSON).

Every report starts with a table covering all ten categories:

| Status | Meaning |
|--------|---------|
| **FAIL** | At least one LOW-or-higher finding in this category |
| **REVIEW** | Only informational findings (e.g. deep-link entry points to check by hand) |
| **PASS** | The analyzer checks this category for this input type and found nothing |
| **NOT CHECKED** | The analyzer has no checks for this category for this input type (e.g. supply chain for an IPA) |

The table is computed from all findings, before `--severity` filtering, so a filtered report still shows the full picture. PASS only means the automated checks found nothing. It doesn't replace a manual MASVS assessment.

New checks by area (iOS):

| OWASP 2024 | MASVS | Checks |
|------------|-------|--------|
| M3: Insecure Authentication/Authorization | MASVS-AUTH | `LAContext.evaluatePolicy` used without a `SecAccessControl`-protected Keychain item; `.biometryAny` |
| M4: Insufficient Input/Output Validation | MASVS-CODE, MASVS-PLATFORM | Insecure `NSKeyedUnarchiver` APIs; JavaScript/`NSPredicate` built by interpolation; deep-link handlers listed for review |
| M6: Inadequate Privacy Controls | MASVS-PRIVACY | `PrivacyInfo.xcprivacy` missing; required-reason APIs (UserDefaults, file timestamps, boot time, disk space, keyboards) used but not declared or declared without a reason; tracking without domains or undeclared |
| M7: Insufficient Binary Protections | MASVS-RESILIENCE | No jailbreak detection (LOW), no anti-debugging, no App Attest (INFO). Resilience controls matter most for high-risk apps (finance, health, identity) |

### Gradle Integration

#### 1. Add Plugin to Project

In your root `build.gradle`:
```groovy
buildscript {
    dependencies {
        classpath files('path/to/android-security-analyzer-plugin-1.0.0.jar')
    }
}
```

In your app `build.gradle`:
```groovy
apply plugin: 'com.security.analyzer.android'

securityAnalyzer {
    minSeverity = 'MEDIUM'
    reportFormat = 'html'
    reportOutputDir = 'build/reports/security'
    failOnError = false
}
```

#### 2. Run Analysis
```bash
# Analyze the APK after building
./gradlew assembleRelease analyzeSecurityFindings

# Run as part of checks
./gradlew check
```

See [examples/sample-gradle-integration.gradle](examples/sample-gradle-integration.gradle) for complete configuration.

### Configuration

Create a `config.yaml` file to customize analysis:

```yaml
min_severity: MEDIUM
report_format: html
fail_on_critical: true

checks:
  check_permissions: true
  check_debuggable: true
  check_backup_allowed: true
  check_network_security: true
  # ... more checks

dangerous_permissions:
  - android.permission.READ_SMS
  - android.permission.CAMERA
  # ... more permissions
```

## Report Examples

### HTML Report
Interactive report with:
- Executive summary with severity counts
- Application metadata
- Detailed findings with OWASP categories
- CWE references
- Remediation recommendations

### JSON Report
```json
{
  "generated_at": "2025-01-15T10:30:00",
  "results": {
    "file_path": "app.apk",
    "file_type": "APK",
    "findings": [
      {
        "severity": "HIGH",
        "title": "Application is Debuggable",
        "description": "The application has android:debuggable=\"true\"",
        "owasp_category": "M7: Client Code Quality",
        "cwe": "CWE-489",
        "recommendation": "Set android:debuggable=\"false\" in production"
      }
    ]
  }
}
```

## CI/CD Integration

### GitHub Actions
```yaml
name: Security Analysis

on: [push, pull_request]

jobs:
  security:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v2

      - name: Set up Python
        uses: actions/setup-python@v2
        with:
          python-version: '3.9'

      - name: Install dependencies
        run: |
          pip install -r requirements.txt
          pip install -e .

      - name: Build APK
        run: ./gradlew assembleRelease

      - name: Run Security Analysis
        run: |
          python -m analyzer.cli analyze app/build/outputs/apk/release/app-release.apk \
            --format html --output security-report.html --severity MEDIUM

      - name: Upload Report
        uses: actions/upload-artifact@v2
        with:
          name: security-report
          path: security-report.html
```

### GitLab CI
```yaml
security_analysis:
  stage: test
  script:
    - pip install -r requirements.txt
    - python -m analyzer.cli analyze app.apk --format json --output report.json
  artifacts:
    reports:
      junit: report.json
    paths:
      - report.json
```

## Development

### Project Structure
```
security-tool/
├── analyzer/                 # Core analyzer package
│   ├── __init__.py
│   ├── core.py               # Static analyzer logic
│   ├── owasp_checks.py       # Static OWASP security checks
│   ├── reporter.py           # Report generation (HTML/JSON/MD/console)
│   ├── cli.py                # Command-line interface
│   ├── ios/                  # iOS static analysis
│   │   ├── checks.py         # checks shared by IPA and Xcode analysis
│   │   ├── ipa.py            # IPA checks (plist, signing, binary, bundle)
│   │   ├── macho.py          # pure-Python Mach-O reader
│   │   ├── pbxproj.py        # project.pbxproj parser + build settings
│   │   └── xcode.py          # Xcode project checks (settings, source)
│   └── dynamic/              # Dynamic (runtime) analysis
│       ├── runner.py         # Orchestrator -> unified findings
│       ├── device.py         # adb wrapper
│       ├── instrumentation.py# Frida session + agent bundling
│       ├── traffic.py        # mitmproxy capture + flow/HAR analysis
│       ├── logcat.py         # logcat sensitive-data scanner
│       ├── patterns.py       # shared sensitive-data patterns
│       ├── agents/observer.js# Frida observer agent (source)
│       └── addons/flow_logger.py  # mitmdump addon
├── gradle-plugin/            # Gradle plugin
├── examples/                 # Usage examples
├── tests/                    # Unit tests
├── docs/                     # Documentation
├── config.yaml               # Configuration file
├── requirements.txt          # Core dependencies
├── requirements-dynamic.txt  # Optional runtime-analysis dependencies
├── setup.py                  # Package setup
└── README.md
```

### Running Tests
```bash
# Run analyzer tests
python -m pytest tests/

# Test Gradle plugin
cd gradle-plugin
./gradlew test
```

## OWASP Mobile Security Resources

- [OWASP Mobile Top 10](https://owasp.org/www-project-mobile-top-10/)
- [OWASP MASVS](https://github.com/OWASP/owasp-masvs)
- [OWASP Mobile Security Testing Guide](https://owasp.org/www-project-mobile-security-testing-guide/)

## Contributing

Contributions are welcome! Please:

1. Fork the repository
2. Create a feature branch
3. Add tests for new features
4. Submit a pull request

## Security Considerations

This tool is designed for:
- ✅ Security testing of your own applications
- ✅ Authorized penetration testing
- ✅ Security research and education
- ✅ Code review and auditing

**Not for:**
- ❌ Analyzing applications without permission
- ❌ Malicious purposes
- ❌ Bypassing security controls

## License

MIT License - see LICENSE file for details

## Disclaimer

This tool provides automated security analysis based on OWASP guidelines. It should be used as part of a comprehensive security assessment, not as the sole security measure. Always perform manual security reviews and penetration testing for production applications.

## Support

- 📖 [Documentation](docs/)
- 🐛 [Issue Tracker](https://github.com/yourusername/security-tool/issues)
- 💬 [Discussions](https://github.com/yourusername/security-tool/discussions)

## Changelog

### Version 1.4.0
- Findings labeled with OWASP Mobile Top 10 (2024) and MASVS v2; older labels mapped automatically
- OWASP summary table (FAIL / REVIEW / PASS / NOT CHECKED) in HTML, Markdown, console, and JSON reports
- New iOS checks for authentication (biometrics), input validation, privacy manifests, and resilience

### Version 1.3.0
- Xcode project analysis through `analyze` (folder, `.xcodeproj`, or `.xcworkspace`)
- Release build settings resolved through `.xcconfig` layering and `$(inherited)`
- Swift/Objective-C source rules, Swift package pinning checks, and secret scanning of config files

### Version 1.2.0
- iOS IPA static analysis through `analyze` and `batch`
- Pure-Python Mach-O reader (no Xcode tools needed; runs on macOS and Linux)
- HTML reports now escape all app-controlled text, so a malicious app's strings can't inject script into the report

### Version 1.1.0
- Dynamic (runtime) analysis: `dynamic` and `build-agent` commands
- Frida observer agent for crypto, TLS trust, storage, and WebView observation
- Network traffic analysis via mitmproxy, plus offline HAR/JSONL analysis
- logcat sensitive-data scanning
- Graceful degradation when adb/frida/mitmproxy are unavailable
- Unit test suite for the dynamic pipeline

### Version 1.0.0
- Initial release
- OWASP Mobile Top 10 coverage
- Support for APK, AAR, and JAR files
- Multiple report formats
- Gradle plugin integration
- CLI interface
