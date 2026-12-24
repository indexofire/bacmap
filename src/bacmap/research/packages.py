"""Submission package history: build, list, load and zip versioned packages."""

from __future__ import annotations

import hashlib
import json
import os
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from bacmap.research import reporting
from bacmap.research.checklist import ChecklistService
from bacmap.research.claims import validate_study_export_allowed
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
        validate_study_export_allowed(self.home, study_id)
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

    def _package_dir(self, record: SubmissionPackageRecord) -> Path:
        root = (self.home / "research" / "packages" / record.study_id).resolve()
        try:
            target = Path(record.path).expanduser().resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError(f"invalid package path: {record.path}") from exc
        if target != root and root not in target.parents:
            raise ValueError(
                f"package path {record.path} is outside the packages root"
            )
        if not target.is_dir():
            raise ValueError(f"package directory missing: {target}")
        return target

    @staticmethod
    def _verify_manifest_file_entry(
        target_resolved: Path, manifest_path: Path, entry: Any
    ) -> None:
        if not isinstance(entry, dict):
            raise ValueError(f"invalid package manifest file entry: {manifest_path}")
        raw_path = str(entry.get("path") or "")
        if not raw_path:
            raise ValueError(f"package file path missing in manifest: {manifest_path}")
        raw_file = Path(raw_path).expanduser()
        if raw_file.is_symlink():
            raise ValueError(f"package file cannot be a symlink: {raw_path}")
        file_path = raw_file.resolve()
        if not file_path.is_relative_to(target_resolved):
            raise ValueError(
                f"package file path {raw_path} is outside package directory"
            )
        rel = file_path.relative_to(target_resolved)
        cursor = target_resolved
        for part in rel.parts:
            cursor = cursor / part
            if cursor.is_symlink():
                raise ValueError(f"package file path traverses symlink: {raw_path}")
        if not file_path.is_file():
            raise ValueError(f"package file missing: {raw_path}")
        expected = str(entry.get("sha256") or "")
        digest = _sha256(file_path)
        if digest != expected:
            raise ValueError(
                f"package file sha256 mismatch for {raw_path}: "
                f"manifest {expected} actual {digest}"
            )

    def load_manifest(self, record: SubmissionPackageRecord) -> dict[str, Any]:
        target = self._package_dir(record)
        target_resolved = target.resolve()
        path = target / "submission_manifest.json"
        if path.is_symlink():
            raise ValueError(f"package manifest cannot be a symlink: {path}")
        try:
            resolved_manifest = path.resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"invalid package manifest path: {path}") from exc
        if not resolved_manifest.is_relative_to(target_resolved):
            raise ValueError(
                f"package manifest path {path} is outside package directory"
            )
        if not resolved_manifest.is_file():
            raise ValueError(f"package manifest missing: {path}")
        raw_bytes = resolved_manifest.read_bytes()
        actual = hashlib.sha256(raw_bytes).hexdigest()
        if actual != record.manifest_sha256:
            raise ValueError(
                f"package manifest sha256 mismatch for {record.package_id}: "
                f"recorded {record.manifest_sha256} actual {actual}"
            )
        raw = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"invalid package manifest: {path}")
        if str(raw.get("study_id") or "") != record.study_id:
            raise ValueError(
                f"package manifest study_id {raw.get('study_id')} does not match "
                f"{record.study_id}"
            )
        files = raw.get("files")
        if not isinstance(files, list):
            raise ValueError(f"invalid package manifest files list: {path}")
        for entry in files:
            self._verify_manifest_file_entry(target_resolved, path, entry)
        return raw

    def zip_path(self, record: SubmissionPackageRecord) -> Path:
        # 历史投稿包下载时也复核数据级别与全量 Claim 证据；D3/D4 不得导出。
        validate_study_export_allowed(self.home, record.study_id)
        manifest = self.load_manifest(record)
        target = self._package_dir(record)
        target_resolved = target.resolve()
        archive = target.with_suffix(".zip")
        tmp_zip = target.parent / f".{target.name}.{uuid4().hex}.tmp.zip"
        try:
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                manifest_path = target_resolved / "submission_manifest.json"
                if manifest_path.is_symlink():
                    raise ValueError(f"package manifest cannot be a symlink: {manifest_path}")
                zf.write(manifest_path, arcname="submission_manifest.json")
                seen_arcs: set[str] = {"submission_manifest.json"}
                for entry in manifest.get("files") or []:
                    file_path = Path(str(entry["path"])).expanduser().resolve()
                    arcname = file_path.relative_to(target_resolved).as_posix()
                    if arcname in seen_arcs:
                        continue
                    seen_arcs.add(arcname)
                    zf.write(file_path, arcname=arcname)
            os.replace(tmp_zip, archive)
        except BaseException:
            tmp_zip.unlink(missing_ok=True)
            raise
        return archive
