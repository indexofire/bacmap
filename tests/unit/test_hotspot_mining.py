"""研究热点挖掘概览：分布、基因富集、时间趋势与共现（v1.10.76）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from bacmap.research.hotspot_mining import summarize_hotspot
from bacmap.research.hotspots import HotspotService

MINING_STRAINS = [
    {
        "strain_id": "S1",
        "species": "Klebsiella pneumoniae",
        "organism": "Klebsiella pneumoniae",
        "mlst_st": "ST11",
        "amr_genes": [
            {"gene": "blaNDM-5", "database": "card"},
            {"gene": "blaKPC-2", "database": "card"},
        ],
        "analysis_date": "2026-01-05",
        "specimen_id": "SP-S1",
        "isolate_id": "ISO-S1",
    },
    {
        "strain_id": "S2",
        "species": "Klebsiella pneumoniae",
        "organism": "Klebsiella pneumoniae",
        "mlst_st": "ST11",
        "amr_genes": [
            {"gene": "blaNDM-5", "database": "card"},
            {"gene": "blaKPC-2", "database": "card"},
        ],
        "analysis_date": "2026-02-05",
        "specimen_id": "SP-S2",
        "isolate_id": "ISO-S2",
    },
    {
        "strain_id": "S3",
        "species": "Klebsiella pneumoniae",
        "organism": "Klebsiella pneumoniae",
        "mlst_st": "ST15",
        "amr_genes": [{"gene": "blaKPC-2", "database": "card"}],
        "analysis_date": "2026-03-05",
        "specimen_id": "SP-S3",
        "isolate_id": "ISO-S3",
    },
    {
        "strain_id": "S4",
        "species": "Escherichia coli",
        "organism": "Escherichia coli",
        "mlst_st": "ST131",
        "amr_genes": [{"gene": "mcr-1", "database": "card"}],
        "analysis_date": "2026-04-05",
        "specimen_id": "SP-S4",
        "isolate_id": "ISO-S4",
    },
]

MINING_METADATA = {
    "S1": {
        "province": "广东",
        "sample_source": "clinical",
        "collection_date": "2026-01-05",
    },
    "S2": {
        "province": "广东",
        "sample_source": "clinical",
        "collection_date": "2026-02-05",
    },
    "S3": {"province": "广西", "sample_source": "food"},
    "S4": {"province": "广东", "sample_source": "environment"},
}

MINING_LABS = [
    {
        "strain_id": "S1",
        "category": "antimicrobial",
        "test_name": "meropenem",
        "result": "R",
        "interpretation": "R",
    },
    {
        "strain_id": "S2",
        "category": "antimicrobial",
        "test_name": "meropenem",
        "result": "S",
        "interpretation": "S",
    },
    {
        "strain_id": "S3",
        "category": "antimicrobial",
        "test_name": "meropenem",
        "result": "S",
        "interpretation": "S",
    },
]


@pytest.fixture
def home(tmp_path: Path, seed_research_home) -> Path:
    seed_research_home(
        tmp_path,
        strains=MINING_STRAINS,
        metadata=MINING_METADATA,
        labs=MINING_LABS,
    )
    service = HotspotService(tmp_path)
    hotspot = service.create_hotspot("碳青霉烯", "NDM 组合", actor="t")
    service.create_queryer(
        hotspot.hotspot_id,
        "KPN + NDM-5",
        {
            "all": [
                {"field": "species", "op": "eq", "value": "Klebsiella pneumoniae"},
                {"field": "amr_gene", "op": "contains_any", "value": ["blaNDM-5"]},
            ]
        },
        actor="t",
    )
    return tmp_path


@pytest.fixture
def hotspot_id(home: Path) -> str:
    return HotspotService(home).list_hotspots()[0].hotspot_id


def _approx(value: float) -> float:
    return pytest.approx(value, rel=0, abs=1e-12)


def test_distribution_and_enrichment(home: Path, hotspot_id: str):
    result = summarize_hotspot(home, hotspot_id, background="all")
    assert result["n_matches"] == 2
    assert result["n_unique_strains"] == 2
    assert result["n_indexed_matches"] == 2
    assert result["n_background"] == 2
    assert result["species"][0] == {
        "name": "Klebsiella pneumoniae",
        "count": 2,
        "pct": 100.0,
    }
    assert result["mlst_st"][0] == {"name": "ST11", "count": 2, "pct": 100.0}
    assert result["province"][0] == {"name": "广东", "count": 2, "pct": 100.0}
    assert result["sample_source"][0] == {
        "name": "clinical",
        "count": 2,
        "pct": 100.0,
    }
    assert result["temporal"] == [
        {"name": "2026-01", "count": 1, "pct": 50.0},
        {"name": "2026-02", "count": 1, "pct": 50.0},
    ]

    enrichment = result["genes"]["enrichment"]
    assert [row["gene"] for row in enrichment] == ["blaNDM-5", "blaKPC-2"]
    genes = {row["gene"]: row for row in enrichment}
    ndm = genes["blaNDM-5"]
    assert ndm["in_matches"] == 2
    assert ndm["match_total"] == 2
    assert ndm["match_pct"] == 100.0
    assert ndm["in_background"] == 0
    assert ndm["background_total"] == 2
    assert ndm["background_pct"] == 0.0
    assert ndm["odds_ratio"] == _approx(25.0)
    assert ndm["ci_low"] == _approx(0.34123287392149604)
    assert ndm["ci_high"] == _approx(1831.5937524348442)
    assert ndm["p_value"] == _approx(1 / 3)
    assert ndm["q_value"] == _approx(2 / 3)
    assert ndm["lift"] is None

    kpc = genes["blaKPC-2"]
    assert kpc["in_matches"] == 2
    assert kpc["match_total"] == 2
    assert kpc["match_pct"] == 100.0
    assert kpc["in_background"] == 1
    assert kpc["background_total"] == 2
    assert kpc["background_pct"] == 50.0
    assert kpc["odds_ratio"] == _approx(5.0)
    assert kpc["ci_low"] == _approx(0.11331629622612252)
    assert kpc["ci_high"] == _approx(220.62140073933)
    assert kpc["p_value"] == _approx(1.0)
    assert kpc["q_value"] == _approx(1.0)
    assert kpc["lift"] == _approx(2.0)

    assert result["gene_pairs"] == [
        {"genes": ["blaKPC-2", "blaNDM-5"], "count": 2, "pct": 100.0}
    ]
    assert result["lab_tests"][0] == {
        "test_name": "meropenem",
        "resistant": 1,
        "susceptible": 1,
        "intermediate": 0,
        "total": 2,
    }
    assert result["warnings"] == []


def test_same_species_background(home: Path, hotspot_id: str):
    result = summarize_hotspot(home, hotspot_id, background="same_species")
    assert result["n_background"] == 1
    assert result["background"] == "same_species"
    enrichment = result["genes"]["enrichment"]
    assert [row["gene"] for row in enrichment] == ["blaNDM-5", "blaKPC-2"]
    genes = {row["gene"]: row for row in enrichment}
    ndm = genes["blaNDM-5"]
    assert ndm["in_matches"] == 2
    assert ndm["in_background"] == 0
    assert ndm["background_total"] == 1
    assert ndm["odds_ratio"] == _approx(15.0)
    assert ndm["p_value"] == _approx(1 / 3)
    assert ndm["q_value"] == _approx(2 / 3)
    kpc = genes["blaKPC-2"]
    assert kpc["in_matches"] == 2
    assert kpc["in_background"] == 1
    assert kpc["background_total"] == 1
    # 背景列没有 gene-absent 单元格：退化 2x2，OR/CI 不可估计。
    assert kpc["odds_ratio"] is None
    assert kpc["ci_low"] is None and kpc["ci_high"] is None
    assert kpc["p_value"] == _approx(1.0)
    assert kpc["q_value"] == _approx(1.0)
    assert result["warnings"] == []


def test_empty_background_warns(home: Path):
    service = HotspotService(home)
    hotspot = service.create_hotspot("全部 KPN", actor="t")
    service.create_queryer(
        hotspot.hotspot_id,
        "all KPN",
        {"all": [{"field": "species", "op": "eq", "value": "Klebsiella pneumoniae"}]},
        actor="t",
    )
    result = summarize_hotspot(home, hotspot.hotspot_id, background="same_species")
    assert result["n_background"] == 0
    assert result["genes"]["enrichment"] == []
    assert result["warnings"] == [
        "background set is empty; enrichment statistics are unavailable"
    ]


def test_empty_match_set_returns_no_enrichment_and_warns(home: Path):
    service = HotspotService(home)
    hotspot = service.create_hotspot("空命中", actor="t")
    service.create_queryer(
        hotspot.hotspot_id,
        "none",
        {
            "all": [
                {
                    "field": "amr_gene",
                    "op": "contains_any",
                    "value": ["blaInexistent"],
                }
            ]
        },
        actor="t",
    )
    result = summarize_hotspot(home, hotspot.hotspot_id, background="all")
    assert result["n_matches"] == 0
    assert result["n_unique_strains"] == 0
    assert result["n_indexed_matches"] == 0
    assert result["n_background"] == 4
    assert result["genes"]["distribution"] == []
    assert result["genes"]["enrichment"] == []
    assert result["gene_pairs"] == []
    assert result["temporal"] == []
    assert result["warnings"] == [
        "match set is empty; enrichment statistics are unavailable"
    ]


def test_min_matches_filters_genes_and_validates_minimum(home: Path):
    service = HotspotService(home)
    hotspot = service.create_hotspot("所有 KPN", actor="t")
    service.create_queryer(
        hotspot.hotspot_id,
        "all KPN",
        {"all": [{"field": "species", "op": "eq", "value": "Klebsiella pneumoniae"}]},
        actor="t",
    )
    with_min_two = summarize_hotspot(
        home, hotspot.hotspot_id, background="all", min_matches=2
    )
    assert with_min_two["n_matches"] == 3
    assert with_min_two["n_background"] == 1
    assert {row["gene"] for row in with_min_two["genes"]["enrichment"]} == {
        "blaKPC-2",
        "blaNDM-5",
    }
    with_min_three = summarize_hotspot(
        home, hotspot.hotspot_id, background="all", min_matches=3
    )
    assert [
        row["gene"] for row in with_min_three["genes"]["enrichment"]
    ] == ["blaKPC-2"]
    with pytest.raises(ValueError, match="min_matches must be >= 1"):
        summarize_hotspot(home, hotspot.hotspot_id, min_matches=0)


def test_enrichment_truncates_to_twenty_without_warning(
    home: Path, seed_research_home
):
    genes = [f"trunc-gene-{index:02d}" for index in range(25)]
    seed_research_home(
        home,
        strains=[
            {
                "strain_id": "S-TRUNC",
                "species": "Trunc species",
                "organism": "Trunc species",
                "analysis_date": "2026-05-01",
                "amr_genes": [
                    {"gene": gene, "database": "card"} for gene in genes
                ],
                "specimen_id": "SP-TRUNC",
                "isolate_id": "ISO-TRUNC",
            }
        ],
    )
    service = HotspotService(home)
    hotspot = service.create_hotspot("truncate", actor="t")
    service.create_queryer(
        hotspot.hotspot_id,
        "trunc",
        {"all": [{"field": "species", "op": "eq", "value": "Trunc species"}]},
        actor="t",
    )
    result = summarize_hotspot(
        home, hotspot.hotspot_id, background="all", min_matches=1
    )
    assert result["n_matches"] == 1
    assert result["n_background"] == 4
    assert len(result["genes"]["enrichment"]) == 20
    assert result["warnings"] == []


def test_enrichment_over_fifty_genes_warns(home: Path, seed_research_home):
    genes = [f"warn-gene-{index:02d}" for index in range(51)]
    seed_research_home(
        home,
        strains=[
            {
                "strain_id": "S-WARN",
                "species": "Warn species",
                "organism": "Warn species",
                "analysis_date": "2026-05-02",
                "amr_genes": [
                    {"gene": gene, "database": "card"} for gene in genes
                ],
                "specimen_id": "SP-WARN",
                "isolate_id": "ISO-WARN",
            }
        ],
    )
    service = HotspotService(home)
    hotspot = service.create_hotspot("warn", actor="t")
    service.create_queryer(
        hotspot.hotspot_id,
        "warn",
        {"all": [{"field": "species", "op": "eq", "value": "Warn species"}]},
        actor="t",
    )
    result = summarize_hotspot(
        home, hotspot.hotspot_id, background="all", min_matches=1
    )
    assert result["n_matches"] == 1
    assert len(result["genes"]["enrichment"]) == 20
    assert result["warnings"] == [
        "more than 50 genes tested; BH q-values are exploratory only"
    ]


def test_temporal_uses_collection_date_and_marks_unknown_without_fallback(
    home: Path, seed_research_home
):
    seed_research_home(
        home,
        strains=[
            {
                "strain_id": "S-DATE",
                "species": "Date species",
                "organism": "Date species",
                "analysis_date": "2026-06-15",
                "amr_genes": [
                    {"gene": "date-marker-a", "database": "card"}
                ],
                "specimen_id": "SP-DATE",
                "isolate_id": "ISO-DATE",
            },
            {
                "strain_id": "S-FALLBACK",
                "species": "Fallback species",
                "organism": "Fallback species",
                "analysis_date": "2026-07-20",
                "amr_genes": [
                    {"gene": "date-marker-b", "database": "card"}
                ],
                "specimen_id": "SP-FALLBACK",
                "isolate_id": "ISO-FALLBACK",
            },
        ],
        metadata={"S-DATE": {"collection_date": "2025-12-05"}},
    )
    service = HotspotService(home)
    first = service.create_hotspot("collection date", actor="t")
    service.create_queryer(
        first.hotspot_id,
        "date-a",
        {
            "all": [
                {
                    "field": "amr_gene",
                    "op": "contains_any",
                    "value": ["date-marker-a"],
                }
            ]
        },
        actor="t",
    )
    result = summarize_hotspot(home, first.hotspot_id, background="all")
    assert result["n_matches"] == 1
    assert result["temporal"] == [
        {"name": "2025-12", "count": 1, "pct": 100.0}
    ]

    second = service.create_hotspot("analysis date fallback", actor="t")
    service.create_queryer(
        second.hotspot_id,
        "date-b",
        {
            "all": [
                {
                    "field": "amr_gene",
                    "op": "contains_any",
                    "value": ["date-marker-b"],
                }
            ]
        },
        actor="t",
    )
    fallback = summarize_hotspot(home, second.hotspot_id, background="all")
    assert fallback["n_matches"] == 1
    assert fallback["temporal"] == [
        {"name": "unknown", "count": 1, "pct": 100.0}
    ]
    assert fallback["temporal_unknown"] == 1


def test_unknown_hotspot_raises(home: Path):
    with pytest.raises(KeyError):
        summarize_hotspot(home, "hotspot-missing")


def test_invalid_background_rejected(home: Path, hotspot_id: str):
    with pytest.raises(ValueError, match="background"):
        summarize_hotspot(home, hotspot_id, background="case_control")
