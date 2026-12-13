#!/usr/bin/env python3

import logging
import re
from argparse import Namespace
from collections.abc import Iterable
from dataclasses import dataclass
from dataclasses import field
from http import HTTPStatus

import github_action_utils as gha_utils
import httpx

from github import ContainerPackage
from github import GithubRateLimitApi
from github import create_registry_api
from regtools.images import AnyManifest
from regtools.images import RegistryClient
from regtools.images import check_tags_still_valid
from regtools.images import format_platform
from regtools.images import is_multi_arch_media_type
from utils import coerce_to_bool
from utils import common_args
from utils.config import BaseConfig
from utils.errors import RateLimitError
from utils.log import setup_logging

logger = logging.getLogger("image-cleaner")

# The tag cosign 3 stores signatures and attestations under, when the registry has no referrers API
SIGNATURE_TAG = re.compile(r"sha256-([0-9a-f]{64})")
# Where cosign 2 kept them, which is never cleaned up
OLD_SIGNATURE_TAG = re.compile(r"sha256-[0-9a-f]{64}\.(sig|att|sbom)")


@dataclass(slots=True)
class UntaggedConfig(BaseConfig):
    clean_signatures: bool = False

    _raw_clean_signatures: str = field(default="false", repr=False)

    def __post_init__(self) -> None:
        # Not super(), which doesn't work in a slots dataclass
        BaseConfig.__post_init__(self)
        self.clean_signatures = coerce_to_bool(self._raw_clean_signatures)

    @classmethod
    def from_args(cls, args: Namespace) -> "UntaggedConfig":
        return cls(
            token=args.token,
            owner_or_org=args.owner,
            package_name=args.name,
            _raw_delete=args.delete,
            _raw_is_org=args.is_org,
            _raw_log_level=args.loglevel,
            _raw_clean_signatures=args.clean_signatures,
        )


@dataclass(frozen=True, slots=True)
class Signature:
    package: ContainerPackage
    signed: set[str]


def _signed_digests(package: ContainerPackage) -> set[str]:
    """
    Returns the digests a version's tags say it holds signatures for, or nothing
    if any of its tags is something other than a signature tag
    """
    matches = [SIGNATURE_TAG.fullmatch(tag) for tag in package.tags]
    if not all(matches):
        return set()
    return {f"sha256:{match[1]}" for match in matches if match}


def _report_fetch_failure(reference: str, error: httpx.HTTPError) -> None:
    # Without the manifest, things look unused which may not be, so nothing is safe to delete
    msg = f"Could not fetch the manifest for '{reference}', nothing will be deleted. Reason: {error}"
    logger.error(msg)
    gha_utils.error(message=msg, title="Manifest fetch failed")


async def _fetch_manifest(client: RegistryClient, repository: str, reference: str) -> AnyManifest:
    """
    Fetches a manifest which the decision of what to delete depends on
    """
    try:
        return await client.get_manifest(repository, reference)
    except httpx.HTTPError as e:
        _report_fetch_failure(reference, e)
        raise


async def _protect_referenced(
    client: RegistryClient,
    repository: str,
    tags: Iterable[str],
    untagged_versions: dict[str, ContainerPackage],
) -> None:
    """
    Removes any digest referenced by one of the tagged indexes from the deletion candidates
    """
    # TODO: This is a candidate for concurrency using async and probably gather
    for tag in tags:
        qualified_name = f"ghcr.io/{repository}:{tag}"
        logger.debug(f"Checking tag for referenced digests: {qualified_name}")

        manifest = await _fetch_manifest(client, repository, tag)

        # If it's a multi-arch index, check its digests
        if is_multi_arch_media_type(manifest):
            for descriptor in manifest.get("manifests", []):
                digest = descriptor.get("digest")
                if digest and digest in untagged_versions:
                    platform = format_platform(descriptor.get("platform", {}))
                    logger.info(
                        f"Keeping digest {digest} for platform {platform} because "
                        f"it is part of tagged image {qualified_name}.",
                    )
                    # This digest is in use, remove it from deletion candidates
                    del untagged_versions[digest]
        else:
            logger.debug(f"{qualified_name} is not multi-arch, nothing to do.")


