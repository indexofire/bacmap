from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest


@dataclass(frozen=True)
class AssociationSession:
    """Shared association-session setup for research/claim tests."""

    home: Path
    study_id: str
    cohort_id: str
    session_id: str
    view: Any


def seed_analysis_home(
    home: Path,
    *,
    strains: list[dict[str, Any]],
    metadata: dict[str, dict[str, Any]] | None = None,
    labs: list[dict[str, Any]] | None = None,
) -> Path:
    """Create GOM/data schemas and seed strains, metadata and lab results."""
    from bacmap.store.genome_object_service import ensure_gom_schema
    from bacmap.store.lab_results import LabResultService
    from bacmap.store.schema import ensure_data_schema
    from bacmap.store.strain_index import StrainGenotypeIndex
    from bacmap.store.strain_metadata import StrainMetadataService

    ensure_gom_schema(home / "gom.sqlite")
    ensure_data_schema(home / "data" / "bacmap.sqlite")
    index = StrainGenotypeIndex(home / "gom.sqlite")
    for strain in strains:
        index.upsert(**strain)
    if metadata:
        with StrainMetadataService(home / "data" / "bacmap.sqlite") as service:
            for strain_id, values in metadata.items():
                service.upsert(strain_id, values)
    if labs:
        with LabResultService(home / "data" / "bacmap.sqlite") as service:
            for lab in labs:
                service.add(**lab)
    return home


def create_association_session(
    home: Path,
    *,
    cohort_name: str = "cohort",
    study_question: str = "generic claim",
) -> AssociationSession:
    """Create a study, cohort and generic association session on a seeded home."""
    from bacmap.research.models import CreateSessionRequest
    from bacmap.research.service import ResearchObjectService, ResearchService

    objects = ResearchObjectService(home)
    study = objects.create_study(study_question, actor="t")
    cohort = objects.create_cohort(
        study.study_id,
        [{"isolate_id": "S1"}, {"isolate_id": "S2"}],
        name=cohort_name,
        actor="t",
    )
    view = ResearchService(home).create_session(
        CreateSessionRequest(
            analysis_type="association",
            spec={
                "cohort_id": cohort.cohort_id,
                "exposures": [{"kind": "gene", "name": "blaNDM-1"}],
                "outcomes": [{"test_name": "meropenem"}],
                "multiple_testing": "bh",
            },
            study_id=study.study_id,
            cohort_id=cohort.cohort_id,
        ),
        actor="t",
    )
    return AssociationSession(
        home=home,
        study_id=study.study_id,
        cohort_id=cohort.cohort_id,
        session_id=view.session.session_id,
        view=view,
    )


@pytest.fixture
def seed_research_home():
    """Return the shared GOM/metadata/lab home builder."""

    def _seed(
        home: Path,
        *,
        strains: list[dict[str, Any]],
        metadata: dict[str, dict[str, Any]] | None = None,
        labs: list[dict[str, Any]] | None = None,
    ) -> Path:
        return seed_analysis_home(home, strains=strains, metadata=metadata, labs=labs)

    return _seed


@pytest.fixture
def research_home(tmp_path: Path, seed_research_home) -> Path:
    """Canonical isolated research home shared by hotspot/report tests."""
    return seed_research_home(
        tmp_path,
        strains=[
            {
                "strain_id": "S1",
                "species": "Klebsiella pneumoniae",
                "organism": "Klebsiella pneumoniae",
                "serotype": "KL64",
                "mlst_st": "ST11",
                "amr_genes": [{"gene": "blaNDM-1", "database": "card"}],
                "plasmid_types": ["IncX3"],
                "analysis_date": "2026-01-01",
                "specimen_id": "SP1",
                "isolate_id": "ISO1",
            },
            {
                "strain_id": "S2",
                "species": "Escherichia coli",
                "organism": "Escherichia coli",
                "mlst_st": "ST131",
                "amr_genes": [{"gene": "mcr-1", "database": "card"}],
                "analysis_date": "2026-02-01",
                "specimen_id": "SP2",
                "isolate_id": "ISO2",
            },
        ],
        metadata={
            "S1": {
                "province": "广东",
                "city": "广州",
                "sample_source": "food",
                "collection_date": "2026-01-05",
            }
        },
        labs=[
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
        ],
    )


