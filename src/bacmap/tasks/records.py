"""记录类任务的参数模型（v1.7，ADR-06 修订）。

元数据、化验结果与文献知识库都是**写操作**：按 ADR-07 只能经任务提交，
因此引入第五类任务 ``record``（用户裁定，冻结文档 v1.7.0）。它们不进入计划
（``PlanService`` 只接受 analyze/curate），也不经 MCP 暴露（D4 写）。

四种记录：
- ``metadata``：菌株元数据 upsert（字段限 store 的已知列，额外键拒绝）；
- ``lab_result``：一条化验结果；
- ``knowledge_import``：文献入暂存（``approved_by`` 为空，等待人审）；
- ``knowledge_approve``：知识库条目的**人审**（引用门只认已审核条目）。
"""

from __future__ import annotations

import math
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator

from bacmap.store.strain_metadata import METADATA_FIELDS


def _reject_bool_int(v: Any) -> Any:
    if isinstance(v, bool):
        raise ValueError("integer field must not be a boolean")
    return v


def _require_non_blank(v: str) -> str:
    if "\x00" in v:
        raise ValueError("value must not contain NUL bytes")
    cleaned = v.strip()
    if not cleaned:
        raise ValueError("value must not be blank")
    return cleaned


def _optional_non_blank(v: str | None) -> str | None:
    if v is None:
        return None
    return _require_non_blank(v)


def _clean_id_list(values: list[str]) -> list[str]:
    out: list[str] = []
    for item in values:
        out.append(_require_non_blank(item))
    return out


class RecordKind(StrEnum):
    METADATA = "metadata"
    SPECIMEN_METADATA = "specimen_metadata"
    LIBRARY_METADATA = "library_metadata"
    LAB_RESULT = "lab_result"
    LAB_RESULT_UPDATE = "lab_result_update"
    LAB_RESULT_DELETE = "lab_result_delete"
    METADATA_DELETE = "metadata_delete"
    SPECIMEN_METADATA_DELETE = "specimen_metadata_delete"
    LIBRARY_METADATA_DELETE = "library_metadata_delete"
    SPECIMEN_CREATE = "specimen_create"
    ISOLATE_CREATE = "isolate_create"
    SPECIMEN_DELETE = "specimen_delete"
    ISOLATE_DELETE = "isolate_delete"
    BATCH = "batch"
    KNOWLEDGE_IMPORT = "knowledge_import"
    KNOWLEDGE_APPROVE = "knowledge_approve"
    SPECIMEN_ASSIGN = "specimen_assign"


class _RecordModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class MetadataRecord(_RecordModel):

    kind: Literal["metadata"] = "metadata"
    strain_id: str = Field(min_length=1, max_length=128)
    sample_id: str = Field(default="", max_length=128)
    fields: dict[str, Any] = Field(default_factory=dict)
    # Excel/CSV 中不在白名单内的自定义湿实验列（JSON 存储）；不得覆盖已知列。
    extra: dict[str, str | int | float | bool | None] = Field(default_factory=dict)
    # Web 编辑用：true = 全量替换（未给出的核心列/extra 清空），false = 合并。
    replace: bool = False
    # 审核通过后把无主数据归属到提交人（空值不改变归属）。
    owner_user_id: str = Field(default="", max_length=64)

    @field_validator("strain_id")
    @classmethod
    def _strain_id_ok(cls, v: str) -> str:
        return _require_non_blank(v)

    def model_post_init(self, __context: Any) -> None:
        unknown = sorted(set(self.fields) - set(METADATA_FIELDS))
        if unknown:
            raise ValueError(f"unknown metadata field(s): {unknown}")
        if "strain_id" in self.fields or "sample_id" in self.fields:
            raise ValueError("strain_id/sample_id are top-level, not part of fields")
        for key, val in self.fields.items():
            if val is None:
                continue
            if not isinstance(val, (str, int, float, bool)):
                raise ValueError(
                    f"metadata field {key!r} must be a scalar value, got {type(val).__name__}"
                )
            if isinstance(val, float) and not math.isfinite(val):
                raise ValueError(f"metadata field {key!r} must be a finite number")
            if isinstance(val, str) and "\x00" in val:
                raise ValueError(f"metadata field {key!r} must not contain NUL bytes")
            if key == "patient_age" and isinstance(val, bool):
                raise ValueError("metadata field 'patient_age' must not be a boolean")
        reserved = set(METADATA_FIELDS) | {"strain_id", "sample_id", "extra"}
        bad_extra = sorted(set(self.extra) & reserved)
        if bad_extra:
            raise ValueError(f"extra cannot override known field(s): {bad_extra}")


