"""Detect the true extension of files served by Géorisques.

Géorisques names and serves every file as `<id>.pdf` (`application/pdf`), converted or not:
only its first bytes tell."""

from documentcloud.constants import SUPPORTED_EXTENSIONS

# Readers accept up to 1 KB of junk before a PDF's header
PROBE_SIZE = 1024

# Each format's first bytes ("magic numbers"): https://en.wikipedia.org/wiki/List_of_file_signatures
# A new one's extension must be in SUPPORTED_EXTENSIONS, or DocumentCloud can't take the file.
SIGNATURES = (
    (b"PK\x03\x04", "zip"),
    # OLE2 holds .doc, .xls and .ppt alike: LibreOffice tells them apart by content
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "doc"),
    (b"{\\rtf", "rtf"),
    (b"\xff\xd8\xff", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
    (b"II*\x00", "tif"),
    (b"MM\x00*", "tif"),
)

ODF_TYPES = {
    "application/vnd.oasis.opendocument.text": "odt",
    "application/vnd.oasis.opendocument.spreadsheet": "ods",
    "application/vnd.oasis.opendocument.presentation": "odp",
    "application/vnd.oasis.opendocument.graphics": "odg",
}
OOXML_TYPES = {"word/": "docx", "xl/": "xlsx", "ppt/": "pptx"}
UNKNOWN_CONTAINER = "office container"


def is_supported(extension):
    return f".{extension}" in SUPPORTED_EXTENSIONS


def sniff(head):
    """The file's extension read from its first bytes (`pdf`, `zip`, `doc`…), or None when empty or unknown."""
    for signature, extension in SIGNATURES:
        if head.startswith(signature):
            return extension
    if b"%PDF" in head[:PROBE_SIZE]:
        return "pdf"
    return None


def detect_office_type(archive):
    """ODT, DOCX etc files are ZIPs inside, so they share a plain ZIP's first bytes: the entries tell them
    apart. Returns the office extension, UNKNOWN_CONTAINER for another office format, or None for a
    plain archive."""
    names = archive.namelist()
    if "mimetype" in names:
        with archive.open("mimetype") as file:
            mimetype = file.read(200).decode("ascii", "replace").strip()
        if mimetype.startswith("application/vnd.oasis.opendocument"):
            return ODF_TYPES.get(mimetype, UNKNOWN_CONTAINER)
    if "[Content_Types].xml" in names:
        for folder, extension in OOXML_TYPES.items():
            if any(name.startswith(folder) for name in names):
                return extension
        return UNKNOWN_CONTAINER
    return None
