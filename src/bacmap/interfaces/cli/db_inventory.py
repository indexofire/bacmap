"""数据库清单：每个物理库 → 其迁移列表。

放在 interfaces/cli 而不是 ``store``：清单必须导入 ``tasks`` / ``research`` 的迁移
常量，而 ADR-02 禁止 store 依赖上层。``bacmap update`` 与 ``bacmap doctor`` 共用。
"""

from __future__ import annotations

from pathlib import Path

from bacmap.store.migrations import Migration
from bacmap.store.schema import data_migrations, knowledge_migrations


def schema_targets(home: Path | str) -> list[tuple[Path, tuple[Migration, ...]]]:
    """每个物理库 → 该库的迁移清单。

    只列**已声明**的库；是否已创建由调用方判断（新库在首次使用时建到最新）。
    """
    from bacmap.research.store import RESEARCH_MIGRATIONS
    from bacmap.store.baseline import BASELINE_MIGRATIONS
    from bacmap.store.genome_object_service import GOM_MIGRATIONS
    from bacmap.store.runs import RUNS_MIGRATIONS
    from bacmap.store.snv_index import SNV_MIGRATIONS
    from bacmap.tasks.spec import TASKS_MIGRATIONS

    root = Path(home)
    return [
        (root / "tasks.sqlite", TASKS_MIGRATIONS),
        (root / "gom.sqlite", GOM_MIGRATIONS),
        (root / "runs.sqlite", RUNS_MIGRATIONS),
        (root / "baseline.sqlite", BASELINE_MIGRATIONS),
        (root / "research.sqlite", RESEARCH_MIGRATIONS),
        (root / "data" / "bacmap.sqlite", data_migrations()),
        (root / "data" / "knowledge.sqlite", knowledge_migrations()),
        (root / "data" / "snv.sqlite", SNV_MIGRATIONS),
    ]
