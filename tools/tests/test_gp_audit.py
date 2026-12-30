import unittest
from contextlib import closing
import sqlite3
import tempfile
from unittest.mock import patch
from pathlib import Path
from gp_audit import (audit, complete_binding_rows, constant_gp_expressions, literal_gp_expressions,
                      listing_gp_offsets, reachable_static_helpers, selected_rows, sole_wrapper_name,
                      static_helper_index)
from project_context import connect, source_body


class ListingGpOffsetsTests(unittest.TestCase):
    def test_symbolic_display_decodes_raw_gp_operand(self):
        listing = '800260C8  d4 09 82 8f             lw $v0, dword_80077248'
        self.assertEqual(listing_gp_offsets(listing), [0x9d4])

    def test_bytes_override_inconsistent_display(self):
        listing = '800260C8  d4 09 82 8f             lw $v0, -4($gp)'
        self.assertEqual(listing_gp_offsets(listing), [0x9d4])

    def test_multiword_and_negative_displacement(self):
        listing = '80010000  00 80 02 3c ec ff 82 8f 00 00 82 af lw $v0, symbolic'
        self.assertEqual(listing_gp_offsets(listing), [-20, 0])

    def test_non_gp_memory_is_ignored(self):
        self.assertEqual(listing_gp_offsets('80010000  ec ff 42 8c lw $v0, -20($v0)'), [])

    def test_legacy_text_without_bytes(self):
        self.assertEqual(listing_gp_offsets('lw $v0, -0x14($gp)'), [-20])

    def test_partial_word_is_rejected(self):
        with self.assertRaises(ValueError):
            listing_gp_offsets('80010000  ec ff 82 lw $v0, symbolic')


class ConstantGpExpressionTests(unittest.TestCase):
    def expressions(self, body):
        return constant_gp_expressions('void owner(void) {\n'+body+'\n}', 0x80061000)

    def test_isolated_const_add_subtract_and_unsigned_wrap(self):
        result = self.expressions('const uint32 gp=0x80061000u;\n'
                                  'w_u32(gp + 4u, r_s16(gp - 0x14u));\n'
                                  'psx_addr(gp + 0xffffffffu, 1);')
        self.assertEqual([item['expected_address'] for item in result],
                         [0x80061004, 0x80060fec, 0x80060fff])
        self.assertEqual([item['accessor'] for item in result], ['w_u32', 'r_s16', 'psx_addr'])

    def test_mutation_shadow_escape_wrong_base_or_directive_rejects(self):
        declarations = 'const uint32 gp=0x80061000u;\n'
        for body in ['uint32 gp=0x80061000u;w_u32(gp+4u,0);',
                     declarations+'gp=0;w_u32(gp+4u,0);',
                     declarations+'{uint32 gp=0;w_u32(gp+4u,0);}',
                     declarations+'escape(&gp);w_u32(gp+4u,0);',
                     declarations+'w_u32(gp+4u+index,0);',
                     declarations+'\n#if ENABLED\nw_u32(gp+4u,0);\n#endif',
                     'const uint32 gp=0x80062000u;w_u32(gp+4u,0);']:
            with self.subTest(body=body):
                self.assertEqual(self.expressions(body), [])

    def test_comments_strings_and_unsupported_integer_spellings(self):
        result = self.expressions('const uint32 gp=0x80061000u;\n'
                                  '/* gp=0; w_u32(gp+8u,0); */\n'
                                  'puts("gp=0;w_u32(gp+8u,0);");\n'
                                  'w_u32(gp+4u,0);w_u32(gp+04u,0);w_u32(gp+0x100000000u,0);')
        self.assertEqual([item['expected_address'] for item in result], [0x80061004])

    def test_declaration_inside_nested_scope_or_parameter_does_not_bind(self):
        self.assertEqual(self.expressions('{const uint32 gp=0x80061000u;w_u32(gp+4u,0);}'), [])
        self.assertEqual(constant_gp_expressions('void owner(uint32 gp) {'
                         'const uint32 gp=0x80061000u;w_u32(gp+4u,0);}', 0x80061000), [])


