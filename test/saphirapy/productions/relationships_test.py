import unittest

from brom_drake.productions.all import (
    ChemLab1,
    ChemLab2,
    CircleCalibration1,
    CornellTech1,
    CornellTech2,
    CornerTracking1,
    GraspSelection1,
    KinematicMotionPlanningProduction,
    OfflineDynamicMotionPlanningProduction,
    ShelfPlanning1,
    WarehouseLogistics1,
)
from brom_drake.productions.types import WristPathTrackingProduction

from saphirapy.productions.relationships import (
    ALL_SUPPORTED_PRODUCTIONS,
    RELATED_PRODUCTIONS,
    STANDALONE_PRODUCTIONS,
    related_production_names,
    supported_production_infos,
)


class TestRelatedProductions(unittest.TestCase):
    def test_the_derived_map_equals_the_hand_written_one_it_replaced(self):
        self.assertEqual(
            RELATED_PRODUCTIONS,
            {
                KinematicMotionPlanningProduction: [ChemLab1, ShelfPlanning1],
                OfflineDynamicMotionPlanningProduction: [ChemLab2, CornellTech1],
                WristPathTrackingProduction: [CircleCalibration1, CornerTracking1],
            },
        )

    def test_the_standalone_productions_have_no_related_productions(self):
        self.assertEqual(
            STANDALONE_PRODUCTIONS,
            [GraspSelection1, WarehouseLogistics1, CornellTech2],
        )
        for production in STANDALONE_PRODUCTIONS:
            with self.subTest(production=production.__name__):
                self.assertIn(production, ALL_SUPPORTED_PRODUCTIONS)
                self.assertEqual(related_production_names(production), [])

    def test_cornell_tech2_is_not_swapped_with_its_parent_class_relatives(self):
        # CornellTech2 subclasses CornellTech1, but takes performers, not a planning function
        self.assertTrue(issubclass(CornellTech2, OfflineDynamicMotionPlanningProduction))
        self.assertEqual(related_production_names(CornellTech2), [])
        self.assertNotIn(CornellTech2, RELATED_PRODUCTIONS[OfflineDynamicMotionPlanningProduction])

    def test_the_supported_set_is_the_nine_productions(self):
        self.assertEqual(
            {prod.__name__ for prod in ALL_SUPPORTED_PRODUCTIONS},
            {
                "ChemLab1",
                "ShelfPlanning1",
                "ChemLab2",
                "CornellTech1",
                "GraspSelection1",
                "WarehouseLogistics1",
                "CircleCalibration1",
                "CornerTracking1",
                "CornellTech2",
            },
        )

    def test_related_names_leave_out_the_production_itself(self):
        self.assertEqual(related_production_names(ShelfPlanning1), ["ChemLab1"])
        self.assertEqual(related_production_names(ChemLab2), ["CornellTech1"])
        self.assertEqual(related_production_names(CircleCalibration1), ["CornerTracking1"])
        self.assertEqual(related_production_names(CornerTracking1), ["CircleCalibration1"])

    def test_every_supported_entry_has_a_starter(self):
        infos = supported_production_infos()
        self.assertEqual({info.production_class for info in infos}, ALL_SUPPORTED_PRODUCTIONS)
        for info in infos:
            with self.subTest(production=info.name):
                self.assertTrue(info.starter)


if __name__ == "__main__":
    unittest.main()
