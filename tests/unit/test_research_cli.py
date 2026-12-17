"""CLI 研究对象的端到端冒烟（不启动 DBOS/Web）。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from bacmap.interfaces.cli.main import main


def _run(monkeypatch, capsys, argv: list[str]) -> tuple[int, str, str]:
    monkeypatch.setattr(sys, "argv", ["bacmap", *argv])
    code = 0
    message = ""
    try:
        main()
    except SystemExit as exc:
        if isinstance(exc.code, int):
            code = exc.code
        else:
            code = 1
            message = str(exc.code)
    out, err = capsys.readouterr()
    return code, out, err + message


def test_research_object_lifecycle_via_cli(tmp_path: Path, monkeypatch, capsys):
    home = str(tmp_path)

    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "study", "create", "--question", "KPC vs meropenem",
         "--pathogen", "KPN", "--home", home, "--json"],
    )
    assert code == 0
    study_id = json.loads(out)["study_id"]

    import sqlite3

    from bacmap.store import runs

    wf = tmp_path / "workflows" / "bacmap"
    (wf / "config").mkdir(parents=True, exist_ok=True)
    (wf / "config" / "config.yaml").write_text("threads: 2\n", encoding="utf-8")
    run = runs.create_run(
        "bacmap", wf, ["I1"], db_path=tmp_path / "runs.sqlite", task_id="task-1"
    )
    with sqlite3.connect(tmp_path / "runs.sqlite") as conn:
        conn.execute(
            "UPDATE analysis_runs SET run_id = ? WHERE run_id = ?",
            ("run-1", run.run_id),
        )
    members = tmp_path / "members.json"
    members.write_text(
        json.dumps([{"isolate_id": "I1", "run_id": "run-1"}]), encoding="utf-8"
    )
    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "cohort", "create", "--study", study_id, "--name", "discovery",
         "--members", str(members), "--home", home, "--json"],
    )
    assert code == 0
    cohort_id = json.loads(out)["cohort_id"]

    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "cohort", "freeze", cohort_id, "--home", home, "--json"],
    )
    assert code == 0 and json.loads(out)["status"] == "frozen"

    spec = json.dumps({"run_id": "run-1", "gene": "blaKPC", "test_name": "meropenem"})
    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "plan", "create", "--study", study_id, "--cohort", cohort_id,
         "--spec", spec, "--home", home, "--json"],
    )
    assert code == 0
    plan_id = json.loads(out)["plan_id"]
    updated_spec = json.dumps(
        {"exposures": ["blaNDM"], "outcomes": ["meropenem"]}
    )
    code, out, _ = _run(
        monkeypatch,
        capsys,
        ["research", "plan", "update", plan_id, "--spec", updated_spec,
         "--home", home, "--json"],
    )
    assert code == 0
    assert json.loads(out)["spec"]["exposures"] == ["blaNDM"]
    _run(
        monkeypatch, capsys,
        ["research", "plan", "freeze", plan_id, "--home", home, "--json"],
    )

    from bacmap.research.models import CreateSessionRequest, ResearchProfile
    from bacmap.research.service import ResearchService

    ResearchService(tmp_path).create_session(
        CreateSessionRequest(
            analysis_type="association",
            spec={
                "cohort_id": cohort_id,
                "exposures": ["blaNDM"],
                "outcomes": ["meropenem"],
            },
            profile=ResearchProfile.RESEARCH,
            study_id=study_id,
            cohort_id=cohort_id,
            plan_id=plan_id,
        ),
        actor="t",
    )
    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "experiment", "record", "--plan", plan_id, "--status", "success",
         "--run-id", "run-1", "--outcome", '{"n":16}', "--home", home, "--json"],
    )
    assert code == 0 and json.loads(out)["status"] == "success"

    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "claim", "create", "--study", study_id, "--type", "association",
         "--wording", "blaKPC is associated with meropenem resistance", "--level", "E2",
         "--evidence", '{"run_id":"run-1"}', "--home", home, "--json"],
    )
    assert code == 0
    claim_id = json.loads(out)["claim_id"]
    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "claim", "review", claim_id, "--decision", "approve",
         "--home", home, "--json"],
    )
    assert code == 0 and json.loads(out)["status"] == "approved_for_export"

    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "publication", study_id, "--home", home, "--json"],
    )
    assert code == 0
    report = json.loads(out)
    assert report["ready"] is True, report


def test_cohort_preview_reports_missing_run(tmp_path: Path, monkeypatch, capsys):
    home = str(tmp_path)
    _, out, _ = _run(
        monkeypatch, capsys,
        ["research", "study", "create", "--question", "q", "--home", home, "--json"],
    )
    study_id = json.loads(out)["study_id"]
    members = tmp_path / "members.json"
    members.write_text(
        json.dumps([{"isolate_id": "I1", "run_id": "missing-run"}]), encoding="utf-8"
    )
    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "cohort", "preview", "--study", study_id,
         "--members", str(members), "--home", home],
    )
    assert code == 0
    assert json.loads(out)["missing_runs"] == ["missing-run"]


def test_experiment_deviation_requires_note(tmp_path: Path, monkeypatch, capsys):
    home = str(tmp_path)
    _, out, _ = _run(
        monkeypatch, capsys,
        ["research", "study", "create", "--question", "q", "--home", home, "--json"],
    )
    study_id = json.loads(out)["study_id"]
    members = tmp_path / "members.json"
    members.write_text(json.dumps([{"isolate_id": "I1"}]), encoding="utf-8")
    _, out, _ = _run(
        monkeypatch, capsys,
        ["research", "cohort", "create", "--study", study_id,
         "--members", str(members), "--home", home, "--json"],
    )
    cohort_id = json.loads(out)["cohort_id"]
    _run(monkeypatch, capsys,
         ["research", "cohort", "freeze", cohort_id, "--home", home, "--json"])
    _, out, _ = _run(
        monkeypatch, capsys,
        ["research", "plan", "create", "--study", study_id, "--cohort", cohort_id,
         "--spec", '{"endpoint":"mic"}', "--home", home, "--json"],
    )
    plan_id = json.loads(out)["plan_id"]
    _run(monkeypatch, capsys,
         ["research", "plan", "freeze", plan_id, "--home", home, "--json"])
    code, _, err = _run(
        monkeypatch, capsys,
        ["research", "experiment", "record", "--plan", plan_id, "--status", "deviated",
         "--home", home],
    )
    assert code != 0
    assert "deviation" in err


def test_outbreak_sensitivity_and_explore_cli(tmp_path: Path, monkeypatch, capsys):
    home = str(tmp_path)
    events = tmp_path / "events.json"
    events.write_text(
        json.dumps(
            [
                {"case_id": f"R{i}", "event_date": "2020-01-01", "location": "W",
                 "source": "A", "phenotype": "Resistant"}
                for i in range(6)
            ]
            + [
                {"case_id": f"S{i}", "event_date": "2020-02-01", "location": "W",
                 "source": "B", "phenotype": "Susceptible"}
                for i in range(6)
            ]
        ),
        encoding="utf-8",
    )
    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "outbreak", "--events", str(events), "--min-count", "5",
         "--home", home],
    )
    assert code == 0
    report = json.loads(out)
    assert report["n_events"] == 12
    assert report["n_clusters"] == 2

    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "sensitivity", "--table", "20,2,2,20",
         "--strata", '[["A",10,1,1,10],["B",10,1,1,10]]', "--home", home],
    )
    assert code == 0
    assert json.loads(out)["adjusted"]["method"] == "Mantel-Haenszel"

    cases = tmp_path / "cases.json"
    cases.write_text(
        json.dumps([{"exposure": "KPC", "outcome": "meropenem",
                     "table": [20, 2, 2, 20]}]), encoding="utf-8"
    )
    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "explore", "--study", "study-cli", "--cases", str(cases),
         "--min-n", "10", "--home", home],
    )
    assert code == 0
    explore = json.loads(out)
    assert explore["role"] == "screening"
    assert explore["candidates"][0]["exposure"] == "KPC"


def test_research_figure_recipes_cli(monkeypatch, capsys):
    code, out, _ = _run(
        monkeypatch, capsys, ["research", "figure", "recipes", "--json"]
    )
    assert code == 0
    ids = {item["recipe_id"] for item in json.loads(out)}
    assert {"association_bar", "tree_rectangular", "custom"} <= ids


def test_research_figure_runtimes_cli(monkeypatch, capsys):
    code, out, _ = _run(
        monkeypatch, capsys, ["research", "figure", "runtimes", "--json"]
    )
    assert code == 0
    items = {item["recipe_id"]: item for item in json.loads(out)}
    assert items["association_bar"]["available"] is True
    assert items["tree_rectangular"]["runtime"]["kind"] == "container"


def test_research_package_cli(tmp_path: Path, monkeypatch, capsys):
    home = str(tmp_path)
    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "study", "create", "--question", "q", "--home", home, "--json"],
    )
    assert code == 0
    study_id = json.loads(out)["study_id"]
    outdir = tmp_path / "package"
    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "package", study_id, "--out", str(outdir),
         "--home", home, "--json"],
    )
    assert code == 0
    payload = json.loads(out)
    assert payload["schema"] == "bacmap.submission_package/1"
    assert (outdir / "submission_manifest.json").is_file()


def test_research_stats_logistic_cli(tmp_path: Path, monkeypatch, capsys):
    table = tmp_path / "cohort.csv"
    rows = ["dose,outcome"]
    values = [0, 0, 0, 1, 0, 1, 0, 1, 1, 1, 0, 1, 1, 1, 1, 1, 1, 1, 1, 1]
    for index, outcome in enumerate(values):
        rows.append(f"{index - 5},{outcome}")
    table.write_text("\n".join(rows) + "\n", encoding="utf-8")
    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "stats", "logistic", "--data", str(table),
         "--outcome", "outcome", "--predictors", "dose", "--json"],
    )
    assert code == 0
    payload = json.loads(out)
    assert payload["schema"] == "bacmap.logistic_regression/1"
    assert payload["result"]["converged"] is True


def _seed_home(tmp_path: Path) -> str:
    """Seed a minimal home so `research create` can compute a real stat."""
    import sqlite3

    from bacmap.store import runs as runs_store
    from bacmap.store.genome_object_service import ensure_gom_schema
    from bacmap.store.lab_results import LabResultService

    home = tmp_path
    wf = home / "workflows" / "bacmap" / "config"
    wf.mkdir(parents=True)
    (wf / "config.yaml").write_text("threads: 2\niqu_tree_seed: 42\n")
    run = runs_store.create_run(
        "bacmap", home / "workflows" / "bacmap", [f"S{i}" for i in range(12)],
        db_path=home / "runs.sqlite", task_id="task-1",
    )
    with sqlite3.connect(home / "runs.sqlite") as conn:
        conn.execute(
            "UPDATE analysis_runs SET run_id = ? WHERE run_id = ?", ("run-1", run.run_id)
        )
    ensure_gom_schema(home / "gom.sqlite")
    with sqlite3.connect(home / "gom.sqlite") as conn:
        for sid in [f"S{i}" for i in range(5)]:
            conn.execute(
                "INSERT INTO strain_amr_genes (strain_id, gene_name, database)"
                " VALUES (?,?,?)",
                (sid, "blaKPC-33", "card"),
            )
    with LabResultService(home / "data" / "bacmap.sqlite") as svc:
        for sid in [f"S{i}" for i in range(4)]:
            svc.add(sid, "mic", "meropenem", "0.25", interpretation="R")
        for sid in [f"S{i}" for i in range(4, 12)]:
            svc.add(sid, "mic", "meropenem", "0.25", interpretation="S")
    return str(home)


def test_research_figure_render_cli(tmp_path: Path, monkeypatch, capsys):
    home = _seed_home(tmp_path)
    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "create", "--run-id", "run-1", "--gene", "blaKPC-33",
         "--test-name", "meropenem", "--home", home, "--json"],
    )
    assert code == 0
    session_id = json.loads(out)["session"]["session_id"]

    for recipe in ("forest", "strobe_flow", "association_bar"):
        code, out, _ = _run(
            monkeypatch, capsys,
            ["research", "figure", "render", session_id, "--recipe", recipe,
             "--home", home, "--json"],
        )
        assert code == 0
        payload = json.loads(out)
        assert payload["recipe_id"] == recipe
        assert (tmp_path / "research" / session_id / f"figure_{recipe}.svg").is_file()

    code, _, err = _run(
        monkeypatch, capsys,
        ["research", "figure", "render", session_id, "--recipe", "volcano",
         "--home", home, "--json"],
    )
    assert code != 0
    assert "planned" in err


def test_research_stats_power_cli(monkeypatch, capsys):
    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "stats", "power", "--p1", "0.65", "--p2", "0.45", "--json"],
    )
    assert code == 0
    plan = json.loads(out)
    assert plan["schema"] == "bacmap.power_two_proportions/1"
    assert plan["n1"] == plan["n2"] and plan["n1"] > 0

    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "stats", "power", "--p1", "0.65", "--p2", "0.45",
         "--n1", "130", "--n2", "130", "--json"],
    )
    assert code == 0
    assert json.loads(out)["power"] >= 0.80

    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "stats", "power", "--baseline", "0.2", "--odds", "4", "--json"],
    )
    assert code == 0
    assert json.loads(out)["p1"] == 0.5

    code, _, err = _run(
        monkeypatch, capsys,
        ["research", "stats", "power", "--p1", "0.5", "--p2", "0.5", "--json"],
    )
    assert code != 0 and "nothing to detect" in err


def test_research_stats_validate_cli(tmp_path: Path, monkeypatch, capsys):
    home = _seed_home(tmp_path)
    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "create", "--run-id", "run-1", "--gene", "blaKPC-33",
         "--test-name", "meropenem", "--home", home, "--json"],
    )
    assert code == 0
    first = json.loads(out)["session"]["session_id"]

    # 第二个 run：同向但更弱的关联，用作验证队列
    import sqlite3

    from bacmap.store import runs as runs_store
    from bacmap.store.lab_results import LabResultService

    strains = [f"T{i}" for i in range(12)]
    run = runs_store.create_run(
        "bacmap", tmp_path / "workflows" / "bacmap", strains,
        db_path=tmp_path / "runs.sqlite", task_id="task-2",
    )
    with sqlite3.connect(tmp_path / "runs.sqlite") as conn:
        conn.execute(
            "UPDATE analysis_runs SET run_id = ? WHERE run_id = ?", ("run-2", run.run_id)
        )
    with sqlite3.connect(tmp_path / "gom.sqlite") as conn:
        for sid in strains[:3]:
            conn.execute(
                "INSERT INTO strain_amr_genes (strain_id, gene_name, database)"
                " VALUES (?,?,?)",
                (sid, "blaKPC-33", "card"),
            )
    with LabResultService(tmp_path / "data" / "bacmap.sqlite") as svc:
        for sid in strains[:3]:
            svc.add(sid, "mic", "meropenem", "0.25", interpretation="R")
        for sid in strains[3:]:
            svc.add(sid, "mic", "meropenem", "0.25", interpretation="S")

    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "create", "--run-id", "run-2", "--gene", "blaKPC-33",
         "--test-name", "meropenem", "--home", home, "--json"],
    )
    assert code == 0
    second = json.loads(out)["session"]["session_id"]

    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "stats", "validate", "--derivation", first,
         "--validation", second, "--home", home, "--json"],
    )
    assert code == 0
    payload = json.loads(out)
    assert payload["schema"] == "bacmap.external_validation/1"
    assert len(payload["cohorts"]) == 2
    assert "consistent" in payload

    code, _, err = _run(
        monkeypatch, capsys,
        ["research", "stats", "validate", "--derivation", first,
         "--validation", "rs-nope", "--home", home, "--json"],
    )
    assert code != 0 and "not_found" in err


def test_research_figure_template_cli(tmp_path: Path, monkeypatch, capsys):
    target = tmp_path / "figure_script.py"
    code, out, _ = _run(
        monkeypatch, capsys,
        ["research", "figure", "template", "--output", str(target), "--json"],
    )
    assert code == 0
    assert json.loads(out)["path"] == str(target)
    content = target.read_text(encoding="utf-8")
    assert "bacmap.figure_spec/1" in content

    code, out, _ = _run(monkeypatch, capsys, ["research", "figure", "template"])
    assert code == 0
    assert "matplotlib" in out


def test_hotspot_and_queryer_cli(
    tmp_path: Path, monkeypatch, capsys, seed_research_home
):
    seed_research_home(
        tmp_path,
        strains=[
            {
                "strain_id": "S1",
                "species": "Klebsiella pneumoniae",
                "mlst_st": "ST11",
                "amr_genes": [{"gene": "blaNDM-1"}],
                "analysis_date": "2026-01-01",
            }
        ],
    )
    home = str(tmp_path)

    code, out, _ = _run(
        monkeypatch,
        capsys,
        [
            "research",
            "hotspot",
            "create",
            "--title",
            "碳青霉烯",
            "--question",
            "新组合？",
            "--tags",
            "AMR,KPN",
            "--home",
            home,
            "--json",
        ],
    )
    assert code == 0
    hotspot_id = json.loads(out)["hotspot_id"]

    dsl = json.dumps(
        {"all": [{"field": "amr_gene", "op": "contains_any", "value": ["blaNDM"]}]}
    )
    code, out, _ = _run(
        monkeypatch,
        capsys,
        [
            "research",
            "queryer",
            "add",
            hotspot_id,
            "--name",
            "NDM",
            "--dsl",
            dsl,
            "--home",
            home,
            "--json",
        ],
    )
    assert code == 0, out
    queryer = json.loads(out)
    assert queryer["match_count"] == 1
    queryer_id = queryer["queryer_id"]

    code, out, _ = _run(
        monkeypatch, capsys, ["research", "queryer", "ls", hotspot_id, "--home", home, "--json"]
    )
    assert code == 0
    assert [item["queryer_id"] for item in json.loads(out)] == [queryer_id]

    code, out, _ = _run(
        monkeypatch, capsys, ["research", "hotspot", "show", hotspot_id, "--home", home, "--json"]
    )
    assert code == 0
    detail = json.loads(out)
    assert detail["match_total"] == 1

    code, out, _ = _run(
        monkeypatch,
        capsys,
        [
            "research",
            "hotspot",
            "seen",
            hotspot_id,
            "--by",
            "alice",
            "--home",
            home,
            "--json",
        ],
    )
    assert code == 0
    assert json.loads(out)["updated"] == 1
    _, out, _ = _run(
        monkeypatch,
        capsys,
        ["research", "hotspot", "show", hotspot_id, "--by", "alice", "--home", home, "--json"],
    )
    assert json.loads(out)["hotspot"]["unread_count"] == 0
    _, out, _ = _run(
        monkeypatch,
        capsys,
        ["research", "hotspot", "show", hotspot_id, "--by", "bob", "--home", home, "--json"],
    )
    assert json.loads(out)["hotspot"]["unread_count"] == 1

    code, out, _ = _run(
        monkeypatch,
        capsys,
        ["research", "hotspot", "mining", hotspot_id, "--home", home, "--json"],
    )
    assert code == 0
    mining = json.loads(out)
    assert mining["n_matches"] == 1
    assert mining["genes"]["distribution"][0]["name"] == "blaNDM-1"

    report_path = tmp_path / "report.md"
    code, out, _ = _run(
        monkeypatch,
        capsys,
        [
            "research",
            "hotspot",
            "report",
            hotspot_id,
            "--out",
            str(report_path),
            "--home",
            home,
            "--json",
        ],
    )
    assert code == 0, out
    report = json.loads(out)
    assert report["report_id"].startswith("hreport-")
    assert report_path.is_file()
    assert "研究热点报告" in report_path.read_text(encoding="utf-8")

    code, out, _ = _run(
        monkeypatch,
        capsys,
        ["research", "hotspot", "reports", hotspot_id, "--home", home, "--json"],
    )
    assert code == 0
    assert [item["report_id"] for item in json.loads(out)] == [report["report_id"]]

    code, out, _ = _run(
        monkeypatch,
        capsys,
        ["research", "hotspot", "promote", hotspot_id, "--home", home, "--json"],
    )
    assert code == 0
    promoted = json.loads(out)
    assert promoted["study"]["study_id"]
    assert promoted["cohort"]["cohort_id"]
    assert promoted["plan"]["plan_id"]

    code, out, _ = _run(
        monkeypatch,
        capsys,
        [
            "research",
            "hotspot",
            "claim",
            hotspot_id,
            "--study",
            promoted["study"]["study_id"],
            "--wording",
            "NDM enrichment observed",
            "--home",
            home,
            "--json",
        ],
    )
    assert code == 0, out
    claim = json.loads(out)
    assert claim["status"] == "proposed"
    assert claim["evidence"]["report_id"] == report["report_id"]

    code, out, _ = _run(
        monkeypatch,
        capsys,
        ["research", "queryer", "update", queryer_id, "--inactive", "--home", home, "--json"],
    )
    assert code == 0
    assert json.loads(out)["active"] is False

    code, out, _ = _run(
        monkeypatch,
        capsys,
        ["research", "queryer", "delete", queryer_id, "--home", home, "--json"],
    )
    assert code == 0
    assert json.loads(out)["ok"] is True


def test_claim_from_session_cli(
    tmp_path: Path, monkeypatch, capsys, association_session_home
):
    session_id = association_session_home.session_id
    from bacmap.research.service import ResearchService

    ResearchService(tmp_path).review_session(session_id, actor="t")
    code, out, _ = _run(
        monkeypatch,
        capsys,
        [
            "research",
            "claim",
            "from-session",
            session_id,
            "--wording",
            "NDM associated with meropenem",
            "--home",
            str(tmp_path),
            "--json",
        ],
    )
    assert code == 0, out
    claim = json.loads(out)
    assert claim["status"] == "proposed"
    assert claim["evidence"]["session_id"] == session_id

    code, out, _ = _run(
        monkeypatch,
        capsys,
        ["research", "claim", "show", claim["claim_id"], "--home", str(tmp_path), "--json"],
    )
    assert code == 0
    context = json.loads(out)
    assert context["claim"]["claim_id"] == claim["claim_id"]
    assert context["session"]["session"]["session_id"] == session_id

    export_path = tmp_path / "claim-evidence.md"
    code, out, _ = _run(
        monkeypatch,
        capsys,
        [
            "research",
            "claim",
            "export",
            claim["claim_id"],
            "--out",
            str(export_path),
            "--home",
            str(tmp_path),
            "--json",
        ],
    )
    assert code == 0, out
    exported = json.loads(out)
    assert export_path.is_file()
    assert "# Claim 证据导出" in export_path.read_text(encoding="utf-8")
    code, out, _ = _run(
        monkeypatch,
        capsys,
        [
            "research",
            "claim",
            "exports",
            claim["claim_id"],
            "--home",
            str(tmp_path),
            "--json",
        ],
    )
    assert code == 0
    assert json.loads(out)[0]["export_id"] == exported["export_id"]


def test_reference_cli(tmp_path: Path, monkeypatch, capsys):
    from bacmap.research.service import ResearchObjectService

    objects = ResearchObjectService(tmp_path)
    study = objects.create_study("refs", actor="t")
    claim = objects.create_claim(
        study.study_id, "observation", "NDM observed", "E0", {}, "t"
    )
    code, out, _ = _run(
        monkeypatch,
        capsys,
        [
            "research",
            "reference",
            "add",
            "--title",
            "NDM surveillance",
            "--doi",
            "10.1000/cli",
            "--home",
            str(tmp_path),
            "--json",
        ],
    )
    assert code == 0, out
    reference = json.loads(out)
    code, out, _ = _run(
        monkeypatch,
        capsys,
        ["research", "reference", "ls", "--q", "NDM", "--home", str(tmp_path), "--json"],
    )
    assert code == 0
    assert json.loads(out)[0]["reference_id"] == reference["reference_id"]

    code, out, _ = _run(
        monkeypatch,
        capsys,
        [
            "research",
            "reference",
            "link",
            claim.claim_id,
            reference["reference_id"],
            "--home",
            str(tmp_path),
            "--json",
        ],
    )
    assert code == 0
    assert json.loads(out)["role"] == "supporting"
    code, out, _ = _run(
        monkeypatch,
        capsys,
        [
            "research",
            "reference",
            "for-claim",
            claim.claim_id,
            "--home",
            str(tmp_path),
            "--json",
        ],
    )
    assert code == 0
    assert json.loads(out)[0]["reference_id"] == reference["reference_id"]

    export_path = tmp_path / "references.bib"
    code, out, _ = _run(
        monkeypatch,
        capsys,
        [
            "research",
            "reference",
            "export",
            "--claim",
            claim.claim_id,
            "--format",
            "bibtex",
            "--out",
            str(export_path),
            "--home",
            str(tmp_path),
            "--json",
        ],
    )
    assert code == 0, out
    assert export_path.is_file()
    assert "@article{" in export_path.read_text(encoding="utf-8")
    code, out, _ = _run(
        monkeypatch,
        capsys,
        ["research", "reference", "export", "--format", "ris", "--home", str(tmp_path), "--json"],
    )
    assert code == 0
    assert "TY  - JOUR" in json.loads(out)["text"]
    code, out, _ = _run(
        monkeypatch,
        capsys,
        [
            "research",
            "reference",
            "import",
            "--text",
            "TY  - JOUR\nTI  - CLI import\nDO  - 10.1000/cli-import\nER  -\n",
            "--home",
            str(tmp_path),
            "--json",
        ],
    )
    assert code == 0, out
    assert json.loads(out)["imported"] == 1


def test_reference_lookup_cli(tmp_path: Path, monkeypatch, capsys):
    import bacmap.research.reference_lookup as lookup_mod

    monkeypatch.setenv("BACMAP_LITERATURE_ONLINE", "1")

    def fake_fetch(url: str, timeout: float):
        return {
            "message": {
                "title": ["CLI lookup title"],
                "author": [{"family": "Li", "given": "Ming"}],
                "container-title": ["Lancet"],
                "issued": {"date-parts": [[2024]]},
                "DOI": "10.1000/cli-lookup",
            }
        }

    monkeypatch.setattr(lookup_mod, "_http_json", fake_fetch)
    code, out, _ = _run(
        monkeypatch,
        capsys,
        [
            "research",
            "reference",
            "lookup",
            "--doi",
            "10.1000/cli-lookup",
            "--home",
            str(tmp_path),
            "--json",
        ],
    )
    assert code == 0, out
    payload = json.loads(out)
    assert payload["title"] == "CLI lookup title"
    assert payload["source"] == "crossref"
