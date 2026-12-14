"""
Runs the cleaners against a real registry.  Needs Docker, so these are left out
by default, run them with `uv run pytest -m registry`
"""

import sys

import pytest

import main_ephemeral
import main_untagged
from tests.real_registry import OWNER
from tests.real_registry import LocalPackage
from utils.errors import ImageVerificationError

pytestmark = [
    pytest.mark.registry,
    pytest.mark.asyncio,
    # Only the local registry is real, anything else must not leave the machine
    pytest.mark.httpx_mock(should_mock=lambda request: request.url.host != "127.0.0.1"),
]


def common_argv(script: str, package: LocalPackage, delete: bool | None) -> list[str]:
    """A delete of None leaves the flag off, to get the default"""
    argv = [script, "--token", "t", "--owner", OWNER, "--name", package.name, "--is-org", "true"]
    return argv if delete is None else [*argv, "--delete", str(delete)]


async def clean_untagged(
    monkeypatch: pytest.MonkeyPatch,
    package: LocalPackage,
    *,
    delete: bool | None = True,
    clean_signatures: bool | None = None,
) -> None:
    argv = common_argv("main_untagged.py", package, delete)
    if clean_signatures is not None:
        argv += ["--clean-signatures", str(clean_signatures)]
    monkeypatch.setattr(sys, "argv", argv)
    await main_untagged._main()


async def clean_ephemeral(
    monkeypatch: pytest.MonkeyPatch,
    package: LocalPackage,
    *,
    delete: bool | None = True,
    scheme: str = "branch",
    match_regex: str = "feature-",
) -> None:
    argv = common_argv("main_ephemeral.py", package, delete)
    argv += ["--scheme", scheme, "--repo", "repo", "--match-regex", match_regex]
    monkeypatch.setattr(sys, "argv", argv)
    await main_ephemeral._main()


def signature_tag(digest: str) -> str:
    return digest.replace(":", "-")


async def test_untagged_with_signatures_deletes_only_what_nothing_needs(
    package: LocalPackage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = package.push("latest", "one")
    package.sign(old)
    old_image = package.closure(old)
    old_signature = package.closure(package.tags()[signature_tag(old)])

    new = package.push("latest", "two")  # Leaves the old image and its signature orphaned

    release = package.push("2.0.0", "release")
    package.sign(release)
    first_index = package.tags()[signature_tag(release)]
    package.attest(release)  # Rewrites the signature index, leaving the first one untagged

    kept = {tag: digest for tag, digest in package.tags().items() if tag != signature_tag(old)}
    needed = set().union(*(package.closure(digest) for digest in kept.values()))

    await clean_untagged(monkeypatch, package, delete=False, clean_signatures=True)
    assert package.deleted == []

    await clean_untagged(monkeypatch, package, clean_signatures=True)

    assert set(package.deleted) == set(package.seen) - needed
    assert old_image | old_signature | {first_index} <= set(package.deleted)
    assert not any(package.exists(digest) for digest in package.deleted)
    assert package.tags() == kept
    for digest in kept.values():
        package.closure(digest)
    assert package.exists(new)
    package.verify(release)
    package.verify_attestation(release)


async def test_untagged_leaves_signatures_alone_by_default(
    package: LocalPackage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = package.push("latest", "one")
    package.sign(old)
    old_image = package.closure(old)
    signature = package.tags()[signature_tag(old)]
    package.push("latest", "two")

    await clean_untagged(monkeypatch, package)

    assert set(package.deleted) == old_image
    package.closure(signature)


async def test_nothing_is_deleted_without_asking(
    package: LocalPackage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package.push("latest", "one")
    package.push("latest", "two")  # Something for the untagged cleaner to find
    package.push("feature-gone", "gone")  # And for the ephemeral one
    package.branches = ["main"]

    for delete in (False, None):
        await clean_untagged(monkeypatch, package, delete=delete)
        await clean_ephemeral(monkeypatch, package, delete=delete)

    assert package.deleted == []


async def test_ephemeral_then_untagged_removes_deleted_branches(
    package: LocalPackage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    latest = package.push("latest", "latest")
    live = package.push("feature-live", "live")
    gone = package.push("feature-gone", "gone")
    old = package.push("feature-old", "old")
    stale_images = package.closure(gone) | package.closure(old)
    # A branch starting with a removed branch's name doesn't keep its image
    package.branches = ["main", "feature-live", "feature-gone-2"]

    await clean_ephemeral(monkeypatch, package)

    assert sorted(package.deleted) == sorted([gone, old])

    await clean_untagged(monkeypatch, package)

    assert set(package.deleted) == stale_images
    for digest in (latest, live):
        package.closure(digest)


async def test_ephemeral_removes_closed_pull_requests(
    package: LocalPackage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package.push("latest", "latest")
    package.push("pr-1", "open")
    closed = [package.push("pr-2", "closed"), package.push("pr-3", "also closed")]
    package.pull_requests = {1: "open", 2: "closed", 3: "closed"}

    await clean_ephemeral(monkeypatch, package, scheme="pull_request", match_regex=r"pr-(\d+)")

    assert sorted(package.deleted) == sorted(closed)
    assert sorted(package.tags()) == ["latest", "pr-1"]


@pytest.mark.parametrize("cleaner", [clean_untagged, clean_ephemeral])
async def test_an_image_which_no_longer_pulls_fails_the_run(
    package: LocalPackage,
    monkeypatch: pytest.MonkeyPatch,
    cleaner,
) -> None:
    package.push("latest", "one")
    kept = package.push("latest", "two")
    package.push("feature-gone", "gone")
    package.branches = ["main"]
    package.break_image(kept)

    with pytest.raises(ImageVerificationError):
        await cleaner(monkeypatch, package)

    assert package.deleted
