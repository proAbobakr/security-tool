"""
Reader for Xcode projects (.xcodeproj).

project.pbxproj uses the old OpenStep plist syntax, which plistlib cannot
read, so this module includes a small parser for it. On top of that it
resolves effective build settings per target and configuration the way Xcode
layers them: project .xcconfig, project settings, target .xcconfig, target
settings, with $(inherited) expanded at each step.
"""

import os
import re
from typing import Any, Dict, List, Optional

MAX_PBXPROJ_BYTES = 64 * 1024 * 1024
MAX_XCCONFIG_BYTES = 1024 * 1024
_MAX_DEPTH = 200
_MAX_INCLUDE_DEPTH = 8

_WS = re.compile(r"(?:\s+|//[^\n]*|/\*.*?\*/)+", re.S)
_UNQUOTED = re.compile(r"[A-Za-z0-9_$+/:.\-]+")
_PLAIN = re.compile(r'[^"\\]*')
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "a": "\a",
            "b": "\b", "f": "\f", "v": "\v", "'": "'"}
_VAR = re.compile(r"\$[({]([A-Za-z0-9_]+)(?::[^)}]*)?[)}]")
_INHERITED = ("$(inherited)", "${inherited}")
_XCCONFIG_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)(\[[^\]]*\])?\s*=\s*(.*)$")
_XCCONFIG_INCLUDE = re.compile(r'^\s*#include\??\s+"([^"]+)"')


class OpenStepError(ValueError):
    """Raised when text is not valid OpenStep plist syntax."""


def parse_openstep(text: str) -> Any:
    parser = _Parser(text)
    return parser.value(0)


class _Parser:
    def __init__(self, text: str):
        self.s = text
        self.i = 0

    def error(self, message: str):
        raise OpenStepError(f"{message} at offset {self.i}")

    def peek(self) -> str:
        match = _WS.match(self.s, self.i)
        if match:
            self.i = match.end()
        if self.i >= len(self.s):
            self.error("unexpected end of input")
        return self.s[self.i]

    def expect(self, char: str) -> None:
        if self.peek() != char:
            self.error(f"expected {char!r}")
        self.i += 1

    def value(self, depth: int) -> Any:
        if depth > _MAX_DEPTH:
            self.error("nesting too deep")
        char = self.peek()
        if char == "{":
            return self.dictionary(depth)
        if char == "(":
            return self.array(depth)
        if char == '"':
            return self.quoted()
        if char == "<":
            return self.data()
        match = _UNQUOTED.match(self.s, self.i)
        if not match:
            self.error(f"unexpected character {char!r}")
        self.i = match.end()
        return match.group()

    def dictionary(self, depth: int) -> Dict[str, Any]:
        self.i += 1
        out: Dict[str, Any] = {}
        while True:
            if self.peek() == "}":
                self.i += 1
                return out
            key = self.value(depth + 1)
            if not isinstance(key, str):
                self.error("dictionary key must be a string")
            self.expect("=")
            out[key] = self.value(depth + 1)
            self.expect(";")

    def array(self, depth: int) -> List[Any]:
        self.i += 1
        out: List[Any] = []
        while True:
            if self.peek() == ")":
                self.i += 1
                return out
            out.append(self.value(depth + 1))
            char = self.peek()
            if char == ",":
                self.i += 1
            elif char != ")":
                self.error("expected ',' or ')'")

    def quoted(self) -> str:
        self.i += 1
        parts: List[str] = []
        s = self.s
        while True:
            match = _PLAIN.match(s, self.i)
            parts.append(match.group())
            self.i = match.end()
            if self.i >= len(s):
                self.error("unterminated string")
            if s[self.i] == '"':
                self.i += 1
                return "".join(parts)
            if self.i + 1 >= len(s):
                self.error("unterminated escape")
            esc = s[self.i + 1]
            if esc in "Uu":
                try:
                    parts.append(chr(int(s[self.i + 2:self.i + 6], 16)))
                except ValueError:
                    self.error("invalid unicode escape")
                self.i += 6
            elif esc in "01234567":
                digits = re.match(r"[0-7]{1,3}", s[self.i + 1:self.i + 4]).group()
                parts.append(chr(int(digits, 8)))
                self.i += 1 + len(digits)
            else:
                parts.append(_ESCAPES.get(esc, esc))
                self.i += 2

    def data(self) -> bytes:
        end = self.s.find(">", self.i)
        if end == -1:
            self.error("unterminated data")
        raw = self.s[self.i + 1:end]
        self.i = end + 1
        try:
            return bytes.fromhex("".join(raw.split()))
        except ValueError:
            self.error("invalid data literal")


