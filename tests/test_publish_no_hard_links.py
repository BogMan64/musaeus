"""A publish refuses when the filesystem has no hard links.

link() is the no-replace primitive. On a filesystem without hard links
(exFAT, some network mounts) there is none, so the publish must stop rather
than rename, which replaces on POSIX.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from musaeus.publish import publish_new

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="Windows rename already refuses an existing name"
)


@pytest.mark.parametrize("err", [errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS, errno.EMLINK])
def test_a_filesystem_without_links_refuses(tmp_path: Path, monkeypatch, err: int) -> None:
    part = tmp_path / "out.part"
    part.write_bytes(b"new")
    out = tmp_path / "out"
    out.write_bytes(b"took the name")

    def no_link(src, dst, **kwargs):
        raise OSError(err, os.strerror(err))

    monkeypatch.setattr(os, "link", no_link)
    with pytest.raises(OSError, match="no hard links") as caught:
        publish_new(part, out)

    assert caught.value.errno == errno.EOPNOTSUPP
    assert out.read_bytes() == b"took the name"
    assert part.exists(), "the part was dropped although nothing was published"


def test_a_platform_without_link_refuses(tmp_path: Path, monkeypatch) -> None:
    part = tmp_path / "out.part"
    part.write_bytes(b"new")
    out = tmp_path / "out"
    out.write_bytes(b"took the name")

    def no_link(src, dst, **kwargs):
        raise NotImplementedError

    monkeypatch.setattr(os, "link", no_link)
    with pytest.raises(OSError, match="no hard links"):
        publish_new(part, out)

    assert out.read_bytes() == b"took the name"
