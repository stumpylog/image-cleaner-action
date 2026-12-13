"""
Signatures are laid out the way cosign 3 stores them on registries without a
referrers API: a `sha256-<signed digest>` tag on an image index, holding untagged
sigstore bundle manifests which name the signed digest as their subject
"""

import sys

import httpx
import pytest
from pytest_httpx import HTTPXMock

import main_untagged

INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"


def digest(char: str) -> str:
    return f"sha256:{char * 64}"


def signature_tag(signed: str) -> str:
    return signed.replace(":", "-")


class FakeRegistry:
    """A package's versions and manifests, served for both the GitHub API and ghcr.io"""

    def __init__(self) -> None:
        self.versions: dict[str, list[str]] = {}
        self.children: dict[str, list[str]] = {}
        self.subjects: dict[str, str] = {}
        # In the registry, but not in the GitHub version listing
        self.unlisted: set[str] = set()
        self.errors: dict[str, int] = {}
        self.deleted: list[str] = []
        self.fetched_after_delete: set[str] = set()

    def add(self, name: str, tags: list[str] | None = None, children: list[str] | None = None) -> None:
        self.versions[name] = tags or []
        if children:
            self.children[name] = children

    def sign(self, signed: str, index: str, *bundles: str) -> None:
        self.add(index, [signature_tag(signed)], list(bundles))
        for bundle in bundles:
            self.add(bundle)
            self.subjects[bundle] = signed

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/rate_limit":
            return httpx.Response(200, json={"rate": {"limit": 5000, "remaining": 5000, "reset": 0}})
        if request.method == "DELETE":
            self.deleted.append(list(self.versions)[int(path.rsplit("/", 1)[1])])
            return httpx.Response(204)
        if path.endswith("/versions"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": index,
                        "name": name,
                        "url": f"https://api.github.com/orgs/owner/packages/container/pkg/versions/{index}",
                        "metadata": {"container": {"tags": tags}},
                    }
                    for index, (name, tags) in enumerate(self.versions.items())
                ],
            )
        return self._manifest(path.rsplit("/", 1)[1])

    def _manifest(self, reference: str) -> httpx.Response:
        if self.deleted:
            self.fetched_after_delete.add(reference)
        name = next(
            (n for n, tags in self.versions.items() if reference == n or reference in tags),
            reference if reference in self.unlisted else None,
        )
        if (failing := name or reference) in self.errors:
            return httpx.Response(self.errors[failing])
        if name is None or name in self.deleted:
            return httpx.Response(404)
        if name in self.children:
            body = {
                "mediaType": INDEX,
                "manifests": [{"digest": child, "mediaType": MANIFEST} for child in self.children[name]],
            }
            return httpx.Response(200, json=body, headers={"Content-Type": INDEX})
        body = {"mediaType": MANIFEST}
        if name in self.subjects:
            body["subject"] = {"digest": self.subjects[name]}
        return httpx.Response(200, json=body, headers={"Content-Type": MANIFEST})


@pytest.fixture
def registry(httpx_mock: HTTPXMock) -> FakeRegistry:
    fake = FakeRegistry()
    httpx_mock.add_callback(fake, is_reusable=True)
    # A tagged image, so the package isn't made up of only signatures
    fake.add(digest("0"), ["latest"])
    return fake


async def run_cleaner(monkeypatch: pytest.MonkeyPatch, *, clean_signatures: bool = True) -> None:
    argv = ["main_untagged.py", "--token", "t", "--owner", "owner", "--name", "pkg"]
    argv += ["--is-org", "true", "--delete", "true"]
    argv += ["--clean-signatures", str(clean_signatures)]
    monkeypatch.setattr(sys, "argv", argv)
    await main_untagged._main()


