"""
A real registry, real images from buildx and real signatures from cosign, all
run with Docker.  GitHub's packages API is the only part which is faked, since
there's nothing to run locally for it
"""

import json
import os
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from pytest_httpx import HTTPXMock

from regtools.images import ACCEPT_HEADER
from regtools.images import RegistryClient

REGISTRY_IMAGE = "registry:2@sha256:a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373"
COSIGN_DIGEST = "sha256:191099139868a6cd02abae63f2919e0915dcaa7bcc22bda6fbd11fd0dd5599e7"
COSIGN_IMAGE = f"ghcr.io/sigstore/cosign/cosign:v3.1.5@{COSIGN_DIGEST}"
# Keep everything off the public transparency log
OFFLINE_SIGNING = ["--use-signing-config=false", "--tlog-upload=false", "--yes"]
OWNER = "owner"
# Long enough to pull the images on a slow connection, short enough to notice a hang
TIMEOUT_SECONDS = 300


def run(*command: str | Path) -> str:
    result = subprocess.run(
        [str(x) for x in command],
        capture_output=True,
        text=True,
        check=False,
        timeout=TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        msg = f"{' '.join(str(x) for x in command)} failed:\n{result.stdout}\n{result.stderr}"
        raise RuntimeError(msg)
    return result.stdout.strip()


class Docker:
    """The registry, image builder and signing keys shared by the tests"""

    def __init__(self, address: str, builder: str, work: Path) -> None:
        self.address = address
        self.builder = builder
        self.work = work

    def cosign(self, *args: str) -> str:
        return run(
            "docker",
            "run",
            "--rm",
            "--network=host",
            f"--user={os.getuid()}:{os.getgid()}",
            "--env=HOME=/tmp",
            "--env=COSIGN_PASSWORD=",
            f"--volume={self.work}:/work",
            "--workdir=/work",
            COSIGN_IMAGE,
            *args,
        )


@pytest.fixture(scope="session")
def docker(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Docker]:
    work = tmp_path_factory.mktemp("cosign")
    builder = f"cleaner-test-{uuid.uuid4().hex[:8]}"
    container = run(
        "docker",
        "run",
        "--detach",
        "--rm",
        "--publish=127.0.0.1::5000",
        "--env=REGISTRY_STORAGE_DELETE_ENABLED=true",
        REGISTRY_IMAGE,
    )
    try:
        address = run("docker", "port", container, "5000/tcp").splitlines()[0]
        for _ in range(50):
            try:
                httpx.get(f"http://{address}/v2/").raise_for_status()
                break
            except httpx.TransportError:
                time.sleep(0.1)
        else:
            msg = f"The registry at {address} never started"
            raise RuntimeError(msg)
        run(
            "docker",
            "buildx",
            "create",
            "--name",
            builder,
            "--driver=docker-container",
            "--driver-opt=network=host",
        )
        try:
            environment = Docker(address, builder, work)
            environment.cosign("generate-key-pair")
            (work / "predicate.json").write_text('{"test": true}')
            yield environment
        finally:
            run("docker", "buildx", "rm", builder)
    finally:
        run("docker", "rm", "--force", "--volumes", container)


class LocalPackage:
    """One package in the registry, plus the version history GitHub would keep for it"""

    def __init__(self, docker: Docker, context: Path) -> None:
        self.docker = docker
        self.context = context
        self.name = f"pkg-{uuid.uuid4().hex[:8]}"
        self.repository = f"{OWNER}/{self.name}"
        # Every digest ever pushed, its position is the GitHub version ID
        self.seen: list[str] = []
        self.deleted: list[str] = []
        self.branches: list[str] = []
        # Pull request number to its state
        self.pull_requests: dict[int, str] = {}

    def _request(self, method: str, path: str) -> httpx.Response:
        url = f"http://{self.docker.address}/v2/{self.repository}/{path}"
        return httpx.request(method, url, headers={"Accept": ACCEPT_HEADER})

    def _reference(self, digest: str) -> str:
        return f"{self.docker.address}/{self.repository}@{digest}"

    def tags(self) -> dict[str, str]:
        """The digest each tag currently points at"""
        response = self._request("GET", "tags/list")
        response.raise_for_status()
        digests = {}
        for tag in response.json()["tags"] or []:
            manifest = self._request("HEAD", f"manifests/{tag}")
            # A deleted manifest can leave its tag name listed
            if manifest.status_code != httpx.codes.NOT_FOUND:
                digests[tag] = manifest.raise_for_status().headers["Docker-Content-Digest"]
        return digests

    def closure(self, digest: str) -> set[str]:
        """The digest and everything it lists, all of which must still be there"""
        response = self._request("GET", f"manifests/{digest}")
        response.raise_for_status()
        found = {digest}
        for child in response.json().get("manifests", []):
            found |= self.closure(child["digest"])
        return found

    def exists(self, digest: str) -> bool:
        return self._request("HEAD", f"manifests/{digest}").status_code == httpx.codes.OK

    def _record(self) -> None:
        for digest in self.tags().values():
            self.seen.extend(sorted(self.closure(digest) - set(self.seen)))

    def push(self, tag: str, content: str) -> str:
        """Builds a multi-arch image with SBOM and provenance, returning the index digest"""
        (self.context / "Dockerfile").write_text("FROM scratch\nCOPY content.txt /\n")
        (self.context / "content.txt").write_text(content)
        metadata = self.context / "metadata.json"
        image = f"{self.docker.address}/{self.repository}:{tag}"
        run(
            "docker",
            "buildx",
            "build",
            f"--builder={self.docker.builder}",
            "--platform=linux/amd64,linux/arm64",
            "--sbom=true",
            "--provenance=mode=max",
            f"--output=type=image,name={image},push=true,registry.insecure=true",
            f"--metadata-file={metadata}",
            self.context,
        )
        self._record()
        return json.loads(metadata.read_text())["containerimage.digest"]

    def sign(self, digest: str) -> None:
        self.docker.cosign("sign", "--key=cosign.key", *OFFLINE_SIGNING, self._reference(digest))
        self._record()

    def attest(self, digest: str) -> None:
        self.docker.cosign(
            "attest",
            "--key=cosign.key",
            "--type=custom",
            "--predicate=predicate.json",
            *OFFLINE_SIGNING,
            self._reference(digest),
        )
        self._record()

    def break_image(self, digest: str) -> None:
        """Removes one of the manifests the image lists, so it no longer pulls"""
        child = min(self.closure(digest) - {digest})
        self._request("DELETE", f"manifests/{child}").raise_for_status()

    def verify(self, digest: str) -> None:
        self.docker.cosign(
            "verify",
            "--key=cosign.pub",
            "--insecure-ignore-tlog=true",
            self._reference(digest),
        )

    def verify_attestation(self, digest: str) -> None:
        self.docker.cosign(
            "verify-attestation",
            "--key=cosign.pub",
            "--type=custom",
            "--insecure-ignore-tlog=true",
            self._reference(digest),
        )

    def github(self, request: httpx.Request) -> httpx.Response:
        """Stands in for api.github.com"""
        assert request.url.host == "api.github.com", request.url
        path = request.url.path
        if path == "/rate_limit":
            return httpx.Response(200, json={"rate": {"limit": 5000, "remaining": 5000, "reset": 0}})
        if path.endswith("/branches"):
            return httpx.Response(200, json=[{"name": name} for name in self.branches])
        if "/pulls/" in path:
            return httpx.Response(200, json={"state": self.pull_requests[int(path.rsplit("/", 1)[1])]})
        if request.method == "DELETE":
            digest = self.seen[int(path.rsplit("/", 1)[1])]
            self._request("DELETE", f"manifests/{digest}").raise_for_status()
            self.deleted.append(digest)
            return httpx.Response(204)
        assert path.endswith(f"/{self.name}/versions"), path
        tags = self.tags()
        url = f"https://api.github.com/orgs/{OWNER}/packages/container/{self.name}/versions"
        return httpx.Response(
            200,
            json=[
                {
                    "id": number,
                    "name": digest,
                    "url": f"{url}/{number}",
                    "metadata": {
                        "container": {"tags": [tag for tag, tagged in tags.items() if tagged == digest]},
                    },
                }
                for number, digest in enumerate(self.seen)
                if digest not in self.deleted
            ],
        )


@pytest.fixture
def package(
    docker: Docker,
    tmp_path: Path,
    httpx_mock: HTTPXMock,
    monkeypatch: pytest.MonkeyPatch,
) -> LocalPackage:
    local = LocalPackage(docker, tmp_path)
    httpx_mock.add_callback(local.github, is_reusable=True)

    # The cleaners talk to https://ghcr.io, so point their registry client here instead
    original = RegistryClient.__init__

    def use_local_registry(client: RegistryClient, host: str = "ghcr.io", token: str | None = None) -> None:
        original(client, host, token)
        client._client.base_url = f"http://{docker.address}"

    monkeypatch.setattr(RegistryClient, "__init__", use_local_registry)
    return local
