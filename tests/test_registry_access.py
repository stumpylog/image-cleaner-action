import base64
import sys

import httpx
import pytest
from pytest_httpx import HTTPXMock

import main_ephemeral
import main_untagged
from regtools.images import RegistryClient

INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"

TAGGED = f"sha256:{'a' * 64}"
CHILD = f"sha256:{'b' * 64}"
ORPHAN = f"sha256:{'c' * 64}"


class PrivatePackage:
    """
    A private package: a tagged multi-arch image, its untagged platform image and
    an untagged orphan, served for both the GitHub API and ghcr.io
    """

    def __init__(self) -> None:
        self.versions: dict[str, list[str]] = {TAGGED: ["latest"], CHILD: [], ORPHAN: []}
        self.deleted: set[str] = set()
        self.denied: list[str] = []
        self.manifest_error: int | None = None
        self.public = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "ghcr.io":
            return self._registry(request)
        path = request.url.path
        if path == "/rate_limit":
            return httpx.Response(200, json={"rate": {"limit": 5000, "remaining": 5000, "reset": 0}})
        if path.endswith("/branches"):
            return httpx.Response(200, json=[{"name": "main"}])
        if request.method == "DELETE":
            self.deleted.add(list(self.versions)[int(path.rsplit("/", 1)[1])])
            return httpx.Response(204)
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

    def _registry(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            expected = "Basic " + base64.b64encode(b"x-access-token:my-token").decode()
            if self.public and "Authorization" not in request.headers:
                return httpx.Response(200, json={"token": "registry-token"})
            if request.headers.get("Authorization") != expected:
                self.denied.append("token")
                return httpx.Response(403)
            return httpx.Response(200, json={"token": "registry-token"})
        if request.headers.get("Authorization") != "Bearer registry-token":
            challenge = 'Bearer realm="https://ghcr.io/token",service="ghcr.io"'
            return httpx.Response(401, headers={"Www-Authenticate": challenge})
        if self.manifest_error:
            return httpx.Response(self.manifest_error)
        reference = request.url.path.rsplit("/", 1)[1]
        if reference in ("latest", TAGGED):
            body = {"mediaType": INDEX, "manifests": [{"digest": CHILD, "mediaType": MANIFEST}]}
            return httpx.Response(200, json=body, headers={"Content-Type": INDEX})
        return httpx.Response(200, json={"mediaType": MANIFEST}, headers={"Content-Type": MANIFEST})


@pytest.fixture
def package(httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch) -> PrivatePackage:
    # The action doesn't set this, so the token input has to be enough
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    fake = PrivatePackage()
    httpx_mock.add_callback(fake, is_reusable=True)
    return fake


def set_args(monkeypatch: pytest.MonkeyPatch, *extra: str) -> None:
    argv = ["main.py", "--token", "my-token", "--owner", "owner", "--name", "pkg"]
    argv += ["--is-org", "true", "--delete", "true", *extra]
    monkeypatch.setattr(sys, "argv", argv)


@pytest.mark.asyncio
async def test_untagged_cleaner_reads_private_manifests_with_its_token(
    package: PrivatePackage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_args(monkeypatch)

    await main_untagged._main()

    assert package.deleted == {ORPHAN}
    # Includes the confirmation step after deletion
    assert package.denied == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [403, 404, 500])
async def test_untagged_cleaner_deletes_nothing_if_a_tagged_manifest_cannot_be_fetched(
    package: PrivatePackage,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    package.manifest_error = status
    set_args(monkeypatch)

    with pytest.raises(httpx.HTTPStatusError):
        await main_untagged._main()

    assert package.deleted == set()


@pytest.mark.asyncio
async def test_ephemeral_cleaner_confirms_private_tags_with_its_token(
    package: PrivatePackage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package.versions = {TAGGED: ["latest"], ORPHAN: ["feature-gone"]}
    set_args(monkeypatch, "--match-regex", "feature-", "--repo", "repo", "--scheme", "branch")

    await main_ephemeral._main()

    assert package.deleted == {ORPHAN}
    assert package.denied == []


@pytest.mark.asyncio
async def test_public_package_is_read_anonymously_if_the_registry_rejects_the_token(
    package: PrivatePackage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    package.public = True
    set_args(monkeypatch)
    monkeypatch.setattr(sys, "argv", [arg if arg != "my-token" else "other-token" for arg in sys.argv])

    await main_untagged._main()

    assert package.deleted == {ORPHAN}
    # The token was tried and turned down first
    assert package.denied


@pytest.mark.asyncio
@pytest.mark.parametrize("realm", ["https://elsewhere.example/token", "http://ghcr.io/token"])
async def test_token_is_only_sent_to_the_registry_over_https(httpx_mock: HTTPXMock, realm: str) -> None:
    token_requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            token_requests.append(request)
            return httpx.Response(200, json={"token": "registry-token"})
        if "Authorization" not in request.headers:
            challenge = f'Bearer realm="{realm}",service="ghcr.io"'
            return httpx.Response(401, headers={"Www-Authenticate": challenge})
        return httpx.Response(200, json={"mediaType": MANIFEST}, headers={"Content-Type": MANIFEST})

    httpx_mock.add_callback(respond, is_reusable=True)

    async with RegistryClient(token="my-token") as client:
        await client.get_manifest("owner/pkg", "latest")

    assert [request.headers.get("Authorization") for request in token_requests] == [None]