@pytest.fixture
def association_session_home(tmp_path: Path, seed_research_home) -> AssociationSession:
    """Isolated home + study/cohort/association session for claim-from-session tests."""
    seed_research_home(
        tmp_path,
        strains=[
            {
                "strain_id": "S1",
                "species": "Klebsiella pneumoniae",
                "mlst_st": "ST11",
                "amr_genes": [{"gene": "blaNDM-1"}],
                "analysis_date": "2026-01-01",
            },
            {
                "strain_id": "S2",
                "species": "Klebsiella pneumoniae",
                "mlst_st": "ST11",
                "analysis_date": "2026-01-02",
            },
        ],
        labs=[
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
        ],
    )
    return create_association_session(tmp_path, cohort_name="cohort")


@pytest.fixture
def association_session_factory():
    """Return the shared association-session builder callable."""

    def _build(
        home: Path,
        *,
        cohort_name: str = "cohort",
        study_question: str = "generic claim",
    ) -> AssociationSession:
        return create_association_session(
            home, cohort_name=cohort_name, study_question=study_question
        )

    return _build


@pytest.fixture(autouse=True)
def _web_allowed_testserver(monkeypatch: pytest.MonkeyPatch) -> None:
    """Starlette TestClient 默认 ``Host: testserver``；Web Host 白名单需显式放行。"""
    monkeypatch.setenv("BACMAP_WEB_ALLOWED_HOSTS", "testserver")


@pytest.fixture(autouse=True)
def _isolated_user_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """隔离 XDG 回落：开发者真实机上的 ~/.config/bacmap/config.toml 不得泄漏进测试。"""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))


@pytest.fixture
def tmp_db_path(tmp_path: Path) -> Path:
    return tmp_path / "test_gom.sqlite"


@pytest.fixture
def now_utc() -> datetime:
    return datetime(2026, 6, 27, 10, 0, 0, tzinfo=UTC)


@pytest.fixture
def fixed_object_id() -> str:
    return "00000000-0000-4000-8000-000000000001"


@pytest.fixture
def fixed_artifact_id() -> str:
    return "11111111-1111-4111-8111-111111111111"


@pytest.fixture
def fixed_event_id() -> str:
    return "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def sample_database_versions() -> dict[str, str]:
    return {
        "amrfinderplus_db": "2024-01-15.1",
        "card": "3.3.0",
        "pubmlst_schema": "2026-06-01",
    }


@pytest.fixture
def sample_tool_versions() -> dict[str, str]:
    return {
        "spades": "3.15.4",
        "sistr": "1.1.0",
        "snippy": "4.6.0",
    }


@pytest.fixture
def sample_pipeline_version() -> str:
    return "abc123def456"


@pytest.fixture
def sample_amr_payload(
    sample_database_versions: dict[str, str],
    sample_tool_versions: dict[str, str],
) -> dict:
    """完整的 AMR 分析结果 payload（含 Composite Triplet）。

    参考 project.md §5.2 Composite Triplet Schema。
    """
    return {
        "strain_id": "SH2024-001",
        "organism": "Salmonella",
        "amr_findings": [
            {
                "gene": "blaCTX-M-15",
                "gene_attributes": {
                    "mutation_site": "Promoter -281G>A",
                    "coverage": 99.8,
                    "identity": 100.0,
                },
                "relation": "confers_resistance_to",
                "relation_conditions": {
                    "mic": "≥64 μg/mL",
                    "method": "in_silico_prediction",
                    "evidence_pmid": "12345678",
                },
                "drug": "Cefotaxime",
                "drug_attributes": {
                    "class": "β-lactam/3rd-gen cephalosporin",
                },
            },
            {
                "gene": "blaTEM-1",
                "gene_attributes": {
                    "coverage": 100.0,
                    "identity": 99.5,
                },
                "relation": "confers_resistance_to",
                "relation_conditions": {
                    "mic": "≥32 μg/mL",
                    "method": "in_silico_prediction",
                },
                "drug": "Ampicillin",
                "drug_attributes": {
                    "class": "β-lactam/penicillin",
                },
            },
        ],
        "mlst": {
            "scheme": "salmonella",
            "st": 19,
            "alleles": {
                "aroC": "2",
                "dnaN": "7",
                "hemD": "12",
                "hisD": "9",
                "purE": "5",
                "sucA": "9",
                "thrA": "3",
            },
        },
        "serotype": {
            "serovar": "Typhimurium",
            "antigenic_formula": "1,4,[5],12:i:1,2",
            "method": "SISTR + SeqSero2",
        },
    }


