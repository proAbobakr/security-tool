"""
iOS static analysis: .ipa archives (Info.plist, entitlements, Mach-O binary).
"""

from .ipa import IPAAnalyzer

__all__ = ["IPAAnalyzer"]