# -- build settings ---------------------------------------------------------
def as_text(value: Any) -> str:
    if isinstance(value, list):
        return " ".join(str(v) for v in value)
    return value if isinstance(value, str) else ""


def as_tokens(value: Any) -> List[str]:
    if isinstance(value, list):
        return [str(v) for v in value]
    return value.split() if isinstance(value, str) else []


def merge_settings(merged: Dict[str, Any], layer: Dict[str, Any]) -> None:
    """Apply one settings layer, expanding $(inherited) from what is below it."""
    for key, value in layer.items():
        previous = merged.get(key)
        if isinstance(value, list):
            items: List[str] = []
            for item in value:
                if item in _INHERITED:
                    items.extend(as_tokens(previous))
                else:
                    items.append(str(item))
            merged[key] = items
        elif isinstance(value, str):
            for token in _INHERITED:
                value = value.replace(token, as_text(previous))
            merged[key] = value.strip()


def expand(value: Any, settings: Dict[str, Any], extra: Dict[str, str]) -> str:
    """Substitute $(VAR) references from `extra` and the build settings."""
    text = as_text(value)
    for _ in range(5):
        new = _VAR.sub(lambda m: extra.get(m.group(1), as_text(settings.get(m.group(1), ""))), text)
        if new == text:
            break
        text = new
    return text


def read_xcconfig(path: Optional[str], depth: int = 0) -> Dict[str, str]:
    """Parse an .xcconfig file (following #include), ignoring conditional keys."""
    if not path or depth > _MAX_INCLUDE_DEPTH or not os.path.isfile(path):
        return {}
    if os.path.getsize(path) > MAX_XCCONFIG_BYTES:
        return {}
    settings: Dict[str, str] = {}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            include = _XCCONFIG_INCLUDE.match(line)
            if include:
                target = os.path.join(os.path.dirname(path), include.group(1))
                merge_settings(settings, read_xcconfig(target, depth + 1))
                continue
            match = _XCCONFIG_LINE.match(line)
            if not match or match.group(2):
                continue
            # Xcode treats `//` as a comment start in xcconfig values.
            value = match.group(3).split("//", 1)[0].strip().rstrip(";").strip()
            merge_settings(settings, {match.group(1): value})
    return settings


