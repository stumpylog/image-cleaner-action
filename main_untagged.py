#!/usr/bin/env python3

import logging
import re
from argparse import Namespace
from collections.abc import Iterable
from dataclasses import dataclass
from dataclasses import field

import github_action_utils as gha_utils
import httpx

from github import ContainerPackage
from github import GithubRateLimitApi
from github import create_registry_api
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

# Tags cosign stores signatures and attestations under, when the registry has no referrers API
SIGNATURE_TAG = re.compile(r"sha256-([0-9a-f]{64})(\.sig|\.att|\.sbom)?")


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


def _signed_digests(package: ContainerPackage) -> list[str]:
    """
    Returns the digests a version holds signatures for, or nothing if any of its
    tags is something other than a signature tag
    """
    matches = [SIGNATURE_TAG.fullmatch(tag) for tag in package.tags]
    if not all(matches):
        return []
    return [f"sha256:{match[1]}" for match in matches if match]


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

        try:
            manifest = await client.get_manifest(repository, tag)
        except httpx.HTTPError as e:
            # Without the manifest, the images it references look unused, so nothing is safe to delete
            msg = f"Could not fetch the manifest for tag '{tag}', nothing will be deleted. Reason: {e}"
            logger.error(msg)
            gha_utils.error(message=msg, title="Manifest fetch failed")
            raise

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
    tags_to_keep = list(set(tag_to_pkgs.keys()))
    signatures: dict[str, ContainerPackage] = {}
    if config.clean_signatures:
        signatures = {pkg.name: pkg for pkg in tag_to_pkgs.values() if _signed_digests(pkg)}
        tags_to_keep = [tag for tag in tags_to_keep if tag_to_pkgs[tag].name not in signatures]

    logger.info(f"Found {len(tags_to_keep)} tagged images for {config.package_name} which will be kept")
    logger.info("Checking tagged multi-arch images to prevent digest deletion...")
    repository = f"{config.owner_or_org}/{config.package_name}"
    async with RegistryClient(host="ghcr.io", token=config.token) as client:
        await _protect_referenced(client, repository, tags_to_keep, untagged_versions)

        # Only now is it known which images survive, and so which signatures are still needed
        surviving = {pkg.name for pkg in active_versions} - untagged_versions.keys() - signatures.keys()
        kept_signature_tags: list[str] = []
        for name, pkg in signatures.items():
            if surviving.intersection(_signed_digests(pkg)):
                kept_signature_tags.extend(pkg.tags)
            else:
                logger.info(f"Signature {name} ({', '.join(pkg.tags)}) is for an image which won't exist")
                untagged_versions[name] = pkg

        await _protect_referenced(client, repository, kept_signature_tags, untagged_versions)
        tags_to_keep.extend(kept_signature_tags)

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
        for to_delete_name, to_delete_version in untagged_versions.items():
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
