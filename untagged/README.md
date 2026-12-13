# Untagged Image Cleaner Action

| Input            | Type    | Description                                                                                    |
| ---------------- | ------- | ---------------------------------------------------------------------------------------------- |
| token            | string  | A Personal Access Token with OAuth scope for packages:delete (if delete is set)                |
| owner            | string  | The owner of the package                                                                       |
| is_org           | boolean | If the owner is a organization, this must be set True                                          |
| package_name     | string  | The name of the package to run against                                                         |
| do_delete        | boolean | If set True, the action will actually delete the package                                       |
| log_level        | string  | The logging level, based on Python log levels (defaults to "info")                             |
| clean_signatures | boolean | If set True, also delete cosign signatures of images which no longer exist (defaults to False) |

## Signatures

With `clean_signatures` set, signatures and attestations are deleted once the image they sign is gone. Only the layout `cosign` 3 uses on registries without the referrers API is handled: a `sha256-<signed digest>` tag on an index of manifests which name that digest as their subject. Anything else, including the older `.sig`, `.att` and `.sbom` tags, is left alone.

Don't enable this for a package which holds signatures for images stored elsewhere, such as one used as `COSIGN_REPOSITORY`. If every tagged version in a package is a signature, nothing is treated as orphaned, but that can't catch a package which also holds other tagged images.
