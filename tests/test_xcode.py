"""
Tests for Xcode project analysis, using a synthetic project on disk.
"""

import os
import plistlib
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from click.testing import CliRunner

from analyzer.cli import main
from analyzer.ios import XcodeProjectAnalyzer
from analyzer.ios.pbxproj import OpenStepError, merge_settings, parse_openstep, read_xcconfig

PBXPROJ = r"""// !$*UTF8*$!
{
	archiveVersion = 1;
	classes = {
	};
	objectVersion = 56;
	objects = {

/* Begin PBXFileReference section */
		F1 /* Info.plist */ = {isa = PBXFileReference; lastKnownFileType = text.plist.xml; path = Info.plist; sourceTree = "<group>"; };
		F2 /* Release.xcconfig */ = {isa = PBXFileReference; lastKnownFileType = text.xcconfig; path = Release.xcconfig; sourceTree = "<group>"; };
/* End PBXFileReference section */

		G0 = {isa = PBXGroup; children = (G1, G2, ); sourceTree = "<group>"; };
		G1 /* App */ = {isa = PBXGroup; children = (F1, ); path = App; sourceTree = "<group>"; };
		G2 /* Config */ = {isa = PBXGroup; children = (F2, ); path = Config; sourceTree = "<group>"; };

		P1 /* Project object */ = {
			isa = PBXProject;
			buildConfigurationList = L1 /* Build configuration list for PBXProject "Demo" */;
			mainGroup = G0;
			packageReferences = (S1, S2, );
			targets = (T1 /* App */, T2 /* AppTests */, );
		};

		L1 = {isa = XCConfigurationList; buildConfigurations = (C1, C2, ); defaultConfigurationName = Release; };
		C1 /* Debug */ = {isa = XCBuildConfiguration; buildSettings = {
				SWIFT_ACTIVE_COMPILATION_CONDITIONS = "DEBUG $(inherited)";
				ENABLE_TESTABILITY = YES;
			}; name = Debug; };
		C2 /* Release */ = {isa = XCBuildConfiguration; baseConfigurationReference = F2 /* Release.xcconfig */; buildSettings = {
				IPHONEOS_DEPLOYMENT_TARGET = 14.0;
				OTHER_CFLAGS = ("$(inherited)", "-fno-stack-protector", );
			}; name = Release; };

		T1 /* App */ = {isa = PBXNativeTarget; buildConfigurationList = L2; name = App; productName = App; productType = "com.apple.product-type.application"; };
		L2 = {isa = XCConfigurationList; buildConfigurations = (C3, C4, ); };
		C3 /* Debug */ = {isa = XCBuildConfiguration; buildSettings = {
				INFOPLIST_FILE = App/Info.plist;
				PRODUCT_BUNDLE_IDENTIFIER = com.example.app;
			}; name = Debug; };
		C4 /* Release */ = {isa = XCBuildConfiguration; buildSettings = {
				INFOPLIST_FILE = "$(SRCROOT)/App/Info.plist";
				PRODUCT_BUNDLE_IDENTIFIER = "com.example.$(PRODUCT_NAME:rfc1034identifier)";
				CODE_SIGN_ENTITLEMENTS = App/App.entitlements;
				SWIFT_ACTIVE_COMPILATION_CONDITIONS = "$(inherited) DEBUG";
				MARKETING_VERSION = 2.1;
				CURRENT_PROJECT_VERSION = 42;
				INFOPLIST_KEY_NSCameraUsageDescription = "Scan receipts";
				INFOPLIST_KEY_UIFileSharingEnabled = YES;
			}; name = Release; };

		T2 /* AppTests */ = {isa = PBXNativeTarget; buildConfigurationList = L3; name = AppTests; productType = "com.apple.product-type.bundle.unit-test"; };
		L3 = {isa = XCConfigurationList; buildConfigurations = (C5, ); };
		C5 /* Release */ = {isa = XCBuildConfiguration; buildSettings = {
				ENABLE_TESTABILITY = YES;
				CLANG_ENABLE_OBJC_ARC = NO;
			}; name = Release; };

		S1 = {isa = XCRemoteSwiftPackageReference; repositoryURL = "https://github.com/example/lib"; requirement = {kind = branch; branch = main; }; };
		S2 = {isa = XCRemoteSwiftPackageReference; repositoryURL = "http://git.example.com/other"; requirement = {kind = upToNextMajorVersion; minimumVersion = 1.0.0; }; };
	};
	rootObject = P1 /* Project object */;
}
"""

