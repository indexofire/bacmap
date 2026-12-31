"""本地文献库与 Claim 引用（v1.10.86，P5 第一片）。

- 文献只存**本地登记**的元数据（DOI/PMID/标题/作者/期刊/年份/摘要/URL），不抓取全文；
- Claim 只能引用已登记文献；引用关系写入 `research_claim_references`；
- Claim 进入 `approved_for_export` 后引用锁定，不能再增删；
- 引用变更写入 Claim 账本，报告/证据导出只列已登记引用。
"""

from __future__ import annotations

import re
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

from bacmap.research.models import ClaimReferenceLink, ClaimStatus, Reference
from bacmap.research.store import ResearchObjectStore, research_transaction

REFERENCE_ROLES = frozenset({"supporting", "contrasting", "method", "background"})

_DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$")
_DOI_PREFIX_RE = re.compile(
    r"^(?:doi:\s*|https?://(?:dx\.)?doi\.org/)", re.IGNORECASE
)
_BAD_PERCENT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")


def normalize_doi(value: str) -> str:
    """Normalize a DOI from bare/URL/``doi:`` form and validate it safely."""
    text = str(value or "").strip()
    while True:
        stripped = _DOI_PREFIX_RE.sub("", text, count=1).strip()
        if stripped == text:
            break
        text = stripped
    if _BAD_PERCENT_RE.search(text):
        raise ValueError("invalid DOI")
    try:
        text = urllib.parse.unquote(text, errors="strict")
    except UnicodeDecodeError as exc:
        raise ValueError("invalid DOI") from exc
    if not text or any(
        char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in text
    ):
        raise ValueError("invalid DOI")
    if not _DOI_RE.match(text):
        raise ValueError("invalid DOI")
    return text


def validate_reference_url(url: str) -> str:
    """Validate optional reference URL (http/https with hostname, no control chars)."""
    from bacmap.research.reference_format import sanitize_inline

    cleaned = sanitize_inline(url)
    if not cleaned:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in cleaned):
        raise ValueError("reference url must not contain whitespace or control characters")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"reference url must be an http(s) URL: {url!r}")
    return cleaned


def _prepare_reference_fields(
    *,
    title: str,
    doi: str = "",
    pmid: str = "",
    year: int | None = None,
    url: str = "",
) -> tuple[str, str, str, str]:
    clean_title = title.strip()
    if not clean_title:
        raise ValueError("reference title is required")
    if year is not None and (isinstance(year, bool) or not 0 <= year <= 3000):
        raise ValueError("reference year is out of range")
    clean_url = validate_reference_url(url) if url else ""
    from bacmap.research.reference_format import normalize_pmid

    raw_doi = doi.strip()
    clean_doi = normalize_doi(raw_doi) if raw_doi else ""
    clean_pmid = normalize_pmid(pmid) if pmid.strip() else ""
    return clean_title, clean_doi, clean_pmid, clean_url


def _insert_or_deduplicate_reference(
    store: ResearchObjectStore,
    *,
    title: str,
    doi: str,
    pmid: str,
    authors: str,
    journal: str,
    year: int | None,
    abstract: str,
    url: str,
    source: str,
    actor: str,
) -> dict[str, Any]:
    doi_match = store.find_reference(doi=doi) if doi else None
    pmid_match = store.find_reference(pmid=pmid) if pmid else None
    if (
        doi_match is not None
        and pmid_match is not None
        and doi_match.reference_id != pmid_match.reference_id
    ):
        raise ValueError("conflicting DOI/PMID reference identifiers")
    existing = doi_match or pmid_match
    if existing is not None:
        if (
            doi and existing.doi and doi.casefold() != existing.doi.casefold()
        ) or (pmid and existing.pmid and pmid != existing.pmid):
            raise ValueError("conflicting DOI/PMID against existing reference")
        if (doi and not existing.doi) or (pmid and not existing.pmid):
            existing = store.update_reference_identifiers(
                existing.reference_id,
                doi=doi,
                pmid=pmid,
                actor=actor,
            )
        return {**existing.model_dump(mode="json"), "deduplicated": True}
    reference = store.add_reference(
        f"ref-{uuid.uuid4().hex[:12]}",
        title=title,
        doi=doi,
        pmid=pmid,
        authors=authors,
        journal=journal,
        year=year,
        abstract=abstract,
        url=url,
        source=source,
        actor=actor,
    )
    return {**reference.model_dump(mode="json"), "deduplicated": False}


