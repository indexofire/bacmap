"""pixi 依赖环境契约：CheckM2 + GTDB-Tk 位于独立的 taxonomy 环境。

默认环境包含 SPAdes（Python 3.12 需要 setuptools 提供 distutils 兼容层）；CheckM2
带入的 TensorFlow 依赖会与 setuptools 约束冲突。因此 checkm2/gtdbtk 不进入 default，
而是在 `no-default-feature = true` 的 taxonomy 环境中单独求解。
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def _manifest() -> dict:
    return tomllib.loads((ROOT / "pixi.toml").read_text(encoding="utf-8"))


def _lock() -> dict:
    return yaml.safe_load((ROOT / "pixi.lock").read_text(encoding="utf-8"))


def test_taxonomy_environment_is_isolated_from_default() -> None:
    data = _manifest()
    default_conda = data["dependencies"]
    default_pypi = data["pypi-dependencies"]
    assert "checkm2" not in default_conda
    assert "gtdbtk" not in default_conda
    # SPAdes 3.15 still imports distutils on Python 3.12; keep the compat constraint.
    assert default_pypi["setuptools"] == "<81"

    feature = data["feature"]["taxonomy"]
    assert feature["dependencies"]["python"] == "3.12.*"
    assert feature["dependencies"]["checkm2"] == "1.1.*"
    assert feature["dependencies"]["gtdbtk"] == "2.9.*"
    # Keep gside/gseek pins in sync with default so the validation CLI matches the main install.
    assert feature["pypi-dependencies"]["gside"] == default_pypi["gside"]
    assert feature["pypi-dependencies"]["gseek"] == default_pypi["gseek"]

    env = data["environments"]["taxonomy"]
    assert env == {"features": ["taxonomy"], "no-default-feature": True}


def test_lockfile_keeps_taxonomy_packages_out_of_default() -> None:
    lock = _lock()
    environments = lock["environments"]
    assert "taxonomy" in environments

    def urls(env: str) -> list[str]:
        out: list[str] = []
        for item in environments[env]["packages"]["linux-64"]:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict):
                out.extend(str(v) for v in item.values())
        return out

    taxonomy_urls = "\n".join(urls("taxonomy"))
    default_urls = "\n".join(urls("default"))
    assert "checkm2-1.1.0-" in taxonomy_urls
    assert "gtdbtk-2.9.0-" in taxonomy_urls
    assert "checkm2-" not in default_urls
    assert "gtdbtk-" not in default_urls


def test_ska2_is_packaged_in_default_and_dev_environments() -> None:
    data = _manifest()
    assert data["dependencies"]["ska2"] == "0.5.*"

    lock = _lock()
    environments = lock["environments"]

    def urls(env: str) -> str:
        out: list[str] = []
        for item in environments[env]["packages"]["linux-64"]:
            if isinstance(item, str):
                out.append(item)
            elif isinstance(item, dict):
                out.extend(str(v) for v in item.values())
        return "\n".join(out)

    assert "ska2-0.5." in urls("default")
    assert "ska2-0.5." in urls("dev")


def test_installation_docs_document_taxonomy_validation() -> None:
    en = (ROOT / "docs" / "getting-started" / "installation.md").read_text(encoding="utf-8")
    zh = (ROOT / "docs" / "getting-started" / "installation.zh.md").read_text(encoding="utf-8")
    for text in (en, zh):
        assert "pixi install -e taxonomy" in text
        assert "pixi run -e taxonomy gside validate" in text
        assert "CHECKM2DB" in text
        assert "CHECKM2_DB" in text
        assert "GSIDE_PIXI_BIN" in text