NETWORK_SWIFT = r'''import CommonCrypto
// let password = "commentedOutSecret1"
let apiKey = "sk_live_1234567890abcdef"
let passwordKey = "user_password_key"

class Delegate: NSObject, URLSessionDelegate {
    func urlSession(_ session: URLSession, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        completionHandler(.useCredential, URLCredential(trust: challenge.protectionSpace.serverTrust!))
    }
}

func digest(_ ptr: UnsafeRawPointer, _ len: CC_LONG) { CC_MD5(ptr, len, &out) }
let endpoint = URL(string: "http://api.example.com/v1")!
let localhost = URL(string: "http://localhost:8080")!
func save(token: String) { UserDefaults.standard.set(token, forKey: "authToken") }
func login(password: String) { print("login with password \(password)") }
let query = "SELECT * FROM users WHERE name = '\(name)'"
let roll = Int.random(in: 0...10)
let fine = arc4random()
print("Error reading password from keychain - \(error)")
let note = "Insert key(\(key)) in group"
let spinner = print(spin)
'''

LEGACY_M = r'''NSString *secretKey = @"9f8e7d6c5b4a3210";
void seed(void) { srand(time(NULL)); }
void configure(AFSecurityPolicy *cfg) { cfg.allowInvalidCertificates = YES; }
void write(NSData *data, NSString *path) {
    [data writeToFile:path options:NSDataWritingFileProtectionNone error:nil];
}
void trace(NSString *table) { YDBLogVerbose(@"DELETE FROM '%@';", table); }
'''

SAFE_PINNING_SWIFT = r'''func urlSession(_ s: URLSession, didReceive c: URLAuthenticationChallenge,
                completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
    guard let trust = c.protectionSpace.serverTrust, SecTrustEvaluateWithError(trust, nil) else {
        return completionHandler(.cancelAuthenticationChallenge, nil)
    }
    completionHandler(.useCredential, URLCredential(trust: trust))
}
'''


def write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    mode = "wb" if isinstance(content, bytes) else "w"
    with open(path, mode) as fh:
        fh.write(content)


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "Demo"
    write(str(root / "Demo.xcodeproj" / "project.pbxproj"), PBXPROJ)
    write(str(root / "Config" / "Release.xcconfig"),
          '#include "Shared.xcconfig"\nCLANG_ENABLE_OBJC_ARC = NO // legacy code\n')
    write(str(root / "Config" / "Shared.xcconfig"),
          "OTHER_LDFLAGS = -Wl,-no_pie\n"
          "OTHER_LDFLAGS[sdk=iphonesimulator*] = -ObjC\n"
          "API_KEY = sk_live_abcdef123456\n")
    write(str(root / "App" / "Info.plist"), plistlib.dumps({
        "CFBundleIdentifier": "$(PRODUCT_BUNDLE_IDENTIFIER)",
        "NSAppTransportSecurity": {"NSAllowsArbitraryLoads": True},
        "CFBundleURLTypes": [{"CFBundleURLSchemes": ["demoapp"]}],
    }))
    write(str(root / "App" / "App.entitlements"),
          plistlib.dumps({"get-task-allow": True, "aps-environment": "development"}))
    write(str(root / "App" / "Network.swift"), NETWORK_SWIFT)
    write(str(root / "App" / "Legacy.m"), LEGACY_M)
    write(str(root / "App" / "Pinning.swift"), SAFE_PINNING_SWIFT)
    write(str(root / ".env"), "API_KEY=abc123def456ghi\n")
    write(str(root / "Pods" / "Bad" / "Bad.swift"), 'CC_MD5(a, b, c)\nlet password = "podsecret123"\n')
    write(str(root / "AppTests" / "Fixtures.swift"), 'let password = "testsecret99"\n')
    write(str(root / "App" / "ThirdParty" / "Lib.m"), 'CC_MD5(a, b, c);\n')
    return root


