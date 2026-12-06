import json
import io
import os
import re
import struct
import subprocess
import tempfile
import unittest
import zlib
from argparse import Namespace
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import disable_cosmetics as generator
import disabler_gui
from dota_disabler import model_patcher


HERO = "npc_dota_hero_test"


def item(
    item_id,
    *,
    slot,
    name=None,
    prefab="",
    hero=HERO,
    baseitem="0",
    model=None,
    nested_models=None,
    visuals=None,
    has_nondefault_skin=False,
    required_material_groups=None,
    bundle_members=(),
):
    return generator.ItemRecord(
        item_id=str(item_id),
        name=name or f"item_{item_id}",
        prefab=prefab,
        item_slot=slot,
        baseitem=baseitem,
        hero=hero,
        top_models=[("model_player", model)] if model else [],
        nested_models=nested_models or [],
        visuals=visuals or [],
        has_nondefault_skin=has_nondefault_skin,
        required_material_groups=(
            required_material_groups
            if required_material_groups is not None
            else 2 if has_nondefault_skin else 1
        ),
        bundle_members=tuple(bundle_members),
    )


class KeyValuesTests(unittest.TestCase):
    def test_parser_preserves_duplicate_keys_and_skips_comments_and_conditions(self):
        tokens = generator.TokenStream(
            '''
            // comment
            "root" {
                "duplicate" "one"
                "duplicate" "two" [$WIN32]
                "path" "C:\\Games\\Dota"
            }
            '''
        )
        self.assertEqual(tokens.next(), "root")
        value = generator.parse_value(tokens)
        self.assertIsInstance(value, generator.KVObject)
        self.assertEqual(value.get_last("duplicate"), "two")
        self.assertEqual(value.get_last("path"), "C:\\Games\\Dota")


