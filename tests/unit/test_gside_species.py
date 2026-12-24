"""gside 物种鉴定适配器：升级阶梯 + 库未就绪守卫 + 契约不变。"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[2] / "src" / "bacmap" / "workflow" / "scripts"


def _load():
    spec = importlib.util.spec_from_file_location(
        "_wf_gside_species", _SCRIPTS / "gside_species.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _raw(species: str | None, version: str = "0.1.1") -> dict:
    return {
        "version": version,
        "verdict": {"species": species, "confidence": "high", "basis": ["marker"]},
        "methods": {
            "marker": {"interpretation": f"Identified as {species}", "detected_markers": []}
        },
    }


class TestLadder:
    def test_no_escalation_single_mode(self):
        mod = _load()
        assert mod._ladder("marker", False, "all") == ["marker"]
        assert mod._ladder("ani", False, "all") == ["ani"]

    def test_escalation_full_ladder(self):
        mod = _load()
        assert mod._ladder("marker", True, "all") == [
            "marker",
            "ani",
            "mash",
            "sourmash",
            "gtdbtk",
            "all",
        ]

    def test_escalation_capped_at_max(self):
        mod = _load()
        assert mod._ladder("ani", True, "mash") == ["ani", "mash"]

    def test_canonical_modes(self):
        mod = _load()
        assert mod._ladder("ani", False, "all") == ["ani"]
        assert mod._ladder("mash", False, "all") == ["mash"]
        assert mod._ladder("marker", False, "all") == ["marker"]
        assert mod._ladder("gtdbtk", False, "all") == ["gtdbtk"]

    def test_max_below_start_is_clamped(self):
        mod = _load()
        assert mod._ladder("ani", True, "marker") == ["ani"]

    @pytest.mark.parametrize("mode", ["simple", "panel", "skani_gtdb", "mash_refseq", "standard"])
    def test_legacy_mode_names_rejected(self, mode):
        mod = _load()
        with pytest.raises(ValueError, match="unknown mode"):
            mod._ladder(mode, False, "all")


class TestRunEscalation:
    def _run(self, mod, tmp_path: Path, argv: list[str]) -> dict:
        out = tmp_path / "species_id.json"
        sys.argv = ["gside_species.py", "--contigs", "c.fasta", "--out", str(out), *argv]
        assert mod.main() == 0
        return json.loads(out.read_text())

    def test_escalates_until_identified(self, tmp_path, monkeypatch):
        mod = _load()
        table = {"marker": _raw("Unknown"), "ani": _raw("Salmonella")}

        def fake(contigs, mode, db="", ncbi_metadata=""):
            return table.get(mode), None

        monkeypatch.setattr(mod, "_call_gside", fake)
        out = self._run(
            mod,
            tmp_path,
            [
                "--mode",
                "marker",
                "--escalation",
                "--mode-max",
                "all",
                "--gtdbtk-ncbi-metadata",
                "bac120_metadata.tsv.gz",
            ],
        )
        assert out["species"] == "Salmonella"
        assert out["escalated"] is True
        assert out["gside_mode"] == "ani"
        assert [a["mode"] for a in out["attempts"]] == ["marker", "ani"]

    def test_all_tiers_fail_keeps_unknown_with_attempts(self, tmp_path, monkeypatch):
        mod = _load()
        monkeypatch.setattr(
            mod,
            "_call_gside",
            lambda c, m, db="", ncbi_metadata="": (None, f"{m}: db not provisioned"),
        )
        out = self._run(
            mod,
            tmp_path,
            ["--mode", "marker", "--escalation", "--gtdbtk-ncbi-metadata", "bac120.tsv.gz"],
        )
        assert out["species"] == "Unknown"
        assert out["escalated"] is True
        assert len(out["attempts"]) == 6
        assert "db not provisioned" in out["error"]

    def test_no_escalation_single_attempt(self, tmp_path, monkeypatch):
        mod = _load()
        monkeypatch.setattr(
            mod,
            "_call_gside",
            lambda c, m, db="", ncbi_metadata="": (_raw("Klebsiella_pneumoniae"), None),
        )
        out = self._run(mod, tmp_path, ["--mode", "marker"])
        assert out["escalated"] is False
        assert len(out["attempts"]) == 1
        assert out["species"] == "Klebsiella_pneumoniae"


class TestIsIdentified:
    @pytest.mark.parametrize(
        ("species", "expected"),
        [
            ("Salmonella", True),
            ("Klebsiella_pneumoniae", True),
            ("Unknown", False),
            ("N/A", False),
            ("", False),
            (None, False),
        ],
    )
    def test_identity_check(self, species, expected):
        mod = _load()
        assert mod._is_identified(species) is expected


class TestDatabasePassthrough:
    def test_call_gside_forwards_db(self, monkeypatch):
        mod = _load()
        seen = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            return type(
                "P", (), {"stdout": json.dumps(_raw("Salmonella")), "returncode": 0, "stderr": ""}
            )()

        monkeypatch.setattr(mod.subprocess, "run", fake_run)
        raw, err = mod._call_gside("c.fasta", "sourmash", "sourmash:/data/rocks")
        assert err is None
        assert raw["verdict"]["species"] == "Salmonella"
        assert seen["cmd"] == [
            "gside",
            "scan",
            "c.fasta",
            "--mode",
            "sourmash",
            "-d",
            "sourmash:/data/rocks",
        ]

    def test_main_passes_db_to_each_tier(self, tmp_path, monkeypatch):
        mod = _load()
        seen = []

        def fake(contigs, mode, db="", ncbi_metadata=""):
            seen.append((mode, db))
            return _raw("Salmonella"), None

        monkeypatch.setattr(mod, "_call_gside", fake)
        out = tmp_path / "species_id.json"
        sys.argv = [
            "gside_species.py",
            "--contigs",
            "c.fasta",
            "--out",
            str(out),
            "--mode",
            "sourmash",
            "--db",
            "sourmash:/data/rocks",
        ]
        assert mod.main() == 0
        assert seen == [("sourmash", "sourmash:/data/rocks")]
        assert json.loads(out.read_text())["species"] == "Salmonella"


class TestDbSelectorRouting:
    def test_layer_prefix_only_reaches_matching_mode(self):
        mod = _load()
        assert mod._db_for_mode("sourmash:/data/db", "sourmash") == "sourmash:/data/db"
        assert mod._db_for_mode("sourmash:/data/db", "marker") == ""
        assert mod._db_for_mode("ani:/data/db", "ani") == "ani:/data/db"
        assert mod._db_for_mode("/data/db", "marker") == "/data/db"
        assert mod._db_for_mode("", "marker") == ""

    def test_escalation_forwards_db_only_to_matching_tier(self, tmp_path, monkeypatch):
        mod = _load()
        seen = []

        def fake(contigs, mode, db="", ncbi_metadata=""):
            seen.append((mode, db))
            return (_raw("Unknown"), None) if mode != "sourmash" else (_raw("Salmonella"), None)

        monkeypatch.setattr(mod, "_call_gside", fake)
        out = tmp_path / "species_id.json"
        sys.argv = [
            "gside_species.py",
            "--contigs",
            "c.fasta",
            "--out",
            str(out),
            "--mode",
            "marker",
            "--escalation",
            "--db",
            "sourmash:/data/db",
            "--gtdbtk-ncbi-metadata",
            "bac120_metadata.tsv.gz",
        ]
        assert mod.main() == 0
        assert seen[:4] == [
            ("marker", ""),
            ("ani", ""),
            ("mash", ""),
            ("sourmash", "sourmash:/data/db"),
        ]


class TestNcbiSpeciesExtraction:
    def _raw_with_ncbi(self, mode: str = "gtdbtk") -> dict:
        raw = _raw("Sarcina_perfringens")
        raw["methods"]["gtdbtk"] = {
            "result": {
                "species": "Sarcina_perfringens",
                "ncbi_species": "Clostridium_perfringens",
                "classification": "...g__Sarcina;s__Sarcina perfringens",
            }
        }
        raw["verdict"]["basis"] = ["gtdbtk"]
        return raw

    def test_gtdbtk_payload_uses_ncbi_species(self):
        mod = _load()
        payload = mod._payload_from_raw(self._raw_with_ncbi(), "gtdbtk", [], False)
        assert payload["species"] == "Clostridium_perfringens"
        assert payload["ncbi_species"] == "Clostridium_perfringens"

    def test_all_mode_uses_ncbi_when_gtdbtk_wins(self):
        mod = _load()
        payload = mod._payload_from_raw(self._raw_with_ncbi(), "all", [], True)
        assert payload["species"] == "Clostridium_perfringens"
        assert payload["ncbi_species"] == "Clostridium_perfringens"

    def test_sourmash_payload_keeps_verdict_ncbi_species(self):
        mod = _load()
        raw = _raw("Clostridium_perfringens")
        raw["verdict"]["basis"] = ["sourmash"]
        payload = mod._payload_from_raw(raw, "sourmash", [], False)
        assert payload["species"] == "Clostridium_perfringens"
        assert payload["ncbi_species"] is None

    def test_without_ncbi_falls_back_to_gside_species(self):
        mod = _load()
        raw = _raw("Clostridium_perfringens")
        raw["verdict"]["basis"] = ["gtdbtk"]
        raw["methods"]["gtdbtk"] = {"result": {"species": "Clostridium_perfringens"}}
        payload = mod._payload_from_raw(raw, "gtdbtk", [], False)
        assert payload["species"] == "Clostridium_perfringens"
        assert payload["ncbi_species"] is None

    def test_call_gside_forwards_ncbi_metadata_for_gtdbtk(self, monkeypatch):
        mod = _load()
        seen = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            return type(
                "P",
                (),
                {"stdout": json.dumps(_raw("Sarcina_perfringens")), "returncode": 0, "stderr": ""},
            )()

        monkeypatch.setattr(mod.subprocess, "run", fake_run)
        mod._call_gside("c.fasta", "gtdbtk", ncbi_metadata="bac120_metadata.tsv.gz")
        assert seen["cmd"][-2:] == ["--gtdbtk-ncbi-metadata", "bac120_metadata.tsv.gz"]

    def test_ncbi_metadata_is_not_sent_to_marker(self, monkeypatch):
        mod = _load()
        seen = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            return type(
                "P", (), {"stdout": json.dumps(_raw("Salmonella")), "returncode": 0, "stderr": ""}
            )()

        monkeypatch.setattr(mod.subprocess, "run", fake_run)
        mod._call_gside("c.fasta", "marker", ncbi_metadata="bac120_metadata.tsv.gz")
        assert "--gtdbtk-ncbi-metadata" not in seen["cmd"]


class TestNcbiMetadataRequired:
    @pytest.mark.parametrize("mode", ["gtdbtk", "all"])
    def test_call_gside_rejects_gtdbtk_mode_without_metadata(self, monkeypatch, mode):
        mod = _load()
        called = []
        monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: called.append((a, k)))
        with pytest.raises(ValueError, match="gtdbtk-ncbi-metadata"):
            mod._call_gside("c.fasta", mode)
        assert called == []

    @pytest.mark.parametrize(
        "argv",
        [
            ["--mode", "gtdbtk"],
            ["--mode", "all"],
            ["--mode", "marker", "--escalation", "--mode-max", "all"],
        ],
    )
    def test_main_requires_ncbi_metadata(self, tmp_path, monkeypatch, argv):
        mod = _load()
        called = []
        monkeypatch.setattr(
            mod,
            "_call_gside",
            lambda *a, **k: called.append(a) or (_raw("Salmonella"), None),
        )
        out = tmp_path / "species_id.json"
        sys.argv = ["gside_species.py", "--contigs", "c.fasta", "--out", str(out), *argv]
        with pytest.raises(SystemExit) as exc:
            mod.main()
        assert exc.value.code == 2
        assert called == []
        assert not out.exists()

    def test_escalation_not_reaching_gtdbtk_needs_no_metadata(self, tmp_path, monkeypatch):
        mod = _load()
        monkeypatch.setattr(
            mod,
            "_call_gside",
            lambda *a, **k: (_raw("Salmonella"), None),
        )
        out = tmp_path / "species_id.json"
        sys.argv = [
            "gside_species.py",
            "--contigs",
            "c.fasta",
            "--out",
            str(out),
            "--mode",
            "marker",
            "--escalation",
            "--mode-max",
            "mash",
        ]
        assert mod.main() == 0
        assert json.loads(out.read_text())["species"] == "Salmonella"


class TestMainNcbiExtraction:
    def test_main_writes_ncbi_species(self, tmp_path, monkeypatch):
        mod = _load()
        raw = _raw("Sarcina_perfringens")
        raw["methods"]["gtdbtk"] = {
            "result": {"species": "Sarcina_perfringens", "ncbi_species": "Clostridium_perfringens"}
        }
        raw["verdict"]["basis"] = ["gtdbtk"]
        seen = {}

        def fake(contigs, mode, db="", ncbi_metadata=""):
            seen["ncbi"] = ncbi_metadata
            return raw, None

        monkeypatch.setattr(mod, "_call_gside", fake)
        out = tmp_path / "species_id.json"
        sys.argv = [
            "gside_species.py",
            "--contigs",
            "c.fasta",
            "--out",
            str(out),
            "--mode",
            "gtdbtk",
            "--gtdbtk-ncbi-metadata",
            "bac120_metadata.tsv.gz",
        ]
        assert mod.main() == 0
        payload = json.loads(out.read_text())
        assert seen["ncbi"] == "bac120_metadata.tsv.gz"
        assert payload["species"] == "Clostridium_perfringens"
        assert payload["ncbi_species"] == "Clostridium_perfringens"
        assert payload["attempts"][0]["species"] == "Clostridium_perfringens"