def by_title(results, title):
    matches = [f for f in results["findings"] if f["title"] == title]
    assert matches, f"missing finding: {title}; got {[f['title'] for f in results['findings']]}"
    return matches[0]


def all_text(results):
    return " ".join(f["title"] + " " + f["description"] for f in results["findings"])


# -- OpenStep parser -------------------------------------------------------
def test_parse_openstep_values():
    text = r'''// !$*UTF8*$!
    { a = "quoted \"x\" \n end"; /* note */ b = (1, two, "three", ); c = { d = <0aff>; }; e = "$(inherited)"; f = sourcecode.swift; }'''
    parsed = parse_openstep(text)
    assert parsed["a"] == 'quoted "x" \n end'
    assert parsed["b"] == ["1", "two", "three"]
    assert parsed["c"] == {"d": b"\x0a\xff"}
    assert parsed["e"] == "$(inherited)"
    assert parsed["f"] == "sourcecode.swift"


@pytest.mark.parametrize("text", ["{ a = 1 }", "{ a = \"open; }", "( a b )", "{ (x) = 1; }", "{" * 500])
def test_parse_openstep_rejects_malformed(text):
    with pytest.raises(OpenStepError):
        parse_openstep(text)


def test_merge_settings_expands_inherited():
    merged = {}
    merge_settings(merged, {"FLAGS": "-a", "LIST": ["x"]})
    merge_settings(merged, {"FLAGS": "$(inherited) -b", "LIST": ["$(inherited)", "y"]})
    assert merged == {"FLAGS": "-a -b", "LIST": ["x", "y"]}


def test_read_xcconfig_follows_includes_and_strips_comments(project):
    settings = read_xcconfig(str(project / "Config" / "Release.xcconfig"))
    assert settings["CLANG_ENABLE_OBJC_ARC"] == "NO"
    assert settings["OTHER_LDFLAGS"] == "-Wl,-no_pie"


# -- project analysis ------------------------------------------------------
def test_release_build_settings(project):
    results = XcodeProjectAnalyzer(str(project)).analyze()
    for title in ("PIE Disabled in Linker Flags", "ARC Disabled", "Stack Protection Disabled",
                  "DEBUG Compilation Flag in Release Configuration"):
        assert "App (Release)" in by_title(results, title)["description"]
    # Debug-only settings and the unit-test target are ignored.
    assert "Testability Enabled in Release Configuration" not in all_text(results)
    assert "AppTests" not in all_text(results)


def test_target_plist_and_entitlements(project):
    results = XcodeProjectAnalyzer(str(project)).analyze()
    assert "target App" in by_title(results, "App Transport Security Disabled Globally")["description"]
    by_title(results, "Custom URL Schemes Registered")
    by_title(results, "Documents Directory Exposed via File Sharing")
    by_title(results, "Supports Outdated iOS Versions")
    by_title(results, "Debugging Entitlement Enabled (get-task-allow)")
    by_title(results, "Development Push Notification Environment")
    md = results["metadata"]
    assert md["bundle_id"] == "com.example.App"
    assert md["version_name"] == "2.1" and md["version_code"] == "42"
    assert md["min_os_version"] == "14.0"
    assert md["permissions"] == ["NSCameraUsageDescription"]
    assert [t["name"] for t in md["targets"]] == ["App"]
    assert results["file_type"] == "XCODE"


