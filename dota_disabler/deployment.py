"""Manifest-owned VPK deployment, status, migration, and cleanup."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from .constants import (
    DEFAULT_LANGUAGE,
    ITEMS_SCHEMA_RESOURCE,
    LEGACY_LANGUAGE,
    MARKER_FILENAME,
    MARKER_KIND,
    MODEL_CATEGORIES,
    RECOGNIZED_LANGUAGES,
    RESOURCE_MODEL,
    RESOURCE_PARTICLE,
    SUPPORTED_CATEGORIES,
    VPK_ARCHIVE_CANDIDATES,
    VPK_DEPLOYMENT_MODE,
)
from .domain import CleanResult, Plan, ProgressCallback, ProgressUpdateCallback
from .errors import GeneratorError, UnsafeOutputError
from .model_patcher import (
    bridge_model_particle,
    compose_models,
    offset_model_attachments,
    patch_model_material_groups_batch,
)
from .paths import copy_staged_file, display_path, extended_length_path, path_under
from .progress import DEPLOYMENT_PHASE_WEIGHTS, WeightedProgress
from .reporting import write_json
from .resources import (
    compiled_model_path,
    compiled_override_path,
    compiled_particle_path,
    is_safe_resource_path,
)
from .version import VERSION
from .versioning import (
    capture_dota_version,
    compare_dota_versions,
    dota_interface_language,
    dota_operation_lock,
    find_dota_install,
    normalize_dota_interface_language,
)
from .vpk import (
    pack_vpk,
    stage_core_language_support,
    stage_hero_demo_language_support,
    stage_language_support,
)


_HERO_DEMO_ADDON = "hero_demo"


def addon_language_support_relative(language: str) -> str:
    return (
        f"dota_{language}_addons/{_HERO_DEMO_ADDON}/resource/"
        f"addon_{language}.txt"
    )


def marker_addon_support_files(marker: dict, output_root: Path) -> list[dict[str, str]]:
    entries = marker.get("addon_support_files", [])
    if not isinstance(entries, list):
        raise UnsafeOutputError(
            f"Invalid add-on language-support list in marker: {output_root / MARKER_FILENAME}"
        )
    language = marker.get("language")
    if entries and (
        not isinstance(language, str) or language not in RECOGNIZED_LANGUAGES
    ):
        raise UnsafeOutputError(
            f"Invalid add-on language in marker: {output_root / MARKER_FILENAME}"
        )
    if entries and output_root.name.casefold() != f"dota_{language}".casefold():
        raise UnsafeOutputError(
            f"Add-on language does not match the owned output root: {output_root / MARKER_FILENAME}"
        )
    expected = addon_language_support_relative(language) if entries else None
    validated: list[dict[str, str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise UnsafeOutputError(
                f"Invalid add-on language-support entry in marker: {output_root / MARKER_FILENAME}"
            )
        relative = entry.get("path")
        checksum = entry.get("sha256")
        if (
            relative != expected
            or not isinstance(checksum, str)
            or not re.fullmatch(r"[0-9a-f]{64}", checksum)
        ):
            raise UnsafeOutputError(
                f"Invalid add-on language-support entry in marker: {output_root / MARKER_FILENAME}"
            )
        path_under(output_root.parent, relative)
        validated.append({"path": relative, "sha256": checksum})
    if len(validated) > 1:
        raise UnsafeOutputError(
            f"Invalid add-on language-support list in marker: {output_root / MARKER_FILENAME}"
        )
    return validated


def read_marker(output_root: Path, *, allow_shared_directory: bool = False) -> Optional[dict]:
    if not output_root.exists():
        return None
    marker_path = output_root / MARKER_FILENAME
    if not marker_path.is_file():
        if not allow_shared_directory and any(output_root.iterdir()):
            raise UnsafeOutputError(
                f"Refusing to modify non-empty directory without {MARKER_FILENAME}: {output_root}"
            )
        return None
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise UnsafeOutputError(f"Could not validate generator marker: {marker_path}") from exc
    files = marker.get("files")
    if (
        marker.get("kind") != MARKER_KIND
        or not isinstance(files, list)
        or not all(isinstance(item, str) for item in files)
    ):
        raise UnsafeOutputError(f"Invalid generator marker: {marker_path}")
    if marker.get("deployment_mode") == VPK_DEPLOYMENT_MODE:
        if len(files) != 1 or files[0] not in VPK_ARCHIVE_CANDIDATES:
            raise UnsafeOutputError(f"Invalid owned VPK entry in marker: {marker_path}")
        path_under(output_root, files[0])
        resources = marker.get("resources")
        if not isinstance(resources, list) or not all(
            isinstance(item, str) for item in resources
        ):
            raise UnsafeOutputError(f"Invalid VPK resource list in marker: {marker_path}")
        for relative in resources:
            try:
                normalized = compiled_override_path(relative)
            except ValueError as exc:
                raise UnsafeOutputError(
                    f"Invalid VPK resource in marker: {relative!r}"
                ) from exc
            if relative != normalized:
                raise UnsafeOutputError(
                    f"Non-canonical VPK resource in marker: {relative!r}"
                )
        support_resources = marker.get("support_resources", [])
        if (
            not isinstance(support_resources, list)
            or not all(
                isinstance(item, str)
                and is_safe_resource_path(item)
                and bool(re.search(r"_[a-z]+\.(?:txt|vtt)$", item))
                for item in support_resources
            )
        ):
            raise UnsafeOutputError(
                f"Invalid language-support resource list in marker: {marker_path}"
            )
        schema_resources = marker.get("schema_resources", [])
        if schema_resources not in ([], [ITEMS_SCHEMA_RESOURCE]):
            raise UnsafeOutputError(f"Invalid schema resource list in marker: {marker_path}")
        archive_sha256 = marker.get("archive_sha256")
        if not isinstance(archive_sha256, str) or not re.fullmatch(
            r"[0-9a-f]{64}", archive_sha256
        ):
            raise UnsafeOutputError(f"Invalid VPK checksum in marker: {marker_path}")
        marker_addon_support_files(marker, output_root)
    else:
        for relative in files:
            try:
                normalized = compiled_model_path(relative)
            except ValueError as exc:
                raise UnsafeOutputError(
                    f"Invalid generated file in marker: {relative!r}"
                ) from exc
            if relative != normalized:
                raise UnsafeOutputError(
                    f"Non-canonical generated file in marker: {relative!r}"
                )
            path_under(output_root, relative)
    return marker


def choose_vpk_archive_name(output_root: Path, marker: Optional[dict]) -> str:
    if marker and marker.get("deployment_mode") == VPK_DEPLOYMENT_MODE:
        current = marker["files"][0]
        if current in VPK_ARCHIVE_CANDIDATES:
            return current
    for candidate in VPK_ARCHIVE_CANDIDATES:
        if not (output_root / candidate).exists():
            return candidate
    raise UnsafeOutputError(
        f"No free owned VPK slot is available under {output_root}; "
        "the tool will not overwrite pak90 through pak98."
    )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def marker_enabled_categories(marker: dict) -> set[str]:
    recorded = marker.get("enabled_categories")
    if (
        isinstance(recorded, list)
        and all(isinstance(category, str) for category in recorded)
        and set(recorded).issubset(SUPPORTED_CATEGORIES)
    ):
        return set(recorded)
    # Markers written before category tracking represented the original all-model build.
    return set(MODEL_CATEGORIES)


def validate_category_transition(
    marker: Optional[dict],
    enabled_categories: Iterable[str],
    *,
    clean_first: bool,
) -> None:
    if marker is None or clean_first:
        return
    if marker.get("deployment_mode") == VPK_DEPLOYMENT_MODE:
        # A VPK is replaced as one archive, so unselected categories cannot be
        # retained accidentally even when the compatibility flag is supplied.
        return
    previous_categories = marker_enabled_categories(marker)
    selected_categories = set(enabled_categories)
    disabled_but_retained = previous_categories.difference(selected_categories)
    if disabled_but_retained:
        raise GeneratorError(
            "--no-clean-first cannot disable replacement categories because their old files would remain active. "
            "Run with --clean-first when changing to a smaller category selection."
        )


def remove_tracked_files(output_root: Path, files: Iterable[str]) -> None:
    parents: set[Path] = set()
    for relative in files:
        target = path_under(output_root, relative)
        if target.exists() and not target.is_file():
            raise UnsafeOutputError(
                f"Expected a generated file but found another file type: {target}"
            )
        if target.is_file():
            target.unlink()
        parent = target.parent
        while parent != output_root and output_root in parent.parents:
            parents.add(parent)
            parent = parent.parent
    for directory in sorted(
        parents,
        key=lambda candidate: len(candidate.parts),
        reverse=True,
    ):
        try:
            directory.rmdir()
        except OSError:
            pass


def _prune_empty_parents(target: Path, root: Path) -> None:
    parent = target.parent
    while parent != root and root in parent.parents:
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent


def addon_language_support_valid(marker: dict, output_root: Path) -> bool:
    for entry in marker_addon_support_files(marker, output_root):
        target = path_under(output_root.parent, entry["path"])
        if not target.is_file() or sha256_file(target) != entry["sha256"]:
            return False
    return True


def deploy_overrides(
    plan: Plan,
    cache: Path,
    output_root: Path,
    work: Path,
    *,
    extractor: Path,
    model_patcher: Optional[Path] = None,
    game_pak: Optional[Path] = None,
    dota_root: Optional[Path] = None,
    items_schema: Optional[Path] = None,
    clean_first: bool,
    allow_missing: bool,
    language: str,
    interface_language: str = "english",
    dota_version: Optional[dict] = None,
    generated_at_utc: Optional[str] = None,
    enabled_categories: Optional[Iterable[str]] = None,
    progress: ProgressCallback = print,
    progress_update: Optional[ProgressUpdateCallback] = None,
) -> tuple[int, list[dict]]:
    # ``items_schema`` remains in the API for compatibility with pre-0.7 callers;
    # current Dota ignores a recognized-language economy-schema overlay.
    del items_schema
    # Staged and extracted resource paths can exceed Windows MAX_PATH.
    cache = extended_length_path(cache)
    work = extended_length_path(work)
    interface_language = normalize_dota_interface_language(interface_language)
    selected_categories = (
        set(enabled_categories)
        if enabled_categories is not None
        else (
            {mapping.category for mapping in plan.mappings}
            | {
                composition.category
                for composition in plan.model_compositions
            }
            | {
                adjustment.category
                for adjustment in plan.model_attachment_offsets
            }
            | {
                bridge.category
                for bridge in plan.model_particle_bridges
            }
        )
    )
    deployment_progress = WeightedProgress(progress_update, DEPLOYMENT_PHASE_WEIGHTS)
    deployment_progress.begin("staging", "Preparing override files")

    staging = work / "staging" / language
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)

    skin_patch_mappings = [
        mapping
        for mapping in plan.mappings
        if mapping.resource_type == RESOURCE_MODEL
        and (mapping.required_material_groups > 1 or mapping.restore_bodygroups)
    ]
    if (
        skin_patch_mappings
        or plan.model_compositions
        or plan.model_attachment_offsets
        or plan.model_particle_bridges
    ) and model_patcher is None:
        if (
            plan.model_compositions
            or plan.model_attachment_offsets
            or plan.model_particle_bridges
        ):
            raise GeneratorError(
                "Reviewed model transformations require the bundled model helper, but it "
                "was not found. The Dota directory was not modified."
            )
        raise GeneratorError(
            "Skin-sensitive replacements require the bundled model skin patcher, but it "
            "was not found. The Dota directory was not modified."
        )

    missing: list[dict] = []
    missing_keys: set[tuple[str, str, str]] = set()
    staged_files: list[str] = []
    patch_jobs: list[tuple[Path, Path, int, tuple[str, ...]]] = []
    composition_jobs: list[
        tuple[
            Path,
            Path,
            tuple[tuple[Path, str], ...],
            Path,
            str,
            int,
            str,
        ]
    ] = []
    attachment_offset_jobs: list[
        tuple[Path, Path, str, tuple[str, ...], tuple[float, float, float]]
    ] = []
    particle_bridge_jobs: list[
        tuple[Path, Path, Path, str, str, str, int]
    ] = []
    ready_composition_targets: set[str] = set()
    ready_attachment_offset_targets: set[str] = set()
    ready_particle_bridge_targets: set[str] = set()

    def record_missing(
        source: str,
        target: str,
        reason: str,
        resource_type: str,
        item_id: Optional[str],
        *,
        composition_role: Optional[str] = None,
    ) -> None:
        key = (source, target, resource_type)
        if key in missing_keys:
            return
        missing_keys.add(key)
        entry = {
            "source": source,
            "target": target,
            "reason": reason,
            "resource_type": resource_type,
            "item_id": item_id,
        }
        if composition_role is not None:
            entry["composition_role"] = composition_role
        missing.append(entry)

    composition_targets: set[str] = set()
    for composition in plan.model_compositions:
        target_relative = compiled_model_path(composition.target)
        if target_relative in composition_targets:
            raise GeneratorError(
                f"Multiple model compositions target the same resource: {composition.target}"
            )
        composition_targets.add(target_relative)

    attachment_offset_targets: set[str] = set()
    for adjustment in plan.model_attachment_offsets:
        target_relative = compiled_model_path(adjustment.target)
        if target_relative in attachment_offset_targets:
            raise GeneratorError(
                f"Multiple attachment offsets target the same resource: {adjustment.target}"
            )
        if target_relative in composition_targets:
            raise GeneratorError(
                f"Model composition and attachment offset target the same resource: {adjustment.target}"
            )
        attachment_offset_targets.add(target_relative)

    particle_bridge_targets: set[str] = set()
    required_particle_bridge_targets: set[str] = set()
    for bridge in plan.model_particle_bridges:
        target_relative = compiled_model_path(bridge.target)
        if target_relative in particle_bridge_targets:
            raise GeneratorError(
                f"Multiple particle-body bridges target the same resource: {bridge.target}"
            )
        if target_relative in composition_targets or target_relative in attachment_offset_targets:
            raise GeneratorError(
                "A particle-body bridge conflicts with another reviewed model "
                f"transformation: {bridge.target}"
            )
        particle_bridge_targets.add(target_relative)
        if bridge.required_for_model:
            required_particle_bridge_targets.add(target_relative)

    required_groups_by_target = {
        compiled_model_path(mapping.target): mapping.required_material_groups
        for mapping in plan.mappings
        if mapping.resource_type == RESOURCE_MODEL
    }
    staging_count = (
        len(plan.model_attachment_offsets)
        + len(plan.model_particle_bridges)
        + len(plan.model_compositions)
        + len(plan.mappings)
    )
    for index, adjustment in enumerate(plan.model_attachment_offsets, start=1):
        target_relative = compiled_model_path(adjustment.target)
        source_relative = compiled_model_path(adjustment.source)
        source = path_under(cache, source_relative)
        if source.is_file():
            destination = path_under(staging, target_relative)
            attachment_offset_jobs.append(
                (
                    source,
                    destination,
                    target_relative,
                    adjustment.attachments,
                    adjustment.offset,
                )
            )
            ready_attachment_offset_targets.add(target_relative)
        else:
            record_missing(
                adjustment.source,
                adjustment.target,
                adjustment.reason,
                RESOURCE_MODEL,
                adjustment.item_id,
            )
        deployment_progress.work(
            "staging",
            index,
            staging_count,
            (
                "Checking attachment-offset inputs "
                f"({index:,} of {staging_count:,})"
            ),
        )

    for index, bridge in enumerate(plan.model_particle_bridges, start=1):
        target_relative = compiled_model_path(bridge.target)
        source_relative = compiled_model_path(bridge.source_model)
        template_relative = compiled_model_path(bridge.template_model)
        particle_relative = compiled_particle_path(bridge.source_particle)
        source = path_under(cache, source_relative)
        template = path_under(cache, template_relative)
        particle = path_under(cache, particle_relative)
        sources_ready = True
        for role, source_name, source_path, resource_type in (
            ("base_model", bridge.source_model, source, RESOURCE_MODEL),
            ("particle_template", bridge.template_model, template, RESOURCE_MODEL),
            ("private_particle_source", bridge.source_particle, particle, RESOURCE_PARTICLE),
        ):
            if source_path.is_file():
                continue
            sources_ready = False
            record_missing(
                source_name,
                bridge.target,
                bridge.reason,
                resource_type,
                bridge.item_id,
                composition_role=role,
            )
        if sources_ready:
            destination = path_under(staging, target_relative)
            particle_bridge_jobs.append(
                (
                    source,
                    template,
                    destination,
                    target_relative,
                    bridge.template_particle,
                    bridge.private_particle,
                    required_groups_by_target.get(target_relative, 1),
                )
            )
            ready_particle_bridge_targets.add(target_relative)
        completed = len(plan.model_attachment_offsets) + index
        deployment_progress.work(
            "staging",
            completed,
            staging_count,
            f"Checking particle-body bridge inputs ({index:,} of {staging_count:,})",
        )

    for index, composition in enumerate(plan.model_compositions, start=1):
        target_relative = compiled_model_path(composition.target)
        primary_relative = compiled_model_path(composition.primary_source)
        secondary_relative = compiled_model_path(composition.secondary_source)
        primary_source = path_under(cache, primary_relative)
        secondary_source = path_under(cache, secondary_relative)
        additional_sources = tuple(
            (
                path_under(cache, compiled_model_path(part.source)),
                part.mode,
            )
            for part in composition.additional_parts
        )
        sources_ready = True
        reviewed_sources = [
            ("primary", composition.primary_source, primary_source),
            ("secondary", composition.secondary_source, secondary_source),
            *(
                (f"additional_{index}", part.source, source_path)
                for index, (part, (source_path, _mode)) in enumerate(
                    zip(composition.additional_parts, additional_sources),
                    start=1,
                )
            ),
        ]
        for role, source_name, source_path in reviewed_sources:
            if source_path.is_file():
                continue
            sources_ready = False
            record_missing(
                source_name,
                composition.target,
                composition.reason,
                RESOURCE_MODEL,
                composition.item_id,
                composition_role=role,
            )
        if sources_ready:
            destination = path_under(staging, target_relative)
            composition_jobs.append(
                (
                    primary_source,
                    secondary_source,
                    additional_sources,
                    destination,
                    target_relative,
                    required_groups_by_target.get(target_relative, 1),
                    composition.mode,
                )
            )
            ready_composition_targets.add(target_relative)
        deployment_progress.work(
            "staging",
            len(plan.model_attachment_offsets)
            + len(plan.model_particle_bridges)
            + index,
            staging_count,
            f"Checking composed-model inputs ({index:,} of {staging_count:,})",
        )

    mapping_count = len(plan.mappings)
    for index, mapping in enumerate(plan.mappings, start=1):
        source_relative = compiled_override_path(mapping.source, mapping.resource_type)
        target_relative = compiled_override_path(mapping.target, mapping.resource_type)
        completed = (
            len(plan.model_attachment_offsets)
            + len(plan.model_particle_bridges)
            + len(plan.model_compositions)
            + index
        )
        if (
            target_relative in ready_composition_targets
            or target_relative in ready_attachment_offset_targets
            or target_relative in ready_particle_bridge_targets
            or target_relative in required_particle_bridge_targets
        ):
            deployment_progress.work(
                "staging",
                completed,
                staging_count,
                f"Staging overrides ({index:,} of {mapping_count:,})",
            )
            continue
        source = path_under(cache, source_relative)
        if not source.is_file():
            record_missing(
                mapping.source,
                mapping.target,
                mapping.reason,
                mapping.resource_type,
                mapping.item_id,
            )
            deployment_progress.work(
                "staging",
                completed,
                staging_count,
                f"Staging overrides ({index:,} of {mapping_count:,})",
            )
            continue
        destination = path_under(staging, target_relative)
        if mapping.resource_type == RESOURCE_MODEL and (
            mapping.required_material_groups > 1 or mapping.restore_bodygroups
        ):
            patch_jobs.append(
                (
                    source,
                    destination,
                    mapping.required_material_groups,
                    mapping.restore_bodygroups,
                )
            )
        else:
            copy_staged_file(source, destination)
        staged_files.append(target_relative)
        deployment_progress.work(
            "staging",
            completed,
            staging_count,
            f"Staging overrides ({index:,} of {mapping_count:,})",
        )

    deployment_progress.complete(
        "staging", f"Prepared {len(staged_files):,} direct override resource(s)"
    )

    missing_path = work / "missing-resources.json"
    legacy_missing_path = work / "missing-models.json"
    if legacy_missing_path.is_file():
        legacy_missing_path.unlink()
    if missing:
        write_json(missing_path, missing)
        if not allow_missing:
            raise GeneratorError(
                f"{len(missing)} replacement source resource(s) were not extracted. "
                f"The Dota directory was not modified; see {display_path(missing_path)}. "
                "Use --allow-missing only if a partial build is intentional."
            )
    elif missing_path.is_file():
        missing_path.unlink()

    deployment_progress.begin("model_patch", "Preparing compiled default models")
    composition_patch_count = sum(
        required_groups > 1
        for (
            _primary,
            _secondary,
            _additional,
            _destination,
            _target,
            required_groups,
            _mode,
        )
        in composition_jobs
    )
    particle_bridge_patch_count = sum(
        required_groups > 1
        for (
            _source,
            _template,
            _destination,
            _target,
            _template_particle,
            _private_particle,
            required_groups,
        ) in particle_bridge_jobs
    )
    composition_transform_count = sum(
        1 + len(additional_sources)
        for (
            _primary,
            _secondary,
            additional_sources,
            _destination,
            _target,
            _required_groups,
            _mode,
        ) in composition_jobs
    )
    model_work_total = (
        len(attachment_offset_jobs)
        + len(particle_bridge_jobs)
        + composition_transform_count
        + len(patch_jobs)
        + composition_patch_count
        + particle_bridge_patch_count
    )
    composition_intermediates: list[Path] = []
    particle_bridge_intermediates: list[Path] = []
    for index, (
        source,
        destination,
        _target_relative,
        attachments,
        offset,
    ) in enumerate(attachment_offset_jobs, start=1):
        assert model_patcher is not None
        offset_model_attachments(
            model_patcher,
            source,
            destination,
            attachments,
            offset,
            progress=progress,
        )
        deployment_progress.work(
            "model_patch",
            index,
            model_work_total,
            (
                "Adjusting reviewed model attachments "
                f"({index:,} of {len(attachment_offset_jobs):,})"
            ),
        )

    for index, (
        source,
        template,
        destination,
        _target_relative,
        template_particle,
        private_particle,
        required_groups,
    ) in enumerate(particle_bridge_jobs, start=1):
        assert model_patcher is not None
        bridge_output = destination
        if required_groups > 1:
            bridge_output = destination.with_name(
                f".{destination.stem}.particle-bridge-input{destination.suffix}"
            )
            particle_bridge_intermediates.append(bridge_output)
        bridge_model_particle(
            model_patcher,
            source,
            template,
            bridge_output,
            template_particle,
            private_particle,
            progress=progress,
        )
        deployment_progress.work(
            "model_patch",
            len(attachment_offset_jobs) + index,
            model_work_total,
            (
                "Restoring model particle bridges "
                f"({index:,} of {len(particle_bridge_jobs):,})"
            ),
        )
        if required_groups > 1:
            patch_jobs.append((bridge_output, destination, required_groups, ()))

    composition_operations_completed = 0
    for (
        primary_source,
        secondary_source,
        additional_sources,
        destination,
        target_relative,
        required_groups,
        mode,
    ) in composition_jobs:
        assert model_patcher is not None
        composition_output = destination
        if required_groups > 1:
            composition_output = destination.with_name(
                f".{destination.stem}.composition-input{destination.suffix}"
            )
            composition_intermediates.append(composition_output)
        current_source = primary_source
        steps = ((secondary_source, mode), *additional_sources)
        for step_index, (next_source, step_mode) in enumerate(steps, start=1):
            is_final_step = step_index == len(steps)
            step_output = composition_output
            if not is_final_step:
                step_output = destination.with_name(
                    f".{destination.stem}.composition-step-{step_index}{destination.suffix}"
                )
                composition_intermediates.append(step_output)
            compose_models(
                model_patcher,
                current_source,
                next_source,
                step_output,
                mode=step_mode,
                progress=progress,
            )
            current_source = step_output
            composition_operations_completed += 1
            deployment_progress.work(
                "model_patch",
                len(attachment_offset_jobs)
                + len(particle_bridge_jobs)
                + composition_operations_completed,
                model_work_total,
                (
                    "Composing reviewed models "
                    f"({composition_operations_completed:,} of "
                    f"{composition_transform_count:,})"
                ),
            )
        if required_groups > 1:
            patch_jobs.append(
                (composition_output, destination, required_groups, ())
            )

    if patch_jobs:
        assert model_patcher is not None
        completed_transformations = (
            len(attachment_offset_jobs)
            + len(particle_bridge_jobs)
            + composition_transform_count
        )

        def model_patch_progress(
            _operation: str,
            completed: int,
            _total: int,
        ) -> None:
            deployment_progress.work(
                "model_patch",
                completed_transformations + completed,
                model_work_total,
                f"Patching default models ({completed:,} of {len(patch_jobs):,})",
            )

        patch_model_material_groups_batch(
            model_patcher,
            patch_jobs,
            staging,
            progress=progress,
            progress_update=model_patch_progress,
        )
    for intermediate in composition_intermediates:
        if intermediate.is_file():
            intermediate.unlink()
    for intermediate in particle_bridge_intermediates:
        if intermediate.is_file():
            intermediate.unlink()
    staged_files.extend(
        target_relative
        for _source, _destination, target_relative, _attachments, _offset
        in attachment_offset_jobs
    )
    staged_files.extend(
        target_relative
        for (
            _primary,
            _secondary,
            _additional,
            _destination,
            target_relative,
            _required_groups,
            _mode,
        )
        in composition_jobs
    )
    staged_files.extend(
        target_relative
        for (
            _source,
            _template,
            _destination,
            target_relative,
            _template_particle,
            _private_particle,
            _required_groups,
        ) in particle_bridge_jobs
    )
    deployment_progress.complete("model_patch", "Compiled default models ready")

    def language_progress(operation: str, completed: int, total: int) -> None:
        phase = "language_stage" if operation == "stage" else "language_extract"
        label = (
            f"Staging {interface_language} interface resources"
            if operation == "stage"
            else f"Extracting {interface_language} interface resources"
        )
        deployment_progress.work(
            phase,
            completed,
            total,
            f"{label} ({completed:,} of {total:,})",
        )

    deployment_progress.begin(
        "language_extract",
        f"Adding {interface_language} interface resources",
    )
    vpk_support_resources = (
        stage_language_support(
            extractor,
            game_pak,
            work,
            staging,
            language,
            interface_language,
            progress=progress,
            progress_update=language_progress,
        )
        if game_pak is not None
        else []
    )
    core_support_resources = (
        stage_core_language_support(
            dota_root,
            staging,
            language,
            interface_language,
            progress=progress,
        )
        if dota_root is not None
        else []
    )
    addon_support_jobs = (
        stage_hero_demo_language_support(
            dota_root,
            work,
            language,
            interface_language,
            progress=progress,
        )
        if dota_root is not None
        else []
    )
    support_resources = sorted(
        set(vpk_support_resources) | set(core_support_resources)
    )
    deployment_progress.complete(
        "language_extract", f"{interface_language} interface resources extracted"
    )
    deployment_progress.complete(
        "language_stage", "Language compatibility resources ready"
    )
    # Current Dota loads the economy schema before recognized-language VPK
    # overrides are considered. A structurally valid items_game.txt overlay was
    # therefore ignored in live testing. Bodygroup-sensitive wearables now use
    # model-only fallbacks and no schema copy is deployed.
    schema_resources: list[str] = []

    existing = read_marker(output_root, allow_shared_directory=True)
    validate_category_transition(existing, selected_categories, clean_first=clean_first)
    old_files = list(existing["files"]) if existing else []
    old_file_set = set(old_files)
    old_addon_entries = (
        marker_addon_support_files(existing, output_root) if existing else []
    )
    old_addon_by_path = {entry["path"]: entry for entry in old_addon_entries}
    new_addon_by_path = {
        relative: staged_source for relative, staged_source in addon_support_jobs
    }
    archive_name = choose_vpk_archive_name(output_root, existing)
    archive_destination = path_under(output_root, archive_name)
    if archive_destination.exists() and not archive_destination.is_file():
        raise UnsafeOutputError(
            f"Expected an owned VPK file but found another file type: {archive_destination}"
        )
    if archive_destination.is_file() and archive_name not in old_file_set:
        raise UnsafeOutputError(
            f"Refusing to overwrite a VPK that is not owned by this tool: {archive_destination}"
        )

    addon_transactions: list[tuple[str, Path, Optional[Path], Path, Path]] = []
    for relative in sorted(set(old_addon_by_path) | set(new_addon_by_path)):
        target = path_under(output_root.parent, relative)
        if target.exists() and not target.is_file():
            raise UnsafeOutputError(
                f"Expected an add-on language file but found another file type: {target}"
            )
        old_entry = old_addon_by_path.get(relative)
        if target.is_file():
            if old_entry is None:
                raise UnsafeOutputError(
                    f"Refusing to overwrite an add-on language file not owned by this tool: {target}"
                )
            if sha256_file(target) != old_entry["sha256"]:
                raise UnsafeOutputError(
                    f"Refusing to overwrite a modified add-on language file: {target}"
                )
        staged_source = new_addon_by_path.get(relative)
        temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        rollback = target.with_name(f".{target.name}.{os.getpid()}.rollback")
        if temporary.exists() or rollback.exists():
            raise UnsafeOutputError(
                f"Refusing deployment because an add-on transaction file already exists near: {target}"
            )
        addon_transactions.append(
            (relative, target, staged_source, temporary, rollback)
        )

    package_root = work / "package" / language
    if package_root.exists():
        shutil.rmtree(package_root)
    package_root.mkdir(parents=True)
    staged_archive = package_root / archive_name

    def archive_progress(operation: str, completed: int, total: int) -> None:
        phase = "verify" if operation == "verify" else "pack"
        label = (
            "CRC-validating override files"
            if operation == "verify"
            else "Packing override files"
        )
        deployment_progress.work(
            phase,
            completed,
            total,
            f"{label} ({completed:,} of {total:,})",
        )

    deployment_progress.begin("pack", "Packing the override VPK")
    packed = pack_vpk(
        extractor,
        staging,
        staged_archive,
        progress=progress,
        progress_update=archive_progress,
    )
    deployment_progress.complete("pack", "Override files packed")
    deployment_progress.complete("verify", "Override VPK packed and CRC-validated")
    unique_resources = sorted(set(staged_files))
    if packed != len(unique_resources) + len(support_resources) + len(schema_resources):
        raise GeneratorError("The VPK resource count does not match the staged override count.")

    output_root.mkdir(parents=True, exist_ok=True)
    temporary_destination = output_root / f".{archive_name}.{os.getpid()}.tmp"
    rollback_destination = output_root / f".{archive_name}.{os.getpid()}.rollback"
    if rollback_destination.exists():
        raise UnsafeOutputError(
            f"Refusing deployment because a rollback file already exists: {rollback_destination}"
        )
    obsolete_owned_files = [
        relative for relative in old_files if relative != archive_name
    ]
    obsolete_rollbacks: list[tuple[Path, Path]] = []
    for relative in obsolete_owned_files:
        target = path_under(output_root, relative)
        if target.exists() and not target.is_file():
            raise UnsafeOutputError(
                f"Expected an owned file but found another file type: {target}"
            )
        rollback = target.with_name(f".{target.name}.{os.getpid()}.rollback")
        if rollback.exists():
            raise UnsafeOutputError(
                f"Refusing deployment because a rollback file already exists: {rollback}"
            )
        if target.is_file():
            obsolete_rollbacks.append((target, rollback))
    deployment_progress.begin("install", "Installing the validated override VPK")
    committed = False
    secured_addons: set[Path] = set()
    installed_addons: set[Path] = set()
    try:
        if archive_destination.is_file():
            os.replace(archive_destination, rollback_destination)
        deployment_progress.work("install", 1, 6, "Securing the previous owned VPK")
        for target, rollback in obsolete_rollbacks:
            os.replace(target, rollback)
        for _relative, target, staged_source, temporary, rollback in addon_transactions:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_file():
                os.replace(target, rollback)
                secured_addons.add(target)
            if staged_source is not None:
                shutil.copy2(staged_source, temporary)
                os.replace(temporary, target)
                installed_addons.add(target)
        deployment_progress.work("install", 2, 6, "Securing obsolete owned files")
        shutil.copy2(staged_archive, temporary_destination)
        deployment_progress.work("install", 3, 6, "Copying the validated override VPK")
        os.replace(temporary_destination, archive_destination)
        deployment_progress.work("install", 4, 6, "Activating the validated override VPK")

        write_json(
            output_root / MARKER_FILENAME,
            {
                "kind": MARKER_KIND,
                "generator_version": VERSION,
                "deployment_mode": VPK_DEPLOYMENT_MODE,
                "language": language,
                "interface_language": interface_language,
                "generated_at_utc": generated_at_utc
                or datetime.now(timezone.utc).isoformat(),
                "dota_version": dota_version,
                "enabled_categories": sorted(selected_categories),
                "files": [archive_name],
                "resources": unique_resources,
                "support_resources": support_resources,
                "addon_support_files": [
                    {
                        "path": relative,
                        "sha256": sha256_file(target),
                    }
                    for relative, target, staged_source, _temporary, _rollback
                    in addon_transactions
                    if staged_source is not None
                ],
                "schema_resources": schema_resources,
                "archive_sha256": sha256_file(archive_destination),
            },
        )
        committed = True
        deployment_progress.work("install", 5, 6, "Recording generated-file ownership")
    except Exception:
        try:
            if archive_destination.is_file():
                archive_destination.unlink()
            if rollback_destination.is_file():
                os.replace(rollback_destination, archive_destination)
            for target, rollback in obsolete_rollbacks:
                if not rollback.is_file():
                    continue
                if target.exists():
                    raise OSError(f"Cannot restore owned file over existing path: {target}")
                os.replace(rollback, target)
            for _relative, target, _staged_source, temporary, rollback in addon_transactions:
                if temporary.is_file():
                    temporary.unlink()
                if target in installed_addons and target.is_file():
                    target.unlink()
                if target in secured_addons and rollback.is_file():
                    os.replace(rollback, target)
                elif target not in secured_addons and not target.exists():
                    _prune_empty_parents(target, output_root.parent)
        except OSError as rollback_error:
            raise UnsafeOutputError(
                "Deployment failed and the previous owned output could not be restored safely. "
                f"Inspect {output_root} before rebuilding."
            ) from rollback_error
        raise
    finally:
        if temporary_destination.is_file():
            temporary_destination.unlink()
        for _relative, _target, _staged_source, temporary, _rollback in addon_transactions:
            if temporary.is_file():
                temporary.unlink()
        if committed and rollback_destination.is_file():
            try:
                rollback_destination.unlink()
            except OSError as exc:
                progress(
                    "WARNING: The new marker and VPK were committed, but the temporary "
                    f"rollback file could not be removed: {exc}"
                )
        if committed:
            for _target, rollback in obsolete_rollbacks:
                if not rollback.is_file():
                    continue
                try:
                    rollback.unlink()
                except OSError as exc:
                    progress(
                        "WARNING: The new marker and VPK were committed, but a temporary "
                        f"legacy rollback file could not be removed: {exc}"
                    )
            for _relative, _target, _staged_source, _temporary, rollback in addon_transactions:
                if not rollback.is_file():
                    continue
                try:
                    rollback.unlink()
                except OSError as exc:
                    progress(
                        "WARNING: The new marker and VPK were committed, but an add-on "
                        f"rollback file could not be removed: {exc}"
                    )
            for _relative, target, staged_source, _temporary, _rollback in addon_transactions:
                if staged_source is None:
                    _prune_empty_parents(target, output_root.parent)
            try:
                remove_tracked_files(output_root, obsolete_owned_files)
            except (OSError, UnsafeOutputError) as exc:
                progress(
                    "WARNING: The new marker and VPK were committed, but empty legacy "
                    f"directories could not be pruned: {exc}"
                )
    deployment_progress.complete("install", "Override VPK installed")
    return len(unique_resources), missing


def clean_output(
    output_root: Path,
    *,
    allow_shared_directory: bool = False,
    progress: ProgressCallback = print,
) -> int:
    marker = read_marker(output_root, allow_shared_directory=allow_shared_directory)
    if marker is None:
        if output_root.exists():
            try:
                output_root.rmdir()
            except OSError:
                pass
        progress(f"Nothing generated by this tool was found under: {output_root}")
        return 0
    files = marker["files"]
    addon_entries = marker_addon_support_files(marker, output_root)
    for entry in addon_entries:
        target = path_under(output_root.parent, entry["path"])
        if target.exists() and not target.is_file():
            raise UnsafeOutputError(
                f"Expected an owned add-on language file but found another file type: {target}"
            )
        if target.is_file() and sha256_file(target) != entry["sha256"]:
            raise UnsafeOutputError(
                f"Refusing to remove a modified add-on language file: {target}"
            )
    remove_tracked_files(output_root, files)
    for entry in addon_entries:
        target = path_under(output_root.parent, entry["path"])
        if target.is_file():
            target.unlink()
        _prune_empty_parents(target, output_root.parent)
    (output_root / MARKER_FILENAME).unlink()
    try:
        output_root.rmdir()
    except OSError:
        pass
    removed = len(files) + len(addon_entries)
    progress(f"Removed {removed} generated override file(s) from: {output_root}")
    return removed


def validate_language(language: str, *, allow_legacy: bool = False) -> str:
    normalized = language.strip().lower()
    if not re.fullmatch(r"[a-z0-9_]+", normalized):
        raise ValueError("--language must contain only a-z, 0-9, and underscore")
    if normalized == "english":
        normalized = DEFAULT_LANGUAGE
    if normalized == LEGACY_LANGUAGE and allow_legacy:
        return normalized
    if normalized not in RECOGNIZED_LANGUAGES:
        raise ValueError(
            "--language must be a Dota-recognized language name; "
            f"use {DEFAULT_LANGUAGE!r} for the default English-compatible mount"
        )
    return normalized


def clean_legacy_output_after_migration(
    dota: Path,
    *,
    progress: ProgressCallback,
    warning: ProgressCallback,
) -> int:
    legacy_root = dota / "game" / f"dota_{LEGACY_LANGUAGE}"
    if not (legacy_root / MARKER_FILENAME).is_file():
        return 0
    try:
        progress(f"Removing owned legacy loose overrides from: {legacy_root}")
        return clean_output(legacy_root, progress=progress)
    except (OSError, UnsafeOutputError) as exc:
        warning(
            "WARNING: The new VPK was installed, but the legacy loose output could not be cleaned safely: "
            f"{exc}"
        )
        return 0


def clean_other_language_outputs_after_migration(
    dota: Path,
    active_language: str,
    *,
    progress: ProgressCallback,
    warning: ProgressCallback,
) -> int:
    """Remove only this tool's archives left under previously selected mounts."""

    removed = 0
    for language in sorted(RECOGNIZED_LANGUAGES):
        if language == active_language:
            continue
        output_root = dota / "game" / f"dota_{language}"
        if not (output_root / MARKER_FILENAME).is_file():
            continue
        try:
            progress(
                f"Removing owned overrides from the previous {language} compatibility mount..."
            )
            removed += clean_output(
                output_root,
                allow_shared_directory=True,
                progress=progress,
            )
        except (OSError, UnsafeOutputError) as exc:
            warning(
                "WARNING: The new VPK was installed, but an older language-mount output "
                f"could not be cleaned safely: {exc}"
            )
    return removed


