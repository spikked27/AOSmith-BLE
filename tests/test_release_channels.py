"""Publishing is explicit and restricted by branch and version."""

import pytest

from scripts.publish_release import release_flags


@pytest.mark.parametrize(
    ("branch", "version", "expected"),
    [
        ("beta", "3.2.3b1", ["--prerelease", "--latest=false"]),
        ("latest", "3.2.3", ["--latest"]),
    ],
)
def test_publish_flags(branch, version, expected):
    assert release_flags(branch, version, version) == expected


@pytest.mark.parametrize(
    ("branch", "version", "confirmed"),
    [
        ("beta", "3.2.3", "3.2.3"),
        ("latest", "3.2.3b1", "3.2.3b1"),
        ("main", "3.2.3", "3.2.3"),
        ("latest", "3.2.3", "3.2.2"),
        ("beta", "3.2.3b0", "3.2.3b0"),
    ],
)
def test_reject_unconfirmed_or_wrong_channel(branch, version, confirmed):
    with pytest.raises(ValueError):
        release_flags(branch, version, confirmed)
