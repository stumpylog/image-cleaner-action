import sys

import httpx
import pytest
from pytest_httpx import HTTPXMock

import main_untagged

INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"


def digest(char: str) -> str:
    return f"sha256:{char * 64}"


def signature_tag(char: str, suffix: str = "") -> str:
    return f"sha256-{char * 64}{suffix}"


class FakeRegistry:
    """A package's versions and manifests, served for both the GitHub API and ghcr.io"""

    def __init__(self) -> None:
        self.versions: dict[str, list[str]] = {}
        self.children: dict[str, list[str]] = {}
        self.deleted: set[str] = set()

    def add(self, name: str, tags: list[str] | None = None, children: list[str] | None = None) -> None:
        self.versions[name] = tags or []
        if children:
            self.children[name] = children

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/rate_limit":
            return httpx.Response(200, json={"rate": {"limit": 5000, "remaining": 5000, "reset": 0}})
        if request.method == "DELETE":
            self.deleted.add(list(self.versions)[int(path.rsplit("/", 1)[1])])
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
        name = next(
            (n for n, tags in self.versions.items() if reference == n or reference in tags),
            None,
        )
        if name is None or name in self.deleted:
            return httpx.Response(404)
        if name not in self.children:
            return httpx.Response(200, json={"mediaType": MANIFEST}, headers={"Content-Type": MANIFEST})
        body = {
            "mediaType": INDEX,
            "manifests": [{"digest": child, "mediaType": MANIFEST} for child in self.children[name]],
        }
        return httpx.Response(200, json=body, headers={"Content-Type": INDEX})


@pytest.fixture
def registry(httpx_mock: HTTPXMock) -> FakeRegistry:
    fake = FakeRegistry()
    httpx_mock.add_callback(fake, is_reusable=True)
    return fake


async def run_cleaner(monkeypatch: pytest.MonkeyPatch, *extra: str) -> None:
    argv = ["main_untagged.py", "--token", "t", "--owner", "owner", "--name", "pkg"]
    argv += ["--is-org", "true", "--delete", "true", *extra]
    monkeypatch.setattr(sys, "argv", argv)
    await main_untagged._main()


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", ".sig", ".att", ".sbom"])
async def test_orphaned_signature_is_deleted_with_its_contents(
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
) -> None:
    registry.add(digest("a"))  # An old image, about to be deleted as untagged
    registry.add(digest("1"), [signature_tag("a", suffix)], [digest("2")])
    registry.add(digest("2"))
    registry.add(digest("3"), [signature_tag("f", suffix)])  # Signed image already gone

    await run_cleaner(monkeypatch, "--clean-signatures", "true")

    assert registry.deleted == {digest("a"), digest("1"), digest("2"), digest("3")}


@pytest.mark.asyncio
async def test_signature_of_a_kept_image_is_kept(
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry.add(digest("a"), ["2.0.0"], [digest("b")])
    registry.add(digest("b"))  # Untagged, but part of 2.0.0
    registry.add(digest("1"), [signature_tag("a")], [digest("2")])
    registry.add(digest("2"))
    registry.add(digest("3"), [signature_tag("b")])

    await run_cleaner(monkeypatch, "--clean-signatures", "true")

    assert registry.deleted == set()


@pytest.mark.asyncio
async def test_version_with_another_tag_is_not_treated_as_a_signature(
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry.add(digest("1"), [signature_tag("f"), "keep-me"])
    registry.add(digest("2"), ["sha256-not-a-digest"])

    await run_cleaner(monkeypatch, "--clean-signatures", "true")

    assert registry.deleted == set()


@pytest.mark.asyncio
async def test_orphaned_signature_is_kept_by_default(
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry.add(digest("a"))
    registry.add(digest("1"), [signature_tag("a")], [digest("2")])
    registry.add(digest("2"))

    await run_cleaner(monkeypatch)

    assert registry.deleted == {digest("a")}
