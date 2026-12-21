"""
Exceptions archiver raises on purpose. Catch these for expected failures (a
download that broke, an upload the Internet Archive refused); anything else
is a bug.
"""


class ArchiverError(Exception):
    """Base class for expected failures."""


class DownloadError(ArchiverError):
    """A file could not be downloaded completely."""


class UploadError(ArchiverError):
    """The Internet Archive rejected or failed an upload or request."""


class PortalError(ArchiverError):
    """The NVIDIA licensing portal (or its email verification) failed."""


class SlowDownError(UploadError):
    """The Internet Archive refused a request: too many in flight (503 SlowDown)."""
