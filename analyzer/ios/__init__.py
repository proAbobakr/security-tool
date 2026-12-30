"""
iOS static analysis: .ipa archives and Xcode projects.
"""

from .ipa import IPAAnalyzer
from .xcode import XcodeProjectAnalyzer

__all__ = ["IPAAnalyzer", "XcodeProjectAnalyzer"]