def clean_cosmetics(
    dota_path: Optional[str],
    language_name: str = DEFAULT_LANGUAGE,
    *,
    progress: ProgressCallback = print,
) -> CleanResult:
    dota = find_dota_install(dota_path)
    language = validate_language(language_name, allow_legacy=True)
    output_root = dota / "game" / f"dota_{language}"
    with dota_operation_lock(dota):
        removed = clean_output(
            output_root,
            allow_shared_directory=language != LEGACY_LANGUAGE,
            progress=progress,
        )
        if language != LEGACY_LANGUAGE:
            legacy_root = dota / "game" / f"dota_{LEGACY_LANGUAGE}"
            if (legacy_root / MARKER_FILENAME).is_file():
                removed += clean_output(legacy_root, progress=progress)
    return CleanResult(dota=dota, output_root=output_root, removed=removed)


def get_status(dota_path: Optional[str], language_name: str = DEFAULT_LANGUAGE) -> dict:
    dota = find_dota_install(dota_path)
    language = validate_language(language_name, allow_legacy=True)
    output_root = dota / "game" / f"dota_{language}"
    current_version = capture_dota_version(dota)
    current_interface_language = dota_interface_language(current_version)
    marker = read_marker(
        output_root,
        allow_shared_directory=language != LEGACY_LANGUAGE,
    )

    if marker is None:
        legacy_root = dota / "game" / f"dota_{LEGACY_LANGUAGE}"
        legacy_marker = None
        if language == DEFAULT_LANGUAGE and (legacy_root / MARKER_FILENAME).is_file():
            legacy_marker = read_marker(legacy_root)
        if legacy_marker is not None:
            return {
                "status": "legacy",
                "language": language,
                "comparison_basis": None,
                "dota_path": str(dota),
                "output_path": str(legacy_root),
                "current_dota_version": current_version,
                "recorded_dota_version": legacy_marker.get("dota_version"),
                "generated_at_utc": legacy_marker.get("generated_at_utc"),
                "generator_version": legacy_marker.get("generator_version"),
                "enabled_categories": legacy_marker.get("enabled_categories"),
                "deployment_mode": "legacy-loose-files",
                "archive_valid": False,
                "current_interface_language": current_interface_language,
                "recorded_interface_language": legacy_marker.get("interface_language"),
                "language_support_valid": None,
            }
        result = {
            "status": "not_built",
            "language": language,
            "comparison_basis": None,
            "dota_path": str(dota),
            "output_path": str(output_root),
            "current_dota_version": current_version,
            "recorded_dota_version": None,
            "generated_at_utc": None,
            "generator_version": None,
            "enabled_categories": None,
            "deployment_mode": None,
            "archive_valid": None,
            "current_interface_language": current_interface_language,
            "recorded_interface_language": None,
            "language_support_valid": None,
        }
    else:
        recorded_version = marker.get("dota_version")
        comparison, basis = compare_dota_versions(recorded_version, current_version)
        archive_valid: Optional[bool] = None
        if marker.get("deployment_mode") == VPK_DEPLOYMENT_MODE:
            archive_path = path_under(output_root, marker["files"][0])
            archive_valid = (
                archive_path.is_file()
                and sha256_file(archive_path) == marker["archive_sha256"]
            )
        language_support_valid: Optional[bool] = None
        recorded_interface_language = marker.get("interface_language")
        interface_language_changed = False
        if marker.get("deployment_mode") == VPK_DEPLOYMENT_MODE:
            language_support_valid = addon_language_support_valid(marker, output_root)
            interface_language_changed = (
                recorded_interface_language != current_interface_language
            )
        if archive_valid is False or language_support_valid is False:
            status = "broken"
        elif interface_language_changed:
            status = "stale"
            basis = "Steam Dota language"
        else:
            status = {"same": "current", "different": "stale", "unknown": "unknown"}[
                comparison
            ]
        result = {
            "status": status,
            "language": language,
            "comparison_basis": basis,
            "dota_path": str(dota),
            "output_path": str(output_root),
            "current_dota_version": current_version,
            "recorded_dota_version": recorded_version,
            "generated_at_utc": marker.get("generated_at_utc"),
            "generator_version": marker.get("generator_version"),
            "enabled_categories": marker.get("enabled_categories"),
            "deployment_mode": marker.get("deployment_mode", "legacy-loose-files"),
            "archive_valid": archive_valid,
            "current_interface_language": current_interface_language,
            "recorded_interface_language": recorded_interface_language,
            "language_support_valid": language_support_valid,
        }
    return result


__all__ = [
    "addon_language_support_relative",
    "addon_language_support_valid",
    "choose_vpk_archive_name",
    "clean_cosmetics",
    "clean_legacy_output_after_migration",
    "clean_other_language_outputs_after_migration",
    "clean_output",
    "deploy_overrides",
    "get_status",
    "marker_enabled_categories",
    "marker_addon_support_files",
    "read_marker",
    "remove_tracked_files",
    "sha256_file",
    "validate_category_transition",
    "validate_language",
]