async def _is_signature(
    client: RegistryClient,
    repository: str,
    package: ContainerPackage,
    signed: set[str],
    broken: set[str],
) -> bool:
    """
    A tag alone doesn't make a signature. It has to be an index in which every
    manifest names one of the tagged digests as its subject.

    An index listing manifests which are gone is added to broken, and judged on the rest
    """
    if not signed:
        return False
    index = await _fetch_manifest(client, repository, package.tags[0])
    if not is_multi_arch_media_type(index):
        return False
    subjects: list[str | None] = []
    for descriptor in index.get("manifests", []):
        digest = descriptor["digest"]
        if not await _exists(client, repository, digest):
            logger.warning(f"Signature tag {package.tags[0]} lists {digest}, which doesn't exist")
            broken.add(package.name)
            continue
        manifest = await _fetch_manifest(client, repository, digest)
        subjects.append(manifest.get("subject", {}).get("digest"))
    return bool(subjects) and all(subject in signed for subject in subjects)


async def _exists(client: RegistryClient, repository: str, digest: str) -> bool:
    """
    True unless the registry definitely doesn't have the digest
    """
    try:
        await client.get_manifest(repository, digest)
    except httpx.HTTPError as e:
        if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == HTTPStatus.NOT_FOUND:
            return False
        _report_fetch_failure(digest, e)
        raise
    return True


async def _find_signatures(
    client: RegistryClient,
    repository: str,
    packages: Iterable[ContainerPackage],
    broken: set[str],
) -> dict[str, Signature]:
    """
    Returns the versions which are signatures, along with what they sign
    """
    signatures: dict[str, Signature] = {}
    for package in packages:
        signed = _signed_digests(package)
        if await _is_signature(client, repository, package, signed, broken):
            signatures[package.name] = Signature(package, signed)
    return signatures


async def _keep_needed_signatures(
    client: RegistryClient,
    repository: str,
    signatures: dict[str, Signature],
    listed: set[str],
    untagged_versions: dict[str, ContainerPackage],
) -> list[str]:
    """
    Removes the signatures which are still needed, and what they reference, from
    the deletion candidates.  Returns their tags
    """
    # The listing may have missed something, so ask the registry before treating it as gone
    unlisted = set().union(*(signature.signed for signature in signatures.values())) - listed
    still_exist = {digest for digest in sorted(unlisted) if await _exists(client, repository, digest)}

    kept_tags: list[str] = []
    unprotected = dict(signatures)
    # A kept signature can itself be signed, so repeat until nothing more is needed
    while True:
        surviving = (listed - untagged_versions.keys()) | still_exist
        needed = [
            name
            for name, signature in unprotected.items()
            # Either a kept index already references it, or what it signs will exist
            if name not in untagged_versions or surviving & signature.signed
        ]
        if not needed:
            return kept_tags
        for name in needed:
            tags = unprotected.pop(name).package.tags
            untagged_versions.pop(name, None)
            kept_tags.extend(tags)
            await _protect_referenced(client, repository, tags, untagged_versions)