class LabResultRecord(_RecordModel):

    kind: Literal["lab_result"] = "lab_result"
    strain_id: str = Field(min_length=1, max_length=128)
    category: str = Field(min_length=1, max_length=64)
    test_name: str = Field(min_length=1, max_length=128)
    result: str = Field(min_length=1, max_length=256)
    unit: str = ""
    method: str = ""
    interpretation: str = ""
    standard: str = ""
    tested_date: str = ""
    tested_by: str = ""
    lab: str = ""
    notes: str = ""
    subject_type: Literal["isolate", "specimen"] = "isolate"
    subject_id: str = ""
    extra: dict[str, str | int | float | bool | None] = Field(default_factory=dict)
    owner_user_id: str = Field(default="", max_length=64)

    @field_validator("strain_id", "category", "test_name", "result")
    @classmethod
    def _required_ok(cls, v: str) -> str:
        return _require_non_blank(v)


class LabResultUpdate(_RecordModel):
    """部分更新一条化验结果；只改给出的字段。"""

    kind: Literal["lab_result_update"] = "lab_result_update"
    result_id: str = Field(min_length=1, max_length=64)
    category: str | None = Field(default=None, min_length=1, max_length=64)
    test_name: str | None = Field(default=None, min_length=1, max_length=128)
    result: str | None = Field(default=None, min_length=1, max_length=256)
    unit: str | None = Field(default=None, max_length=64)
    method: str | None = Field(default=None, max_length=128)
    interpretation: str | None = Field(default=None, max_length=2000)
    standard: str | None = Field(default=None, max_length=512)
    tested_date: str | None = Field(default=None, max_length=64)
    tested_by: str | None = Field(default=None, max_length=128)
    lab: str | None = Field(default=None, max_length=256)
    notes: str | None = Field(default=None, max_length=4000)
    subject_type: Literal["isolate", "specimen"] | None = None
    subject_id: str | None = Field(default=None, max_length=128)
    extra: dict[str, str | int | float | bool | None] | None = None

    @field_validator("result_id")
    @classmethod
    def _result_id_ok(cls, v: str) -> str:
        return _require_non_blank(v)

    @field_validator("category", "test_name", "result")
    @classmethod
    def _optional_required_ok(cls, v: str | None) -> str | None:
        return _optional_non_blank(v)

    def model_post_init(self, __context: Any) -> None:
        changed = [
            value
            for name, value in self.model_dump(exclude={"kind", "result_id"}).items()
            if value is not None
        ]
        if not changed:
            raise ValueError("lab_result_update requires at least one field")


class LabResultDelete(_RecordModel):

    kind: Literal["lab_result_delete"] = "lab_result_delete"
    result_id: str = Field(min_length=1, max_length=64)

    @field_validator("result_id")
    @classmethod
    def _id_ok(cls, v: str) -> str:
        return _require_non_blank(v)


class MetadataDelete(_RecordModel):

    kind: Literal["metadata_delete"] = "metadata_delete"
    strain_id: str = Field(min_length=1, max_length=128)

    @field_validator("strain_id")
    @classmethod
    def _id_ok(cls, v: str) -> str:
        return _require_non_blank(v)


class SpecimenMetadataDelete(_RecordModel):

    kind: Literal["specimen_metadata_delete"] = "specimen_metadata_delete"
    specimen_id: str = Field(min_length=1, max_length=128)

    @field_validator("specimen_id")
    @classmethod
    def _id_ok(cls, v: str) -> str:
        return _require_non_blank(v)


