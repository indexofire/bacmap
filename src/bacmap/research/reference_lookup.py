"""可选 DOI/PMID 在线元数据导入（v1.10.89）。

默认**关闭**；只有显式设置 ``BACMAP_LITERATURE_ONLINE=1`` 才允许出网。出网载荷只有
DOI/PMID 标识符（D0/D1），不发送任何本地菌株、样本、化验或患者数据。

数据源：
- DOI → Crossref ``api.crossref.org``
- PMID → NCBI E-utilities esummary，失败时回退 Europe PMC search

标识符严格校验后才拼入固定 URL，避免任意 URL/SSRF。开关、DataPolicy、HTTPS/
主机/端口/重定向校验都集中在最底层 ``_http_json`` 与 ``_fetch_gated``，直接调用
``lookup_*``/``_http_json`` 也必须 fail-closed。网络失败/超时抛
``LiteratureLookupError``，由接口层映射为 502；禁用时抛 ``LiteratureDisabledError``。
"""

from __future__ import annotations

import json
import os
import re
import tomllib
import urllib.parse
import urllib.request
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from bacmap import __version__
from bacmap.research.reference_format import normalize_pmid, sanitize_inline
from bacmap.research.references import ReferenceService, normalize_doi
from bacmap.tools.spec import DataClass

CROSSREF_URL = "https://api.crossref.org/works/{doi}"
PUBMED_URL = (
    "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
    "?db=pubmed&id={pmid}&retmode=json"
)
EUROPEPMC_URL = (
    "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
    "?query=EXT_ID:{pmid}%20AND%20SRC:MED&format=json"
)
USER_AGENT = f"bacmap/{__version__} (literature lookup; https://github.com/omacom/bacmap)"
TIMEOUT_S = 15.0
_ALLOWED_LOOKUP_HOSTS = frozenset(
    {"api.crossref.org", "eutils.ncbi.nlm.nih.gov", "www.ebi.ac.uk"}
)
_LITERATURE_DATA_CLASS = DataClass.D1
_LOOKUP_HOME: ContextVar[Path | str | None] = ContextVar(
    "bacmap_literature_lookup_home", default=None
)

JsonFetcher = Callable[[str, float], dict[str, Any]]


class LiteratureLookupError(RuntimeError):
    """上游文献服务不可用/返回不可解析数据。"""


class LiteratureDisabledError(PermissionError):
    """在线文献查询未显式开启或被数据策略禁止。"""


