"""Check the deliberately narrow local-jump origin normalization"""
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from shared_function_bindings import local_jump_shape


class LocalJumpOrigins(unittest.TestCase):
    def words(self, base=0x80010000, override=None):
        raw = [0x24020007, 0x08000000 | ((base+16) >> 2 & 0x3ffffff), 0, 0x24020009, 0x03e00008, 0]
        if override:
            for index, word in override.items():
                raw[index] = word
        return [(base+i*4, word) for i, word in enumerate(raw)]

    def shape(self, base=0x80010000, override=None):
        return local_jump_shape(self.words(base, override), [(base, base+24)], base)

    def test_internal_jump_relocation(self):
        self.assertEqual(self.shape(), self.shape(0x80020000))

    def test_wrong_internal_destination_is_distinct(self):
        self.assertNotEqual(self.shape(), self.shape(override={1: 0x08004003}))

    def test_scalar_register_and_nop_are_retained(self):
        for change in ({0:0x24020008}, {0:0x24030007}, {2:0x24420001}):
            with self.subTest(change=change):
                self.assertNotEqual(self.shape(), self.shape(override=change))

    def test_calls_and_external_jumps_rejected(self):
        for word in (0x0c004004, 0x08004020, 0x0320f809):
            with self.subTest(word=word), self.assertRaises(ValueError):
                self.shape(override={1:word})

    def test_regimm_link_rejected(self):
        with self.assertRaises(ValueError):
            self.shape(override={1:0x04110002})

    def test_gp_dependency_rejected(self):
        with self.assertRaises(ValueError):
            self.shape(override={0:0x8f820004})

    def test_ra_observation_rejected(self):
        with self.assertRaises(ValueError):
            self.shape(override={0:0x03e01021})

    def test_external_conditional_branch_rejected(self):
        with self.assertRaises(ValueError):
            self.shape(override={0:0x10400020})

    def test_incomplete_instruction_coverage_rejected(self):
        with self.assertRaises(ValueError):
            local_jump_shape(self.words()[:-1], [(0x80010000,0x80010018)], 0x80010000)

    def test_chunk_layout_is_retained(self):
        self.assertNotEqual(self.shape(), local_jump_shape(self.words(), [(0x80010000,0x8001000c),(0x8001000c,0x80010018)],0x80010000))

    def test_open_fallthrough_rejected(self):
        with self.assertRaises(ValueError):
            self.shape(override={4:0x24420001})


if __name__ == '__main__':
    unittest.main()