class LibraryMetadataDelete(_RecordModel):

    kind: Literal["library_metadata_delete"] = "library_metadata_delete"
    library_id: str = Field(min_length=1, max_length=128)

    @field_validator("library_id")
    @classmethod
    def _id_ok(cls, v: str) -> str:
        return _require_non_blank(v)


class SpecimenCreate(_RecordModel):

    kind: Literal["specimen_create"] = "specimen_create"
    specimen_id: str = Field(min_length=1, max_length=128)
    origin: str = Field(default="manual", max_length=64)
    note: str = Field(default="", max_length=2000)
    owner_user_id: str = Field(default="", max_length=64)

    @field_validator("specimen_id")
    @classmethod
    def _id_ok(cls, v: str) -> str:
        return _require_non_blank(v)


class IsolateCreate(_RecordModel):

    kind: Literal["isolate_create"] = "isolate_create"
    isolate_id: str = Field(min_length=1, max_length=128)
    specimen_id: str = Field(default="", max_length=128)
    lineage_id: str | None = Field(default=None, max_length=128)
    passage: int | None = Field(default=None, ge=0)
    owner_user_id: str = Field(default="", max_length=64)

    @field_validator("isolate_id")
    @classmethod
    def _id_ok(cls, v: str) -> str:
        return _require_non_blank(v)

    @field_validator("passage", mode="before")
    @classmethod
    def _no_bool_passage(cls, v: Any) -> Any:
        return _reject_bool_int(v)


class IsolateDelete(_RecordModel):
    """安全删除空菌株（无测序数据/元数据/化验/GOM/运行记录；经任务层审计写入）。"""

    kind: Literal["isolate_delete"] = "isolate_delete"
    isolate_id: str = Field(min_length=1, max_length=128)

    @field_validator("isolate_id")
    @classmethod
    def _id_ok(cls, v: str) -> str:
        return _require_non_blank(v)


class SpecimenDelete(_RecordModel):
    """删除样本（默认仅空样本，force=true 先解除菌株关联再删除；经任务层审计写入）。"""

    kind: Literal["specimen_delete"] = "specimen_delete"
    specimen_id: str = Field(min_length=1, max_length=128)
    force: bool = False

    @field_validator("specimen_id")
    @classmethod
    def _id_ok(cls, v: str) -> str:
        return _require_non_blank(v)


class SpecimenMetadataRecord(_RecordModel):
    """样本级湿实验信息（患者/采样/来源）；与 specimen 挂钩。"""

    kind: Literal["specimen_metadata"] = "specimen_metadata"
    specimen_id: str = Field(min_length=1, max_length=128)
    data: dict[str, str | int | float | bool | None] = Field(default_factory=dict)
    replace: bool = False
    owner_user_id: str = Field(default="", max_length=64)

    @field_validator("specimen_id")
    @classmethod
    def _id_ok(cls, v: str) -> str:
        return _require_non_blank(v)


class LibraryMetadataRecord(_RecordModel):
    """测序数据级元数据；WGS 可挂 isolate，mNGS 只挂 specimen。"""

    kind: Literal["library_metadata"] = "library_metadata"
    library_id: str = Field(min_length=1, max_length=128)
    specimen_id: str = ""
    isolate_id: str = ""
    data: dict[str, str | int | float | bool | None] = Field(default_factory=dict)
    replace: bool = False
    owner_user_id: str = Field(default="", max_length=64)

    @field_validator("library_id")
    @classmethod
    def _id_ok(cls, v: str) -> str:
        return _require_non_blank(v)


class KnowledgeImport(_RecordModel):

    kind: Literal["knowledge_import"] = "knowledge_import"
    title: str = Field(min_length=1, max_length=512)
    authors: str = ""
    year: int | None = Field(default=None, ge=1800, le=2200)
    source: str = ""
    identifier: str = ""
    content: str = ""
    entry_kind: Literal["literature", "method", "report"] = "literature"

    @field_validator("title")
    @classmethod
    def _title_ok(cls, v: str) -> str:
        return _require_non_blank(v)

    @field_validator("year", mode="before")
    @classmethod
    def _no_bool_year(cls, v: Any) -> Any:
        return _reject_bool_int(v)


