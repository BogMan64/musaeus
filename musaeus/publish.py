"""Give a file a name without replacing a file that took it.

A rename replaces on POSIX. So a name the caller checked and found free is
not a promise: a file made there in the meantime is lost with no record.
The trash move learned this (#369). link() refuses an existing name, and
Windows rename already refuses an existing destination.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

#: Errnos a filesystem without hard links gives. A rename would publish, but
#: it can replace, so the publish refuses instead.
NO_LINK_ERRNOS = (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS, errno.EMLINK)


def no_hard_links(destination: Path) -> OSError:
    """The error for a filesystem that cannot publish without replacing."""
    return OSError(
        errno.EOPNOTSUPP,
        f"cannot publish {destination.name} without replacing a file: "
        "this filesystem has no hard links",
    )


def publish_without_replace(part: Path, destination: Path) -> None:
    """Give *part* the name *destination* without replacing a file there.

    link() refuses an existing name; the caller then drops the part's own
    name, or keeps it as it needs. Windows rename already refuses an existing
    destination, and moves the part there.

    A filesystem without hard links has no no-replace primitive, so this
    refuses rather than rename over a file.
    """
    if os.name == "nt":
        os.rename(part, destination)
        return
    try:
        os.link(part, destination, follow_symlinks=False)
    except NotImplementedError:
        raise no_hard_links(destination) from None
    except OSError as exc:
        if exc.errno in NO_LINK_ERRNOS:
            raise no_hard_links(destination) from None
        raise


def publish_new(part: Path, destination: Path) -> None:
    """Publish a new output at a name believed free; drop the part's name.

    For an output the caller checked is not there: a file that took the name
    raises FileExistsError and is never replaced.
    """
    publish_without_replace(part, destination)
    part.unlink(missing_ok=True)
