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

pytestmark = [
    pytest.mark.registry,
    pytest.mark.asyncio,
    # Only GitHub is faked, registry requests go through to the real one
    pytest.mark.httpx_mock(should_mock=lambda request: request.url.host == "api.github.com"),
]


def common_argv(script: str, package: LocalPackage, delete: bool) -> list[str]:
    argv = [script, "--token", "t", "--owner", OWNER, "--name", package.name]
    return [*argv, "--is-org", "true", "--delete", str(delete)]


async def clean_untagged(
    monkeypatch: pytest.MonkeyPatch,
    package: LocalPackage,
    *,
    delete: bool = True,
    clean_signatures: bool = False,
) -> None:
    argv = common_argv("main_untagged.py", package, delete)
    monkeypatch.setattr(sys, "argv", [*argv, "--clean-signatures", str(clean_signatures)])
    await main_untagged._main()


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


async def test_ephemeral_then_untagged_removes_a_deleted_branch(
    package: LocalPackage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    latest = package.push("latest", "latest")
    live = package.push("feature-live", "live")
    gone = package.push("feature-gone", "gone")
    gone_image = package.closure(gone)
    package.branches = ["main", "feature-live"]

    argv = common_argv("main_ephemeral.py", package, delete=True)
    argv += ["--scheme", "branch", "--repo", "repo", "--match-regex", "feature-"]
    monkeypatch.setattr(sys, "argv", argv)
    await main_ephemeral._main()

    assert package.deleted == [gone]

    await clean_untagged(monkeypatch, package)

    assert set(package.deleted) == gone_image
    for digest in (latest, live):
        package.closure(digest)