class DotaVersionTests(unittest.TestCase):
    @staticmethod
    def make_dota(root, *, build_id="12345678", language="english"):
        dota = root / "steamapps/common/dota 2 beta"
        pak = dota / "game/dota/pak01_dir.vpk"
        pak.parent.mkdir(parents=True)
        pak.write_bytes(b"versioned Dota VPK fixture")
        manifest = root / "steamapps/appmanifest_570.acf"
        manifest.write_text(
            f'''"AppState"
{{
    "appid" "570"
    "name" "Dota 2"
    "buildid" "{build_id}"
    "LastUpdated" "1770000000"
    "UserConfig"
    {{
        "language" "{language}"
    }}
}}
''',
            encoding="utf-8",
        )
        return dota, manifest

    def test_capture_uses_steam_build_id_and_vpk_fallback_stamp(self):
        with tempfile.TemporaryDirectory() as temporary:
            dota, manifest = self.make_dota(Path(temporary))
            version = generator.capture_dota_version(dota)
            self.assertEqual(version["steam_build_id"], "12345678")
            self.assertEqual(version["steam_last_updated_unix"], "1770000000")
            self.assertEqual(version["steam_manifest_path"], str(manifest))
            self.assertEqual(version["steam_language"], "english")
            self.assertGreater(version["pak01_dir"]["size_bytes"], 0)
            self.assertIsInstance(version["pak01_dir"]["mtime_ns"], int)

    def test_version_comparison_prefers_build_id_and_falls_back_to_vpk_stamp(self):
        first = {
            "steam_build_id": "100",
            "pak01_dir": {"size_bytes": 10, "mtime_ns": 20},
        }
        same = {
            "steam_build_id": "100",
            "pak01_dir": {"size_bytes": 11, "mtime_ns": 21},
        }
        changed = {
            "steam_build_id": "101",
            "pak01_dir": {"size_bytes": 10, "mtime_ns": 20},
        }
        self.assertEqual(generator.compare_dota_versions(first, same), ("same", "Steam build ID"))
        self.assertEqual(generator.compare_dota_versions(first, changed), ("different", "Steam build ID"))
        self.assertTrue(generator.dota_changed_during_build(first, changed))

        first["steam_build_id"] = None
        changed["steam_build_id"] = None
        self.assertEqual(
            generator.compare_dota_versions(first, changed),
            ("same", "pak01_dir.vpk size and modification time"),
        )
        self.assertFalse(generator.dota_changed_during_build(first, changed))

    def test_steam_language_is_detected_and_compared_independently(self):
        with tempfile.TemporaryDirectory() as temporary:
            dota, _manifest = self.make_dota(Path(temporary), language="french")
            french = generator.capture_dota_version(dota)
            self.assertEqual(french["steam_language"], "french")
            self.assertEqual(generator.dota_interface_language(french), "french")

            english = dict(french, steam_language="english")
            self.assertEqual(
                generator.compare_dota_versions(french, english),
                ("different", "Steam Dota language"),
            )
            self.assertTrue(generator.dota_changed_during_build(french, english))

    def test_unknown_steam_language_falls_back_to_english(self):
        with tempfile.TemporaryDirectory() as temporary:
            dota, _manifest = self.make_dota(Path(temporary), language="not-a-dota-locale")
            version = generator.capture_dota_version(dota)
            self.assertEqual(version["steam_language"], "english")
            self.assertIn("Unsupported Steam language", version["steam_language_error"])

    def test_history_is_append_only(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / generator.HISTORY_FILENAME
            history = generator.read_version_history(path)
            generator.append_version_history(path, history, {"built_at_utc": "first"})
            history = generator.read_version_history(path)
            generator.append_version_history(path, history, {"built_at_utc": "second"})
            recorded = generator.read_version_history(path)
            self.assertEqual(
                [entry["built_at_utc"] for entry in recorded["entries"]],
                ["first", "second"],
            )

    def test_history_write_failure_is_reported_as_a_nonfatal_warning(self):
        warnings = []
        with patch.object(generator, "append_version_history", side_effect=OSError("disk is read-only")):
            recorded = generator.safely_append_version_history(
                Path("history.json"),
                {"entries": []},
                {"built_at_utc": "now"},
                warning=warnings.append,
            )
        self.assertFalse(recorded)
        self.assertIn("Overrides were built", warnings[0])

    def test_status_reports_current_then_stale_after_build_id_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dota, manifest = self.make_dota(root)
            output = dota / f"game/dota_{generator.DEFAULT_LANGUAGE}"
            output.mkdir()
            archive = output / generator.VPK_ARCHIVE_CANDIDATES[0]
            archive.write_bytes(b"owned VPK fixture")
            generator.write_json(
                output / generator.MARKER_FILENAME,
                {
                    "kind": generator.MARKER_KIND,
                    "generator_version": generator.VERSION,
                    "deployment_mode": generator.VPK_DEPLOYMENT_MODE,
                    "language": generator.DEFAULT_LANGUAGE,
                    "interface_language": "english",
                    "generated_at_utc": "2026-08-20T00:00:00+00:00",
                    "dota_version": generator.capture_dota_version(dota),
                    "files": [archive.name],
                    "resources": [],
                    "archive_sha256": generator.sha256_file(archive),
                },
            )
            args = Namespace(dota=str(dota), language=generator.DEFAULT_LANGUAGE, json=False)
            output_text = io.StringIO()
            with redirect_stdout(output_text):
                self.assertEqual(generator.do_status(args), 0)
            self.assertIn("Status: CURRENT", output_text.getvalue())

            manifest.write_text(
                '"AppState" { "appid" "570" "buildid" "12345679" }\n',
                encoding="utf-8",
            )
            output_text = io.StringIO()
            with redirect_stdout(output_text):
                self.assertEqual(generator.do_status(args), 0)
            self.assertIn("Status: STALE", output_text.getvalue())

    def test_status_reports_broken_when_owned_vpk_is_modified(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dota, _manifest = self.make_dota(root)
            output = dota / f"game/dota_{generator.DEFAULT_LANGUAGE}"
            output.mkdir()
            archive = output / generator.VPK_ARCHIVE_CANDIDATES[0]
            archive.write_bytes(b"original archive")
            generator.write_json(
                output / generator.MARKER_FILENAME,
                {
                    "kind": generator.MARKER_KIND,
                    "generator_version": generator.VERSION,
                    "deployment_mode": generator.VPK_DEPLOYMENT_MODE,
                    "language": generator.DEFAULT_LANGUAGE,
                    "generated_at_utc": "2026-08-20T00:00:00+00:00",
                    "dota_version": generator.capture_dota_version(dota),
                    "files": [archive.name],
                    "resources": [],
                    "archive_sha256": generator.sha256_file(archive),
                },
            )
            archive.write_bytes(b"modified archive")

            result = generator.get_status(str(dota))
            self.assertEqual(result["status"], "broken")
            self.assertFalse(result["archive_valid"])

    def test_status_reports_stale_when_steam_language_changes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dota, manifest = self.make_dota(root, language="french")
            output = dota / f"game/dota_{generator.DEFAULT_LANGUAGE}"
            output.mkdir()
            archive = output / generator.VPK_ARCHIVE_CANDIDATES[0]
            archive.write_bytes(b"owned VPK fixture")
            generator.write_json(
                output / generator.MARKER_FILENAME,
                {
                    "kind": generator.MARKER_KIND,
                    "generator_version": generator.VERSION,
                    "deployment_mode": generator.VPK_DEPLOYMENT_MODE,
                    "language": generator.DEFAULT_LANGUAGE,
                    "interface_language": "french",
                    "dota_version": generator.capture_dota_version(dota),
                    "files": [archive.name],
                    "resources": [],
                    "archive_sha256": generator.sha256_file(archive),
                },
            )
            manifest.write_text(
                '''"AppState"
{
    "appid" "570"
    "buildid" "12345678"
    "UserConfig" { "language" "german" }
}
''',
                encoding="utf-8",
            )

            result = generator.get_status(str(dota))

            self.assertEqual(result["status"], "stale")
            self.assertEqual(result["comparison_basis"], "Steam Dota language")
            self.assertEqual(result["recorded_interface_language"], "french")
            self.assertEqual(result["current_interface_language"], "german")

    def test_default_language_is_recognized_and_arbitrary_names_are_rejected(self):
        self.assertEqual(generator.validate_language("english"), generator.DEFAULT_LANGUAGE)
        self.assertEqual(generator.validate_language("Dutch"), generator.DEFAULT_LANGUAGE)
        with self.assertRaisesRegex(ValueError, "Dota-recognized"):
            generator.validate_language("defaultmodels")
        self.assertEqual(
            generator.validate_language("defaultmodels", allow_legacy=True),
            generator.LEGACY_LANGUAGE,
        )


class MappingTests(unittest.TestCase):
    def test_wearables_persona_and_entity_override_map_to_safe_defaults(self):
        default = item(
            1,
            slot="head",
            baseitem="1",
            model="models/heroes/test/test_head.vmdl",
        )
        cosmetic = item(
            2,
            slot="head",
            model="models/items/test/fancy_head.vmdl",
            nested_models=[("model_player", "models/items/test/fancy_head_style.vmdl")],
            visuals=[
                {
                    "type": "entity_model",
                    "asset": HERO,
                    "modifier": "models/items/test/arcana_hero.vmdl",
                }
            ],
        )
        persona = item(
            3,
            slot="persona_head",
            model="models/items/test/persona_head.vmdl",
        )
        plan = generator.build_plan(
            {},
            {record.item_id: record for record in (default, cosmetic, persona)},
            {HERO: "models/heroes/test/test.vmdl"},
            [],
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}
        self.assertEqual(
            by_target["models/items/test/fancy_head.vmdl"].source,
            "models/heroes/test/test_head.vmdl",
        )
        self.assertEqual(
            by_target["models/items/test/fancy_head_style.vmdl"].source,
            "models/heroes/test/test_head.vmdl",
        )
        self.assertEqual(
            by_target["models/items/test/persona_head.vmdl"].source,
            generator.INVISIBLE_MODEL,
        )
        self.assertEqual(
            by_target["models/items/test/arcana_hero.vmdl"].source,
            "models/heroes/test/test.vmdl",
        )
        self.assertEqual(
            by_target["models/items/test/fancy_head.vmdl"].category,
            generator.CATEGORY_SPECIAL_MODELS,
        )
        self.assertEqual(
            by_target["models/items/test/persona_head.vmdl"].category,
            generator.CATEGORY_PERSONA_MODELS,
        )

    def test_crystal_maiden_persona_uses_reviewed_human_wearable_slots(self):
        hero = "npc_dota_hero_crystal_maiden"
        human_defaults = (
            item(
                1,
                hero=hero,
                slot="head",
                baseitem="1",
                model="models/heroes/crystal_maiden/head_item.vmdl",
            ),
            item(
                2,
                hero=hero,
                slot="back",
                baseitem="1",
                model="models/heroes/crystal_maiden/crystal_maiden_cape.vmdl",
            ),
            item(
                3,
                hero=hero,
                slot="shoulder",
                baseitem="1",
                model="models/heroes/crystal_maiden/crystal_maiden_shoulders.vmdl",
            ),
            item(
                4,
                hero=hero,
                slot="weapon",
                baseitem="1",
                model="models/heroes/crystal_maiden/crystal_maiden_staff.vmdl",
            ),
        )
        persona_defaults = tuple(
            item(
                10 + index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=f"models/heroes/crystal_maiden_persona/default_{slot}.vmdl",
            )
            for index, slot in enumerate(
                (
                    "head_persona_1",
                    "armor_persona_1",
                    "misc_persona_1",
                    "tail_persona_1",
                )
            )
        )
        persona_cosmetics = tuple(
            item(
                20 + index,
                hero=hero,
                slot=slot,
                model=f"models/items/crystal_maiden/cosmetic_{slot}.vmdl",
            )
            for index, slot in enumerate(
                (
                    "head_persona_1",
                    "armor_persona_1",
                    "misc_persona_1",
                    "tail_persona_1",
                )
            )
        )
        selector = item(
            30,
            hero=hero,
            slot="persona_selector",
            visuals=[
                {
                    "type": "entity_model",
                    "asset": hero,
                    "modifier": (
                        "models/heroes/crystal_maiden_persona/"
                        "crystal_maiden_persona.vmdl"
                    ),
                }
            ],
        )
        records = {
            record.item_id: record
            for record in (
                *human_defaults,
                *persona_defaults,
                *persona_cosmetics,
                selector,
            )
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/crystal_maiden/crystal_maiden.vmdl"},
            [],
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}
        expected_sources = {
            "head_persona_1": "models/heroes/crystal_maiden/head_item.vmdl",
            "armor_persona_1": (
                "models/heroes/crystal_maiden/crystal_maiden_cape.vmdl"
            ),
            "misc_persona_1": (
                "models/heroes/crystal_maiden/crystal_maiden_shoulders.vmdl"
            ),
            "tail_persona_1": (
                "models/heroes/crystal_maiden/crystal_maiden_staff.vmdl"
            ),
        }
        for slot, source in expected_sources.items():
            self.assertEqual(
                by_target[
                    f"models/heroes/crystal_maiden_persona/default_{slot}.vmdl"
                ].source,
                source,
            )
            self.assertEqual(
                by_target[f"models/items/crystal_maiden/cosmetic_{slot}.vmdl"].source,
                source,
            )

        self.assertEqual(
            by_target[
                "models/heroes/crystal_maiden_persona/crystal_maiden_persona.vmdl"
            ].source,
            "models/heroes/crystal_maiden/crystal_maiden.vmdl",
        )
        self.assertEqual(plan.stats["persona_slot_defaults_restored"], 8)
        self.assertEqual(plan.stats["persona_profiles_validated"], 1)
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 4)
        self.assertEqual(plan.stats["persona_profile_slots_unresolved"], 0)

    def test_phantom_assassin_persona_uses_reviewed_normal_wearable_slots(self):
        hero = "npc_dota_hero_phantom_assassin"
        normal_defaults = tuple(
            item(
                index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=f"models/heroes/phantom_assassin/{model}.vmdl",
            )
            for index, (slot, model) in enumerate(
                (
                    ("head", "phantom_assassin_helmet"),
                    ("shoulder", "phantom_assassin_shoulders"),
                    ("back", "phantom_assassin_cape"),
                    ("weapon", "phantom_assassin_weapon"),
                    ("belt", "phantom_assassin_daggers"),
                ),
                start=1,
            )
        )
        persona_defaults = tuple(
            item(
                10 + index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=f"models/heroes/phantom_assassin_persona/default_{slot}.vmdl",
            )
            for index, slot in enumerate(
                (
                    "head_persona_1",
                    "armor_persona_1",
                    "legs_persona_1",
                    "weapon_persona_1",
                )
            )
        )
        persona_cosmetics = tuple(
            item(
                20 + index,
                hero=hero,
                slot=slot,
                model=f"models/items/phantom_assassin/cosmetic_{slot}.vmdl",
            )
            for index, slot in enumerate(
                (
                    "head_persona_1",
                    "armor_persona_1",
                    "legs_persona_1",
                    "weapon_persona_1",
                )
            )
        )
        selector = item(
            30,
            hero=hero,
            slot="persona_selector",
            visuals=[
                {
                    "type": "entity_model",
                    "asset": hero,
                    "modifier": (
                        "models/heroes/phantom_assassin_persona/"
                        "phantom_assassin_persona.vmdl"
                    ),
                }
            ],
        )
        records = {
            record.item_id: record
            for record in (
                *normal_defaults,
                *persona_defaults,
                *persona_cosmetics,
                selector,
            )
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/phantom_assassin/phantom_assassin.vmdl"},
            [],
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}
        expected_sources = {
            "head_persona_1": (
                "models/heroes/phantom_assassin/phantom_assassin_helmet.vmdl"
            ),
            "armor_persona_1": (
                "models/heroes/phantom_assassin/phantom_assassin_shoulders.vmdl"
            ),
            "legs_persona_1": (
                "models/heroes/phantom_assassin/phantom_assassin_cape.vmdl"
            ),
            "weapon_persona_1": (
                "models/heroes/phantom_assassin/phantom_assassin_weapon.vmdl"
            ),
        }
        for slot, source in expected_sources.items():
            self.assertEqual(
                by_target[
                    f"models/heroes/phantom_assassin_persona/default_{slot}.vmdl"
                ].source,
                source,
            )
            self.assertEqual(
                by_target[
                    f"models/items/phantom_assassin/cosmetic_{slot}.vmdl"
                ].source,
                source,
            )

        self.assertEqual(
            by_target[
                "models/heroes/phantom_assassin_persona/"
                "phantom_assassin_persona.vmdl"
            ].source,
            "models/heroes/phantom_assassin/phantom_assassin.vmdl",
        )
        self.assertNotIn(
            "models/heroes/phantom_assassin/phantom_assassin_daggers.vmdl",
            {mapping.source for mapping in plan.mappings},
        )
        self.assertEqual(plan.stats["persona_slot_defaults_restored"], 8)
        self.assertEqual(plan.stats["persona_profiles_validated"], 1)
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 4)
        self.assertEqual(plan.stats["persona_profile_slots_unresolved"], 0)

    def test_antimage_persona_uses_reviewed_normal_wearable_slots(self):
        hero = "npc_dota_hero_antimage"
        normal_defaults = tuple(
            item(
                index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=f"models/heroes/antimage/{model}.vmdl",
            )
            for index, (slot, model) in enumerate(
                (
                    ("weapon", "antimage_weapon"),
                    ("offhand_weapon", "antimage_offhand_weapon"),
                    ("head", "antimage_head"),
                    ("armor", "antimage_chest"),
                    ("arms", "antimage_arms"),
                    ("belt", "antimage_belt"),
                ),
                start=1,
            )
        )
        persona_defaults = tuple(
            item(
                10 + index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=f"models/heroes/antimage_female/default_{slot}.vmdl",
            )
            for index, slot in enumerate(
                (
                    "weapon_persona_1",
                    "offhand_weapon_persona_1",
                    "head_persona_1",
                    "armor_persona_1",
                )
            )
        )
        persona_cosmetics = tuple(
            item(
                20 + index,
                hero=hero,
                slot=slot,
                model=f"models/items/antimage_female/cosmetic_{slot}.vmdl",
            )
            for index, slot in enumerate(
                (
                    "weapon_persona_1",
                    "offhand_weapon_persona_1",
                    "head_persona_1",
                    "armor_persona_1",
                )
            )
        )
        selector = item(
            30,
            hero=hero,
            slot="persona_selector",
            visuals=[
                {
                    "type": "entity_model",
                    "asset": hero,
                    "modifier": (
                        "models/heroes/antimage_female/antimage_female.vmdl"
                    ),
                }
            ],
        )
        records = {
            record.item_id: record
            for record in (
                *normal_defaults,
                *persona_defaults,
                *persona_cosmetics,
                selector,
            )
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/antimage/antimage.vmdl"},
            [],
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}
        expected_sources = {
            "weapon_persona_1": "models/heroes/antimage/antimage_weapon.vmdl",
            "offhand_weapon_persona_1": (
                "models/heroes/antimage/antimage_offhand_weapon.vmdl"
            ),
            "head_persona_1": "models/heroes/antimage/antimage_head.vmdl",
            "armor_persona_1": "models/heroes/antimage/antimage_chest.vmdl",
        }
        for slot, source in expected_sources.items():
            self.assertEqual(
                by_target[
                    f"models/heroes/antimage_female/default_{slot}.vmdl"
                ].source,
                source,
            )
            self.assertEqual(
                by_target[
                    f"models/items/antimage_female/cosmetic_{slot}.vmdl"
                ].source,
                source,
            )

        self.assertEqual(
            by_target["models/heroes/antimage_female/antimage_female.vmdl"].source,
            "models/heroes/antimage/antimage.vmdl",
        )
        mapping_sources = {mapping.source for mapping in plan.mappings}
        self.assertNotIn("models/heroes/antimage/antimage_arms.vmdl", mapping_sources)
        self.assertNotIn("models/heroes/antimage/antimage_belt.vmdl", mapping_sources)
        self.assertEqual(plan.stats["persona_slot_defaults_restored"], 8)
        self.assertEqual(plan.stats["persona_profiles_validated"], 1)
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 4)
        self.assertEqual(plan.stats["persona_profile_slots_unresolved"], 0)

    def test_morphling_automaton_hides_reviewed_persona_only_slot(self):
        hero = "npc_dota_hero_morphling"
        normal_arms = (
            "models/items/morphling/emperor_of_the_sea_arms/"
            "emperor_of_the_sea_arms.vmdl"
        )
        automaton_back = (
            "models/items/morphling/morphling_automaton/"
            "morphling_automaton_back.vmdl"
        )
        future_neck_style = (
            "models/items/morphling/morphling_automaton/"
            "future_neck_style.vmdl"
        )
        automaton_model = (
            "models/items/morphling/morphling_automaton/"
            "morphling_automaton.vmdl"
        )
        normal_waveform = (
            "particles/units/heroes/hero_morphling/morphling_waveform.vpcf"
        )
        automaton_waveform = (
            "particles/econ/items/morphling/morphling_dark_carnival/"
            "morphling_dark_carnival_waveform.vpcf"
        )
        automaton_arms_refit = (
            "models/items/morphling/emperor_of_the_sea_arms/"
            "emperor_of_the_sea_arms_refit.vmdl"
        )
        records = {
            record.item_id: record
            for record in (
                item(1, hero=hero, slot="arms", baseitem="1"),
                item(2, hero=hero, slot="arms", model=normal_arms),
                item(
                    868,
                    hero=hero,
                    slot="arms_persona_1",
                    baseitem="1",
                ),
                item(
                    870,
                    hero=hero,
                    slot="neck_persona_1",
                    baseitem="1",
                    model=automaton_back,
                ),
                item(
                    900,
                    hero=hero,
                    slot="neck_persona_1",
                    nested_models=[("model_player", future_neck_style)],
                ),
                item(
                    36193,
                    hero=hero,
                    slot="persona_selector",
                    visuals=[
                        {
                            "type": "entity_model",
                            "asset": hero,
                            "modifier": automaton_model,
                        },
                        {
                            "type": "model",
                            "asset": normal_arms,
                            "modifier": automaton_arms_refit,
                        },
                        {
                            "type": "particle",
                            "asset": normal_waveform,
                            "modifier": automaton_waveform,
                        },
                    ],
                ),
            )
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/morphling/morphling.vmdl"},
            [],
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}

        self.assertEqual(
            by_target[automaton_model].source,
            "models/heroes/morphling/morphling.vmdl",
        )
        self.assertEqual(by_target[automaton_back].source, generator.INVISIBLE_MODEL)
        self.assertEqual(
            by_target[automaton_back].reason,
            "persona default wearable hidden by reviewed slot policy",
        )
        self.assertEqual(
            by_target[future_neck_style].source,
            generator.INVISIBLE_MODEL,
        )
        self.assertEqual(
            by_target[future_neck_style].reason,
            "persona style hidden by reviewed slot policy",
        )
        self.assertEqual(by_target[normal_arms].source, generator.INVISIBLE_MODEL)
        self.assertEqual(
            by_target[automaton_arms_refit].source,
            generator.INVISIBLE_MODEL,
        )
        self.assertEqual(by_target[automaton_waveform].source, normal_waveform)
        self.assertEqual(plan.unresolved, [])
        self.assertEqual(plan.stats["persona_slot_defaults_restored"], 0)
        self.assertEqual(plan.stats["persona_slot_models_hidden"], 2)
        self.assertEqual(plan.stats["persona_profiles_validated"], 1)
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 1)
        self.assertEqual(plan.stats["persona_profile_slots_unresolved"], 0)

    def test_morphling_hidden_persona_slot_reports_schema_drift(self):
        hero = "npc_dota_hero_morphling"
        plan = generator.build_plan(
            {},
            {
                "868": item(
                    868,
                    hero=hero,
                    slot="arms_persona_1",
                    baseitem="1",
                )
            },
            {hero: "models/heroes/morphling/morphling.vmdl"},
            [],
        )

        self.assertEqual(plan.stats["persona_profiles_validated"], 0)
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 0)
        self.assertEqual(plan.stats["persona_profile_slots_unresolved"], 1)
        self.assertEqual(len(plan.unresolved), 1)
        self.assertEqual(plan.unresolved[0]["slot"], "neck_persona_1")
        self.assertIsNone(plan.unresolved[0]["fallback_slot"])
        self.assertIn("hidden Persona slot", plan.unresolved[0]["reason"])

    def test_oracle_automaton_restores_all_normal_wearables(self):
        hero = "npc_dota_hero_oracle"
        normal_models = {
            "armor": "models/heroes/oracle/armor.vmdl",
            "back": "models/heroes/oracle/back_item.vmdl",
            "head": "models/heroes/oracle/head_item.vmdl",
            "weapon": "models/heroes/oracle/weapon.vmdl",
        }
        persona_back = (
            "models/items/oracle/oracle_carnival/oracle_carnival_back.vmdl"
        )
        future_back_style = (
            "models/items/oracle/oracle_carnival/future_back_style.vmdl"
        )
        persona_weapon = (
            "models/items/oracle/oracle_carnival/oracle_carnival_weapon.vmdl"
        )
        persona_head = (
            "models/items/oracle/oracle_carnival/oracle_carnival_head.vmdl"
        )
        persona_body = (
            "models/items/oracle/oracle_carnival/oracle_carnival_base_body.vmdl"
        )
        normal_edict = "particles/units/heroes/hero_oracle/oracle_fatesedict.vpcf"
        automaton_edict = (
            "particles/econ/items/oracle/oracle_carnival/"
            "oracle_carnival_fatesedict.vpcf"
        )
        normal_defaults = tuple(
            item(
                index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=model,
            )
            for index, (slot, model) in enumerate(normal_models.items(), start=1)
        )
        records = {
            record.item_id: record
            for record in (
                *normal_defaults,
                item(
                    842,
                    hero=hero,
                    slot="weapon_persona_1",
                    baseitem="1",
                    model=persona_weapon,
                    visuals=[
                        {
                            "type": "particle",
                            "asset": normal_edict,
                            "modifier": automaton_edict,
                        }
                    ],
                ),
                item(
                    844,
                    hero=hero,
                    slot="back_persona_1",
                    baseitem="1",
                    model=persona_back,
                ),
                item(
                    900,
                    hero=hero,
                    slot="back_persona_1",
                    nested_models=[("model_player", future_back_style)],
                ),
                item(
                    924,
                    hero=hero,
                    slot="head_persona_1",
                    baseitem="1",
                    model=persona_head,
                ),
                item(
                    31357,
                    hero=hero,
                    slot="persona_selector",
                    visuals=[
                        {
                            "type": "entity_model",
                            "asset": hero,
                            "modifier": persona_body,
                        }
                    ],
                ),
            )
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/oracle/oracle.vmdl"},
            [],
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}

        self.assertEqual(
            by_target[persona_body].source,
            "models/heroes/oracle/oracle.vmdl",
        )
        self.assertEqual(by_target[persona_weapon].source, normal_models["weapon"])
        self.assertEqual(by_target[persona_back].source, normal_models["back"])
        self.assertEqual(by_target[future_back_style].source, normal_models["back"])
        self.assertEqual(by_target[persona_head].source, normal_models["head"])
        self.assertEqual(by_target[automaton_edict].source, normal_edict)
        self.assertEqual(plan.unresolved, [])
        self.assertEqual(len(plan.model_compositions), 2)
        self.assertEqual(
            {composition.target for composition in plan.model_compositions},
            {persona_back, future_back_style},
        )
        for composition in plan.model_compositions:
            self.assertEqual(composition.primary_source, normal_models["back"])
            self.assertEqual(composition.secondary_source, normal_models["armor"])
            self.assertEqual(composition.mode, "skeleton-union")
            self.assertEqual(composition.additional_parts, ())
        self.assertEqual(plan.stats["persona_slot_defaults_restored"], 4)
        self.assertEqual(plan.stats["persona_profiles_validated"], 1)
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 4)
        self.assertEqual(plan.stats["persona_profile_slots_unresolved"], 0)
        self.assertEqual(plan.stats["persona_model_compositions_planned"], 2)
        self.assertEqual(plan.stats["persona_model_compositions_unresolved"], 0)

    def test_axe_automaton_assembles_normal_wearables_and_additional_model(self):
        hero = "npc_dota_hero_axe"
        normal_models = {
            "weapon": "models/heroes/axe/axe_weapon.vmdl",
            "armor": "models/heroes/axe/axe_armor.vmdl",
            "head": "models/heroes/axe/axe_ponytail.vmdl",
            "belt": "models/heroes/axe/axe_belt.vmdl",
        }
        normal_underwear = (
            "models/items/axe/ti9_jungle_axe/axe_ti9__undie.vmdl"
        )
        persona_weapon = (
            "models/items/axe/axe_carnival/axe_carnival_weapon.vmdl"
        )
        persona_back = "models/items/axe/axe_carnival/axe_carnival_back.vmdl"
        persona_body = "models/items/axe/axe_carnival/axe_carnival_base.vmdl"
        normal_culling = (
            "particles/units/heroes/hero_axe/axe_culling_blade_kill.vpcf"
        )
        automaton_culling = (
            "particles/econ/items/axe/axe_carnival/"
            "axe_carnival_culling_blade_kill.vpcf"
        )
        normal_hunger = "particles/units/heroes/hero_axe/axe_battle_hunger.vpcf"
        automaton_hunger = (
            "particles/econ/items/axe/axe_carnival/"
            "axe_carnival_battle_hunger.vpcf"
        )
        normal_defaults = tuple(
            item(
                index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=model,
                visuals=(
                    [{"type": "additional_wearable", "asset": normal_underwear}]
                    if slot == "belt"
                    else None
                ),
            )
            for index, (slot, model) in enumerate(normal_models.items(), start=1)
        )
        records = {
            record.item_id: record
            for record in (
                *normal_defaults,
                item(
                    896,
                    hero=hero,
                    slot="weapon_persona_1",
                    baseitem="1",
                    model=persona_weapon,
                    visuals=[
                        {
                            "type": "particle",
                            "asset": normal_culling,
                            "modifier": automaton_culling,
                        }
                    ],
                ),
                item(
                    898,
                    hero=hero,
                    slot="back_persona_1",
                    baseitem="1",
                    model=persona_back,
                ),
                item(
                    31367,
                    hero=hero,
                    slot="persona_selector",
                    visuals=[
                        {
                            "type": "entity_model",
                            "asset": hero,
                            "modifier": persona_body,
                        },
                        {
                            "type": "particle",
                            "asset": normal_hunger,
                            "modifier": automaton_hunger,
                        },
                    ],
                ),
            )
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/axe/axe.vmdl"},
            [],
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}

        self.assertEqual(
            by_target[persona_body].source,
            "models/heroes/axe/axe.vmdl",
        )
        self.assertEqual(by_target[persona_weapon].source, normal_models["weapon"])
        self.assertEqual(by_target[persona_back].source, normal_models["belt"])
        self.assertEqual(by_target[automaton_culling].source, normal_culling)
        self.assertEqual(by_target[automaton_hunger].source, normal_hunger)
        self.assertEqual(plan.unresolved, [])
        self.assertEqual(len(plan.model_compositions), 1)
        composition = plan.model_compositions[0]
        self.assertEqual(composition.target, persona_back)
        self.assertEqual(composition.primary_source, normal_underwear)
        self.assertEqual(composition.secondary_source, normal_models["armor"])
        self.assertEqual(composition.mode, "skeleton-union")
        self.assertEqual(
            composition.additional_parts,
            (
                generator.ModelCompositionPart(
                    source=normal_models["head"],
                    mode="skeleton-union",
                ),
                generator.ModelCompositionPart(
                    source=normal_models["belt"],
                    mode="skeleton-union",
                ),
            ),
        )
        self.assertEqual(plan.stats["persona_slot_defaults_restored"], 2)
        self.assertEqual(plan.stats["persona_profiles_validated"], 1)
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 3)
        self.assertEqual(plan.stats["persona_profile_slots_unresolved"], 0)
        self.assertEqual(plan.stats["persona_model_compositions_planned"], 1)
        self.assertEqual(plan.stats["persona_model_compositions_unresolved"], 0)

    def test_axe_automaton_reports_missing_default_additional_wearable(self):
        hero = "npc_dota_hero_axe"
        records = {
            record.item_id: record
            for record in (
                item(
                    1,
                    hero=hero,
                    slot="weapon",
                    baseitem="1",
                    model="models/heroes/axe/axe_weapon.vmdl",
                ),
                item(
                    2,
                    hero=hero,
                    slot="armor",
                    baseitem="1",
                    model="models/heroes/axe/axe_armor.vmdl",
                ),
                item(
                    3,
                    hero=hero,
                    slot="head",
                    baseitem="1",
                    model="models/heroes/axe/axe_ponytail.vmdl",
                ),
                item(
                    4,
                    hero=hero,
                    slot="belt",
                    baseitem="1",
                    model="models/heroes/axe/axe_belt.vmdl",
                ),
                item(
                    896,
                    hero=hero,
                    slot="weapon_persona_1",
                    baseitem="1",
                    model="models/items/axe/axe_carnival/weapon.vmdl",
                    visuals=[
                        {
                            "type": "particle",
                            "asset": "particles/units/heroes/hero_axe/kill.vpcf",
                            "modifier": "particles/econ/items/axe/carnival/kill.vpcf",
                        }
                    ],
                ),
                item(
                    898,
                    hero=hero,
                    slot="back_persona_1",
                    baseitem="1",
                    model="models/items/axe/axe_carnival/back.vmdl",
                ),
            )
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/axe/axe.vmdl"},
            [],
        )

        composition_diagnostics = [
            entry
            for entry in plan.unresolved
            if entry["type"] == "persona_slot_model_composition"
        ]
        self.assertEqual(len(composition_diagnostics), 1)
        self.assertEqual(
            composition_diagnostics[0]["primary_additional_wearable_index"],
            0,
        )
        self.assertIn(
            "no current default composition model",
            composition_diagnostics[0]["reason"],
        )
        self.assertEqual(plan.stats["persona_profiles_validated"], 0)
        self.assertEqual(plan.stats["persona_model_compositions_unresolved"], 1)

    def test_legion_commander_automaton_assembles_normal_wearables_and_effects(self):
        hero = "npc_dota_hero_legion_commander"
        normal_models = {
            "weapon": "models/heroes/legion_commander/weapon.vmdl",
            "back": "models/heroes/legion_commander/back.vmdl",
            "head": "models/heroes/legion_commander/head.vmdl",
            "shoulder": "models/heroes/legion_commander/shoulder.vmdl",
            "arms": "models/heroes/legion_commander/arms.vmdl",
        }
        persona_models = {
            "weapon_persona_1": "models/items/legion/carnival/weapon.vmdl",
            "back_persona_1": "models/items/legion/carnival/back.vmdl",
            "misc_persona_1": "models/items/legion/carnival/gears.vmdl",
            "head_persona_1": "models/items/legion/carnival/head.vmdl",
        }
        persona_body = "models/items/legion/carnival/base.vmdl"
        effects = (
            (
                "particles/units/heroes/hero_legion_commander/duel_ring.vpcf",
                "particles/econ/items/legion/carnival/duel_ring.vpcf",
            ),
            (
                "particles/units/heroes/hero_legion_commander/odds.vpcf",
                "particles/units/heroes/hero_legion_commander/carnival_odds.vpcf",
            ),
            (
                "particles/units/heroes/hero_legion_commander/odds_arrows.vpcf",
                "particles/units/heroes/hero_legion_commander/carnival_odds_arrows.vpcf",
            ),
        )
        normal_defaults = tuple(
            item(
                index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=model,
            )
            for index, (slot, model) in enumerate(normal_models.items(), start=1)
        )
        persona_defaults = tuple(
            item(
                20 + index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=model,
            )
            for index, (slot, model) in enumerate(persona_models.items())
        )
        records = {
            record.item_id: record
            for record in (
                *normal_defaults,
                *persona_defaults,
                item(
                    36191,
                    hero=hero,
                    slot="persona_selector",
                    visuals=[
                        {
                            "type": "entity_model",
                            "asset": hero,
                            "modifier": persona_body,
                        },
                        *(
                            {
                                "type": "particle",
                                "asset": source,
                                "modifier": target,
                            }
                            for source, target in effects
                        ),
                    ],
                ),
            )
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/legion_commander/legion_commander.vmdl"},
            [],
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}

        self.assertEqual(
            by_target[persona_body].source,
            "models/heroes/legion_commander/legion_commander.vmdl",
        )
        self.assertEqual(
            by_target[persona_models["weapon_persona_1"]].source,
            normal_models["weapon"],
        )
        self.assertEqual(
            by_target[persona_models["back_persona_1"]].source,
            normal_models["back"],
        )
        self.assertEqual(
            by_target[persona_models["misc_persona_1"]].source,
            normal_models["shoulder"],
        )
        self.assertEqual(
            by_target[persona_models["head_persona_1"]].source,
            normal_models["head"],
        )
        for source, target in effects:
            self.assertEqual(by_target[target].source, source)
        self.assertEqual(plan.unresolved, [])
        self.assertEqual(len(plan.model_compositions), 1)
        composition = plan.model_compositions[0]
        self.assertEqual(composition.target, persona_models["misc_persona_1"])
        self.assertEqual(composition.primary_source, normal_models["shoulder"])
        self.assertEqual(composition.secondary_source, normal_models["arms"])
        self.assertEqual(composition.mode, "skeleton-union")
        self.assertEqual(composition.additional_parts, ())
        self.assertEqual(plan.stats["persona_slot_defaults_restored"], 4)
        self.assertEqual(plan.stats["persona_profiles_validated"], 1)
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 4)
        self.assertEqual(plan.stats["persona_profile_slots_unresolved"], 0)
        self.assertEqual(plan.stats["persona_model_compositions_planned"], 1)
        self.assertEqual(plan.stats["persona_model_compositions_unresolved"], 0)

    def test_bristleback_automaton_restores_body_and_declared_effects(self):
        hero = "npc_dota_hero_bristleback"
        normal_models = {
            "weapon": "models/heroes/bristleback/bristleback_weapon.vmdl",
            "back": "models/heroes/bristleback/bristleback_back.vmdl",
            "head": "models/heroes/bristleback/bristleback_head.vmdl",
            "arms": "models/heroes/bristleback/bristleback_bracer.vmdl",
            "neck": "models/heroes/bristleback/bristleback_necklace.vmdl",
        }
        persona_models = {
            "weapon_persona_1": (
                "models/items/bristleback/bristlebot/bristlebot_weapon.vmdl"
            ),
            "back_persona_1": (
                "models/items/bristleback/bristlebot/bristlebot_back.vmdl"
            ),
            "head_persona_1": (
                "models/items/bristleback/bristlebot/bristlebot_head.vmdl"
            ),
        }
        persona_body = "models/items/bristleback/bristlebot/bristlebot.vmdl"
        effects = (
            (
                "particles/units/heroes/hero_bristleback/"
                "bristleback_viscous_nasal_goo.vpcf",
                "particles/econ/items/bristleback/bristleback_dark_carnival/"
                "bristleback_carnival_nasal_goo_proj.vpcf",
            ),
            (
                "particles/units/heroes/hero_bristleback/"
                "bristleback_viscous_nasal_goo_debuff.vpcf",
                "particles/econ/items/bristleback/bristleback_dark_carnival/"
                "bristleback_carnival_nasal_goo_debuff.vpcf",
            ),
            (
                "particles/units/heroes/hero_bristleback/"
                "bristleback_quill_spray.vpcf",
                "particles/econ/items/bristleback/bristleback_dark_carnival/"
                "bristleback_carnival_quill_spray.vpcf",
            ),
            (
                "particles/units/heroes/hero_bristleback/"
                "bristleback_quill_spray_hit.vpcf",
                "particles/econ/items/bristleback/bristleback_dark_carnival/"
                "bristleback_dark_carnival_spikey_quill_spray_hit.vpcf",
            ),
            (
                "particles/units/heroes/hero_bristleback/"
                "bristleback_quill_spray_hit_creep.vpcf",
                "particles/econ/items/bristleback/bristleback_dark_carnival/"
                "bristleback_dark_carnival_quill_spray_hit_creep.vpcf",
            ),
            (
                "particles/units/heroes/hero_bristleback/"
                "bristleback_quill_spray_conical.vpcf",
                "particles/econ/items/bristleback/bristleback_dark_carnival/"
                "bristleback_carnival_quill_spray_conical.vpcf",
            ),
            (
                "particles/units/heroes/hero_bristleback/"
                "bristleback_warpath.vpcf",
                "particles/econ/items/bristleback/bristleback_dark_carnival/"
                "bristleback_carnival_warpath.vpcf",
            ),
            (
                "particles/units/heroes/hero_bristleback/"
                "bristleback_hairball.vpcf",
                "particles/econ/items/bristleback/bristleback_dark_carnival/"
                "bristleback_dark_carnival_hairball.vpcf",
            ),
        )
        normal_defaults = tuple(
            item(
                index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=model,
            )
            for index, (slot, model) in enumerate(normal_models.items(), start=1)
        )
        persona_defaults = tuple(
            item(
                20 + index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=model,
            )
            for index, (slot, model) in enumerate(persona_models.items())
        )
        records = {
            record.item_id: record
            for record in (
                *normal_defaults,
                *persona_defaults,
                item(
                    36214,
                    hero=hero,
                    slot="persona_selector",
                    visuals=[
                        {
                            "type": "entity_model",
                            "asset": hero,
                            "modifier": persona_body,
                        },
                        *(
                            {
                                "type": "particle",
                                "asset": source,
                                "modifier": target,
                            }
                            for source, target in effects
                        ),
                    ],
                ),
            )
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/bristleback/bristleback.vmdl"},
            [],
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}

        self.assertEqual(
            by_target[persona_body].source,
            "models/heroes/bristleback/bristleback.vmdl",
        )
        self.assertEqual(
            by_target[persona_models["weapon_persona_1"]].source,
            normal_models["weapon"],
        )
        self.assertEqual(
            by_target[persona_models["back_persona_1"]].source,
            normal_models["back"],
        )
        self.assertEqual(
            by_target[persona_models["head_persona_1"]].source,
            normal_models["head"],
        )
        for source, target in effects:
            self.assertEqual(by_target[target].source, source)
        self.assertEqual(plan.unresolved, [])
        self.assertEqual(plan.stats["persona_profiles_validated"], 1)
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 5)
        self.assertEqual(plan.stats["persona_profile_slots_unresolved"], 0)
        self.assertEqual(plan.stats["persona_model_compositions_planned"], 1)
        composition = plan.model_compositions[0]
        self.assertEqual(composition.target, persona_models["back_persona_1"])
        self.assertEqual(composition.primary_source, normal_models["back"])
        self.assertEqual(composition.secondary_source, normal_models["arms"])
        self.assertEqual(
            composition.additional_parts,
            (
                generator.ModelCompositionPart(
                    source=normal_models["neck"],
                    mode="skeleton-union",
                ),
            ),
        )

    def test_lich_automaton_restores_normal_wearables_and_hides_hook_effects(self):
        hero = "npc_dota_hero_lich"
        normal_models = {
            "arms": "models/heroes/lich/lich_bracer.vmdl",
            "back": "models/heroes/lich/lich_horns.vmdl",
            "belt": "models/heroes/lich/lich_dress.vmdl",
            "neck": "models/heroes/lich/lich_neck_rock.vmdl",
        }
        persona_root = "models/items/lich/dark_carnival_lich"
        persona_models = {
            "arms_persona_1": f"{persona_root}/dark_carnival_lich_arms.vmdl",
            "neck_persona_1": f"{persona_root}/dark_carnival_lich_neck.vmdl",
            "misc_persona_1": f"{persona_root}/dark_carnival_lich_gears.vmdl",
            "weapon_persona_1": f"{persona_root}/dark_carnival_lich_weapon.vmdl",
        }
        persona_body = f"{persona_root}/dark_carnival_lich.vmdl"
        effect_root = "particles/econ/items/lich/lich_carnival"
        chain_frost = (
            "particles/units/heroes/hero_lich/lich_chain_frost.vpcf",
            f"{effect_root}/abilities/lich_carnival_chain_frost.vpcf",
        )
        gaze = (
            "particles/units/heroes/hero_lich/lich_gaze.vpcf",
            f"{effect_root}/abilities/lich_carnival_immortal_gaze.vpcf",
        )
        frost_nova = (
            "particles/units/heroes/hero_lich/lich_frost_nova.vpcf",
            f"{effect_root}/abilities/lich_carnival_frostnova.vpcf",
        )
        hand_orb = f"{effect_root}/lich_carnival_ambient_hand_orb.vpcf"
        hook_visuals = {
            "arms_persona_1": [
                {"type": "particle", "asset": chain_frost[0], "modifier": chain_frost[1]}
            ],
            "neck_persona_1": [
                {"type": "particle", "asset": frost_nova[0], "modifier": frost_nova[1]}
            ],
            "weapon_persona_1": [{"type": "particle_create", "modifier": hand_orb}],
        }
        normal_defaults = tuple(
            item(index, hero=hero, slot=slot, baseitem="1", model=model)
            for index, (slot, model) in enumerate(normal_models.items(), start=1)
        )
        persona_defaults = tuple(
            item(
                20 + index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=model,
                visuals=hook_visuals.get(slot),
            )
            for index, (slot, model) in enumerate(persona_models.items())
        )
        records = {
            record.item_id: record
            for record in (
                *normal_defaults,
                *persona_defaults,
                # The Automaton head hook has no model, only effect rules.
                item(
                    879,
                    hero=hero,
                    slot="head_persona_1",
                    baseitem="1",
                    visuals=[
                        {"type": "particle", "asset": gaze[0], "modifier": gaze[1]}
                    ],
                ),
                item(
                    36192,
                    hero=hero,
                    slot="persona_selector",
                    visuals=[
                        {
                            "type": "entity_model",
                            "asset": hero,
                            "modifier": persona_body,
                        }
                    ],
                ),
            )
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/lich/lich.vmdl"},
            [],
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}

        self.assertEqual(by_target[persona_body].source, "models/heroes/lich/lich.vmdl")
        for persona_slot, normal_slot in (
            ("arms_persona_1", "arms"),
            ("neck_persona_1", "neck"),
            ("misc_persona_1", "back"),
            ("weapon_persona_1", "belt"),
        ):
            with self.subTest(persona_slot=persona_slot):
                self.assertEqual(
                    by_target[persona_models[persona_slot]].source,
                    normal_models[normal_slot],
                )
        for source, target in (chain_frost, gaze, frost_nova):
            self.assertEqual(by_target[target].source, source)
        self.assertEqual(by_target[hand_orb].source, generator.NEUTRAL_PARTICLE)
        self.assertEqual(plan.unresolved, [])
        self.assertEqual(plan.model_compositions, [])
        self.assertEqual(plan.stats["persona_slot_defaults_restored"], 4)
        self.assertEqual(plan.stats["persona_profiles_validated"], 1)
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 8)
        self.assertEqual(plan.stats["persona_profile_slots_unresolved"], 0)

    def test_pugna_automaton_assembles_gear_hook_and_restores_nether_ward(self):
        hero = "npc_dota_hero_pugna"
        normal_models = {
            "arms": "models/heroes/pugna/pugna_bracers.vmdl",
            "back": "models/heroes/pugna/pugna_cape.vmdl",
            "belt": "models/heroes/pugna/pugna_belt.vmdl",
            "head": "models/heroes/pugna/pugna_head.vmdl",
            "shoulder": "models/heroes/pugna/pugna_shoulder.vmdl",
            "weapon": "models/heroes/pugna/pugna_weapon.vmdl",
        }
        persona_root = "models/items/pugna/pugna_carnival"
        persona_models = {
            "arms_persona_1": f"{persona_root}/pugna_carnival_arms.vmdl",
            "head_persona_1": f"{persona_root}/pugna_carnival_head.vmdl",
            "weapon_persona_1": f"{persona_root}/pugna_carnival_weapon.vmdl",
            "misc_persona_1": f"{persona_root}/pugna_carnival_gears.vmdl",
        }
        normal_ward = "models/heroes/pugna/pugna_ward.vmdl"
        persona_ward = f"{persona_root}/pugna_carnival_ward.vmdl"
        life_drain = (
            "particles/units/heroes/hero_pugna/pugna_life_drain.vpcf",
            "particles/econ/items/pugna/dark_carnival/pugna_carnival_life_drain.vpcf",
        )
        nether_blast = (
            "particles/units/heroes/hero_pugna/pugna_netherblast.vpcf",
            "particles/econ/items/pugna/dark_carnival/pugna_carnival_netherblast.vpcf",
        )
        claw_zap = (
            "particles/econ/items/pugna/pugna_dark_carnival/"
            "pugna_dark_carnival_claw_zap.vpcf"
        )
        hook_visuals = {
            "arms_persona_1": [{"type": "particle_create", "modifier": claw_zap}],
            "head_persona_1": [
                {"type": "particle", "asset": life_drain[0], "modifier": life_drain[1]}
            ],
            "weapon_persona_1": [
                {
                    "type": "particle",
                    "asset": nether_blast[0],
                    "modifier": nether_blast[1],
                }
            ],
        }
        normal_defaults = tuple(
            item(index, hero=hero, slot=slot, baseitem="1", model=model)
            for index, (slot, model) in enumerate(normal_models.items(), start=1)
        )
        persona_defaults = tuple(
            item(
                20 + index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=model,
                visuals=hook_visuals.get(slot),
            )
            for index, (slot, model) in enumerate(persona_models.items())
        )
        records = {
            record.item_id: record
            for record in (
                *normal_defaults,
                *persona_defaults,
                item(
                    33973,
                    hero=hero,
                    slot="ability3_persona_1",
                    baseitem="1",
                    visuals=[
                        {
                            "type": "entity_model",
                            "asset": "npc_dota_pugna_nether_ward",
                            "modifier": persona_ward,
                        }
                    ],
                ),
            )
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/pugna/pugna.vmdl"},
            [],
            unit_models={"npc_dota_pugna_nether_ward": normal_ward},
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}

        for persona_slot, normal_slot in (
            ("arms_persona_1", "arms"),
            ("head_persona_1", "head"),
            ("weapon_persona_1", "weapon"),
            ("misc_persona_1", "back"),
        ):
            with self.subTest(persona_slot=persona_slot):
                self.assertEqual(
                    by_target[persona_models[persona_slot]].source,
                    normal_models[normal_slot],
                )
        self.assertEqual(by_target[persona_ward].source, normal_ward)
        for source, target in (life_drain, nether_blast):
            self.assertEqual(by_target[target].source, source)
        self.assertEqual(by_target[claw_zap].source, generator.NEUTRAL_PARTICLE)
        self.assertEqual(plan.unresolved, [])
        self.assertEqual(len(plan.model_compositions), 1)
        composition = plan.model_compositions[0]
        self.assertEqual(composition.target, persona_models["misc_persona_1"])
        self.assertEqual(composition.primary_source, normal_models["back"])
        self.assertEqual(composition.secondary_source, normal_models["shoulder"])
        self.assertEqual(composition.mode, "skeleton-union")
        self.assertEqual(
            composition.additional_parts,
            (
                generator.ModelCompositionPart(
                    source=normal_models["belt"],
                    mode="skeleton-union",
                ),
            ),
        )
        self.assertEqual(plan.stats["persona_profiles_validated"], 1)
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 8)
        self.assertEqual(plan.stats["persona_profile_slots_unresolved"], 0)
        self.assertEqual(plan.stats["persona_model_compositions_planned"], 1)

    def test_sven_automaton_restores_every_normal_wearable(self):
        hero = "npc_dota_hero_sven"
        normal_models = {
            "arms": "models/heroes/sven/sven_gauntlet.vmdl",
            "belt": "models/heroes/sven/sven_belt.vmdl",
            "head": "models/heroes/sven/sven_mask.vmdl",
            "shoulder": "models/heroes/sven/sven_shoulder.vmdl",
            "weapon": "models/heroes/sven/sven_sword.vmdl",
        }
        persona_root = "models/items/sven/dark_carnival_sven"
        persona_models = {
            "head_persona_1": f"{persona_root}/dark_carnival_sven_head.vmdl",
            "belt_persona_1": f"{persona_root}/dark_carnival_sven_belt.vmdl",
            "shoulder_persona_1": f"{persona_root}/dark_carnival_sven_shoulders.vmdl",
            "weapon_persona_1": f"{persona_root}/dark_carnival_sven_weapon.vmdl",
            "back_persona_1": f"{persona_root}/dark_carnival_sven_back_gears.vmdl",
        }
        attack_blur = (
            "particles/units/heroes/hero_sven/sven_attack_blur.vpcf",
            "particles/econ/items/sven/dark_carnival/sven_carnival_attack_blur.vpcf",
        )
        loadout = (
            "particles/units/heroes/hero_sven/sven_loadout.vpcf",
            "particles/econ/items/sven/dark_carnival/sven_carnival_loadout.vpcf",
        )
        hook_visuals = {
            "weapon_persona_1": [
                {"type": "particle", "asset": attack_blur[0], "modifier": attack_blur[1]}
            ],
            "head_persona_1": [
                {"type": "particle", "asset": loadout[0], "modifier": loadout[1]}
            ],
        }
        records = {
            record.item_id: record
            for record in (
                *(
                    item(index, hero=hero, slot=slot, baseitem="1", model=model)
                    for index, (slot, model) in enumerate(
                        normal_models.items(), start=1
                    )
                ),
                *(
                    item(
                        20 + index,
                        hero=hero,
                        slot=slot,
                        baseitem="1",
                        model=model,
                        visuals=hook_visuals.get(slot),
                    )
                    for index, (slot, model) in enumerate(persona_models.items())
                ),
            )
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/sven/sven.vmdl"},
            [],
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}

        for persona_slot, normal_slot in (
            ("head_persona_1", "head"),
            ("belt_persona_1", "belt"),
            ("shoulder_persona_1", "shoulder"),
            ("weapon_persona_1", "weapon"),
            ("back_persona_1", "arms"),
        ):
            with self.subTest(persona_slot=persona_slot):
                self.assertEqual(
                    by_target[persona_models[persona_slot]].source,
                    normal_models[normal_slot],
                )
        for source, target in (attack_blur, loadout):
            self.assertEqual(by_target[target].source, source)
        self.assertEqual(plan.unresolved, [])
        self.assertEqual(plan.model_compositions, [])
        self.assertEqual(plan.stats["persona_profiles_validated"], 1)
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 7)

    def test_tidehunter_automaton_assembles_back_hook_and_restores_anchor_unit(self):
        hero = "npc_dota_hero_tidehunter"
        normal_models = {
            "arms": "models/heroes/tidehunter/tidehunter_bracer.vmdl",
            "belt": "models/heroes/tidehunter/tidehunter_belt.vmdl",
            "offhand_weapon": "models/heroes/tidehunter/tidehunter_fish.vmdl",
            "weapon": "models/heroes/tidehunter/tidehunter_anchor.vmdl",
        }
        persona_root = "models/items/tidehunter/tidehunter_carnival"
        persona_back = f"{persona_root}/tidehunter_carnival_back.vmdl"
        persona_weapon = f"{persona_root}/tidehunter_carnival_weapon.vmdl"
        anchor_unit = "npc_dota_unit_tidehunter_anchor"
        normal_chain = "particles/models/heroes/tidehunter/tidehunter_chain_model.vmdl"
        persona_chain = (
            "particles/models/heroes/tidehunter/tidehunter_carnival_chain_model.vmdl"
        )
        key_ambient = (
            "particles/econ/items/tidehunter/tidehunter_carnival/"
            "tidehunter_carnival_ambient__keyweapon.vpcf"
        )
        ravage = (
            "particles/units/heroes/hero_tidehunter/tidehunter_spell_ravage.vpcf",
            "particles/econ/items/tidehunter/dark_carnival/tidehunter_carnival_ravage.vpcf",
        )
        gush = (
            "particles/units/heroes/hero_tidehunter/tidehunter_gush.vpcf",
            "particles/econ/items/tidehunter/dark_carnival/tidehunter_carnival_gush.vpcf",
        )
        records = {
            record.item_id: record
            for record in (
                *(
                    item(index, hero=hero, slot=slot, baseitem="1", model=model)
                    for index, (slot, model) in enumerate(
                        normal_models.items(), start=1
                    )
                ),
                item(
                    836,
                    hero=hero,
                    slot="back_persona_1",
                    baseitem="1",
                    model=persona_back,
                    visuals=[
                        {"type": "particle", "asset": ravage[0], "modifier": ravage[1]}
                    ],
                ),
                item(
                    837,
                    hero=hero,
                    slot="weapon_persona_1",
                    baseitem="1",
                    model=persona_weapon,
                    visuals=[
                        {"type": "particle_create", "modifier": key_ambient},
                        {
                            "type": "entity_model",
                            "asset": anchor_unit,
                            "modifier": persona_chain,
                        },
                    ],
                ),
                item(
                    894,
                    hero=hero,
                    slot="head_persona_1",
                    baseitem="1",
                    visuals=[
                        {"type": "particle", "asset": gush[0], "modifier": gush[1]}
                    ],
                ),
            )
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/tidehunter/tidehunter.vmdl"},
            [],
            unit_models={anchor_unit: normal_chain},
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}

        self.assertEqual(by_target[persona_weapon].source, normal_models["weapon"])
        self.assertEqual(
            by_target[persona_back].source,
            normal_models["offhand_weapon"],
        )
        self.assertEqual(by_target[persona_chain].source, normal_chain)
        self.assertEqual(by_target[key_ambient].source, generator.NEUTRAL_PARTICLE)
        for source, target in (ravage, gush):
            self.assertEqual(by_target[target].source, source)
        self.assertEqual(plan.unresolved, [])
        self.assertEqual(len(plan.model_compositions), 1)
        composition = plan.model_compositions[0]
        self.assertEqual(composition.target, persona_back)
        self.assertEqual(composition.primary_source, normal_models["offhand_weapon"])
        self.assertEqual(composition.secondary_source, normal_models["belt"])
        self.assertEqual(composition.mode, "skeleton-union")
        self.assertEqual(
            composition.additional_parts,
            (
                generator.ModelCompositionPart(
                    source=normal_models["arms"],
                    mode="skeleton-union",
                ),
            ),
        )
        self.assertEqual(plan.stats["persona_profiles_validated"], 1)
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 6)

    def test_invoker_persona_restores_adult_wearables_and_forge_spirit(self):
        hero = "npc_dota_hero_invoker"
        normal_defaults = tuple(
            item(
                index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=f"models/heroes/invoker/{model}.vmdl",
            )
            for index, (slot, model) in enumerate(
                (
                    ("body_head", "invoker_head"),
                    ("head", "invoker_hair"),
                    ("shoulder", "invoker_shoulder"),
                    ("back", "invoker_cape"),
                    ("arms", "invoker_bracer"),
                    ("belt", "invoker_dress"),
                ),
                start=1,
            )
        )
        persona_defaults = tuple(
            item(
                10 + index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=(
                    None
                    if slot == "armor_persona_1"
                    else f"models/heroes/invoker_kid/default_{slot}.vmdl"
                ),
                visuals=(
                    [
                        {
                            "type": "particle_create",
                            "modifier": (
                                "particles/units/heroes/hero_invoker_kid/"
                                "invoker_kid_orbs_loadout.vpcf"
                            ),
                        }
                    ]
                    if slot == "head_persona_1"
                    else None
                ),
            )
            for index, slot in enumerate(
                (
                    "head_persona_1",
                    "shoulder_persona_1",
                    "back_persona_1",
                    "arms_persona_1",
                    "armor_persona_1",
                )
            )
        )
        persona_cosmetics = tuple(
            item(
                20 + index,
                hero=hero,
                slot=slot,
                model=f"models/items/invoker_kid/cosmetic_{slot}.vmdl",
            )
            for index, slot in enumerate(
                (
                    "head_persona_1",
                    "shoulder_persona_1",
                    "back_persona_1",
                    "arms_persona_1",
                    "armor_persona_1",
                )
            )
        )
        selector = item(
            30,
            hero=hero,
            slot="persona_selector",
            visuals=[
                {
                    "type": "entity_model",
                    "asset": hero,
                    "modifier": "models/heroes/invoker_kid/invoker_kid.vmdl",
                }
            ],
        )
        summon = item(
            31,
            hero=hero,
            slot="summon_persona_1",
            baseitem="1",
            visuals=[
                {
                    "type": "entity_model",
                    "asset": "npc_dota_invoker_forged_spirit",
                    "modifier": (
                        "models/heroes/invoker_kid/"
                        "invoker_kid_trainer_dragon.vmdl"
                    ),
                }
            ],
        )
        records = {
            record.item_id: record
            for record in (
                *normal_defaults,
                *persona_defaults,
                *persona_cosmetics,
                selector,
                summon,
            )
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/invoker/invoker.vmdl"},
            [],
            unit_models={
                "npc_dota_invoker_forged_spirit": (
                    "models/heroes/invoker/forge_spirit.vmdl"
                )
            },
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}
        expected_sources = {
            "head_persona_1": "models/heroes/invoker/invoker_hair.vmdl",
            "shoulder_persona_1": "models/heroes/invoker/invoker_shoulder.vmdl",
            "back_persona_1": "models/heroes/invoker/invoker_cape.vmdl",
            "arms_persona_1": "models/heroes/invoker/invoker_dress.vmdl",
            "armor_persona_1": (
                "models/heroes/invoker/invoker_bracer.vmdl"
            ),
        }
        for slot, source in expected_sources.items():
            self.assertEqual(
                by_target[
                    f"models/items/invoker_kid/cosmetic_{slot}.vmdl"
                ].source,
                source,
            )
            if slot != "armor_persona_1":
                self.assertEqual(
                    by_target[
                        f"models/heroes/invoker_kid/default_{slot}.vmdl"
                    ].source,
                    source,
                )

        self.assertEqual(
            by_target["models/heroes/invoker_kid/invoker_kid.vmdl"].source,
            "models/heroes/invoker/invoker.vmdl",
        )
        self.assertEqual(
            by_target[
                "models/heroes/invoker_kid/invoker_kid_trainer_dragon.vmdl"
            ].source,
            "models/heroes/invoker/forge_spirit.vmdl",
        )
        self.assertEqual(len(plan.model_compositions), 2)
        self.assertEqual(
            {composition.target for composition in plan.model_compositions},
            {
                "models/heroes/invoker_kid/default_head_persona_1.vmdl",
                "models/items/invoker_kid/cosmetic_head_persona_1.vmdl",
            },
        )
        for composition in plan.model_compositions:
            self.assertEqual(
                composition.primary_source,
                "models/heroes/invoker/invoker_hair.vmdl",
            )
            self.assertEqual(
                composition.secondary_source,
                "models/heroes/invoker/invoker_head.vmdl",
            )
            self.assertEqual(composition.slot, "head_persona_1")
            self.assertEqual(composition.mode, "skeleton-overlay")
        self.assertEqual(len(plan.model_attachment_offsets), 1)
        adjustment = plan.model_attachment_offsets[0]
        self.assertEqual(
            adjustment.source,
            "models/heroes/invoker_kid/invoker_kid_orbs_loadout.vmdl",
        )
        self.assertEqual(adjustment.target, adjustment.source)
        self.assertEqual(
            adjustment.attachments,
            ("attach_orb1", "attach_orb2", "attach_orb3"),
        )
        self.assertEqual(adjustment.offset, (0.0, 0.0, 40.0))
        self.assertEqual(plan.stats["persona_slot_defaults_restored"], 9)
        self.assertEqual(plan.stats["persona_profiles_validated"], 1)
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 6)
        self.assertEqual(plan.stats["persona_profile_slots_unresolved"], 0)
        self.assertEqual(plan.stats["persona_model_compositions_planned"], 2)
        self.assertEqual(plan.stats["persona_model_compositions_unresolved"], 0)
        self.assertEqual(plan.stats["persona_attachment_offsets_planned"], 1)
        self.assertEqual(plan.stats["persona_attachment_offsets_unresolved"], 0)

    def test_pudge_persona_uses_reviewed_normal_wearable_slots(self):
        hero = "npc_dota_hero_pudge"
        normal_defaults = tuple(
            item(
                index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=f"models/heroes/pudge/{model}.vmdl",
            )
            for index, (slot, model) in enumerate(
                (
                    ("weapon", "righthook"),
                    ("offhand_weapon", "leftweapon"),
                    ("head", "hair"),
                    ("shoulder", "leftarm"),
                    ("back", "back"),
                    ("arms", "bracer"),
                    ("belt", "belt"),
                ),
                start=1,
            )
        )
        persona_defaults = tuple(
            item(
                10 + index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=f"models/heroes/pudge_cute/default_{slot}.vmdl",
            )
            for index, slot in enumerate(
                (
                    "weapon_persona_1",
                    "offhand_weapon_persona_1",
                    "head_persona_1",
                    "arms_persona_1",
                    "armor_persona_1",
                )
            )
        )
        persona_cosmetics = tuple(
            item(
                20 + index,
                hero=hero,
                slot=slot,
                model=f"models/items/pudge_cute/cosmetic_{slot}.vmdl",
            )
            for index, slot in enumerate(
                (
                    "weapon_persona_1",
                    "offhand_weapon_persona_1",
                    "head_persona_1",
                    "arms_persona_1",
                    "armor_persona_1",
                )
            )
        )
        selector = item(
            30,
            hero=hero,
            slot="persona_selector",
            visuals=[
                {
                    "type": "entity_model",
                    "asset": hero,
                    "modifier": "models/heroes/pudge_cute/pudge_cute.vmdl",
                }
            ],
        )
        records = {
            record.item_id: record
            for record in (
                *normal_defaults,
                *persona_defaults,
                *persona_cosmetics,
                selector,
            )
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/pudge/pudge.vmdl"},
            [],
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}
        expected_sources = {
            "weapon_persona_1": "models/heroes/pudge/righthook.vmdl",
            "offhand_weapon_persona_1": "models/heroes/pudge/leftweapon.vmdl",
            "head_persona_1": "models/heroes/pudge/hair.vmdl",
            "arms_persona_1": "models/heroes/pudge/leftarm.vmdl",
            "armor_persona_1": "models/heroes/pudge/back.vmdl",
        }
        for slot, source in expected_sources.items():
            self.assertEqual(
                by_target[f"models/heroes/pudge_cute/default_{slot}.vmdl"].source,
                source,
            )
            self.assertEqual(
                by_target[f"models/items/pudge_cute/cosmetic_{slot}.vmdl"].source,
                source,
            )

        self.assertEqual(
            by_target["models/heroes/pudge_cute/pudge_cute.vmdl"].source,
            "models/heroes/pudge/pudge.vmdl",
        )
        mapping_sources = {mapping.source for mapping in plan.mappings}
        self.assertNotIn("models/heroes/pudge/bracer.vmdl", mapping_sources)
        self.assertNotIn("models/heroes/pudge/belt.vmdl", mapping_sources)
        self.assertEqual(plan.stats["persona_slot_defaults_restored"], 10)
        self.assertEqual(plan.stats["persona_profiles_validated"], 1)
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 5)
        self.assertEqual(plan.stats["persona_profile_slots_unresolved"], 0)

    def test_dragon_knight_persona_restores_human_slots_and_dragon_form(self):
        hero = "npc_dota_hero_dragon_knight"
        normal_defaults = tuple(
            item(
                index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=f"models/heroes/dragon_knight/{model}.vmdl",
            )
            for index, (slot, model) in enumerate(
                (
                    ("head", "helmet"),
                    ("weapon", "weapon"),
                    ("offhand_weapon", "shield"),
                    ("shoulder", "shoulders"),
                    ("arms", "bracers"),
                    ("back", "skirt"),
                ),
                start=1,
            )
        )
        persona_defaults = tuple(
            item(
                10 + index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=(
                    f"models/heroes/dragon_knight_persona/default_{slot}.vmdl"
                ),
            )
            for index, slot in enumerate(
                ("head_persona_1", "weapon_persona_1", "armor_persona_1")
            )
        )
        persona_cosmetics = tuple(
            item(
                20 + index,
                hero=hero,
                slot=slot,
                model=f"models/items/dragon_knight/cosmetic_{slot}.vmdl",
            )
            for index, slot in enumerate(
                ("head_persona_1", "weapon_persona_1", "armor_persona_1")
            )
        )
        selector = item(
            30,
            hero=hero,
            slot="persona_selector",
            visuals=[
                {
                    "type": "entity_model",
                    "asset": hero,
                    "modifier": (
                        "models/heroes/dragon_knight_persona/dk_persona_base.vmdl"
                    ),
                }
            ],
        )
        shapeshift = item(
            31,
            hero=hero,
            slot="shapeshift_persona_1",
            baseitem="1",
            visuals=[
                {
                    "type": "hero_model_change",
                    "asset": (
                        "models/heroes/dragon_knight/dragon_knight_dragon.vmdl"
                    ),
                    "modifier": (
                        "models/heroes/dragon_knight_persona/"
                        "dk_persona_dragon.vmdl"
                    ),
                }
            ],
        )
        records = {
            record.item_id: record
            for record in (
                *normal_defaults,
                *persona_defaults,
                *persona_cosmetics,
                selector,
                shapeshift,
            )
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/dragon_knight/dragon_knight.vmdl"},
            [],
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}
        expected_sources = {
            "head_persona_1": "models/heroes/dragon_knight/helmet.vmdl",
            "weapon_persona_1": "models/heroes/dragon_knight/weapon.vmdl",
            "armor_persona_1": "models/heroes/dragon_knight/shield.vmdl",
        }
        for slot, source in expected_sources.items():
            self.assertEqual(
                by_target[
                    "models/heroes/dragon_knight_persona/"
                    f"default_{slot}.vmdl"
                ].source,
                source,
            )
            self.assertEqual(
                by_target[f"models/items/dragon_knight/cosmetic_{slot}.vmdl"].source,
                source,
            )

        self.assertEqual(
            by_target[
                "models/heroes/dragon_knight_persona/dk_persona_base.vmdl"
            ].source,
            "models/heroes/dragon_knight/dragon_knight.vmdl",
        )
        self.assertEqual(
            by_target[
                "models/heroes/dragon_knight_persona/dk_persona_dragon.vmdl"
            ].source,
            "models/heroes/dragon_knight/dragon_knight_dragon.vmdl",
        )
        mapping_sources = {mapping.source for mapping in plan.mappings}
        self.assertNotIn("models/heroes/dragon_knight/shoulders.vmdl", mapping_sources)
        self.assertNotIn("models/heroes/dragon_knight/bracers.vmdl", mapping_sources)
        self.assertNotIn("models/heroes/dragon_knight/skirt.vmdl", mapping_sources)
        self.assertEqual(plan.stats["persona_slot_defaults_restored"], 6)
        self.assertEqual(plan.stats["persona_profiles_validated"], 1)
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 4)
        self.assertEqual(plan.stats["persona_profile_slots_unresolved"], 0)

    def test_dragon_knight_profile_reports_missing_reviewed_dragon_form(self):
        hero = "npc_dota_hero_dragon_knight"
        normal_defaults = tuple(
            item(
                index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=f"models/heroes/dragon_knight/{model}.vmdl",
            )
            for index, (slot, model) in enumerate(
                (
                    ("head", "helmet"),
                    ("weapon", "weapon"),
                    ("offhand_weapon", "shield"),
                ),
                start=1,
            )
        )
        persona_defaults = tuple(
            item(
                10 + index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=(
                    f"models/heroes/dragon_knight_persona/default_{slot}.vmdl"
                ),
            )
            for index, slot in enumerate(
                ("head_persona_1", "weapon_persona_1", "armor_persona_1")
            )
        )
        records = {
            record.item_id: record
            for record in (*normal_defaults, *persona_defaults)
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/dragon_knight/dragon_knight.vmdl"},
            [],
        )

        profile_issues = [
            issue for issue in plan.unresolved if issue["type"] == "persona_profile"
        ]
        self.assertEqual(len(profile_issues), 1)
        self.assertEqual(profile_issues[0]["slot"], "shapeshift_persona_1")
        self.assertIn("model-changing rule", profile_issues[0]["reason"])
        self.assertEqual(plan.stats["persona_profiles_validated"], 0)
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 3)
        self.assertEqual(plan.stats["persona_profile_slots_unresolved"], 1)

    def test_mirana_persona_restores_mount_and_reviewed_normal_slots(self):
        hero = "npc_dota_hero_mirana"
        normal_defaults = tuple(
            item(
                index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=f"models/heroes/mirana/{model}.vmdl",
            )
            for index, (slot, model) in enumerate(
                (
                    ("mount", "mount"),
                    ("weapon", "bow"),
                    ("head", "head_item"),
                    ("back", "cape"),
                    ("shoulder", "shoulders"),
                    ("arms", "bracers"),
                    ("misc", "quiver"),
                ),
                start=1,
            )
        )
        persona_defaults = tuple(
            item(
                10 + index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=f"models/heroes/mirana_persona/default_{slot}.vmdl",
            )
            for index, slot in enumerate(
                (
                    "mount_persona_1",
                    "weapon_persona_1",
                    "head_persona_1",
                    "back_persona_1",
                    "armor_persona_1",
                )
            )
        )
        persona_cosmetics = tuple(
            item(
                20 + index,
                hero=hero,
                slot=slot,
                model=f"models/items/mirana_persona/cosmetic_{slot}.vmdl",
            )
            for index, slot in enumerate(
                (
                    "mount_persona_1",
                    "weapon_persona_1",
                    "head_persona_1",
                    "back_persona_1",
                    "armor_persona_1",
                )
            )
        )
        selector = item(
            30,
            hero=hero,
            slot="persona_selector",
            visuals=[
                {
                    "type": "entity_model",
                    "asset": hero,
                    "modifier": (
                        "models/heroes/mirana_persona/mirana_persona_base.vmdl"
                    ),
                }
            ],
        )
        dark_moon_armor = item(
            18556,
            hero=hero,
            slot="armor_persona_1",
            model=(
                "models/items/mirana_persona/dark_moon_armor/"
                "dark_moon_armor.vmdl"
            ),
            visuals=[
                {
                    "type": "activity",
                    "asset": "ALL",
                    "modifier": "dark_moon",
                },
                {
                    "type": "model",
                    "asset": (
                        "models/heroes/mirana_persona/default_back_persona_1.vmdl"
                    ),
                    "modifier": (
                        "models/items/mirana_persona/dark_moon_armor/"
                        "mirana_persona_back_dark_moon_refit.vmdl"
                    ),
                },
            ],
        )
        dark_moon_back = item(
            18603,
            hero=hero,
            slot="back_persona_1",
            visuals=[
                {
                    "type": "model",
                    "asset": (
                        "models/heroes/mirana_persona/default_head_persona_1.vmdl"
                    ),
                    "modifier": (
                        "models/items/mirana_persona/dark_moon_armor/"
                        "mirana_persona_head_dark_moon_refit.vmdl"
                    ),
                }
            ],
        )
        records = {
            record.item_id: record
            for record in (
                *normal_defaults,
                *persona_defaults,
                *persona_cosmetics,
                selector,
                dark_moon_armor,
                dark_moon_back,
            )
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/mirana/mirana.vmdl"},
            [],
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}
        expected_sources = {
            "mount_persona_1": "models/heroes/mirana/mount.vmdl",
            "weapon_persona_1": "models/heroes/mirana/bow.vmdl",
            "head_persona_1": "models/heroes/mirana/head_item.vmdl",
            "back_persona_1": "models/heroes/mirana/cape.vmdl",
            "armor_persona_1": "models/heroes/mirana/shoulders.vmdl",
        }
        for slot, source in expected_sources.items():
            self.assertEqual(
                by_target[
                    f"models/heroes/mirana_persona/default_{slot}.vmdl"
                ].source,
                source,
            )
            self.assertEqual(
                by_target[f"models/items/mirana_persona/cosmetic_{slot}.vmdl"].source,
                source,
            )

        self.assertEqual(
            by_target[
                "models/heroes/mirana_persona/mirana_persona_base.vmdl"
            ].source,
            "models/heroes/mirana/mirana.vmdl",
        )
        self.assertEqual(
            by_target[
                "models/items/mirana_persona/dark_moon_armor/"
                "mirana_persona_back_dark_moon_refit.vmdl"
            ].source,
            "models/heroes/mirana/cape.vmdl",
        )
        self.assertEqual(
            by_target[
                "models/items/mirana_persona/dark_moon_armor/"
                "mirana_persona_head_dark_moon_refit.vmdl"
            ].source,
            "models/heroes/mirana/head_item.vmdl",
        )
        self.assertEqual(len(plan.model_compositions), 1)
        composition = plan.model_compositions[0]
        self.assertEqual(composition.item_id, "18603")
        self.assertEqual(composition.hero, hero)
        self.assertEqual(composition.slot, "back_persona_1")
        self.assertEqual(composition.category, generator.CATEGORY_PERSONA_MODELS)
        self.assertEqual(
            composition.primary_source,
            "models/heroes/mirana/head_item.vmdl",
        )
        self.assertEqual(
            composition.secondary_source,
            "models/heroes/mirana/cape.vmdl",
        )
        self.assertEqual(
            composition.target,
            (
                "models/items/mirana_persona/dark_moon_armor/"
                "mirana_persona_head_dark_moon_refit.vmdl"
            ),
        )
        with tempfile.TemporaryDirectory() as temporary:
            report_path = Path(temporary) / "model-plan.json"
            generator.write_plan(plan, report_path)
            report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(
            report["model_compositions"],
            [
                {
                    "primary_source": composition.primary_source,
                    "secondary_source": composition.secondary_source,
                    "target": composition.target,
                    "reason": composition.reason,
                    "category": composition.category,
                    "item_id": composition.item_id,
                    "hero": composition.hero,
                    "slot": composition.slot,
                    "mode": "shared-root",
                    "additional_parts": [],
                }
            ],
        )
        mapping_sources = {mapping.source for mapping in plan.mappings}
        self.assertNotIn("models/heroes/mirana/bracers.vmdl", mapping_sources)
        self.assertNotIn("models/heroes/mirana/quiver.vmdl", mapping_sources)
        self.assertEqual(plan.stats["persona_slot_defaults_restored"], 11)
        self.assertEqual(plan.stats["persona_profiles_validated"], 1)
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 5)
        self.assertEqual(plan.stats["persona_profile_slots_unresolved"], 0)
        self.assertEqual(plan.stats["persona_model_compositions_planned"], 1)
        self.assertEqual(plan.stats["persona_model_compositions_unresolved"], 0)

        unreviewed_back = item(
            99999,
            hero=hero,
            slot="back_persona_1",
            visuals=list(dark_moon_back.visuals),
        )
        without_reviewed_item = {
            item_id: record
            for item_id, record in records.items()
            if item_id != dark_moon_back.item_id
        }
        without_reviewed_item[unreviewed_back.item_id] = unreviewed_back
        unreviewed_plan = generator.build_plan(
            {},
            without_reviewed_item,
            {hero: "models/heroes/mirana/mirana.vmdl"},
            [],
        )
        self.assertEqual(unreviewed_plan.model_compositions, [])
        self.assertEqual(
            unreviewed_plan.stats["persona_model_compositions_unresolved"],
            1,
        )
        self.assertTrue(
            any(
                entry.get("type") == "persona_model_composition"
                and entry.get("item_id") == "18603"
                for entry in unreviewed_plan.unresolved
            )
        )

    def test_persona_profile_reports_schema_drift_and_falls_back_conservatively(self):
        hero = "npc_dota_hero_crystal_maiden"
        fallback_defaults = (
            item(
                1,
                hero=hero,
                slot="back",
                baseitem="1",
                model="models/heroes/crystal_maiden/crystal_maiden_cape.vmdl",
            ),
            item(
                2,
                hero=hero,
                slot="shoulder",
                baseitem="1",
                model="models/heroes/crystal_maiden/crystal_maiden_shoulders.vmdl",
            ),
            item(
                3,
                hero=hero,
                slot="weapon",
                baseitem="1",
                model="models/heroes/crystal_maiden/crystal_maiden_staff.vmdl",
            ),
        )
        persona_defaults = tuple(
            item(
                10 + index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=f"models/heroes/crystal_maiden_persona/default_{slot}.vmdl",
            )
            for index, slot in enumerate(
                (
                    "head_persona_1",
                    "armor_persona_1",
                    "misc_persona_1",
                    "tail_persona_1",
                )
            )
        )
        records = {
            record.item_id: record
            for record in (*fallback_defaults, *persona_defaults)
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/crystal_maiden/crystal_maiden.vmdl"},
            [],
        )

        profile_issues = [
            issue for issue in plan.unresolved if issue["type"] == "persona_profile"
        ]
        self.assertEqual(len(profile_issues), 1)
        self.assertEqual(profile_issues[0]["slot"], "head_persona_1")
        self.assertEqual(profile_issues[0]["fallback_slot"], "head")
        self.assertIn("no current default model", profile_issues[0]["reason"])
        self.assertEqual(plan.stats["persona_profiles_validated"], 0)
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 3)
        self.assertEqual(plan.stats["persona_profile_slots_unresolved"], 1)
        by_target = {mapping.target: mapping for mapping in plan.mappings}
        self.assertEqual(
            by_target[
                "models/heroes/crystal_maiden_persona/default_head_persona_1.vmdl"
            ].source,
            generator.INVISIBLE_MODEL,
        )

    def test_persona_profile_reports_a_removed_persona_slot(self):
        hero = "npc_dota_hero_crystal_maiden"
        base_models = {
            "head": "head_item",
            "back": "crystal_maiden_cape",
            "shoulder": "crystal_maiden_shoulders",
            "weapon": "crystal_maiden_staff",
        }
        fallback_defaults = tuple(
            item(
                index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=f"models/heroes/crystal_maiden/{model}.vmdl",
            )
            for index, (slot, model) in enumerate(base_models.items(), start=1)
        )
        persona_defaults = tuple(
            item(
                10 + index,
                hero=hero,
                slot=slot,
                baseitem="1",
                model=f"models/heroes/crystal_maiden_persona/default_{slot}.vmdl",
            )
            for index, slot in enumerate(
                ("head_persona_1", "armor_persona_1", "misc_persona_1")
            )
        )
        records = {
            record.item_id: record
            for record in (*fallback_defaults, *persona_defaults)
        }

        plan = generator.build_plan(
            {},
            records,
            {hero: "models/heroes/crystal_maiden/crystal_maiden.vmdl"},
            [],
        )

        profile_issues = [
            issue for issue in plan.unresolved if issue["type"] == "persona_profile"
        ]
        self.assertEqual(len(profile_issues), 1)
        self.assertEqual(profile_issues[0]["slot"], "tail_persona_1")
        self.assertIn("absent from the current schema", profile_issues[0]["reason"])
        self.assertEqual(plan.stats["persona_profile_slots_resolved"], 3)
        self.assertEqual(plan.stats["persona_profile_slots_unresolved"], 1)

    def test_missing_slot_default_is_reported_instead_of_hidden(self):
        cosmetic = item(5, slot="weapon", model="models/items/test/weapon.vmdl")
        plan = generator.build_plan({}, {cosmetic.item_id: cosmetic}, {HERO: "models/heroes/test/test.vmdl"}, [])
        self.assertEqual(plan.mappings, [])
        self.assertEqual(plan.unresolved[0]["type"], "wearable")

    def test_integrated_default_slot_hides_cosmetic_model(self):
        default = item(1, slot="head", baseitem="1")
        cosmetic = item(2, slot="head", model="models/items/test/integrated_head.vmdl")

        plan = generator.build_plan(
            {},
            {record.item_id: record for record in (default, cosmetic)},
            {HERO: "models/heroes/test/test.vmdl"},
            [],
        )

        self.assertEqual(plan.mappings[0].source, generator.INVISIBLE_MODEL)
        self.assertEqual(plan.mappings[0].reason, "integrated hero-slot cosmetic hidden")
        self.assertEqual(plan.stats["integrated_slot_cosmetics_hidden"], 1)

    @staticmethod
    def hide_rule(asset, bodygroup, value="1"):
        return {
            "type": "bodygroup_visibility",
            "asset": asset,
            "modifier": bodygroup,
            "value": value,
        }

    def test_hidden_hero_bodygroup_keeps_slot_default_and_restores_hero_model(self):
        default = item(1, slot="head", baseitem="1", model="models/heroes/test/head.vmdl")
        bodygroup = item(
            2,
            slot="head",
            model="models/items/test/bodygroup_head.vmdl",
            visuals=[self.hide_rule("models/heroes/test/test.vmdl", "head")],
        )

        plan = generator.build_plan(
            {},
            {record.item_id: record for record in (default, bodygroup)},
            {HERO: "models/heroes/test/test.vmdl"},
            [],
        )

        by_target = {mapping.target: mapping for mapping in plan.mappings}
        self.assertEqual(len(plan.mappings), 2)
        wearable = by_target["models/items/test/bodygroup_head.vmdl"]
        self.assertEqual(wearable.source, "models/heroes/test/head.vmdl")
        self.assertEqual(wearable.reason, "wearable replaced with slot default")
        self.assertEqual(wearable.restore_bodygroups, ())
        hero_model = by_target["models/heroes/test/test.vmdl"]
        self.assertEqual(hero_model.source, "models/heroes/test/test.vmdl")
        self.assertEqual(hero_model.restore_bodygroups, ("head",))
        self.assertEqual(hero_model.reason, "hidden default hero bodygroups restored")
        self.assertEqual(hero_model.category, generator.CATEGORY_STANDARD_WEARABLES)
        self.assertEqual(hero_model.hero, HERO)
        self.assertFalse(wearable.neutralize_bodygroup)
        self.assertEqual(plan.stats["bodygroup_hero_fallbacks"], 0)
        self.assertEqual(plan.stats["hidden_bodygroup_models_restored"], 1)
        self.assertEqual(plan.stats["hidden_bodygroup_items_restored"], 1)

    def test_hidden_bodygroups_from_several_slots_merge_into_one_hero_patch(self):
        armor = item(1, slot="armor", baseitem="1", model="models/heroes/test/armor.vmdl")
        head = item(2, slot="head", baseitem="1", model="models/heroes/test/hood.vmdl")
        cosmetic_armor = item(
            3,
            slot="armor",
            model="models/items/test/monster_armor.vmdl",
            visuals=[self.hide_rule("models/heroes/test/test.vmdl", "body")],
        )
        cosmetic_head = item(
            4,
            slot="head",
            model="models/items/test/monster_head.vmdl",
            visuals=[self.hide_rule("models/heroes/test/test.vmdl", "head")],
        )

        plan = generator.build_plan(
            {},
            {
                record.item_id: record
                for record in (armor, head, cosmetic_armor, cosmetic_head)
            },
            {HERO: "models/heroes/test/test.vmdl"},
            [],
        )

        by_target = {mapping.target: mapping for mapping in plan.mappings}
        self.assertEqual(
            by_target["models/items/test/monster_armor.vmdl"].source,
            "models/heroes/test/armor.vmdl",
        )
        self.assertEqual(
            by_target["models/items/test/monster_head.vmdl"].source,
            "models/heroes/test/hood.vmdl",
        )
        self.assertEqual(
            by_target["models/heroes/test/test.vmdl"].restore_bodygroups,
            ("body", "head"),
        )
        self.assertEqual(plan.stats["hidden_bodygroup_items_restored"], 2)

    def test_integrated_bodygroup_slot_is_hidden_and_restored_in_hero_model(self):
        default = item(1, slot="head", baseitem="1")
        bodygroup = item(
            2,
            slot="head",
            model="models/items/test/integrated_bodygroup_head.vmdl",
            visuals=[self.hide_rule("models/heroes/test/test.vmdl", "head")],
        )
        no_default = item(
            3,
            slot="tail",
            model="models/items/test/integrated_tail.vmdl",
            visuals=[self.hide_rule("models/heroes/test/test.vmdl", "tail")],
        )

        plan = generator.build_plan(
            {},
            {record.item_id: record for record in (default, bodygroup, no_default)},
            {HERO: "models/heroes/test/test.vmdl"},
            [],
        )

        by_target = {mapping.target: mapping for mapping in plan.mappings}
        for target in (
            "models/items/test/integrated_bodygroup_head.vmdl",
            "models/items/test/integrated_tail.vmdl",
        ):
            self.assertEqual(by_target[target].source, generator.INVISIBLE_MODEL)
            self.assertEqual(by_target[target].reason, "integrated hero-slot cosmetic hidden")
            self.assertFalse(by_target[target].neutralize_bodygroup)
        self.assertEqual(
            by_target["models/heroes/test/test.vmdl"].restore_bodygroups,
            ("head", "tail"),
        )
        self.assertEqual(plan.stats["bodygroup_schema_items_reset"], 0)
        self.assertEqual(plan.stats["bodygroup_sensitive_models_skipped"], 0)

    def test_bodygroup_on_unreplaced_model_keeps_full_hero_fallback(self):
        default = item(1, slot="head", baseitem="1", model="models/heroes/test/head.vmdl")
        bodygroup = item(
            2,
            slot="head",
            model="models/items/test/bodygroup_head.vmdl",
            visuals=[self.hide_rule("models/items/test/unreplaced_body.vmdl", "head")],
        )

        plan = generator.build_plan(
            {},
            {record.item_id: record for record in (default, bodygroup)},
            {HERO: "models/heroes/test/test.vmdl"},
            [],
        )

        self.assertEqual(len(plan.mappings), 1)
        self.assertEqual(plan.mappings[0].source, "models/heroes/test/test.vmdl")
        self.assertEqual(
            plan.mappings[0].reason,
            "bodygroup wearable replaced with full hero fallback",
        )
        self.assertEqual(plan.mappings[0].restore_bodygroups, ())
        self.assertEqual(plan.stats["bodygroup_hero_fallbacks"], 1)
        self.assertEqual(plan.stats["hidden_bodygroup_models_restored"], 0)

    def test_bodygroup_hidden_by_default_item_is_not_restored(self):
        default = item(
            1,
            slot="head",
            baseitem="1",
            model="models/heroes/test/head.vmdl",
            visuals=[self.hide_rule("models/heroes/test/test.vmdl", "head")],
        )
        bodygroup = item(
            2,
            slot="head",
            model="models/items/test/bodygroup_head.vmdl",
            visuals=[self.hide_rule("models/heroes/test/test.vmdl", "head")],
        )

        plan = generator.build_plan(
            {},
            {record.item_id: record for record in (default, bodygroup)},
            {HERO: "models/heroes/test/test.vmdl"},
            [],
        )

        self.assertNotIn(
            "models/heroes/test/test.vmdl",
            {mapping.target for mapping in plan.mappings},
        )
        self.assertEqual(plan.stats["hidden_bodygroup_models_restored"], 0)

    def test_bodygroup_is_not_restored_under_a_disabled_category_cosmetic(self):
        default = item(1, slot="head", baseitem="1", model="models/heroes/test/head.vmdl")
        wearable = item(
            2,
            slot="head",
            model="models/items/test/bodygroup_head.vmdl",
            visuals=[self.hide_rule("models/heroes/test/test.vmdl", "head")],
        )
        special = item(
            3,
            slot="head",
            model="models/items/test/special_head.vmdl",
            visuals=[
                self.hide_rule("models/heroes/test/test.vmdl", "head"),
                {
                    "type": "model",
                    "asset": "models/items/test/special_head.vmdl",
                    "modifier": "models/items/test/special_head_refit.vmdl",
                },
            ],
        )

        plan = generator.build_plan(
            {},
            {record.item_id: record for record in (default, wearable, special)},
            {HERO: "models/heroes/test/test.vmdl"},
            [],
            enabled_categories={generator.CATEGORY_STANDARD_WEARABLES},
        )

        targets = {mapping.target: mapping for mapping in plan.mappings}
        self.assertNotIn("models/heroes/test/test.vmdl", targets)
        self.assertEqual(
            targets["models/items/test/bodygroup_head.vmdl"].reason,
            "bodygroup wearable replaced with full hero fallback",
        )

    def test_alternate_hero_model_replacement_restores_its_hidden_bodygroups(self):
        default = item(1, slot="legs", baseitem="1", model="models/heroes/test/legs.vmdl")
        arcana = item(
            2,
            slot="hero_base",
            visuals=[
                {
                    "type": "entity_model",
                    "asset": HERO,
                    "modifier": "models/items/test/arcana_body.vmdl",
                }
            ],
        )
        legs = item(
            3,
            slot="legs",
            model="models/items/test/monster_legs.vmdl",
            visuals=[
                self.hide_rule("models/items/test/arcana_body.vmdl", "lower_body"),
                self.hide_rule("models/heroes/test/test.vmdl", "lower_body"),
            ],
        )

        plan = generator.build_plan(
            {},
            {record.item_id: record for record in (default, arcana, legs)},
            {HERO: "models/heroes/test/test.vmdl"},
            [],
        )

        by_target = {mapping.target: mapping for mapping in plan.mappings}
        arcana_mapping = by_target["models/items/test/arcana_body.vmdl"]
        self.assertEqual(arcana_mapping.source, "models/heroes/test/test.vmdl")
        self.assertEqual(arcana_mapping.item_id, "2")
        self.assertEqual(arcana_mapping.restore_bodygroups, ("lower_body",))
        self.assertEqual(
            by_target["models/heroes/test/test.vmdl"].restore_bodygroups,
            ("lower_body",),
        )
        self.assertEqual(
            by_target["models/items/test/monster_legs.vmdl"].source,
            "models/heroes/test/legs.vmdl",
        )
        self.assertEqual(plan.stats["hidden_bodygroup_models_restored"], 2)

    def test_bodygroup_rule_showing_the_default_choice_is_ignored(self):
        default = item(1, slot="arms", baseitem="1", model="models/heroes/test/arms.vmdl")
        cosmetic = item(
            2,
            slot="arms",
            model="models/items/test/arms.vmdl",
            visuals=[self.hide_rule("models/heroes/test/test.vmdl", "hand_r", value="0")],
        )

        plan = generator.build_plan(
            {},
            {record.item_id: record for record in (default, cosmetic)},
            {HERO: "models/heroes/test/test.vmdl"},
            [],
        )

        self.assertEqual(
            [mapping.target for mapping in plan.mappings],
            ["models/items/test/arms.vmdl"],
        )

    def test_skin_material_cleanup_keeps_hero_bodygroup_restoration(self):
        restoration = generator.Mapping(
            source="models/heroes/test/test.vmdl",
            target="models/heroes/test/test.vmdl",
            reason="hidden default hero bodygroups restored",
            restore_bodygroups=("head",),
        )
        skin_self_mapping = generator.Mapping(
            source="models/items/test/skinned.vmdl",
            target="models/items/test/skinned.vmdl",
            reason="test",
            neutralize_model_skin=True,
        )
        plan = generator.Plan(
            mappings=[restoration, skin_self_mapping],
            unresolved=[],
            stats={},
        )

        with tempfile.TemporaryDirectory() as temporary:
            result = generator.apply_model_skin_material_fallbacks(plan, Path(temporary))

        self.assertEqual(result.mappings, [restoration])

    def test_reviewed_particle_body_uses_an_atomic_model_and_ambient_bridge(self):
        hero = "npc_dota_hero_wisp"
        default_ambient = item(
            536,
            slot="ambient_effects",
            hero=hero,
            baseitem="1",
            visuals=[
                {
                    "type": "particle_create",
                    "modifier": "particles/units/heroes/hero_wisp/wisp_ambient.vpcf",
                }
            ],
        )
        whole_hero = item(
            34398,
            slot="head",
            hero=hero,
            model="models/items/io/dark_carnival_io/dark_carnival_io.vmdl",
            visuals=[
                {
                    "type": "particle",
                    "asset": "particles/units/heroes/hero_wisp/wisp_ambient.vpcf",
                    "modifier": "particles/error/null.vpcf",
                },
                {
                    "type": "particle",
                    "asset": (
                        "particles/units/heroes/hero_wisp/"
                        "wisp_ambient_entity_tentacles.vpcf"
                    ),
                    "modifier": "particles/error/null.vpcf",
                },
            ],
        )

        plan = generator.build_plan(
            {},
            {record.item_id: record for record in (default_ambient, whole_hero)},
            {hero: "models/heroes/wisp/wisp.vmdl"},
            [],
        )

        by_target = {mapping.target: mapping for mapping in plan.mappings}
        model_target = "models/items/io/dark_carnival_io/dark_carnival_io.vmdl"
        private_particle = (
            "particles/dota2_cosmetic_disabler/heroes/wisp/"
            "wisp_ambient_34398.vpcf"
        )
        self.assertEqual(by_target[model_target].source, "models/heroes/wisp/wisp.vmdl")
        self.assertEqual(
            by_target[private_particle].source,
            "particles/units/heroes/hero_wisp/wisp_ambient.vpcf",
        )
        self.assertEqual(len(plan.model_particle_bridges), 1)
        bridge = plan.model_particle_bridges[0]
        self.assertEqual(bridge.target, model_target)
        self.assertEqual(bridge.private_particle, private_particle)
        self.assertEqual(
            bridge.template_particle,
            "particles/econ/items/wisp/io_carnival/io_carnival_ambient.vpcf",
        )
        self.assertEqual(plan.stats["particle_body_bridges_planned"], 1)
        self.assertEqual(plan.stats["particle_body_bridges_preserved"], 0)

    def test_particle_body_is_preserved_when_particle_effects_are_disabled(self):
        hero = "npc_dota_hero_wisp"
        whole_hero = item(
            34398,
            slot="head",
            hero=hero,
            model="models/items/io/dark_carnival_io/dark_carnival_io.vmdl",
        )

        plan = generator.build_plan(
            {},
            {whole_hero.item_id: whole_hero},
            {hero: "models/heroes/wisp/wisp.vmdl"},
            [],
            enabled_categories={generator.CATEGORY_STANDARD_WEARABLES},
        )

        self.assertEqual(plan.mappings, [])
        self.assertEqual(plan.model_particle_bridges, [])
        self.assertEqual(plan.stats["particle_body_bridges_preserved"], 1)
        self.assertEqual(plan.unresolved[0]["type"], "particle_body_bridge")
        self.assertIn("particle effects are disabled", plan.unresolved[0]["reason"])

    def test_missing_particle_body_source_drops_the_model_override_too(self):
        hero = "npc_dota_hero_wisp"
        default_ambient = item(
            536,
            slot="ambient_effects",
            hero=hero,
            baseitem="1",
            visuals=[
                {
                    "type": "particle_create",
                    "modifier": "particles/units/heroes/hero_wisp/wisp_ambient.vpcf",
                }
            ],
        )
        whole_hero = item(
            34398,
            slot="head",
            hero=hero,
            model="models/items/io/dark_carnival_io/dark_carnival_io.vmdl",
            visuals=[
                {
                    "type": "particle",
                    "asset": "particles/units/heroes/hero_wisp/wisp_ambient.vpcf",
                    "modifier": "particles/error/null.vpcf",
                },
                {
                    "type": "particle",
                    "asset": (
                        "particles/units/heroes/hero_wisp/"
                        "wisp_ambient_entity_tentacles.vpcf"
                    ),
                    "modifier": "particles/error/null.vpcf",
                },
            ],
        )
        plan = generator.build_plan(
            {},
            {record.item_id: record for record in (default_ambient, whole_hero)},
            {hero: "models/heroes/wisp/wisp.vmdl"},
            [],
        )

        with tempfile.TemporaryDirectory() as temporary:
            adjusted = generator.apply_missing_particle_fallbacks(
                plan,
                Path(temporary),
            )

        self.assertEqual(adjusted.mappings, [])
        self.assertEqual(adjusted.model_particle_bridges, [])
        self.assertEqual(adjusted.stats["particle_body_bridges_planned"], 0)
        self.assertEqual(adjusted.stats["particle_body_bridges_preserved"], 1)
        self.assertIn("bridge source is unavailable", adjusted.unresolved[-1]["reason"])

    def test_witch_doctor_integrated_back_uses_skeleton_compatible_hero(self):
        hero = "npc_dota_hero_witch_doctor"
        default = item(1, slot="back", hero=hero, baseitem="1")
        cosmetic = item(
            2,
            slot="back",
            hero=hero,
            model="models/items/witchdoctor/test_back.vmdl",
        )

        plan = generator.build_plan(
            {},
            {record.item_id: record for record in (default, cosmetic)},
            {hero: "models/heroes/witchdoctor/witchdoctor.vmdl"},
            [],
        )

        self.assertEqual(
            plan.mappings[0].source,
            "models/heroes/witchdoctor/witchdoctor.vmdl",
        )
        self.assertEqual(plan.stats["full_hero_wearable_fallbacks"], 1)

    def test_retired_duplicate_does_not_override_current_slot_default(self):
        default_weapon = item(
            1,
            slot="weapon",
            baseitem="1",
            model="models/heroes/test/staff.vmdl",
        )
        default_mount = item(
            2,
            slot="mount",
            baseitem="1",
            model="models/heroes/test/mount.vmdl",
        )
        expired = item(
            3,
            name="Test Mount Expired",
            slot="weapon",
            model="models/items/test/shared_mount.vmdl",
        )
        current = item(
            4,
            name="Test Mount",
            slot="mount",
            model="models/items/test/shared_mount.vmdl",
        )

        plan = generator.build_plan(
            {},
            {
                record.item_id: record
                for record in (default_weapon, default_mount, expired, current)
            },
            {HERO: "models/heroes/test/test.vmdl"},
            [],
        )

        self.assertEqual(len(plan.mappings), 1)
        self.assertEqual(plan.mappings[0].source, "models/heroes/test/mount.vmdl")
        self.assertEqual(plan.stats["retired_items_skipped"], 1)

    def test_pet_models_and_pickup_items_are_hidden_with_parent_category(self):
        cosmetic = item(
            2,
            slot="back",
            model="models/items/test/arcana_back.vmdl",
            visuals=[
                {
                    "type": "entity_model",
                    "asset": HERO,
                    "modifier": "models/items/test/arcana_hero.vmdl",
                },
                {
                    "type": "pet",
                    "asset": "models/pets/test/wolf.vmdl",
                    "pickup_item": "models/pets/items/bone.vmdl",
                },
            ],
        )

        plan = generator.build_plan(
            {},
            {cosmetic.item_id: cosmetic},
            {HERO: "models/heroes/test/test.vmdl"},
            [],
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}

        self.assertEqual(by_target["models/pets/test/wolf.vmdl"].source, generator.INVISIBLE_MODEL)
        self.assertEqual(by_target["models/pets/items/bone.vmdl"].source, generator.INVISIBLE_MODEL)
        self.assertEqual(
            by_target["models/pets/test/wolf.vmdl"].category,
            generator.CATEGORY_SPECIAL_MODELS,
        )
        self.assertEqual(plan.stats["pet_models_hidden"], 2)

    def test_bodygroup_schema_patch_is_scoped_to_selected_items(self):
        schema = '''"items_game"
{
    "items"
    {
        "2"
        {
            "visuals"
            {
                "asset_modifier"
                {
                    "type" "bodygroup_visibility"
                    "asset" "models/heroes/test/test.vmdl"
                    "modifier" "head"
                    "value" "1"
                }
            }
        }
        "3"
        {
            "visuals"
            {
                "asset_modifier"
                {
                    "type" "bodygroup_visibility"
                    "value" "1"
                }
            }
        }
    }
    "attribute_controlled_attached_particles" { }
}
'''

        patched, counts = generator.neutralize_item_bodygroups(schema, {"2"})

        self.assertEqual(counts, {"2": 1})
        selected = patched[patched.index('"2"'):patched.index('"3"')]
        unselected = patched[patched.index('"3"'):]
        self.assertIn('"value" "0"', selected)
        self.assertIn('"value" "1"', unselected)

    def test_alternate_skin_material_with_same_filename_is_redirected_to_base(self):
        mapping = generator.Mapping(
            source="models/heroes/test/default_head.vmdl",
            target="models/items/test/skinned_head.vmdl",
            reason="wearable replaced with slot default",
            category=generator.CATEGORY_STANDARD_WEARABLES,
            item_id="2",
            hero=HERO,
            slot="head",
            neutralize_model_skin=True,
            required_material_groups=2,
        )
        composition = generator.ModelComposition(
            primary_source="models/heroes/test/default_head.vmdl",
            secondary_source="models/heroes/test/default_back.vmdl",
            target="models/items/test/composed_head.vmdl",
            reason="reviewed test composition",
            category=generator.CATEGORY_PERSONA_MODELS,
            item_id="3",
            hero=HERO,
            slot="head_persona_1",
        )
        plan = generator.Plan(
            mappings=[mapping],
            unresolved=[],
            stats={
                "resource_overrides": 1,
                "mapping_conflicts": 0,
                "unresolved": 0,
            },
            model_compositions=[composition],
        )
        with tempfile.TemporaryDirectory() as temporary:
            cache = Path(temporary)
            model_path = cache / generator.compiled_model_path(mapping.source)
            model_path.parent.mkdir(parents=True)
            model_path.write_bytes(
                b"materials/models/heroes/test/head.vmat\x00"
                b"materials/models/items/event/test/head.vmat\x00"
            )
            adjusted = generator.apply_model_skin_material_fallbacks(plan, cache)

        materials = [
            candidate
            for candidate in adjusted.mappings
            if candidate.resource_type == generator.RESOURCE_MATERIAL
        ]
        self.assertEqual(len(materials), 1)
        self.assertEqual(materials[0].source, "materials/models/heroes/test/head.vmat")
        self.assertEqual(materials[0].target, "materials/models/items/event/test/head.vmat")
        self.assertEqual(adjusted.stats["material_overrides"], 1)
        self.assertEqual(adjusted.stats["alternate_skin_group_patch_targets"], 1)
        self.assertEqual(adjusted.model_compositions, [composition])

    def test_single_material_skin_keeps_a_distinct_default_model_replacement(self):
        mapping = generator.Mapping(
            source="models/heroes/test/default_head.vmdl",
            target="models/items/test/skinned_head.vmdl",
            reason="wearable replaced with slot default",
            category=generator.CATEGORY_STANDARD_WEARABLES,
            resource_type=generator.RESOURCE_MODEL,
            item_id="2",
            hero=HERO,
            slot="head",
            neutralize_model_skin=True,
            required_material_groups=2,
        )
        plan = generator.Plan(
            mappings=[mapping],
            unresolved=[],
            stats={"resource_overrides": 1, "mapping_conflicts": 0, "unresolved": 0},
        )
        with tempfile.TemporaryDirectory() as temporary:
            cache = Path(temporary)
            model_path = cache / generator.compiled_model_path(mapping.source)
            model_path.parent.mkdir(parents=True)
            model_path.write_bytes(b"materials/models/heroes/test/head.vmat\x00")
            adjusted = generator.apply_model_skin_material_fallbacks(plan, cache)

        self.assertEqual(adjusted.mappings, [mapping])
        self.assertEqual(adjusted.stats["alternate_skin_models_skipped"], 0)
        self.assertEqual(adjusted.stats["alternate_skin_material_unresolved"], 0)
        self.assertEqual(adjusted.stats["alternate_skin_material_passthrough_models"], 1)
        self.assertEqual(adjusted.stats["alternate_skin_group_patch_targets"], 1)
        self.assertEqual(adjusted.unresolved, [])

    def test_skin_only_item_can_generate_material_override_without_a_model_copy(self):
        default = item(
            1,
            slot="head",
            baseitem="1",
            model="models/heroes/test/default_head.vmdl",
        )
        skin_only = item(
            2,
            slot="head",
            model="models/heroes/test/default_head.vmdl",
            has_nondefault_skin=True,
        )
        plan = generator.build_plan(
            {},
            {record.item_id: record for record in (default, skin_only)},
            {HERO: "models/heroes/test/test.vmdl"},
            [],
        )
        self.assertEqual(len(plan.mappings), 1)
        self.assertEqual(plan.mappings[0].source, plan.mappings[0].target)

        with tempfile.TemporaryDirectory() as temporary:
            cache = Path(temporary)
            model_path = cache / generator.compiled_model_path(plan.mappings[0].source)
            model_path.parent.mkdir(parents=True)
            model_path.write_bytes(
                b"materials/models/heroes/test/head_color.vmat\x00"
                b"materials/models/items/heroes/fall20/test/test_fall20_head_color.vmat\x00"
            )
            adjusted = generator.apply_model_skin_material_fallbacks(plan, cache)

        self.assertEqual(len(adjusted.mappings), 1)
        self.assertEqual(adjusted.mappings[0].resource_type, generator.RESOURCE_MATERIAL)
        self.assertEqual(
            adjusted.mappings[0].source,
            "materials/models/heroes/test/head_color.vmat",
        )

    def test_unit_and_base_item_entity_models_restore_summons(self):
        default = item(
            1,
            slot="summon",
            baseitem="1",
            visuals=[
                {
                    "type": "entity_model",
                    "asset": "npc_dota_test_ghost",
                    "modifier": "models/heroes/test/default_ghost.vmdl",
                }
            ],
        )
        cosmetic = item(
            2,
            slot="summon",
            visuals=[
                {
                    "type": "entity_model",
                    "asset": "npc_dota_test_ghost",
                    "modifier": "models/items/test/cosmetic_ghost.vmdl",
                },
                {
                    "type": "entity_clientside_model",
                    "asset": "npc_dota_test_ward",
                    "modifier": "models/items/test/cosmetic_ward.vmdl",
                },
            ],
        )

        plan = generator.build_plan(
            {},
            {record.item_id: record for record in (default, cosmetic)},
            {HERO: "models/heroes/test/test.vmdl"},
            [],
            unit_models={"npc_dota_test_ward_2": "models/heroes/test/default_ward.vmdl"},
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}
        self.assertEqual(
            by_target["models/items/test/cosmetic_ghost.vmdl"].source,
            "models/heroes/test/default_ghost.vmdl",
        )
        self.assertEqual(
            by_target["models/items/test/cosmetic_ward.vmdl"].source,
            "models/heroes/test/default_ward.vmdl",
        )
        self.assertEqual(plan.stats["entity_default_replacements"], 2)

    def test_unit_model_loader_resolves_include_inheritance(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "npc_units.txt"
            path.write_text(
                '''"DOTAUnits"
{
    "npc_dota_test_ward_1" { "Model" "models/heroes/test/default_ward.vmdl" }
    "npc_dota_test_ward_2" { "include_keys_from" "npc_dota_test_ward_1" }
}
''',
                encoding="utf-8",
            )
            models = generator.load_unit_models(path)

        self.assertEqual(
            models["npc_dota_test_ward_2"],
            "models/heroes/test/default_ward.vmdl",
        )

    def test_hero_model_loader_exposes_growth_variants_for_entity_rules(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "npc_heroes.txt"
            path.write_text(
                '''"DOTAHeroes"
{
    "npc_dota_hero_base" { }
    "npc_dota_hero_tiny"
    {
        "Model" "models/heroes/tiny/tiny_01.vmdl"
        "Model1" "models/heroes/tiny/tiny_02.vmdl"
        "Model2" "models/heroes/tiny/tiny_03.vmdl"
        "Model3" "models/heroes/tiny/tiny_04.vmdl"
    }
}
''',
                encoding="utf-8",
            )
            models = generator.load_hero_models(path)

        self.assertEqual(models["npc_dota_hero_tiny"], "models/heroes/tiny/tiny_01.vmdl")
        for index in range(4):
            self.assertEqual(
                models[f"npc_dota_hero_tiny_variant_{index}"],
                f"models/heroes/tiny/tiny_0{index + 1}.vmdl",
            )

        cosmetic = item(
            2,
            slot="armor",
            visuals=[
                {
                    "type": "entity_model",
                    "asset": "npc_dota_hero_tiny_variant_2",
                    "modifier": "models/items/tiny/castle_t3.vmdl",
                }
            ],
        )
        plan = generator.build_plan(
            {},
            {cosmetic.item_id: cosmetic},
            models,
            [],
        )
        self.assertEqual(plan.mappings[0].source, "models/heroes/tiny/tiny_03.vmdl")

    def test_items_parser_flags_nondefault_visual_skin(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "items_game.txt"
            path.write_text(
                '''"items_game"
{
    "prefabs" { }
    "items"
    {
        "1"
        {
            "name" "skinned"
            "item_slot" "head"
            "used_by_heroes" { "npc_dota_hero_test" "1" }
            "model_player" "models/items/test/skinned.vmdl"
            "visuals" { "skin" "1" }
        }
    }
}
''',
                encoding="utf-8",
            )
            _prefabs, records, _global = generator.load_items_game(path)

        self.assertTrue(records["1"].has_nondefault_skin)
        self.assertEqual(records["1"].required_material_groups, 2)

    def test_items_parser_finds_nested_style_skins_and_bundle_members(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "items_game.txt"
            path.write_text(
                '''"items_game"
{
    "prefabs" { }
    "items"
    {
        "1"
        {
            "name" "Styled Head"
            "item_slot" "head"
            "used_by_heroes" { "npc_dota_hero_test" "1" }
            "model_player" "models/items/test/styled.vmdl"
            "styles" { "1" { "skin" "2" } }
        }
        "2"
        {
            "name" "Styled Set"
            "bundle" { "Styled Head" "1" "Styled Back" "1" }
        }
    }
}
''',
                encoding="utf-8",
            )
            _prefabs, records, _global = generator.load_items_game(path)

        self.assertTrue(records["1"].has_nondefault_skin)
        self.assertEqual(records["1"].required_material_groups, 3)
        self.assertEqual(records["2"].bundle_members, ("Styled Head", "Styled Back"))

    def test_bundle_skin_sensitivity_stays_scoped_to_the_actual_item(self):
        default_head = item(
            1,
            name="Default Head",
            slot="head",
            baseitem="1",
            model="models/heroes/test/head.vmdl",
        )
        default_back = item(
            2,
            name="Default Back",
            slot="back",
            baseitem="1",
            model="models/heroes/test/back.vmdl",
        )
        styled_head = item(
            3,
            name="Styled Head",
            slot="head",
            model="models/items/test/styled_head.vmdl",
            has_nondefault_skin=True,
        )
        styled_back = item(
            4,
            name="Styled Back",
            slot="back",
            model="models/items/test/styled_back.vmdl",
        )
        bundle = item(
            5,
            name="Styled Set",
            slot="",
            hero=None,
            bundle_members=("Styled Head", "Styled Back"),
        )

        plan = generator.build_plan(
            {},
            {
                record.item_id: record
                for record in (default_head, default_back, styled_head, styled_back, bundle)
            },
            {HERO: "models/heroes/test/test.vmdl"},
            [],
        )

        by_target = {mapping.target: mapping for mapping in plan.mappings}
        self.assertTrue(by_target["models/items/test/styled_head.vmdl"].neutralize_model_skin)
        self.assertFalse(by_target["models/items/test/styled_back.vmdl"].neutralize_model_skin)

    def test_schema_categories_are_propagated_and_filterable(self):
        default = item(
            1,
            slot="head",
            baseitem="1",
            model="models/heroes/test/default_head.vmdl",
        )
        misleading_standard = item(
            2,
            slot="head",
            model="models/items/test/arcana_named_but_standard.vmdl",
        )
        special = item(
            3,
            slot="head",
            model="models/items/test/plain_special_wearable.vmdl",
            visuals=[
                {
                    "type": "entity_model",
                    "asset": HERO,
                    "modifier": "models/items/test/plain_hero_swap.vmdl",
                }
            ],
        )
        persona = item(
            4,
            slot="persona_head",
            model="models/items/test/persona_piece.vmdl",
            visuals=[
                {
                    "type": "entity_model",
                    "asset": HERO,
                    "modifier": "models/items/test/persona_hero_swap.vmdl",
                }
            ],
        )
        additional = item(
            5,
            slot="head",
            visuals=[
                {
                    "type": "additional_wearable",
                    "asset": "models/items/test/extra_attachment.vmdl",
                }
            ],
        )
        records = {record.item_id: record for record in (default, misleading_standard, special, persona, additional)}
        hero_models = {HERO: "models/heroes/test/test.vmdl"}
        plan = generator.build_plan({}, records, hero_models, [])
        categories = {mapping.target: mapping.category for mapping in plan.mappings}

        self.assertEqual(
            categories["models/items/test/arcana_named_but_standard.vmdl"],
            generator.CATEGORY_STANDARD_WEARABLES,
        )
        self.assertEqual(
            categories["models/items/test/plain_special_wearable.vmdl"],
            generator.CATEGORY_SPECIAL_MODELS,
        )
        self.assertEqual(
            categories["models/items/test/plain_hero_swap.vmdl"],
            generator.CATEGORY_SPECIAL_MODELS,
        )
        self.assertEqual(
            categories["models/items/test/persona_piece.vmdl"],
            generator.CATEGORY_PERSONA_MODELS,
        )
        self.assertEqual(
            categories["models/items/test/persona_hero_swap.vmdl"],
            generator.CATEGORY_PERSONA_MODELS,
        )
        self.assertEqual(
            categories["models/items/test/extra_attachment.vmdl"],
            generator.CATEGORY_ADDITIONAL_WEARABLES,
        )

        standard_only = generator.build_plan(
            {},
            records,
            hero_models,
            [],
            enabled_categories={generator.CATEGORY_STANDARD_WEARABLES},
        )
        self.assertEqual(
            {mapping.target for mapping in standard_only.mappings},
            {"models/items/test/arcana_named_but_standard.vmdl"},
        )

    def test_model_refit_uses_inferred_default_even_when_standard_category_is_disabled(self):
        default = item(
            1,
            slot="head",
            baseitem="1",
            model="models/heroes/test/default_head.vmdl",
        )
        standard = item(
            2,
            slot="head",
            model="models/items/test/fancy_head.vmdl",
        )
        special = item(
            3,
            slot="head",
            visuals=[
                {
                    "type": "model",
                    "asset": "models/items/test/fancy_head.vmdl",
                    "modifier": "models/items/test/fancy_head_arcana_refit.vmdl",
                }
            ],
        )
        records = {record.item_id: record for record in (default, standard, special)}

        plan = generator.build_plan(
            {},
            records,
            {HERO: "models/heroes/test/test.vmdl"},
            [],
            enabled_categories={generator.CATEGORY_SPECIAL_MODELS},
        )

        self.assertEqual(len(plan.mappings), 1)
        mapping = plan.mappings[0]
        self.assertEqual(mapping.target, "models/items/test/fancy_head_arcana_refit.vmdl")
        self.assertEqual(mapping.source, "models/heroes/test/default_head.vmdl")
        self.assertEqual(mapping.reason, "model asset override replaced with inferred default")
        self.assertEqual(plan.stats["model_asset_defaults_inferred"], 1)
        self.assertEqual(plan.stats["model_asset_original_fallbacks"], 0)

    def test_model_refit_with_unknown_asset_keeps_original_fallback(self):
        special = item(
            4,
            slot="head",
            visuals=[
                {
                    "type": "model",
                    "asset": "models/items/test/unindexed_original.vmdl",
                    "modifier": "models/items/test/unindexed_refit.vmdl",
                }
            ],
        )

        plan = generator.build_plan(
            {},
            {special.item_id: special},
            {HERO: "models/heroes/test/test.vmdl"},
            [],
        )

        self.assertEqual(plan.mappings[0].source, "models/items/test/unindexed_original.vmdl")
        self.assertEqual(plan.mappings[0].reason, "model asset override replaced with original")
        self.assertEqual(plan.stats["model_asset_original_fallbacks"], 1)

    def test_known_stale_arcana_refit_uses_reviewed_default(self):
        special = item(
            12930,
            slot="back",
            visuals=[
                {
                    "type": "model",
                    "asset": (
                        "models/items/queenofpain/tpl_shoulder_lvl1/"
                        "tpl_shoulder_lvl2.vmdl"
                    ),
                    "modifier": (
                        "models/items/queenofpain/tpl_shoulder_lvl1/"
                        "tpl_shoulder_lvl2_arcrefit.vmdl"
                    ),
                }
            ],
        )

        plan = generator.build_plan(
            {},
            {special.item_id: special},
            {HERO: "models/heroes/test/test.vmdl"},
            [],
        )

        self.assertEqual(plan.mappings[0].source, "models/heroes/queenofpain/shoulders.vmdl")
        self.assertEqual(plan.stats["model_asset_reviewed_exceptions"], 1)

    def test_particle_defaults_additive_effects_snapshots_and_chains_are_replaced_safely(self):
        default = item(
            1,
            slot="head",
            baseitem="1",
            visuals=[
                {
                    "type": "particle_create",
                    "asset": "particles/units/heroes/test/default_ambient.vpcf",
                }
            ],
        )
        cosmetic = item(
            2,
            slot="head",
            visuals=[
                {
                    "type": "particle",
                    "asset": "particles/units/heroes/test/default_attack.vpcf",
                    "modifier": "particles/econ/items/test/cosmetic_attack.vpcf",
                },
                {
                    "type": "particle_combined",
                    "asset": "particles/econ/items/test/cosmetic_attack.vpcf",
                    "modifier": "particles/econ/items/test/cosmetic_attack_combo.vpcf",
                },
                {
                    "type": "particle_clientside",
                    "asset": "particles/units/heroes/test/default_client.vpcf",
                    "modifier": "particles/econ/items/test/cosmetic_client.vpcf",
                },
                {
                    "type": "particle_create",
                    "modifier": "particles/units/heroes/test/default_ambient.vpcf",
                },
                {
                    "type": "particle_create",
                    "modifier": "particles/econ/items/test/cosmetic_ambient.vpcf",
                },
                {
                    "type": "particle_create",
                    "modifier": "particles/ui/shared_status.vpcf",
                },
                {
                    "type": "particle_snapshot",
                    "asset": "particles/units/heroes/test/default_pose.vsnap",
                    "modifier": "particles/econ/items/test/cosmetic_pose.vsnap",
                },
                {
                    "type": "particle_control_point",
                    "asset": "particles/econ/items/test/cosmetic_attack.vpcf",
                },
            ],
        )
        global_visuals = [
            {
                "type": "particle",
                "asset": "particles/units/heroes/test/default_global.vpcf",
                "modifier": "particles/econ/items/test/cosmetic_global.vpcf",
            }
        ]

        plan = generator.build_plan(
            {},
            {record.item_id: record for record in (default, cosmetic)},
            {},
            global_visuals,
            enabled_categories={generator.CATEGORY_PARTICLE_EFFECTS},
        )
        by_target = {mapping.target: mapping for mapping in plan.mappings}

        self.assertEqual(
            by_target["particles/econ/items/test/cosmetic_attack.vpcf"].source,
            "particles/units/heroes/test/default_attack.vpcf",
        )
        self.assertEqual(
            by_target["particles/econ/items/test/cosmetic_attack_combo.vpcf"].source,
            "particles/units/heroes/test/default_attack.vpcf",
        )
        self.assertEqual(
            by_target["particles/econ/items/test/cosmetic_client.vpcf"].source,
            "particles/units/heroes/test/default_client.vpcf",
        )
        self.assertEqual(
            by_target["particles/econ/items/test/cosmetic_ambient.vpcf"].source,
            generator.NEUTRAL_PARTICLE,
        )
        self.assertNotIn("particles/units/heroes/test/default_ambient.vpcf", by_target)
        self.assertNotIn("particles/ui/shared_status.vpcf", by_target)
        self.assertEqual(
            by_target["particles/econ/items/test/cosmetic_pose.vsnap"].source,
            "particles/units/heroes/test/default_pose.vsnap",
        )
        self.assertEqual(
            by_target["particles/econ/items/test/cosmetic_pose.vsnap"].resource_type,
            generator.RESOURCE_SNAPSHOT,
        )
        self.assertEqual(
            by_target["particles/econ/items/test/cosmetic_global.vpcf"].source,
            "particles/units/heroes/test/default_global.vpcf",
        )
        self.assertTrue(
            all(mapping.category == generator.CATEGORY_PARTICLE_EFFECTS for mapping in plan.mappings)
        )
        self.assertEqual(plan.stats["particle_default_creates_preserved"], 1)
        self.assertEqual(plan.stats["particle_additive_shared_paths_skipped"], 1)
        self.assertEqual(plan.stats["particle_rules_unsupported"], 1)
        self.assertEqual(plan.stats["particle_defaults_resolved_transitively"], 1)

        models_only = generator.build_plan(
            {},
            {record.item_id: record for record in (default, cosmetic)},
            {},
            global_visuals,
            enabled_categories={generator.CATEGORY_STANDARD_WEARABLES},
        )
        self.assertEqual(models_only.mappings, [])

    def test_cyclic_particle_replacements_are_reported_and_skipped(self):
        cosmetic = item(
            2,
            slot="head",
            visuals=[
                {
                    "type": "particle",
                    "asset": "particles/econ/items/test/a.vpcf",
                    "modifier": "particles/econ/items/test/b.vpcf",
                },
                {
                    "type": "particle",
                    "asset": "particles/econ/items/test/b.vpcf",
                    "modifier": "particles/econ/items/test/a.vpcf",
                },
            ],
        )
        plan = generator.build_plan(
            {},
            {cosmetic.item_id: cosmetic},
            {},
            [],
            enabled_categories={generator.CATEGORY_PARTICLE_EFFECTS},
        )
        self.assertEqual(plan.mappings, [])
        self.assertEqual(plan.stats["particle_resolution_cycles"], 2)
        self.assertEqual(
            {entry["type"] for entry in plan.unresolved},
            {"particle_mapping_cycle"},
        )

    def test_cosmetic_create_restores_the_best_matching_suppressed_default_particle(self):
        cosmetic = item(
            2,
            slot="offhand",
            visuals=[
                {
                    "type": "particle",
                    "asset": "particles/units/heroes/test/test_lantern_ambient.vpcf",
                    "modifier": generator.NEUTRAL_PARTICLE,
                },
                {
                    "type": "particle",
                    "asset": "particles/units/heroes/test/test_wisp_ambient.vpcf",
                    "modifier": generator.NEUTRAL_PARTICLE,
                },
                {
                    "type": "particle_create",
                    "modifier": "particles/econ/items/test/ether_lantern_ambient.vpcf",
                },
            ],
        )

        plan = generator.build_plan(
            {},
            {cosmetic.item_id: cosmetic},
            {},
            [],
            enabled_categories={generator.CATEGORY_PARTICLE_EFFECTS},
        )

        self.assertEqual(len(plan.mappings), 1)
        self.assertEqual(
            plan.mappings[0].source,
            "particles/units/heroes/test/test_lantern_ambient.vpcf",
        )
        self.assertEqual(
            plan.mappings[0].reason,
            "cosmetic particle restored from suppressed default",
        )
        self.assertEqual(plan.stats["particle_suppressed_defaults_restored"], 1)

    def test_cosmetic_created_weapon_effects_restore_slot_default_particles(self):
        default = item(
            1,
            slot="weapon",
            baseitem="1",
            model="models/heroes/test/default_weapon.vmdl",
            visuals=[
                {
                    "type": "particle_create",
                    "modifier": "particles/units/heroes/test/default_sword.vpcf",
                },
                {
                    "type": "particle_create",
                    "modifier": "particles/units/heroes/test/default_sword_blade.vpcf",
                },
            ],
        )
        cosmetic = item(
            2,
            slot="weapon",
            model="models/items/test/cosmetic_weapon.vmdl",
            visuals=[
                {
                    "type": "particle_create",
                    "modifier": "particles/econ/items/test/cosmetic_sword.vpcf",
                },
                {
                    "type": "particle_create",
                    "modifier": "particles/econ/items/test/cosmetic_sword_blade.vpcf",
                },
            ],
        )

        plan = generator.build_plan(
            {},
            {record.item_id: record for record in (default, cosmetic)},
            {HERO: "models/heroes/test/test.vmdl"},
            [],
        )
        particles = {
            mapping.target: mapping.source
            for mapping in plan.mappings
            if mapping.resource_type == generator.RESOURCE_PARTICLE
        }

        self.assertEqual(
            particles["particles/econ/items/test/cosmetic_sword.vpcf"],
            "particles/units/heroes/test/default_sword.vpcf",
        )
        self.assertEqual(
            particles["particles/econ/items/test/cosmetic_sword_blade.vpcf"],
            "particles/units/heroes/test/default_sword_blade.vpcf",
        )

    def test_missing_default_particle_uses_neutral_but_missing_snapshots_do_not(self):
        plan = generator.Plan(
            mappings=[
                generator.Mapping(
                    source="particles/removed/default.vpcf",
                    target="particles/econ/items/test/cosmetic.vpcf",
                    reason="particle override replaced with schema default",
                    category=generator.CATEGORY_PARTICLE_EFFECTS,
                    resource_type=generator.RESOURCE_PARTICLE,
                ),
                generator.Mapping(
                    source="particles/ability_modifier_placeholder/test_passive.vpcf",
                    target="particles/econ/items/test/cosmetic_placeholder.vpcf",
                    reason="particle override replaced with schema default",
                    category=generator.CATEGORY_PARTICLE_EFFECTS,
                    resource_type=generator.RESOURCE_PARTICLE,
                ),
                generator.Mapping(
                    source="particles/removed/default.vsnap",
                    target="particles/econ/items/test/cosmetic.vsnap",
                    reason="particle snapshot replaced with schema default",
                    category=generator.CATEGORY_PARTICLE_EFFECTS,
                    resource_type=generator.RESOURCE_SNAPSHOT,
                ),
            ],
            unresolved=[],
            stats={"particle_missing_defaults_hidden": 0},
        )
        with tempfile.TemporaryDirectory() as temporary:
            cache = Path(temporary)
            neutral = cache / generator.compiled_particle_path(generator.NEUTRAL_PARTICLE)
            neutral.parent.mkdir(parents=True)
            neutral.write_bytes(b"neutral")

            adjusted = generator.apply_missing_particle_fallbacks(plan, cache)

        self.assertEqual(adjusted.mappings[0].source, generator.NEUTRAL_PARTICLE)
        self.assertIn("neutral fallback", adjusted.mappings[0].reason)
        self.assertEqual(adjusted.mappings[1].source, generator.NEUTRAL_PARTICLE)
        self.assertIn("by design", adjusted.mappings[1].reason)
        self.assertEqual(adjusted.mappings[2].source, "particles/removed/default.vsnap")
        self.assertEqual(adjusted.stats["particle_missing_defaults_hidden"], 2)
        self.assertEqual(adjusted.stats["particle_virtual_defaults_neutralized"], 1)
        self.assertEqual(adjusted.stats["particle_unknown_defaults_neutralized"], 1)

    def test_reviewed_stale_particle_paths_use_current_defaults(self):
        reviewed = generator.PARTICLE_DEFAULT_PATH_EXCEPTIONS
        cosmetic = item(
            2,
            slot="weapon",
            visuals=[
                {
                    "type": "particle",
                    "asset": stale,
                    "modifier": f"particles/econ/items/test/cosmetic_{index}.vpcf",
                }
                for index, stale in enumerate(reviewed)
            ],
        )

        plan = generator.build_plan(
            {},
            {cosmetic.item_id: cosmetic},
            {},
            [],
            enabled_categories={generator.CATEGORY_PARTICLE_EFFECTS},
        )

        self.assertEqual(
            {mapping.source for mapping in plan.mappings},
            set(reviewed.values()),
        )
        self.assertEqual(
            plan.stats["particle_reviewed_default_fallbacks"],
            len(reviewed),
        )


class GuiViewModelTests(unittest.TestCase):
    def test_settings_round_trip_and_corruption_fallback(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / disabler_gui.SETTINGS_FILENAME
            disabler_gui.save_ui_settings(
                "D:/Steam/dota 2 beta",
                {generator.CATEGORY_PERSONA_MODELS},
                path,
                compatibility_language="finnish",
                ui_locale="zh_CN",
            )
            self.assertEqual(
                disabler_gui.load_ui_settings(path),
                {
                    "format_version": disabler_gui.SETTINGS_FORMAT_VERSION,
                    "dota_path": "D:/Steam/dota 2 beta",
                    "enabled_categories": [generator.CATEGORY_PERSONA_MODELS],
                    "ui_locale": "zh-Hans",
                    "compatibility_language": "finnish",
                },
            )
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["compatibility_language"] = "defaultmodels"
            payload["ui_locale"] = "../invalid"
            path.write_text(json.dumps(payload), encoding="utf-8")
            self.assertEqual(
                disabler_gui.load_ui_settings(path)["compatibility_language"],
                generator.DEFAULT_LANGUAGE,
            )
            self.assertEqual(
                disabler_gui.load_ui_settings(path)["ui_locale"],
                disabler_gui.UI_LOCALE_AUTO,
            )
            path.write_text("not json", encoding="utf-8")
            fallback = disabler_gui.load_ui_settings(path)
            self.assertEqual(set(fallback["enabled_categories"]), generator.DEFAULT_CATEGORIES)
            self.assertEqual(
                fallback["compatibility_language"], generator.DEFAULT_LANGUAGE
            )
            self.assertEqual(fallback["ui_locale"], disabler_gui.UI_LOCALE_AUTO)

    def test_version_one_settings_migrate_without_losing_preferences(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / disabler_gui.SETTINGS_FILENAME
            path.write_text(
                json.dumps(
                    {
                        "format_version": 1,
                        "dota_path": "D:/Steam/dota 2 beta",
                        "enabled_categories": [generator.CATEGORY_PARTICLE_EFFECTS],
                        "language": "russian",
                    }
                ),
                encoding="utf-8",
            )

            self.assertEqual(
                disabler_gui.load_ui_settings(path),
                {
                    "format_version": disabler_gui.SETTINGS_FORMAT_VERSION,
                    "dota_path": "D:/Steam/dota 2 beta",
                    "enabled_categories": [generator.CATEGORY_PARTICLE_EFFECTS],
                    "ui_locale": disabler_gui.UI_LOCALE_AUTO,
                    "compatibility_language": "russian",
                },
            )

    def test_language_choices_cover_every_recognized_mount_with_dutch_first(self):
        self.assertEqual(
            set(disabler_gui.LANGUAGE_LABEL_TO_CODE.values()),
            generator.RECOGNIZED_LANGUAGES,
        )
        self.assertEqual(
            disabler_gui.LANGUAGE_LABEL_TO_CODE[disabler_gui.LANGUAGE_LABELS[0]],
            generator.DEFAULT_LANGUAGE,
        )

    def test_compatibility_language_choices_can_be_localized(self):
        translations = {
            "Dutch": "Nederlands",
            "{language} — recommended": "{language} — aanbevolen",
        }
        choices = disabler_gui.language_choices(
            lambda message: translations.get(message, message)
        )

        self.assertEqual(choices["Nederlands — aanbevolen"], "dutch")
        self.assertEqual(set(choices.values()), generator.RECOGNIZED_LANGUAGES)

    def test_statuses_map_to_clear_ui_actions(self):
        current = disabler_gui.status_presentation({"status": "current"})
        stale = disabler_gui.status_presentation({"status": "stale"})
        not_built = disabler_gui.status_presentation({"status": "not_built"})
        unknown = disabler_gui.status_presentation({"status": "unknown"})
        legacy = disabler_gui.status_presentation({"status": "legacy"})
        broken = disabler_gui.status_presentation({"status": "broken"})
        self.assertEqual(current["badge"], "CURRENT")
        self.assertIn("Steam language", current["detail"])
        self.assertIn("Installed Build", stale["action"])
        self.assertIn("Steam language", stale["detail"])
        self.assertEqual(not_built["action"], "Build Overrides")
        self.assertEqual(unknown["badge"], "CHECK NEEDED")
        self.assertEqual(legacy["badge"], "REBUILD REQUIRED")
        self.assertEqual(broken["action"], "Repair Overrides")
        self.assertIn("override file", broken["detail"])

        pending = disabler_gui.status_presentation(
            {
                "status": "current",
                "enabled_categories": [generator.CATEGORY_STANDARD_WEARABLES],
            },
            {generator.CATEGORY_PERSONA_MODELS},
        )
        self.assertEqual(pending["badge"], "CHANGES PENDING")
        self.assertEqual(pending["action"], "Apply Selection")

        stale_with_selection_changes = disabler_gui.status_presentation(
            {
                "status": "stale",
                "enabled_categories": [generator.CATEGORY_STANDARD_WEARABLES],
            },
            {generator.CATEGORY_PERSONA_MODELS},
        )
        self.assertEqual(stale_with_selection_changes["badge"], "UPDATE FOUND")

    def test_status_presentation_uses_the_selected_translator(self):
        translations = {
            "CURRENT": "ACTUEEL",
            "Rebuild Overrides": "Overrides opnieuw bouwen",
        }
        view = disabler_gui.status_presentation(
            {"status": "current"},
            translate=lambda message: translations.get(message, message),
        )

        self.assertEqual(view["badge"], "ACTUEEL")
        self.assertEqual(view["action"], "Overrides opnieuw bouwen")

    def test_feature_tiles_group_internal_categories_without_hiding_personas(self):
        self.assertEqual(
            {
                category
                for feature in disabler_gui.FEATURES
                for category in feature["categories"]
            },
            generator.DEFAULT_CATEGORIES,
        )
        self.assertEqual(len(disabler_gui.FEATURES), 4)
        wearables = next(
            feature
            for feature in disabler_gui.FEATURES
            if feature["key"] == "wearables_attachments"
        )
        self.assertEqual(
            set(wearables["categories"]),
            {
                generator.CATEGORY_STANDARD_WEARABLES,
                generator.CATEGORY_ADDITIONAL_WEARABLES,
            },
        )
        personas = next(
            feature
            for feature in disabler_gui.FEATURES
            if feature["key"] == "persona_models"
        )
        self.assertEqual(personas["categories"], (generator.CATEGORY_PERSONA_MODELS,))
        self.assertEqual(personas["tag"], "EXPERIMENTAL")
        self.assertFalse(hasattr(disabler_gui, "PLANNED_FEATURES"))

    def test_status_is_only_reused_for_the_same_path(self):
        result = {"dota_path": str(Path("D:/Steam/dota 2 beta"))}
        self.assertTrue(disabler_gui.status_matches_path(result, "D:/Steam/dota 2 beta"))
        self.assertFalse(disabler_gui.status_matches_path(result, "E:/Other/dota 2 beta"))

    def test_detected_path_survives_a_status_validation_error(self):
        dota = Path("D:/Steam/dota 2 beta")
        with patch.object(disabler_gui.engine, "get_status", side_effect=generator.UnsafeOutputError("unowned")):
            status, error = disabler_gui.try_get_status(dota, "finnish")
        self.assertIsNone(status)
        self.assertIsInstance(error, generator.UnsafeOutputError)


class ModelPatcherDiscoveryTests(unittest.TestCase):
    def test_batch_patch_manifest_carries_bodygroup_restorations(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            hero_source = root / "cache" / "oracle.vmdl_c"
            skin_source = root / "cache" / "armor.vmdl_c"
            hero_destination = root / "staging" / "oracle.vmdl_c"
            skin_destination = root / "staging" / "skinned.vmdl_c"
            manifests: list[list[str]] = []

            def fake_run(command, *, quiet, progress_update=None):
                self.assertTrue(quiet)
                self.assertIsNone(progress_update)
                self.assertEqual(command[1:3], ["patch-batch", "--manifest"])
                manifests.append(
                    Path(command[3]).read_text(encoding="utf-8").splitlines()
                )
                hero_destination.write_bytes(b"patched hero")
                skin_destination.write_bytes(b"patched skin")
                return subprocess.CompletedProcess(
                    command,
                    0,
                    stdout=json.dumps({"patched": 2}),
                    stderr="",
                )

            with patch.object(model_patcher, "run", side_effect=fake_run):
                model_patcher.patch_model_material_groups_batch(
                    root / "patcher.exe",
                    [
                        (hero_source, hero_destination, 1, ("head", "body")),
                        (skin_source, skin_destination, 3),
                    ],
                    root / "staging",
                    progress=lambda _message: None,
                )

            self.assertEqual(
                manifests,
                [
                    [
                        f"{hero_source}\t{hero_destination}\t1\tbody,head",
                        f"{skin_source}\t{skin_destination}\t3\t-",
                    ]
                ],
            )
            self.assertEqual(list((root / "staging").glob(".model-skin-patches-*")), [])

    def test_batch_patch_rejects_material_only_job_without_duplicate_groups(self):
        with self.assertRaisesRegex(ValueError, "at least two material groups"):
            model_patcher.patch_model_material_groups_batch(
                Path("patcher.exe"),
                [(Path("a.vmdl_c"), Path("b.vmdl_c"), 1, ())],
                Path("."),
            )
        with self.assertRaisesRegex(ValueError, "separators"):
            model_patcher.patch_model_material_groups_batch(
                Path("patcher.exe"),
                [(Path("a.vmdl_c"), Path("b.vmdl_c"), 1, ("head,body",))],
                Path("."),
            )

    def test_particle_body_bridge_result_is_verified(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "wisp.vmdl_c"
            template = root / "madame.vmdl_c"
            destination = root / "output" / "madame.vmdl_c"
            source.write_bytes(b"base Io")
            template.write_bytes(b"Madame template")

            def fake_run(command, *, quiet):
                self.assertTrue(quiet)
                destination.write_bytes(b"base Io with private ambient")
                return subprocess.CompletedProcess(
                    command,
                    0,
                    stdout=json.dumps(
                        {
                            "input_references": 3,
                            "output_references": 4,
                            "particle_configs": 1,
                            "output_bytes": destination.stat().st_size,
                        }
                    ),
                    stderr="",
                )

            with patch.object(model_patcher, "run", side_effect=fake_run) as run_helper:
                model_patcher.bridge_model_particle(
                    root / "patcher.exe",
                    source,
                    template,
                    destination,
                    "particles/econ/items/wisp/io_carnival/io_carnival_ambient.vpcf",
                    (
                        "particles/dota2_cosmetic_disabler/heroes/wisp/"
                        "wisp_ambient_34398.vpcf"
                    ),
                    progress=lambda _message: None,
                )

        self.assertEqual(
            run_helper.call_args.args[0],
            [
                str(root / "patcher.exe"),
                "bridge-particle-body",
                "--input",
                str(source),
                "--template",
                str(template),
                "--output",
                str(destination),
                "--template-particle",
                "particles/econ/items/wisp/io_carnival/io_carnival_ambient.vpcf",
                "--particle",
                (
                    "particles/dota2_cosmetic_disabler/heroes/wisp/"
                    "wisp_ambient_34398.vpcf"
                ),
            ],
        )

    def test_attachment_offset_result_is_verified(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.vmdl_c"
            destination = root / "output" / "adjusted.vmdl_c"
            source.write_bytes(b"source")

            def fake_run(command, *, quiet):
                self.assertTrue(quiet)
                destination.write_bytes(b"verified adjusted model")
                return subprocess.CompletedProcess(
                    command,
                    0,
                    stdout=json.dumps(
                        {
                            "attachments": 3,
                            "offset_x": 0,
                            "offset_y": 0,
                            "offset_z": 40,
                            "output_bytes": destination.stat().st_size,
                        }
                    ),
                    stderr="",
                )

            with patch.object(model_patcher, "run", side_effect=fake_run) as run_helper:
                model_patcher.offset_model_attachments(
                    root / "patcher.exe",
                    source,
                    destination,
                    ("attach_orb1", "attach_orb2", "attach_orb3"),
                    (0.0, 0.0, 40.0),
                    progress=lambda _message: None,
                )

        self.assertEqual(
            run_helper.call_args.args[0],
            [
                str(root / "patcher.exe"),
                "offset-attachments",
                "--input",
                str(source),
                "--output",
                str(destination),
                "--attachments",
                "attach_orb1,attach_orb2,attach_orb3",
                "--offset-x",
                "0",
                "--offset-y",
                "0",
                "--offset-z",
                "40",
            ],
        )

    def test_composed_model_result_is_verified(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            primary = root / "primary.vmdl_c"
            secondary = root / "secondary.vmdl_c"
            destination = root / "output" / "composed.vmdl_c"
            primary.write_bytes(b"primary")
            secondary.write_bytes(b"secondary")

            def fake_run(command, *, quiet):
                self.assertTrue(quiet)
                destination.write_bytes(b"verified composed model")
                return subprocess.CompletedProcess(
                    command,
                    0,
                    stdout=json.dumps(
                        {
                            "mode": "shared-root",
                            "primary_meshes": 2,
                            "secondary_meshes": 2,
                            "output_meshes": 4,
                            "primary_bones": 12,
                            "secondary_bones": 9,
                            "shared_bones": 1,
                            "output_bones": 20,
                            "remapped_bone_references": 8,
                            "output_references": 2,
                            "output_bytes": destination.stat().st_size,
                        }
                    ),
                    stderr="",
                )

            with patch.object(model_patcher, "run", side_effect=fake_run) as run_helper:
                model_patcher.compose_models(
                    root / "patcher.exe",
                    primary,
                    secondary,
                    destination,
                    progress=lambda _message: None,
                )

        command = run_helper.call_args.args[0]
        self.assertEqual(
            command,
            [
                str(root / "patcher.exe"),
                "compose",
                "--primary",
                str(primary),
                "--secondary",
                str(secondary),
                "--output",
                str(destination),
                "--mode",
                "shared-root",
            ],
        )

    def test_skeleton_overlay_composition_accepts_a_shared_bone_subset(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            primary = root / "hair.vmdl_c"
            secondary = root / "face.vmdl_c"
            destination = root / "combined.vmdl_c"
            primary.write_bytes(b"hair")
            secondary.write_bytes(b"face")

            def fake_run(command, *, quiet):
                self.assertTrue(quiet)
                destination.write_bytes(b"hair and face")
                return subprocess.CompletedProcess(
                    command,
                    0,
                    stdout=json.dumps(
                        {
                            "mode": "skeleton-overlay",
                            "primary_meshes": 2,
                            "secondary_meshes": 2,
                            "output_meshes": 4,
                            "primary_bones": 10,
                            "secondary_bones": 7,
                            "shared_bones": 7,
                            "output_bones": 10,
                            "remapped_bone_references": 20,
                            "output_references": 3,
                            "output_bytes": destination.stat().st_size,
                        }
                    ),
                    stderr="",
                )

            with patch.object(model_patcher, "run", side_effect=fake_run) as run_helper:
                model_patcher.compose_models(
                    root / "patcher.exe",
                    primary,
                    secondary,
                    destination,
                    mode="skeleton-overlay",
                    progress=lambda _message: None,
                )

        self.assertEqual(
            run_helper.call_args.args[0][-2:],
            ["--mode", "skeleton-overlay"],
        )

    def test_skeleton_union_composition_accepts_partially_shared_bones(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            primary = root / "back.vmdl_c"
            secondary = root / "armor.vmdl_c"
            destination = root / "combined.vmdl_c"
            primary.write_bytes(b"back")
            secondary.write_bytes(b"armor")

            def fake_run(command, *, quiet):
                self.assertTrue(quiet)
                destination.write_bytes(b"back and armor")
                return subprocess.CompletedProcess(
                    command,
                    0,
                    stdout=json.dumps(
                        {
                            "mode": "skeleton-union",
                            "primary_meshes": 2,
                            "secondary_meshes": 2,
                            "output_meshes": 4,
                            "primary_bones": 12,
                            "secondary_bones": 35,
                            "shared_bones": 7,
                            "output_bones": 40,
                            "remapped_bone_references": 114,
                            "output_references": 2,
                            "output_bytes": destination.stat().st_size,
                        }
                    ),
                    stderr="",
                )

            with patch.object(model_patcher, "run", side_effect=fake_run) as run_helper:
                model_patcher.compose_models(
                    root / "patcher.exe",
                    primary,
                    secondary,
                    destination,
                    mode="skeleton-union",
                    progress=lambda _message: None,
                )

        self.assertEqual(
            run_helper.call_args.args[0][-2:],
            ["--mode", "skeleton-union"],
        )

    def test_current_model_patcher_version_is_accepted(self):
        process = subprocess.CompletedProcess(
            [],
            0,
            stdout=(
                f"Dota2ModelSkinPatcher {model_patcher.MODEL_PATCHER_VERSION} "
                "(ValveResourceFormat 20.1.7467)\n"
            ),
            stderr="",
        )
        with patch.object(model_patcher, "run", return_value=process):
            model_patcher.validate_model_patcher(Path("patcher"))

    def test_stale_model_patcher_version_is_rejected(self):
        process = subprocess.CompletedProcess(
            [],
            0,
            stdout="Dota2ModelSkinPatcher 0.1.0 (ValveResourceFormat 20.1.7467)\n",
            stderr="",
        )
        with (
            patch.object(model_patcher, "run", return_value=process),
            self.assertRaisesRegex(
                generator.GeneratorError,
                rf"Expected {re.escape(model_patcher.MODEL_PATCHER_VERSION)}.*0\.1\.0",
            ),
        ):
            model_patcher.validate_model_patcher(Path("patcher"))


class PathSafetyTests(unittest.TestCase):
    def test_compiled_model_path_rejects_traversal(self):
        with self.assertRaises(ValueError):
            generator.compiled_model_path("../outside.vmdl")

    def test_compiled_model_path_rejects_absolute_paths(self):
        with self.assertRaises(ValueError):
            generator.compiled_model_path("/outside.vmdl")

    def test_compiled_particle_paths_are_canonical_and_reject_unsafe_inputs(self):
        self.assertEqual(
            generator.compiled_override_path("particles/econ/test.vpcf"),
            "particles/econ/test.vpcf_c",
        )
        self.assertEqual(
            generator.compiled_override_path("particles/econ/test.vsnap"),
            "particles/econ/test.vsnap_c",
        )
        with self.assertRaises(ValueError):
            generator.compiled_particle_path("../outside.vpcf")
        with self.assertRaises(ValueError):
            generator.compiled_particle_snapshot_path("C:/outside.vsnap")

    def test_compiled_material_paths_are_canonical_and_reject_unsafe_inputs(self):
        self.assertEqual(
            generator.compiled_override_path("materials/models/test.vmat"),
            "materials/models/test.vmat_c",
        )
        with self.assertRaises(ValueError):
            generator.compiled_material_path("../outside.vmat")


class DeploymentTests(unittest.TestCase):
    @staticmethod
    def extractor_path():
        published_extractor = os.environ.get("DOTA2_COSMETIC_DISABLER_TEST_EXTRACTOR")
        if published_extractor:
            return Path(published_extractor).resolve()
        executable = "Dota2VpkExtractor.exe" if generator.os.name == "nt" else "Dota2VpkExtractor"
        return (
            Path(__file__).resolve().parents[1]
            / "tools"
            / "VpkExtractor"
            / "bin"
            / "Release"
            / "net10.0"
            / executable
        )

    def make_plan(self):
        return generator.Plan(
            mappings=[
                generator.Mapping(
                    source="models/heroes/test/default.vmdl",
                    target="models/items/test/cosmetic.vmdl",
                    reason="test",
                )
            ],
            unresolved=[],
            stats={},
        )

    def make_composition_plan(self):
        composition = generator.ModelComposition(
            primary_source="models/heroes/test/head.vmdl",
            secondary_source="models/heroes/test/cape.vmdl",
            target="models/items/test/composed.vmdl",
            reason="reviewed test composition",
            category=generator.CATEGORY_PERSONA_MODELS,
            item_id="10",
            hero=HERO,
            slot="back_persona_1",
        )
        return (
            generator.Plan(
                mappings=[
                    generator.Mapping(
                        source=composition.primary_source,
                        target=composition.target,
                        reason="ordinary fallback",
                        category=composition.category,
                        item_id=composition.item_id,
                        hero=composition.hero,
                        slot=composition.slot,
                    )
                ],
                unresolved=[],
                stats={},
                model_compositions=[composition],
            ),
            composition,
        )

    def make_particle_bridge_plan(self):
        bridge = generator.ModelParticleBridge(
            source_model="models/heroes/wisp/wisp.vmdl",
            template_model="models/items/io/madame.vmdl",
            target="models/items/io/madame.vmdl",
            source_particle="particles/units/heroes/hero_wisp/wisp_ambient.vpcf",
            private_particle=(
                "particles/dota2_cosmetic_disabler/heroes/wisp/"
                "wisp_ambient_34398.vpcf"
            ),
            template_particle="particles/econ/items/wisp/io_carnival_ambient.vpcf",
            reason="reviewed particle body",
            category=generator.CATEGORY_STANDARD_WEARABLES,
            item_id="34398",
            hero="npc_dota_hero_wisp",
            slot="head",
        )
        return (
            generator.Plan(
                mappings=[
                    generator.Mapping(
                        source=bridge.source_model,
                        target=bridge.target,
                        reason=bridge.reason,
                        item_id=bridge.item_id,
                        hero=bridge.hero,
                        slot=bridge.slot,
                    ),
                    generator.Mapping(
                        source=bridge.source_particle,
                        target=bridge.private_particle,
                        reason="private ambient",
                        category=generator.CATEGORY_PARTICLE_EFFECTS,
                        resource_type=generator.RESOURCE_PARTICLE,
                        item_id=bridge.item_id,
                        hero=bridge.hero,
                        slot=bridge.slot,
                    ),
                ],
                unresolved=[],
                stats={},
                model_particle_bridges=[bridge],
            ),
            bridge,
        )

    def test_operation_lock_rejects_an_overlapping_build_or_cleanup(self):
        with tempfile.TemporaryDirectory() as temporary:
            dota = Path(temporary) / "dota 2 beta"
            dota.mkdir()
            with generator.dota_operation_lock(dota):
                with self.assertRaisesRegex(generator.GeneratorError, "Another build or cleanup"):
                    with generator.dota_operation_lock(dota):
                        self.fail("The second lock should not have been acquired")

    def test_deploy_and_clean_preserve_untracked_files(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the deployment test")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache"
            work = root / "work"
            output = root / "dota_dutch"
            source = cache / "models/heroes/test/default.vmdl_c"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"compiled model")
            output.mkdir()
            unrelated = output / "keep-me.txt"
            unrelated.write_text("user file", encoding="utf-8")
            official = output / "pak01_dir.vpk"
            official.write_bytes(b"unowned language pack")

            progress_updates = []
            copied, missing = generator.deploy_overrides(
                self.make_plan(),
                cache,
                output,
                work,
                extractor=extractor,
                clean_first=True,
                allow_missing=False,
                language="dutch",
                progress_update=lambda percent, message: progress_updates.append(
                    (percent, message)
                ),
            )
            self.assertEqual(copied, 1)
            self.assertEqual(missing, [])
            percentages = [value for value, _message in progress_updates]
            self.assertEqual(percentages, sorted(percentages))
            self.assertEqual(percentages[0], 0)
            self.assertEqual(percentages[-1], 100)
            self.assertTrue(any(not value.is_integer() for value in percentages))
            marker = json.loads((output / generator.MARKER_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(marker["deployment_mode"], generator.VPK_DEPLOYMENT_MODE)
            self.assertEqual(marker["files"], ["pak98_dir.vpk"])
            self.assertEqual(marker["resources"], ["models/items/test/cosmetic.vmdl_c"])
            self.assertEqual(marker["enabled_categories"], [generator.CATEGORY_STANDARD_WEARABLES])
            self.assertEqual(
                marker["archive_sha256"],
                generator.sha256_file(output / "pak98_dir.vpk"),
            )

            unpacked = root / "unpacked"
            generator.extract_vpk(
                extractor,
                output / "pak98_dir.vpk",
                marker["resources"],
                unpacked,
            )
            self.assertEqual(
                (unpacked / "models/items/test/cosmetic.vmdl_c").read_bytes(),
                b"compiled model",
            )

            removed = generator.clean_output(output, allow_shared_directory=True)
            self.assertEqual(removed, 1)
            self.assertTrue(unrelated.is_file())
            self.assertTrue(official.is_file())
            self.assertFalse((output / "pak98_dir.vpk").exists())

    def test_deploy_preserves_steam_language_for_core_and_hero_demo_then_cleans_owned_files(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the deployment test")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dota = root / "dota 2 beta"
            cache = root / "cache"
            work = root / "work"
            output = dota / "game/dota_dutch"
            source = cache / "models/heroes/test/default.vmdl_c"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"compiled model")

            core = dota / "game/core/resource"
            core.mkdir(parents=True)
            (core / "valve_english.txt").write_bytes(b"English camera labels")
            (core / "valve_french.txt").write_bytes(b"French camera labels")
            hero_demo = dota / "game/dota_addons/hero_demo/resource"
            hero_demo.mkdir(parents=True)
            (hero_demo / "addon_english.txt").write_bytes(b"English Hero Demo")
            (hero_demo / "addon_french.txt").write_bytes(b"French Hero Demo")
            language_addons = dota / "game/dota_dutch_addons"
            language_addons.mkdir(parents=True)
            sentinel = language_addons / "keep-me.txt"
            sentinel.write_text("unowned", encoding="utf-8")

            copied, missing = generator.deploy_overrides(
                self.make_plan(),
                cache,
                output,
                work,
                extractor=extractor,
                dota_root=dota,
                clean_first=True,
                allow_missing=False,
                language="dutch",
                interface_language="french",
                progress=lambda _message: None,
            )

            self.assertEqual((copied, missing), (1, []))
            marker = generator.read_marker(output, allow_shared_directory=True)
            self.assertEqual(marker["interface_language"], "french")
            self.assertEqual(marker["support_resources"], ["resource/valve_dutch.txt"])
            self.assertEqual(
                marker["addon_support_files"][0]["path"],
                "dota_dutch_addons/hero_demo/resource/addon_dutch.txt",
            )
            addon_target = (
                dota
                / "game/dota_dutch_addons/hero_demo/resource/addon_dutch.txt"
            )
            self.assertEqual(addon_target.read_bytes(), b"French Hero Demo")
            unpacked = root / "unpacked-language"
            generator.extract_vpk(
                extractor,
                output / marker["files"][0],
                ["resource/valve_dutch.txt"],
                unpacked,
            )
            self.assertEqual(
                (unpacked / "resource/valve_dutch.txt").read_bytes(),
                b"French camera labels",
            )

            removed = generator.clean_output(output, allow_shared_directory=True)
            self.assertEqual(removed, 2)
            self.assertFalse(addon_target.exists())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "unowned")

    def test_skin_sensitive_model_is_patched_before_vpk_packaging(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the deployment test")
        plan = generator.Plan(
            mappings=[
                generator.Mapping(
                    source="models/heroes/test/default.vmdl",
                    target="models/items/test/skinned.vmdl",
                    reason="test",
                    neutralize_model_skin=True,
                    required_material_groups=3,
                )
            ],
            unresolved=[],
            stats={},
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache"
            source = cache / "models/heroes/test/default.vmdl_c"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"compiled model")
            output = root / "dota_dutch"

            def fake_patch(
                _patcher,
                jobs,
                _manifest_directory,
                *,
                progress,
                progress_update,
            ):
                self.assertEqual(len(jobs), 1)
                patch_source, destination, groups, bodygroups = jobs[0]
                self.assertTrue(os.path.samefile(patch_source, source))
                self.assertEqual(groups, 3)
                self.assertEqual(bodygroups, ())
                destination.parent.mkdir(parents=True)
                destination.write_bytes(patch_source.read_bytes() + b";groups=3")
                progress_update("patch", 1, 1)

            with patch(
                "dota_disabler.deployment.patch_model_material_groups_batch",
                side_effect=fake_patch,
            ) as patch_model:
                copied, missing = generator.deploy_overrides(
                    plan,
                    cache,
                    output,
                    root / "work",
                    extractor=extractor,
                    model_patcher=root / "patcher.exe",
                    clean_first=True,
                    allow_missing=False,
                    language="dutch",
                    progress=lambda _message: None,
                )

            self.assertEqual((copied, missing), (1, []))
            patch_model.assert_called_once()
            marker = json.loads((output / generator.MARKER_FILENAME).read_text(encoding="utf-8"))
            unpacked = root / "unpacked"
            generator.extract_vpk(
                extractor,
                output / marker["files"][0],
                marker["resources"],
                unpacked,
            )
            self.assertEqual(
                (unpacked / "models/items/test/skinned.vmdl_c").read_bytes(),
                b"compiled model;groups=3",
            )

    def test_hidden_bodygroup_hero_model_is_patched_before_vpk_packaging(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the deployment test")
        plan = generator.Plan(
            mappings=[
                generator.Mapping(
                    source="models/heroes/test/test.vmdl",
                    target="models/heroes/test/test.vmdl",
                    reason="hidden default hero bodygroups restored",
                    restore_bodygroups=("body", "head"),
                ),
                generator.Mapping(
                    source="models/heroes/test/armor.vmdl",
                    target="models/items/test/monster_armor.vmdl",
                    reason="wearable replaced with slot default",
                ),
            ],
            unresolved=[],
            stats={},
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache"
            hero_source = cache / "models/heroes/test/test.vmdl_c"
            armor_source = cache / "models/heroes/test/armor.vmdl_c"
            hero_source.parent.mkdir(parents=True)
            hero_source.write_bytes(b"compiled hero")
            armor_source.write_bytes(b"compiled armor")
            output = root / "dota_dutch"

            def fake_patch(
                _patcher,
                jobs,
                _manifest_directory,
                *,
                progress,
                progress_update,
            ):
                self.assertEqual(len(jobs), 1)
                patch_source, destination, groups, bodygroups = jobs[0]
                self.assertTrue(os.path.samefile(patch_source, hero_source))
                self.assertEqual(groups, 1)
                self.assertEqual(bodygroups, ("body", "head"))
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(patch_source.read_bytes() + b";bodygroups")
                progress_update("patch", 1, 1)

            with patch(
                "dota_disabler.deployment.patch_model_material_groups_batch",
                side_effect=fake_patch,
            ) as patch_model:
                copied, missing = generator.deploy_overrides(
                    plan,
                    cache,
                    output,
                    root / "work",
                    extractor=extractor,
                    model_patcher=root / "patcher.exe",
                    clean_first=True,
                    allow_missing=False,
                    language="dutch",
                    progress=lambda _message: None,
                )

            self.assertEqual((copied, missing), (2, []))
            patch_model.assert_called_once()
            marker = json.loads((output / generator.MARKER_FILENAME).read_text(encoding="utf-8"))
            unpacked = root / "unpacked"
            generator.extract_vpk(
                extractor,
                output / marker["files"][0],
                marker["resources"],
                unpacked,
            )
            self.assertEqual(
                (unpacked / "models/heroes/test/test.vmdl_c").read_bytes(),
                b"compiled hero;bodygroups",
            )
            self.assertEqual(
                (unpacked / "models/items/test/monster_armor.vmdl_c").read_bytes(),
                b"compiled armor",
            )

    def test_hidden_bodygroup_restoration_requires_the_model_helper(self):
        plan = generator.Plan(
            mappings=[
                generator.Mapping(
                    source="models/heroes/test/test.vmdl",
                    target="models/heroes/test/test.vmdl",
                    reason="hidden default hero bodygroups restored",
                    restore_bodygroups=("head",),
                )
            ],
            unresolved=[],
            stats={},
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.assertRaisesRegex(generator.GeneratorError, "model skin patcher"):
                generator.deploy_overrides(
                    plan,
                    root / "cache",
                    root / "dota_dutch",
                    root / "work",
                    extractor=root / "extractor.exe",
                    model_patcher=None,
                    clean_first=True,
                    allow_missing=False,
                    language="dutch",
                    progress=lambda _message: None,
                )
            self.assertFalse((root / "dota_dutch").exists())

    def test_composed_model_replaces_ordinary_fallback_before_vpk_packaging(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the deployment test")
        plan, composition = self.make_composition_plan()
        target = composition.target
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache"
            primary = cache / generator.compiled_model_path(
                composition.primary_source
            )
            secondary = cache / generator.compiled_model_path(
                composition.secondary_source
            )
            primary.parent.mkdir(parents=True)
            secondary.parent.mkdir(parents=True, exist_ok=True)
            primary.write_bytes(b"ordinary head fallback")
            secondary.write_bytes(b"cape")
            output = root / "dota_dutch"

            def fake_compose(
                _patcher,
                primary_source,
                secondary_source,
                destination,
                *,
                mode,
                progress,
            ):
                self.assertTrue(os.path.samefile(primary_source, primary))
                self.assertTrue(os.path.samefile(secondary_source, secondary))
                self.assertEqual(mode, "shared-root")
                destination.parent.mkdir(parents=True)
                destination.write_bytes(b"verified head and cape composite")
                progress("composed")

            with patch(
                "dota_disabler.deployment.compose_models",
                side_effect=fake_compose,
            ) as compose:
                copied, missing = generator.deploy_overrides(
                    plan,
                    cache,
                    output,
                    root / "work",
                    extractor=extractor,
                    model_patcher=root / "patcher.exe",
                    clean_first=True,
                    allow_missing=False,
                    language="dutch",
                    progress=lambda _message: None,
                )

            self.assertEqual((copied, missing), (1, []))
            compose.assert_called_once()
            marker = generator.read_marker(output, allow_shared_directory=True)
            self.assertEqual(
                marker["resources"],
                [generator.compiled_model_path(target)],
            )
            unpacked = root / "unpacked-composition"
            generator.extract_vpk(
                extractor,
                output / marker["files"][0],
                marker["resources"],
                unpacked,
            )
            self.assertEqual(
                (
                    unpacked / generator.compiled_model_path(target)
                ).read_bytes(),
                b"verified head and cape composite",
            )

    def test_particle_body_bridge_replaces_the_direct_model_and_stages_its_alias(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the deployment test")
        plan, bridge = self.make_particle_bridge_plan()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache"
            source = cache / generator.compiled_model_path(bridge.source_model)
            template = cache / generator.compiled_model_path(bridge.template_model)
            particle = cache / generator.compiled_particle_path(bridge.source_particle)
            for path, payload in (
                (source, b"base Io"),
                (template, b"Madame template"),
                (particle, b"normal Io ambient"),
            ):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(payload)
            output = root / "dota_dutch"

            def fake_bridge(
                _patcher,
                source_model,
                template_model,
                destination,
                template_particle,
                private_particle,
                *,
                progress,
            ):
                self.assertTrue(os.path.samefile(source_model, source))
                self.assertTrue(os.path.samefile(template_model, template))
                self.assertEqual(template_particle, bridge.template_particle)
                self.assertEqual(private_particle, bridge.private_particle)
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(b"base Io with private ambient")
                progress("bridged")

            with patch(
                "dota_disabler.deployment.bridge_model_particle",
                side_effect=fake_bridge,
            ) as bridge_model:
                copied, missing = generator.deploy_overrides(
                    plan,
                    cache,
                    output,
                    root / "work",
                    extractor=extractor,
                    model_patcher=root / "patcher.exe",
                    clean_first=True,
                    allow_missing=False,
                    language="dutch",
                    progress=lambda _message: None,
                )

            self.assertEqual((copied, missing), (2, []))
            bridge_model.assert_called_once()
            marker = generator.read_marker(output, allow_shared_directory=True)
            unpacked = root / "unpacked-particle-body"
            generator.extract_vpk(
                extractor,
                output / marker["files"][0],
                marker["resources"],
                unpacked,
            )
            self.assertEqual(
                (unpacked / generator.compiled_model_path(bridge.target)).read_bytes(),
                b"base Io with private ambient",
            )
            self.assertEqual(
                (
                    unpacked / generator.compiled_particle_path(bridge.private_particle)
                ).read_bytes(),
                b"normal Io ambient",
            )

    def test_particle_body_bridge_is_not_built_without_its_particle_source(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the deployment test")
        plan, bridge = self.make_particle_bridge_plan()
        unrelated = generator.Mapping(
            source="models/heroes/test/default.vmdl",
            target="models/items/test/cosmetic.vmdl",
            reason="unrelated deployable mapping",
        )
        plan.mappings.append(unrelated)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache"
            for resource, payload in (
                (bridge.source_model, b"base Io"),
                (bridge.template_model, b"Madame template"),
            ):
                path = cache / generator.compiled_model_path(resource)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(payload)
            unrelated_source = cache / generator.compiled_model_path(unrelated.source)
            unrelated_source.parent.mkdir(parents=True, exist_ok=True)
            unrelated_source.write_bytes(b"unrelated model")
            output = root / "dota_dutch"

            with patch("dota_disabler.deployment.bridge_model_particle") as bridge_model:
                copied, missing = generator.deploy_overrides(
                    plan,
                    cache,
                    output,
                    root / "work",
                    extractor=extractor,
                    model_patcher=root / "patcher.exe",
                    clean_first=True,
                    allow_missing=True,
                    language="dutch",
                    progress=lambda _message: None,
                )

            self.assertEqual(copied, 1)
            self.assertTrue(
                any(
                    entry["source"] == bridge.source_particle
                    and entry["composition_role"] == "private_particle_source"
                    for entry in missing
                )
            )
            bridge_model.assert_not_called()
            marker = generator.read_marker(output, allow_shared_directory=True)
            self.assertEqual(
                marker["resources"],
                [generator.compiled_model_path(unrelated.target)],
            )

    def test_multi_stage_composition_builds_and_cleans_intermediate_models(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the deployment test")
        target = "models/items/test/assembled.vmdl"
        composition = generator.ModelComposition(
            primary_source="models/heroes/test/back.vmdl",
            secondary_source="models/heroes/test/armor.vmdl",
            target=target,
            reason="reviewed three-part composition",
            category=generator.CATEGORY_PERSONA_MODELS,
            item_id="10",
            hero=HERO,
            slot="back_persona_1",
            mode="skeleton-union",
            additional_parts=(
                generator.ModelCompositionPart(
                    source="models/heroes/test/head.vmdl",
                    mode="skeleton-union",
                ),
            ),
        )
        plan = generator.Plan(
            mappings=[
                generator.Mapping(
                    source=composition.primary_source,
                    target=target,
                    reason="ordinary fallback",
                    category=composition.category,
                    item_id=composition.item_id,
                    hero=composition.hero,
                    slot=composition.slot,
                )
            ],
            unresolved=[],
            stats={},
            model_compositions=[composition],
        )

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache"
            for source_name, payload in (
                (composition.primary_source, b"back"),
                (composition.secondary_source, b"armor"),
                (composition.additional_parts[0].source, b"head"),
            ):
                source = cache / generator.compiled_model_path(source_name)
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_bytes(payload)
            output = root / "dota_dutch"
            calls = []

            def fake_compose(
                _patcher,
                primary_source,
                secondary_source,
                destination,
                *,
                mode,
                progress,
            ):
                calls.append((primary_source, secondary_source, destination, mode))
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(
                    primary_source.read_bytes() + b"+" + secondary_source.read_bytes()
                )
                progress("composed")

            with patch(
                "dota_disabler.deployment.compose_models",
                side_effect=fake_compose,
            ):
                copied, missing = generator.deploy_overrides(
                    plan,
                    cache,
                    output,
                    root / "work",
                    extractor=extractor,
                    model_patcher=root / "patcher.exe",
                    clean_first=True,
                    allow_missing=False,
                    language="dutch",
                    progress=lambda _message: None,
                )

            self.assertEqual((copied, missing), (1, []))
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0][3], "skeleton-union")
            self.assertEqual(calls[1][3], "skeleton-union")
            self.assertEqual(calls[1][0], calls[0][2])
            self.assertFalse(calls[0][2].exists())
            marker = generator.read_marker(output, allow_shared_directory=True)
            unpacked = root / "unpacked-multi-composition"
            generator.extract_vpk(
                extractor,
                output / marker["files"][0],
                marker["resources"],
                unpacked,
            )
            self.assertEqual(
                (unpacked / generator.compiled_model_path(target)).read_bytes(),
                b"back+armor+head",
            )

    def test_attachment_offset_model_is_transformed_before_vpk_packaging(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the deployment test")
        adjustment = generator.ModelAttachmentOffset(
            source="models/heroes/test/orb_rig.vmdl",
            target="models/heroes/test/orb_rig.vmdl",
            attachments=("attach_orb1", "attach_orb2", "attach_orb3"),
            offset=(0.0, 0.0, 40.0),
            reason="reviewed test offset",
            category=generator.CATEGORY_PERSONA_MODELS,
            item_id="10",
            hero=HERO,
            slot="head_persona_1",
        )
        plan = generator.Plan(
            mappings=[],
            unresolved=[],
            stats={},
            model_attachment_offsets=[adjustment],
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache"
            source = cache / generator.compiled_model_path(adjustment.source)
            source.parent.mkdir(parents=True)
            source.write_bytes(b"kid-height rig")
            output = root / "dota_dutch"

            def fake_offset(
                _patcher,
                source_path,
                destination,
                attachments,
                offset,
                *,
                progress,
            ):
                self.assertTrue(os.path.samefile(source_path, source))
                self.assertEqual(attachments, adjustment.attachments)
                self.assertEqual(offset, adjustment.offset)
                destination.parent.mkdir(parents=True)
                destination.write_bytes(b"adult-height rig")
                progress("adjusted")

            with patch(
                "dota_disabler.deployment.offset_model_attachments",
                side_effect=fake_offset,
            ) as offset_model:
                copied, missing = generator.deploy_overrides(
                    plan,
                    cache,
                    output,
                    root / "work",
                    extractor=extractor,
                    model_patcher=root / "patcher.exe",
                    clean_first=True,
                    allow_missing=False,
                    language="dutch",
                    progress=lambda _message: None,
                )

            self.assertEqual((copied, missing), (1, []))
            offset_model.assert_called_once()
            marker = generator.read_marker(output, allow_shared_directory=True)
            unpacked = root / "unpacked-offset"
            generator.extract_vpk(
                extractor,
                output / marker["files"][0],
                marker["resources"],
                unpacked,
            )
            self.assertEqual(
                (
                    unpacked / generator.compiled_model_path(adjustment.target)
                ).read_bytes(),
                b"adult-height rig",
            )

    def test_composed_deploy_refuses_to_run_without_model_helper(self):
        plan, _composition = self.make_composition_plan()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "dota_dutch"
            with self.assertRaisesRegex(generator.GeneratorError, "model helper"):
                generator.deploy_overrides(
                    plan,
                    root / "cache",
                    output,
                    root / "work",
                    extractor=root / "extractor.exe",
                    clean_first=True,
                    allow_missing=False,
                    language="dutch",
                )
            self.assertFalse(output.exists())

    def test_missing_composition_source_aborts_before_packaging(self):
        plan, composition = self.make_composition_plan()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache"
            primary = cache / generator.compiled_model_path(
                composition.primary_source
            )
            primary.parent.mkdir(parents=True)
            primary.write_bytes(b"head")
            output = root / "dota_dutch"

            with self.assertRaisesRegex(
                generator.GeneratorError,
                "source resource.*not extracted",
            ):
                generator.deploy_overrides(
                    plan,
                    cache,
                    output,
                    root / "work",
                    extractor=root / "extractor.exe",
                    model_patcher=root / "patcher.exe",
                    clean_first=True,
                    allow_missing=False,
                    language="dutch",
                )

            missing = json.loads(
                (root / "work" / "missing-resources.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(len(missing), 1)
            self.assertEqual(missing[0]["source"], composition.secondary_source)
            self.assertEqual(missing[0]["target"], composition.target)
            self.assertEqual(missing[0]["composition_role"], "secondary")
            self.assertFalse(output.exists())

    def test_skin_sensitive_deploy_refuses_to_run_without_model_patcher(self):
        plan = generator.Plan(
            mappings=[
                generator.Mapping(
                    source="models/heroes/test/default.vmdl",
                    target="models/items/test/skinned.vmdl",
                    reason="test",
                    neutralize_model_skin=True,
                    required_material_groups=2,
                )
            ],
            unresolved=[],
            stats={},
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache"
            source = cache / "models/heroes/test/default.vmdl_c"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"compiled model")
            output = root / "dota_dutch"

            with self.assertRaisesRegex(generator.GeneratorError, "model skin patcher"):
                generator.deploy_overrides(
                    plan,
                    cache,
                    output,
                    root / "work",
                    extractor=root / "extractor.exe",
                    clean_first=True,
                    allow_missing=False,
                    language="dutch",
                )

            self.assertFalse(output.exists())
            self.assertFalse((output / "pak98_dir.vpk").exists())

    def test_first_deploy_rolls_back_archive_when_marker_write_fails(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the deployment test")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache"
            output = root / "dota_dutch"
            source = cache / "models/heroes/test/default.vmdl_c"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"compiled model")
            output.mkdir()
            unrelated = output / "keep-me.txt"
            unrelated.write_text("user file", encoding="utf-8")

            with patch(
                "dota_disabler.deployment.write_json",
                side_effect=OSError("marker disk failure"),
            ):
                with self.assertRaisesRegex(OSError, "marker disk failure"):
                    generator.deploy_overrides(
                        self.make_plan(),
                        cache,
                        output,
                        root / "work",
                        extractor=extractor,
                        clean_first=True,
                        allow_missing=False,
                        language="dutch",
                    )

            self.assertTrue(unrelated.is_file())
            self.assertFalse((output / generator.MARKER_FILENAME).exists())
            self.assertFalse(any(output.glob("pak*_dir.vpk")))
            self.assertFalse(any(output.glob("*.rollback")))

    def test_first_deploy_rolls_back_hero_demo_overlay_when_marker_write_fails(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the deployment test")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dota = root / "dota 2 beta"
            cache = root / "cache"
            output = dota / "game/dota_dutch"
            source = cache / "models/heroes/test/default.vmdl_c"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"compiled model")
            hero_demo = dota / "game/dota_addons/hero_demo/resource"
            hero_demo.mkdir(parents=True)
            (hero_demo / "addon_english.txt").write_bytes(b"English Hero Demo")
            addon_target = (
                dota
                / "game/dota_dutch_addons/hero_demo/resource/addon_dutch.txt"
            )

            with patch(
                "dota_disabler.deployment.write_json",
                side_effect=OSError("marker disk failure"),
            ):
                with self.assertRaisesRegex(OSError, "marker disk failure"):
                    generator.deploy_overrides(
                        self.make_plan(),
                        cache,
                        output,
                        root / "work",
                        extractor=extractor,
                        dota_root=dota,
                        clean_first=True,
                        allow_missing=False,
                        language="dutch",
                    )

            self.assertFalse(addon_target.exists())
            self.assertFalse((output / generator.MARKER_FILENAME).exists())
            self.assertFalse(any((dota / "game").rglob("*.rollback")))

    def test_rebuild_restores_previous_hero_demo_overlay_when_marker_write_fails(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the deployment test")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dota = root / "dota 2 beta"
            cache = root / "cache"
            output = dota / "game/dota_dutch"
            source = cache / "models/heroes/test/default.vmdl_c"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"compiled model")
            hero_demo = dota / "game/dota_addons/hero_demo/resource"
            hero_demo.mkdir(parents=True)
            (hero_demo / "addon_english.txt").write_bytes(b"English Hero Demo")
            (hero_demo / "addon_french.txt").write_bytes(b"French Hero Demo")

            generator.deploy_overrides(
                self.make_plan(),
                cache,
                output,
                root / "work",
                extractor=extractor,
                dota_root=dota,
                clean_first=True,
                allow_missing=False,
                language="dutch",
                interface_language="english",
                progress=lambda _message: None,
            )
            marker_path = output / generator.MARKER_FILENAME
            previous_marker = marker_path.read_bytes()
            previous = generator.read_marker(output, allow_shared_directory=True)
            archive = output / previous["files"][0]
            previous_archive = archive.read_bytes()
            addon = (
                dota
                / "game/dota_dutch_addons/hero_demo/resource/addon_dutch.txt"
            )
            self.assertEqual(addon.read_bytes(), b"English Hero Demo")

            with patch(
                "dota_disabler.deployment.write_json",
                side_effect=OSError("marker disk failure"),
            ):
                with self.assertRaisesRegex(OSError, "marker disk failure"):
                    generator.deploy_overrides(
                        self.make_plan(),
                        cache,
                        output,
                        root / "work",
                        extractor=extractor,
                        dota_root=dota,
                        clean_first=True,
                        allow_missing=False,
                        language="dutch",
                        interface_language="french",
                        progress=lambda _message: None,
                    )

            self.assertEqual(marker_path.read_bytes(), previous_marker)
            self.assertEqual(archive.read_bytes(), previous_archive)
            self.assertEqual(addon.read_bytes(), b"English Hero Demo")
            self.assertFalse(any((dota / "game").rglob("*.rollback")))

    def test_rebuild_restores_previous_archive_when_marker_write_fails(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the deployment test")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache"
            output = root / "dota_dutch"
            source = cache / "models/heroes/test/default.vmdl_c"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"first compiled model")

            generator.deploy_overrides(
                self.make_plan(),
                cache,
                output,
                root / "work",
                extractor=extractor,
                clean_first=True,
                allow_missing=False,
                language="dutch",
            )
            marker_path = output / generator.MARKER_FILENAME
            marker_before = marker_path.read_bytes()
            marker = generator.read_marker(output, allow_shared_directory=True)
            archive = output / marker["files"][0]
            archive_before = archive.read_bytes()
            source.write_bytes(b"second compiled model")

            with patch(
                "dota_disabler.deployment.write_json",
                side_effect=OSError("marker disk failure"),
            ):
                with self.assertRaisesRegex(OSError, "marker disk failure"):
                    generator.deploy_overrides(
                        self.make_plan(),
                        cache,
                        output,
                        root / "work",
                        extractor=extractor,
                        clean_first=True,
                        allow_missing=False,
                        language="dutch",
                    )

            self.assertEqual(marker_path.read_bytes(), marker_before)
            self.assertEqual(archive.read_bytes(), archive_before)
            self.assertEqual(generator.sha256_file(archive), marker["archive_sha256"])
            self.assertFalse(any(output.glob("*.rollback")))

    def test_legacy_loose_files_are_restored_when_vpk_marker_write_fails(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the deployment test")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache"
            output = root / "dota_dutch"
            source = cache / "models/heroes/test/default.vmdl_c"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"new compiled model")

            legacy_relative = "models/items/test/legacy_cosmetic.vmdl_c"
            legacy_file = output.joinpath(*legacy_relative.split("/"))
            legacy_file.parent.mkdir(parents=True)
            legacy_file.write_bytes(b"old owned loose model")
            marker_path = output / generator.MARKER_FILENAME
            generator.write_json(
                marker_path,
                {
                    "kind": generator.MARKER_KIND,
                    "generator_version": "0.5.1",
                    "files": [legacy_relative],
                },
            )
            marker_before = marker_path.read_bytes()

            with patch(
                "dota_disabler.deployment.write_json",
                side_effect=OSError("marker disk failure"),
            ):
                with self.assertRaisesRegex(OSError, "marker disk failure"):
                    generator.deploy_overrides(
                        self.make_plan(),
                        cache,
                        output,
                        root / "work",
                        extractor=extractor,
                        clean_first=True,
                        allow_missing=False,
                        language="dutch",
                    )

            self.assertEqual(marker_path.read_bytes(), marker_before)
            self.assertEqual(legacy_file.read_bytes(), b"old owned loose model")
            self.assertFalse(any(output.glob("pak*_dir.vpk")))
            self.assertFalse(any(output.rglob("*.rollback")))

    def test_deploy_does_not_pack_ignored_bodygroup_schema_overlay(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the deployment test")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache"
            output = root / "dota_dutch"
            source = cache / generator.compiled_model_path("models/heroes/test/test.vmdl")
            source.parent.mkdir(parents=True)
            source.write_bytes(b"compiled full hero model")
            items_schema = cache / generator.ITEMS_SCHEMA_RESOURCE
            items_schema.parent.mkdir(parents=True)
            items_schema.write_text(
                '''"items_game"
{
    "items"
    {
        "2"
        {
            "visuals"
            {
                "asset_modifier"
                {
                    "type" "bodygroup_visibility"
                    "asset" "models/heroes/test/test.vmdl"
                    "modifier" "head"
                    "value" "1"
                }
            }
        }
    }
}
''',
                encoding="utf-8",
            )
            plan = generator.Plan(
                mappings=[
                    generator.Mapping(
                        source="models/heroes/test/test.vmdl",
                        target="models/items/test/integrated_head.vmdl",
                        reason="bodygroup wearable replaced with full hero fallback",
                        item_id="2",
                        hero=HERO,
                        slot="head",
                    )
                ],
                unresolved=[],
                stats={},
            )

            copied, missing = generator.deploy_overrides(
                plan,
                cache,
                output,
                root / "work",
                extractor=extractor,
                items_schema=items_schema,
                clean_first=True,
                allow_missing=False,
                language="dutch",
            )

            self.assertEqual((copied, missing), (1, []))
            marker = generator.read_marker(output, allow_shared_directory=True)
            self.assertEqual(marker["schema_resources"], [])
            extracted = root / "extracted-bodygroup-build"
            generator.extract_vpk(
                extractor,
                output / marker["files"][0],
                ["models/items/test/integrated_head.vmdl_c"],
                extracted,
            )
            self.assertEqual(
                (extracted / "models/items/test/integrated_head.vmdl_c").read_bytes(),
                b"compiled full hero model",
            )

    def test_shared_language_directory_uses_a_free_vpk_slot(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the deployment test")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache"
            work = root / "work"
            output = root / "dota_dutch"
            source = cache / "models/heroes/test/default.vmdl_c"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"compiled model")
            output.mkdir()
            occupied = output / "pak98_dir.vpk"
            occupied.write_bytes(b"unowned VPK")

            generator.deploy_overrides(
                self.make_plan(),
                cache,
                output,
                work,
                extractor=extractor,
                clean_first=True,
                allow_missing=False,
                language="dutch",
            )
            marker = generator.read_marker(output, allow_shared_directory=True)
            self.assertEqual(marker["files"], ["pak97_dir.vpk"])
            self.assertEqual(occupied.read_bytes(), b"unowned VPK")

    def test_missing_source_aborts_before_output_is_created(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            output = root / "dota_defaultmodels"
            with self.assertRaises(generator.GeneratorError):
                generator.deploy_overrides(
                    self.make_plan(),
                    root / "cache",
                    output,
                    root / "work",
                    extractor=Path("missing-extractor"),
                    clean_first=True,
                    allow_missing=False,
                    language="dutch",
                )
            self.assertFalse(output.exists())

    def test_deploy_refuses_when_every_owned_vpk_slot_is_unavailable(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache"
            work = root / "work"
            output = root / "dota_dutch"
            source = cache / "models/heroes/test/default.vmdl_c"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"compiled model")
            output.mkdir()
            for name in generator.VPK_ARCHIVE_CANDIDATES:
                (output / name).write_bytes(b"unowned VPK")

            with self.assertRaisesRegex(generator.UnsafeOutputError, "No free owned VPK slot"):
                generator.deploy_overrides(
                    self.make_plan(),
                    cache,
                    output,
                    work,
                    extractor=Path("unused-extractor"),
                    clean_first=True,
                    allow_missing=False,
                    language="dutch",
                )

    def test_vpk_replacement_can_disable_a_category_without_retaining_old_resources(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the deployment test")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cache = root / "cache"
            output = root / "dota_dutch"
            source = cache / "models/heroes/test/default.vmdl_c"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"compiled model")
            persona_source = cache / "models/development/invisiblebox.vmdl_c"
            persona_source.parent.mkdir(parents=True, exist_ok=True)
            persona_source.write_bytes(b"invisible model")
            full_plan = generator.Plan(
                mappings=self.make_plan().mappings
                + [
                    generator.Mapping(
                        source=generator.INVISIBLE_MODEL,
                        target="models/items/test/persona.vmdl",
                        reason="test persona",
                        category=generator.CATEGORY_PERSONA_MODELS,
                    )
                ],
                unresolved=[],
                stats={},
            )

            generator.deploy_overrides(
                full_plan,
                cache,
                output,
                root / "work",
                extractor=extractor,
                clean_first=True,
                allow_missing=False,
                language="dutch",
                enabled_categories={
                    generator.CATEGORY_STANDARD_WEARABLES,
                    generator.CATEGORY_PERSONA_MODELS,
                },
            )
            generator.deploy_overrides(
                self.make_plan(),
                cache,
                output,
                root / "work",
                extractor=extractor,
                clean_first=False,
                allow_missing=False,
                language="dutch",
                enabled_categories={generator.CATEGORY_STANDARD_WEARABLES},
            )
            marker = generator.read_marker(output, allow_shared_directory=True)
            self.assertEqual(marker["enabled_categories"], [generator.CATEGORY_STANDARD_WEARABLES])
            self.assertEqual(marker["resources"], ["models/items/test/cosmetic.vmdl_c"])
            unpacked = root / "after-category-change"
            generator.extract_vpk(
                extractor,
                output / marker["files"][0],
                (
                    "models/items/test/cosmetic.vmdl_c",
                    "models/items/test/persona.vmdl_c",
                ),
                unpacked,
            )
            self.assertTrue((unpacked / "models/items/test/cosmetic.vmdl_c").is_file())
            self.assertFalse((unpacked / "models/items/test/persona.vmdl_c").exists())

    def test_clean_rejects_marker_entries_that_are_not_compiled_models(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "dota_defaultmodels"
            output.mkdir()
            unrelated = output / "keep-me.txt"
            unrelated.write_text("user data", encoding="utf-8")
            generator.write_json(
                output / generator.MARKER_FILENAME,
                {
                    "kind": generator.MARKER_KIND,
                    "files": ["keep-me.txt"],
                },
            )

            with self.assertRaises(generator.UnsafeOutputError):
                generator.clean_output(output)
            self.assertEqual(unrelated.read_text(encoding="utf-8"), "user data")

    def test_clean_rejects_vpk_marker_outside_the_reserved_slots(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "dota_dutch"
            output.mkdir()
            unrelated = output / "pak99_dir.vpk"
            unrelated.write_bytes(b"another tool's archive")
            generator.write_json(
                output / generator.MARKER_FILENAME,
                {
                    "kind": generator.MARKER_KIND,
                    "deployment_mode": generator.VPK_DEPLOYMENT_MODE,
                    "files": [unrelated.name],
                    "resources": [],
                    "archive_sha256": generator.sha256_file(unrelated),
                },
            )

            with self.assertRaises(generator.UnsafeOutputError):
                generator.clean_output(output, allow_shared_directory=True)
            self.assertEqual(unrelated.read_bytes(), b"another tool's archive")

    def test_clean_rejects_unsupported_resource_entries_in_a_vpk_marker(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "dota_dutch"
            output.mkdir()
            archive = output / generator.VPK_ARCHIVE_CANDIDATES[0]
            archive.write_bytes(b"owned archive fixture")
            generator.write_json(
                output / generator.MARKER_FILENAME,
                {
                    "kind": generator.MARKER_KIND,
                    "deployment_mode": generator.VPK_DEPLOYMENT_MODE,
                    "files": [archive.name],
                    "resources": ["scripts/keep-me.txt"],
                    "archive_sha256": generator.sha256_file(archive),
                },
            )

            with self.assertRaises(generator.UnsafeOutputError):
                generator.clean_output(output, allow_shared_directory=True)
            self.assertEqual(archive.read_bytes(), b"owned archive fixture")

    def test_clean_rejects_unexpected_schema_entries_in_a_vpk_marker(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "dota_dutch"
            output.mkdir()
            archive = output / generator.VPK_ARCHIVE_CANDIDATES[0]
            archive.write_bytes(b"owned archive fixture")
            generator.write_json(
                output / generator.MARKER_FILENAME,
                {
                    "kind": generator.MARKER_KIND,
                    "deployment_mode": generator.VPK_DEPLOYMENT_MODE,
                    "files": [archive.name],
                    "resources": [],
                    "schema_resources": ["scripts/vscripts/unowned.txt"],
                    "archive_sha256": generator.sha256_file(archive),
                },
            )

            with self.assertRaises(generator.UnsafeOutputError):
                generator.clean_output(output, allow_shared_directory=True)
            self.assertEqual(archive.read_bytes(), b"owned archive fixture")

    def test_clean_refuses_to_remove_a_modified_addon_language_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            game = Path(temporary) / "game"
            output = game / "dota_dutch"
            output.mkdir(parents=True)
            archive = output / generator.VPK_ARCHIVE_CANDIDATES[0]
            archive.write_bytes(b"owned archive fixture")
            relative = generator.addon_language_support_relative("dutch")
            addon = game.joinpath(*relative.split("/"))
            addon.parent.mkdir(parents=True)
            addon.write_bytes(b"original generated catalog")
            original_checksum = generator.sha256_file(addon)
            generator.write_json(
                output / generator.MARKER_FILENAME,
                {
                    "kind": generator.MARKER_KIND,
                    "deployment_mode": generator.VPK_DEPLOYMENT_MODE,
                    "language": "dutch",
                    "interface_language": "english",
                    "files": [archive.name],
                    "resources": [],
                    "archive_sha256": generator.sha256_file(archive),
                    "addon_support_files": [
                        {"path": relative, "sha256": original_checksum}
                    ],
                },
            )
            addon.write_bytes(b"user-modified catalog")

            with self.assertRaisesRegex(
                generator.UnsafeOutputError,
                "modified add-on language file",
            ):
                generator.clean_output(output, allow_shared_directory=True)

            self.assertTrue(archive.is_file())
            self.assertEqual(addon.read_bytes(), b"user-modified catalog")
            self.assertTrue((output / generator.MARKER_FILENAME).is_file())

    def test_addon_marker_language_must_match_its_output_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            game = Path(temporary) / "game"
            output = game / "dota_french"
            output.mkdir(parents=True)
            archive = output / generator.VPK_ARCHIVE_CANDIDATES[0]
            archive.write_bytes(b"owned archive fixture")
            relative = generator.addon_language_support_relative("dutch")
            generator.write_json(
                output / generator.MARKER_FILENAME,
                {
                    "kind": generator.MARKER_KIND,
                    "deployment_mode": generator.VPK_DEPLOYMENT_MODE,
                    "language": "dutch",
                    "files": [archive.name],
                    "resources": [],
                    "archive_sha256": generator.sha256_file(archive),
                    "addon_support_files": [
                        {"path": relative, "sha256": "0" * 64}
                    ],
                },
            )

            with self.assertRaisesRegex(
                generator.UnsafeOutputError,
                "does not match the owned output root",
            ):
                generator.clean_output(output, allow_shared_directory=True)

            self.assertTrue(archive.is_file())

    def test_migration_removes_only_owned_legacy_loose_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            dota = Path(temporary) / "dota 2 beta"
            legacy = dota / f"game/dota_{generator.LEGACY_LANGUAGE}"
            owned = legacy / "models/items/test/cosmetic.vmdl_c"
            owned.parent.mkdir(parents=True)
            owned.write_bytes(b"old generated model")
            unrelated = legacy / "keep-me.txt"
            unrelated.write_text("user data", encoding="utf-8")
            generator.write_json(
                legacy / generator.MARKER_FILENAME,
                {
                    "kind": generator.MARKER_KIND,
                    "files": ["models/items/test/cosmetic.vmdl_c"],
                },
            )

            removed = generator.clean_legacy_output_after_migration(
                dota,
                progress=lambda _message: None,
                warning=self.fail,
            )

            self.assertEqual(removed, 1)
            self.assertFalse(owned.exists())
            self.assertTrue(unrelated.is_file())
            self.assertFalse((legacy / generator.MARKER_FILENAME).exists())

    def test_switching_mounts_removes_only_the_previous_owned_archive(self):
        with tempfile.TemporaryDirectory() as temporary:
            dota = Path(temporary) / "dota 2 beta"
            previous = dota / "game/dota_finnish"
            previous.mkdir(parents=True)
            archive = previous / generator.VPK_ARCHIVE_CANDIDATES[0]
            archive.write_bytes(b"previous owned archive")
            unrelated = previous / "keep-me.txt"
            unrelated.write_text("user data", encoding="utf-8")
            generator.write_json(
                previous / generator.MARKER_FILENAME,
                {
                    "kind": generator.MARKER_KIND,
                    "deployment_mode": generator.VPK_DEPLOYMENT_MODE,
                    "files": [archive.name],
                    "resources": [],
                    "archive_sha256": generator.sha256_file(archive),
                },
            )

            removed = generator.clean_other_language_outputs_after_migration(
                dota,
                "dutch",
                progress=lambda _message: None,
                warning=self.fail,
            )

            self.assertEqual(removed, 1)
            self.assertFalse(archive.exists())
            self.assertFalse((previous / generator.MARKER_FILENAME).exists())
            self.assertEqual(unrelated.read_text(encoding="utf-8"), "user data")


class VpkExtractorIntegrationTests(unittest.TestCase):
    def test_schema_extraction_refreshes_nested_base_files_and_rejects_removed_entries(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the integration test")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dota = root / "dota 2 beta"
            pak = dota / "game/dota/pak01_dir.vpk"
            pak.parent.mkdir(parents=True)
            cache = root / "extracted"
            base_resource = "scripts/npc/defaults/axe.txt"
            cached_base = cache / base_resource
            cached_base.parent.mkdir(parents=True)
            cached_base.write_text('"DOTAHeroes" { "npc_dota_hero_axe" { "Model" "models/stale.vmdl" } }')
            schemas = {
                "scripts/items/items_game.txt": b'"items_game" {}',
                "scripts/npc/npc_units.txt": b'"DOTAUnits" {}',
                "scripts/npc/npc_heroes.txt": b'#base "heroes/axe.txt"\n"DOTAHeroes" {}',
                "scripts/npc/heroes/axe.txt": b'#base "../defaults/AXE.TXT"\n"DOTAHeroes" {}',
                base_resource: b'"DOTAHeroes" { "npc_dota_hero_axe" { "Model" "models/heroes/axe/axe.vmdl" } }',
            }
            self.write_test_vpk_entries(pak, schemas)
            _items, heroes, _units = generator.load_or_extract_schema(
                dota, extractor, cache, progress=lambda _message: None,
            )
            self.assertEqual(generator.load_hero_models(heroes)["npc_dota_hero_axe"], "models/heroes/axe/axe.vmdl")
            self.assertEqual(cached_base.read_bytes(), schemas[base_resource])
            del schemas[base_resource]
            self.write_test_vpk_entries(pak, schemas)
            with self.assertRaisesRegex(FileNotFoundError, "Required schema #base file.*axe.txt"):
                generator.load_or_extract_schema(dota, extractor, cache, progress=lambda _message: None)
            self.assertFalse(cached_base.exists())

    def test_schema_extraction_rejects_base_paths_outside_cache(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the integration test")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dota = root / "dota 2 beta"
            pak = dota / "game/dota/pak01_dir.vpk"
            pak.parent.mkdir(parents=True)
            self.write_test_vpk_entries(pak, {
                "scripts/items/items_game.txt": b'"items_game" {}',
                "scripts/npc/npc_units.txt": b'"DOTAUnits" {}',
                "scripts/npc/npc_heroes.txt": b'#base "../../../outside.txt"\n"DOTAHeroes" {}',
            })
            outside = root / "outside.txt"
            outside.write_text("preserve me")
            with self.assertRaisesRegex(ValueError, "Unsafe #base path"):
                generator.load_or_extract_schema(dota, extractor, root / "extracted", progress=lambda _message: None)
            self.assertEqual(outside.read_text(), "preserve me")

    @staticmethod
    def extractor_path():
        published_extractor = os.environ.get("DOTA2_COSMETIC_DISABLER_TEST_EXTRACTOR")
        if published_extractor:
            return Path(published_extractor).resolve()
        executable = "Dota2VpkExtractor.exe" if generator.os.name == "nt" else "Dota2VpkExtractor"
        return (
            Path(__file__).resolve().parents[1]
            / "tools"
            / "VpkExtractor"
            / "bin"
            / "Release"
            / "net10.0"
            / executable
        )

    @staticmethod
    def write_test_vpk(path, resource_path, payload):
        VpkExtractorIntegrationTests.write_test_vpk_entries(path, {resource_path: payload})

    @staticmethod
    def write_test_vpk_entries(path, resources):
        grouped = {}
        for resource_path, payload in resources.items():
            directory, filename = resource_path.rsplit("/", 1)
            stem, extension = filename.rsplit(".", 1)
            grouped.setdefault(extension, {}).setdefault(directory, []).append((stem, payload))

        tree = bytearray()
        for extension in sorted(grouped):
            tree.extend(extension.encode("utf-8") + b"\0")
            for directory in sorted(grouped[extension]):
                tree.extend(directory.encode("utf-8") + b"\0")
                for stem, payload in sorted(grouped[extension][directory]):
                    tree.extend(stem.encode("utf-8") + b"\0")
                    tree.extend(
                        struct.pack("<IHHIIH", zlib.crc32(payload), len(payload), 0x7FFF, 0, 0, 0xFFFF)
                    )
                    tree.extend(payload)
                tree.extend(b"\0")
            tree.extend(b"\0")
        tree.extend(b"\0")
        path.write_bytes(struct.pack("<III", 0x55AA1234, 1, len(tree)) + tree)

    def test_internal_extractor_reads_and_crc_validates_a_vpk_entry(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the integration test")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            vpk = root / "pak01_dir.vpk"
            paths_file = root / "paths.txt"
            output = root / "output"
            payload = b"current Dota schema fixture"
            self.write_test_vpk(vpk, "scripts/sample.txt", payload)
            paths_file.write_text("scripts/sample.txt\n", encoding="utf-8")

            process = subprocess.run(
                [
                    str(extractor),
                    "--vpk",
                    str(vpk),
                    "--output",
                    str(output),
                    "--paths-file",
                    str(paths_file),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertEqual((output / "scripts/sample.txt").read_bytes(), payload)
            result = json.loads(process.stdout)
            self.assertEqual(result["requested"], 1)
            self.assertEqual(result["extracted"], 1)
            self.assertEqual(result["missing"], [])

    def test_internal_packer_creates_a_crc_validated_override_vpk(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the integration test")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            staged = root / "staged"
            resources = {
                "models/items/test/cosmetic.vmdl_c": b"compiled cosmetic model fixture",
                "materials/models/items/test/cosmetic.vmat_c": b"compiled cosmetic material fixture",
                "particles/econ/items/test/cosmetic.vpcf_c": b"compiled cosmetic particle fixture",
                "particles/econ/items/test/cosmetic.vsnap_c": b"compiled cosmetic snapshot fixture",
            }
            for relative, payload in resources.items():
                resource = staged.joinpath(*relative.split("/"))
                resource.parent.mkdir(parents=True, exist_ok=True)
                resource.write_bytes(payload)
            archive = root / "pak99_dir.vpk"

            pack_progress = []
            packed = generator.pack_vpk(
                extractor,
                staged,
                archive,
                progress_update=lambda phase, completed, total: pack_progress.append(
                    (phase, completed, total)
                ),
            )
            self.assertEqual(packed, len(resources))
            self.assertEqual(pack_progress[0], ("pack", 1, len(resources)))
            self.assertEqual(pack_progress[-1], ("verify", len(resources), len(resources)))

            extracted = root / "extracted"
            extract_progress = []
            generator.extract_vpk(
                extractor,
                archive,
                tuple(resources),
                extracted,
                progress_update=lambda phase, completed, total: extract_progress.append(
                    (phase, completed, total)
                ),
            )
            self.assertEqual(
                extract_progress[-1],
                ("extract", len(resources), len(resources)),
            )
            for relative, payload in resources.items():
                self.assertEqual(extracted.joinpath(*relative.split("/")).read_bytes(), payload)

    def test_english_language_support_is_listed_extracted_and_renamed(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the integration test")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            vpk = root / "pak01_dir.vpk"
            self.write_test_vpk_entries(
                vpk,
                {
                    "resource/localization/dota_english.txt": b"english UI",
                    "resource/subtitles/intro_english.vtt": b"WEBVTT",
                    "resource/localization/dota_russian.txt": b"russian UI",
                },
            )
            listed = generator.list_vpk_resources(
                extractor,
                vpk,
                ("_english.txt", "_english.vtt"),
            )
            self.assertEqual(
                listed,
                [
                    "resource/localization/dota_english.txt",
                    "resource/subtitles/intro_english.vtt",
                ],
            )

            staged = root / "staged"
            support = generator.stage_english_language_support(
                extractor,
                vpk,
                root / "work",
                staged,
                "finnish",
            )
            self.assertEqual(
                support,
                [
                    "resource/localization/dota_finnish.txt",
                    "resource/subtitles/intro_finnish.vtt",
                ],
            )
            self.assertEqual(
                (staged / "resource/localization/dota_finnish.txt").read_bytes(),
                b"english UI",
            )

    def test_selected_interface_language_replaces_english_with_per_file_fallback(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the integration test")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            vpk = root / "pak01_dir.vpk"
            self.write_test_vpk_entries(
                vpk,
                {
                    "resource/localization/dota_english.txt": b"english Dota UI",
                    "resource/localization/dota_french.txt": b"French Dota UI",
                    "resource/localization/gameui_english.txt": b"English fallback UI",
                },
            )

            staged = root / "staged"
            support = generator.stage_language_support(
                extractor,
                vpk,
                root / "work",
                staged,
                "dutch",
                "french",
            )

            self.assertEqual(
                support,
                [
                    "resource/localization/dota_dutch.txt",
                    "resource/localization/gameui_dutch.txt",
                ],
            )
            self.assertEqual(
                (staged / "resource/localization/dota_dutch.txt").read_bytes(),
                b"French Dota UI",
            )
            self.assertEqual(
                (staged / "resource/localization/gameui_dutch.txt").read_bytes(),
                b"English fallback UI",
            )

    def test_loose_core_and_hero_demo_catalogs_preserve_selected_language(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dota = root / "dota 2 beta"
            core = dota / "game/core"
            valve = core / "resource/valve_english.txt"
            valve.parent.mkdir(parents=True)
            valve.write_bytes(b"English camera labels")
            valve.with_name("valve_french.txt").write_bytes(b"French camera labels")
            panorama = core / "panorama/localization/panorama_english.txt"
            panorama.parent.mkdir(parents=True)
            panorama.write_bytes(b"English Panorama fallback")
            hero_demo = dota / "game/dota_addons/hero_demo/resource"
            hero_demo.mkdir(parents=True)
            (hero_demo / "addon_english.txt").write_bytes(b"English Hero Demo")
            (hero_demo / "addon_french.txt").write_bytes(b"French Hero Demo")

            staging = root / "staging"
            alias_parent = root / "path-alias"
            alias_parent.mkdir()
            dota_alias = alias_parent / ".." / "dota 2 beta"
            core_support = generator.stage_core_language_support(
                dota_alias,
                staging,
                "dutch",
                "french",
            )
            addon_jobs = generator.stage_hero_demo_language_support(
                dota,
                root / "work",
                "dutch",
                "french",
            )

            self.assertEqual(
                core_support,
                [
                    "panorama/localization/panorama_dutch.txt",
                    "resource/valve_dutch.txt",
                ],
            )
            self.assertEqual(
                (staging / "resource/valve_dutch.txt").read_bytes(),
                b"French camera labels",
            )
            self.assertEqual(
                (staging / "panorama/localization/panorama_dutch.txt").read_bytes(),
                b"English Panorama fallback",
            )
            self.assertEqual(len(addon_jobs), 1)
            relative, staged_addon = addon_jobs[0]
            self.assertEqual(
                relative,
                "dota_dutch_addons/hero_demo/resource/addon_dutch.txt",
            )
            self.assertEqual(staged_addon.read_bytes(), b"French Hero Demo")

    def test_python_extraction_does_not_reuse_a_stale_missing_resource(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the integration test")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            vpk = root / "pak01_dir.vpk"
            output = root / "output"
            payload = b"fresh fixture"
            self.write_test_vpk(vpk, "scripts/sample.txt", payload)
            stale = output / "scripts/missing.txt"
            stale.parent.mkdir(parents=True)
            stale.write_bytes(b"stale data from an older build")

            generator.extract_vpk(
                extractor,
                vpk,
                ("scripts/sample.txt", "scripts/missing.txt"),
                output,
            )
            self.assertEqual((output / "scripts/sample.txt").read_bytes(), payload)
            self.assertFalse(stale.exists())

    def test_internal_extractor_rejects_traversal(self):
        extractor = self.extractor_path()
        if not extractor.is_file():
            self.skipTest("Build tools/VpkExtractor in Release mode to run the integration test")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            vpk = root / "pak01_dir.vpk"
            paths_file = root / "paths.txt"
            output = root / "output"
            self.write_test_vpk(vpk, "scripts/sample.txt", b"fixture")
            paths_file.write_text("../outside.txt\n", encoding="utf-8")

            process = subprocess.run(
                [
                    str(extractor),
                    "--vpk",
                    str(vpk),
                    "--output",
                    str(output),
                    "--paths-file",
                    str(paths_file),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(process.returncode, 0)
            self.assertFalse((root / "outside.txt").exists())


class PackagedReleaseSmokeTests(unittest.TestCase):
    def test_packaged_application_uses_its_embedded_extractor(self):
        exact_application = os.environ.get("DOTA2_COSMETIC_DISABLER_EXE")
        if not exact_application:
            self.skipTest("The release pipeline supplies the exact packaged executable")
        application = Path(exact_application).resolve()
        self.assertTrue(application.is_file(), f"Packaged application was not found: {application}")

        version = subprocess.run(
            [str(application), "--version"], capture_output=True, text=True,
            check=False, timeout=30,
        )
        self.assertEqual(version.returncode, 0, version.stderr)
        self.assertEqual(version.stdout.strip().split()[-1], generator.VERSION)

        for use_bases in (False, True):
            with self.subTest(schema_base_inheritance=use_bases):
                self._exercise_packaged_application(application, use_bases)

    def _exercise_packaged_application(self, application, use_bases):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            isolated_cwd = root / "isolated-working-directory"
            isolated_cwd.mkdir()
            clean_environment = os.environ.copy()
            clean_environment.pop("PYTHONPATH", None)
            clean_environment.pop("PYTHONHOME", None)
            clean_environment.pop("DOTA_DISABLE_COSMETICS_VPK_EXTRACTOR", None)
            clean_environment.pop("DOTA_DISABLE_COSMETICS_MODEL_PATCHER", None)

            gui_smoke = subprocess.run(
                [str(application), "gui", "--smoke-test"],
                cwd=isolated_cwd,
                env=clean_environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
            self.assertEqual(gui_smoke.returncode, 0, gui_smoke.stderr + gui_smoke.stdout)

            dota = root / "steamapps/common/dota 2 beta"
            pak = dota / "game/dota/pak01_dir.vpk"
            pak.parent.mkdir(parents=True)
            manifest = root / "steamapps/appmanifest_570.acf"
            manifest.write_text(
                '"AppState" { "appid" "570" "buildid" "98765432" "LastUpdated" "1770000000" }\n',
                encoding="utf-8",
            )
            default_model = (
                b"compiled default model fixture\x00"
                b"materials/models/heroes/test/head_color.vmat\x00"
                b"materials/models/items/event/test/head_color.vmat\x00"
            )
            default_material = b"compiled default material fixture"
            default_particle = b"compiled default particle fixture"
            neutral_particle = b"compiled neutral particle fixture"
            default_snapshot = b"compiled default particle snapshot fixture"
            items_game = b'''"items_game"
{
    "prefabs" { }
    "items"
    {
        "1"
        {
            "name" "default_head"
            "item_slot" "head"
            "baseitem" "1"
            "used_by_heroes" { "npc_dota_hero_test" "1" }
            "model_player" "models/heroes/test/default_head.vmdl"
        }
        "2"
        {
            "name" "cosmetic_head"
            "item_slot" "head"
            "used_by_heroes" { "npc_dota_hero_test" "1" }
            "model_player" "models/items/test/cosmetic_head.vmdl"
            "visuals"
            {
                "asset_modifier0"
                {
                    "type" "particle"
                    "asset" "particles/units/heroes/test/default_attack.vpcf"
                    "modifier" "particles/econ/items/test/cosmetic_attack.vpcf"
                }
                "asset_modifier1"
                {
                    "type" "particle_create"
                    "modifier" "particles/econ/items/test/cosmetic_ambient.vpcf"
                }
                "asset_modifier2"
                {
                    "type" "particle_snapshot"
                    "asset" "particles/units/heroes/test/default_pose.vsnap"
                    "modifier" "particles/econ/items/test/cosmetic_pose.vsnap"
                }
            }
        }
    }
}
'''
            npc_heroes = b'''"DOTAHeroes"
{
    "npc_dota_hero_base" { }
    "npc_dota_hero_test" { "Model" "models/heroes/test/test.vmdl" }
}
'''
            npc_units = b'''"DOTAUnits"
{
    "npc_dota_units_base" { "Model" "models/development/invisiblebox.vmdl" }
}
'''
            schemas = {
                "scripts/items/items_game.txt": items_game,
                "scripts/npc/npc_heroes.txt": npc_heroes,
                "scripts/npc/npc_units.txt": npc_units,
            }
            if use_bases:
                schemas.update({
                    "scripts/items/items_game.txt": b'#base "items_default.txt"\n"items_game" {}',
                    "scripts/items/items_default.txt": items_game,
                    "scripts/npc/npc_heroes.txt": b'#base "heroes/test.txt"\n"DOTAHeroes" {}',
                    "scripts/npc/heroes/test.txt": b'#base "../defaults/test.txt"\n"DOTAHeroes" {}',
                    "scripts/npc/defaults/test.txt": npc_heroes,
                    "scripts/npc/npc_units.txt": b'#base "units_default.txt"\n"DOTAUnits" {}',
                    "scripts/npc/units_default.txt": npc_units,
                })
            VpkExtractorIntegrationTests.write_test_vpk_entries(
                pak,
                {
                    **schemas,
                    "models/heroes/test/default_head.vmdl_c": default_model,
                    "materials/models/heroes/test/head_color.vmat_c": default_material,
                    "particles/units/heroes/test/default_attack.vpcf_c": default_particle,
                    "particles/error/null.vpcf_c": neutral_particle,
                    "particles/units/heroes/test/default_pose.vsnap_c": default_snapshot,
                },
            )

            process = subprocess.run(
                [
                    str(application),
                    "build",
                    "--dota",
                    str(dota),
                    "--work",
                    str(root / "work"),
                ],
                cwd=isolated_cwd,
                env=clean_environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=120,
            )
            self.assertEqual(process.returncode, 0, process.stderr + process.stdout)
            output = dota / f"game/dota_{generator.DEFAULT_LANGUAGE}"
            marker = json.loads((output / generator.MARKER_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(marker["deployment_mode"], generator.VPK_DEPLOYMENT_MODE)
            expected_resources = {
                "models/items/test/cosmetic_head.vmdl_c": default_model,
                "particles/econ/items/test/cosmetic_attack.vpcf_c": default_particle,
                "particles/econ/items/test/cosmetic_ambient.vpcf_c": neutral_particle,
                "particles/econ/items/test/cosmetic_pose.vsnap_c": default_snapshot,
            }
            self.assertEqual(set(marker["resources"]), set(expected_resources))
            archive = output / marker["files"][0]
            self.assertTrue(archive.is_file())
            self.assertEqual(marker["archive_sha256"], generator.sha256_file(archive))
            unpacked = root / "unpacked-release-vpk"
            generator.extract_vpk(
                VpkExtractorIntegrationTests.extractor_path(),
                archive,
                marker["resources"],
                unpacked,
            )
            for relative, payload in expected_resources.items():
                self.assertEqual(unpacked.joinpath(*relative.split("/")).read_bytes(), payload)
            self.assertEqual(marker["dota_version"]["steam_build_id"], "98765432")
            self.assertEqual(set(marker["enabled_categories"]), generator.DEFAULT_CATEGORIES)
            history = json.loads((root / "work" / generator.HISTORY_FILENAME).read_text(encoding="utf-8"))
            self.assertEqual(history["entries"][-1]["dota_version"]["steam_build_id"], "98765432")
            self.assertEqual(
                set(history["entries"][-1]["enabled_categories"]),
                generator.DEFAULT_CATEGORIES,
            )

            status = subprocess.run(
                [str(application), "status", "--dota", str(dota)],
                cwd=isolated_cwd,
                env=clean_environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            self.assertEqual(status.returncode, 0, status.stderr + status.stdout)
            self.assertIn("Status: CURRENT", status.stdout)

            history_command = subprocess.run(
                [str(application), "history", "--work", str(root / "work")],
                cwd=isolated_cwd,
                env=clean_environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            self.assertEqual(
                history_command.returncode,
                0,
                history_command.stderr + history_command.stdout,
            )
            self.assertIn("Steam build 98765432", history_command.stdout)

            sentinel = output / "unowned-language-file.txt"
            sentinel.write_text("preserve me", encoding="utf-8")
            clean_command = subprocess.run(
                [str(application), "clean", "--dota", str(dota)],
                cwd=isolated_cwd,
                env=clean_environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            self.assertEqual(
                clean_command.returncode,
                0,
                clean_command.stderr + clean_command.stdout,
            )
            self.assertFalse(archive.exists())
            self.assertFalse((output / generator.MARKER_FILENAME).exists())
            self.assertTrue(sentinel.is_file())

            post_clean_status = subprocess.run(
                [str(application), "status", "--dota", str(dota)],
                cwd=isolated_cwd,
                env=clean_environment,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            self.assertEqual(
                post_clean_status.returncode,
                0,
                post_clean_status.stderr + post_clean_status.stdout,
            )
            self.assertIn("Status: NOT BUILT", post_clean_status.stdout)


if __name__ == "__main__":
    unittest.main()
