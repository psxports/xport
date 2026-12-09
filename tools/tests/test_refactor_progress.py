"""Verify lexical memory categories and preserved baseline archive accounting"""
import io
from pathlib import Path, PurePosixPath
import tarfile
import tempfile
import unittest
import warnings
import zipfile

from refactor_progress import baseline_files, inventory, progress_values, source_counts


class ProgressTests(unittest.TestCase):
    def test_all_four_categories(self):
        code = b'void fn_80010000(void) { r_u32(0); w_u16(2, 0); psx_addr(4, 8); memset(SCRATCHPAD, 0, sizeof(SCRATCHPAD)); }'
        row = source_counts(code)
        self.assertEqual(tuple(row[key] for key in ('F', 'R', 'P', 'S')), (1, 2, 1, 1))

    def test_comments_strings_and_native_scratch_are_excluded(self):
        code = b'/* psx_addr(0, 4); SCRATCHPAD[0] */ void f(void) { puts("SCRATCHPAD psx_addr(0, 4)"); geometry_workspace.scratch.xy[0] = 0; owner->SCRATCHPAD = 0; }'
        row = source_counts(code)
        self.assertEqual((row['P'], row['S']), (0, 0))

    def test_pointer_boundary_names_share_one_category(self):
        code = (b'void f(void) { psx_addr(0, 4); xport_guest_ptr(4, 8); '
                b'xport_guest_cptr(12, 16); xport_guest_ptr(28, 4); '
                b'/* xport_guest_cptr(0, 4); */ puts("xport_guest_ptr(0, 4)"); '
                b'other_xport_guest_ptr(0, 4); }')
        self.assertEqual(source_counts(code)['P'], 4)

    def test_pointer_boundary_names_in_baseline_and_current(self):
        before = inventory({'src/a.c': b'void f(void) { psx_addr(0, 4); xport_guest_ptr(4, 4); xport_guest_cptr(8, 4); }'})
        current = inventory({'src/a.c': b'void f(void) { xport_guest_cptr(8, 4); }'})
        self.assertEqual((before['P'], current['P']), (3, 1))
        self.assertEqual(progress_values(before, current)['percent'], 67)

    def test_pointer_boundary_spliced_names_and_inactive_code(self):
        code = b'#if 0\nvoid f(void) { xport_guest_\\\nptr(0, 4); xport_guest_cptr(4, 4); }\n#endif\n'
        self.assertEqual(source_counts(code)['P'], 2)

    def test_direct_read_write_and_alias_binding_sites(self):
        row = source_counts(b'void f(void) { SCRATCHPAD[0] = SCRATCHPAD[1]; uint32 *p = SCRATCHPAD; use(p); }')
        self.assertEqual(row['S'], 3)

    def test_unevaluated_operands_are_excluded(self):
        row = source_counts(b'void f(void) { a = sizeof SCRATCHPAD; b = sizeof(SCRATCHPAD[SCRATCHPAD[0]]); c = sizeof p[SCRATCHPAD[0]]; d = __alignof(SCRATCHPAD); }')
        self.assertEqual(row['S'], 0)

    def test_simple_declarations_are_excluded(self):
        row = source_counts(b'extern uint32 SCRATCHPAD[256]; void f(void) { extern uint32 SCRATCHPAD[256]; SCRATCHPAD[0] = 1; }')
        self.assertEqual(row['S'], 1)

    def test_inactive_sites_and_line_splices_match_existing_policy(self):
        row = source_counts(b'#if 0\nvoid f(void) { psx_addr(0, 4); SCRATCHPAD[0] = 1; }\n#endif\n')
        self.assertEqual((row['P'], row['S']), (1, 1))

    def test_new_categories_are_in_total_and_nonzero_files(self):
        row = inventory({'src/gpu.c': b'void f(void) { psx_addr(0, 4); SCRATCHPAD[0] = 0; }'})
        self.assertEqual((row['F'], row['R'], row['P'], row['S']), (0, 0, 1, 1))
        self.assertIn('src/gpu.c', row['nonzero_files'])
        before = dict(F=1, R=1, P=1, S=1)
        result = progress_values(before, row)
        self.assertEqual((result['percent'], result['remaining_sites']), (50, 2))

    def test_zero_denominator_and_negative_progress_are_preserved(self):
        zero = dict(F=0, R=0, P=0, S=0)
        self.assertIsNone(progress_values(zero, zero)['percent'])
        self.assertEqual(progress_values(dict(F=1, R=0, P=0, S=0), dict(F=0, R=0, P=2, S=0))['percent'], -100)

    def test_title_uses_integer_percent_as_before(self):
        result = progress_values(dict(F=1000, R=0, P=0, S=0), dict(F=0, R=0, P=1, S=0))
        self.assertEqual(result['percent'], 100)
        self.assertEqual(result['chat_title'], 'refactor: 100%')
        result = progress_values(dict(F=1000000, R=0, P=0, S=0), dict(F=0, R=0, P=1, S=0))
        self.assertEqual(result['chat_title'], 'refactor: 100%')
        self.assertEqual(progress_values(dict(F=1, R=0, P=0, S=0), dict(F=0, R=0, P=0, S=0))['chat_title'], 'refactor: 100%')

    def test_zip_and_tar_keep_same_source_scope_without_extraction(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            entries = {'src/a.c': b'void fn_80010000(void) {}', 'src/b.cpp': b'void f() {}', 'src/header.h': b'ignored', '../src/escape.c': b'ignored'}
            zipped = root / 'baseline.zip'
            with zipfile.ZipFile(zipped, 'w') as archive:
                for name, data in entries.items(): archive.writestr(name, data)
            tarred = root / 'historical.zip'
            with tarfile.open(tarred, 'w') as archive:
                for name, data in entries.items():
                    info = tarfile.TarInfo(name); info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
            z, kind = baseline_files(zipped, PurePosixPath('src'))
            t, tar_kind = baseline_files(tarred, PurePosixPath('src'))
            self.assertEqual((kind, tar_kind), ('ZIP', 'TAR'))
            self.assertEqual(z, t)
            self.assertEqual(set(z), {'src/a.c', 'src/b.cpp'})

    def test_duplicate_archive_members_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'baseline.zip'
            with warnings.catch_warnings():
                warnings.simplefilter('ignore', UserWarning)
                with zipfile.ZipFile(path, 'w') as archive:
                    archive.writestr('src/a.c', 'first')
                    archive.writestr('./src/a.c', 'second')
            with self.assertRaisesRegex(ValueError, 'duplicate'):
                baseline_files(path, PurePosixPath('src'))

    def test_prefixed_archives_preserve_direct_c_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            entries = {'project/src/a.c': b'kept', 'project/src/nested/b.c': b'ignored',
                       'project/src/c.cpp': b'ignored', 'project/src/a.h': b'ignored',
                       'other/src/b.c': b'ignored', 'project/../src/escape.c': b'ignored'}
            for suffix in ('zip', 'tar'):
                path = Path(directory) / ('baseline.' + suffix)
                if suffix == 'zip':
                    with zipfile.ZipFile(path, 'w') as archive:
                        for name, data in entries.items():
                            archive.writestr(name, data)
                else:
                    with tarfile.open(path, 'w') as archive:
                        for name, data in entries.items():
                            info = tarfile.TarInfo(name)
                            info.size = len(data)
                            archive.addfile(info, io.BytesIO(data))
                files, _ = baseline_files(path, PurePosixPath('src'), PurePosixPath('project'), True)
                self.assertEqual(files, {'src/a.c': b'kept'})
                missing, _ = baseline_files(path, PurePosixPath('src'), PurePosixPath('missing'), True)
                self.assertEqual(missing, {})

    def test_prefixed_duplicate_members_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'baseline.zip'
            with zipfile.ZipFile(path, 'w') as archive:
                archive.writestr('project/src/a.c', 'first')
                archive.writestr('./project/src/a.c', 'second')
            with self.assertRaisesRegex(ValueError, 'duplicate'):
                baseline_files(path, PurePosixPath('src'), PurePosixPath('project'), True)