@pytest.mark.asyncio
async def test_orphaned_signature_is_deleted_before_its_bundles(
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry.add(digest("a"))  # An old image, about to be deleted as untagged
    registry.sign(digest("a"), digest("1"), digest("2"), digest("3"))
    registry.sign(digest("f"), digest("4"), digest("5"))  # Signed image already gone

    await run_cleaner(monkeypatch)

    assert set(registry.deleted) == {digest(c) for c in "a12345"}
    # So an interrupted run can't leave a signature tag pointing at nothing
    for index, bundle in (("1", "2"), ("1", "3"), ("4", "5")):
        assert registry.deleted.index(digest(index)) < registry.deleted.index(digest(bundle))


@pytest.mark.asyncio
async def test_signature_of_a_kept_image_is_kept_while_others_are_deleted(
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry.add(digest("a"), ["2.0.0"], [digest("b")])
    registry.add(digest("b"))  # Untagged, but part of 2.0.0
    registry.add(digest("c"))
    registry.sign(digest("a"), digest("1"), digest("2"))
    registry.sign(digest("b"), digest("3"), digest("4"))

    await run_cleaner(monkeypatch)

    assert registry.deleted == [digest("c")]
    # Kept signatures are confirmed to still be intact, along with the images
    assert {"2.0.0", signature_tag(digest("a")), signature_tag(digest("b"))} <= registry.fetched_after_delete


@pytest.mark.asyncio
async def test_signatures_of_signatures_are_kept(
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry.add(digest("a"), ["2.0.0"])
    # Listed before what they sign, so the order can't matter
    registry.sign(digest("4"), digest("5"), digest("6"))  # Signs a bundle
    registry.sign(digest("1"), digest("3"), digest("4"))  # Signs a signature
    registry.sign(digest("a"), digest("1"), digest("2"))

    await run_cleaner(monkeypatch)

    assert registry.deleted == []


@pytest.mark.asyncio
async def test_signature_of_a_signature_of_a_removed_image_is_deleted(
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry.add(digest("a"))
    registry.sign(digest("a"), digest("1"), digest("2"))
    registry.sign(digest("1"), digest("3"), digest("4"))

    await run_cleaner(monkeypatch)

    assert set(registry.deleted) == {digest(c) for c in "a1234"}


@pytest.mark.asyncio
async def test_images_with_a_signature_style_tag_are_not_signatures(
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A plain image and a multi-arch image tagged with some other hash
    registry.add(digest("1"), [signature_tag(digest("f"))])
    registry.add(digest("2"), [signature_tag(digest("e"))], [digest("3")])
    registry.add(digest("3"))
    # An image tagged with its own digest to keep it around
    registry.add(digest("4"), [signature_tag(digest("4"))])

    await run_cleaner(monkeypatch)

    assert registry.deleted == []


@pytest.mark.asyncio
async def test_other_tags_and_suffixes_are_not_signatures(
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry.sign(digest("f"), digest("1"), digest("2"))
    registry.versions[digest("1")].append("keep-me")
    registry.add(digest("3"), [f"{signature_tag(digest('f'))}.sig"])

    await run_cleaner(monkeypatch)

    assert registry.deleted == []


@pytest.mark.asyncio
async def test_signature_is_kept_if_the_signed_digest_is_only_missing_from_the_listing(
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry.unlisted.add(digest("f"))
    registry.sign(digest("f"), digest("1"), digest("2"))

    await run_cleaner(monkeypatch)

    assert registry.deleted == []


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["f", "1", "2"])
async def test_nothing_is_deleted_if_a_signature_cannot_be_checked(
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
    broken: str,
) -> None:
    registry.add(digest("a"))
    registry.sign(digest("f"), digest("1"), digest("2"))
    registry.errors[digest(broken)] = 500

    with pytest.raises(httpx.HTTPStatusError):
        await run_cleaner(monkeypatch)

    assert registry.deleted == []


@pytest.mark.asyncio
async def test_signature_listed_by_a_kept_index_is_kept(
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry.add(digest("a"), ["2.0.0"], [digest("1")])
    registry.sign(digest("f"), digest("1"), digest("2"))

    await run_cleaner(monkeypatch)

    assert registry.deleted == []


@pytest.mark.asyncio
async def test_package_holding_only_signatures_is_left_alone(
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Such as one set as cosign's COSIGN_REPOSITORY, where the signed images live elsewhere
    del registry.versions[digest("0")]
    registry.sign(digest("e"), digest("1"), digest("2"))
    registry.sign(digest("f"), digest("3"), digest("4"))

    await run_cleaner(monkeypatch)

    assert registry.deleted == []


@pytest.mark.asyncio
async def test_orphaned_signature_is_kept_by_default(
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry.add(digest("a"))
    registry.sign(digest("a"), digest("1"), digest("2"))

    await run_cleaner(monkeypatch, clean_signatures=False)

    assert registry.deleted == [digest("a")]


@pytest.mark.asyncio
async def test_orphaned_signature_missing_a_bundle_is_still_deleted(
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry.add(digest("a"))
    registry.sign(digest("f"), digest("1"), digest("2"), digest("3"))
    del registry.versions[digest("3")]  # Removed by hand, the index still lists it

    await run_cleaner(monkeypatch)

    assert set(registry.deleted) == {digest(c) for c in "a12"}


@pytest.mark.asyncio
@pytest.mark.parametrize("bundles", [["2", "3"], ["3"]])
async def test_broken_signature_of_a_kept_image_does_not_fail_the_run(
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
    bundles: list[str],
) -> None:
    registry.add(digest("a"), ["2.0.0"])
    registry.add(digest("b"))
    registry.sign(digest("a"), digest("1"), *(digest(c) for c in bundles))
    del registry.versions[digest("3")]

    await run_cleaner(monkeypatch)

    assert registry.deleted == [digest("b")]


@pytest.mark.asyncio
async def test_old_format_tags_do_not_hide_a_signature_only_package(
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del registry.versions[digest("0")]
    registry.sign(digest("e"), digest("1"), digest("2"))
    registry.add(digest("3"), [f"{signature_tag(digest('f'))}.sig"])

    await run_cleaner(monkeypatch)

    assert registry.deleted == []


@pytest.mark.asyncio
async def test_index_is_not_a_signature_unless_every_manifest_names_its_tag(
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry.sign(digest("f"), digest("1"), digest("2"))
    registry.children[digest("1")].append(digest("3"))
    registry.add(digest("3"))  # No subject
    registry.add(digest("4"), [signature_tag(digest("e"))])
    registry.children[digest("4")] = []

    await run_cleaner(monkeypatch)

    assert registry.deleted == []
