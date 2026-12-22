"""How much RAM an Office file needs once it is unpacked and parsed.

An OOXML package is a ZIP archive of XML parts.  The size of the upload says
little about the work: XML packs 10-1000 times, and a parsed element takes
over 100 bytes whatever its length in the file.  ``inspect`` reads the
archive once in small blocks, keeps nothing, and returns an upper estimate
that the server reserves before an engine opens the file.
"""

from __future__ import annotations

import io
import lzma
import struct
import zipfile
import zlib
from dataclasses import dataclass

MIB = 1024 * 1024
MAX_PARTS = 20_000
MAX_DIRECTORY = 4 * MIB            # the archive's list of parts
_BLOCK = 256 * 1024
_XML = (".xml", ".rels", ".vml")

# Bytes of a parsed document, measured with tools/ram_load_check.py:
# an element or its end tag, an attribute, and the text itself.
_PER_TAG, _PER_ATTRIBUTE = 110, 130


class BadPackage(Exception):
    """Not a readable OOXML package."""


class TooLarge(Exception):
    """The package unpacks to more than is allowed."""


@dataclass(frozen=True)
class Package:
    unpacked: int                  # bytes of all parts
    xml: int                       # bytes of the XML parts
    tree: int                      # estimated bytes of all XML parts as trees
    largest: int                   # the same for the largest part
    streamed: int                  # of ``tree``: worksheets without inline strings
    parts: int


def _check_directory(data: bytes) -> None:
    """Refuse an oversized list of parts before ``zipfile`` builds it."""
    end = b"PK\x05\x06"
    at = len(data) - 22
    if data[at:at + 4] != end or data[-2:] != b"\0\0":
        at = data.rfind(end, max(0, len(data) - 22 - 65535))
    if at < 0 or len(data) < at + 22:
        raise BadPackage("no directory")
    if data[max(0, at - 20):at].startswith(b"PK\x06\x07"):
        raise BadPackage("zip64")          # for archives over 4 GB only
    count, size = struct.unpack_from("<HL", data, at + 10)
    if count > MAX_PARTS or size > MAX_DIRECTORY:
        raise TooLarge("parts")


def inspect(data: bytes, max_unpacked: int) -> Package:
    """Measure the package without keeping any of it in memory."""
    _check_directory(data)
    xml = tree = largest = streamed = 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = zf.infolist()
            # ``zipfile`` never returns more than the declared size of a part
            unpacked = sum(i.file_size for i in infos)
            if unpacked > max_unpacked or len(infos) > MAX_PARTS:
                raise TooLarge("unpacked size")
            for info in infos:
                if not info.filename.lower().endswith(_XML):
                    continue
                size, inline = _part_tree(zf, info)
                xml += info.file_size
                tree += size
                largest = max(largest, size)
                if info.filename.startswith("xl/worksheets/") and not inline:
                    streamed += size
    except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, RuntimeError,
            ValueError, OSError, EOFError, struct.error, zlib.error, lzma.LZMAError) as e:
        raise BadPackage(type(e).__name__) from None
    return Package(unpacked, xml, tree, largest, streamed, len(infos))


def _part_tree(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> tuple[int, bool]:
    size, inline, tail = 0, False, b""
    with zf.open(info) as part:
        while block := part.read(_BLOCK):
            size += len(block) + block.count(b"<") * _PER_TAG + block.count(b"=") * _PER_ATTRIBUTE
            inline = inline or b"inlineStr" in tail + block
            tail = block[-9:]
    return size, inline


def working_memory(p: Package, fmt: str, docutranslate: bool) -> int:
    """RAM to reserve for one document while its engine works.

    The factors are the measured peaks of each engine over ``tree`` with a
    margin (docs/v2/BETA1_AUDIT_REPORT.md)."""
    if fmt == "xlsx":
        if not docutranslate:
            return int(1.2 * p.largest) + 2 * p.xml      # parts are parsed in turn
        # worksheets are read as a stream; the strings are held twice as trees
        return int(5.5 * (p.tree - p.streamed) + 0.2 * p.streamed)
    if docutranslate:
        return int((3.5 if fmt == "docx" else 2.6) * p.tree)
    return int(4.6 * p.tree)