def literature_online_enabled() -> bool:
    return os.environ.get("BACMAP_LITERATURE_ONLINE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _coerce_data_class(value: Any, *, label: str) -> DataClass:
    if isinstance(value, DataClass):
        return value
    if isinstance(value, str):
        name = value.strip().upper()
        if name in DataClass.__members__:
            return DataClass[name]
    elif isinstance(value, int) and not isinstance(value, bool):
        try:
            return DataClass(value)
        except ValueError:
            pass
    raise LiteratureDisabledError(
        f"invalid literature data policy value for {label}: {value!r}"
    )


def _policy_ceiling(home: Path | str | None) -> DataClass:
    from bacmap.config import config_path

    cfg = config_path(home)
    data: dict[str, Any] = {}
    if cfg.is_file():
        try:
            with cfg.open("rb") as fh:
                loaded = tomllib.load(fh)
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise LiteratureDisabledError(
                f"online literature lookup denied: unreadable config.toml ({exc})"
            ) from exc
    llm = data.get("llm")
    policy = llm.get("data_policy") if isinstance(llm, dict) else None
    if not isinstance(policy, dict):
        policy = {}
    cloud_limit = _coerce_data_class(
        policy.get("cloud_max_data_class", DataClass.D1),
        label="cloud_max_data_class",
    )
    ai_limit = _coerce_data_class(
        policy.get("ai_max_data_class", DataClass.D4),
        label="ai_max_data_class",
    )
    return min(cloud_limit, ai_limit)


def check_literature_data_policy(home: Path | str | None = None) -> None:
    """Enforce the configured DataPolicy for D0/D1 online lookup egress."""
    ceiling = _policy_ceiling(home)
    if ceiling < _LITERATURE_DATA_CLASS:
        raise LiteratureDisabledError(
            "online literature lookup denied by data policy: payload "
            f"{_LITERATURE_DATA_CLASS.name} exceeds configured limit {ceiling.name}"
        )


def literature_online_available(
    policy: DataClass | str | int | Path | None = None,
    *,
    home: Path | str | None = None,
) -> bool:
    """Effective availability: opt-in switch AND DataPolicy allows D1 egress."""
    if not literature_online_enabled():
        return False
    if isinstance(policy, Path):
        home = home if home is not None else policy
        policy = None
    try:
        ceiling = (
            _coerce_data_class(policy, label="policy")
            if policy is not None
            else _policy_ceiling(home)
        )
    except LiteratureDisabledError:
        return False
    return ceiling >= _LITERATURE_DATA_CLASS


def _ensure_online_allowed(home: Path | str | None = None) -> None:
    if not literature_online_enabled():
        raise LiteratureDisabledError(
            "online literature lookup is disabled; set BACMAP_LITERATURE_ONLINE=1"
        )
    check_literature_data_policy(home)


def _validate_lookup_url(url: str, *, expected_host: str | None = None) -> str:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() != "https":
        raise LiteratureLookupError("refusing non-https literature URL")
    if parts.username is not None or parts.password is not None:
        raise LiteratureLookupError("refusing literature URL credentials")
    host = (parts.hostname or "").lower()
    if host not in _ALLOWED_LOOKUP_HOSTS:
        raise LiteratureLookupError(
            f"refusing non-allowlisted literature host: {host or 'unknown'}"
        )
    if expected_host is not None and host != expected_host.lower():
        raise LiteratureLookupError(
            f"refusing cross-host literature redirect to {host}"
        )
    try:
        port = parts.port
    except ValueError as exc:
        raise LiteratureLookupError("invalid literature URL port") from exc
    if port not in (None, 443):
        raise LiteratureLookupError("refusing non-default literature port")
    return host


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, expected_host: str) -> None:
        super().__init__()
        self.expected_host = expected_host

    def redirect_request(
        self,
        req: Any,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Any:
        _validate_lookup_url(newurl, expected_host=self.expected_host)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _http_json(
    url: str,
    timeout: float = TIMEOUT_S,
    *,
    home: Path | str | None = None,
) -> dict[str, Any]:
    active_home = home if home is not None else _LOOKUP_HOME.get()
    _ensure_online_allowed(active_home)
    initial_host = _validate_lookup_url(url)
    request = urllib.request.Request(  # noqa: S310 — URL 由固定模板 + 校验后的 DOI/PMID 组成
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    opener = urllib.request.build_opener(_SafeRedirectHandler(initial_host))
    try:
        with opener.open(request, timeout=timeout) as response:
            final_url = str(response.geturl())
            _validate_lookup_url(final_url, expected_host=initial_host)
            payload = response.read(4 * 1024 * 1024)
    except LiteratureLookupError:
        raise
    except Exception as exc:  # 统一转成可映射的上游错误
        raise LiteratureLookupError(f"literature lookup failed: {exc}") from exc
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LiteratureLookupError("literature service returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise LiteratureLookupError("literature service returned a non-object payload")
    return data


def _fetch_gated(
    fetch: JsonFetcher,
    url: str,
    timeout: float,
    home: Path | str | None,
) -> dict[str, Any]:
    _ensure_online_allowed(home)
    token = _LOOKUP_HOME.set(home)
    try:
        return fetch(url, timeout)
    finally:
        _LOOKUP_HOME.reset(token)


def _normalize_optional_doi(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return normalize_doi(text)
    except ValueError:
        return ""


def _strip_markup(value: Any) -> str:
    text = str(value if value is not None else "")
    return sanitize_inline(re.sub(r"<[^>]+>", "", text).replace("&amp;", "&"))


def _crossref_metadata(payload: dict[str, Any], doi: str) -> dict[str, Any]:
    message = payload.get("message")
    if not isinstance(message, dict):
        raise LiteratureLookupError("Crossref response is missing message")
    titles = message.get("title")
    title = _strip_markup(titles[0]) if isinstance(titles, list) and titles else ""
    if not title:
        raise LiteratureLookupError("Crossref response has no title")
    authors: list[str] = []
    for author in message.get("author") or []:
        if not isinstance(author, dict):
            continue
        family = sanitize_inline(author.get("family") or "")
        given = sanitize_inline(author.get("given") or "")
        name = " ".join(part for part in (family, given) if part) or sanitize_inline(
            author.get("name") or ""
        )
        if name:
            authors.append(name)
    containers = message.get("container-title")
    journal = (
        _strip_markup(containers[0])
        if isinstance(containers, list) and containers
        else ""
    )
    year: int | None = None
    issued = message.get("issued")
    if isinstance(issued, dict):
        parts = issued.get("date-parts")
        if isinstance(parts, list) and parts and isinstance(parts[0], list) and parts[0]:
            raw_year = parts[0][0]
            if not isinstance(raw_year, bool):
                try:
                    parsed_year = int(raw_year)
                    if 0 <= parsed_year <= 3000:
                        year = parsed_year
                except (TypeError, ValueError):
                    year = None
    from bacmap.research.references import validate_reference_url

    raw_url = str(message.get("URL") or "").strip()
    try:
        safe_url = validate_reference_url(raw_url) if raw_url else ""
    except ValueError:
        safe_url = ""
    return {
        "title": title,
        "authors": "; ".join(authors),
        "journal": journal,
        "year": year,
        "doi": _normalize_optional_doi(message.get("DOI")) or doi,
        "pmid": "",
        "abstract": _strip_markup(message.get("abstract")),
        "url": safe_url or f"https://doi.org/{doi}",
        "source": "crossref",
    }


def lookup_doi(
    doi: str,
    *,
    fetcher: JsonFetcher | None = None,
    home: Path | str | None = None,
) -> dict[str, Any]:
    normalized = normalize_doi(doi)
    fetch = fetcher or _http_json
    url = CROSSREF_URL.format(doi=urllib.parse.quote(normalized, safe=""))
    payload = _fetch_gated(fetch, url, TIMEOUT_S, home)
    return _crossref_metadata(payload, normalized)


def _pubmed_metadata(payload: dict[str, Any], pmid: str) -> dict[str, Any] | None:
    result = payload.get("result")
    if not isinstance(result, dict):
        return None
    entry = result.get(pmid) or result.get(str(pmid))
    if not isinstance(entry, dict) or entry.get("error"):
        return None
    title = _strip_markup(entry.get("title"))
    if not title:
        return None
    authors = [
        net_name
        for author in entry.get("authors") or []
        if isinstance(author, dict)
        and (net_name := sanitize_inline(author.get("name") or ""))
    ]
    year: int | None = None
    match = re.search(r"\d{4}", str(entry.get("pubdate") or entry.get("epubdate") or ""))
    if match:
        parsed_year = int(match.group(0))
        if 0 <= parsed_year <= 3000:
            year = parsed_year
    doi = ""
    for identifier in entry.get("articleids") or []:
        if isinstance(identifier, dict) and identifier.get("idtype") == "doi":
            doi = _normalize_optional_doi(identifier.get("value"))
            break
    return {
        "title": title,
        "authors": "; ".join(authors),
        "journal": sanitize_inline(
            entry.get("fulljournalname") or entry.get("source") or ""
        ),
        "year": year,
        "doi": doi,
        "pmid": pmid,
        "abstract": "",
        "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
        "source": "pubmed",
    }


def _europepmc_metadata(payload: dict[str, Any], pmid: str) -> dict[str, Any] | None:
    result_list = payload.get("resultList")
    if not isinstance(result_list, dict):
        return None
    records = result_list.get("result")
    if not isinstance(records, list) or not records:
        return None
    record = records[0]
    if not isinstance(record, dict):
        return None
    title = _strip_markup(record.get("title"))
    if not title:
        return None
    year: int | None = None
    match = re.search(r"\d{4}", str(record.get("pubYear") or ""))
    if match:
        parsed_year = int(match.group(0))
        if 0 <= parsed_year <= 3000:
            year = parsed_year
    return {
        "title": title,
        "authors": sanitize_inline(record.get("authorString") or ""),
        "journal": sanitize_inline(record.get("journalTitle") or ""),
        "year": year,
        "doi": _normalize_optional_doi(record.get("doi")),
        "pmid": pmid,
        "abstract": _strip_markup(record.get("abstractText")),
        "url": f"https://europepmc.org/article/MED/{pmid}",
        "source": "europepmc",
    }


def lookup_pmid(
    pmid: str,
    *,
    fetcher: JsonFetcher | None = None,
    home: Path | str | None = None,
) -> dict[str, Any]:
    normalized = normalize_pmid(pmid)
    fetch = fetcher or _http_json
    try:
        payload = _fetch_gated(
            fetch, PUBMED_URL.format(pmid=normalized), TIMEOUT_S, home
        )
        metadata = _pubmed_metadata(payload, normalized)
    except LiteratureLookupError:
        metadata = None
    if metadata is not None:
        return metadata
    fallback = _fetch_gated(
        fetch, EUROPEPMC_URL.format(pmid=normalized), TIMEOUT_S, home
    )
    metadata = _europepmc_metadata(fallback, normalized)
    if metadata is None:
        raise LiteratureLookupError(f"no metadata found for PMID {normalized}")
    return metadata


def lookup_reference(
    *,
    doi: str = "",
    pmid: str = "",
    fetcher: JsonFetcher | None = None,
    home: Path | str | None = None,
) -> dict[str, Any]:
    if doi.strip():
        return lookup_doi(doi, fetcher=fetcher, home=home)
    if pmid.strip():
        return lookup_pmid(pmid, fetcher=fetcher, home=home)
    raise ValueError("doi or pmid is required")


def import_reference_lookup(
    home: Path | str,
    *,
    doi: str = "",
    pmid: str = "",
    actor: str = "cli",
    fetcher: JsonFetcher | None = None,
) -> dict[str, Any]:
    _ensure_online_allowed(home)
    metadata = lookup_reference(doi=doi, pmid=pmid, fetcher=fetcher, home=home)
    result = ReferenceService(home).add_reference(**metadata, actor=actor)
    return {**result, "lookup": metadata}
