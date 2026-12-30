"""
Minimal, dependency-free Mach-O parser for security checks.

Reads only what the IPA analyzer needs from thin or universal (fat) binaries:
header flags (PIE), encryption info, imported/defined symbol names, and the
entitlements embedded in the code signature. Input is untrusted, so every read
is bounds-checked and malformed data raises MachOError instead of crashing.
"""

import plistlib
import struct
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

MH_MAGIC = 0xFEEDFACE
MH_MAGIC_64 = 0xFEEDFACF
FAT_MAGIC = 0xCAFEBABE
FAT_MAGIC_64 = 0xCAFEBABF

MH_EXECUTE = 0x2
MH_PIE = 0x200000

LC_SYMTAB = 0x2
LC_CODE_SIGNATURE = 0x1D
LC_ENCRYPTION_INFO = 0x21
LC_ENCRYPTION_INFO_64 = 0x2C

CSMAGIC_EMBEDDED_SIGNATURE = 0xFADE0CC0
CSMAGIC_EMBEDDED_ENTITLEMENTS = 0xFADE7171

CPU_NAMES = {
    7: "x86",
    0x01000007: "x86_64",
    12: "armv7",
    0x0100000C: "arm64",
    0x0200000C: "arm64_32",
}

_MAX_FAT_ARCHS = 32
_MAX_SIG_BLOBS = 64


class MachOError(ValueError):
    """Raised when data is not a well-formed Mach-O binary."""


@dataclass
class MachOSlice:
    arch: str
    is_64: bool
    filetype: int
    flags: int
    cryptid: Optional[int] = None
    has_code_signature: bool = False
    entitlements: Optional[Dict[str, Any]] = None
    symbols: Set[str] = field(default_factory=set)
    data: bytes = b""

    @property
    def pie(self) -> bool:
        return bool(self.flags & MH_PIE)

    @property
    def is_executable(self) -> bool:
        return self.filetype == MH_EXECUTE


def _unpack(fmt: str, data: bytes, offset: int) -> Tuple:
    try:
        return struct.unpack_from(fmt, data, offset)
    except struct.error as exc:
        raise MachOError(f"truncated Mach-O data at offset {offset}") from exc


def parse(data: bytes, probe: Iterable[str] = ()) -> List[MachOSlice]:
    """
    Parse a thin or fat Mach-O binary into one MachOSlice per architecture.

    `probe` lists symbol names to also look for as NUL-delimited strings in
    the raw slice. This catches imports that modern binaries record only in
    chained-fixup tables rather than the classic symbol table.
    """
    if len(data) < 8:
        raise MachOError("file too small to be a Mach-O binary")
    probe = list(probe)
    magic_be = _unpack(">I", data, 0)[0]
    if magic_be in (FAT_MAGIC, FAT_MAGIC_64):
        return [_parse_thin(data[off:off + size], probe)
                for off, size in _fat_slices(data, magic_be == FAT_MAGIC_64)]
    return [_parse_thin(data, probe)]


def _fat_slices(data: bytes, is_64: bool) -> List[Tuple[int, int]]:
    nfat = _unpack(">I", data, 4)[0]
    if nfat == 0 or nfat > _MAX_FAT_ARCHS:
        raise MachOError(f"implausible fat architecture count: {nfat}")
    fmt, entry_size = (">iiQQII", 32) if is_64 else (">iiIII", 20)
    slices = []
    for i in range(nfat):
        fields = _unpack(fmt, data, 8 + i * entry_size)
        offset, size = fields[2], fields[3]
        if size == 0 or offset + size > len(data):
            raise MachOError("fat slice lies outside the file")
        slices.append((offset, size))
    return slices


def _parse_thin(data: bytes, probe: List[str]) -> MachOSlice:
    if _unpack("<I", data, 0)[0] in (MH_MAGIC, MH_MAGIC_64):
        e = "<"
    elif _unpack(">I", data, 0)[0] in (MH_MAGIC, MH_MAGIC_64):
        e = ">"
    else:
        raise MachOError("not a Mach-O binary")

    is_64 = _unpack(e + "I", data, 0)[0] == MH_MAGIC_64
    cputype, _subtype, filetype, ncmds, sizeofcmds, flags = _unpack(e + "iiIIII", data, 4)
    offset = 32 if is_64 else 28
    end = offset + sizeofcmds
    if end > len(data):
        raise MachOError("load commands extend past end of file")

    result = MachOSlice(
        arch=CPU_NAMES.get(cputype, hex(cputype & 0xFFFFFFFF)),
        is_64=is_64, filetype=filetype, flags=flags, data=data,
    )

    for _ in range(ncmds):
        if offset + 8 > end:
            raise MachOError("truncated load command table")
        cmd, cmdsize = _unpack(e + "II", data, offset)
        if cmdsize < 8 or offset + cmdsize > end:
            raise MachOError("malformed load command size")

        if cmd == LC_SYMTAB:
            _symoff, _nsyms, stroff, strsize = _unpack(e + "IIII", data, offset + 8)
            result.symbols |= _read_strtab(data, stroff, strsize)
        elif cmd in (LC_ENCRYPTION_INFO, LC_ENCRYPTION_INFO_64):
            result.cryptid = _unpack(e + "III", data, offset + 8)[2]
        elif cmd == LC_CODE_SIGNATURE:
            result.has_code_signature = True
            dataoff, datasize = _unpack(e + "II", data, offset + 8)
            result.entitlements = _read_entitlements(data, dataoff, datasize)

        offset += cmdsize

    for name in probe:
        if name not in result.symbols and b"\x00" + name.encode() + b"\x00" in data:
            result.symbols.add(name)
    return result


def _read_strtab(data: bytes, stroff: int, strsize: int) -> Set[str]:
    if stroff + strsize > len(data):
        raise MachOError("string table lies outside the binary")
    return {name.decode("ascii", "ignore")
            for name in data[stroff:stroff + strsize].split(b"\x00") if name}


def _read_entitlements(data: bytes, dataoff: int, datasize: int) -> Optional[Dict[str, Any]]:
    """Extract the XML entitlements blob from the embedded code signature."""
    blob = data[dataoff:dataoff + datasize]
    if len(blob) < 12:
        return None
    magic, _length, count = struct.unpack_from(">III", blob, 0)
    if magic != CSMAGIC_EMBEDDED_SIGNATURE:
        return None
    for i in range(min(count, _MAX_SIG_BLOBS)):
        index = 12 + i * 8
        if index + 8 > len(blob):
            break
        _slot, blob_offset = struct.unpack_from(">II", blob, index)
        if blob_offset + 8 > len(blob):
            continue
        blob_magic, blob_len = struct.unpack_from(">II", blob, blob_offset)
        if blob_magic != CSMAGIC_EMBEDDED_ENTITLEMENTS:
            continue
        try:
            parsed = plistlib.loads(blob[blob_offset + 8:blob_offset + blob_len])
        except Exception:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None
