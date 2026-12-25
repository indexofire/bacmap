"""Sandbox-side policy helpers for ``env.build`` (research operator wiring lives outside agent).

These helpers are fail-closed validators for the Dockerfile inputs, tag namespace
and mirror allowlist.  ``env.build`` callers should validate params/mirrors before
rendering/building and bind the output image digest for downstream script nodes.
"""

from __future__ import annotations

import re
from urllib.parse import urlparse

ENV_BUILD_TAG_PREFIX = "bacmap-env:"
_ENV_BUILD_TAG_RE = re.compile(r"^bacmap-env:[a-z0-9][a-z0-9._-]{0,63}$")
_IMAGE_BASE_RE = re.compile(
    r"^(?:(?:[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?)(?::[0-9]{1,5})?/)?"
    r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*"
    r"(?::[A-Za-z0-9][A-Za-z0-9._-]{0,127})?"
    r"(?:@sha256:[0-9a-f]{64})?$"
)
_APT_PACKAGE_RE = re.compile(
    r"^[a-z0-9][a-z0-9+._-]*(?:(?:=|:)[A-Za-z0-9.+~_-]+)?$"
)
_PIP_REQ_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[A-Za-z0-9._,-]+\])?"
    r"(?:(?:==|!=|>=|<=|~=|>|<)[A-Za-z0-9._*+-]+)?$"
)


_SHELL_META_CHARS = frozenset("\"'`$;|&\\<>")


def _has_unsafe_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in value)


def validate_env_build_tag(tag: str, *, allowlisted_images: frozenset[str] | None = None) -> str:
    """Restrict ``env.build`` tags to the safe ``bacmap-env:`` namespace."""
    if not isinstance(tag, str) or _has_unsafe_chars(tag) or not _ENV_BUILD_TAG_RE.fullmatch(tag):
        raise ValueError(
            "env.build tag must match 'bacmap-env:<digest>' "
            f"(lowercase [a-z0-9._-], <=72 chars), got {tag!r}"
        )
    if allowlisted_images:
        normalized = {img.removeprefix("docker://") for img in allowlisted_images}
        if tag in normalized:
            raise ValueError(f"env.build tag collides with allowlisted image: {tag!r}")
    return tag


def validate_env_build_inputs(params: dict[str, object]) -> None:
    """Reject newline/option/shell injection in base/apt/pip/tag fields."""
    base_raw = str(params.get("base") or "python:3.12-slim")
    base = base_raw.removeprefix("docker://")
    if _has_unsafe_chars(base) or base.startswith("-") or not _IMAGE_BASE_RE.fullmatch(base):
        raise ValueError(f"invalid env.build base image: {base_raw!r}")

    apt_items = params.get("apt") or []
    if not isinstance(apt_items, list):
        raise ValueError("env.build apt must be a list of package names")
    for item in apt_items:
        token = str(item)
        if _has_unsafe_chars(token) or not _APT_PACKAGE_RE.fullmatch(token):
            raise ValueError(f"invalid env.build apt package: {item!r}")

    pip_items = params.get("pip") or []
    if not isinstance(pip_items, list):
        raise ValueError("env.build pip must be a list of requirements")
    for item in pip_items:
        token = str(item)
        if _has_unsafe_chars(token) or not _PIP_REQ_RE.fullmatch(token):
            raise ValueError(f"invalid env.build pip requirement: {item!r}")

    tag = str(params.get("tag") or "")
    if tag:
        validate_env_build_tag(tag)


def _mirror_url(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or _has_unsafe_chars(value)
        or any(ch in _SHELL_META_CHARS for ch in value)
    ):
        raise ValueError(f"invalid env.build mirror URL: {value!r}")
    parsed = urlparse(value)
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"invalid env.build mirror port: {value!r}") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"env.build mirror must be http(s) URL: {value!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"env.build mirror must not embed credentials: {value!r}")
    return value


def validate_env_build_mirrors(
    mirrors: tuple[str, ...] | list[str],
    *,
    needs_pip: bool = False,
    needs_apt: bool = False,
    needs_base: bool = False,
    proxy: str = "",
) -> None:
    """Fail closed when a network operation has no matching configured mirror.

    * pip requires a pypi-like mirror (never silently falls back to public PyPI);
    * apt requires a debian/apt/ubuntu mirror (Dockerfile must rewrite sources);
    * base image pull requires a registry/docker mirror (or an explicit proxy,
      which is treated as the network gateway).
    """
    clean = [_mirror_url(m) for m in mirrors]
    lower = [m.lower() for m in clean]
    if needs_pip and not any(
        ("pypi" in m) or m.startswith(("pypi:", "pip:")) for m in lower
    ):
        raise ValueError(
            "env.build pip requires a configured pypi mirror in "
            "[research.env].mirrors"
        )
    if needs_apt and not any(
        ("apt" in m) or ("debian" in m) or ("ubuntu" in m) or ("deb " in m)
        for m in lower
    ):
        raise ValueError(
            "env.build apt requires a configured apt/debian mirror in "
            "[research.env].mirrors"
        )
    if proxy:
        _mirror_url(proxy)
    if (
        needs_base
        and not proxy
        and not any(
            ("registry" in m) or ("docker" in m) or ("mirror" in m) or ("oci" in m)
            for m in lower
        )
    ):
        raise ValueError(
            "env.build base image pull requires a configured registry mirror "
            "or proxy in [research.env]"
        )


def normalize_built_image_reference(tag: str, image_id: str) -> str:
    """Return an immutable reference for downstream sandbox use.

    The operator should prefer the content digest (``<tag>@sha256:...`` or
    ``sha256:...``) rather than the mutable tag alone.
    """
    validated_tag = validate_env_build_tag(tag)
    raw = str(image_id or "").strip()
    if not raw or _has_unsafe_chars(raw):
        raise ValueError("env.build result missing immutable image digest/id")
    if raw.startswith("sha256:") and re.fullmatch(r"sha256:[0-9a-f]{64}", raw):
        return f"{validated_tag}@{raw}"
    if re.fullmatch(r"[0-9a-f]{64}", raw):
        return f"{validated_tag}@sha256:{raw}"
    raise ValueError(f"env.build image id must be a sha256 digest, got {raw!r}")