class SpecimenAssign(_RecordModel):
    """把测序数据/菌株关联到样本（v1.10.27 身份模型，经任务层审计写入）。"""

    kind: Literal["specimen_assign"] = "specimen_assign"
    specimen_id: str = Field(min_length=1, max_length=128)
    isolates: list[str] = Field(default_factory=list)
    datasets: list[str] = Field(default_factory=list)
    owner_user_id: str = Field(default="", max_length=64)

    @field_validator("specimen_id")
    @classmethod
    def _id_ok(cls, v: str) -> str:
        return _require_non_blank(v)

    @field_validator("isolates", "datasets")
    @classmethod
    def _items_ok(cls, v: list[str]) -> list[str]:
        return _clean_id_list(v)

    def model_post_init(self, __context: Any) -> None:
        if not self.isolates and not self.datasets:
            raise ValueError("give at least one isolate or dataset to assign")


class KnowledgeApprove(_RecordModel):

    kind: Literal["knowledge_approve"] = "knowledge_approve"
    entry_id: int = Field(ge=1)

    @field_validator("entry_id", mode="before")
    @classmethod
    def _no_bool_entry_id(cls, v: Any) -> Any:
        return _reject_bool_int(v)


class BatchRecord(_RecordModel):
    """Excel/CSV 批量导入：一个任务写多行元数据/化验结果（仍经 record 工作流）。"""

    kind: Literal["batch"] = "batch"
    rows: list[
        Annotated[
            MetadataRecord
            | SpecimenMetadataRecord
            | LibraryMetadataRecord
            | LabResultRecord,
            Field(discriminator="kind"),
        ]
    ] = Field(min_length=1, max_length=5000)


RecordTask = Annotated[
    MetadataRecord
    | SpecimenMetadataRecord
    | LibraryMetadataRecord
    | LabResultRecord
    | LabResultUpdate
    | LabResultDelete
    | MetadataDelete
    | SpecimenMetadataDelete
    | LibraryMetadataDelete
    | SpecimenCreate
    | IsolateCreate
    | SpecimenDelete
    | IsolateDelete
    | BatchRecord
    | KnowledgeImport
    | KnowledgeApprove
    | SpecimenAssign,
    Field(discriminator="kind"),
]
RecordModel = (
    MetadataRecord
    | SpecimenMetadataRecord
    | LibraryMetadataRecord
    | LabResultRecord
    | LabResultUpdate
    | LabResultDelete
    | MetadataDelete
    | SpecimenMetadataDelete
    | LibraryMetadataDelete
    | SpecimenCreate
    | IsolateCreate
    | SpecimenDelete
    | IsolateDelete
    | BatchRecord
    | KnowledgeImport
    | KnowledgeApprove
    | SpecimenAssign
)
_ADAPTER: TypeAdapter[RecordModel] = TypeAdapter(RecordTask)


# 引擎注入的字段不属于记录载荷（提交入口校验时剔除，避免误报 extra_forbidden）。
# Record approval CAS constraints are also server-side metadata, not record fields.
ENGINE_KEYS = frozenset(
    {
        "home",
        "cores",
        "submitted_by",
        "task_id",
        "resumed",
        "expected_base_version",
        "expected_target_type",
        "expected_target_id",
        "expected_target_exists",
        "expected_owner_user_id",
        "expected_member_targets",
    }
)


def parse_record(params: dict[str, Any]) -> RecordModel:
    """不可信参数 → 类型化记录；非法输入抛 ValueError（提交入口拒绝）。"""
    payload = {k: v for k, v in params.items() if k not in ENGINE_KEYS}
    try:
        return _ADAPTER.validate_python(payload)
    except ValidationError as exc:
        detail = exc.errors()
        if detail:
            first = detail[0]
            loc = ".".join(str(x) for x in first["loc"])
            raise ValueError(f"invalid record: {loc}: {first['msg']}") from exc
        raise ValueError("invalid record") from exc