class XcodeProject:
    """Parsed .xcodeproj with build-setting resolution."""

    def __init__(self, xcodeproj_path: str):
        self.path = os.path.abspath(xcodeproj_path)
        self.name = os.path.splitext(os.path.basename(self.path.rstrip(os.sep)))[0]
        self.srcroot = os.path.dirname(self.path)

        pbxproj = os.path.join(self.path, "project.pbxproj")
        if not os.path.isfile(pbxproj):
            raise ValueError(f"{pbxproj} not found")
        if os.path.getsize(pbxproj) > MAX_PBXPROJ_BYTES:
            raise ValueError("project.pbxproj is too large to analyze")
        with open(pbxproj, encoding="utf-8", errors="replace") as fh:
            root = parse_openstep(fh.read())

        objects = root.get("objects") if isinstance(root, dict) else None
        project = objects.get(root.get("rootObject")) if isinstance(objects, dict) else None
        if not isinstance(project, dict):
            raise ValueError("project.pbxproj has no objects/rootObject")
        self.objects: Dict[str, Any] = objects
        self.project: Dict[str, Any] = project

        self._parents: Dict[str, str] = {}
        for oid, obj in objects.items():
            if isinstance(obj, dict) and obj.get("isa") in ("PBXGroup", "PBXVariantGroup"):
                for child in obj.get("children") or []:
                    if isinstance(child, str):
                        self._parents[child] = oid

    def obj(self, oid: Any) -> Dict[str, Any]:
        found = self.objects.get(oid) if isinstance(oid, str) else None
        return found if isinstance(found, dict) else {}

    def native_targets(self) -> List[Dict[str, Any]]:
        targets = [self.obj(t) for t in self.project.get("targets") or []]
        return [t for t in targets if t.get("isa") == "PBXNativeTarget"]

    def swift_packages(self) -> List[Dict[str, Any]]:
        return [o for o in self.objects.values()
                if isinstance(o, dict) and o.get("isa") == "XCRemoteSwiftPackageReference"]

    def resolve_file(self, ref_id: Any, depth: int = 0) -> Optional[str]:
        """Absolute path of a file reference, following its group hierarchy."""
        if depth > 64:
            return None
        ref = self.obj(ref_id)
        path = ref.get("path") or ""
        if not isinstance(path, str):
            return None
        tree = ref.get("sourceTree")
        if tree == "SOURCE_ROOT":
            return os.path.normpath(os.path.join(self.srcroot, path))
        if tree == "<absolute>":
            return os.path.normpath(path)
        if tree == "<group>":
            parent = self._parents.get(ref_id)
            base = self.resolve_file(parent, depth + 1) if parent else self.srcroot
            return os.path.normpath(os.path.join(base, path)) if base else None
        return None

    def _configurations(self, owner: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        config_list = self.obj(owner.get("buildConfigurationList"))
        out: Dict[str, Dict[str, Any]] = {}
        for cid in config_list.get("buildConfigurations") or []:
            config = self.obj(cid)
            if isinstance(config.get("name"), str):
                out[config["name"]] = config
        return out

    def _layers(self, config: Dict[str, Any]) -> List[Dict[str, Any]]:
        base = config.get("baseConfigurationReference")
        xcconfig = read_xcconfig(self.resolve_file(base)) if base else {}
        settings = config.get("buildSettings")
        return [xcconfig, settings if isinstance(settings, dict) else {}]

    def target_settings(self, target: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        """Effective build settings for each of a target's configurations."""
        project_configs = self._configurations(self.project)
        result: Dict[str, Dict[str, Any]] = {}
        for name, config in self._configurations(target).items():
            layers = self._layers(project_configs[name]) if name in project_configs else []
            merged: Dict[str, Any] = {}
            for layer in layers + self._layers(config):
                merge_settings(merged, layer)
            result[name] = merged
        return result

    def path_variables(self, target: Dict[str, Any], settings: Dict[str, Any]) -> Dict[str, str]:
        target_name = str(target.get("name") or "")
        return {
            "SRCROOT": self.srcroot, "PROJECT_DIR": self.srcroot, "SOURCE_ROOT": self.srcroot,
            "PROJECT_NAME": self.name, "TARGET_NAME": target_name,
            "PRODUCT_NAME": expand(settings.get("PRODUCT_NAME", target_name), settings,
                                   {"TARGET_NAME": target_name}),
        }

    def setting_path(self, target: Dict[str, Any], settings: Dict[str, Any], key: str) -> Optional[str]:
        """Resolve a path-valued build setting (e.g. INFOPLIST_FILE) to a file."""
        raw = settings.get(key)
        if not raw:
            return None
        path = expand(raw, settings, self.path_variables(target, settings)).strip().strip('"')
        if not path or "$(" in path:
            return None
        return os.path.normpath(path if os.path.isabs(path) else os.path.join(self.srcroot, path))