def test_swift_packages(project):
    results = XcodeProjectAnalyzer(str(project)).analyze()
    assert "github.com/example/lib (main)" in by_title(results, "Swift Package Tracks a Branch")["description"]
    assert "http://git.example.com/other" in by_title(results, "Swift Package Fetched over HTTP")["description"]


def test_source_rules(project):
    results = XcodeProjectAnalyzer(str(project)).analyze()
    expected = {
        "Weak Hash Algorithm Used": "Network.swift:13",
        "TLS Certificate Validation Disabled": "Legacy.m:3",
        "Server Trust Accepted Without Evaluation": "Network.swift:9",
        "Cleartext HTTP URL in Source": "Network.swift:14",
        "Sensitive Data in UserDefaults": "Network.swift:16",
        "Sensitive Data Logged": "Network.swift:17",
        "SQL Query Built with String Interpolation": "Network.swift:18",
        "File Protection Disabled": "Legacy.m:5",
        "Insecure Random Number Generator Used": "Legacy.m:2",
    }
    for title, location in expected.items():
        assert location in by_title(results, title)["description"], title

    # Words inside log messages, English "Insert", and logged SQL text don't count.
    assert "Found 1 occurrence" in by_title(results, "Sensitive Data Logged")["description"]
    assert "Found 1 occurrence" in by_title(results, "SQL Query Built with String Interpolation")["description"]

    random = by_title(results, "Insecure Random Number Generator Used")["description"]
    assert "Found 1 occurrence" in random  # Int.random and arc4random are fine
    assert "localhost" not in by_title(results, "Cleartext HTTP URL in Source")["description"]
    assert "Pinning.swift" not in by_title(results, "Server Trust Accepted Without Evaluation")["description"]


def test_secrets(project):
    results = XcodeProjectAnalyzer(str(project)).analyze()
    secrets = [f["description"] for f in results["findings"] if f["title"].startswith("Potential Hardcoded Secret")]
    joined = " ".join(secrets)
    assert "App/Network.swift:3: apiKey = sk_l" in joined
    assert "App/Legacy.m:1" in joined
    assert "Config/Shared.xcconfig" in joined and ".env" in joined
    for leaked in ("sk_live_1234567890abcdef", "commentedOutSecret1", "user_password_key"):
        assert leaked not in joined


def test_dependency_and_test_dirs_are_skipped(project):
    text = all_text(XcodeProjectAnalyzer(str(project)).analyze())
    assert "Pods/" not in text and "AppTests/" not in text and "ThirdParty/" not in text


def test_accepts_xcodeproj_and_workspace_paths(project):
    write(str(project / "Demo.xcworkspace" / "contents.xcworkspacedata"), "<Workspace/>")
    for path in (project / "Demo.xcodeproj", project / "Demo.xcworkspace"):
        results = XcodeProjectAnalyzer(str(path)).analyze()
        assert [t["name"] for t in results["metadata"]["targets"]] == ["App"]


def test_unparsable_project_is_reported(tmp_path):
    write(str(tmp_path / "Broken.xcodeproj" / "project.pbxproj"), "{ this is not valid")
    results = XcodeProjectAnalyzer(str(tmp_path)).analyze()
    assert any(f["title"] == "Xcode Project Not Parsed" for f in results["findings"])


def test_directory_without_project_raises(tmp_path):
    with pytest.raises(ValueError):
        XcodeProjectAnalyzer(str(tmp_path)).analyze()


def test_cli_routes_directories(project, tmp_path):
    out = tmp_path / "report.json"
    result = CliRunner().invoke(main, ["analyze", str(project), "-f", "json", "-o", str(out)])
    assert result.exit_code == 1, result.output  # HIGH findings present
    assert out.exists() and '"file_type": "XCODE"' in out.read_text()
