"""
Command-line interface for Android Security Analyzer
"""

import sys
import os
from pathlib import Path
import click
from .core import AndroidAnalyzer
from .ios import IPAAnalyzer, XcodeProjectAnalyzer
from .owasp_checks import OWASPSecurityChecker
from .owasp import annotate
from .reporter import Reporter


@click.group()
@click.version_option(version='1.4.0')
def main():
    """Mobile Security Analyzer - OWASP-based analysis for Android and iOS apps"""
    pass


def _static_results(file_path):
    """Run the static analyzer that matches the file type."""
    if file_path.lower().endswith('.ipa'):
        return IPAAnalyzer(file_path).analyze()
    if os.path.isdir(file_path) or file_path.rstrip('/').endswith(('.xcodeproj', '.xcworkspace')):
        return XcodeProjectAnalyzer(file_path).analyze()

    analyzer = AndroidAnalyzer(file_path)
    results = analyzer.analyze()
    if analyzer.file_type == 'APK' and analyzer.apk:
        click.echo("Running OWASP security checks...")
        OWASPSecurityChecker(analyzer).run_all_checks()
        results['findings'] = analyzer.findings
    return results


@main.command()
@click.argument('file_path', type=click.Path(exists=True))
@click.option('--output', '-o', default='report.html', help='Output file path')
@click.option('--format', '-f', type=click.Choice(['html', 'json', 'markdown', 'console']),
              default='html', help='Report format')
