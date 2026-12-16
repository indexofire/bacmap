"""Submission package history: build, list, load and zip versioned packages."""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from bacmap.research import reporting
from bacmap.research.checklist import ChecklistService
from bacmap.research.models import SubmissionPackageRecord
from bacmap.research.store import ResearchObjectStore


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


class ResearchPackageService:
    """Versioned submission packages under ``research/packages/<study>/<package>``."""

    def __init__(self, home: Path | str) -> None:
        self.home = Path(home)

    def build(
        self, study_id: str, *, actor: str = "web", label: str = ""
    ) -> SubmissionPackageRecord:
        with ResearchObjectStore(self.home) as store:
            try:
                study = store.get_study(study_id)
            except KeyError as exc:
                raise ValueError(f"no such study: {study_id}") from exc
        if study.data_class > 2:
            raise ValueError(
                f"study {study_id} data_class=D{study.data_class} exceeds D2; "
                "submission packages are limited to D0-D2"
            )
        package_id = f"pkg-{uuid4().hex[:12]}"
        target = self.home / "research" / "packages" / study_id / package_id
        checklist_service = ChecklistService(self.home)
        checklist = checklist_service.merged(study_id)
        review = checklist_service.get_review(study_id)
        package = reporting.build_submission_package(
            self.home,
            study_id,
            target,
            checklist=checklist,
            checklist_review=(
                review.model_dump(mode="json") if review is not None else None
            ),
            actor=actor,
        )
        manifest = target / "submission_manifest.json"
        record = SubmissionPackageRecord(
            package_id=package_id,
            study_id=study_id,
            path=str(target),
            created_at=package.generated_at or datetime.now(UTC).isoformat(),
            created_by=actor,
            label=label,
            manifest_sha256=_sha256(manifest),
            n_files=len(package.files),
            blockers=list(package.blockers),
        )
        with ResearchObjectStore(self.home) as store:
            return store.create_package(record)

    def list_packages(
        self, study_id: str, limit: int = 50
    ) -> list[SubmissionPackageRecord]:
        with ResearchObjectStore(self.home) as store:
            return store.list_packages(study_id, limit=limit)

    def get_package(self, package_id: str) -> SubmissionPackageRecord:
        with ResearchObjectStore(self.home) as store:
            try:
                return store.get_package(package_id)
            except KeyError as exc:
                raise ValueError(f"no such submission package: {package_id}") from exc

    def load_manifest(self, record: SubmissionPackageRecord) -> dict[str, Any]:
        path = Path(record.path) / "submission_manifest.json"
        if not path.is_file():
            raise ValueError(f"package manifest missing: {path}")
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"invalid package manifest: {path}")
        return raw

    def zip_path(self, record: SubmissionPackageRecord) -> Path:
        target = Path(record.path)
        # 既有历史投稿包下载时也复核数据级别；D3/D4 Study 不得导出。
        try:
            with ResearchObjectStore(self.home) as store:
                study = store.get_study(record.study_id)
                sessions = store.list_sessions_by_study(record.study_id)
                claims = store.list_claims(record.study_id)
        except KeyError as exc:
            raise ValueError(f"no such study: {record.study_id}") from exc
        if study.data_class > 2:
            raise ValueError(
                f"study {record.study_id} data_class=D{study.data_class} exceeds D2; "
                "submission packages are limited to D0-D2"
            )
        for session in sessions:
            if session.data_class > 2:
                raise ValueError(
                    f"session {session.session_id} data_class=D{session.data_class} "
                    "exceeds D2; submission packages are limited to D0-D2"
                )
        from bacmap.research.store import ResearchStore

        with ResearchStore(self.home) as research:
            for claim in claims:
                linked_session_id = str((claim.evidence or {}).get("session_id") or "")
                if not linked_session_id:
                    continue
                try:
                    linked_session = research.get_session(linked_session_id)
                except KeyError:
                    continue
                if linked_session.data_class > 2:
                    raise ValueError(
                        f"claim {claim.claim_id} references session {linked_session_id} "
                        f"data_class=D{linked_session.data_class} exceeds D2; "
                        "submission packages are limited to D0-D2"
                    )
        archive = target.with_suffix(".zip")
        if not archive.is_file():
            if not target.is_dir():
                raise ValueError(f"package directory missing: {target}")
            shutil.make_archive(str(target), "zip", root_dir=target)
        return archive
