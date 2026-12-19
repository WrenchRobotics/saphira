"""Saphira builds every production it runs with its brom_drake watcher on.

Saphira measures a run from what the watcher records, so a restaged script's
``easy_cast_and_build()`` call gets ``with_watcher=True`` however the script set it.
"""

import ast
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import brom_drake.productions.all as brom_all
from brom_drake.productions.catalog import list_productions

import saphirapy.restage_and_run_production as restage_module
from saphirapy.restaging import force_watcher_in_ast


def _forced(code: str, production_class=brom_all.ChemLab1) -> str:
    tree = ast.parse(code)
    out = force_watcher_in_ast(tree, production_class)
    compile(out, filename="<forced>", mode="exec")
    return ast.unparse(out)


class TestForceWatcherInAst(unittest.TestCase):
    def test_false_by_keyword_becomes_true(self):
        self.assertEqual(
            _forced("production.easy_cast_and_build(planner.plan, with_watcher=False)"),
            "production.easy_cast_and_build(planner.plan, with_watcher=True)",
        )

    def test_a_call_that_leaves_it_out_gets_it_written(self):
        self.assertEqual(
            _forced("production.easy_cast_and_build(planner.plan)"),
            "production.easy_cast_and_build(planner.plan, with_watcher=True)",
        )

    def test_other_keywords_stay(self):
        self.assertEqual(
            _forced(
                "production.easy_cast_and_build(planner.plan, with_watcher=False, collision_threshold=0.01)"
            ),
            "production.easy_cast_and_build(planner.plan, collision_threshold=0.01, with_watcher=True)",
        )

    def test_false_by_position_becomes_true_in_place(self):
        # ChemLab1.easy_cast_and_build(planning_algorithm, with_watcher, async_planning, ...)
        self.assertEqual(
            _forced("production.easy_cast_and_build(planner.plan, False, True)"),
            "production.easy_cast_and_build(planner.plan, True, True)",
        )

    def test_unpacked_keywords_cannot_turn_it_off(self):
        self.assertEqual(
            _forced("production.easy_cast_and_build(planner.plan, **options)"),
            "production.easy_cast_and_build(planner.plan, **{**options, 'with_watcher': True})",
        )

    def test_several_unpacked_dicts_merge_into_one(self):
        self.assertEqual(
            _forced(
                "production.easy_cast_and_build(planner.plan, with_watcher=False, **a, speeds=s, **b)"
            ),
            "production.easy_cast_and_build(planner.plan, speeds=s, **{**a, **b, 'with_watcher': True})",
        )

    def test_unpacked_positional_arguments_are_left_alone(self):
        code = "production.easy_cast_and_build(*arguments)"
        self.assertEqual(_forced(code), code)

    def test_the_position_comes_from_the_production_class(self):
        # GraspSelection1.easy_cast_and_build(grasp_selection_algorithm, with_watcher, ...)
        self.assertEqual(
            _forced("production.easy_cast_and_build(selector, False)", brom_all.GraspSelection1),
            "production.easy_cast_and_build(selector, True)",
        )

    def test_calls_inside_main_are_found(self):
        code = (
            "def main():\n"
            "    production = ChemLab1()\n"
            "    diagram, context = production.easy_cast_and_build(planner.plan, with_watcher=False)\n"
        )
        self.assertIn("with_watcher=True", _forced(code))
        self.assertNotIn("with_watcher=False", _forced(code))

    def test_a_production_without_the_parameter_is_unchanged(self):
        class NoWatcherProduction:
            def easy_cast_and_build(self, planning_algorithm):
                pass

        code = "production.easy_cast_and_build(planner.plan)"
        self.assertEqual(_forced(code, NoWatcherProduction), code)

    def test_the_input_tree_is_not_changed(self):
        tree = ast.parse("production.easy_cast_and_build(planner.plan, with_watcher=False)")
        force_watcher_in_ast(tree, brom_all.ChemLab1)
        self.assertIn("with_watcher=False", ast.unparse(tree))


class TestRestagedRunsHaveAWatcher(unittest.TestCase):
    """End to end: GraspSelection1's starter, edited to turn the watcher off, still gets one."""

    def test_a_starter_that_turns_the_watcher_off_still_records(self):
        (info,) = [entry for entry in list_productions() if entry.name == "GraspSelection1"]
        starter = info.starter_text()
        self.assertIn("with_watcher=True", starter)

        with TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            target_file = tmp_path / "grasp_selection1.py"
            target_file.write_text(starter.replace("with_watcher=True", "with_watcher=False"))

            collect = restage_module._collect_additional_metrics
            with mock.patch.object(
                restage_module, "_collect_additional_metrics", side_effect=collect
            ) as spy:
                previous_directory = os.getcwd()
                try:
                    result = restage_module.restage_and_run_one(
                        target_file=target_file,
                        production_class_name="GraspSelection1",
                        output_dir=tmp_path / "out",
                    )
                finally:
                    os.chdir(previous_directory)

            self.assertEqual(result["exit_code"], 0)
            restaged = Path(result["restaged_file"]).read_text()
            self.assertIn("with_watcher=True", restaged)
            self.assertNotIn("with_watcher=False", restaged)
            production = spy.call_args.args[0]
            self.assertIsNotNone(getattr(production, "watcher", None))
            self.assertEqual(result["metrics"]["Grasp Success"], 1.0)


if __name__ == "__main__":
    unittest.main()
