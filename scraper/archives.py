import os
import shutil
import zipfile
from dataclasses import dataclass, field

from .file_types import (
    PROBE_SIZE,
    UNKNOWN_CONTAINER,
    detect_office_type,
    is_supported,
    sniff,
)

MAX_ARCHIVE_SIZE = 500 * 1024 * 1024
MAX_DOCUMENT_SIZE = 500 * 1024 * 1024  # DocumentCloud refuses a file of 501 MB or more
MAX_TOTAL_SIZE = 1024 * 1024 * 1024
MAX_DOCUMENTS = 500
MAX_DEPTH = 3

UTF8_NAME_FLAG = 0x800  # ZIP entry flag: the file name is stored in UTF-8
ENCRYPTED_FLAG = 0x1  # ZIP entry flag: the file is encrypted

# Files archivers add on their own (macOS, Windows): skipped without a mention
JUNK_FOLDERS = ("__MACOSX",)
JUNK_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}


def decode_name(info):
    """A document's name in the ZIP, decoded as the archiver wrote it."""
    if info.flag_bits & UTF8_NAME_FLAG:
        return info.filename
    # Without the UTF-8 flag, zipfile reads cp437; French Windows archivers write cp850
    raw = info.filename.encode("cp437")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp850")


def clean_path(name):
    """A relative path with "/" separators (used in keys and titles, never on disk)."""
    return "/".join(part for part in name.replace("\\", "/").split("/") if part not in ("", ".", ".."))


def is_junk(zip_path):
    parts = zip_path.split("/")
    return parts[0] in JUNK_FOLDERS or parts[-1] in JUNK_NAMES or parts[-1].startswith("._")


@dataclass
class UnpackedZip:
    """An archive's documents DocumentCloud can read, written to disk, and what was left out."""

    documents: list = field(default_factory=list)  # (path in the archive, local path, extension)
    skipped: list = field(default_factory=list)  # (path in the archive, reason)
    paths: set = field(default_factory=set)
    size: int = 0
    written: int = 0


def unpack_zip(archive, dest):
    """Write each document DocumentCloud can read to `dest`, unpacking nested ZIPs.
    """
    unpacked = UnpackedZip()
    _unpack(archive, dest, "", 0, unpacked)
    return unpacked


def _unpack(archive, dest, prefix, depth, unpacked):
    for info in archive.infolist():
        if info.is_dir():
            continue
        zip_path = clean_path(decode_name(info))
        if not zip_path or is_junk(zip_path):
            continue
        zip_path = prefix + zip_path

        reason = None
        if zip_path in unpacked.paths:
            reason = "same path twice"
        elif info.flag_bits & ENCRYPTED_FLAG:
            reason = "encrypted"
        elif len(unpacked.documents) >= MAX_DOCUMENTS:
            reason = f"over {MAX_DOCUMENTS} documents"
        elif info.file_size > MAX_DOCUMENT_SIZE or unpacked.size + info.file_size > MAX_TOTAL_SIZE:
            reason = "over the size cap"
        if reason:
            unpacked.skipped.append((zip_path, reason))
            continue

        local = os.path.join(dest, str(unpacked.written))
        unpacked.written += 1
        try:
            with archive.open(info) as source, open(local, "wb") as target:
                shutil.copyfileobj(source, target)
        # A damaged document raises many kinds of errors (zipfile, zlib, …)
        except Exception as e:
            unpacked.skipped.append((zip_path, f"unreadable ({e.__class__.__name__})"))
            if os.path.exists(local):
                os.remove(local)
            continue
        # zipfile never writes more than the declared size, so the caps hold even if the archive lies
        unpacked.size += info.file_size

        extension = os.path.splitext(zip_path)[1].lower().lstrip(".")
        if not is_supported(extension):
            extension = detect_type(local)
            if extension == "zip":
                extension = _unpack_nested(local, zip_path, dest, depth, unpacked)
            elif extension is None:
                unpacked.skipped.append((zip_path, "unsupported type"))
        if extension:
            unpacked.documents.append((zip_path, local, extension))
            unpacked.paths.add(zip_path)
        else:
            os.remove(local)


def detect_type(local):
    """The extension of a file on disk, read from its first bytes, or None when unknown."""
    with open(local, "rb") as file:
        return sniff(file.read(PROBE_SIZE))


def _unpack_nested(local, zip_path, dest, depth, unpacked):
    """Unpack a ZIP found inside the ZIP and return None, or return its extension when it is an office
    document (ODT, DOCX…)."""
    try:
        with zipfile.ZipFile(local) as nested:
            kind = detect_office_type(nested)
            if kind == UNKNOWN_CONTAINER:
                unpacked.skipped.append((zip_path, "unsupported office document"))
                return None
            if kind:
                return kind
            if depth + 1 >= MAX_DEPTH:
                unpacked.skipped.append((zip_path, "archive nested too deep"))
                return None
            # The nested ZIP is deleted once unpacked: only its documents count toward the cap
            unpacked.size -= os.path.getsize(local)
            folder = zip_path[:-4] if zip_path.lower().endswith(".zip") else zip_path
            _unpack(nested, dest, folder + "/", depth + 1, unpacked)
    except Exception as e:
        unpacked.skipped.append((zip_path, f"unreadable archive ({e.__class__.__name__})"))
    return None
