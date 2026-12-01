import sqlite3
import unittest
from types import SimpleNamespace

import index_access as access


class OwnerCandidatesTest(unittest.TestCase):
    def report(self, source, limit=100):
        with sqlite3.connect(':memory:') as db:
            db.executescript(access.SCHEMA)
            sites, ingress, calls, definitions = access.summarize(source, 'src/test.c')
            db.executemany('INSERT INTO sites VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)', sites)
            db.executemany('INSERT INTO ingress VALUES (?,?,?,?,?,?,?,?)', ingress)
            db.executemany('INSERT INTO calls VALUES (?,?,?,?)', calls)
            db.executemany('INSERT INTO definitions VALUES (?,?)', definitions)
            db.execute("INSERT INTO files VALUES ('src/test.c','fixture')")
            db.executemany('INSERT INTO native_members VALUES (?,?,?,?,?,?)',
                           access.native_members(source, 'src/test.c'))
            return access.owner_candidates(db, SimpleNamespace(function=[], limit=limit),
                                           [(0, access.DRAM_SIZE), (access.BASE, access.END)],
                                           None, access.bound_parameters(db, None))

    def test_overlap_mirrors_and_adjacent_globals(self):
        result = self.report('''void sample(void) {
            w_u32(0x80010000, 0); r_u16(0xA0010002);
            r_u32(0x80010004); state.count = 2;
        }''')
        self.assertEqual(result['candidate_count'], 2)
        first = result['candidates'][0]
        self.assertEqual((first['lo'], first['hi'], first['site_count']), (0x10000, 0x10004, 2))
        self.assertIn('mixed_access_widths', first['blockers'])
        self.assertEqual(first['owner_hints'][0]['field'], 'state.count')
        self.assertEqual(first['sites'][0]['source_sha256'], 'fixture')

    def test_bulk_does_not_merge_globals_and_loans_are_not_writers(self):
        result = self.report('''void sample(void) {
            memset(psx_addr(0x80010000, 1024), 0, 1024);
            r_u32(0x80010000); r_u32(0x80010008);
            psx_addr(0x80010008, 4);
        }''')
        self.assertEqual(result['candidate_count'], 2)
        self.assertEqual(result['coverage']['wide_span_sites'], 2)
        for group in result['candidates']:
            self.assertIn('overlapping_bulk_access', group['blockers'])
            self.assertEqual(group['writers'], [])
        self.assertTrue(any('address_loans_unknown_effects' in g['blockers'] for g in result['candidates']))

    def test_parameter_witness_unknown_extent_and_scratchpad(self):
        result = self.report('''void leaf(uint32 p) {
            r_u32(p + 4); psx_addr(p + 4, sizeof(UNKNOWN));
        }
        void entry(void) { leaf(0x1F800020); }
        ''')
        group = result['candidates'][0]
        self.assertEqual(group['lo'], access.BASE + 0x24)
        self.assertEqual(group['direct_scalar_sites'], 0)
        self.assertEqual(group['call_bound_sites'], 1)
        self.assertIn('unknown_extent_anchor', group['blockers'])
        self.assertTrue(group['sites'][0]['call_chain'])
        self.assertIn('0x24:4', group['query'])

    def test_dynamic_and_mmio_are_not_guessed_globals(self):
        result = self.report('''void sample(uint32 p) {
            r_u32(0x1F801000); r_u32(p * 4 + 0x80010000);
        }''')
        self.assertEqual(result['candidate_count'], 0)
        self.assertEqual(result['unresolved_by_function']['count'], 2)
        self.assertEqual(result['dynamic_base_candidate_count'], 1)
        self.assertEqual(result['dynamic_base_candidates'][0]['lo'], 0x10000)
        self.assertEqual(result['dynamic_base_candidates'][0]['extent'], 'unknown')

    def test_dynamic_base_rejects_ambiguous_or_nonadditive_address(self):
        self.assertIsNone(access.dynamic_fixed_base('0x80010000 + 0x80020000 + i'))
        self.assertIsNone(access.dynamic_fixed_base('i - 0x80010000'))
        self.assertIsNone(access.dynamic_fixed_base('0x80010000 | i'))
        self.assertIsNone(access.dynamic_fixed_base('0x1F801000 + i'))
        self.assertEqual(access.dynamic_fixed_base('0x80010000 + 8 + i * 12')[0], 0x10008)

    def test_counts_survive_zero_output_limit(self):
        result = self.report('void sample(void) { r_u32(0x80010000); }', limit=0)
        self.assertEqual(result['candidate_count'], 1)
        self.assertEqual(result['coverage']['direct_scalar_sites'], 1)
        self.assertEqual(result['candidates'], [])

    def test_repeated_calls_on_one_line_are_distinct_sites(self):
        result = self.report('void sample(void) { r_u32(0x80010000) + r_u32(0x80010000); }')
        self.assertEqual(result['candidates'][0]['direct_scalar_sites'], 2)


if __name__ == '__main__':
    unittest.main()