def add_reference_in_store(
    store: ResearchObjectStore,
    *,
    title: str,
    doi: str = "",
    pmid: str = "",
    authors: str = "",
    journal: str = "",
    year: int | None = None,
    abstract: str = "",
    url: str = "",
    source: str = "manual",
    actor: str = "cli",
) -> dict[str, Any]:
    """Validate and insert/deduplicate a reference inside an active store transaction."""
    clean_title, clean_doi, clean_pmid, clean_url = _prepare_reference_fields(
        title=title, doi=doi, pmid=pmid, year=year, url=url
    )
    return _insert_or_deduplicate_reference(
        store,
        title=clean_title,
        doi=clean_doi,
        pmid=clean_pmid,
        authors=authors,
        journal=journal,
        year=year,
        abstract=abstract,
        url=clean_url,
        source=source,
        actor=actor,
    )


class ReferenceService:
    def __init__(self, home: Path | str) -> None:
        self.home = Path(home)

    def add_reference(
        self,
        *,
        title: str,
        doi: str = "",
        pmid: str = "",
        authors: str = "",
        journal: str = "",
        year: int | None = None,
        abstract: str = "",
        url: str = "",
        source: str = "manual",
        actor: str = "cli",
    ) -> dict[str, Any]:
        clean_title, clean_doi, clean_pmid, clean_url = _prepare_reference_fields(
            title=title, doi=doi, pmid=pmid, year=year, url=url
        )
        with research_transaction(self.home) as conn:  # noqa: SIM117
            with ResearchObjectStore(self.home, conn=conn) as store:
                return _insert_or_deduplicate_reference(
                    store,
                    title=clean_title,
                    doi=clean_doi,
                    pmid=clean_pmid,
                    authors=authors,
                    journal=journal,
                    year=year,
                    abstract=abstract,
                    url=clean_url,
                    source=source,
                    actor=actor,
                )

    def list_references(
        self, query: str = "", limit: int = 100
    ) -> list[Reference]:
        with ResearchObjectStore(self.home) as store:
            return store.list_references(query, limit)

    def get_reference(self, reference_id: str) -> Reference:
        with ResearchObjectStore(self.home) as store:
            return store.get_reference(reference_id)

    def link_to_claim(
        self,
        claim_id: str,
        reference_id: str,
        *,
        role: str = "supporting",
        actor: str = "cli",
    ) -> ClaimReferenceLink:
        if role not in REFERENCE_ROLES:
            raise ValueError(f"unknown reference role: {role}")
        with research_transaction(self.home) as conn:  # noqa: SIM117
            with ResearchObjectStore(self.home, conn=conn) as store:
                claim = store.get_claim(claim_id)
                if claim.status in {
                    ClaimStatus.APPROVED_FOR_EXPORT,
                    ClaimStatus.REJECTED,
                }:
                    raise ValueError(
                        f"claim is {claim.status.value}; citations are locked"
                    )
                link = store.link_claim_reference(
                    claim_id, reference_id, role, actor
                )
                store._ledger(
                    "claim",
                    claim_id,
                    "claim.reference_linked",
                    actor,
                    {"reference_id": reference_id, "role": role},
                )
        return link

    def unlink_from_claim(
        self, claim_id: str, reference_id: str, *, actor: str = "cli"
    ) -> bool:
        with research_transaction(self.home) as conn:  # noqa: SIM117
            with ResearchObjectStore(self.home, conn=conn) as store:
                claim = store.get_claim(claim_id)
                if claim.status in {
                    ClaimStatus.APPROVED_FOR_EXPORT,
                    ClaimStatus.REJECTED,
                }:
                    raise ValueError(
                        f"claim is {claim.status.value}; citations are locked"
                    )
                removed = store.unlink_claim_reference(claim_id, reference_id)
                if removed:
                    store._ledger(
                        "claim",
                        claim_id,
                        "claim.reference_unlinked",
                        actor,
                        {"reference_id": reference_id},
                    )
        return removed

    def claim_references(self, claim_id: str) -> list[dict[str, Any]]:
        with ResearchObjectStore(self.home) as store:
            store.get_claim(claim_id)
            links = store.list_claim_references(claim_id)
            rows: list[dict[str, Any]] = []
            for link in links:
                try:
                    reference = store.get_reference(link.reference_id)
                except KeyError as exc:
                    raise KeyError(
                        f"linked reference {link.reference_id} is missing"
                    ) from exc
                rows.append(
                    {
                        **reference.model_dump(mode="json"),
                        "role": link.role,
                        "added_by": link.added_by,
                        "added_at": link.added_at,
                    }
                )
        return rows