async def _main() -> None:
    parser = common_args(
        "Using the GitHub API locate and optionally delete container images which are untagged",
    )

    parser.add_argument(
        "--clean-signatures",
        default="false",
        help="If True, also delete cosign signatures of images which will no longer exist",
    )

    config = UntaggedConfig.from_args(parser.parse_args())

    setup_logging(config.log_level)

    logger.info("Starting processing")

    #
    # Step 0 - Check how the rate limits are looking
    #
    async with GithubRateLimitApi(config.token) as api:
        current_limits = await api.limits()
        if current_limits.limited:
            logger.error(
                f"Currently rate limited, reset at {current_limits.reset_time}",
            )
            return
        else:
            logger.info(f"Rate limits are good: {current_limits}")

    #
    # Step 1 - gather the active package information
    #
    async with create_registry_api(config.token, config.owner_or_org, is_org=config.is_org) as api:
        logger.info("Getting active packages")
        # Get the active (not deleted) packages
        active_versions = await api.active_versions(config.package_name)
        logger.info(f"{len(active_versions)} active packages")

    # Map the tag (e.g. latest) to its package and simplify the untagged data
    # mapping name (which is a digest) to the version
    # These just make it easier to do some lookups later
    tag_to_pkgs: dict[str, ContainerPackage] = {}
    untagged_versions: dict[str, ContainerPackage] = {}
    for pkg in active_versions:
        if pkg.untagged:
            untagged_versions[pkg.name] = pkg
        for tag in pkg.tags:
            tag_to_pkgs[tag] = pkg

    logger.info(f"Found {len(untagged_versions)} packages which look untagged")

    #
    # Step 2 - Find actually untagged packages
    #
    # We're keeping every tag, apart from signatures of images which are going away
    tags_to_keep = list(tag_to_pkgs.keys())
    signatures: dict[str, Signature] = {}
    # Signature tags which were already incomplete before this run
    broken: set[str] = set()
    repository = f"{config.owner_or_org}/{config.package_name}"
    async with RegistryClient(host="ghcr.io", token=config.token) as client:
        if config.clean_signatures:
            tagged = {pkg.name: pkg for pkg in tag_to_pkgs.values()}
            signatures = await _find_signatures(client, repository, tagged.values(), broken)
            others = [
                pkg
                for name, pkg in tagged.items()
                if name not in signatures
                and name not in broken
                and not all(OLD_SIGNATURE_TAG.fullmatch(tag) for tag in pkg.tags)
            ]
            if signatures and not others:
                # The signed images are somewhere else, such as with cosign's COSIGN_REPOSITORY
                logger.warning("Every tagged version is a signature, so no signatures will be cleaned")
                signatures = {}
            tags_to_keep = [tag for tag, pkg in tag_to_pkgs.items() if pkg.name not in signatures]
            # Candidates for deletion until shown to be needed
            untagged_versions.update({name: signature.package for name, signature in signatures.items()})

        logger.info(f"Found {len(tags_to_keep)} tagged images for {config.package_name} which will be kept")
        logger.info("Checking tagged multi-arch images to prevent digest deletion...")
        await _protect_referenced(client, repository, tags_to_keep, untagged_versions)

        if signatures:
            listed = {pkg.name for pkg in active_versions}
            tags_to_keep += await _keep_needed_signatures(
                client,
                repository,
                signatures,
                listed,
                untagged_versions,
            )

    if not untagged_versions:
        logger.info("Nothing to do")
        return

    logger.info(
        f"After multi-arch, there are {len(untagged_versions)} untagged packages",
    )

    #
    # Step 3 - Delete the actually untagged packages
    #
    # Delete the untagged and not pointed at packages
    logger.info(f"Deleting unused packages of {config.package_name}")
    async with create_registry_api(config.token, config.owner_or_org, is_org=config.is_org) as api:
        # Signatures go first, so an interrupted run can't leave one pointing at deleted manifests
        ordered = sorted(untagged_versions.items(), key=lambda item: item[0] not in signatures)
        for to_delete_name, to_delete_version in ordered:
            if config.delete:
                logger.info(
                    f"Deleting id {to_delete_version.id} named {to_delete_version.name}",
                )
                await api.delete_package(
                    to_delete_version,
                )
            else:
                logger.info(
                    f"Would delete {to_delete_name} (id {to_delete_version.id})",
                )

    #
    # Step 4 - Be really sure the remaining tags look a-ok
    #
    if config.delete:
        logger.info("Beginning confirmation step")
        # Checking what was already broken would fail every run
        tags_to_keep = [tag for tag in tags_to_keep if tag_to_pkgs[tag].name not in broken]
        await check_tags_still_valid(
            config.owner_or_org,
            config.package_name,
            tags_to_keep,
            token=config.token,
        )
    else:
        logger.info("Dry run, not checking images")


if __name__ == "__main__":
    import asyncio

    try:
        asyncio.run(_main())
    except RateLimitError:
        logger.error("Rate limit hit during execution")
        gha_utils.error("Rate limit hit during execution")
    finally:
        logging.shutdown()