@click.option('--severity', '-s', type=click.Choice(['CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'INFO']),
              default='INFO', help='Minimum severity level to report')
def analyze(file_path, output, format, severity):
    """Analyze an APK, AAR, JAR, IPA, or Xcode project for security issues

    FILE_PATH may be a file, an Xcode project directory, a .xcodeproj, or a
    .xcworkspace.
    """

    click.echo(f"Analyzing {file_path}...")

    try:
        results = _static_results(file_path)
    except Exception as e:
        click.echo(f"Error: {str(e)}", err=True)
        sys.exit(1)

    _render_and_exit(results, output, format, severity)


@main.command()
@click.argument('directory', type=click.Path(exists=True))
@click.option('--pattern', '-p', default='*.apk', help='File pattern to match')
@click.option('--output-dir', '-o', default='reports', help='Output directory for reports')
@click.option('--format', '-f', type=click.Choice(['html', 'json', 'markdown']),
              default='html', help='Report format')
def batch(directory, pattern, output_dir, format):
    """Batch analyze multiple files in a directory"""

    import glob

    files = glob.glob(os.path.join(directory, pattern))

    if not files:
        click.echo(f"No files found matching pattern: {pattern}")
        return

    os.makedirs(output_dir, exist_ok=True)

    click.echo(f"Found {len(files)} file(s) to analyze")

    for i, file_path in enumerate(files, 1):
        click.echo(f"\n[{i}/{len(files)}] Analyzing {os.path.basename(file_path)}...")

        try:
            results = _static_results(file_path)

            # Generate report
            reporter = Reporter(results)
            base_name = os.path.splitext(os.path.basename(file_path))[0]
            output_file = os.path.join(output_dir, f"{base_name}.{format}")

            if format == 'html':
                reporter.generate_html(output_file)
            elif format == 'json':
                reporter.generate_json(output_file)
            elif format == 'markdown':
                reporter.generate_markdown(output_file)

            click.echo(f"  ✓ Report saved: {output_file}")

        except Exception as e:
            click.echo(f"  ✗ Error: {str(e)}", err=True)

    click.echo(f"\n✓ Batch analysis complete. Reports saved to: {output_dir}")


def _render_and_exit(results, output, fmt, severity):
    """Filter by severity, render in the requested format, and set exit code."""
    # Classify and summarize before filtering, so the OWASP table reflects every
    # finding rather than only those at or above the chosen severity.
    annotate(results)
    severity_order = {'INFO': 0, 'LOW': 1, 'MEDIUM': 2, 'HIGH': 3, 'CRITICAL': 4}
    min_severity = severity_order[severity]
    results['findings'] = [
        f for f in results.get('findings', [])
        if severity_order.get(f.get('severity', 'INFO'), 0) >= min_severity
    ]

    reporter = Reporter(results)
    if fmt == 'console':
        reporter.print_console()
    else:
        {'html': reporter.generate_html,
         'json': reporter.generate_json,
         'markdown': reporter.generate_markdown}[fmt](output)
        click.echo(f"\nReport saved to: {output}")

    findings = results.get('findings', [])
    click.echo(f"\nTotal findings: {len(findings)}")
    critical = sum(1 for f in findings if f.get('severity') == 'CRITICAL')
    high = sum(1 for f in findings if f.get('severity') == 'HIGH')
    if critical:
        click.echo(f"⚠️  {critical} CRITICAL issues found!")
        sys.exit(2)
    if high:
        click.echo(f"⚠️  {high} HIGH severity issues found!")
        sys.exit(1)


@main.command()
@click.argument('package')
@click.option('--serial', help='Target device serial (adb -s); required if multiple devices')
@click.option('--duration', default=20.0, type=float, help='Instrumentation window in seconds')
@click.option('--apk', 'apk_path', type=click.Path(exists=True),
              help='Install this APK on the device before running')
@click.option('--attach', is_flag=True, help='Attach to a running process instead of spawning')
@click.option('--no-frida', is_flag=True, help='Disable Frida runtime instrumentation')
@click.option('--no-logcat', is_flag=True, help='Disable logcat sensitive-data scanning')
@click.option('--traffic', is_flag=True, help='Capture live network traffic via mitmdump')
@click.option('--proxy-port', default=8080, type=int, help='mitmdump listen port')
@click.option('--har', 'har_path', type=click.Path(exists=True),
              help='Analyze an existing HAR export (no device needed)')
@click.option('--flows', 'flows_path', type=click.Path(exists=True),
              help='Analyze an existing flow JSONL capture (no device needed)')
@click.option('--output', '-o', default='dynamic-report.html', help='Output file path')
@click.option('--format', '-f', 'fmt',
              type=click.Choice(['html', 'json', 'markdown', 'console']),
              default='html', help='Report format')
@click.option('--severity', '-s',
              type=click.Choice(['CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'INFO']),
              default='INFO', help='Minimum severity level to report')
def dynamic(package, serial, duration, apk_path, attach, no_frida, no_logcat,
            traffic, proxy_port, har_path, flows_path, output, fmt, severity):
    """Run dynamic (runtime) analysis against PACKAGE on a connected device.

    Observes insecure runtime behavior (weak crypto, TLS trust handling,
    insecure storage, WebView config, and sensitive data in logs/traffic)
    for authorized assessment of apps you own or are permitted to test.
    Unavailable tools (adb/frida/mitmproxy) are skipped, not fatal.
    """
    from .dynamic import DynamicAnalyzer, DynamicConfig

    cfg = DynamicConfig(
        package=package, serial=serial, duration=duration, spawn=not attach,
        enable_frida=not no_frida, enable_logcat=not no_logcat,
        enable_traffic=traffic, proxy_port=proxy_port, apk_path=apk_path,
        har_path=har_path, flows_path=flows_path,
    )

    click.echo(f"Starting dynamic analysis of {package}...")
    results = DynamicAnalyzer(cfg).analyze(
        on_event=lambda e: None  # live streaming hook reserved for future use
    )

    errors = results.get('metadata', {}).get('component_errors', {})
    for component, message in errors.items():
        click.echo(f"  [skipped] {component}: {message}", err=True)
    ran = results.get('metadata', {}).get('components_run', [])
    click.echo(f"  Components run: {', '.join(ran) if ran else 'none'}")

    _render_and_exit(results, output, fmt, severity)


@main.command('build-agent')
@click.option('--rebuild', is_flag=True, help='Recompile even if a bundle exists')
def build_agent(rebuild):
    """Compile the Frida observer agent (bundles frida-java-bridge).

    Useful in CI to produce observer.bundle.js ahead of time so runtime
    analysis needs no network or Node toolchain on the test host.
    """
    from .dynamic.instrumentation import ensure_agent_bundle, InstrumentationError
    try:
        path = ensure_agent_bundle(rebuild=rebuild)
        click.echo(f"Agent bundle ready: {path}")
    except InstrumentationError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(1)


@main.command()
def info():
    """Display information about the analyzer"""

    click.echo("""
Mobile Security Analyzer v1.4.0

Based on OWASP Mobile Top 10, MASVS, and the Mobile Application Security
Testing Guide (MASTG).

Static analysis (analyze/batch) - APK, AAR, JAR:
  Manifest, permissions, components, crypto strings, secrets, obfuscation.

Static analysis (analyze/batch) - IPA (iOS):
  App Transport Security, URL schemes, permissions, entitlements and
  provisioning, binary hardening (PIE, stack canaries, ARC, encryption),
  risky APIs, and hardcoded secrets in the bundle.

Static analysis (analyze) - Xcode project (directory/.xcodeproj/.xcworkspace):
  Release build settings, target Info.plist and entitlements, Swift Package
  pins, and Swift/Objective-C source for insecure APIs and secrets.

Dynamic analysis (dynamic) - live app on a device/emulator:
  Runtime crypto & TLS trust handling, insecure storage, WebView config,
  and sensitive data in logs/network traffic. Requires adb + frida-server;
  optional mitmproxy for traffic. Offline HAR/JSONL traffic analysis needs
  no device. For authorized testing of apps you own or may assess.

Security checks performed:
  - M1: Improper Platform Usage
  - M2: Insecure Data Storage
  - M3: Insecure Communication
  - M4: Insecure Authentication
  - M5: Insufficient Cryptography
  - M6: Insecure Authorization
  - M7: Client Code Quality
  - M8: Code Tampering
  - M9: Reverse Engineering
  - M10: Extraneous Functionality

For more information: https://owasp.org/www-project-mobile-top-10/
    """)


if __name__ == '__main__':
    main()
