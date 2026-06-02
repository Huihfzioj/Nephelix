"""Shared types for Module B — declarative-IaC readers.

Every reader (Amplify Gen 2, Serverless Framework, AWS SAM, Firebase, …)
emits a list of `DeclaredResource` entries with the same shape so the
host-side `cloud_sdk_resolver.resolve()` can merge them with the
manifest-based hits from Module A and the call-site hits from the
existing scanner.

A `file_provider` is the single I/O seam: each reader takes a callable
that returns the text of a file given its repo-relative path (or `None`
when the file doesn't exist).  This keeps readers pure / testable and
lets the caller decide whether files come from a local clone, a sandbox
round-trip, or a unit-test fixture.
"""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import Any, Callable, Optional


# Reader I/O seam — returns file content or None when missing.
FileProvider = Callable[[str], Optional[str]]


@dataclass
class DeclaredResource:
    """One cloud resource declared in an IaC source file.

    Mirrors `iam_catalog.ScanHit` plus a `properties` bag for richer
    config that the iac_generator may render (e.g. DynamoDB partition
    key, S3 access mode, Cognito password policy).
    """
    kind:             str                                # e.g. "s3_bucket"
    provider:         str                                # "aws" | "azure" | "gcp" | <saas>
    resource_name:    str                                # logical name as declared
    iam_actions:      tuple[str, ...]      = ()
    env_var_ref:      str                  = ""          # when name comes from env
    file:             str                  = ""          # declaration file path
    line:             int                  = 0
    snippet:          str                  = ""          # one-line excerpt
    sdk_label:        str                  = ""          # "amplify.data" / "sam.lambda" / …
    properties:       dict[str, Any]       = field(default_factory=dict)
    used_by_services: tuple[str, ...]      = ()


def first_existing(file_provider: FileProvider, candidates: list[str]) -> tuple[str, str] | None:
    """Return `(path, content)` of the first candidate that resolves to
    non-empty content, or None when none of them exist.  Used by readers
    to probe a couple of common file locations (e.g. `template.yaml` vs
    `template.yml`)."""
    for c in candidates:
        content = file_provider(c)
        if content:
            return c, content
    return None