class StaticHelperTests(unittest.TestCase):
    def helpers(self, definitions, body='first();'):
        return reachable_static_helpers('void owner(void) {\n'+body+'\n}',
                                        static_helper_index(definitions, 'src/test.c'))

    def test_direct_nested_calls_keep_chain_and_current_hash(self):
        definitions = ('static void second(void) { w_u32(0x80061000,0); }\n'
                       'static void first(void) { second(); }\n')
        result = self.helpers(definitions)
        self.assertEqual([item['name'] for item in result], ['first', 'second'])
        self.assertEqual(result[1]['call_path'], ['first', 'second'])
        self.assertEqual(len(result[1]['sha256']), 64)

    def test_original_public_macro_and_duplicate_definitions_are_not_helpers(self):
        for definition in ['void first(void) {w_u32(0x80061000,0);}',
                           'static void first(void) {FUNCTION_MARKER(1,"GAME");w_u32(0x80061000,0);}',
                           'static void sub_80010000(void) {w_u32(0x80061000,0);}',
                           '#define first replaced\nstatic void first(void) {w_u32(0x80061000,0);}',
                           'static void first(void) {}\nstatic void first(void) {}']:
            with self.subTest(definition=definition):
                self.assertEqual(self.helpers(definition), [])

    def test_non_calls_shadowing_declarations_and_unevaluated_uses_reject(self):
        definitions = 'static void first(void) {w_u32(0x80061000,0);}'
        for body in ['puts("first()");/*first();*/', 'consume(first);',
                     'uint32 first=0;first();', 'void first(void);',
                     'sizeof(first());', 'target.first();', 'target->first();',
                     'first();consume(&first);', '#if ENABLED\nfirst();\n#endif']:
            with self.subTest(body=body):
                self.assertEqual(self.helpers(definitions, body), [])

    def test_recursive_cycle_stops_and_depth_is_bounded(self):
        definitions = 'static void first(void) {second();}\nstatic void second(void) {first();}'
        self.assertEqual(len(self.helpers(definitions)), 2)
        definitions = '\n'.join('static void helper%d(void) {helper%d();}' % (i,i+1) for i in range(10))
        self.assertEqual(len(self.helpers(definitions, 'helper0();')), 8)

    def test_public_helper_only_for_a_sole_marked_wrapper(self):
        definitions = 'void first(uint32 object) {w_u32(0x80061000,object);}'
        helpers = static_helper_index(definitions, 'src/test.c', include_public=True)
        owner = 'void owner(uint32 object) {FUNCTION_MARKER(1,"GAME");first(object);}'
        self.assertEqual(sole_wrapper_name(owner), 'first')
        self.assertEqual(reachable_static_helpers(owner, helpers)[0]['helper_kind'], 'sole_wrapper')
        for body in ['first(object);', 'FUNCTION_MARKER(1,"GAME");w_u32(0,0);first(object);',
                     'FUNCTION_MARKER(1,"GAME");first(object);second();',
                     'FUNCTION_MARKER(1,"GAME");if(object)first(object);']:
            with self.subTest(body=body):
                self.assertEqual(reachable_static_helpers('void owner(uint32 object) {'+body+'}', helpers), [])

    def test_wrapper_does_not_traverse_more_public_bodies(self):
        definitions = 'void first(void) {second();}\nvoid second(void) {w_u32(0x80061000,0);}'
        helpers = static_helper_index(definitions, 'src/test.c', include_public=True)
        result = reachable_static_helpers('void owner(void) {FUNCTION_MARKER(1,"GAME");return first();}', helpers)
        self.assertEqual([item['name'] for item in result], ['first'])


class LiteralGpExpressionTests(unittest.TestCase):
    def test_exact_numeric_base_plus_minus_and_byte_offsets(self):
        source = 'r_u8(0x80065304u+0x854u);r_u8(0x80065304u+0x855u);w_u32(0x80065304u-4u,0);'
        self.assertEqual([item['expected_address'] for item in literal_gp_expressions(source, 0x80065304)],
                         [0x80065b58, 0x80065b59, 0x80065300])

    def test_wrong_base_nonconstant_octal_and_noncode_are_rejected(self):
        source = ('r_u8(0x80065300u+4u);r_u8(0x80065304u+index);r_u8(0x80065304u+04u);'
                  'r_u8(0x80065304u+0x100000000u);/*r_u8(0x80065304u+4u);*/'
                  'puts("r_u8(0x80065304u+4u)");')
        self.assertEqual(literal_gp_expressions(source, 0x80065304), [])


class CompleteBindingAuditTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root/'src').mkdir()
        (self.root/'status').mkdir()
        self.config = {'paths': {'analysis_database': 'status/analysis.sqlite',
                                 'ida_exports': 'orig/images'}}
        self.source = self.root/'src/batch_1.c'
        self.source.write_text('/* \u0442\u0435\u0441\u0442 */\nvoid sub_80010000(void) {\n'
                               'FUNCTION_MARKER(0x80010000, "GAME");\n'
                               'w_u32(0x80061000u, 0);\n}\n', encoding='utf-8')
        body = source_body(self.root, 'src/batch_1.c', 'sub_80010000')
        with sqlite3.connect(self.root/'status/analysis.sqlite') as db:
            db.execute('CREATE TABLE functions(image TEXT,address INTEGER,sha256 TEXT)')
            db.execute('INSERT INTO functions VALUES(?,?,?)', ('GAME', 0x80010000, 'original'))
        with connect(self.root, self.config, True) as db:
            db.execute('INSERT INTO translations VALUES(?,?,?,?,?,?)',
                       ('GAME', 0x80010000, 'original', 'src/batch_1.c', 'sub_80010000', body['sha256']))
        directory = self.root/'orig/images/GAME/functions'
        directory.mkdir(parents=True)
        (directory/'80010000.lst').write_text('80010000  00 00 80 af sw $zero, ($gp)')
        (self.root/'tools/ida').mkdir(parents=True)
        (self.root/'tools/ida/GAME.json').write_text('{"gp":2147880960}')

    def test_audits_current_bindings_without_derived_tables(self):
        result = audit(self.root, self.config, [], complete_bindings=True)
        self.assertEqual(result['source_scope'], 'complete_bindings')
        self.assertEqual(result['totals']['operands'], 1)
        self.assertEqual(result['totals']['unresolved_operands'], 0)
        with sqlite3.connect(self.root/'status/analysis.sqlite') as db:
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='implementations'").fetchone())

    def test_reviewed_prefix_contributes_gp_operand_before_non_gp_tail(self):
        (self.root/'orig/images/GAME/functions/80010000.lst').write_text(
            '80010000  e8 ff bd 27 addiu $sp,$sp,-24')
        self.replace_bound_body('w_u32(0x80061CC4u,0);')
        entry = {'kind': 'code_prefix', 'native_entry': 0x8000FFFC, 'prefix_code': 'c40c828f'}
        with patch('function_entry_bindings.reviewed_entries', return_value={('GAME', 0x80010000): entry}):
            with patch('gp_audit.complete_binding_rows', return_value=[('GAME', 0x80010000, 'src/batch_1.c',
                        source_body(self.root, 'src/batch_1.c', 'sub_80010000')['start'],
                        source_body(self.root, 'src/batch_1.c', 'sub_80010000')['end'])]):
                result = audit(self.root, self.config, [], complete_bindings=True)
        self.assertEqual(result['totals']['with_gp_memory'], 1)
        self.assertEqual(result['totals']['operands'], 1)
        self.assertEqual(result['totals']['unresolved_operands'], 0)
        self.assertEqual(result['functions'][0]['operands'][0]['expected_address'], 0x80061CC4)

    def test_reviewed_prefix_negative_operand_is_not_hidden_by_tail(self):
        self.replace_bound_body('w_u32(0x80060FECu,0);w_u32(0x80061000u,0);')
        entry = {'kind': 'code_prefix', 'native_entry': 0x8000FFFC, 'prefix_code': 'ecff828f'}
        body = source_body(self.root, 'src/batch_1.c', 'sub_80010000')
        with patch('function_entry_bindings.reviewed_entries', return_value={('GAME', 0x80010000): entry}):
            with patch('gp_audit.complete_binding_rows', return_value=[('GAME', 0x80010000, 'src/batch_1.c', body['start'], body['end'])]):
                result = audit(self.root, self.config, [], complete_bindings=True)
        self.assertEqual(result['totals']['operands'], 2)
        self.assertEqual(result['totals']['unresolved_operands'], 0)

    def replace_bound_body(self, statement, prefix=''):
        self.source.write_text(prefix+'\nvoid sub_80010000(void) {\n'
                               'FUNCTION_MARKER(0x80010000, "GAME");\n'+statement+'\n}\n', encoding='utf-8')
        body = source_body(self.root, 'src/batch_1.c', 'sub_80010000')
        with closing(connect(self.root, self.config, True)) as db:
            db.execute('UPDATE translations SET body_sha256=?', (body['sha256'],))
            db.commit()

    def test_constant_expression_has_explicit_report_and_no_literal_credit(self):
        (self.root/'orig/images/GAME/functions/80010000.lst').write_text(
            '80010000  04 00 80 af sw $zero, 4($gp)')
        self.replace_bound_body('const uint32 gp=0x80061000u;w_u32(gp+4u,0);')
        result = audit(self.root, self.config, [], complete_bindings=True)
        self.assertEqual(result['totals']['unresolved_operands'], 0)
        self.assertEqual(result['totals']['constant_expression_operands'], 1)
        operand = result['functions'][0]['operands'][0]
        self.assertEqual(operand['expected_occurrences'], 0)
        self.assertEqual(operand['constant_expressions'][0]['expression'], 'gp+4u')

    def test_comments_strings_or_wrong_constant_do_not_hide_missing_address(self):
        for statement in ['/* w_u32(0x80061000u,0); */', 'puts("0x80061000u");',
                          'const uint32 gp=0x80062000u;w_u32(gp+0u,0);']:
            with self.subTest(statement=statement):
                self.replace_bound_body(statement)
                result = audit(self.root, self.config, [], complete_bindings=True)
                self.assertEqual(result['totals']['unresolved_operands'], 1)
                self.assertEqual(result['totals']['constant_expression_operands'], 0)

    def test_helper_address_is_separate_and_current_changed_helper_is_rechecked(self):
        self.replace_bound_body('first();', 'static void first(void) {w_u32(0x80061000u,0);}')
        result = audit(self.root, self.config, [], complete_bindings=True)
        self.assertEqual(result['totals']['unresolved_operands'], 0)
        self.assertEqual(result['totals']['static_helper_operands'], 1)
        operand = result['functions'][0]['operands'][0]
        self.assertEqual(operand['expected_occurrences'], 0)
        self.assertEqual(operand['static_helpers'][0]['call_path'], ['first'])
        self.source.write_text(self.source.read_text(encoding='utf-8').replace('0x80061000u','0x80062000u'), encoding='utf-8')
        result = audit(self.root, self.config, [], complete_bindings=True)
        self.assertEqual(result['totals']['unresolved_operands'], 1)
        self.assertEqual(result['totals']['static_helper_operands'], 0)

    def test_original_callee_or_unused_helper_does_not_supply_address(self):
        for prefix, statement in [
            ('static void first(void) {w_u32(0x80061000u,0);}', 'puts("first()");'),
            ('static void first(void) {FUNCTION_MARKER(2,"GAME");w_u32(0x80061000u,0);}', 'first();')]:
            with self.subTest(statement=statement):
                self.replace_bound_body(statement, prefix)
                result = audit(self.root, self.config, [], complete_bindings=True)
                self.assertEqual(result['totals']['unresolved_operands'], 1)

    def test_sole_public_delegation_reports_separate_current_body(self):
        self.replace_bound_body('first();', 'void first(void) {w_u32(0x80061000u,0);}')
        result = audit(self.root, self.config, [], complete_bindings=True)
        self.assertEqual(result['totals']['wrapper_helper_operands'], 1)
        self.assertEqual(result['totals']['static_helper_operands'], 0)
        self.assertEqual(result['totals']['unresolved_operands'], 0)
        self.assertEqual(result['functions'][0]['operands'][0]['wrapper_helpers'][0]['symbol'], 'first')

    def test_suspect_base_in_helper_is_not_hidden_by_a_correct_address(self):
        self.replace_bound_body('first();', 'static void first(void) {w_u32(0x80061000u,0);w_u32(0x80062000u,0);}')
        result = audit(self.root, self.config, [0x80062000], complete_bindings=True)
        self.assertEqual(result['totals']['unresolved_operands'], 0)
        self.assertEqual(result['totals']['wrong_literals'], 1)
        wrong = result['functions'][0]['operands'][0]['wrong'][0]
        self.assertEqual(wrong['direct_occurrences'], 0)
        self.assertEqual(wrong['helpers'][0]['symbol'], 'first')

    def test_uses_selected_supplemental_listing_not_missing_canonical(self):
        canonical = self.root / 'orig/images/GAME/functions/80010000.lst'
        supplemental = self.root / 'status/accepted.lst'
        supplemental.write_bytes(canonical.read_bytes())
        canonical.unlink()
        with sqlite3.connect(self.root / 'status/analysis.sqlite') as db:
            db.execute('ALTER TABLE functions ADD COLUMN listing TEXT')
            db.execute('UPDATE functions SET listing=?', ('status/accepted.lst',))
        result = audit(self.root, self.config, [], complete_bindings=True)
        self.assertEqual(result['totals']['operands'], 1)
        self.assertEqual(result['totals']['unresolved_operands'], 0)

    def test_rejects_changed_source_body(self):
        self.source.write_text(self.source.read_text(encoding='utf-8').replace('0x80061000u', '0x80062000u'), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'Stale complete translation'):
            complete_binding_rows(self.root, self.config)

    def test_crlf_offsets_match_each_source_provider(self):
        from source_index import functions

        text = ('// \u0442\u0435\u0441\u0442\r\n' * 100 +
                'void sub_80010000(void) {\r\n'
                'FUNCTION_MARKER(0x80010000, "GAME");\r\n'
                'w_u32(0x80061000u, 0);\r\n}\r\n')
        self.source.write_bytes(b'\xef\xbb\xbf' + text.encode('utf-8'))
        parsed = functions(text, 'src/batch_1.c')[0]
        with sqlite3.connect(self.root/'status/analysis.sqlite') as db:
            db.execute('CREATE TABLE implementations(image,address,source_path,start_offset,end_offset,mapping_status)')
            db.execute('INSERT INTO implementations VALUES(?,?,?,?,?,?)',
                       ('GAME', 0x80010000, 'src/batch_1.c', parsed['start'], parsed['end'], 'mapped'))
        for complete in (False, True):
            with self.subTest(complete_bindings=complete):
                result = audit(self.root, self.config, [], complete_bindings=complete)
                self.assertEqual(result['totals']['operands'], 1)
                self.assertEqual(result['totals']['unresolved_operands'], 0)

    def test_rejects_changed_original(self):
        with sqlite3.connect(self.root/'status/analysis.sqlite') as db:
            db.execute("UPDATE functions SET sha256='changed'")
        with self.assertRaisesRegex(ValueError, 'Stale complete translation'):
            complete_binding_rows(self.root, self.config)

    def test_scoped_audit_ignores_unselected_retired_binding(self):
        with connect(self.root, self.config, True) as db:
            db.execute('INSERT INTO translations VALUES(?,?,?,?,?,?)',
                       ('OLD', 0x80020000, 'retired', 'missing.c', 'old', 'stale'))
        result = audit(self.root, self.config, [], complete_bindings=True,
                       images=['GAME'], addresses=[0x80010000])
        self.assertEqual(result['totals']['mapped'], 1)
        self.assertEqual(result['totals']['unresolved_operands'], 0)
        with self.assertRaisesRegex(ValueError, 'Stale complete translation'):
            complete_binding_rows(self.root, self.config, images=['OLD'])

    def test_scope_rejects_missing_image_or_address(self):
        for images, addresses in [(['UNKNOWN'], None), (['GAME'], [0x80010004])]:
            with self.subTest(images=images, addresses=addresses):
                with self.assertRaisesRegex(ValueError, 'unavailable bindings'):
                    complete_binding_rows(self.root, self.config, images, addresses)

    def test_scope_intersection_does_not_mix_overlay_addresses(self):
        rows = [('A', 1), ('B', 1), ('A', 2)]
        self.assertEqual(selected_rows(rows, ['A'], [1]), [('A', 1)])


if __name__ == '__main__':
    unittest.main()
