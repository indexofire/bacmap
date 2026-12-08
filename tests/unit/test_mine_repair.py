"""mine 自动修复：提示词/脚本清洗/留痕（纯函数，不依赖 DBOS 与 LLM）。"""

from __future__ import annotations

from pathlib import Path

from bacmap.tasks.engine.mine_repair import (
    build_repair_prompt,
    clean_script,
    record_repair,
)


def test_clean_script_strips_code_fences() -> None:
    assert clean_script("```python\nprint(1)\n```") == "print(1)"
    assert clean_script("```\nprint(1)\n```\n") == "print(1)"
    assert clean_script("print(1)") == "print(1)"


def test_build_repair_prompt_carries_error_schema_and_rules() -> None:
    prompt = build_repair_prompt(
        objective="serotype summary",
        script="print(sid[4:])",
        stderr="ValueError: invalid literal for int()",
        schema={"gom.sqlite": {"strain_genotype_index": ["strain_id", "serotype"]}},
    )
    assert "serotype summary" in prompt
    assert "ValueError: invalid literal for int()" in prompt
    assert "print(sid[4:])" in prompt
    assert "禁止硬编码" in prompt
    assert "strain_genotype_index" in prompt


def test_record_repair_writes_script_and_manifest(tmp_path: Path) -> None:
    path = record_repair(
        tmp_path,
        attempt=1,
        script="print(1)",
        diagnosis="fix the id parsing",
        stderr="ValueError",
    )
    assert path == tmp_path / "repairs" / "attempt-1.py"
    assert path.read_text(encoding="utf-8") == "print(1)"
    manifest = (tmp_path / "repairs" / "attempt-1.json").read_text(encoding="utf-8")
    assert "fix the id parsing" in manifest
    assert "script_sha256" in manifest
