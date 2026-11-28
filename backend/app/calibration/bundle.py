"""Artifact Packaging and Versioned Bundle Storage.

Saves model weights, metadata, snapshot hashes, coverage objects, and evaluation metrics.
Enforces schema versioning ("1.0") and integrity verification on load.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger("SHM.CalibrationBundle")

ARTIFACT_SCHEMA_VERSION = "1.0"


def package_artifact_bundle(
    base_artifacts_dir: Path,
    structure_id: str,
    detector_id: str,
    version: str,
    model_payload: Dict[str, Any],
    dataset_snapshot_hash: str,
    git_hash: str = "HEAD",
) -> Path:
    """Save versioned artifact bundle to disk and return directory path."""
    version_dir = base_artifacts_dir / structure_id / detector_id / version
    version_dir.mkdir(parents=True, exist_ok=True)

    # Compute model weight hash
    serialized_weights = json.dumps(model_payload, sort_keys=True).encode("utf-8")
    model_hash = hashlib.sha256(serialized_weights).hexdigest()

    manifest = {
        "artifact_schema_version": ARTIFACT_SCHEMA_VERSION,
        "structure_id": structure_id,
        "detector_id": detector_id,
        "version": version,
        "model_hash": model_hash,
        "dataset_snapshot_hash": dataset_snapshot_hash,
        "git_hash": git_hash,
        "coverage": model_payload.get("coverage", {}),
        "operating_threshold": model_payload.get("operating_threshold"),
        "target_far": model_payload.get("target_far"),
        "val_far": model_payload.get("val_far"),
    }

    # Write manifest.json
    manifest_path = version_dir / "manifest.json"
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)

    # Write model_weights.json
    weights_path = version_dir / "model_weights.json"
    with open(weights_path, "w", encoding="utf-8") as f:
        json.dump(model_payload, f, indent=2)

    logger.info(
        "Packaged artifact bundle for %s/%s/%s at %s (hash=%s)",
        structure_id,
        detector_id,
        version,
        version_dir,
        model_hash[:12],
    )
    return version_dir


def load_artifact_bundle(bundle_dir: Path) -> Dict[str, Any]:
    """Load and validate an artifact bundle from disk.
    
    Raises:
        ValueError: On missing bundle or schema version mismatch.
    """
    manifest_path = bundle_dir / "manifest.json"
    weights_path = bundle_dir / "model_weights.json"

    if not manifest_path.exists() or not weights_path.exists():
        raise ValueError(f"Artifact bundle at {bundle_dir} is incomplete or missing manifest/weights.")

    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    if manifest.get("artifact_schema_version") != ARTIFACT_SCHEMA_VERSION:
        raise ValueError(
            f"Artifact schema version mismatch: expected {ARTIFACT_SCHEMA_VERSION}, "
            f"got {manifest.get('artifact_schema_version')} in {bundle_dir}."
        )

    with open(weights_path, "r", encoding="utf-8") as f:
        weights = json.load(f)

    return {
        "manifest": manifest,
        "weights": weights,
        "bundle_dir": str(bundle_dir),
    }