@pytest.fixture
def sample_genome_object(
    fixed_object_id: str,
    now_utc: datetime,
    sample_amr_payload: dict,
    sample_pipeline_version: str,
    sample_database_versions: dict[str, str],
    sample_tool_versions: dict[str, str],
):
    """完整的、合法的 GenomeObject 实例（分析结果）。

    需要 import 在测试内部，避免在 conftest 顶部 import 未实现的模块导致 collect 失败。
    """
    from bacmap.store.genome_object_service import GenomeObject, ObjectType

    return GenomeObject(
        object_id=fixed_object_id.replace("0001", "0002"),
        object_type=ObjectType.ANALYSIS,
        version=1,
        schema_version="0.1.0",
        created_at=now_utc,
        created_by="test_user",
        payload=sample_amr_payload,
        pipeline_version=sample_pipeline_version,
        database_versions=sample_database_versions,
        tool_versions=sample_tool_versions,
        organism="Salmonella",
        strain_id="SH2024-001",
        database_signature="abc123",
    )


@pytest.fixture
def sample_sample_object(
    fixed_object_id: str,
    now_utc: datetime,
):
    """完整的、合法的 Sample GenomeObject 实例。"""
    from bacmap.store.genome_object_service import GenomeObject, ObjectType

    return GenomeObject(
        object_id=fixed_object_id,
        object_type=ObjectType.SAMPLE,
        version=1,
        schema_version="0.1.0",
        created_at=now_utc,
        created_by="test_user",
        payload={
            "strain_id": "SH2024-001",
            "organism": "Salmonella",
            "collection_date": "2024-06-15",
            "source": "food",
            "isolation_site": "stool",
        },
        organism="Salmonella",
        strain_id="SH2024-001",
    )


@pytest.fixture(scope="session")
def gold_standard_csv_path() -> Path:
    return Path(__file__).parent / "fixtures" / "gold_standard" / "salmonella" / "gold_standard.csv"


def _load_gold_standard_csv(csv_path: Path) -> list[dict[str, str]]:
    """加载 gold standard CSV；数据缺失时 skip 而非 error。

    tests/fixtures/gold_standard 是指向本地数据目录的符号链接（4.1GB 基因组
    数据，不入库）——fresh clone 上不存在属正常，依赖它的验证测试应跳过。
    """
    import csv

    if not csv_path.is_file():
        pytest.skip(f"gold standard data not present (local-only symlink): {csv_path}")
    with csv_path.open() as f:
        return list(csv.DictReader(f))


@pytest.fixture(scope="session")
def gold_standard_set(gold_standard_csv_path: Path) -> list[dict[str, str]]:
    """加载 Salmonella Gold standard 样本集（project.md §12.3 分析验证）。

    返回 list of dicts（每株一行）。分析验证测试用此 fixture 做 AMR/MLST/
    血清型准确率基准对比。字段定义见
    ``tests/fixtures/gold_standard/salmonella/data_dictionary.md``。
    """
    return _load_gold_standard_csv(gold_standard_csv_path)


@pytest.fixture(scope="session")
def salmonella_gold_standard(gold_standard_set):
    return [s for s in gold_standard_set if s["species"] == "Salmonella enterica"]


@pytest.fixture(scope="session")
def negative_control(gold_standard_set):
    return [s for s in gold_standard_set if s["species"] != "Salmonella enterica"]
