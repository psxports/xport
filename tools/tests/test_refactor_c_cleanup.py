"""Exercise cleanup proofs and the unsafe near-matches they must reject"""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from refactor_c_cleanup import CleanupAnalyzer, consensus, RULES, compact_tree, cached_frontend, main, terminal_guard_macro_facts, cleanup_composite_scope
from refactor_c_integer import apply_edits
from source_index import mask_c


PRELUDE = '''typedef unsigned int uint32;typedef unsigned short uint16;
void consume(uint32);void escape(uint32 *);uint32 call(void);
'''


class CleanupTests(unittest.TestCase):
    def test_integer_round_trip(self):
        rules = ['integer_round_trip']
        options = {'twos_complement': True}
        text = 'struct P{short x;};int f(const struct P*p){return (short)(uint16)p->x;}'
        self.assertEqual(self.rewrite(text, rules, extra=options)[0], text.replace('(short)(uint16)', ''))
        self.assertEqual(self.rewrite(text, rules)[0], text)
        for source in (text.replace('short x;', 'short x:4;'),
                       text.replace('short x;', 'volatile short x;'), text.replace('(uint16)', '(unsigned char)'),
                       text.replace('(uint16)', '/*keep*/(uint16)'), text.replace('(short)', '(int)')):
            self.assertEqual(self.rewrite(source, rules, extra=options)[0], source)

    def test_integer_chains(self):
        def clean(expr):
            code = 'int f(uint32 x){return ' + expr + ';}'
            return self.rewrite(code, ['integer_round_trip'], extra={'twos_complement': True})[0]

        for expr, result in (
                ('(short)(uint16)((uint16)x)', '(short)x'),
                ('(short)(uint16)((uint16)(x + 1))', '(short)(x + 1)'),
                ('(short)(uint16)call()', '(short)call()'),
                ('(uint32)(int)((uint32)(int)x)', 'x'),
                ('(short)(uint32)(int)(uint16)x', '(short)x'),
                ('(int)(short)(uint16)x', '(int)(short)x'),
                ('(int)(uint16)(short)x', '(int)(uint16)x'),
                ('(short)(uint16)((uint16)x + (uint16)call())', '(short)((uint16)x + (uint16)call())')):
            self.assertEqual(clean(expr), 'int f(uint32 x){return ' + result + ';}')
        for expr in ('(uint32)(short)x', '(int)(uint16)x', '(int)(uint16)(signed char)x',
                     '(short)(uint16)/*keep*/x', 'sizeof((short)(uint16)x)'):
            self.assertIn(expr, clean(expr))

    def test_integer_chain_assignment(self):
        rules = ['integer_round_trip']
        options = {'twos_complement': True}
        text = ('struct P{short y;};void f(struct P *p,uint32 vertical){'
                'p->y=(short)(uint16)((uint16)vertical);}')
        self.assertEqual(self.rewrite(text, rules, extra=options)[0],
                         text.replace('(short)(uint16)((uint16)vertical)', '(short)vertical'))
        for code in (text.replace('uint32 vertical', 'volatile uint32 vertical'),
                     '#define LOW(x) ((uint16)(x))\n' + text.replace('((uint16)vertical)', 'LOW(vertical)')):
            self.assertEqual(self.rewrite(code, rules, extra=options)[0], code)

    def test_integer_chain_bit_mapping(self):
        from itertools import product
        from refactor_c_integer import Integer
        from refactor_c_patterns import shortest_integer_chain

        def convert(value, typ):
            modulus = 1 << typ.bits
            value %= modulus
            return value - modulus if typ.signed and value >= modulus // 2 else value

        types = [Integer(width, sign) for width in (8, 16, 32, 64) for sign in (False, True)]
        for source, a, b, c in product(types, repeat=4):
            chain = (a, b, c)
            keep = shortest_integer_chain(source, chain)
            self.assertEqual(chain[keep[-1]] if keep else source, c)
            for bit in range(source.bits):
                value = convert(1 << bit, source)
                expected = convert(convert(convert(value, a), b), c)
                for i in keep:
                    value = convert(value, chain[i])
                self.assertEqual(value, expected, (source, chain, bit))

    def test_integer_chains_host_width(self):
        for spelling in ('unsigned int', 'unsigned long', 'unsigned long long'):
            prefix = 'typedef ' + spelling + ' size_t;size_t length(void);'
            for expr, expected in (('(int)(uint32)length()', '(int)length()'),
                                   ('(uint32)(int)length()', '(uint32)length()'),
                                   ('(int)(uint16)length()', '(int)(uint16)length()')):
                text = prefix + 'int f(void){return ' + expr + ';}'
                actual = self.rewrite(text, ['integer_round_trip'], extra={'twos_complement': True})[0]
                self.assertEqual(actual, text.replace(expr, expected))

    def test_local_abbreviation(self):
        rules = ['local_abbreviation']
        text = 'int f(int x){int sine=x,cosine=x+1;return sine+cosine;}'
        self.assertEqual(self.rewrite(text, rules)[0], 'int f(int x){int s=x,c=x+1;return s+c;}')
        for other in ('int s=0;', 'int sine=0;', 'int c=0;'):
            case = 'int f(void){' + other + '{int sine=1,cosine=2;return sine+cosine;}}'
            output = self.rewrite(case, rules)[0]
            self.assertIn('cosine' if other == 'int c=0;' else 'sine', output)
        for case in ('#define s 1\nint f(void){int sine=2;return sine;}',
                     '#define READ sine\nint f(void){int sine=2;return READ;}',
                     'int f(int sine){return sine;}', 'int f(void){static int cosine;return cosine;}'):
            self.assertEqual(self.rewrite(case, rules)[0], case)

    def test_identical_assignment_arms_preserve_one_store_and_call(self):
        cases = [
            'void f(int c,uint32*p,uint32 v){c?(*p=v):(*p=v);}',
            'void f(int c,uint32*p){c?(*p=call()):(*p=call());}',
            'struct S{int kind;uint32 flags;};void f(struct S*p,uint32 v){p->kind==2?(p->flags=v):(p->flags=v);}',
            'void f(int c,int d,uint32*p,uint32 v){(c==2||!d)?(*p|=v):(*p|=v);}',
            'void f(int c,uint16*p,uint32 v){c?(*p=((uint16)v)):(*p=(uint16)v);}',
            'void f(int c,int d,uint32*p,uint32 v){if(d)c?(*p=v):(*p=v);else consume(v);}',
            'void f(int c,uint32*p,uint32 v){label:c?(*p=v):(*p=v);}',
            'void f(int c,uint32*p,uint32 v){for(c?(*p=v):(*p=v);0;){} }',
            'void f(int c,uint32*p,uint32 v){for(;c--;c?(*p=v):(*p=v)){} }',
        ]
        for text in cases:
            out, result = self.rewrite(text, ['identical_assignment_arms'])
            self.assertTrue(result['groups'], text)
            self.assertNotIn('?', out)
            if 'call()' in text:
                self.assertEqual(out.count('call()'), 1)
            self.assertFalse(self.analyze(out, ['identical_assignment_arms'])[1]['groups'])

    def test_identical_assignment_arms_keep_effectful_or_qualified_conditions(self):
        for condition, params in [('call()', 'int c'), ('c++', 'int c'),
                                  ('c', 'volatile int c'), ('c', '_Atomic int c'),
                                  ('c', 'double c'), ('c+1', 'int c')]:
            text = 'void f('+params+',uint32*p,uint32 v){'+condition+'?(*p=v):(*p=v);}'
            self.assertFalse(self.analyze(text, ['identical_assignment_arms'])[1]['groups'], text)

    def test_identical_assignment_arms_keep_observers_and_distinct_arms(self):
        cases = [
            'uint32 f(int c,uint32*p,uint32 v){return c?(*p=v):(*p=v);}',
            'void f(int c,uint32*p,uint32 v){consume(c?(*p=v):(*p=v));}',
            'void f(int c,uint32*p,uint32 v){if(c?(*p=v):(*p=v))consume(v);}',
            'void f(int c,uint32*p,uint32 v){while(c?(*p=v):(*p=v))consume(v);}',
            'void f(int c,uint32*p,uint32 v){(void)sizeof(c?(*p=v):(*p=v));}',
            'void f(int c,uint32*p,uint32 v){c?(*p=v):(*p=v+1);}',
            'void f(int c,uint32*p,uint32 v){c?(*p=v+v*2):(*p=(v+v)*2);}',
            'void f(int c,uint32*p,uint32*q,uint32 v){c?(*p=v):(*q=v);}',
            'void f(int c,volatile uint32*p,uint32 v){c?(*p=v):(*p=v);}',
            'void f(int c,int*p){c?(p=&(int){1}):(p=&(int){1});}',
            'uint32 f(int c,uint32*p,uint32 v){return ({c?(*p=v):(*p=v);});}',
            '#define STORE (*p=v)\nvoid f(int c,uint32*p,uint32 v){c?STORE:STORE;}',
            'void f(int c,uint32*p,uint32 v){c?(*p=v/*keep*/):(*p=v);}',
            'void f(int c,uint32*p){c?(*p=__COUNTER__):(*p=__COUNTER__);}',
        ]
        for text in cases:
            self.assertFalse(self.analyze(text, ['identical_assignment_arms'])[1]['groups'], text)
        text = 'void f(int c,uint32*p,uint32 v){c?(*p=v):(*p=v);}'
        self.assertFalse(self.analyze(text, ['identical_assignment_arms'], cpp=True)[1]['groups'])

    def half_options(self):
        return {'twos_complement': True, 'type_spellings': {'signed32': 'sint32'}}

    def test_signed_half_complete_type_and_rounding(self):
        for addition in ('capture+(sint32)((uint32)capture>>31)', '(sint32)((uint32)capture>>31)+capture'):
            text = 'typedef int sint32;sint32 f(sint32 x){sint32 capture;return(capture=x,(('+addition+')>>1));}'
            out,result = self.rewrite(text, ['signed_half'], extra=self.half_options())
            self.assertTrue(result['groups'],text)
            self.assertNotIn('capture',out)
            self.assertIn('/ 2',out)
            self.assertFalse(self.analyze(out, ['signed_half'], extra=self.half_options())[1]['groups'])
        for x in list(range(-32768,32768))+[-2147483648,-2147483647,2147483646,2147483647]:
            corrected = x+int(x<0)
            self.assertTrue(-2147483648<=corrected<=2147483647)
            self.assertEqual(corrected>>1, -((-x)//2) if x<0 else x//2)

    def test_signed_half_preserves_assignment_conversion_and_effects(self):
        prefix = 'typedef int sint32;'
        for source in ['next()', '(*p)++', 'wide']:
            text = prefix+'unsigned long long next(void);sint32 f(volatile uint32*p,unsigned long long wide){sint32 capture,keep=7;return(capture='+source+',((capture+(sint32)((uint32)capture>>31))>>1))+keep;}'
            out,result = self.rewrite(text, ['signed_half'], extra=self.half_options())
            self.assertTrue(result['groups'],text)
            self.assertNotIn('capture',out)
            self.assertIn('keep=7',out)
            self.assertIn('(sint32)('+source+')',out)
            self.assertEqual(out.count(source),text.count(source))
            self.analyze(out, ['signed_half'], extra=self.half_options())

    def test_signed_half_unsafe_near_matches(self):
        prefix = 'typedef int sint32;'
        base = 'sint32 f(sint32 x){sint32 capture;return(capture=x,((capture+(sint32)((uint32)capture>>31))>>1));}'
        cases = [base.replace('sint32 capture;', 'uint32 capture;'),base.replace('sint32 capture;', 'long long capture;'),
                 base.replace('sint32 capture;', 'sint32 capture=0;'),base.replace('sint32 capture;', 'volatile sint32 capture;'),
                 base.replace('sint32 capture;', 'static sint32 capture;'),base.replace('>>31','>>30'),base.replace('>>1','>>2'),
                 base.replace('(sint32)((uint32)capture>>31)', '((uint32)capture>>31)'),
                 base.replace('(uint32)capture>>31','capture>>31'),base.replace('capture=x','capture=x+capture'),
                 base.replace('return(', 'consume(capture);return('),base.replace('return(', 'escape((uint32*)&capture);return('),
                 base.replace('sint32 x','double x')]
        for text in cases:
            self.assertFalse(self.analyze(prefix+text, ['signed_half'], extra=self.half_options())[1]['groups'],text)
        self.assertFalse(self.analyze(prefix+base, ['signed_half'], cpp=True, extra=self.half_options())[1]['groups'])
        self.assertFalse(self.analyze(prefix+base, ['signed_half'])[1]['groups'])
        wrong_rank = base.replace('sint32 capture;', 'long capture;')
        self.assertFalse(self.analyze(prefix+wrong_rank, ['signed_half'], extra=self.half_options())[1]['groups'])

    def test_signed_half_alias_macros_and_scope(self):
        base = 'int f(int x){int capture;return(capture=x,((capture+(int)((uint32)capture>>31))>>1));}'
        for prefix in ['typedef unsigned int sint32;', 'typedef int sint32;\n#define sint32 int\n#undef sint32\n',
                       'void other(void){typedef int sint32;}']:
            self.assertFalse(self.analyze(prefix+base, ['signed_half'], extra=self.half_options())[1]['groups'])
        text = 'typedef int sint32;\n#define SHIFT 31\n'+base.replace('>>31','>>SHIFT')
        self.assertFalse(self.analyze(text, ['signed_half'], extra=self.half_options())[1]['groups'])
        self.assertFalse(self.analyze(base+'typedef int sint32;', ['signed_half'], extra=self.half_options())[1]['groups'])

    def test_narrow_sign_extension_retains_integer_rank(self):
        text = 'typedef short sint16;typedef int sint32;unsigned long f(uint16 x){unsigned long capture;return(capture=x,(capture<32768?capture:capture|0xffff0000u));}'
        self.assertFalse(self.analyze(text, ['narrow_sign_extension'], extra=self.narrow_options())[1]['groups'])

    def narrow_options(self):
        return {'twos_complement': True, 'type_spellings': {
            'signed8': 'sint8', 'signed16': 'sint16', 'signed32': 'sint32', 'unsigned32': 'uint32'}}

    def test_narrow_sign_extension_widths_and_signs(self):
        prefix = 'typedef signed char sint8;typedef short sint16;typedef int sint32;'
        for bits in (8, 16):
            for extension in ('|'+hex(0xffffffff ^ ((1 << bits)-1))+'u', '-'+str(1 << bits)):
                text = prefix + 'uint32 f(unsigned '+('char' if bits == 8 else 'short')+' x){uint32 capture;return(capture=x,(capture<'+str(1 << (bits-1))+'?capture:capture'+extension+'));}'
                out,result = self.rewrite(text, ['narrow_sign_extension'], extra=self.narrow_options())
                self.assertTrue(result['groups'], text)
                self.assertNotIn('capture', out)
                self.assertIn('(sint'+str(bits)+')', out)
                self.assertFalse(self.analyze(out, ['narrow_sign_extension'], extra=self.narrow_options())[1]['groups'])
        text = prefix+'sint32 f(uint16 x){uint32 capture;return(capture=x,(capture<32768?(sint32)capture:(sint32)capture-65536));}'
        out,result = self.rewrite(text, ['narrow_sign_extension'], extra=self.narrow_options())
        self.assertTrue(result['groups'])
        self.assertIn('((sint32)(sint16)', out)

    def test_narrow_sign_extension_effects_and_shared_declaration(self):
        text = ('typedef short sint16;typedef int sint32;uint16 next(void);'
                'uint32 f(void){uint32 capture,keep=7;return '
                '(capture=next(),(capture<32768?capture:capture|0xffff0000u))+keep;}')
        out,result = self.rewrite(text, ['narrow_sign_extension'], extra=self.narrow_options())
        self.assertTrue(result['groups'])
        self.assertNotIn('capture', out)
        self.assertEqual(out.count('next()'), 1)
        self.assertIn('keep=7', out)
        text = text.replace('uint16 next(void);','volatile uint16 x;').replace('next()', 'x++')
        out,result = self.rewrite(text, ['narrow_sign_extension'], extra=self.narrow_options())
        self.assertTrue(result['groups'])
        self.assertEqual(out.count('x++'), 1)

    def test_narrow_sign_extension_unsafe_near_matches(self):
        prefix = 'typedef short sint16;typedef int sint32;'
        base = 'uint32 f(uint16 x){uint32 capture;return(capture=x,(capture<32768?capture:capture|0xffff0000u));}'
        cases = [base.replace('uint16 x','uint32 x'),base.replace('32768','32767'),
                 base.replace('0xffff0000u','0xfffe0000u'),base.replace('capture|','(capture+1)|'),
                 base.replace('return(', 'consume(capture);return('),base.replace('return(', 'escape(&capture);return('),
                 base.replace('uint32 capture;', 'volatile uint32 capture;'),base.replace('uint32 capture;', 'static uint32 capture;'),
                 base.replace('uint32 capture;', 'uint32 capture=0;'),base.replace('return(', 'return sizeof(capture)+('),
                 base.replace('uint16 x','short x'),base.replace('capture=x','capture=(x?x:capture)')]
        for text in cases:
            self.assertFalse(self.analyze(prefix+text, ['narrow_sign_extension'], extra=self.narrow_options())[1]['groups'], text)
        self.assertFalse(self.analyze(prefix+base, ['narrow_sign_extension'], cpp=True, extra=self.narrow_options())[1]['groups'])
        self.assertFalse(self.analyze(prefix+base, ['narrow_sign_extension'])[1]['groups'])

    def test_narrow_sign_extension_macros_and_typedefs(self):
        base = 'uint32 f(uint16 x){uint32 capture;return(capture=x,(capture<32768?capture:capture|0xffff0000u));}'
        for prefix in ['typedef unsigned short sint16;typedef int sint32;',
                       'typedef short sint16;typedef int sint32;\n#define sint16 short\n',
                       'typedef short sint16;typedef int sint32;\n#define sint16 short\n#undef sint16\n']:
            self.assertFalse(self.analyze(prefix+base, ['narrow_sign_extension'], extra=self.narrow_options())[1]['groups'])

    def test_narrow_sign_extension_type_scope_and_complete_domains(self):
        base = 'uint32 f(uint16 x){uint32 capture;return(capture=x,(capture<32768?capture:capture|0xffff0000u));}'
        for text in ['typedef int sint32;'+base+'typedef short sint16;',
                     'typedef int sint32;void g(void){typedef short sint16;}'+base]:
            self.assertFalse(self.analyze(text, ['narrow_sign_extension'], extra=self.narrow_options())[1]['groups'])
        for bits in (8,16):
            for value in range(1 << bits):
                signed = value if value < (1 << (bits-1)) else value-(1 << bits)
                self.assertEqual((value if value < (1 << (bits-1)) else value | (0xffffffff ^ ((1 << bits)-1))) & 0xffffffff, signed & 0xffffffff)
                self.assertEqual((value if value < (1 << (bits-1)) else value-(1 << bits)) & 0xffffffff, signed & 0xffffffff)

    def test_narrow_sign_extension_sign_bit_guards(self):
        prefix = 'typedef signed char sint8;typedef short sint16;typedef int sint32;'
        for bits in (8,16):
            for reverse in (False,True):
                guard = str(1 << (bits-1))+'&capture' if reverse else 'capture&'+str(1 << (bits-1))
                body = '(capture=x,('+guard+'?capture|'+hex(0xffffffff ^ ((1<<bits)-1))+'u:capture))'
                text = prefix+'uint32 f(unsigned '+('char' if bits==8 else 'short')+' x){uint32 capture;return '+body+';}'
                out,result = self.rewrite(text, ['narrow_sign_extension'], extra=self.narrow_options())
                self.assertTrue(result['groups'],text)
                self.assertNotIn('capture',out)
                self.assertFalse(self.analyze(out, ['narrow_sign_extension'], extra=self.narrow_options())[1]['groups'])
                for invalid in [text.replace(guard,guard.replace(str(1 << (bits-1)),str(1 << (bits-2)))),
                                text.replace('?capture|','?capture+'),text.replace('&','|',1)]:
                    self.assertFalse(self.analyze(invalid, ['narrow_sign_extension'], extra=self.narrow_options())[1]['groups'],invalid)

    def test_isolated_capture_keeps_word_conversion_and_effect_count(self):
        options = {'twos_complement': True, 'type_spellings': {'unsigned32': 'uint32'}}
        text = 'int f(unsigned long long x){uint32 capture;return(capture=x*call(),((int)capture)>>8);}'
        out,result = self.rewrite(text, ['isolated_word_capture'], extra=options)
        self.assertTrue(result['groups'])
        self.assertNotIn('capture', out)
        self.assertEqual(out.count('call()'), 1)
        self.assertIn('((uint32)(x*call()))', out)
        self.assertFalse(self.analyze(out, ['isolated_word_capture'], extra=options)[1]['groups'])

    def test_isolated_capture_preserves_signed_observer_and_volatile_source(self):
        options = {'twos_complement': True, 'type_spellings': {'unsigned32': 'uint32'}}
        text = 'int f(volatile uint32*p){uint32 capture;return(capture=(*p)++,((int)capture)>>16)<0;}'
        out,result = self.rewrite(text, ['isolated_word_capture'], extra=options)
        self.assertTrue(result['groups'])
        self.assertNotIn('capture', out)
        self.assertEqual(out.count('++'), 1)
        self.assertIn('(int)((uint32)((*p)++))', out)
        self.analyze(out, ['isolated_word_capture'], extra=options)

    def test_isolated_capture_rejects_lifetimes_effectful_observers_and_macros(self):
        options = {'twos_complement': True, 'type_spellings': {'unsigned32': 'uint32'}}
        expression = '(capture=x,((int)capture)>>8)'
        cases = [
            'void f(uint32 x){uint32 capture;consume('+expression+');consume(capture);}',
            'void f(uint32 x){uint32 capture;escape(&capture);consume('+expression+');}',
            'void f(uint32 x){volatile uint32 capture;consume('+expression+');}',
            'void f(uint32 x){uint32 capture=call();consume('+expression+');}',
            'void f(uint32 x){static uint32 capture;consume('+expression+');}',
            'void f(uint32 x){int capture;consume('+expression+');}',
            'void f(uint32 x){uint32 capture;consume((capture=x,call()+capture));}',
            'void f(uint32 x){uint32 capture;consume((capture=call(),0&&capture));}',
            'void f(uint32 x){uint32 capture;consume((capture=call(),sizeof capture));}',
            'void f(uint32 x){uint32 capture;consume((capture=x,((int)capture)<<8));}',
            'void f(uint32 x){uint32 capture;consume((capture=x,((int)capture)>>32));}',
            'void f(uint32 x,uint32 k){uint32 capture;consume((capture=x,((int)capture)>>k));}',
            'void f(uint32 x){uint32 capture;consume((capture=x,((double)capture)));}',
            'void f(uint32 x){uint32 capture;consume((capture=x,/*keep*/((int)capture)>>8));}',
            '#define SHIFT 8\nvoid f(uint32 x){uint32 capture;consume((capture=x,((int)capture)>>SHIFT));}',
            'void f(uint32 x){for(uint32 capture;'+expression+';)break;}',
        ]
        for text in cases:
            self.assertFalse(self.analyze(text, ['isolated_word_capture'], extra=options)[1]['groups'], text)
        self.assertFalse(self.analyze(cases[0], ['isolated_word_capture'])[1]['groups'])

    def test_isolated_capture_rejects_cpp_and_accepts_literal_shift_limits(self):
        options = {'twos_complement': True, 'type_spellings': {'unsigned32': 'uint32'}}
        for shift in (0, 1, 16, 31):
            text = 'int f(uint32 x){uint32 capture;return(capture=x,-((int)capture>>(uint32)'+str(shift)+'));}'
            out,result = self.rewrite(text, ['isolated_word_capture'], extra=options)
            self.assertTrue(result['groups'])
            self.assertNotIn('capture', out)
            self.analyze(out, ['isolated_word_capture'], extra=options)
        text = 'int f(uint32 x){uint32 capture;return(capture=x,(int)capture>>8);}'
        self.assertFalse(self.analyze(text, ['isolated_word_capture'], cpp=True, extra=options)[1]['groups'])

    def test_isolated_capture_shared_declaration_and_nested_fixed_point(self):
        options = {'twos_complement': True, 'type_spellings': {'unsigned32': 'uint32'}}
        text = 'int f(uint32 x){uint32 outer,inner,keep=7;return(outer=(inner=x,((int)inner)>>1),((int)outer)>>3)+keep;}'
        first,_ = self.rewrite(text, ['isolated_word_capture'], extra=options)
        self.assertNotIn('inner', first)
        self.assertIn('outer', first)
        out,_ = self.rewrite(first, ['isolated_word_capture'], extra=options)
        self.assertNotIn('outer', out)
        self.assertIn('keep=7', out)
        self.assertFalse(self.analyze(out, ['isolated_word_capture'], extra=options)[1]['groups'])

    def test_word_shift_replaces_isolated_capture_and_preserves_effect_count(self):
        options = {'twos_complement': True, 'type_spellings': {'signed32': 'int', 'unsigned32': 'uint32'}}
        for count in (0, 1, 6, 16, 31):
            text = ('uint32 next(void);void f(void){uint32 capture;uint32 out='
                    '(capture=next(),(!((uint32)' + str(count) + ')?capture:'
                    '(capture>>' + str(count) + '|((capture&0x80000000u)?'
                    '(0xffffffffu<<' + str(32-count) + '):0))));consume(out);}')
            out,result = self.rewrite(text, ['word_arithmetic_shift'], extra=options)
            self.assertTrue(result['groups'], count)
            self.assertNotIn('capture', out)
            self.assertEqual(out.count('next()'), 1)
            self.assertIn('(uint32)(next())' if not count else '(uint32)((int)(next()) >> '+str(count)+')', out)
            self.assertFalse(self.analyze(out, ['word_arithmetic_shift'], extra=options)[1]['groups'])

    def test_word_shift_simplifies_direct_word_and_retains_its_other_uses(self):
        options = {'twos_complement': True, 'type_spellings': {'signed32': 'int', 'unsigned32': 'uint32'}}
        for count in (0, 1, 4, 16, 31):
            expression = '(!'+str(count)+'?word:(word>>'+str(count)+'|((word&0x80000000u)?(0xffffffffu<<'+str(32-count)+'):0)))'
            text = 'void f(uint32 input){uint32 word=call();consume('+expression+'/2u);consume(word);consume(input);}'
            out,result = self.rewrite(text, ['word_arithmetic_shift'], extra=options)
            self.assertTrue(result['groups'], count)
            self.assertIn('uint32 word=call();',out)
            self.assertIn('consume(word);',out)
            self.assertEqual(out.count('call()'),1)
            self.assertIn('(uint32)(word)' if not count else '(uint32)((int)(word) >> '+str(count)+')',out)
            self.assertFalse(self.analyze(out,['word_arithmetic_shift'],extra=options)[1]['groups'])

    def test_word_shift_direct_rejects_changed_words_qualifiers_and_observers(self):
        options = {'twos_complement': True, 'type_spellings': {'signed32': 'int', 'unsigned32': 'uint32'}}
        expression = '(!6?word:(word>>6|((word&0x80000000u)?(0xffffffffu<<26):0)))'
        for typ,body in (
            ('volatile uint32',expression), ('_Atomic(uint32)',expression),
            ('int',expression), ('unsigned long long',expression),
            ('uint32',expression.replace('0xffffffffu','0x7fffffffu')),
            ('uint32',expression.replace('<<26','<<25')),
            ('uint32',expression.replace('0x80000000u','0x40000000u')),
            ('uint32',expression.replace('word>>6','input>>6')),
            ('uint32',expression.replace('word>>6','word++>>6')),
            ('uint32',expression.replace('>>6','>>input')),
        ):
            text='void f('+typ+' word,uint32 input){consume('+body+');}'
            self.assertFalse(self.analyze(text,['word_arithmetic_shift'],extra=options)[1]['groups'],(typ,body))
        text='void f(uint32 word){consume('+expression+');}int g(void){return __builtin_COLUMN();}'
        self.assertFalse(self.analyze(text,['word_arithmetic_shift'],extra=options)[1]['groups'])
        self.assertFalse(self.analyze('void f(uint32 word){consume('+expression+');}',['word_arithmetic_shift'])[1]['groups'])

    def test_word_shift_preserves_observer_width_and_volatile_input(self):
        options = {'twos_complement': True, 'type_spellings': {'signed32': 'int', 'unsigned32': 'uint32'}}
        text = ('void f(volatile uint32*p,uint32 limit){uint32 capture,keep=7;'
                'if((capture=(*p)++,(!6?capture:(capture>>6|((capture&0x80000000u)?'
                '(0xffffffffu<<26):0))))<limit)consume(keep);}')
        out,_ = self.rewrite(text, ['word_arithmetic_shift'], extra=options)
        self.assertNotIn('capture', out)
        self.assertEqual(out.count('++'), 1)
        self.assertIn('uint32 keep=7;', out)
        self.assertIn('(uint32)((int)((*p)++) >> 6)', out)

    def test_word_shift_rejects_live_escape_macro_and_wrong_fill(self):
        options = {'twos_complement': True, 'type_spellings': {'signed32': 'int', 'unsigned32': 'uint32'}}
        expression = '(capture=x,(!6?capture:(capture>>6|((capture&0x80000000u)?(0xffffffffu<<26):0))))'
        cases = [
            'void f(uint32 x){uint32 capture;consume('+expression+');consume(capture);}',
            'void f(uint32 x){uint32 capture;escape(&capture);consume('+expression+');}',
            'void f(uint32 x){volatile uint32 capture;consume('+expression+');}',
            'void f(uint32 x){uint32 capture=call();consume('+expression+');}',
            'void f(uint32 x){static uint32 capture;consume('+expression+');}',
            'void f(uint32 x){uint32 capture;consume('+expression.replace('0xffffffffu','0x7fffffffu')+');}',
            'void f(uint32 x){uint32 capture;consume('+expression.replace('<<26','<<25')+');}',
            '#define SHIFT 6\nvoid f(uint32 x){uint32 capture;consume('+expression.replace('>>6','>>SHIFT')+');}',
            'void f(uint32 x){for(uint32 capture;'+expression+';)break;}',
        ]
        for text in cases:
            self.assertFalse(self.analyze(text, ['word_arithmetic_shift'], extra=options)[1]['groups'], text)
        self.assertFalse(self.analyze(cases[0], ['word_arithmetic_shift'], extra={})[1]['groups'])

    def test_word_shift_keeps_unsigned_observer_and_rejects_signed_capture(self):
        options = {'twos_complement': True, 'type_spellings': {'signed32': 'int', 'unsigned32': 'uint32'}}
        expression = '(capture=x,(!6?capture:(capture>>6|((capture&0x80000000u)?(0xffffffffu<<26):0))))'
        text = 'void f(unsigned long long x){uint32 capture;consume('+expression+'/2);}'
        out,_ = self.rewrite(text, ['word_arithmetic_shift'], extra=options)
        self.assertIn('(uint32)((int)((uint32)(x)) >> 6)', out)
        self.assertNotIn('capture', out)
        signed = 'void f(int x){int capture;consume('+expression+');}'
        self.assertFalse(self.analyze(signed, ['word_arithmetic_shift'], extra=options)[1]['groups'])

    def test_word_shift_preserves_float_to_unsigned_assignment_boundary(self):
        options = {'twos_complement': True, 'type_spellings': {'signed32': 'int', 'unsigned32': 'uint32'}}
        expression = '(capture=x,(!6?capture:(capture>>6|((capture&0x80000000u)?(0xffffffffu<<26):0))))'
        text = 'void f(double x){uint32 capture;consume('+expression+');}'
        out,result = self.rewrite(text, ['word_arithmetic_shift'], extra=options)
        self.assertTrue(result['groups'])
        self.assertIn('(uint32)((int)((uint32)(x)) >> 6)', out)
        self.assertNotIn('capture', out)
        self.analyze(out, ['word_arithmetic_shift'], extra=options)

    def test_context_casts_keep_volatile_vector_reads_and_destination_conversion(self):
        text = 'struct R{volatile uint32 velocity_x,velocity_z;};void f(struct R*r,int x,int z){int sx=((int)(uint32)((uint32)x-r->velocity_x));int sz=((int)(uint32)((uint32)z-r->velocity_z));consume(sx);consume(sz);}'
        out,result = self.rewrite(text, ['contextual_integer_casts'])
        self.assertTrue(result['groups'])
        self.assertNotIn('(int)',out)
        self.assertNotIn('(uint32)',out)
        self.assertEqual(out.count('r->velocity_x'),1)
        self.assertEqual(out.count('r->velocity_z'),1)
        self.analyze(out,['contextual_integer_casts'])

    def test_context_casts_preserve_unsigned_division_shift_and_narrowing(self):
        for expression in ('(uint32)x/y','(uint32)x>>1','(uint32)x<<1'):
            out,_=self.rewrite('void f(int x,int y){int n=(int)('+expression+');consume(n);}', ['contextual_integer_casts'])
            self.assertIn('(uint32)x',out)
        out,_=self.rewrite('void f(long long x){int n=(int)x;consume(n);}', ['contextual_integer_casts'])
        self.assertIn('(int)x',out)
        out,_=self.rewrite('struct R{unsigned bit:3;};void f(int x,struct R*r){int n=(int)((uint32)x/r->bit);consume(n);}', ['contextual_integer_casts'])
        self.assertIn('(uint32)x',out)
        out,_=self.rewrite('struct R{unsigned bit:3;};void f(int x,struct R*r){int n=(int)((uint32)r->bit/x);consume(n);}', ['contextual_integer_casts'])
        self.assertIn('(uint32)r->bit',out)

    def test_context_casts_retain_effect_count_and_spelling_barriers(self):
        text='void f(volatile uint32*p){uint32 x=(uint32)(*p)++;consume(x);}'
        out,_=self.rewrite(text,['contextual_integer_casts'])
        self.assertEqual(out.count('++'),1)
        self.assertNotIn('(uint32)',out)
        text='void f(uint32 x){uint32 n=(uint32 /* keep */)x;consume(n);}'
        self.assertFalse(self.analyze(text,['contextual_integer_casts'])[1]['groups'])
        self.assertFalse(self.analyze('void f(uint32 x){uint32 n=(uint32)x;consume(n);}', ['contextual_integer_casts'],cpp=True)[1]['groups'])

    def test_context_casts_preserve_truth_in_control_and_logical_observers(self):
        cases = [
            'void f(int x){if((uint32)x)consume(1);}',
            'void f(int x){while((uint32)x)break;}',
            'void f(int x){do{x=0;}while((uint32)x);}',
            'void f(int x){for(;(uint32)x;)break;}',
            'int f(int x){return !(uint32)x;}',
            'int f(int x){return (uint32)x&&call();}',
            'int f(int x){return call()||(uint32)x;}',
            'int f(int x){return (uint32)x?1:2;}',
        ]
        for text in cases:
            out,result = self.rewrite(text, ['contextual_integer_casts'])
            self.assertTrue(result['groups'], text)
            self.assertNotIn('(uint32)', out)
            self.assertEqual(out.count('call()'), text.count('call()'))
            self.assertFalse(self.analyze(out, ['contextual_integer_casts'])[1]['groups'])

    def test_context_casts_truth_preserves_volatile_effect_and_signed_representation(self):
        text = 'int f(volatile int*p){return !((uint32)(*p)++)||call();}'
        out,result = self.rewrite(text, ['contextual_integer_casts'])
        self.assertTrue(result['groups'])
        self.assertNotIn('(uint32)', out)
        self.assertEqual(out.count('(*p)++'), 1)
        self.assertEqual(out.count('call()'), 1)
        text = 'int f(uint32 x){return !(int)x;}'
        self.assertEqual(self.rewrite(text, ['contextual_integer_casts'])[0], text)
        out,result = self.rewrite(text, ['contextual_integer_casts'], extra={'twos_complement':True})
        self.assertTrue(result['groups'])
        self.assertNotIn('(int)', out)

    def test_context_casts_truth_rejects_nontruth_and_width_barriers(self):
        cases = [
            'int f(int x){return !((uint32)x>>1);}',
            'int f(int x){return !((uint32)x/2);}',
            'int f(int x){return !((uint32)x<2);}',
            'int f(long long x){return !(uint32)x;}',
            'int f(int x){return !(uint16)x;}',
            'int f(double x){return !(uint32)x;}',
            'int f(int x){if(call())return (uint32)x;return 0;}',
            'void f(int x){for((uint32)x;call();(uint32)x)break;}',
            'int f(int x){return call()?(uint32)x:0;}',
            'struct R{unsigned bit:3;};int f(struct R*r){return !(uint32)r->bit;}',
            '#define BOOL(x) (!(uint32)(x))\nint f(int x){return BOOL(x);}',
        ]
        for text in cases:
            self.assertEqual(self.rewrite(text, ['contextual_integer_casts'])[0], text)
        text = 'int f(int x){return !(uint32)x;}'
        self.assertEqual(self.rewrite(text, ['contextual_integer_casts'], cpp=True)[0], text)

    def test_context_casts_keep_coupled_unsigned_anchors(self):
        for expression in ('(uint32)x+(uint32)y', '(uint32)x/((uint32)y+(uint32)z)',
                           '(uint32)x<((uint32)y+(uint32)z)', '(uint32)x+((uint32)y*(uint32)z)'):
            text = 'void f(int x,int y,int z){uint32 n=' + expression + ';consume(n);}'
            out,_ = self.rewrite(text, ['contextual_integer_casts'])
            self.assertEqual(out, text)

    def test_context_casts_allow_stable_unsigned_subexpression_peer(self):
        text = 'void f(int x,uint32 y,uint32 z){uint32 n=(uint32)x+(y*z);consume(n);}'
        out,_ = self.rewrite(text, ['contextual_integer_casts'])
        self.assertNotIn('(uint32)x', out)
        self.assertIn('x+(y*z)', out)

    def test_context_casts_keep_explicit_comparison_sign_boundary(self):
        for operator in ('==', '!=', '<', '>', '<=', '>='):
            text = 'void f(int x,uint32 count){if((uint32)x' + operator + 'count)consume(count);}'
            out,_ = self.rewrite(text, ['contextual_integer_casts'])
            self.assertEqual(out, text)

    def test_function_flow_is_shared_between_rules_and_isolated_between_analyzers(self):
        from refactor_c_flow import ValueFlow
        text = 'void f(uint32 x){uint32 a=x;uint32 b=a;if(b)consume(b);}'
        with patch('refactor_c_flow.ValueFlow', wraps=ValueFlow) as build:
            self.analyze(text, ['dead_local_values', 'condition_relay', 'local_value_forwarding'],
                         extra={'twos_complement': True})
        # The helper checks a full and a compact AST with independent analyzers
        self.assertEqual(build.call_count, 2)

    def test_xassert_actual_header_opt_in_preserves_release_evaluation(self):
        header=(Path(__file__).resolve().parents[2]/'src/xport.h').read_text()
        block=header[header.index('#if defined(_DEBUG)'):header.index('typedef uint8_t')]
        text=('_Noreturn void abort(void);int fprintf(void*,const char*,...);void*stderr;\n'
              +block+'\nvoid probe(int*x){XASSERT(++*x);}')
        with tempfile.TemporaryDirectory()as directory:
            path=Path(directory)/'assert.c';path.write_text(text)
            for flags,active,diagnostic in (([],False,False),(['-DNDEBUG'],False,False),
                    (['-DNDEBUG','-DXPORT_ASSERT_ALWAYS=1'],True,False),
                    (['-DNDEBUG','-DXPORT_ASSERT_ALWAYS=0'],False,False),
                    (['-D_DEBUG'],True,True)):
                run=subprocess.run([str(self.clang),'--target=wasm32','-E','-P',*flags,str(path)],capture_output=True,text=True)
                self.assertEqual(run.returncode,0,run.stderr)
                body=run.stdout[run.stdout.index('void probe'):]
                self.assertEqual(mask_c(body).count('++'),int(active))
                self.assertEqual(body.count('abort()'),int(active))
                self.assertEqual('fprintf(stderr' in body,diagnostic)

    def test_always_on_xassert_retires_complementary_abort_guard(self):
        header=(Path(__file__).resolve().parents[2]/'src/xport.h').read_text()
        block=header[header.index('#if defined(_DEBUG)'):header.index('typedef uint8_t')]
        text=('_Noreturn void abort(void);int fprintf(void*,const char*,...);void*stderr;\n'
              +block+'\nvoid f(int bucket){XASSERT(bucket>=0&&bucket<1300);'
              'if(bucket<0||bucket>=1300)abort();}')
        out,_=self.rewrite(text,['repeated_terminal_guard'],flags=('-DXPORT_ASSERT_ALWAYS=1',))
        self.assertIn('XASSERT(bucket>=0&&bucket<1300);',out)
        self.assertNotIn('if(bucket<0||bucket>=1300)',out)
        for flags in (('-DXPORT_ASSERT_ALWAYS=1',), ('-D_DEBUG',)):
            out,result=self.rewrite(text,['abort_to_xassert'],flags=flags)
            self.assertTrue(result['groups'])
            self.assertNotIn('if(bucket<0||bucket>=1300)',out)

    def test_abort_to_xassert_checks_actual_macro_policy(self):
        declaration='_Noreturn void abort(void);int next(void);\n'
        active='#define XASSERT(x) do{if(!(x))abort();}while(0)\n'
        text=declaration+active+'void f(int x){if(x)if(next()<0)abort();if(x<0||x>=3){abort();}}'
        out,result=self.rewrite(text,['abort_to_xassert'])
        self.assertEqual(len(result['groups'][0]['edits']),2)
        self.assertEqual(out.count('next()'),text.count('next()'))
        self.assertIn('if(x)XASSERT(!(next()<0));',out)
        self.assertNotIn('{abort();}',out)
        self.analyze(out,['abort_to_xassert'])
        out,result=self.rewrite(text.replace('_Noreturn void abort(void);',
            '__attribute__((noreturn)) void abort(void);'),['abort_to_xassert'])
        self.assertEqual(len(result['groups'][0]['edits']),2)
        self.assertNotIn('{abort();}',out)
        for definition in ('#define XASSERT(x) ((void)0)\n',
                           '#define XASSERT(x) do{if(x)abort();}while(0)\n',
                           '#define XASSERT(x) do{if(!(x)){consume(x);abort();}}while(0)\n',
                           active+'#undef XASSERT\n#define XASSERT(x) ((void)0)\n',
                           active+'#undef XASSERT\nvoid XASSERT(int);\n'):
            self.assertFalse(self.analyze(declaration+definition+'void f(int x){if(!x)abort();}',
                ['abort_to_xassert'])[1]['groups'])
        self.assertFalse(self.analyze(declaration+active+'void f(int x){if(\n__LINE__<x)abort();}',
            ['abort_to_xassert'])[1]['groups'])
        for body in ('if(!x){consume(x);abort();}', 'if(!x)abort();else consume(x);',
                     'if(!x){/* keep */abort();}', 'if(!x)consume(x);'):
            self.assertFalse(self.analyze(declaration+active+'void f(int x){'+body+'}',
                ['abort_to_xassert'])[1]['groups'])

    def test_complementary_terminal_guards_preserve_order_types_and_effects(self):
        prefix = '_Noreturn void abort(void);int next(void);\n#define CHECK(x) do{if(!(x))abort();}while(0)\n'
        for body in ('CHECK(x>=0&&x<3);if(x<0||x>=3)abort();',
                     'CHECK(!(x<0||x>=3));if(x<0||x>=3)abort();',
                     'CHECK(x);if(!x)abort();'):
            out, result = self.rewrite(prefix+'void f(int x){'+body+'}', ['repeated_terminal_guard'])
            self.assertEqual(len(result['groups']), 1)
            self.assertNotIn(';if(', out)
        for declaration, body in (
                ('int x', 'CHECK(x>=0&&x<3);if(x>=3||x<0)abort();'),
                ('int x', 'CHECK(x<3u);if(x>=3)abort();'),
                ('float x', 'CHECK(x>=0&&x<3);if(x<0||x>=3)abort();'),
                ('volatile int x', 'CHECK(x>=0&&x<3);if(x<0||x>=3)abort();'),
                ('int x', 'CHECK(next());if(!next())abort();'),
                ('int x', 'CHECK(x++);if(!x++)abort();')):
            self.assertFalse(self.analyze(prefix+'void f('+declaration+'){'+body+'}',
                ['repeated_terminal_guard'])[1]['groups'])
        text=('_Noreturn void abort(void);\n#define CHECK(x) ((void)0)\n'
              'void f(int x){CHECK(x>=0&&x<3);if(x<0||x>=3)abort();}')
        self.assertFalse(self.analyze(text,['repeated_terminal_guard'])[1]['groups'])

    def test_discarded_assignment_parentheses_preserves_effects_and_lines(self):
        text=('int value(void);void f(int*x,volatile int*y){'
              '(\n*x=value()\n);((*y+=1));}')
        out,_=self.rewrite(text,['discarded_assignment_parentheses'])
        self.assertIn('*x=value()',out);self.assertIn('*y+=1;',out)
        self.assertEqual(out.count('value()'),text.count('value()'))
        self.assertEqual(out.count('\n'),text.count('\n'))
        self.assertNotIn('((*y',out)
        self.assertFalse(self.analyze(out,['discarded_assignment_parentheses'])[1]['groups'])

    def test_discarded_assignment_parentheses_accepts_statement_bodies_and_labels(self):
        text='void f(int*x,int i){if(i)(*x=1);else(*x=2);while(i--)(*x+=1);for((i=0);i<2;(i+=1)){}again:(*x=3);}'
        out,_=self.rewrite(text,['discarded_assignment_parentheses'])
        self.assertIn('if(i)*x=1;else*x=2;',out)
        self.assertIn('while(i--)*x+=1;',out);self.assertIn('for(i=0;i<2;i+=1)',out)
        self.assertIn('again:*x=3;',out)

    def test_discarded_assignment_parentheses_keeps_observed_values_and_macros(self):
        for text in ('int f(int*x){return (*x=1);}',
                     'void f(int*x){consume((*x=1));}',
                     'void f(int*x){if((*x=1))consume(1);}',
                     'int f(int*x){return sizeof((*x=1));}',
                     'void f(int*x){*x=(*x=1)+2;}',
                     'int f(int*x){return ({(*x=1);});}',
                     'int f(int*x){return ({again:(*x=1);});}',
                     '#define STORE(x) (x)\nvoid f(int*x){STORE(*x=1);}',
                     '#define PASS(x) x\nvoid f(int*x){PASS((*x=1));}'):
            self.assertFalse(self.analyze(text,['discarded_assignment_parentheses'])[1]['groups'])
        self.assertFalse(self.analyze('void f(int*x){(*x=1);}',
            ['discarded_assignment_parentheses'],cpp=True)[1]['groups'])

    def test_discarded_assignment_parentheses_accepts_physical_macro_operands(self):
        cases = [
            ('#define LIMIT 7u\n#define CELL(p,i) ((p)[i])\n'
             'void f(uint32*p,int n){for(int i=0;i<n;++i){(CELL(p,i)=LIMIT);}}',
             'CELL(p,i)=LIMIT;'),
            ('#define SET(p) (*(p)=call())\nvoid f(uint32*p){(SET(p));}',
             'SET(p);'),
            ('#define STEP() call()\nvoid f(volatile uint32*p){(/* keep */ *p+=STEP());}',
             '/* keep */ *p+=STEP();'),
        ]
        for text, statement in cases:
            with self.subTest(statement=statement):
                out, result = self.rewrite(text, ['discarded_assignment_parentheses'])
                self.assertTrue(result['groups'])
                self.assertIn(statement, out)
                self.assertEqual(out[:out.index('void f')], text[:text.index('void f')])
                self.assertEqual(out.count('\n'), text.count('\n'))
                self.assertEqual(out.count('call()'), text.count('call()'))
                self.assertFalse(self.analyze(out, ['discarded_assignment_parentheses'])[1]['groups'])

    def test_discarded_assignment_parentheses_keeps_macro_value_and_position_observers(self):
        cases = [
            '#define LIMIT 7u\nvoid f(uint32*p){consume((*p=LIMIT));}',
            '#define LIMIT 7u\nvoid f(uint32*p){if((*p=LIMIT))consume(1);}',
            '#define LIMIT 7u\nuint32 f(uint32*p){return ({(*p=LIMIT);});}',
            'void f(uint32*p){(*p=__builtin_COLUMN());}',
            '#define COLUMN() __builtin_COLUMN()\nvoid f(uint32*p){(*p=COLUMN());}',
            '#define LINE() __builtin_LINE()\nvoid f(uint32*p){(*p=LINE());}',
            'void f(uint32*p){(*p=1);}uint32 g(void){return __builtin_COLUMN();}',
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertFalse(self.analyze(text, ['discarded_assignment_parentheses'])[1]['groups'])

    def test_discarded_assignment_parentheses_keeps_neighboring_tokens_separate(self):
        cases = [
            ('uint32 elsex,dox;void f(uint32 x,int c){if(c)(x=1);else(x=2);do((x+=1));while(c--);}',
             ['else x=2;', 'do x+=1;']),
            ('#define PREFIX\n#define END\nuint32 PREFIXx,yEND;\n'
             'void f(uint32 x,uint32 y){PREFIX((x=y))END;}', ['PREFIX x=y END;']),
            ('uint32 \\u00e9;void f(int c){if(c)\\u00e9=1;else(\\u00e9=2);}',
             ['else \\u00e9=2;']),
        ]
        for text, statements in cases:
            with self.subTest(text=text):
                out, result=self.rewrite(text,['discarded_assignment_parentheses'])
                self.assertTrue(result['groups'])
                for statement in statements:
                    self.assertIn(statement,out)
                self.assertEqual(out.count('\n'),text.count('\n'))
                self.assertFalse(self.analyze(out,['discarded_assignment_parentheses'])[1]['groups'])

    def test_discarded_assignment_parentheses_keeps_continued_source_tokens(self):
        text='void f(uint32 x,int c){if(c)x=1;else\\\n(x=2);}'
        self.assertFalse(self.analyze(text,['discarded_assignment_parentheses'])[1]['groups'])
        text=text.replace('\\\n','??/\n')
        self.assertFalse(self.analyze(text,['discarded_assignment_parentheses'],flags=('-trigraphs',))[1]['groups'])

    def test_numeric_comparison_keeps_unsigned_range_cast_before_unsigned_constant(self):
        text='int f(int x){return (uint32)x<2u;}'
        out,_=self.rewrite(text,['numeric_casts'])
        self.assertIn('(uint32)x',out)
        self.analyze(out,['numeric_casts'],flags=('-Werror=sign-compare',))
        out,_=self.rewrite(text,['unsigned_literal_suffix'])
        self.assertIn('(uint32)x',out)
        self.analyze(out,['numeric_casts'],flags=('-Werror=sign-compare',))

    def test_numeric_comparison_accepts_promoted_nonnegative_signed_constant(self):
        out,_=self.rewrite('int f(uint32 x){return x>(uint32)(uint16)2;}',['numeric_casts'])
        self.assertNotIn('(uint32)',out)
        self.analyze(out,['numeric_casts'],flags=('-Werror=sign-compare',))

    def test_suffix_conditional_comparand_keeps_warning_free_unsigned_domain(self):
        for text in ('int f(uint32 bits,uint32 row){return bits>(row<96u?13u:9u);}',
                     'int f(uint32 ticks,uint32 first){return ticks>=(first?31u:3u);}'):
            out,_=self.rewrite(text,['unsigned_literal_suffix'])
            self.assertRegex(out,r'(?:9|13|31|3)u')
            self.analyze(out,['unsigned_literal_suffix'],flags=('-Werror=sign-compare',))
        out,_=self.rewrite('int f(uint32 x){return x>13u;}',['unsigned_literal_suffix'])
        self.assertIn('x>13;',out)

    def test_pointer_comparison_joint_casts_retain_one_required_void_bridge(self):
        out,_=self.rewrite('int f(int*a,char*b){return (const void*)a==(const void*)b;}',
                           ['pointer_comparison_cast'])
        self.assertEqual(out.count('(const void*)'),1)
        self.assertFalse(self.analyze(out,['pointer_comparison_cast'],
            flags=('-Werror=compare-distinct-pointer-types',))[1]['groups'])

    def test_forwarding_removes_declarator_beside_initialized_sibling(self):
        text='int f(int value,int end){int keep=0,relay;relay=value<end;if(relay)keep=1;return keep;}'
        out,_=self.rewrite(text,['local_value_forwarding'])
        self.assertNotIn('relay',out);self.assertIn('keep=0',out)
        self.analyze(out,['local_value_forwarding'],flags=('-Werror=unused-variable',))

    def test_forwarding_preserves_unsupported_initialized_sibling_declaration(self):
        text='int f(int x){int keep=(call(),0),relay;relay=x+1;consume(relay);return keep;}'
        out,_=self.rewrite(text,['local_value_forwarding'])
        self.assertIn('relay',out);self.assertEqual(out.count('call()'),1)
        self.analyze(out,['local_value_forwarding'],flags=('-Werror=unused-variable',))

    def test_suffix_observer_with_intact_macro_tail_uses_complete_owner_scope(self):
        text=('#define MAX_WORD 0xffffffffu\n'
              'uint32 f(int pick){uint32 n=pick?1u:MAX_WORD;return n;}')
        out,result=self.rewrite(text,['unsigned_literal_suffix'])
        self.assertIn('pick?1:MAX_WORD',out)
        self.assertIn('#define MAX_WORD 0xffffffffu',out)
        self.assertTrue(result['groups'])
        self.assertFalse(self.analyze(out,['unsigned_literal_suffix'])[1]['groups'])

    def test_suffix_macro_tail_keeps_unsigned_arithmetic_domain(self):
        text=('#define MAX_WORD 0xffffffffu\n'
              'uint32 f(int pick,int x){return pick?x/2u:MAX_WORD;}')
        out,_=self.rewrite(text,['unsigned_literal_suffix'])
        self.assertEqual(out,text)

    def test_suffix_unsigned_narrow_bitwise_compound_stores(self):
        text=('void f(uint16*p,volatile unsigned char*q){'
              '*p|=2u;q[0]&=127u;q[1]^=16u;}')
        out,_=self.rewrite(text,['unsigned_literal_suffix'])
        self.assertIn('*p|=2;',out);self.assertIn('q[0]&=127;',out);self.assertIn('q[1]^=16;',out)
        self.assertFalse(self.analyze(out,['unsigned_literal_suffix'])[1]['groups'])

    def test_suffix_bitwise_compound_preserves_unsafe_near_matches(self):
        for text in ('struct S{uint16 b:8;};void f(struct S*p){p->b|=2u;}',
                     '_Atomic(uint32) a;void f(void){a|=2u;}',
                     'void f(uint16*p,int x){*p|=(x-1u);}',
                     'void f(uint16*p){*p<<=31u;}'):
            out,_=self.rewrite(text,['unsigned_literal_suffix'])
            if '<<=' not in text:self.assertIn('2u' if '2u' in text else '1u',out)
            else:self.assertIn('*p<<=31',out)

    def test_suffix_fixed_size_typedef_operand_and_parameter_boundaries(self):
        text=('typedef unsigned long size_t;void sized(size_t);'
              'int f(size_t idx){sized(2u);return idx+1u>=sizeof(char[10]);}')
        out,_=self.rewrite(text,['unsigned_literal_suffix'])
        self.assertIn('sized(2)',out);self.assertIn('idx+1>=',out)
        self.assertFalse(self.analyze(out,['unsigned_literal_suffix'])[1]['groups'])

    def test_suffix_volatile_storage_preserves_fixed_width_and_read_domains(self):
        text=('void f(uint32 x){volatile unsigned char b[4];'
              'b[0]=255u;b[1]=x?255:0u;b[2]=0u;}'
              'volatile uint32 port;uint32 g(void){return port+1u;}')
        out,_=self.rewrite(text,['unsigned_literal_suffix'])
        self.assertNotRegex(out,r'\b(?:255|0|1)u\b')
        self.assertEqual(out.count('port'),text.count('port'))
        self.assertEqual(out.count('b['),text.count('b['))

    def test_suffix_boundary_type_proof_rejects_bitfields_atomic_and_signed_long_changes(self):
        for text in ('struct P{volatile uint32 bits:31;};uint32 f(struct P*p){return p->bits*2u;}',
                     '_Atomic(uint32) x;uint32 f(void){return x+1u;}',
                     'int f(long x){return _Generic(x+1u,unsigned long:1,default:0);}',
                     'volatile int x;uint32 f(void){return x+1u;}'):
            self.assertFalse(self.analyze(text,['unsigned_literal_suffix'])[1]['groups'])

    def test_suffix_size_typedef_rank_is_preserved_in_type_observer(self):
        text='typedef unsigned long size_t;int f(size_t x){return _Generic(x+1u,unsigned long:1,default:0);}'
        out,_=self.rewrite(text,['unsigned_literal_suffix'])
        self.assertIn('x+1,',out)
        # missing compiler width facts cannot justify long-rank substitution
        self.assertFalse(self.analyze(text,['unsigned_literal_suffix'],extra={'cleanup_guard_macros':{}})[1]['groups'])

    def test_suffix_fixed_parameter_nodes_support_nested_callback_signatures(self):
        text='void take(uint32,void(*)(int));void callback(int);void f(void){take(2u,callback);}'
        out,_=self.rewrite(text,['unsigned_literal_suffix'])
        self.assertIn('take(2,callback)',out)

    def test_suffix_boundary_does_not_assume_stale_compound_operand_types(self):
        text='uint32 f(uint16 x){return (x-1u)<0u;}'
        out,_=self.rewrite(text,['unsigned_literal_suffix'])
        # Either unsigned anchor preserves the expression; keep the warning-free one
        self.assertTrue('1u' in out or '0u' in out)
        self.assertFalse(self.analyze(out,['unsigned_literal_suffix'],flags=('-Werror=sign-compare',))[1]['groups'])

    def test_suffix_preserves_cpp_deduced_return_type(self):
        text='auto f(){return 1u;}'
        self.assertFalse(self.analyze(text,['unsigned_literal_suffix'],cpp=True,flags=('-std=c++14',))[1]['groups'])

    def test_suffix_nested_lambda_does_not_borrow_outer_return_conversion(self):
        text='uint32 choose(uint32);uint32 choose(int);uint32 f(){return choose([](){return 1u;}());}'
        self.assertFalse(self.analyze(text,['unsigned_literal_suffix'],cpp=True)[1]['groups'])

    def test_suffix_host_boundaries_execute_with_identical_volatile_state_and_rank(self):
        sdk=Path(__file__).resolve().parents[1];node=next((sdk/'emsdk/node').glob('*/node.exe'),None)
        if node is None:self.skipTest('Bundled Node unavailable')
        prefix=('typedef unsigned long host_count;void sized(host_count);'
                'volatile unsigned char bytes[3];volatile uint32 port;')
        function=('uint32 f(host_count index,uint32 flag){bytes[0]=255u;bytes[1]=flag?255:0u;bytes[2]=0u;'
                  'sized(2u);if(index+1u>=sizeof(char[10]))port=port+1u;'
                  'return _Generic(index+1u,unsigned long:17,default:19);}')
        transformed,_=self.rewrite(prefix+function,['unsigned_literal_suffix'])
        self.assertIn('index+1>=',transformed);self.assertIn('sized(2)',transformed)
        source=('typedef unsigned int uint32;'+prefix+function.replace(' f(', ' original(')
                +transformed[len(prefix):].replace(' f(', ' transformed(')
                +'static uint32 events;void sized(host_count n){events=events*33u+(uint32)n;}'
                'int check(void){for(uint32 i=0;i<512;++i){host_count index=i==511?0xFFFFFFFFu:i;'
                'port=i*123456789u;events=0;uint32 a=original(index,i&1),p=port,e=events;'
                'unsigned char x=bytes[0],y=bytes[1],z=bytes[2];'
                'port=i*123456789u;events=0;uint32 b=transformed(index,i&1);'
                'if(a!=b||a!=17||p!=port||e!=events||x!=bytes[0]||y!=bytes[1]||z!=bytes[2])return 1;}return 0;}')
        with tempfile.TemporaryDirectory(prefix='host-boundary-suffix-') as tmp:
            path=Path(tmp)/'case.c';path.write_text(source);wasm=path.with_suffix('.wasm')
            built=subprocess.run([str(self.clang),'--target=wasm32','-O0','-nostdlib','-Wl,--no-entry','-Wl,--export=check',str(path),'-o',str(wasm)],
                                 capture_output=True,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            self.assertEqual(built.returncode,0,built.stderr.decode(errors='replace'))
            run=subprocess.run([str(node),'-e','WebAssembly.instantiate(require("fs").readFileSync(process.argv[1])).then(x=>process.exit(x.instance.exports.check()?1:0));',str(wasm)],
                               capture_output=True,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            self.assertEqual(run.returncode,0,run.stderr.decode(errors='replace'))
    def test_suffix_macro_statement_preserves_same_type_and_fixed_cast_values(self):
        text=('#define MARK(a,b) take((uint32)(a),b)\nvoid take(uint32,const char*);'
              'void f(void){MARK(0x80012345u,"x");MARK(0x1234u,"y");}')
        out,result=self.rewrite(text,['unsigned_literal_suffix'])
        self.assertIn('MARK(0x80012345,"x")',out)
        self.assertIn('MARK(0x1234,"y")',out)
        self.assertEqual(len(result['groups']),2)
        self.assertFalse(self.analyze(out,['unsigned_literal_suffix'])[1]['groups'])

    def test_suffix_macro_unused_profile_has_positive_definition_proof(self):
        text=('#ifdef ACTIVE\n#define MARK(a) consume((uint32)(a))\n'
              '#else\n#define MARK(a) ((void)0)\n#endif\n'
              'void f(void){MARK(0x80012345u);MARK(0x1234u);}')
        data,active=self.analyze(text,['unsigned_literal_suffix'],flags=('-DACTIVE',))
        _,disabled=self.analyze(text,['unsigned_literal_suffix'])
        out=apply_edits(data,consensus({'active':active,'disabled':disabled})).decode()
        self.assertIn('MARK(0x80012345)',out);self.assertIn('MARK(0x1234)',out)

    def test_suffix_macro_preserves_textual_and_indirect_token_observers(self):
        for definitions,body in (
            ('#define MARK(a) consume(sizeof(#a))\n','MARK(0x80012345u);'),
            ('#define CAT(a,b) a##b\n#define MARK(a) consume(CAT(a,))\n','MARK(0x80012345u);'),
            ('#define TEXT(a) #a\n#define MARK(a,b) b(a)\n','MARK(0x80012345u,TEXT);'),
            ('#define TEXT(a) #a\n#define INNER(a) consume(a)\n','const char*s=TEXT(INNER(0x80012345u));'),
            ('#define OLD __COUNTER__\n#define MARK(a) consume((a)+OLD)\n','MARK(0x80012345u);'),
            ('#define POS __builtin_COLUMN()\n#define MARK(a) consume(a)\n','MARK(0x80012345u);consume(POS);'),
            ('#define MARK(a) consume(a)\n','MARK(0x1234u);'),
        ):
            self.assertFalse(self.analyze(definitions+'void f(void){'+body+'}',
                                          ['unsigned_literal_suffix'])[1]['groups'])

    def test_suffix_macro_history_does_not_forget_old_textual_definitions(self):
        text=('#define MARK(a) consume(sizeof(#a))\n#undef MARK\n'
              '#define MARK(a) consume((uint32)(a))\nvoid f(void){MARK(0x80012345u);}')
        self.assertFalse(self.analyze(text,['unsigned_literal_suffix'])[1]['groups'])

    def test_suffix_macro_requires_cast_proof_at_every_expanded_low_argument_use(self):
        text=('#define MARK(a) (consume((uint32)(a)),consume((a)+1))\n'
              'void f(void){MARK(0x1234u);}')
        self.assertFalse(self.analyze(text,['unsigned_literal_suffix'])[1]['groups'])

    def test_suffix_macro_cast_proof_includes_all_sibling_expansion_statements(self):
        text=('#define MARK(a) consume((uint32)(a));consume((a)+1)\n'
              'void f(void){MARK(0x1234u);}')
        self.assertFalse(self.analyze(text,['unsigned_literal_suffix'])[1]['groups'])

    def test_suffix_macro_keeps_c23_type_inference_hidden_from_value_cast(self):
        text=('#define MARK(a) do{typeof_unqual(a) x=-1;consume((uint32)(a));if(x<0)consume(1);}while(0)\n'
              'void f(void){MARK(0x1234u);}')
        self.assertFalse(self.analyze(text,['unsigned_literal_suffix'],flags=('-std=c2x',))[1]['groups'])

    def test_suffix_macro_profile_text_observer_and_unknown_integer_width_block_edits(self):
        text=('#ifdef ACTIVE\n#define MARK(a) consume((uint32)(a))\n'
              '#else\n#define MARK(a) consume(sizeof(#a))\n#endif\n'
              'void f(void){MARK(0x80012345u);}')
        data,active=self.analyze(text,['unsigned_literal_suffix'],flags=('-DACTIVE',))
        _,other=self.analyze(text,['unsigned_literal_suffix'])
        self.assertFalse(consensus({'active':active,'other':other}))
        plain='#define MARK(a) consume((uint32)(a))\nvoid f(void){MARK(0x80012345u);}'
        self.assertFalse(self.analyze(plain,['unsigned_literal_suffix'],extra={'cleanup_guard_macros':{}})[1]['groups'])

    def test_suffix_macro_execution_preserves_values_casts_and_event_order(self):
        sdk=Path(__file__).resolve().parents[1];node=next((sdk/'emsdk/node').glob('*/node.exe'),None)
        if node is None:self.skipTest('Bundled Node unavailable')
        prefix='void record(uint32);\n#define MARK(a) record((uint32)(a))\n'
        function='void f(void){MARK(0x80012345u);MARK(0x1234u);MARK(0xFFFFFFFFu);}'
        transformed,_=self.rewrite(prefix+function,['unsigned_literal_suffix'])
        self.assertNotRegex(transformed,r'0x[0-9A-Fa-f]+u')
        source=('typedef unsigned int uint32;'+prefix+function.replace(' f(', ' original(')
                +transformed[len(prefix):].replace(' f(', ' transformed(')
                +'static uint32 state,events;void record(uint32 x){state=(state*33)^x;++events;}'
                'int check(void){for(uint32 i=0;i<512;++i){state=i;events=0;original();uint32 s=state,e=events;'
                'state=i;events=0;transformed();if(s!=state||e!=events||e!=3)return 1;}return 0;}')
        with tempfile.TemporaryDirectory(prefix='macro-suffix-') as tmp:
            path=Path(tmp)/'case.c';path.write_text(source);wasm=path.with_suffix('.wasm')
            built=subprocess.run([str(self.clang),'--target=wasm32','-O0','-nostdlib','-Wl,--no-entry','-Wl,--export=check',str(path),'-o',str(wasm)],
                                 capture_output=True,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            self.assertEqual(built.returncode,0,built.stderr.decode(errors='replace'))
            run=subprocess.run([str(node),'-e','WebAssembly.instantiate(require("fs").readFileSync(process.argv[1])).then(x=>process.exit(x.instance.exports.check()?1:0));',str(wasm)],
                               capture_output=True,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            self.assertEqual(run.returncode,0,run.stderr.decode(errors='replace'))
    def test_literal_inventory_maps_macro_arguments_and_preserves_absence_uncertainty(self):
        text=('#define BOUND(x) consume(x)\n#define UNUSED 7u\n'
              'int f(int x){BOUND(1u);return x<2u;}\n'
              '#ifdef NEVER\nint hidden(void){return 9u;}\n#endif\n'
              'const char*note="8u";/* 6u */enum E{N=3u};')
        _,result=self.analyze(text,['unsigned_literal_suffix'])
        rows={r['token']:r for r in result['literal_review']}
        self.assertEqual(set(rows),{'1u','2u','3u','7u','9u'})
        self.assertIn('macro_argument',rows['1u']['contexts'])
        self.assertEqual(rows['1u']['macros'],['BOUND'])
        self.assertIn('macro_spelling_boundary',rows['1u']['reasons'])
        self.assertIn('value_safety_or_domain_equivalence_not_proved',rows['2u']['reasons'])
        self.assertIn('preprocessor_directive',rows['7u']['contexts'])
        self.assertEqual(rows['9u']['contexts'],['not_observed_in_retained_ast'])
        self.assertEqual(rows['3u']['contexts'],['not_observed_in_retained_ast'])
        self.assertIsNone(self.analyze('int x=1u;', ['loop_braces'])[1]['literal_review'])

    def test_suffix_reuses_initializer_proof_for_local_aggregate_tables(self):
        text=('uint32 f(int i){static const uint32 flags[2]={1u,2u};'
              'struct R{uint16 a;uint32 b;};struct R r={3u,1u<<31};'
              'return flags[i]+r.a+r.b;}')
        out,result=self.rewrite(text,['unsigned_literal_suffix'])
        self.assertIn('flags[2]={1,2}',out)
        self.assertIn('r={3,1u<<31}',out)
        self.assertTrue(any(g.get('scope_kind')=='local_initializer' for g in result['groups']))
        self.assertFalse(self.analyze(out,['unsigned_literal_suffix'])[1]['groups'])

    def test_suffix_sparse_and_range_initializers_preserve_designator_indices(self):
        text=('uint32 a[10]={[9u]=1u};'
              'void f(void){uint32 b[6]={[5u]=2u};uint32 c[4]={[0 ... 3]=3u};consume(b[5]+c[0]);}')
        out,result=self.rewrite(text,['unsigned_literal_suffix'])
        self.assertIn('[9u]=1}',out)
        self.assertIn('[5u]=2}',out)
        self.assertIn('[0 ... 3]=3}',out)
        spans=[(a,b) for g in result['groups'] for a,b,_ in g['edits']]
        self.assertEqual(len(spans),len(set(spans)))
        self.assertFalse(self.analyze(out,['unsigned_literal_suffix'])[1]['groups'])

    def test_suffix_preserves_function_local_inferred_types(self):
        self.assertFalse(self.analyze('void f(void){__auto_type value=1u;consume(value);}',
                                      ['unsigned_literal_suffix'])[1]['groups'])
    def test_suffix_fixed_global_scalar_and_nested_aggregate_initializers(self):
        text = ('#define NIL ((void*)0)\nstruct R{uint16 a;uint32 b;void*p;};'
                'const struct R table[2]={{1u,0xFFFFFFFFu,NIL},{2u,4294967295u,0u}};'
                'uint32 scalar=3u;uint32 values[3]={4u,1u+2u,1u<<31};')
        out,result = self.rewrite(text,['unsigned_literal_suffix'])
        self.assertIn('{{1,0xFFFFFFFF,NIL},{2,4294967295,0}}',out)
        self.assertIn('scalar=3;',out)
        self.assertIn('values[3]={4,1+2,1u<<31}',out)
        self.assertTrue(result['initializers'])
        self.assertTrue(all(g.get('scope_kind')=='initializer' for g in result['groups']))
        self.assertFalse(self.analyze(out,['unsigned_literal_suffix'])[1]['groups'])

    def test_suffix_global_initializer_retains_inference_type_observers_and_macros(self):
        for text in ('__auto_type value=1u;',
                     'uint32 value=~0u;',
                     'uint32 value=sizeof(1u);',
                     '#define SPELL(x) #x\nconst char*s=SPELL(1u);',
                     'void take(uint32);void take(int);struct R{R(uint32);R(int);};R value(1u);'):
            cpp='R value' in text
            self.assertFalse(self.analyze(text,['unsigned_literal_suffix'],cpp=cpp)[1]['groups'])

    def test_suffix_global_initializer_keeps_unmodeled_floating_conversions(self):
        text = 'float f=1u;struct R{double x;};const struct R r={2u};'
        self.assertFalse(self.analyze(text,['unsigned_literal_suffix'])[1]['groups'])

    def test_suffix_global_initializer_preserves_reviewed_call_storage_pin(self):
        text='static uint32 state[2]={1u,0u};uint32 other=2u;'
        extra={'call_effect_contracts':{'next':{'private_storage':[
            {'source':'case.c','name':'state','declaration':'static uint32 state[2]={1u,0u};'}]}}}
        out,result=self.rewrite(text,['unsigned_literal_suffix'],extra=extra)
        self.assertIn('state[2]={1u,0u}',out)
        self.assertIn('other=2;',out)
        self.assertEqual(result['blocked'].get('contract_initializer_protected'),1)

    def test_precedence_parentheses_preserves_comparison_operands_of_bitwise_operators(self):
        text = 'int f(int a,int b,int x,int y){return a ^ x < y | b == 0;}'
        out, result = self.rewrite(text, ['precedence_parentheses'])
        self.assertTrue(result['groups'])
        self.assertIn('a ^ (x < y) | (b == 0)', out)
        self.assertFalse(self.analyze(out, ['precedence_parentheses'])[1]['groups'])
        out, result = self.rewrite('int f(int a,int x,int y){return a & (x != y);}', ['precedence_parentheses'])
        self.assertIn('a & (x != y)', out)
        self.assertFalse(result['groups'])
        self.assertFalse(self.analyze('int f(int a,int b,int c){return a | b ^ c;}', ['precedence_parentheses'])[1]['groups'])
        out, _ = self.rewrite('uint32 f(uint32 x){return 0 - x & 3;}', ['precedence_parentheses'])
        self.assertIn('(0 - x) & 3', out)
        self.assertFalse(self.analyze(out, ['precedence_parentheses'])[1]['groups'])

    def test_repeated_terminal_guard_uses_semantics_not_macro_names(self):
        prefix = '_Noreturn void stop(void);void log_failure(void);\n'
        for definition in ('#define CHECK(x) do {if(!(x)){log_failure();stop();}}while(0)\n',
                           '#define CHECK(x) ((void)0)\n'):
            text = prefix + definition + 'void f(int x){CHECK(x<3);CHECK(x<3);consume(x);}'
            out, result = self.rewrite(text, ['repeated_terminal_guard'])
            self.assertEqual(len(result['groups']), 1)
            if '((void)0)' in definition:
                self.assertEqual(out.count('CHECK(x<3);'), 2)
                self.assertFalse(consensus({'release': result}))
            else:
                self.assertEqual(out.count('CHECK(x<3);'), 1)
                self.assertFalse(self.analyze(out, ['repeated_terminal_guard'])[1]['groups'])
        text = prefix + 'void f(int x){if(x<3)stop();if(x<3)stop();}'
        out, result = self.rewrite(text, ['repeated_terminal_guard'])
        self.assertEqual(len(result['groups']), 1)
        self.assertEqual(out.count('if(x<3)stop();'), 1)

    def test_repeated_terminal_guard_proves_preserving_comparison_promotions(self):
        prefix = '_Noreturn void stop(void);\n#define CHECK(x) do{if(!(x))stop();}while(0)\n'
        for field in ('unsigned char', 'unsigned short'):
            text = prefix + 'struct P{'+field+' count;};void f(struct P*p){CHECK(p->count>=3u);CHECK((p->count>=3));}'
            out,result = self.rewrite(text, ['repeated_terminal_guard'])
            self.assertEqual(len(result['groups']), 1, field)
            self.assertEqual(out.count('CHECK('), 2)
            self.assertFalse(self.analyze(out, ['repeated_terminal_guard'])[1]['groups'])
        for field, first, second in (
            ('signed char', 'p->count>=3u', 'p->count>=3'),
            ('volatile unsigned char', 'p->count>=3u', 'p->count>=3'),
            ('unsigned short', 'p->count>=3', '(short)p->count>=3'),
            ('unsigned int', 'p->count<0', '(int)p->count<0'),
            ('unsigned char', 'p->count>=3u', 'p->count>=4'),
            ('unsigned char', 'p->count+1u<1u', 'p->count+1<1'),
            ('signed char', '(unsigned int)p->count<256u', 'p->count<256'),
            ('unsigned int', 'p->count<(unsigned int)-1', '(long long)p->count<-1'),
        ):
            text = prefix + 'struct P{'+field+' count;};void f(struct P*p){CHECK('+first+');CHECK('+second+');}'
            self.assertFalse(self.analyze(text, ['repeated_terminal_guard'])[1]['groups'], (field, first, second))

    def test_repeated_terminal_guard_retains_source_location_observers(self):
        prefix = '_Noreturn void stop(void);\n#define CHECK(x) do{if(!(x))stop();}while(0)\n'
        for body in (
            'int f(int x){CHECK(x>=3u);CHECK(x>=3u);return __builtin_COLUMN();}',
            'void f(int x){CHECK(x>=3u);CHECK(x>=3u);}int g(void){return __builtin_COLUMN();}',
        ):
            self.assertFalse(self.analyze(prefix+body, ['repeated_terminal_guard'])[1]['groups'])

    def test_repeated_terminal_guard_rejects_effects_qualifiers_and_nonterminal_checks(self):
        prefix = '_Noreturn void stop(void);int next(void);void warn(void);\n'
        for definition, body in (
            ('#define CHECK(x) do{if(!(x))stop();}while(0)\n', 'CHECK(next());CHECK(next());'),
            ('#define CHECK(x) do{if(!(x))stop();}while(0)\n', 'CHECK(x++);CHECK(x++);'),
            ('#define CHECK(x) do{if(!(x))stop();}while(0)\n', 'CHECK(v);CHECK(v);'),
            ('#define CHECK(x) do{if(!(x))stop();}while(0)\n', 'CHECK(x);x++;CHECK(x);'),
            ('#define CHECK(x) do{if(!(x))warn();}while(0)\n', 'CHECK(x);CHECK(x);'),
            ('#define CHECK(x) do{if(!(x))stop();}while(0)\n', 'CHECK(x);/* keep */CHECK(x);'),
            ('#define CHECK(x) do{if(!((x)+__COUNTER__))stop();}while(0)\n', 'CHECK(x);CHECK(x);'),
            ('#define CHECK(x) do{if(!(x)){if(x) return;stop();}}while(0)\n', 'CHECK(x);CHECK(x);'),
            ('#define CHECK(x) do{if(!(x))stop();}while(0);warn()\n', 'CHECK(x);CHECK(x);'),
        ):
            with self.subTest(definition=definition, body=body):
                text = prefix + definition + 'void f(int x,volatile int v){' + body + '}'
                self.assertFalse(self.analyze(text, ['repeated_terminal_guard'])[1]['groups'])

    def test_repeated_terminal_guard_debug_release_consensus(self):
        text = ('__attribute__((noreturn)) void stop(void);\n'
                '#ifdef DEBUG\n#define CHECK(x) do{if(!(x))stop();}while(0)\n'
                '#else\n#define CHECK(x) ((void)0)\n#endif\n'
                'struct P{int count;};void f(struct P*p,int x){CHECK(x<p->count);CHECK(x<p->count);}')
        data, debug = self.analyze(text, ['repeated_terminal_guard'], flags=('-DDEBUG',))
        _, release = self.analyze(text, ['repeated_terminal_guard'])
        groups = consensus({'debug': debug, 'release': release})
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]['profiles'], ['debug', 'release'])
        out = apply_edits(data, groups).decode()
        self.assertEqual(out.count('CHECK(x<p->count);'), 1)

    def test_repeated_terminal_guard_preserves_label_entry_paths(self):
        prefix = '_Noreturn void stop(void);\n#define CHECK(x) do{if(!(x))stop();}while(0)\n'
        for body in ('entry:CHECK(x);CHECK(x);', 'switch(x){case 1:CHECK(x);CHECK(x);break;default:break;}'):
            out, result = self.rewrite(prefix + 'void f(int x){' + body + '}', ['repeated_terminal_guard'])
            self.assertEqual(len(result['groups']), 1)
            self.assertEqual(out.count('CHECK(x);'), 1)
            self.analyze(out, ['repeated_terminal_guard'])
        text = prefix + 'void f(int x){if(x)goto entry;CHECK(x);entry:CHECK(x);}'
        self.assertFalse(self.analyze(text, ['repeated_terminal_guard'])[1]['groups'])
        text = '_Noreturn void stop(void);void f(int x){if(x){stop();}if(x){stop();}}'
        self.assertEqual(len(self.analyze(text, ['repeated_terminal_guard'])[1]['groups']), 1)
        self.assertFalse(self.analyze(text, ['repeated_terminal_guard'], extra={'arguments':['-x','c++']})[1]['groups'])

    def test_repeated_terminal_guard_rejects_preprocessor_effect_closures(self):
        prefix = '_Noreturn void stop(void);\n'
        for definitions in (
            '#define SERIAL __COUNTER__\n#define CHECK(x) do{if(!(x)){consume(SERIAL);stop();}}while(0)\n',
            '#define CAT(a,b) a##b\n#define CHECK(x) do{if(!(x))CAT(st,op)();}while(0)\n',
            '#define CHECK(x) _Pragma("GCC diagnostic push") do{if(!(x))stop();}while(0)\n',
        ):
            self.assertFalse(self.analyze(prefix + definitions + 'void f(int x){CHECK(x);CHECK(x);}',
                                          ['repeated_terminal_guard'])[1]['groups'])
        facts = terminal_guard_macro_facts(b'#define A __COUNTER__\n#undef A\n#define A 0\n#define B(x) A+x\n')
        self.assertIn('B', facts['unsafe'])

    def test_repeated_terminal_guard_preserves_physical_lines_by_default(self):
        text = '_Noreturn void stop(void);void f(int x){\nif(x)stop();\nif(x)stop();\nconsume(__LINE__);\n}'
        out, result = self.rewrite(text, ['repeated_terminal_guard'])
        self.assertTrue(result['groups'][0]['preserve_line_counts'])
        self.assertEqual(text.count('\n'), out.count('\n'))

    def test_repeated_terminal_guard_proves_integer_promotions_without_changing_signed_ranges(self):
        prefix = '_Noreturn void stop(void);\n#define CHECK(x) do{if(!(x))stop();}while(0)\n'
        text = prefix + 'void f(uint32 x){CHECK(x<3u);CHECK((x<3));}'
        out, result = self.rewrite(text, ['repeated_terminal_guard'])
        self.assertEqual(len(result['groups']), 1)
        self.assertNotIn('CHECK((x<3));', out)
        for body in ('void f(int x){CHECK(x<3u);CHECK(x<3);}',
                     'void f(int x){CHECK(sizeof(short)<x);CHECK(sizeof(int)<x);}',
                     'int size(void);void f(int x){CHECK(sizeof(int[size()])<x);CHECK(sizeof(int[size()])<x);}',
                     'void f(float x){CHECK(x<3);CHECK(x<3);}'):
            self.assertFalse(self.analyze(prefix + body, ['repeated_terminal_guard'])[1]['groups'])

    def test_repeated_terminal_guard_does_not_tokenize_the_source_tail(self):
        import refactor_c_cleanup as module
        original = module.TOKEN
        class BoundedTokens:
            def finditer(self, text):
                for token in original.finditer(text):
                    if token.group() == 'unrelated_source_tail_sentinel':
                        raise AssertionError('Invocation scan escaped into the source tail')
                    yield token
        for definition in ('#define CHECK(x) do{if(!(x))stop();}while(0)\n',
                           '#define CHECK(x) consume(x)\n'):
            text = ('_Noreturn void stop(void);\n' + definition
                    + 'void f(uint32 x){CHECK(x);CHECK(x);}int unrelated_source_tail_sentinel;')
            with patch.object(module, 'TOKEN', BoundedTokens()):
                self.analyze(text, ['repeated_terminal_guard'])

    def test_repeated_terminal_guard_preserves_success_and_failure_execution(self):
        sdk = Path(__file__).resolve().parents[1]
        node = next((sdk / 'emsdk/node').glob('*/node.exe'), None)
        if node is None:self.skipTest('Bundled Node unavailable')
        prefix = ('static int events;void log_failure(void){events=events*7+3;}'
                  '_Noreturn void stop(void){events=events*7+5;__builtin_trap();}\n'
                  '#define CHECK(x) do{if(!(x)){log_failure();stop();}}while(0)\n')
        body = 'void run(unsigned x){CHECK(x<3u);CHECK((x<3));events=events*7+1;}'
        cleaned, _ = self.rewrite(prefix + body, ['repeated_terminal_guard'])
        source = (prefix + body.replace('void run(', 'void original(')
                  + cleaned[len(prefix):].replace('void run(', 'void transformed(')
                  + 'void reset(void){events=0;}int trace(void){return events;}')
        with tempfile.TemporaryDirectory(prefix='terminal-guard-') as tmp:
            path = Path(tmp) / 'case.c';path.write_text(source);wasm = path.with_suffix('.wasm')
            built = subprocess.run([str(self.clang), '--target=wasm32', '-O0', '-nostdlib',
                '-Wl,--no-entry', '-Wl,--export=original', '-Wl,--export=transformed',
                '-Wl,--export=reset', '-Wl,--export=trace', str(path), '-o', str(wasm)], capture_output=True)
            self.assertEqual(built.returncode, 0, built.stderr.decode(errors='replace'))
            script = ('WebAssembly.instantiate(require("fs").readFileSync(process.argv[1])).then(({instance:{exports:e}})=>{'
                      'for(let x=-100;x<=100;x++){const outcomes=[];for(const name of ["original","transformed"]){'
                      'e.reset();let trapped=false;try{e[name](x);}catch(err){if(!(err instanceof WebAssembly.RuntimeError))throw err;trapped=true;}'
                      'outcomes.push([trapped,e.trace()]);}if(JSON.stringify(outcomes[0])!==JSON.stringify(outcomes[1]))throw Error("input "+x);}});')
            executed = subprocess.run([str(node), '-e', script, str(wasm)], capture_output=True)
            self.assertEqual(executed.returncode, 0, executed.stderr.decode(errors='replace'))

    def test_c_syntax_identities_execute_with_effectful_receivers(self):
        sdk = Path(__file__).resolve().parents[1]
        node = next((sdk / 'emsdk/node').glob('*/node.exe'), None)
        if node is None:self.skipTest('Bundled Node unavailable')
        prefix = 'struct P{int x,y,v[2];};struct P*borrow(int);int next_value(void);'
        body = ('void f(int i){((*borrow(i)).x=next_value()),1;'
                '(((&*borrow((i+1)&3))->y^=next_value()),0);'
                'int*p=(&*borrow(i))->v+0;*(p+0)=*(&p[0])+next_value(),1;'
                'int*q=0;if((&*q)!=q)borrow(0)->x=999;}')
        current = prefix + body
        for _ in range(10):
            output, result = self.rewrite(current, ['pointer_identities', 'discarded_comma_constant'])
            if not result['groups']:break
            current = output
        else:self.fail('Effectful pointer identities did not stabilize')
        source = (prefix + body.replace('void f(', 'void original(')
                  + current[len(prefix):].replace('void f(', 'void transformed(')
                  + 'static struct P rows[4];static unsigned events;static int values;'
                  'struct P*borrow(int i){events=events*13+1;return &rows[i&3];}'
                  'int next_value(void){events=events*13+2;return ++values*7;}'
                  'int check(void){int a[4],b[4],c[4],d[4];for(int seed=1;seed<2001;++seed){'
                  'for(int j=0;j<4;++j){rows[j].x=seed+j;rows[j].y=seed-j;rows[j].v[0]=-seed-j;rows[j].v[1]=j+3;}'
                  'events=0;values=0;original(seed&3);unsigned saved_events=events;'
                  'for(int j=0;j<4;++j){a[j]=rows[j].x;b[j]=rows[j].y;c[j]=rows[j].v[0];d[j]=rows[j].v[1];'
                  'rows[j].x=seed+j;rows[j].y=seed-j;rows[j].v[0]=-seed-j;rows[j].v[1]=j+3;}'
                  'events=0;values=0;transformed(seed&3);if(events!=saved_events)return seed;'
                  'for(int j=0;j<4;++j)if(rows[j].x!=a[j]||rows[j].y!=b[j]||rows[j].v[0]!=c[j]||rows[j].v[1]!=d[j])return seed;'
                  '}return 0;}')
        with tempfile.TemporaryDirectory(prefix='c-syntax-identities-') as tmp:
            path = Path(tmp) / 'case.c';path.write_text(source);wasm = path.with_suffix('.wasm')
            built = subprocess.run([str(self.clang), '--target=wasm32', '-O0', '-nostdlib',
                                    '-Wl,--no-entry', '-Wl,--export=check', str(path), '-o', str(wasm)], capture_output=True)
            self.assertEqual(built.returncode, 0, built.stderr.decode(errors='replace'))
            executed = subprocess.run([str(node), '-e',
                'const fs=require("fs");WebAssembly.instantiate(fs.readFileSync(process.argv[1])).then(x=>{const code=x.instance.exports.check();if(code)console.error("case",code);process.exitCode=code?1:0;});',
                str(wasm)], capture_output=True)
            self.assertEqual(executed.returncode, 0, executed.stderr.decode(errors='replace'))

    def test_pointer_identities_remove_object_pointer_zero_offsets(self):
        text = 'int*get(void);int*f(int*p,int*a){int*q=p+0;q=0+p;q=p-0;q=a+0;return get()+0;}'
        out, result = self.rewrite(text, ['pointer_identities'])
        self.assertTrue(result['groups'])
        self.assertNotIn('+0', out)
        self.assertNotIn('-0', out)
        self.assertNotIn('0+', out)
        self.assertEqual(out.count('get()'), 1)
        self.analyze(out, ['pointer_identities'])
        out, _ = self.rewrite('int*f(void){static int a[3];return a+0;}', ['pointer_identities'])
        self.assertNotIn('+0', out)
        self.analyze(out, ['pointer_identities'])

    def test_pointer_identities_retain_offsets_effects_and_array_type_observers(self):
        for text in ('int*f(int*p){return p+1;}', 'int*f(int*p){return p+(int)call();}',
                     'int f(void){int a[3];return sizeof(a+0);}',
                     'int f(void){int a[3];return _Generic(a+0,int*:1,default:0);}',
                     'void*f(void*p){return p+0;}',
                     '#define ZERO 0\nint*f(int*p){return p+ZERO;}',
                     'int*f(int*p){return p+/* keep */0;}'):
            with self.subTest(text=text):
                self.assertFalse(self.analyze(text, ['pointer_identities'])[1]['groups'])

    def test_pointer_identities_preserve_lvalues_and_receiver_types(self):
        text = 'struct P{int x;};int f(struct P*p){struct P v=*p;(&v)->x=(*p).x;return*(&v.x);}'
        out, result = self.rewrite(text, ['pointer_identities'])
        self.assertTrue(result['groups'])
        self.assertIn('v.x=p->x', out)
        self.assertRegex(out, r'return\s+v.x\s*;')
        self.assertFalse(self.analyze(out, ['pointer_identities'])[1]['groups'])
        out, _ = self.rewrite('int f(int*p){*(&*p)=9;return*(&*p);}', ['pointer_identities'])
        self.assertNotIn('*(&', out)
        self.analyze(out, ['pointer_identities'])

    def test_pointer_identities_keep_effectful_receivers_once(self):
        text = 'struct P{int x;};struct P*get(void);void f(struct P*p,int i){(*get()).x=(*(&p[i++])).x;}'
        out, _ = self.rewrite(text, ['pointer_identities'])
        self.assertIn('get()->x=p[i++].x', out)
        self.assertEqual(out.count('get()'), text.count('get()'))
        self.assertEqual(out.count('i++'), 1)
        self.analyze(out, ['pointer_identities'])

    def test_pointer_identities_retain_macro_qualifier_and_type_observers(self):
        for text in (
                'int f(volatile int*p){return*(&*p);}',
                '#define REF(x) (&(x))\nint f(int x){return*REF(x);}',
                '#define PASS(x) x\nint f(int x){return PASS(*(&x));}',
                'int f(int x){return* /* keep */ (&x);}',
                'int f(int x){return sizeof(*(&x));}',
                'int f(int x){__typeof__(*(&x)) y=x;return y;}',
                'int f(int x){return _Generic(*(&x),int:1,default:0);}',
                'int f(int x){int y=__LINE__;return *(&x)+y;}'):
            with self.subTest(text=text):
                self.assertFalse(self.analyze(text, ['pointer_identities'])[1]['groups'])
        self.assertFalse(self.analyze('int f(int&x){return*(&x);}', ['pointer_identities'], cpp=True)[1]['groups'])

    def test_pointer_identities_preserve_function_macro_bypass(self):
        text = '#define named() missing()\nint (named)(void);int f(void){return (*(&named))();}'
        out, _ = self.rewrite(text, ['pointer_identities'])
        self.assertIn('(named)()', out)
        self.analyze(out, ['pointer_identities'])
        out, _ = self.rewrite('typedef int(*FP)(void);FP f(FP p){return &*p;}', ['pointer_identities'])
        self.assertNotIn('&*p', out)
        self.analyze(out, ['pointer_identities'])

    def test_discarded_comma_constants_keep_stores_and_call_order(self):
        text = 'int val(void);int*slot(void);void f(volatile int*p){(*slot()=val()),1;(*p+=val()),0;val(),77;}'
        out, result = self.rewrite(text, ['discarded_comma_constant'])
        self.assertTrue(result['groups'])
        self.assertNotRegex(out, r',\s*(?:1|0|77)\s*;')
        self.assertEqual(out.count('val()'), text.count('val()'))
        self.assertIn('(*slot()=val());', out)
        self.assertIn('(*p+=val());', out)
        self.assertFalse(self.analyze(out, ['discarded_comma_constant'])[1]['groups'])

    def test_discarded_comma_constants_cover_bodies_labels_and_for_slots(self):
        text = ('void f(int*p,int i){for((*p=0,1);i;(*p+=1,0))if(i)(*p=2,1);'
                'else while(i--)(*p=3,0);again:(*p=4,1);}')
        out, _ = self.rewrite(text, ['discarded_comma_constant'])
        self.assertNotRegex(out, r',\s*[01]\s*[;)]')
        self.assertIn('again:', out)
        self.analyze(out, ['discarded_comma_constant'])
        out, _ = self.rewrite('int f(int*p){return ({(*p=7,1);42;});}', ['discarded_comma_constant'])
        self.assertNotIn(',1', out)
        self.assertIn('42;', out)

    def test_discarded_comma_constants_retain_observed_and_opaque_values(self):
        for text in (
                'int f(int*p){return (*p=7,1);}',
                'void f(int*p){consume((*p=7,1));}',
                'void f(int*p){for(;(*p=7,1);){break;}}',
                'int f(int*p){return ({(*p=7,1);});}',
                'int f(int*p){return ({again:(*p=7,1);});}',
                'void f(int*p){(*p=7,call());}',
                '#define OK 1\nvoid f(int*p){(*p=7,OK);}',
                '#define PASS(x) x\nvoid f(int*p){PASS((*p=7,1));}',
                'void f(int*p){(*p=7,/* keep */1);}',
                'void f(int*p){int x=sizeof((*p=7,1));}'):
            with self.subTest(text=text):
                self.assertFalse(self.analyze(text, ['discarded_comma_constant'])[1]['groups'])
        self.assertFalse(self.analyze('void f(int*p){(*p=7,1);}', ['discarded_comma_constant'], cpp=True)[1]['groups'])

    def test_c_syntax_identities_preserve_lines_and_converge(self):
        text = 'int f(int x){\nreturn*(\n&x);\n}'
        out, _ = self.rewrite(text, ['pointer_identities'])
        self.assertEqual(out.count('\n'), text.count('\n'))
        self.analyze(out, ['pointer_identities'])
        text = 'void f(int*p){((*(&*p)=7,1),2);}'
        for _ in range(8):
            out, result = self.rewrite(text, ['pointer_identities', 'discarded_comma_constant'])
            if not result['groups']:break
            text = out
        else:self.fail('C syntax identities did not stabilize')
        self.assertNotIn('*(&', out)
        self.assertNotRegex(out, r',\s*[12]\s*[;)]')

    def test_conditional_read_only_pointer_gathers_into_fresh_record(self):
        facts = {'read_lane': {'effect': 'pure', 'signature': 'int (const struct P *, int)',
                               'read_only_arguments': [0]}}
        extra = {'allocation_contracts': {'make': {'fresh_or_null': True}},
                 'call_effect_contracts': facts}
        prefix = ('struct P{int x,y,z;};struct P*make(void);int read_lane(const struct P*,int);')
        body = ('void f(const struct P*s,const int*p){struct P*d=make();int a,b,c;'
                'a=s?read_lane(s,0):p[0];b=s?read_lane(s,1):p[1];c=s?read_lane(s,2):p[2];'
                'd->x=a;d->y=b;d->z=c;}')
        current = prefix + body
        for _ in range(8):
            output, result = self.rewrite(current, ['local_value_forwarding'], extra=extra)
            if not result['groups']:break
            current = output
        else:self.fail('Conditional gather did not converge')
        self.assertNotIn('int a,b,c;', current)
        for lane, index in zip('xyz', range(3)):
            self.assertIn('d->' + lane + '=(s?read_lane(s,' + str(index) + '):p[' + str(index) + '])', current)
        for unsafe in (
                body.replace('struct P*d=make()', 'struct P*d=(struct P*)s'),
                body.replace('d->x=a;', '((struct P*)s)->y=42;d->x=a;'),
                body.replace('d->x=a;', 'p=(const int*)d;d->x=a;')):
            out, _ = self.rewrite(prefix + unsafe, ['local_value_forwarding'], extra=extra)
            self.assertRegex(out, r'int (?:a|b|c)(?:[,;])')
        out, _ = self.rewrite(prefix + body, ['local_value_forwarding'],
                              extra=dict(extra, call_effect_contracts={}))
        self.assertIn('int a,b,c;', out)
        event_prefix = prefix + 'struct E{const struct P*s;const int*p;};'
        captured = body.replace('const struct P*s,const int*p', 'const struct E*e').replace(
            'struct P*d=make();', 'const struct P*s=e?e->s:(void*)0;const int*p=e?e->p:(void*)0;struct P*d=make();')
        current = event_prefix + captured
        for _ in range(8):
            output, result = self.rewrite(current, ['local_value_forwarding'], extra=extra)
            if not result['groups']:break
            current = output
        self.assertNotRegex(current, r'int [abc](?:[,;])')
        null_source = '#define EMPTY_POINTER ((void *)0)\n' + event_prefix + captured.replace('(void*)0', 'EMPTY_POINTER').replace('s?', 's!=EMPTY_POINTER?').replace('e?', 'e!=EMPTY_POINTER?')
        current = null_source
        for _ in range(8):
            output, result = self.rewrite(current, ['local_value_forwarding'], extra=extra)
            if not result['groups']:break
            current = output
        self.assertNotRegex(current, r'int [abc](?:[,;])')
        for definition in ('(consume(1), (void*)0)', '__COUNTER__'):
            out, _ = self.rewrite(null_source.replace('((void *)0)', definition), ['local_value_forwarding'], extra=extra)
            self.assertRegex(out, r'int [abc](?:[,;])')
        changed_macro = null_source.replace('d->x=a;', '\n#undef EMPTY_POINTER\n#define EMPTY_POINTER ((void*)1)\nd->x=a;')
        out, _ = self.rewrite(changed_macro, ['local_value_forwarding'], extra=extra)
        self.assertIn('int a,b,c;', out)

    def test_conditional_pointer_gathers_execute_with_null_and_nonnull_inputs(self):
        sdk = Path(__file__).resolve().parents[1]
        node = next((sdk / 'emsdk/node').glob('*/node.exe'), None)
        if node is None:self.skipTest('Bundled Node unavailable')
        declarations = ('#define EMPTY_POINTER ((void*)0)\nstruct P{int x,y,z;};'
                        'struct E{const struct P*s;const int*p;};struct P*make(void);int read_lane(const struct P*,int);')
        body = ('void f(const struct E*e){const struct P*s=e!=EMPTY_POINTER?e->s:EMPTY_POINTER;'
                'const int*p=e!=EMPTY_POINTER?e->p:EMPTY_POINTER;struct P*d=make();int a,b,c;'
                'a=s!=EMPTY_POINTER?read_lane(s,0):p[0];b=s!=EMPTY_POINTER?read_lane(s,1):p[1];'
                'c=s!=EMPTY_POINTER?read_lane(s,2):p[2];d->x=a;d->y=b;d->z=c;}')
        extra = {'allocation_contracts': {'make': {'fresh_or_null': True}},
                 'call_effect_contracts': {'read_lane': {'effect': 'pure', 'signature': 'int (const struct P *, int)',
                                                       'read_only_arguments': [0]}}}
        current = declarations + body
        for _ in range(8):
            output, result = self.rewrite(current, ['local_value_forwarding'], extra=extra)
            if not result['groups']:break
            current = output
        self.assertNotIn('int a,b,c;', current)
        source = (declarations + body.replace('void f(', 'void original(')
                  + current[len(declarations):].replace('void f(', 'void transformed(')
                  + 'static struct P target;struct P*make(void){return &target;}'
                  + 'int read_lane(const struct P*p,int lane){return lane==0?p->x:lane==1?p->y:p->z;}'
                  + 'int check(void){for(int i=1;i<2000;++i){struct P input={i-1000,i*3,-i},saved;'
                  'int fallback[3]={-i,i*7,i-500};struct E event={i&1?&input:EMPTY_POINTER,fallback};'
                  'target=(struct P){0,0,0};original(&event);saved=target;target=(struct P){0,0,0};transformed(&event);'
                  'if(saved.x!=target.x||saved.y!=target.y||saved.z!=target.z)return i;}return 0;}')
        with tempfile.TemporaryDirectory(prefix='conditional-gather-') as tmp:
            path = Path(tmp) / 'case.c';path.write_text(source);wasm = path.with_suffix('.wasm')
            built = subprocess.run([str(self.clang), '--target=wasm32', '-O0', '-nostdlib',
                                    '-Wl,--no-entry', '-Wl,--export=check', str(path), '-o', str(wasm)], capture_output=True)
            self.assertEqual(built.returncode, 0, built.stderr.decode(errors='replace'))
            executed = subprocess.run([str(node), '-e',
                'const fs=require("fs");WebAssembly.instantiate(fs.readFileSync(process.argv[1])).then(x=>process.exit(x.instance.exports.check()?1:0));',
                str(wasm)], capture_output=True)
            self.assertEqual(executed.returncode, 0, executed.stderr.decode(errors='replace'))

    def test_nested_parentheses_preserve_intact_null_macro_and_directive_scope(self):
        text = '#define EMPTY_POINTER ((void*)0)\nint f(void*p){return ((p!=EMPTY_POINTER?1:2));}'
        out, _ = self.rewrite(text, ['precedence_parentheses'])
        self.assertIn('return (p!=EMPTY_POINTER?1:2);', out)
        self.assertIn('#define EMPTY_POINTER ((void*)0)', out)
        for value in ('0', '((void*)0)'):
            out, _ = self.rewrite('#define ZERO '+value+'\nint f(void){return ((ZERO)!=0);}', ['precedence_parentheses'])
            self.assertIn('#define ZERO '+value, out)
        changed = text.replace('return', '\n#undef EMPTY_POINTER\n#define EMPTY_POINTER ((void*)1)\nreturn')
        out, _ = self.rewrite(changed, ['precedence_parentheses'])
        self.assertIn('return ((p!=EMPTY_POINTER?1:2));', out)

    def test_integer_identities_and_constant_array_indices(self):
        text = 'uint32 f(uint32 x,uint32 i,uint32*p){return p[1*i]+p[(0+0)/4]+(x*1u+0u);}'
        out, result = self.rewrite(text, ['integer_identities'])
        self.assertIn('p[i]', out)
        self.assertIn('p[0]', out)
        self.assertNotIn('x*1u', out)
        self.assertEqual(len(result['groups']), 1)
        out,_ = self.rewrite('uint32 f(void){return 3u*4u;}', ['integer_identities'])
        self.assertIn('return 12u;', out)
        out,_ = self.rewrite('int f(void){return (2+4)/3;}', ['integer_identities'])
        self.assertIn('return 2;', out)

    def test_integer_identities_preserve_grouping_and_token_boundaries(self):
        out,_ = self.rewrite('int f(int x,int a){return a-1*-x;}', ['integer_identities'])
        self.assertIn('a-(-x)', out)
        out,_ = self.rewrite('int f(int a,int b){return 9/(1*(a+b));}', ['integer_identities'])
        self.assertIn('9/(a+b)', out)
        out,_ = self.rewrite('int f(int a,int b,int*p){return p[1*(a+b)];}', ['integer_identities'])
        self.assertIn('p[a+b]', out)

    def test_integer_identities_retain_promotions_rank_and_type_observers(self):
        for text in (
            'uint32 f(int x){return 1u*x;}',
            'long f(int x){return 1L*x;}',
            'int f(short x){return 1*x;}',
            'uint32 f(uint32 x){return sizeof(1u*x);}',
            'uint32 f(uint32 x){return _Generic(x+0u,uint32:1u,default:0u);}',
            'struct P{uint32 x:32;};uint32 f(struct P*p){return 1u*p->x;}',
            'int*p(int*x){return x+0;}'):
            self.assertFalse(self.analyze(text, ['integer_identities'])[1]['groups'])
        self.assertFalse(self.analyze('int f(int x){return 1*x;}', ['integer_identities'], cpp=True)[1]['groups'])

    def test_integer_identities_retain_effects_macros_and_unsafe_constants(self):
        for text in (
            'uint32 f(volatile uint32 x){return 1u*x;}',
            'uint32 f(uint32 x){return 1u*x++;}',
            'uint32 f(void){return 1u*call();}',
            'uint32 f(uint32 x){return 0u*x;}',
            'uint32 f(void){return 0u*call();}',
            '#define ONE 1u\nuint32 f(uint32 x){return ONE*x;}',
            'int f(void){return 2147483647+1;}',
            'int f(void){return 1/0;}'):
            self.assertFalse(self.analyze(text, ['integer_identities'])[1]['groups'])

    def test_integer_identities_cannot_share_numeric_anchor_removal(self):
        text = 'uint32 f(int x){return (1u*(uint32)x)/2;}'
        rules = ['integer_identities', 'numeric_casts', 'unsigned_literal_suffix']
        for _ in range(6):
            out, result = self.rewrite(text, rules)
            if not result['groups']:break
            text = out
        else:self.fail('Integer identities did not stabilize')
        self.assertTrue('1u*' in out or '(uint32)x' in out)
        self.assertIn('/2', out)

    def test_integer_identities_recheck_parentheses_for_changed_precedence(self):
        text = 'int f(int a,int b,int c){return a-(1*(b+c));}'
        data,result = self.analyze(text, ['integer_identities', 'precedence_parentheses'])
        out = apply_edits(data, consensus({'one': result}, data=data)).decode()[len(PRELUDE):]
        self.assertNotIn('a-b+c', out)
        self.assertIn('b+c', out)
        self.analyze(out, ['integer_identities', 'precedence_parentheses'])

    def test_integer_identities_retain_comma_and_typeof_observers(self):
        for text in (
            'int f(int a,int b){int x;x=1*(a,b);return x;}',
            'int f(const uint32 x){__typeof__(1u*x) y=0;y=1;return y;}'):
            self.assertFalse(self.analyze(text, ['integer_identities'])[1]['groups'])

    def test_cfg_observer_in_later_initializer_of_multi_declaration(self):
        out,_=self.rewrite('struct P{int x;};void f(struct P*p){int t;t=p->x;int a,b=t;consume(b);}', ['local_value_forwarding'])
        self.assertNotIn('int t;',out);self.assertIn('b=(p->x)',out)

    def test_cfg_forwarding_keeps_assignment_control_expressions(self):
        for header in ('if(t=p->x)', 'while(t=p->x)', 'for(t=p->x;t;)'):
            text='struct P{int x,y;};void f(struct P*p){int t;'+header+'{p->y=t;break;}consume(t);}'
            if header.startswith('if'):text=text.replace('break;','')
            self.assertFalse(self.analyze(text,['local_value_forwarding'])[1]['groups'])

    def test_initialized_field_snapshot_forwarded_to_all_exclusive_branches(self):
        text=('struct P{int x,y,z;};void f(struct P*p,int flag){int vx=p->x;int impact=vx*p->y;'
              'if(flag){p->x=vx-impact/4;}else{p->x=vx+2;}p->z=impact;}')
        out,_=self.rewrite(text,['local_value_forwarding'])
        self.assertNotIn('int vx',out)
        self.assertIn('p->x=(p->x)-impact/4',out)

    def test_cfg_snapshot_is_retained_if_a_branch_changes_source_before_read(self):
        text=('struct P{int x,y,z;};void f(struct P*p,int flag){int vx=p->x;'
              'if(flag){p->x=9;p->y=vx;}else{p->z=vx;}}')
        self.assertFalse(self.analyze(text,['local_value_forwarding'])[1]['groups'])

    def test_forward_compound_store_and_cast_wrapped_call_observer(self):
        text=('int height(int,int);struct P{int x,y,z;};void f(struct P*p){int x,z;'
              'x=p->x;p->y+=x;z=p->z+3;p->z=z;p->x=(int)height(p->x,z);}')
        out,_=self.rewrite(text,['local_value_forwarding'])
        self.assertNotIn('int x,z',out)
        self.assertIn('p->y+=(p->x)',out)
        self.assertIn('height(p->x,(p->z))',out)

    def test_rng_condition_forwards_but_optional_branch_does_not(self):
        facts={'random_value':{'effect':'isolated','signature':'uint32 (void)'}}
        out,_=self.rewrite('uint32 random_value(void);uint32 f(void){uint32 r;r=random_value();return (r&1)?3:4;}',
                           ['local_value_forwarding'],extra={'call_effect_contracts':facts})
        self.assertNotIn('uint32 r;',out)
        for expression in ('flag?r:4','flag&&r','flag||r'):
            text='uint32 random_value(void);uint32 f(int flag){uint32 r;r=random_value();return '+expression+';}'
            self.assertFalse(self.analyze(text,['local_value_forwarding'],extra={'call_effect_contracts':facts})[1]['groups'])

    def test_fresh_record_cast_and_reviewed_pointer_result_roots(self):
        extra={'allocation_contracts':{'make':{'fresh_or_null':True}},
               'call_effect_contracts':{'pose':{'effect':'pointer_alias','signature':'const struct M *(struct P *)','result_arguments':[0]}}}
        text=('struct M{int t[3];};struct P{struct M m;};struct P*make(void);const struct M*pose(struct P*);'
              'void f(struct P*parent){struct P*child=(struct P*)make();const struct M*m;int y,z;'
              'm=pose(parent);y=m->t[1];z=m->t[2];child->m.t[0]=m->t[0];child->m.t[1]=y;child->m.t[2]=z;}')
        out,_=self.rewrite(text,['local_value_forwarding'],extra=extra)
        self.assertNotIn('int y,z',out)
        self.assertIn('child->m.t[1]=(m->t[1])',out)
        for changed in (text.replace('m=pose(parent)','m=pose(child)'),text.replace('m=pose(parent)','m=&child->m')):
            self.assertFalse(self.analyze(changed,['local_value_forwarding'],extra=extra)[1]['groups'])
        unreviewed=dict(extra,call_effect_contracts={})
        self.assertFalse(self.analyze(text,['local_value_forwarding'],extra=unreviewed)[1]['groups'])

    def test_relay_transformations_execute_with_identical_values_and_rng_events(self):
        sdk=Path(__file__).resolve().parents[1]
        node=next((sdk/'emsdk/node').glob('*/node.exe'),None)
        if node is None:self.skipTest('Bundled Node unavailable')
        facts={'random_value':{'effect':'isolated','signature':'uint32 (void)'},
               'sine_value':{'effect':'pure','signature':'int (int)'}}
        declarations='uint32 random_value(void);int sine_value(int);struct P{int x,y,z,k;};'
        function=('void f(struct P*p,int flag){int velocity=p->x;int next=p->y;int coefficient,product,elevation;uint32 phase,r;'
                  'p->x+=velocity/128;velocity=p->z;p->y+=next/128;p->z+=velocity/128;'
                  'r=random_value();p->x=p->x+(int)(r*20);r=random_value();p->z=p->z+(int)(r*20);'
                  'elevation=(int)random_value()+256;phase=random_value()&4095;'
                  'p->x=sine_value(phase);p->y=sine_value(elevation);p->z=sine_value(phase);'
                  'if(flag){coefficient=p->k/4;product=p->x;}else{product=p->z;coefficient=p->k/4;}'
                  'p->y=product*coefficient/4096;}')
        current=declarations+function
        for _ in range(8):
            output,result=self.rewrite(current,['local_value_forwarding'],extra={'call_effect_contracts':facts})
            if not result['groups']:break
            current=output
        else:self.fail('Relay test did not converge')
        self.assertNotIn('elevation;',current)
        source=('typedef unsigned int uint32;'+declarations+function.replace('void f(', 'void original(')
                +current[len(declarations):].replace('void f(', 'void transformed(')
                +'static uint32 state,events;uint32 random_value(void){++events;state=state*1664525u+1013904223u;return state&32767u;}'
                +'int sine_value(int a){return (a&8191)-4096;}'
                +'int check(void){for(int i=1;i<2000;++i){struct P a,b;'
                'a.x=b.x=i-1000;a.y=b.y=i*2-500;a.z=b.z=700-i;a.k=b.k=i%100;'
                'state=i;events=0;original(&a,i&1);uint32 saved=state,count=events;'
                'state=i;events=0;transformed(&b,i&1);'
                'if(a.x!=b.x||a.y!=b.y||a.z!=b.z||a.k!=b.k||saved!=state||count!=events)return i;}return 0;}')
        with tempfile.TemporaryDirectory(prefix='relay-semantics-') as tmp:
            path=Path(tmp)/'case.c';path.write_text(source);wasm=path.with_suffix('.wasm')
            built=subprocess.run([str(self.clang),'--target=wasm32','-O0','-nostdlib',
                                  '-Wl,--no-entry','-Wl,--export=check',str(path),'-o',str(wasm)],capture_output=True)
            self.assertEqual(built.returncode,0,built.stderr.decode(errors='replace'))
            executed=subprocess.run([str(node),'-e',
                'const fs=require("fs");WebAssembly.instantiate(fs.readFileSync(process.argv[1])).then(x=>process.exit(x.instance.exports.check()?1:0));',str(wasm)],capture_output=True)
            self.assertEqual(executed.returncode,0,executed.stderr.decode(errors='replace'))

    def test_sink_keeps_unknown_call_and_following_memory_read_order(self):
        text='struct P{uint32 x,y,z;};void f(struct P*p){uint32 t;t=call();p->z=1;p->y=t+p->x;}'
        self.assertFalse(self.analyze(text,['local_value_forwarding'])[1]['groups'])

    def test_call_contract_rejects_changed_body_and_escaped_private_state(self):
        from refactor_c_cleanup import validate_contracts
        from source_index import source_functions
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'src').mkdir()
            path=root/'src/value.c';text='static unsigned state;\nunsigned generate(void){return ++state;}\n'
            path.write_text(text);review=root/'review.json';review.write_text('reviewed private effects')
            body=source_functions(text,'src/value.c')[0]
            contract={'effect':'isolated','signature':'unsigned int (void)',
                      'bodies':[{'source':'src/value.c','symbol':'generate','body_sha256':body['sha256']}],
                      'private_storage':[{'source':'src/value.c','name':'state','declaration':'static unsigned state;'}],
                      'evidence':[{'path':'review.json','sha256':hashlib.sha256(review.read_bytes()).hexdigest()}]}
            config={'call_effect_contracts':{'generate':contract}}
            validate_contracts(root,config)
            path.write_text(text+'unsigned *escape_state(void){return &state;}')
            with self.assertRaisesRegex(ValueError,'unreviewed consumer'):validate_contracts(root,config)
            path.write_text(text.replace('++state','state+=2'))
            with self.assertRaisesRegex(ValueError,'body changed'):validate_contracts(root,config)

    def partial_angle_contract(self):
        return {'effect':'pure','signature':'int (int, int)', 'effect_conditions':[
            [{'argument':0,'not_equal':-2147483648},{'argument':1,'not_equal':0}],
            [{'argument':1,'not_equal':-2147483648},{'argument':0,'not_equal':0}]]}

    def test_partial_pure_call_requires_every_effect_clause(self):
        prefix='struct P{int x,y;short a,b;};int polar_angle(int,int);'
        facts={'call_effect_contracts':{'polar_angle':self.partial_angle_contract()},'twos_complement':True}
        for args in ('value,32','p->a,p->b','value,0x100000001ull'):
            text=prefix+'void f(struct P*p,int value){int phase;phase=polar_angle('+args+');p->x=7;p->y=phase+p->x;}'
            out,r=self.rewrite(text,['local_value_forwarding'],extra=facts)
            self.assertTrue(r['groups'],args);self.assertNotIn('phase',out)
        for args in ('value,other','(-2147483647-1),0','0,(-2147483647-1)','value,0'):
            text=prefix+'void f(struct P*p,int value,int other){int phase;phase=polar_angle('+args+');p->x=7;p->y=phase+p->x;}'
            self.assertFalse(self.analyze(text,['local_value_forwarding'],extra=facts)[1]['groups'],args)

    def test_effect_condition_proof_uses_converted_argument_values(self):
        facts={'call_effect_contracts':{'polar_angle':self.partial_angle_contract()},'twos_complement':True}
        for args in ('value,0','0x80000000u,0','0,0x80000000u'):
            text='struct P{int x,y;};int polar_angle(int,int);void f(struct P*p,uint32 value){int phase;phase=polar_angle('+args+');p->x=7;p->y=phase+p->x;}'
            self.assertFalse(self.analyze(text,['local_value_forwarding'],extra=facts)[1]['groups'],args)

    def test_call_effect_conditions_and_sdk_storage_are_validated(self):
        import refactor_c_cleanup as module
        from refactor_c_cleanup import validate_contracts
        from source_index import source_functions
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp);root=base/'project';sdk=base/'sdk';(root/'src').mkdir(parents=True);(sdk/'src').mkdir(parents=True);(sdk/'tools').mkdir()
            path=sdk/'src/table.c';text='static const unsigned values[2]={1,2};unsigned choose(unsigned i){return values[i&1];}'
            path.write_text(text);review=root/'review.json';review.write_text('reviewed immutable table')
            body=source_functions(text,'src/table.c')[0]
            contract={'effect':'pure','signature':'unsigned int (unsigned int)',
                      'bodies':[{'source':'@xport/src/table.c','symbol':'choose','body_sha256':body['sha256']}],
                      'storage_declarations':[{'source':'@xport/src/table.c','declaration':'static const unsigned values[2]'}],
                      'evidence':[{'path':'review.json','sha256':hashlib.sha256(review.read_bytes()).hexdigest()}]}
            config={'call_effect_contracts':{'choose':contract}}
            with patch.object(module,'__file__',str(sdk/'tools/refactor_c_cleanup.py')):
                validate_contracts(root,config)
                path.write_text(text+'unsigned unrelated(void){return 9;}')
                validate_contracts(root,config)
                path.write_text('/*static const unsigned values[2]*/'+text.replace('static const unsigned values[2]','static unsigned values[2]'))
                with self.assertRaisesRegex(ValueError,'storage declaration changed'):validate_contracts(root,config)
                path.write_text(text)
                for conditions in ([],[[]],[[{'argument':1,'not_equal':0}]],[[{'argument':True,'not_equal':0}]],[[{'argument':0,'not_equal':False}]]):
                    contract['effect_conditions']=conditions
                    with self.assertRaisesRegex(ValueError,'effect conditions'):validate_contracts(root,config)

    def test_equal_branch_definitions_forward_at_common_observer(self):
        text=('struct P{int extent,x,y;};void f(struct P*p,int flag){int coefficient,product;'
              'if(flag){coefficient=p->extent/256;product=p->x;}else{product=p->y;coefficient=p->extent/256;}'
              'p->x=product*coefficient/4096;}')
        out,_=self.rewrite(text,['local_value_forwarding'])
        self.assertNotIn('coefficient',out)
        self.assertIn('(p->extent/256)',out)

    def test_branch_forwarding_keeps_unequal_uninitialized_or_changed_sources(self):
        for body in ('if(c)t=p->x;else t=p->y;',
                     'if(c)t=p->x;',
                     'if(c){t=p->x;p->x=9;}else t=p->x;',
                     'if(c){t=p->x;consume(1);}else t=p->x;'):
            text='struct P{int x,y;};void f(struct P*p,int c){int t;'+body+'p->y=t*3;}'
            self.assertFalse(self.analyze(text,['local_value_forwarding'])[1]['groups'])

    def test_relay_review_reports_unhandled_value_without_name_filters(self):
        text='struct P{int x,y;};void f(struct P*p){int arbitrary;arbitrary=p->x;consume(1);p->y=arbitrary;}'
        _,r=self.analyze(text,['local_value_forwarding'])
        self.assertEqual(r['relay_review'][0]['variable'],'arbitrary')
        self.assertFalse(r['groups'])

    def test_relay_review_handles_macro_producer_without_physical_text(self):
        text='#define SET(v) v=call()\nvoid f(void){uint32 x;SET(x);consume(x);}'
        _,r=self.analyze(text,['local_value_forwarding'])
        self.assertEqual(r['relay_review'][0]['variable'],'x')

    def test_existing_stored_value_replaces_coordinate_snapshots(self):
        text=('int height(int,int);struct P{int x,y,z;};void f(struct P*p){int x,z;'
              'x=p->x+5;p->x=x;z=p->z+6;p->z=z;p->y=height(x,z);}')
        out,_=self.rewrite(text,['local_value_forwarding'])
        self.assertNotIn('int x,z;',out)
        self.assertIn('height((p->x),(p->z))',out)

    def test_stored_value_does_not_reload_changed_field_or_cross_call(self):
        for middle in ('p->x=9;', 'consume(1);', 'if(p->z)p->x=3;'):
            text=('struct P{int x,y,z;};void f(struct P*p){int x;'
                  'x=p->x+5;p->x=x;'+middle+'p->y=x;}')
            self.assertFalse(self.analyze(text,['local_value_forwarding'])[1]['groups'])

    def test_existing_sink_advances_without_reordering_rng(self):
        contract={'random_value':{'effect':'isolated','signature':'uint32 (void)'},
                  'sine_value':{'effect':'pure','signature':'int (int)'}}
        text=('uint32 random_value(void);int sine_value(int);struct P{int x,y,z;};'
              'void f(struct P*p){int elevation;uint32 phase;'
              'elevation=(int)random_value()+256;phase=random_value()&4095;'
              'p->x=sine_value(phase);p->y=sine_value(elevation);p->z=sine_value(phase);}')
        # first pass forwards the call result, then the sink advances across independent x/phase stores
        out,_=self.rewrite(text,['local_value_forwarding'],extra={'call_effect_contracts':contract})
        self.assertNotIn('int elevation;',out)
        self.assertLess(out.index('p->y ='),out.index('phase=random_value()'))
        self.assertEqual(out.count('random_value()'),2)

    def test_existing_sink_does_not_move_before_a_read_of_its_destination(self):
        text=('int height(void);struct P{int x,y;};void f(struct P*p){int h;'
              'h=height();p->x=p->y;p->y=h;}')
        self.assertFalse(self.analyze(text,['local_value_forwarding'])[1]['groups'])

    def test_shared_field_version_forwards_all_observers(self):
        text=('struct P{int x,y,z,k;};void f(struct P*p){int a;'
              'a=p->k;p->x=a*3;p->y=a*4;p->z=a*5;}')
        out,_=self.rewrite(text,['local_value_forwarding'])
        self.assertNotIn('int a',out)
        self.assertEqual(out.count('(p->k)'),3)

    def test_shared_snapshot_retains_store_call_and_branch_barriers(self):
        for middle in ('consume(1);', 'if(p->x)p->k=9;'):
            text=('struct P{int x,y,k;};void f(struct P*p){int a;'
                  'a=p->k;p->x=a;'+middle+'p->y=a;}')
            self.assertFalse(self.analyze(text,['local_value_forwarding'])[1]['groups'])
        out,_=self.rewrite('struct P{int x,y,k;};void f(struct P*p){int a;a=p->k;p->x=a;p->k=9;p->y=a;}', ['local_value_forwarding'])
        self.assertIn('p->y=(p->x)',out)  # reuse the already captured value, never reload changed k

    def test_reviewed_scalar_calls_forward_without_rng_duplication(self):
        contract={'random_value':{'effect':'isolated','signature':'uint32 (void)'},
                  'sine_value':{'effect':'pure','signature':'int (int)'}}
        text=('uint32 random_value(void);int sine_value(int);struct P{int x,y,z;};'
              'void f(struct P*p){uint32 r;int c;'
              'r=random_value();p->x=p->x+(int)(r*20);p->y=0;'
              'r=random_value();p->z=p->z+(int)(r*20);'
              'c=(short)sine_value(1);p->y=p->x*c/4;}')
        out,_=self.rewrite(text,['local_value_forwarding'],extra={'call_effect_contracts':contract})
        self.assertNotIn('uint32 r;',out);self.assertNotIn('int c;',out)
        self.assertEqual(out.count('random_value()'),2)
        self.assertIn('(short)sine_value(1)',out)

    def test_reviewed_call_keeps_unknown_effects_shadowing_and_two_rng_calls(self):
        contract={'random_value':{'effect':'isolated','signature':'uint32 (void)'}}
        for text in (
            'uint32 random_value(void);void f(void){uint32 r;r=random_value();consume(r+random_value());}',
            'uint32 random_value(void);void f(void){uint32 r;r=random_value();consume(1);consume(r);}',
            'static uint32 random_value(void){return call();}void f(void){uint32 r;r=random_value();consume(r+call());}'):
            self.assertFalse(self.analyze(text,['local_value_forwarding'],extra={'call_effect_contracts':contract})[1]['groups'])

    def test_cast_wrapped_unknown_call_stays_adjacent_to_constant_arithmetic(self):
        out,_=self.rewrite('int v(void);struct P{int x;};void f(struct P*p){int c;c=(short)v();p->x=c*4;}', ['local_value_forwarding'])
        # an unknown call cannot change the local destination pointer; no memory loads are reordered
        self.assertNotIn('int c;',out)
        self.assertIn('(short)v()',out)

    @classmethod
    def setUpClass(cls):
        cls.clang = Path(__file__).resolve().parents[1] / 'emsdk/upstream/bin/clang.exe'
        if not cls.clang.is_file():
            raise unittest.SkipTest('Bundled Clang unavailable')

    def analyze(self, text, rules=None, cpp=False, flags=(), extra=None):
        with tempfile.TemporaryDirectory(prefix='cleanup-ast-') as tmp:
            path = Path(tmp) / ('case.cpp' if cpp else 'case.c')
            data = (PRELUDE + text).encode();path.write_bytes(data)
            run = subprocess.run([str(self.clang), '--target=wasm32', '-std=c++11' if cpp else '-std=c11',
                                  '-fsyntax-only', '-Xclang', '-ast-dump=json', *flags, str(path)], capture_output=True)
            self.assertEqual(run.returncode, 0, run.stderr.decode(errors='replace'))
            config = {'cleanup_rules': list(RULES) if rules is None else rules}
            if rules and any(rule in rules for rule in ('local_abbreviation','signed_half','narrow_sign_extension','repeated_terminal_guard','abort_to_xassert','local_value_forwarding','unsigned_literal_suffix')):
                macros = subprocess.run([str(self.clang), '--target=wasm32', '-std=c++11' if cpp else '-std=c11',
                                         '-E', '-dD', *flags, str(path)], capture_output=True, check=True)
                config['cleanup_guard_macros'] = terminal_guard_macro_facts(macros.stdout)
                config['cleanup_macro_names'] = config['cleanup_guard_macros']['macros']
            config.update(extra or {})
            result = CleanupAnalyzer(json.loads(run.stdout), data, path, config).analyze()
            compact = CleanupAnalyzer(compact_tree(json.loads(run.stdout), path), data, path, config).analyze()
            self.assertEqual(result, compact)
            return data, result

    def rewrite(self, text, rules=None, **kw):
        data, result = self.analyze(text, rules, **kw)
        return apply_edits(data, consensus({'one': result})).decode()[len(PRELUDE):], result

    def test_loop_braces_nested_if_else_and_do(self):
        text = 'void f(uint32 x){for(;x;) if(x) {consume(x);return;} else consume(0);while(x) for(;x;) --x;do --x;while(x);}'
        out, result = self.rewrite(text, ['loop_braces'])
        self.assertIn('for(;x;) { if(x)', out)
        self.assertIn('while(x) { for(;x;) { --x; } }', out)
        self.assertIn('do { --x; }while(x);', out)
        _, again = self.analyze(out, ['loop_braces'])
        self.assertFalse(again['groups'])

    def test_loop_braces_trailing_object_macros_preserve_lines(self):
        for macro in ('((void*)0)', '(~0u)', '__LINE__'):
            target = 'void *p[2];' if macro == '((void*)0)' else 'unsigned p[2];'
            text = '#define LAST '+macro+'\nvoid f(unsigned n){'+target+'for(unsigned i=0;i<n;++i) p[i]=LAST;}'
            out, result = self.rewrite(text, ['loop_braces'])
            self.assertTrue(result['groups'])
            self.assertIn('{ p[i]=LAST; }', out)
            self.assertEqual(text.count('\n'), out.count('\n'))
            self.assertFalse(self.analyze(out, ['loop_braces'])[1]['groups'])

    def test_loop_braces_trailing_macro_cannot_capture_sibling(self):
        for body in ('0; consume(1)', '0; if(x) consume(x)'):
            text = '#define LAST '+body+'\nvoid f(unsigned x){while(x) x=LAST;}'
            self.assertFalse(self.analyze(text, ['loop_braces'])[1]['groups'])

    def test_zero_subtraction_becomes_same_promoted_unary_negation(self):
        for value in ('short', 'int', 'uint16', 'long long'):
            text = value+' f('+value+' x){return 0-x;}'
            out, result = self.rewrite(text, ['unary_negation'])
            self.assertTrue(result['groups'])
            self.assertIn('return -x;', out)
        out,_ = self.rewrite('struct P{short vx;};void f(struct P*n,int*m){m[0]=0-n->vx;}', ['unary_negation'])
        self.assertIn('m[0]=-n->vx', out)
        out,_ = self.rewrite('int f(int x){return 0- -x;}', ['unary_negation'])
        self.assertIn('return -(-x)', out)
        self.analyze(out, ['unary_negation'])

    def test_zero_subtraction_keeps_changed_promotion_and_opaque_operands(self):
        for text in ('uint32 f(uint32 x){return 0-x;}',
                     'long long f(int x){return 0u-x;}',
                     'int f(uint16 x){return 0u-x;}',
                     'int f(volatile int x){return 0-x;}',
                     'int f(int x){return 0 /* keep */ -x;}',
                     '#define NEG(x) (0-x)\nint f(int x){return NEG(x);}'):
            self.assertFalse(self.analyze(text, ['unary_negation'])[1]['groups'])
        cpp='struct P{operator int()const;int operator-()const;};int f(P x){return 0-x;}'
        self.assertFalse(self.analyze(cpp, ['unary_negation'],cpp=True)[1]['groups'])

    def test_unsigned_minus_uses_warning_free_wrapping_subtraction(self):
        for typ in ('uint32','unsigned long long'):
            out,_=self.rewrite(typ+' f('+typ+' x){return -x;}', ['unary_negation'])
            self.assertIn('return (0 - x);',out)
            self.assertFalse(self.analyze(out,['unary_negation'])[1]['groups'])
        out,_=self.rewrite('int sine_value(int);int f(int angle,short x){return (int)(-(uint32)(short)sine_value(angle)*x)/4096;}',
                           ['unary_negation'],extra={'call_effect_contracts':{'sine_value':{'effect':'pure','signature':'int (int)'}}})
        self.assertIn('(0 - ((uint32)(short)sine_value(angle)))',out)

    def test_unsigned_minus_retains_conditional_call_and_store_effects_once(self):
        cases = [
            'uint32 f(uint32 divisor){return -(divisor?0x80000000/divisor:0xffffffff);}',
            'uint32 ratio(uint32,uint32);uint16 f(uint32 speed){return -ratio(493551,speed)>>4;}',
            'uint32 f(uint32*p){return -(*p)++;}',
            'uint32 f(uint32 x){return -(x?call():call());}',
        ]
        for text in cases:
            out, result = self.rewrite(text, ['unary_negation'])
            self.assertTrue(result['groups'], text)
            self.assertIn('(0 - ', out)
            self.assertEqual(out.count('call()'), text.count('call()'))
            self.assertEqual(out.count('ratio('), text.count('ratio('))
            self.assertEqual(out.count('++'), text.count('++'))
            self.assertFalse(self.analyze(out, ['unary_negation'])[1]['groups'])
        for text in ('uint32 f(uint32 x){return __builtin_constant_p(-x);}',
                     '#define NEG(x) (-(x))\nuint32 f(uint32 x){return NEG(x);}',
                     'uint32 f(uint32 x){return -/* keep */x;}',
                     'uint32 f(volatile uint32 x){return -x;}',
                     'uint32 f(_Atomic uint32 x){return -x;}'):
            self.assertFalse(self.analyze(text, ['unary_negation'])[1]['groups'], text)

    def test_loop_braces_macro_condition_has_physical_body(self):
        out, _ = self.rewrite('#define LIMIT 3\nvoid f(uint32 x){while(x<LIMIT) ++x;}', ['loop_braces'])
        self.assertIn('while(x<LIMIT) { ++x; }', out)

    def test_loop_braces_preserve_direct_line_observers(self):
        _, result = self.analyze('void f(uint32 x){while(x) --x;consume(__LINE__);}', ['loop_braces'])
        self.assertFalse(result['groups'])

    def test_loop_braces_defer_macro_function_extent(self):
        _, result = self.analyze('#define FN void f(void)\nFN {while(call()) consume(1);}', ['loop_braces'])
        self.assertFalse(result['groups'])

    def test_function_extent_outside_source_is_not_editable(self):
        extent = {'begin': {'offset': 500}, 'end': {'offset': 510, 'tokLen': 1}}
        tree = {'kind': 'TranslationUnitDecl', 'inner': [
            {'kind': 'FunctionDecl', 'name': 'foreign', 'range': extent,
             'inner': [{'kind': 'CompoundStmt', 'range': extent, 'inner': []}]}]}
        result = CleanupAnalyzer(tree, b'void f(void) {}', Path('case.c'),
                                 {'cleanup_rules': ['loop_braces']}).analyze()
        self.assertFalse(result['groups'])
        self.assertFalse(result['functions'])

    def test_loop_braces_keep_comments(self):
        text = 'void f(uint32 x){while(x) /* wait */ --x; // tail\n}'
        out, _ = self.rewrite(text, ['loop_braces'])
        self.assertIn('/* wait */ { --x; } // tail', out)

    def test_loop_braces_empty_and_already_braced(self):
        out, _ = self.rewrite('void f(uint32 x){while(x);for(;x;){consume(x);}}', ['loop_braces'])
        self.assertIn('while(x){ ; }', out)
        self.assertIn('for(;x;){consume(x);}', out)

    def test_loop_braces_preserve_macro_and_directive_boundaries(self):
        for text in ['#define BODY consume(x)\nvoid f(uint32 x){while(x) BODY;}',
                     'void f(uint32 x){while(x)\n#if 1\nconsume(x);\n#endif\n}']:
            _, result = self.analyze(text, ['loop_braces'])
            self.assertFalse(result['groups'])

    def test_discard_calls(self):
        out, _ = self.rewrite('void f(void){(void)call();(void)consume(1);}')
        self.assertNotIn('(void)call', out);self.assertNotIn('(void)consume', out)

    def test_discarded_c_assignments_preserve_stores_calls_and_statement_positions(self):
        text=('int*slot(int);int value(void);void f(int*x,volatile int*y,int i){'
              '(void)(*slot(value())=value());((void)(*x+=1));'
              'if(i)(void)(*y=value());for((void)(i=0);i<3;(void)(i+=1)){}'
              'again:(void)(*x=3);}')
        out,_=self.rewrite(text,['discard_void_assignment'])
        self.assertIn('*slot(value())=value();',out)
        self.assertIn('*x+=1;',out)
        self.assertIn('if(i)*y=value();',out)
        self.assertIn('for(i=0;i<3;i+=1)',out)
        self.assertEqual(out.count('value()'),text.count('value()'))
        self.assertFalse(self.analyze(out,['discard_void_assignment'])[1]['groups'])

    def test_discarded_assignments_keep_suppression_macros_cpp_and_type_observers(self):
        for text in ('void f(int x){(void)x;}', 'void f(int*x){(void)x;}',
                     'void f(int*x){return (void)(*x=1);}',
                     'int f(int*x){return sizeof((1,(void)(*x=1)));}',
                     '#define IGNORE(x) (void)(x)\nvoid f(int*x){IGNORE(*x=1);}',
                     '#define FORWARD(x) x\nvoid f(int*x){FORWARD((void)(*x=1));}'):
            self.assertFalse(self.analyze(text,['discard_void_assignment'])[1]['groups'])
        self.assertFalse(self.analyze('void f(int*x){(void)(*x=1);}',
                                     ['discard_void_assignment'],cpp=True)[1]['groups'])

    def test_discard_context_retains_value_producing_statement_expression_tails(self):
        for rule,text in [('discard_void_call','void f(void){return ({(void)call();});}'),
                          ('discard_void_assignment','void f(int*x){return ({(void)(*x=1);});}'),
                          ('discard_void_assignment','void f(int*x){return ({again:(void)(*x=1);});}')]:
            self.assertFalse(self.analyze(text,[rule])[1]['groups'])
        text='int f(int*x){return ({(void)(*x=1);7;});}'
        out,_=self.rewrite(text,['discard_void_assignment'])
        self.assertNotIn('(void)',out)
        self.assertIn('*x=1;7;',out)

    def test_dead_local_versions_keep_earlier_observations_and_live_declarations(self):
        text=('void f(uint32 n){uint32 temp;temp=7;consume(temp);temp=n;'
              'while(n){--n;temp=n<2;}(void)temp;}')
        out,_=self.rewrite(text,['dead_local_values'],extra={'twos_complement':True})
        self.assertIn('temp=7;consume(temp);',out)
        self.assertNotIn('temp=n',out)
        self.assertNotIn('(void)temp',out)
        text='void f(uint32 n){uint32 temp=99;temp=n;consume(temp);}'
        out,_=self.rewrite(text,['dead_local_values'],extra={'twos_complement':True})
        self.assertNotIn('99',out)
        self.assertIn('uint32 temp;',out)
        self.assertIn('temp=n;consume(temp);',out)

    def test_dead_local_chains_and_inline_record_dependencies_batch_once(self):
        text='void f(uint32 n){uint32 a=n+1;uint32 b=a+2;uint32 c=b+3;(void)c;consume(1);}'
        out,_=self.rewrite(text,['dead_local_values'],extra={'twos_complement':True})
        self.assertNotIn('uint32 a',out);self.assertNotIn('uint32 b',out);self.assertNotIn('uint32 c',out)
        self.assertIn('consume(1);',out)
        text=('typedef union V{struct{int x,y,z;};int v[3];}V;struct P{int x,y;};'
              'void f(struct P*p){V payload;int a=p->x;int b=p->y;'
              'payload.x=a-b;payload.y=b;payload.z=2;(void)payload.v;consume(1);}')
        out,_=self.rewrite(text,['dead_local_values'],extra={'twos_complement':True})
        self.assertNotIn('payload',out);self.assertNotIn('int a=',out);self.assertNotIn('int b=',out)
        self.assertIn('consume(1);',out)
        self.assertFalse(self.analyze(out,['dead_local_values'],extra={'twos_complement':True})[1]['groups'])

    def test_dead_void_sink_requires_every_reaching_producer_to_disappear(self):
        text='void f(uint32 n){uint32 temp;if(n){temp=3;}else{temp=call();}(void)temp;}'
        self.assertFalse(self.analyze(text,['dead_local_values'],extra={'twos_complement':True})[1]['groups'])
        text='void f(uint32 n){uint32 temp;if(n){temp=3;}else{temp=4;}(void)temp;}'
        out,_=self.rewrite(text,['dead_local_values'],extra={'twos_complement':True})
        self.assertNotIn('temp',out)

    def test_dead_local_values_preserve_aliases_calls_attributes_and_type_observers(self):
        for text in ('void f(void){uint32 temp;escape(&temp);temp=3;(void)temp;}',
                     'void f(volatile int*p){uint32 temp;temp=*p;(void)temp;}',
                     'void f(void){uint32 temp=call();(void)temp;}',
                     'void f(void){static uint32 temp;temp=3;(void)temp;}',
                     'void clean(uint32*);void f(void){uint32 temp __attribute__((cleanup(clean)))=3;(void)temp;}',
                     'void f(void){uint32 temp=3;consume(sizeof(temp));(void)temp;}',
                     'void f(void){uint32 temp=3;consume(sizeof(__typeof__(temp)));(void)temp;}',
                     'void f(void){uint32 temp=3;consume(__LINE__);(void)temp;}'):
            self.assertFalse(self.analyze(text,['dead_local_values'],extra={'twos_complement':True})[1]['groups'],text)

    def test_dead_local_records_preserve_loans_pointer_members_bounds_and_volatile_fields(self):
        prefix='typedef union V{struct{int x,y,z;};int v[3];}V;'
        for body in ('V temp;temp.x=3;escape((uint32*)temp.v);(void)temp.v;',
                     'V temp;temp.v[3]=3;(void)temp.v;',
                     'V temp;temp.v[n]=3;(void)temp.v;',
                     'V temp;temp.x=3;temp.y=temp.x+1;(void)temp.v;',
                     'V temp;temp.x=3;consume(sizeof(temp));(void)temp.v;'):
            self.assertFalse(self.analyze(prefix+'void f(int n){'+body+'}',
                                         ['dead_local_values'],extra={'twos_complement':True})[1]['groups'],body)
        for text in ('struct V{int*p;};void f(int*p){struct V temp;temp.p=p;temp.p[0]=3;(void)temp.p;}',
                     'struct V{volatile int x;};void f(void){struct V temp;temp.x=3;(void)temp.x;}'):
            self.assertFalse(self.analyze(text,['dead_local_values'],extra={'twos_complement':True})[1]['groups'])

    def test_dead_local_values_keep_labels_and_require_known_c_flow(self):
        text='void f(uint32 n){uint32 temp;temp=1;if(n)goto next;consume(temp);next:;temp=2;(void)temp;}'
        out,_=self.rewrite(text,['dead_local_values'],extra={'twos_complement':True})
        self.assertIn('next:;',out);self.assertIn('consume(temp)',out);self.assertNotIn('temp=2',out)
        text='void f(void){uint32 temp=3;(void)temp;}'
        self.assertFalse(self.analyze(text,['dead_local_values'])[1]['groups'])
        self.assertFalse(self.analyze(text,['dead_local_values'],cpp=True,extra={'twos_complement':True})[1]['groups'])
        text='void f(void){uint32 temp=3;void*p=&&again;goto*p;again:;(void)temp;}'
        self.assertFalse(self.analyze(text,['dead_local_values'],extra={'twos_complement':True})[1]['groups'])

    def test_dead_local_values_preserve_reads_of_retained_effectful_bindings(self):
        for text in (
                'void f(void){uint32 temp=call();temp=3;(void)temp;}',
                'void f(void){uint32 a=call();uint32 b=a;(void)b;}',
                'struct V{int x;};void f(void){struct V a={call()};int b=a.x;(void)b;}',
                'void f(void){uint32 a=call(),b;b=a;(void)b;}',
                'void f(uint32 n){uint32 a=0;while(n--){a=a+1;}uint32 b=a;(void)b;}'):
            self.assertFalse(self.analyze(text,['dead_local_values'],extra={'twos_complement':True})[1]['groups'],text)

    def test_dead_local_profile_consensus_preserves_debug_observers(self):
        text='void consume(unsigned);void f(unsigned n){unsigned temp=n;\n#ifdef _DEBUG\nconsume(temp);\n#endif\n(void)temp;}'
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source,cfg,report=self.project(root,text)
            config=json.loads(cfg.read_text());config.update(cleanup_rules=['dead_local_values'],twos_complement=True);cfg.write_text(json.dumps(config))
            result=self.invoke(root,cfg,report,'--apply')
            self.assertEqual(source.read_text(),text)
            self.assertTrue(result['passes'][0]['sources'][0]['deferred'].get('profile_disagreement'))

    def test_discard_attribute_and_macro_and_return_are_retained(self):
        for text in ('__attribute__((warn_unused_result)) uint32 checked(void);void f(void){(void)checked();}',
                     '#define IGNORE(x) (void)(x)\nvoid f(void){IGNORE(call());}',
                     'void f(void){return (void)call();}'):
            out, result = self.rewrite(text, ['discard_void_call'])
            self.assertFalse(result['groups'])

    def test_discard_calls_in_labels_for_clauses_and_c_commas(self):
        text='void f(uint32 x){again:(void)call();for((void)call();x;(void)call()){x--;}(x=1,(void)consume(x));x=((void)call(),2);}'
        out,_=self.rewrite(text,['discard_void_call'])
        self.assertNotIn('(void)',out)
        self.assertIn('x=(call(),2)',out)
        for bad in ('uint32 f(void){return sizeof((1,(void)call()));}',
                    'void f(void){return (1,(void)call());}'):
            self.assertFalse(self.analyze(bad,['discard_void_call'])[1]['groups'])
        text='void f(void){(1,(void)call());}'
        self.assertFalse(self.analyze(text,['discard_void_call'],cpp=True)[1]['groups'])

    def test_discard_function_pointer_result_and_indirect_boundary(self):
        text='typedef void(*Fn)(void);Fn previous(void);void f(void){(void)previous();}'
        out,_=self.rewrite(text,['discard_void_call'])
        self.assertIn('previous();',out);self.assertNotIn('(void)previous',out)
        for bad in (text.replace('Fn previous(void);','__attribute__((warn_unused_result)) Fn previous(void);'),
                    'void f(uint32(*indirect)(void)){(void)indirect();}'):
            self.assertFalse(self.analyze(bad,['discard_void_call'])[1]['groups'])

    def test_discard_cast_prefix_preserves_macro_arguments_and_typedefs(self):
        text='#define NIL ((void*)0)\ntypedef unsigned long Word;Word invoke(void*);void f(void){(void)invoke(NIL);}'
        out,_=self.rewrite(text,['discard_void_call'])
        self.assertIn('invoke(NIL);',out);self.assertNotIn('(void)invoke',out)
        text='#define CALL() invoke(NIL)\n'+text.replace('(void)invoke(NIL)','(void)CALL()')
        out,_=self.rewrite(text,['discard_void_call'])
        self.assertIn('CALL();',out);self.assertNotIn('(void)CALL',out)
        bad='#define FORWARD(x) x\nvoid f(void){FORWARD((void)call());}'
        self.assertFalse(self.analyze(bad,['discard_void_call'])[1]['groups'])

    def test_adjacent_relay(self):
        out, _ = self.rewrite('uint32 f(uint32 x){uint32 temp;temp=x;x=temp;return x;}', ['adjacent_relay'])
        self.assertNotIn('temp', out);self.assertIn('x=x;', out)

    def test_shared_declaration_and_pointer_relay(self):
        out, _ = self.rewrite('uint32 f(uint32 *p){uint32 *a, *b;a=p;b=a;return *b;}', ['adjacent_relay'])
        self.assertNotIn('*a', out);self.assertIn('b=p;', out)

    def test_shared_double_pointer_declaration(self):
        out, _ = self.rewrite('void f(uint32 **p){uint32 **a, **b;a=p;b=a;}', ['adjacent_relay'])
        self.assertIn('uint32 **b;', out)

    def test_relay_rejects_conversion_volatile_escape_call_and_intervening_effect(self):
        cases = ['void f(uint32 x,uint32 y){uint16 temp;temp=x;y=temp;}',
                 'void f(volatile uint32 *x,uint32 y){uint32 temp;temp=*x;y=temp;}',
                 'void f(uint32 x,uint32 y){uint32 temp;escape(&temp);temp=x;y=temp;}',
                 'void f(uint32 x,uint32 y){uint32 temp;temp=call();y=temp;}',
                 'void f(uint32 x,uint32 y){uint32 temp;temp=x;consume(x);y=temp;}']
        for text in cases:
            with self.subTest(text=text):
                _, r = self.rewrite(text, ['adjacent_relay']);self.assertFalse(r['groups'])

    def test_numeric_relay_reuses_full_domain_conversion_proof(self):
        text = 'void f(short source,short target){uint32 temp;temp=source;target=temp;}'
        out, _ = self.rewrite(text, ['adjacent_relay'], extra={'twos_complement': True})
        self.assertNotIn('temp', out);self.assertIn('target=source', out)
        # widening after a signed/unsigned interpretation must not be erased
        for text in ('void f(short source,long long target){uint32 temp;temp=source;target=temp;}',
                     'void f(uint32 source,unsigned long long target){int temp;temp=source;target=temp;}'):
            self.assertFalse(self.analyze(text, ['adjacent_relay'], extra={'twos_complement': True})[1]['groups'])

    def test_return_relay_and_signed_barrier(self):
        out, _ = self.rewrite('uint32 f(void){uint32 temp;temp=call();return temp;}', ['return_relay'])
        self.assertNotIn('temp', out);self.assertIn('return call();', out)
        self.assertFalse(self.analyze('unsigned long long f(uint32 value){int temp;temp=value;return temp;}',
                                      ['return_relay'], extra={'twos_complement': True})[1]['groups'])
        text = 'struct X { operator unsigned() const;operator unsigned long long() const; };unsigned long long f(X x){unsigned t;t=x;return t;}'
        self.assertFalse(self.analyze(text, ['return_relay'], cpp=True)[1]['groups'])

    def test_reused_local_version_is_killed_by_following_assignment(self):
        text = 'void f(uint32 x,uint32 y){uint32 temp;temp=x;y=temp;temp=3;consume(temp);}'
        out, _ = self.rewrite(text, ['adjacent_relay'])
        self.assertIn('uint32 temp;', out);self.assertNotIn('temp=x', out);self.assertIn('y=x', out)

    def test_reused_local_not_killed_or_lvalue_depends_on_it(self):
        for text in ('void f(uint32 x,uint32 y){uint32 temp;temp=x;y=temp;consume(temp);}',
                     'struct N{struct N *next;};void f(struct N *x){struct N *temp;temp=x;temp->next=temp;temp=x;}'):
            self.assertFalse(self.analyze(text, ['adjacent_relay'])[1]['groups'])

    def test_merge_guards_preserves_order(self):
        out, _ = self.rewrite('int f(int a,int b){if(a)return 0;if(b)return 0;return 1;}', ['equal_return_guards'])
        self.assertIn('a || b', out)

    def test_guards_with_different_returns_else_or_declaration_not_merged(self):
        for text in ('int f(int a,int b){if(a)return 0;if(b)return 1;return 2;}',
                     'int f(int a,int b){if(a)return 0;else return 2;if(b)return 0;return 1;}',
                     'int f(int a,int b){if(a)return 0;int x=call();if(b)return 0;return x;}'):
            self.assertFalse(self.analyze(text, ['equal_return_guards'])[1]['groups'])

    def test_cpp_overloaded_boolean_context_not_merged(self):
        text = 'struct X { operator bool() const; };bool operator||(X,X);int f(X a,X b){if(a)return 0;if(b)return 0;return 1;}'
        self.assertFalse(self.analyze(text, ['equal_return_guards'], cpp=True)[1]['groups'])

    def test_counter_mask(self):
        text = 'struct W{uint16 ammo;};void f(struct W *w){uint32 n;n=w->ammo-1;w->ammo=n;if((n&65535)==0)consume(0);}'
        out, _ = self.rewrite(text, ['unsigned_counter_mask'])
        self.assertIn('--w->ammo;', out);self.assertIn('if(w->ammo == 0)', out);self.assertNotIn('uint32 n', out)

    def test_anonymous_union_counter_and_bitfield_boundary(self):
        text = 'struct W{union{uint16 health,ammo;};};void f(struct W *w){uint32 n;n=w->ammo-1;w->ammo=n;if((n&65535)==0)consume(0);}'
        self.assertIn('--w->ammo;', self.rewrite(text, ['unsigned_counter_mask'])[0])
        text = 'struct W{uint16 ammo:4;};void f(struct W *w){uint32 n;n=w->ammo+1;w->ammo=n;if((n&65535)==0)consume(0);}'
        self.assertFalse(self.analyze(text, ['unsigned_counter_mask'])[1]['groups'])

    def test_counter_rejects_signed_partial_mask_intervening_call_and_extra_use(self):
        for field, middle, cond, extra in [('short', '', 'n&65535', ''), ('uint16', '', 'n&255', ''),
                                          ('uint16', 'consume(1);', 'n&65535', ''),
                                          ('uint16', '', 'n&65535', 'consume(n);')]:
            text = f'struct W{{{field} ammo;}};void f(struct W *w){{uint32 n;n=w->ammo-1;w->ammo=n;{middle}if(({cond})==0)consume(0);{extra}}}'
            self.assertFalse(self.analyze(text, ['unsigned_counter_mask'])[1]['groups'])

    DISPATCH = '''uint32 f(uint32 mode){static const unsigned char dispatch[4]={0,1,255,255};
if(mode>=4)return 0;mode=dispatch[mode];switch(mode){case 0:return 7;case 1:return 8;case 255:return 0;default:return 0;}}'''

    def test_identity_dispatch(self):
        out, _ = self.rewrite(self.DISPATCH, ['identity_dispatch'])
        self.assertNotIn('dispatch', out);self.assertNotIn('case 255', out);self.assertIn('switch(mode)', out)

    def test_dispatch_rejects_nonidentity_nonzero_default_missing_case_and_signed_mode(self):
        for text in (self.DISPATCH.replace('{0,1,255,255}', '{1,0,255,255}'),
                     self.DISPATCH.replace('default:return 0', 'default:return 9'),
                     self.DISPATCH.replace('case 1:return 8;', ''),
                     self.DISPATCH.replace('uint32 mode', 'int mode')):
            self.assertFalse(self.analyze(text, ['identity_dispatch'])[1]['groups'])

    def test_identity_dispatch_unreachable_call_default(self):
        text='void fail(void);'+self.DISPATCH.replace('default:return 0;', 'default:fail();')
        out,_=self.rewrite(text,['identity_dispatch'])
        self.assertNotIn('dispatch',out);self.assertNotIn('default:fail()',out)
        self.assertIn('default: return 0;',out)
        for mode in [*range(260),4294967295]:
            before=0 if mode>=4 else {0:7,1:8,255:0}[[0,1,255,255][mode]]
            after={0:7,1:8}.get(mode,0)
            self.assertEqual(before,after)
        for bad in (text.replace('case 255:return 0;','case 255:consume(3);'),
                    text.replace('case 1:return 8;case 255:return 0;',
                                 'case 255:return 0;case 1:consume(3);'),
                    text.replace('default:fail();','default:fail();consume(4);'),
                    text.replace('default:fail();','default:fail();/* retain explanation */'),
                    text.replace('{0,1,255,255}','{0,1,9,255}')):
            self.assertFalse(self.analyze(bad,['identity_dispatch'])[1]['groups'])

    def test_identity_dispatch_local_selector_and_zero_tail(self):
        text='void fail(void);uint32 f(uint32 mode){uint32 target;static const unsigned char map[3]={0,1,2};if(mode>=3)return 0;target=map[mode];switch(target){case 0:consume(7);break;case 1:break;case 2:break;case 255:break;default:fail();}return 0;}'
        out,_=self.rewrite(text,['identity_dispatch'])
        self.assertNotIn('target',out);self.assertNotIn('map[',out)
        self.assertIn('switch(mode)',out);self.assertIn('consume(7);break;',out)
        self.assertNotIn('case 255',out)
        for bad in (text.replace('switch(target)','consume(target);switch(target)'),
                    text.replace('return 0;}','consume(9);return 0;}'),
                    text.replace('uint32 mode','volatile uint32 mode')):
            self.assertFalse(self.analyze(bad,['identity_dispatch'])[1]['groups'])

    def test_identity_dispatch_preserves_effectful_switch_tail(self):
        text='void fail(void);uint32 f(uint32 mode){uint32 n;static const unsigned char map[3]={0,1,255};if(mode>=3)return 0;mode=map[mode];switch(mode){case 0:n=1;break;case 1:n=2;break;case 255:return 0;default:fail();}consume(n);return n;}'
        out,_=self.rewrite(text,['identity_dispatch'])
        self.assertNotIn('map[',out);self.assertIn('consume(n);return n;',out)

    def test_identity_dispatch_keeps_macro_first_case_statement(self):
        text='#define CHECK(x) do{if(!(x))consume(9);}while(0)\n'+self.DISPATCH.replace('case 0:return 7;','case 0:CHECK(mode==0);return 7;')
        out,_=self.rewrite(text,['identity_dispatch'])
        self.assertNotIn('dispatch[',out);self.assertIn('CHECK(mode==0)',out)
        bad='#define FIRST case 0\n'+self.DISPATCH.replace('case 0','FIRST')
        self.assertFalse(self.analyze(bad,['identity_dispatch'])[1]['groups'])

    OFFSET_DISPATCH='uint32 f(uint32 mode){static const unsigned char map[3]={1,2,255};if(mode-1>=3)return 0;mode=map[mode-1];switch(mode){case 1:return 7;case 2:return 8;case 255:return 0;default:return 0;}}'

    def test_identity_dispatch_unsigned_offset(self):
        out,_=self.rewrite(self.OFFSET_DISPATCH,['identity_dispatch'])
        self.assertNotIn('map[',out);self.assertNotIn('mode-1',out)
        self.assertIn('switch(mode)',out)
        bad=self.OFFSET_DISPATCH.replace('uint32 mode','unsigned char mode')
        self.assertFalse(self.analyze(bad,['identity_dispatch'])[1]['groups'])

    def test_identity_dispatch_offset_snapshot_requires_unchanged_input(self):
        text=self.OFFSET_DISPATCH.replace('if(mode-1>=3)','uint32 selector=mode-1;if(selector>=3)').replace('map[mode-1]','map[selector]')
        out,_=self.rewrite(text,['identity_dispatch'])
        self.assertNotIn('selector',out);self.assertNotIn('map[',out)
        for bad in (text.replace('if(selector>=3)','++mode;if(selector>=3)'),
                    text.replace('selector=mode-1','selector=(unsigned char)(mode-1)')):
            self.assertFalse(self.analyze(bad,['identity_dispatch'])[1]['groups'])

    def test_identity_dispatch_keeps_invariant_precheck_and_range_guard(self):
        text=self.DISPATCH.replace('switch(mode)','if(mode!=1){consume(mode==1);}switch(mode)')
        out,_=self.rewrite(text,['identity_dispatch'])
        self.assertNotIn('dispatch[',out);self.assertIn('if(mode>=4)return 0;',out)
        self.assertIn('if(mode!=1){consume(mode==1);}',out)
        for bad in (text.replace('consume(mode==1)','consume(mode)'),
                    text.replace('if(mode!=1)','if(mode==2)')):
            self.assertFalse(self.analyze(bad,['identity_dispatch'])[1]['groups'])

    def test_identity_dispatch_unreachable_hex_case(self):
        text=self.DISPATCH.replace('{0,1,255,255}','{0,1,2,3}').replace('case 255:return 0;','case 2:return 2;case 3:return 3;case 0x181C:return 0;')
        out,_=self.rewrite(text,['identity_dispatch'])
        self.assertNotIn('dispatch[',out);self.assertNotIn('case 0x181C',out)

    def test_identity_dispatch_local_terminal_predicates(self):
        text='uint32 f(uint32 mode){uint32 target;static const unsigned char map[5]={0,1,255,3,4};if(mode>=5)return 0;target=map[mode];if(target==255)return 0;if(target==0||target==3){consume(target);return 7;}if(target==1)return 8;if(target==4)return 9;return 0;}'
        out,_=self.rewrite(text,['identity_dispatch'])
        self.assertNotIn('target',out);self.assertNotIn('map[',out)
        self.assertIn('if(mode==0||mode==3)',out);self.assertIn('consume(mode)',out)
        for bad in (text.replace('consume(target)','++mode;consume(target)'),
                    text.replace('if(target==0||target==3)','if(target==0||target==2)'),
                    text.replace('return 0;}','consume(12);return 0;}')):
            self.assertFalse(self.analyze(bad,['identity_dispatch'])[1]['groups'])

    def test_identity_dispatch_local_offset_terminal_predicates(self):
        text='uint32 f(uint32 mode){uint32 target;static const unsigned char map[4]={1,2,255,4};if(mode-1>=4)return 0;target=map[mode-1];if(target==255)return 0;if(target==1)return 3;if(target==2||target==4)return 7;return 0;}'
        out,_=self.rewrite(text,['identity_dispatch'])
        self.assertNotIn('target',out);self.assertNotIn('map[',out)
        self.assertIn('if(mode==2||mode==4)',out)

    def test_identity_dispatch_rejects_parameter_alias_escapes(self):
        text='void save(uint32*);'+self.DISPATCH.replace('if(mode>=4)','save(&(mode));if(mode>=4)')
        self.assertFalse(self.analyze(text,['identity_dispatch'])[1]['groups'])
        text='void save(unsigned&);'+self.DISPATCH.replace('if(mode>=4)','save(mode);if(mode>=4)')
        self.assertFalse(self.analyze(text,['identity_dispatch'],cpp=True)[1]['groups'])

    ALLOC = '''typedef struct B{uint32 id;} B;typedef struct D{B object;uint32 tick;} D;
typedef struct T{unsigned long size;} T;static const T type={sizeof(D)};
B *allocate(const T *);void activate(B *);
void f(void){B *base;D *typed;base=allocate(&type);typed=(D *)base;typed->tick=0;base->id=3;activate(base);}'''

    def test_typed_allocation_alias(self):
        out, _ = self.rewrite(self.ALLOC, ['typed_allocation_alias'], extra={'allocation_contracts': {'allocate': {'fresh_nonnull': True}}})
        self.assertIn('typed=(D *)allocate(&type)', out)
        self.assertIn('typed->object.id', out);self.assertIn('activate(&typed->object)', out)
        self.assertNotIn('B *base;', out)

    def test_typed_allocation_anonymous_base_field(self):
        text = self.ALLOC.replace('B{uint32 id;}', 'B{union{uint32 id,ammo;};}')
        out, _ = self.rewrite(text, ['typed_allocation_alias'], extra={'allocation_contracts': {'allocate': {'fresh_nonnull': True}}})
        self.assertIn('typed->object.id=3', out)

    def test_allocation_rejects_global_alias_and_shadow_function_pointer(self):
        cases = [self.ALLOC.replace('void f(void){B *base;D *typed;', 'D *typed;void f(void){B *base;'),
                 self.ALLOC.replace('void f(void){B *base;D *typed;', 'void f(void){B *(*allocate)(const T *);B *base;D *typed;')]
        for text in cases:
            self.assertFalse(self.analyze(text, ['typed_allocation_alias'], extra={'allocation_contracts': {'allocate': {'fresh_nonnull': True}}})[1]['groups'])

    def test_cpp_methods_are_explicitly_outside_supported_scope(self):
        _, r = self.rewrite('struct S{int f(){return 1;}};', cpp=True)
        self.assertEqual(r['blocked'].get('unsupported_cpp_method'), 1)

    def test_refactor_facade_delegates_cleanup(self):
        import refactor
        with patch('refactor_c_cleanup.main', return_value=17) as run:
            self.assertEqual(refactor.main(['cleanup', '--list-rules']), 17)
            run.assert_called_once_with(['--list-rules'])

    def test_allocation_requires_contract_and_matching_descriptor_and_first_member(self):
        self.assertFalse(self.analyze(self.ALLOC, ['typed_allocation_alias'])[1]['groups'])
        for text in (self.ALLOC.replace('{sizeof(D)}', '{sizeof(B)}'),
                     self.ALLOC.replace('D{B object;uint32 tick;}', 'D{uint32 tick;B object;}'),
                     self.ALLOC.replace('typed->tick=0;', 'typed=(D *)allocate(&type);'),
                     self.ALLOC.replace('activate(base);', 'activate(base);base=allocate(&type);')):
            self.assertFalse(self.analyze(text, ['typed_allocation_alias'], extra={'allocation_contracts': {'allocate': {'fresh_nonnull': True}}})[1]['groups'])

    def test_consensus_requires_all_profiles_and_defers_dependent_edits(self):
        _, r = self.analyze('void f(void){(void)call();}', ['discard_void_call'])
        self.assertTrue(consensus({'debug': r, 'release': r}))
        empty = dict(r, groups=[])
        self.assertFalse(consensus({'debug': r, 'release': empty}))

    def test_cast_consensus_keeps_independent_common_observers(self):
        text = ('uint32 f(uint32 x){consume((uint32)x);\n#ifdef NATIVE\n'
                'consume((uint32)x);\n#endif\nreturn (uint32)x;}')
        for rule in ('numeric_casts', 'contextual_integer_casts'):
            data, native = self.analyze(text, [rule], flags=('-DNATIVE',), extra={'twos_complement': True})
            _, web = self.analyze(text, [rule], extra={'twos_complement': True})
            groups = consensus({'native': native, 'web': web})
            self.assertEqual(len(groups), 1, rule)
            self.assertEqual(len(groups[0]['consensus_units']), 2, rule)
            out = apply_edits(data, groups).decode()[len(PRELUDE):]
            self.assertIn('consume(x);', out)
            self.assertIn('return x;', out)
            self.assertIn('#ifdef NATIVE\nconsume((uint32)x);', out)
            self.assertFalse(consensus({
                'native': self.analyze(out, [rule], flags=('-DNATIVE',), extra={'twos_complement': True})[1],
                'web': self.analyze(out, [rule], extra={'twos_complement': True})[1]}))

    def test_cast_consensus_never_intersects_one_observer_proof(self):
        text = 'uint32 f(uint16 a,uint16 b,uint32 x){consume((uint32)x);return (uint32)a+(uint32)b;}'
        data, native = self.analyze(text, ['numeric_casts'])
        web = json.loads(json.dumps(native))
        group = web['groups'][0]
        joint = next(unit for unit in group['consensus_units'] if len(unit['edits']) == 2)
        removed = joint['edits'].pop()
        group['edits'].remove(removed)
        groups = consensus({'native': native, 'web': web})
        self.assertEqual(len(groups), 1)
        out = apply_edits(data, groups).decode()[len(PRELUDE):]
        self.assertIn('consume(x)', out)
        self.assertIn('return (uint32)a+(uint32)b', out)
        anchor = 'int f(int a,int b){return (uint32)(a)+(uint32)(b);}'
        for _ in range(4):
            anchor, result = self.rewrite(anchor, ['numeric_casts'], extra={'twos_complement': True})
            if not result['groups']:break
        self.assertEqual(anchor.count('(uint32)'), 1)

    def test_cast_consensus_rejects_malformed_partitions_and_keeps_function_exclusion(self):
        text = ('uint32 f(uint32 x){consume((uint32)x);\n#ifdef NATIVE\n'
                'consume((uint32)x);\n#endif\nreturn (uint32)x;}')
        _, native = self.analyze(text, ['contextual_integer_casts'], flags=('-DNATIVE',))
        _, web = self.analyze(text, ['contextual_integer_casts'])
        for corruption in ('missing', 'duplicate', 'outside', 'overlap'):
            malformed = json.loads(json.dumps(web))
            group = malformed['groups'][0]
            if corruption == 'missing':group['consensus_units'].pop()
            elif corruption == 'duplicate':group['consensus_units'].append(group['consensus_units'][0])
            elif corruption == 'outside':group['consensus_units'][0]['observer_scope'][0] = -1
            else:group['consensus_units'][1]['observer_scope'][0] = group['consensus_units'][0]['observer_scope'][0]
            self.assertFalse(consensus({'native': native, 'web': malformed}), corruption)
        for result in (native, web):
            group = result['groups'][0]
            result['groups'].append(dict(group, rule='unsigned_literal_suffix', edits=[[group['dependency_scope'][0], group['dependency_scope'][0]+1, ' ']]))
        self.assertEqual(len(consensus({'native': native, 'web': web})), 1)
        self.assertNotIn('consensus_units', self.analyze('uint32 f(uint32 x){return (uint32)x;}', ['numeric_casts'], cpp=True)[1]['groups'][0])

    def test_mutable_descriptor_is_not_a_proof(self):
        text = self.ALLOC.replace('static const T type', 'static T type')
        result = self.analyze(text, ['typed_allocation_alias'], extra={'allocation_contracts': {'allocate': {'fresh_nonnull': True}}})[1]
        self.assertFalse(result['groups'])

    def test_cpp_primitive_free_function_and_aggregate_rejection(self):
        out, _ = self.rewrite('unsigned f(unsigned x){unsigned t;t=x;x=t;return x;}', ['adjacent_relay'], cpp=True)
        self.assertNotIn('unsigned t', out)
        _, r = self.rewrite('struct S{int x;};void f(struct S x,struct S y){struct S t;t=x;y=t;}', ['adjacent_relay'])
        self.assertFalse(r['groups'])

    def project(self, root, source='void call(void);void f(void){(void)call();}', profiles=2):
        (root / 'src').mkdir();(root / 'status').mkdir()
        path = root / 'src/unit.c';path.write_text(source)
        config = {'compiler': str(self.clang), 'compiler_sha256': hashlib.sha256(self.clang.read_bytes()).hexdigest(),
                  'arguments': ['--target=wasm32', '-std=c11'],
                  'configurations': {name: flags for name, flags in list({'debug': ['-D_DEBUG'], 'release': []}.items())[:profiles]},
                  'sources': ['src/unit.c'], 'workers': 2}
        cfg = root / 'config.json';cfg.write_text(json.dumps(config))
        return path, cfg, root / 'status/report.json'

    def test_cli_saved_literal_review_never_runs_frontend_or_modifies_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source,cfg,report=self.project(root,'int f(int x){return x<1u;}')
            self.invoke(root,cfg,report,'--rule','unsigned_literal_suffix')
            before=report.read_bytes();output=io.StringIO()
            with contextlib.redirect_stdout(output),patch('refactor_c_cleanup.cached_frontend',side_effect=AssertionError('unexpected frontend')):
                main(['--project',str(root),'--review-report',str(report),'--review-kind','literals','--limit','2'])
            summary=json.loads(output.getvalue())
            self.assertTrue(summary['available']);self.assertEqual(summary['tokens'],1)
            self.assertEqual(summary['source_freshness'],'matched')
            self.assertEqual(report.read_bytes(),before)

    def test_cli_global_initializers_are_scoped_and_reparsed_with_functions(self):
        text = ('unsigned table[2]={1u,2u};unsigned value=3u;'
                'void take(unsigned);void f(void){take(4u);}')
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source,cfg,report=self.project(root,text)
            result=self.invoke(root,cfg,report,'--apply','--rule','unsigned_literal_suffix')
            self.assertEqual(result['state'],'FIXED_POINT')
            self.assertEqual(source.read_text(),text.replace('1u','1').replace('2u','2').replace('3u','3').replace('4u','4'))
            self.assertFalse(any(s['groups'] for s in result['passes'][-1]['sources']))
            changed=[g for s in result['passes'][0]['sources'] for g in s['groups']]
            self.assertEqual(len([g for g in changed if g.get('scope_kind')=='initializer']),2)

    def test_cli_local_sparse_initializers_reparse_and_preserve_macro_arguments(self):
        text=('#define WRAP(x) x\nunsigned global[8]={[7]=5u};'
              'unsigned f(void){unsigned a[3]={[2]=1u};'
              'unsigned b[2]={2u,WRAP(3u)};return a[2]+b[0]+global[7];}')
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source,cfg,report=self.project(root,text)
            result=self.invoke(root,cfg,report,'--apply','--rule','unsigned_literal_suffix')
            self.assertEqual(result['state'],'FIXED_POINT')
            self.assertEqual(source.read_text(),text.replace('=5u','=5').replace('=1u','=1').replace('{2u,','{2,'))

    def test_global_initializer_profile_consensus_preserves_shared_macro_spelling(self):
        text=('#ifdef ACTIVE\n#define WRAP(x) x\n#else\n#define WRAP(x) sizeof(#x)\n#endif\n'
              'unsigned table[2]={1u,WRAP(2u)};')
        data,active=self.analyze(text,['unsigned_literal_suffix'],flags=('-DACTIVE',))
        _,other=self.analyze(text,['unsigned_literal_suffix'])
        out=apply_edits(data,consensus({'active':active,'other':other})).decode()
        self.assertIn('{1,WRAP(2u)}',out)

    def invoke(self, root, cfg, report, *extra):
        with contextlib.redirect_stdout(io.StringIO()):
            main(['--project', str(root), '--config', str(cfg), '--report', str(report), *extra])
        return json.loads(report.read_text())

    def test_cli_conditional_declaration_attribute_keeps_shared_body_scope(self):
        text=('#ifdef _DEBUG\n__attribute__((noinline))\n#endif\n'
              'static void reset(int*x){(*x=1);(*x=2);}')
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source,cfg,report=self.project(root,text)
            result=self.invoke(root,cfg,report,'--apply','--rule','discarded_assignment_parentheses')
            self.assertEqual(result['state'],'FIXED_POINT')
            self.assertIn('__attribute__((noinline))\n#endif',source.read_text())
            self.assertIn('{*x=1;*x=2;}',source.read_text())
        profiles={'one':{'functions':{'f':[0,100]}},'two':{'functions':{'f':[10,100]}}}
        self.assertEqual(cleanup_composite_scope(profiles,'f',[{'edits':[[50,60,'']]}]),(0,100))
        with self.assertRaises(ValueError):
            cleanup_composite_scope(profiles,'f',[{'edits':[[0,5,'']]}])
        profiles['two']['functions']['f']=[10,101]
        with self.assertRaises(ValueError):
            cleanup_composite_scope(profiles,'f',[{'edits':[[50,60,'']]}])

    def test_cli_discarded_parentheses_preserves_macro_and_translation_unit_observers(self):
        cases = [
            ('#define LIMIT 7u\nvoid reset(unsigned*x){(*x=LIMIT);}',
             '#define LIMIT 7u\nvoid reset(unsigned*x){*x=LIMIT;}'),
            ('#include "position.h"\nvoid reset(unsigned*x){(*x=POSITION());}', None),
            ('void reset(unsigned*x){(*x=1);}unsigned g(void){return __builtin_COLUMN();}', None),
            ('void reset(unsigned*x){(*x=1);}unsigned column=__builtin_COLUMN();', None),
        ]
        for text, expected in cases:
            with self.subTest(text=text), tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp);source,cfg,report=self.project(root,text)
                source.with_name('position.h').write_text('#define POSITION() __builtin_COLUMN()\n')
                result=self.invoke(root,cfg,report,'--apply','--rule','discarded_assignment_parentheses')
                self.assertEqual(result['state'],'FIXED_POINT')
                self.assertFalse(result['frontend_errors'])
                self.assertEqual(source.read_text(), expected if expected is not None else text)

    def test_cli_fixed_point_and_second_unrelated_project(self):
        for text in ('void call(void);void f(void){(void)call();}',
                     'void take(unsigned);void other(unsigned a,unsigned b){unsigned relay;relay=a;b=relay;take(b);}'):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp);source, cfg, report = self.project(root, text)
                r = self.invoke(root, cfg, report, '--apply')
                self.assertEqual(r['state'], 'FIXED_POINT')
                self.assertNotEqual(source.read_text(), text)
                self.assertGreaterEqual(r['frontend_parses'], 2)

    def test_cli_preserves_crlf_and_utf8_byte_offsets(self):
        text = '/* multibyte: \u0438\u0433\u0440\u0430 */\r\nvoid call(void);\r\nvoid f(void)\r\n{\r\n    (void)call();\r\n}\r\n'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp);source, cfg, report = self.project(root)
            source.write_bytes(text.encode('utf-8'))
            r = self.invoke(root, cfg, report, '--apply')
            self.assertEqual(r['state'], 'FIXED_POINT')
            self.assertEqual(source.read_bytes(), text.replace('(void)call()', 'call()').encode('utf-8'))

    def test_cli_suffix_observer_groups_share_one_function_edit(self):
        text = ('void take(unsigned);unsigned f(void){take(1u);\n#ifdef _DEBUG\n'
                'take(2u);\n#endif\n take(3u);return 4u;}')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp);source, cfg, report = self.project(root, text)
            result = self.invoke(root, cfg, report, '--apply', '--rule', 'unsigned_literal_suffix')
            self.assertEqual(result['state'], 'FIXED_POINT')
            self.assertEqual(source.read_text(), text.replace('take(1u)', 'take(1)').replace('take(3u)', 'take(3)').replace('return 4u', 'return 4'))

    def test_relay_review_reports_unknown_call_observer_order(self):
        text='struct A{int x;};int next(void);int f(struct A*p){int v;v=next();if(v<p->x)return 1;return 0;}'
        _,r=self.analyze(text,['local_value_forwarding'])
        row=next(row for row in r['relay_review'] if row['variable']=='v')
        self.assertIn('unknown_call_vs_observer_order',row['reasons'])
        self.assertEqual(row['producer_kinds'],['CallExpr'])
        self.assertFalse(r['groups'])

    def test_forward_load_into_single_call_under_arithmetic_observer(self):
        prefix='struct A{int x,y;};int fetch(int,int);'
        text=prefix+'int f(struct A*p){int a,b;a=p->x;b=p->y;return fetch(a,b)-123;}'
        out,r=self.rewrite(text,['local_value_forwarding'])
        self.assertTrue(r['groups']);self.assertNotIn('a=p->x;',out);self.assertNotIn('b=p->y;',out)
        self.assertIn('return fetch((p->x),(p->y))-123;',out)
        self.assertFalse(self.analyze(out,['local_value_forwarding'])[1]['groups'])

    def test_single_loop_read_of_small_private_invariant(self):
        for definition in ('uint32 step;step=val<<8;', 'uint32 step=val<<8;'):
            text='void f(uint32 val,uint32 count){'+definition+'for(uint32 i=0;i<count;++i){consume(step);}}'
            out,r=self.rewrite(text,['local_value_forwarding'])
            self.assertTrue(r['groups']);self.assertNotIn('step',out)
            self.assertIn('consume((val<<8))',out)
            self.assertFalse(self.analyze(out,['local_value_forwarding'])[1]['groups'])

    def test_loop_invariant_rejects_mutation_escape_and_memory_dependencies(self):
        for rhs,body in [('val<<8','++val;consume(step);'),
                         ('val<<8','escape(&val);consume(step);'),
                         ('global_value','consume(step);'),
                         ('p[0]','consume(step);'),
                         ('val/3','consume(step);'),
                         ('val<<8','consume(step);consume(step);')]:
            text='uint32 global_value;void f(uint32 val,uint32*p,uint32 count){uint32 step;step='+rhs+';for(uint32 i=0;i<count;++i){'+body+'}}'
            self.assertFalse(self.analyze(text,['local_value_forwarding'])[1]['groups'],(rhs,body))

    def test_loop_invariant_preserves_shadowed_names_and_hidden_type_uses(self):
        for text in (
            'void f(uint32 val,uint32 count){uint32 step=val<<8;for(uint32 i=0;i<count;++i){uint32 val=7;consume(step+val);}}',
            'void f(uint32 val,uint32 count){uint16 step=val;for(uint32 i=0;i<count;++i){typedef unsigned int uint16;consume(step);}}',
            'void f(uint32 val,uint32 count){uint32 step=val<<8;uint32 a[step];for(uint32 i=0;i<count;++i){consume(step);}}',
            'void f(uint32 val,uint32 count){uint32 step=val<<8;for(uint32 i=0;i<count;++i){consume(sizeof(step));}}',
            'void f(uint32 val,uint32 count){uint32 step=val<<8;\n#define val 7\nfor(uint32 i=0;i<count;++i){consume(step);}}'):
            out,_=self.rewrite(text,['local_value_forwarding'])
            self.assertIn('step=',out,text)

    def test_loop_invariant_preserves_macro_history_and_reaching_definitions(self):
        text=('#define val 7\n#pragma push_macro("val")\n#undef val\n'
              'void f(uint32 val,uint32 count){uint32 step=val<<8;'
              '_Pragma("pop_macro(\\\"val\\\")") for(uint32 i=0;i<count;++i){consume(step);}}')
        self.assertFalse(self.analyze(text,['local_value_forwarding'])[1]['groups'])

    def test_loop_invariant_preserves_dependency_and_type_visibility(self):
        for text in (
            'void f(uint32 count){uint32 step;{uint32 val=7;step=val<<8;}for(uint32 i=0;i<count;++i){consume(step);}}',
            'typedef unsigned short WORD;void f(uint32 val,uint32 count){uint32 step;{typedef unsigned char WORD;step=(WORD)val;}for(uint32 i=0;i<count;++i){consume(step);}}',
            'uint32 val;void f(uint32 count){uint32 step;goto setup;again:for(uint32 i=0;i<count;++i){consume(step);}return;setup:;uint32 val=7;step=val<<8;goto again;}'):
            out,_=self.rewrite(text,['local_value_forwarding'])
            self.assertIn('step;',out,text)

    def test_loop_dependency_writes_before_capture_and_after_loop_are_allowed(self):
        for text in (
            'void f(uint32 val,uint32 count){val+=3;uint32 step=val<<8;for(uint32 i=0;i<count;++i){consume(step);}val=0;}',
            'void f(uint32 flag,uint32 count){uint32 val;if(flag)val=3;else val=7;uint32 step=val<<8;for(uint32 i=0;i<count;++i){consume(step);}val=0;}',
            'void f(uint32 val,uint32 count){uint32 step;for(uint32 i=0;i<count;++i){step=val<<8;for(uint32 j=0;j<3;++j){consume(step);}++val;}}'):
            out,r=self.rewrite(text,['local_value_forwarding'])
            self.assertTrue(r['groups'],text);self.assertNotIn('step',out)

    def test_loop_dependency_must_be_defined_on_every_path(self):
        for initial in ('uint32 val;', 'uint32 val;if(flag)val=3;'):
            text='void f(uint32 flag,uint32 count){'+initial+'uint32 step=val<<8;for(uint32 i=0;i<count;++i){consume(step);}}'
            out,_=self.rewrite(text,['local_value_forwarding'])
            self.assertIn('step=',out)

    def test_loop_header_values_and_temporary_updates_are_not_discarded(self):
        for body in ('uint32 step;for(;step=val<<8;--count){consume(step);}',
                     'uint32 step;for(step=val<<8;count--;){consume(step);}',
                     'uint32 step=val<<8;for(uint32 i=0;i<count;++i){++step;}',
                     'uint32 step=val<<8;for(uint32 i=0;i<count;++i){step+=3;}'):
            text='void f(uint32 val,uint32 count){'+body+'}'
            self.assertFalse(self.analyze(text,['local_value_forwarding'])[1]['groups'],body)

    def test_implicit_cleanup_and_returns_twice_effects_block_invariant_forwarding(self):
        for body in (
            'uint32 step __attribute__((cleanup(clean)));step=val<<8;for(uint32 i=0;i<count;++i){consume(step);}',
            'uint32 dep __attribute__((cleanup(clean)))=val;uint32 step=dep<<8;for(uint32 i=0;i<count;++i){consume(step);}',
            'uint32 step=val<<8;checkpoint();for(uint32 i=0;i<count;++i){consume(step);}'):
            text='void clean(uint32*);int checkpoint(void)__attribute__((returns_twice));void f(uint32 val,uint32 count){'+body+'}'
            out,_=self.rewrite(text,['local_value_forwarding'])
            self.assertIn('step',out,body)
        text='void f(uint32 val,uint32 count){uint32 step;if(val)goto enter;step=val<<8;enter:for(uint32 i=0;i<count;++i){consume(step);}}'
        self.assertFalse(self.analyze(text,['local_value_forwarding'])[1]['groups'])

    def test_loop_invariant_preserves_narrowing_and_iteration_events(self):
        sdk=Path(__file__).resolve().parents[1]
        node=next((sdk/'emsdk/node').glob('*/node.exe'),None)
        if node is None:self.skipTest('Bundled Node unavailable')
        prefix='typedef unsigned int uint32;typedef unsigned short uint16;void tick(void);'
        body='uint32 f(uint32 val,uint32 count){uint16 step=(uint16)(val<<3);uint32 total=0;for(uint32 i=0;i<count;++i){tick();total+=step;}return total;}'
        cleaned,result=self.rewrite(prefix+body,['local_value_forwarding'])
        self.assertTrue(result['groups']);self.assertNotIn('step',cleaned)
        source=(prefix+body.replace('uint32 f(', 'uint32 old_body(')
                +cleaned[len(prefix):].replace('uint32 f(', 'uint32 new_body(')
                +'static uint32 events;void tick(void){++events;}'
                'uint32 original(uint32 v,uint32 c){events=0;return old_body(v,c);}'
                'uint32 transformed(uint32 v,uint32 c){events=0;return new_body(v,c);}'
                'uint32 trace(void){return events;}')
        with tempfile.TemporaryDirectory(prefix='loop-invariant-') as tmp:
            path=Path(tmp)/'case.c';path.write_text(source);wasm=path.with_suffix('.wasm')
            built=subprocess.run([str(self.clang),'--target=wasm32','-O0','-nostdlib','-Wl,--no-entry',
                                  '-Wl,--export=original','-Wl,--export=transformed','-Wl,--export=trace',str(path),'-o',str(wasm)],capture_output=True)
            self.assertEqual(built.returncode,0,built.stderr.decode(errors='replace'))
            js=('WebAssembly.instantiate(require("fs").readFileSync(process.argv[1])).then(({instance:{exports:e}})=>{'
                'for(const v of [0,1,8191,8192,65535,0x7fffffff,0x80000000,0xffffffff])for(let c=0;c<32;c++){'
                'let a=e.original(v,c),t=e.trace(),b=e.transformed(v,c);if(a!==b||t!==e.trace())throw Error("narrowing/events");}});')
            executed=subprocess.run([str(node),'-e',js,str(wasm)],capture_output=True)
            self.assertEqual(executed.returncode,0,executed.stderr.decode(errors='replace'))
    def test_call_argument_forwarding_rejects_reordering_and_effectful_arguments(self):
        prefix='struct A{int x,y;};int fetch(int,int);int inner(int);'
        for expression in ('a+fetch(1,2)', 'fetch(a,++p->x)', 'fetch(a,p->x=2)', 'fetch(inner(a),2)'):
            text=prefix+'int f(struct A*p){int a;a=p->x;return '+expression+';}'
            self.assertFalse(self.analyze(text,['local_value_forwarding'])[1]['groups'],expression)

    def test_nested_call_observer_preserves_reads_before_callee_mutation(self):
        sdk=Path(__file__).resolve().parents[1]
        node=next((sdk/'emsdk/node').glob('*/node.exe'),None)
        if node is None:self.skipTest('Bundled Node unavailable')
        prefix='struct A{int x,y;};int fetch(int,int);'
        body='int f(struct A*p){int a,b;a=p->x;b=p->y;return fetch(a,b)-123;}'
        cleaned,result=self.rewrite(prefix+body,['local_value_forwarding'])
        self.assertTrue(result['groups'])
        source=(prefix+body.replace('int f(', 'int old_body(')
                +cleaned[len(prefix):].replace('int f(', 'int new_body(')
                +'static struct A row;static int calls;'
                'int fetch(int a,int b){row.x+=5;row.y-=9;++calls;return a*17+b*3;}'
                'int original(int x,int y){row.x=x;row.y=y;calls=0;return old_body(&row);}'
                'int transformed(int x,int y){row.x=x;row.y=y;calls=0;return new_body(&row);}'
                'int state_x(void){return row.x;}int state_y(void){return row.y;}int events(void){return calls;}')
        with tempfile.TemporaryDirectory(prefix='call-observer-') as tmp:
            path=Path(tmp)/'case.c';path.write_text(source);wasm=path.with_suffix('.wasm')
            exports=['original','transformed','state_x','state_y','events']
            built=subprocess.run([str(self.clang),'--target=wasm32','-O0','-nostdlib','-Wl,--no-entry',
                                  *['-Wl,--export='+n for n in exports],str(path),'-o',str(wasm)],capture_output=True)
            self.assertEqual(built.returncode,0,built.stderr.decode(errors='replace'))
            js=('WebAssembly.instantiate(require("fs").readFileSync(process.argv[1])).then(({instance:{exports:e}})=>{'
                'for(let x=-31;x<=31;x++)for(let y=-17;y<=17;y++){let results=[];'
                'for(const n of ["original","transformed"])results.push([e[n](x,y),e.state_x(),e.state_y(),e.events()]);'
                'if(JSON.stringify(results[0])!==JSON.stringify(results[1]))throw Error("call/read order");}});')
            executed=subprocess.run([str(node),'-e',js,str(wasm)],capture_output=True)
            self.assertEqual(executed.returncode,0,executed.stderr.decode(errors='replace'))

    def test_loop_cfg_forwarding_executes_with_mutable_inputs_and_branch_initialization(self):
        sdk=Path(__file__).resolve().parents[1]
        node=next((sdk/'emsdk/node').glob('*/node.exe'),None)
        if node is None:self.skipTest('Bundled Node unavailable')
        prefix='typedef unsigned int uint32;typedef unsigned short uint16;void tick(void);'
        bodies=[
            'uint32 f(uint32 val,uint32 count,uint32 flag){uint32 amount;if(flag)amount=val+7;else amount=val+13;uint16 step=(uint16)(amount<<3);uint32 total=0;for(uint32 i=0;i<count;++i){tick();total+=step;}amount=0;return total;}',
            'uint32 f(uint32 val,uint32 count,uint32 flag){uint16 step;uint32 total=0;for(uint32 i=0;i<count;++i){step=(uint16)(val<<3);for(uint32 j=0;j<3;++j){tick();total+=step;}val+=flag+1;}return total;}']
        for body in bodies:
            cleaned,result=self.rewrite(prefix+body,['local_value_forwarding'])
            self.assertTrue(result['groups']);self.assertNotIn('step',cleaned)
            source=(prefix+body.replace('uint32 f(', 'uint32 old_body(')
                    +cleaned[len(prefix):].replace('uint32 f(', 'uint32 new_body(')
                    +'static uint32 events;void tick(void){++events;}'
                    'uint32 original(uint32 v,uint32 c,uint32 f){events=0;return old_body(v,c,f);}'
                    'uint32 transformed(uint32 v,uint32 c,uint32 f){events=0;return new_body(v,c,f);}'
                    'uint32 trace(void){return events;}')
            with tempfile.TemporaryDirectory(prefix='loop-cfg-') as tmp:
                path=Path(tmp)/'case.c';path.write_text(source);wasm=path.with_suffix('.wasm')
                built=subprocess.run([str(self.clang),'--target=wasm32','-O0','-nostdlib','-Wl,--no-entry',
                                      '-Wl,--export=original','-Wl,--export=transformed','-Wl,--export=trace',str(path),'-o',str(wasm)],capture_output=True)
                self.assertEqual(built.returncode,0,built.stderr.decode(errors='replace'))
                js=('WebAssembly.instantiate(require("fs").readFileSync(process.argv[1])).then(({instance:{exports:e}})=>{'
                    'for(const v of [0,1,8191,8192,65535,0x7fffffff,0x80000000,0xffffffff])for(let c=0;c<16;c++)for(let f=0;f<4;f++){'
                    'let a=e.original(v,c,f),t=e.trace(),b=e.transformed(v,c,f);if(a!==b||t!==e.trace())throw Error("CFG/narrowing/events");}});')
                executed=subprocess.run([str(node),'-e',js,str(wasm)],capture_output=True)
                self.assertEqual(executed.returncode,0,executed.stderr.decode(errors='replace'))

    def test_cli_saved_relay_review_needs_no_config_or_frontend(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source,cfg,report=self.project(root)
            report.write_text(json.dumps(dict(enabled_rules=['unsigned_literal_suffix'],relay_review=[])))
            output=io.StringIO()
            with patch('refactor_c_cleanup.cached_frontend',side_effect=AssertionError('unexpected frontend')):
                with contextlib.redirect_stdout(output):
                    main(['--project',str(root),'--review-report',str(report),'--limit','2'])
            result=json.loads(output.getvalue())
            self.assertFalse(result['available']);self.assertIsNone(result['candidates'])

    def test_controlled_discard_statement_contexts(self):
        text = 'void f(uint32 x){if(x)(void)call();else (void)call();while(x--)(void)call();do (void)call();while(x);for(;x;--x)(void)call();}'
        out, r = self.rewrite(text, ['discard_void_call'])
        self.assertNotIn('(void)', out)
        self.assertIn('else call()', out)
        out,_=self.rewrite('void f(void){if((void)call(),1)consume(1);}', ['discard_void_call'])
        self.assertIn('if(call(),1)',out)

    def test_vector_component_copy_uses_pinned_alias(self):
        layout = self.vector_layout(); layout['cleanup_layout']['array_views'] = {'M':{'t':{'member':'translation','vector':'V'}}}
        layout['cleanup_layout']['disjoint'] = [[['A','pos.v'],['A','matrix.t']]]
        text = 'typedef union V{struct{int x,y,z;};int v[3];}V;typedef union M{int t[3];V translation;}M;struct A{V pos;M matrix;};void f(struct A*a){a->matrix.t[0]=a->pos.x;a->matrix.t[1]=a->pos.y;a->matrix.t[2]=a->pos.z;}'
        out, _ = self.rewrite(text, ['vector_component_copy'], extra=layout)
        self.assertIn('a->matrix.translation = a->pos;', out)

    def test_vector_component_copy_does_not_invoke_cpp_assignment(self):
        layout = {'cleanup_layout':{'vectors':{'V':{'components':['x','y','z'],'arrays':['v']}}}}
        text = 'struct V{int x,y,z;V&operator=(const V&);};void f(V*a){a->x=a->x;a->y=a->y;a->z=a->z;}'
        self.assertFalse(self.analyze(text, ['vector_component_copy'], cpp=True, extra=layout)[1]['groups'])

    def test_forward_cpp_call_keeps_lvalue_and_reference_identity(self):
        text = 'void target(uint32&);void target(uint32&&);void f(uint32 x){uint32 temp;temp=x;target(temp);}'
        self.assertFalse(self.analyze(text, ['local_value_forwarding'], cpp=True)[1]['groups'])

    def test_vector_component_copy_never_copies_an_unmentioned_fourth_lane(self):
        layout = {'cleanup_layout':{'vectors':{'V':{'components':['x','y','z','w'],'arrays':['v']}}}}
        text = 'typedef union V{struct{int x,y,z,w;};int v[4];}V;void f(V*a){a->x=a->x;a->y=a->y;a->z=a->z;}'
        self.assertFalse(self.analyze(text, ['vector_component_copy'], extra=layout)[1]['groups'])

    def test_vector_component_copy_rejects_unknown_overlap_or_conversion(self):
        prefix = 'typedef union V{struct{int x,y,z;};int v[3];}V;'
        for body in ['a->x=b->x;a->y=b->y;a->z=b->z;',
                     'a->x=(uint16)b->x;a->y=b->y;a->z=b->z;',
                     'a->x=b->x;consume(1);a->y=b->y;a->z=b->z;']:
            self.assertFalse(self.analyze(prefix+'void f(V*a,V*b){'+body+'}', ['vector_component_copy'], extra=self.vector_layout())[1]['groups'])

    def test_forward_component_snapshot_set_and_shared_declaration(self):
        text = 'typedef union V{struct{int x,y,z;};int v[3];}V;struct A{V pos;int t[3];};void f(struct A*a){uint32 x,y,z,keep;x=a->pos.x;y=a->pos.y;z=a->pos.z;a->t[0]=x;a->t[1]=y;a->t[2]=z;keep=1;consume(keep);}'
        out, result = self.rewrite(text, ['local_value_forwarding'], extra=self.vector_layout())
        self.assertIn('a->t[0]=(uint32)(a->pos.x)', out)
        self.assertIn('a->t[1]=(uint32)(a->pos.y)', out)
        self.assertIn('a->t[2]=(uint32)(a->pos.z)', out)
        self.assertNotIn('uint32 x', out)
        self.assertEqual(len(result['groups']), 1)

    def test_forward_vector_products_preserve_signed_shift_and_truncation(self):
        text = 'typedef union V{struct{int x,y,z;};int v[3];}V;void f(V*p){int product_y,product_z;product_y=(uint32)p->y*3968;product_z=(uint32)p->z*3968;p->y=product_y>>12;p->z=product_z>>12;}'
        out, result = self.rewrite(text, ['local_value_forwarding'], extra=self.vector_layout())
        self.assertIn('p->y=(int)((uint32)p->y*3968)>>12', out)
        self.assertIn('p->z=(int)((uint32)p->z*3968)>>12', out)
        self.assertNotIn('product_', out)
        self.assertEqual(len(result['groups']), 1)

    def test_forward_vector_single_component_across_other_lane(self):
        text = 'typedef union V{struct{int x,y,z;};int v[3];}V;void f(V*p){uint32 z;z=p->z;p->y+=1;p->z=z+1;}'
        out, _ = self.rewrite(text, ['local_value_forwarding'], extra=self.vector_layout())
        self.assertNotIn('uint32 z', out)
        self.assertIn('p->y+=1', out)
        text = text.replace('p->y+=1','p->y=p->y+1')
        out, _ = self.rewrite(text, ['local_value_forwarding'], extra=self.vector_layout())
        self.assertNotIn('uint32 z', out)
        self.assertIn('p->z=(uint32)(p->z)+1', out)

    def test_forward_array_view_snapshots_across_disjoint_velocity(self):
        layout = self.vector_layout()
        layout['cleanup_layout']['array_views'] = {'M':{'t':{'member':'translation','vector':'V'}}}
        layout['cleanup_layout']['disjoint'] = [[['A','matrix.t'],['P','velocity.v']]]
        text = ('typedef union V{struct{int x,y,z;};int v[3];}V;'
                'typedef union M{int t[3];V translation;}M;struct A{M matrix;};struct P{struct A object;V velocity;};'
                'uint32 sample(uint32,uint32);void f(struct A*a){struct P*p=(struct P*)a;uint32 x,z;'
                'z=a->matrix.t[2];a->matrix.t[1]+=p->velocity.y;a->matrix.t[2]=z+(uint32)p->velocity.z;'
                'x=a->matrix.t[0];z=a->matrix.t[2];p->velocity.y+=90;sample(x,z);}')
        out, result = self.rewrite(text, ['local_value_forwarding'], extra=layout)
        self.assertNotIn('uint32 x', out)
        self.assertNotIn('=z+', out)
        self.assertIn('sample((uint32)(a->matrix.t[0]),(uint32)(a->matrix.t[2]))', out)
        self.assertEqual(len(result['groups']), 1)
        _, again = self.analyze(out, ['local_value_forwarding'], extra=layout)
        self.assertFalse(again['groups'])
        unpinned = self.vector_layout()
        unpinned['cleanup_layout']['array_views'] = layout['cleanup_layout']['array_views']
        partial, _ = self.rewrite(text, ['local_value_forwarding'], extra=unpinned)
        # the unchanged first-member alias proves these distinct outer struct fields without a pin
        self.assertNotIn('uint32 x,z;', partial)
        self.assertIn('sample((uint32)(a->matrix.t[0]),(uint32)(a->matrix.t[2]))', partial)

    def test_forward_array_views_reject_same_lane_unknown_alias_and_effects(self):
        layout = self.vector_layout()
        layout['cleanup_layout']['array_views'] = {'M':{'t':{'member':'translation','vector':'V'}}}
        prefix = 'typedef union V{struct{int x,y,z;};int v[3];}V;typedef union M{int t[3];V translation;}M;'
        for barrier in ('p->t[2]+=1;', 'p->translation.z+=1;', 'q->t[1]+=1;', 'p->t[i]+=1;', 'p->t[1]+=call();', 'consume(1);'):
            text = prefix + 'void f(M*p,M*q,int i){uint32 z;z=p->t[2];'+barrier+'p->t[2]=z+1;}'
            self.assertFalse(self.analyze(text, ['local_value_forwarding'], extra=layout)[1]['groups'])
        text = prefix + 'void f(volatile M*p){uint32 z;z=p->t[2];p->t[1]+=1;p->t[2]=z+1;}'
        self.assertFalse(self.analyze(text, ['local_value_forwarding'], extra=layout)[1]['groups'])

    def test_forward_nested_array_components_and_reused_value_versions(self):
        layout = self.vector_layout()
        layout['cleanup_layout']['disjoint'] = [[['A','basis'],['A','velocity.v']],
                                                [['M','t'],['A','pos.v']]]
        text = ('typedef union V{struct{int x,y,z;};int v[3];}V;'
                'typedef struct M{int t[3];}M;struct A{short basis[3][3];V pos,velocity;};'
                'void f(const M*m,struct A*a){uint32 y,z;'
                'y=m->t[1];z=m->t[2];a->pos.x=m->t[0];a->pos.y=y;a->pos.z=z;'
                'y=a->basis[1][2];a->velocity.x=(uint32)a->basis[0][2]<<1;'
                'a->velocity.y=y<<1;a->velocity.z=(uint32)a->basis[2][2]<<1;}')
        out,_ = self.rewrite(text, ['local_value_forwarding'], extra=layout)
        self.assertNotIn('uint32 y',out)
        self.assertNotIn('=y',out)
        self.assertNotIn('=z',out)
        self.assertIn('a->velocity.y=(uint32)(a->basis[1][2])<<1',out)
        unpinned=self.vector_layout()
        partial,_=self.rewrite(text,['local_value_forwarding'],extra=unpinned)
        self.assertIn('a->pos.y=y',partial)  # unrelated pointer receivers still need their alias contract
        self.assertIn('a->velocity.y=(uint32)(a->basis[1][2])<<1',partial)

    def test_identical_prvalue_cast_needs_no_signed_product_range(self):
        text = 'struct P{short basis;int speed,velocity;};void f(struct P*p){p->velocity=5-(int)(p->basis*p->speed)/32;}'
        out, result = self.rewrite(text, ['numeric_casts'])
        self.assertTrue(result['groups'])
        self.assertNotIn('(int)', out)
        for unsafe in (text.replace('int speed,velocity','uint32 speed;int velocity'),
                       'int f(uint32 x){return (int)x/32;}',
                       'int f(volatile int x){return (int)(x*3);}'):
            self.assertFalse(self.analyze(unsafe, ['numeric_casts'])[1]['groups'])

    def test_forward_product_across_struct_fields_and_initial_member_alias(self):
        prefix = ('struct Base{int state,flags;short basis[3][3];};'
                  'struct Rigid{struct Base base;int velocity;};'
                  'struct Derived{struct Rigid rigid;void*curve;int speed;};')
        body = ('void f(struct Base*b){struct Derived*d=(struct Derived*)b;int value,flags;'
                'value=b->basis[0][2]*d->speed;flags=b->flags;'
                'd->curve=0;b->state=-1;b->flags=flags&255;d->rigid.velocity=value/32;}')
        out, _ = self.rewrite(prefix+body, ['local_value_forwarding'])
        self.assertNotIn('value', out)
        self.assertIn('b->basis[0][2]*d->speed', out)
        for changed in ('d->speed=0;', 'b->basis[0][2]=0;', 'consume(1);'):
            unsafe = (prefix+body).replace('d->curve=0;', changed)
            out, _ = self.rewrite(unsafe, ['local_value_forwarding'])
            if changed == 'consume(1);':self.assertIn('value=', out)
            else:
                self.assertNotIn('value=',out)
                self.assertLess(out.index('d->rigid.velocity ='),out.index(changed))
        rebound = (prefix+body).replace('int value,flags;', 'int value,flags;b=0;')
        out, _ = self.rewrite(rebound, ['local_value_forwarding'])
        self.assertIn('value=', out)
        for altered in (prefix.replace('struct Base{','union Base{').replace('struct Base base','union Base base'),
                        prefix.replace('struct Rigid rigid;','int pad;struct Rigid rigid;')):
            source = altered + body.replace('struct Base*b','union Base*b') if 'union Base{' in altered else altered+body
            out, _ = self.rewrite(source, ['local_value_forwarding'])
            if 'union Base{' in altered:
                self.assertNotIn('value=',out)
                self.assertLess(out.index('d->rigid.velocity ='),out.index('b->state=-1'))
            else:self.assertIn('value=', out)

    def test_numeric_casts_keep_variable_comparisons_warning_free(self):
        for text in ('int f(uint32 height,int maximum){return ((height+5)&2047)<(uint32)maximum;}',
                     'int f(uint32 count,uint16 maximum){return count<(uint32)(short)maximum;}',
                     'int f(uint32 left,int right){return (left>>1)<(uint32)right;}'):
            self.assertFalse(self.analyze(text,['numeric_casts'],extra={'twos_complement':True})[1]['groups'])
        text='int f(uint32 value){return value<(uint32)20;}'
        out,_=self.rewrite(text,['numeric_casts'])
        self.assertNotIn('(uint32)20',out)

    def test_forward_nested_array_rejects_source_stores_calls_and_index_changes(self):
        layout=self.vector_layout()
        layout['cleanup_layout']['disjoint']=[[['A','basis'],['A','velocity.v']]]
        prefix='typedef union V{struct{int x,y,z;};int v[3];}V;struct A{short basis[3][3];V velocity;};'
        for barrier in ('a->basis[1][2]=7;', 'consume(1);', 'i=2;'):
            text=prefix+'void f(struct A*a,int i){uint32 temp;temp=a->basis[i][2];'+barrier+'a->velocity.y=temp<<1;}'
            out,result=self.rewrite(text,['local_value_forwarding'],extra=layout)
            if barrier == 'consume(1);':self.assertFalse(result['groups'])
            else:
                self.assertNotIn('uint32 temp',out)
                self.assertLess(out.index('a->velocity.y ='),out.index(barrier))
        pointer_rows=prefix.replace('short basis[3][3]','short *basis[3]')
        text=pointer_rows+'void f(struct A*a){uint32 temp;temp=a->basis[1][2];a->velocity.x=7;a->velocity.y=temp<<1;}'
        out,_=self.rewrite(text,['local_value_forwarding'],extra=layout)
        self.assertLess(out.index('a->velocity.y ='),out.index('a->velocity.x=7'))

    def test_forward_reused_pair_into_local_vector_members(self):
        text = ('typedef union V{struct{int x,y,z;};int v[3];}V;'
                'void use(int*);void f(V*a,V*b){uint32 first,second,keep;V out;'
                'first=a->v[0];second=b->v[0];out.v[0]=(first-second)<<1;'
                'first=a->v[1];second=b->v[1];out.v[1]=first-second;'
                'first=a->v[2];second=b->v[2];out.v[2]=(first-second)<<1;'
                'keep=call();use(out.v);consume(keep);}')
        out, result = self.rewrite(text, ['local_value_forwarding'], extra=self.vector_layout())
        self.assertNotIn('first', out)
        self.assertNotIn('second', out)
        self.assertIn('out.v[0]=((uint32)(a->v[0])-(uint32)(b->v[0]))<<1', out)
        self.assertIn('out.v[1]=(uint32)(a->v[1])-(uint32)(b->v[1])', out)
        self.assertIn('uint32 keep;', out)
        self.assertEqual(len(result['groups']), 1)

    def test_forward_local_record_destination_retains_observers_and_volatile(self):
        prefix = 'typedef union V{struct{int x,y,z;};int v[3];}V;'
        for middle in ('consume(1);', 'a->x=1;'):
            text = prefix+'void f(V*a){V out;uint32 temp;temp=a->x;'+middle+'out.v[0]=temp;consume(out.v[0]);}'
            out,result=self.rewrite(text,['local_value_forwarding'],extra=self.vector_layout())
            if middle=='consume(1);':self.assertFalse(result['groups'])
            else:self.assertLess(out.index('out.v[0] ='),out.index(middle))
        text = prefix+'void f(V*a){volatile V out;uint32 temp;temp=a->x;out.v[0]=temp;}'
        self.assertFalse(self.analyze(text, ['local_value_forwarding'], extra=self.vector_layout())[1]['groups'])

    def test_named_vector_components_constant_reads_writes_and_dynamic_loop(self):
        text = ('typedef union V{struct{int x,y,z;};int v[3];}V;'
                'void f(V*p){V local;local.v[0]=p->v[1];local.v[2]+=p->v[0];++local.v[1];'
                'for(int i=0;i<3;++i){p->v[i]=local.v[i];}consume(local.v[0]);}')
        out, result = self.rewrite(text, ['vector_named_components'], extra=self.vector_layout())
        self.assertIn('local.x=p->y', out)
        self.assertIn('local.z+=p->x', out)
        self.assertIn('++local.y', out)
        self.assertIn('p->v[i]=local.v[i]', out)
        self.assertIn('consume(local.x)', out)
        _, again = self.analyze(out, ['vector_named_components'], extra=self.vector_layout())
        self.assertFalse(again['groups'])

    def test_named_vector_components_matrix_view_and_unsigned_view(self):
        layout = self.vector_layout()
        layout['cleanup_layout']['vectors']['V']['arrays'].append('u')
        layout['cleanup_layout']['array_views'] = {'M':{'t':{'member':'translation','vector':'V'}}}
        text = ('typedef union V{struct{int x,y,z;};int v[3];uint32 u[3];}V;'
                'typedef union M{int t[3];V translation;}M;void f(M*p){'
                'p->t[0]=p->t[2];consume(p->translation.u[0]);}')
        out, _ = self.rewrite(text, ['vector_named_components'], extra=layout)
        self.assertIn('p->translation.x=p->translation.z', out)
        self.assertIn('p->translation.u[0]', out)

    def test_named_vector_components_retains_address_type_and_unknown_domains(self):
        prefix = 'typedef union V{struct{int x,y,z;};int v[3];}V;'
        for suffix in ('int*f(V*p){return &p->v[0]+1;}',
                       'void f(V*p){consume(sizeof(p->v[0]));}',
                       'void f(volatile V*p){consume(p->v[0]);}',
                       'void f(int*p){consume(p[0]);}',
                       '\n#define AXIS 0\nvoid f(V*p){consume(p->v[AXIS]);}'):
            self.assertFalse(self.analyze(prefix+suffix, ['vector_named_components'], extra=self.vector_layout())[1]['groups'])
        self.assertFalse(self.analyze(prefix+'void f(V*p){consume(p->v[0]);}', ['vector_named_components'], cpp=True, extra=self.vector_layout())[1]['groups'])

    def test_forward_individual_versions_without_erasing_other_live_values(self):
        text = 'struct P{uint32 x,y;};void f(struct P*p){uint32 temp;temp=p->x;p->y=temp;temp=p->x;consume(temp);consume(temp);}'
        out, _ = self.rewrite(text, ['local_value_forwarding'])
        self.assertIn('uint32 temp;', out)
        self.assertEqual(out.count('temp=p->x;'), 1)
        self.assertIn('p->y=(p->x);', out)
        self.assertEqual(out.count('consume(temp)'), 2)

    def test_forward_value_flow_models_switch_fallthrough_and_loop_exits(self):
        for text in (
            'struct P{uint32 x,y;};void f(struct P*p,uint32 c){uint32 t;while(c){t=p->x;p->y=t;if(c)break;t=1;}consume(t);}',
            'struct P{uint32 x,y;};void f(struct P*p,uint32 c){uint32 t;do{t=p->x;p->y=t;if(c)continue;t=1;}while(c);consume(t);}',
            'struct P{uint32 x,y;};void f(struct P*p,uint32 c){uint32 t;switch(c){case 0:t=p->x;p->y=t;case 1:consume(t);break;default:return;}}'):
            self.assertFalse(self.analyze(text, ['local_value_forwarding'])[1]['groups'])
        text = 'struct P{uint32 x,y;};void f(struct P*p,uint32 c){uint32 t;switch(c){case 0:t=p->x;p->y=t;break;case 1:t=p->y;p->x=t;return;default:return;}}'
        out, _ = self.rewrite(text, ['local_value_forwarding'])
        self.assertNotIn('uint32 t', out)

    def test_forward_value_flow_retains_cpp_reference_and_capture_identity(self):
        for text in (
            'struct P{uint32 x,y;};void f(P*p){uint32 t;uint32&r=t;t=p->x;p->y=t;consume(r);}',
            'struct P{uint32 x,y;};void expose(uint32&);void f(P*p){uint32 t;expose(t);t=p->x;p->y=t;}'):
            self.assertFalse(self.analyze(text, ['local_value_forwarding'], cpp=True)[1]['groups'])

    def test_forward_fresh_record_copy_pair_and_pure_call_arguments(self):
        layout = self.vector_layout()
        layout['allocation_contracts'] = {'make':{'fresh_or_null':True}}
        text = ('typedef union V{struct{int x,y,z;};int v[3];}V;struct P{V pos;};struct P*make(void);'
                'void use(uint32,uint32,uint32);void f(struct P*source){struct P*dest;uint32 a,b;'
                'dest=make();a=source->pos.y;b=source->pos.z;dest->pos.x=source->pos.x;dest->pos.y=a;dest->pos.z=b;'
                'a=source->pos.x;b=source->pos.z;use(a,b,3<<7);}')
        out, _ = self.rewrite(text, ['local_value_forwarding'], extra=layout)
        self.assertNotIn('uint32 a', out)
        self.assertIn('use((uint32)(source->pos.x),(uint32)(source->pos.z),3<<7)', out)
        bad = text.replace('dest=make();', 'dest=make();dest=source;')
        out, _ = self.rewrite(bad, ['local_value_forwarding'], extra=layout)
        self.assertIn('uint32 a', out)

    def test_forward_raw_sdk_array_lanes_need_no_named_vector_alias(self):
        text = 'struct M{int t[3];};void f(struct M*p){uint32 temp;temp=p->t[2];p->t[1]+=1;p->t[2]=temp+1;}'
        out, _ = self.rewrite(text, ['local_value_forwarding'])
        self.assertNotIn('uint32 temp', out)
        bad = text.replace('p->t[1]+=1', 'p->t[2]+=1')
        self.assertFalse(self.analyze(bad, ['local_value_forwarding'])[1]['groups'])

    def test_signed_vector_arithmetic_requires_explicit_nonoverflow_domain(self):
        layout = self.vector_layout()
        layout['twos_complement'] = True
        layout['cleanup_layout']['signed_arithmetic'] = {'no_overflow':True,'vectors':['V'],'arrays':[['M','t']]}
        text = ('typedef union V{struct{int x,y,z;};int v[3];}V;struct M{short m[3][3];int t[3];};'
                'void f(V*p,V*q,struct M*m){p->x=-(uint32)q->x;p->y=(uint32)p->y-(uint32)q->y;'
                'm->t[0]=(uint32)m->t[0]+(uint32)q->x;p->z=(uint32)p->z+56;m->t[1]=(uint32)q->y;}')
        out, result = self.rewrite(text, ['signed_vector_arithmetic'], extra=layout)
        self.assertIn('p->x=-q->x', out)
        self.assertIn('p->y=p->y - q->y', out)
        self.assertIn('m->t[0]=m->t[0] + q->x', out)
        self.assertIn('p->z=p->z + 56', out)
        self.assertIn('m->t[1]=q->y', out)
        self.assertNotIn('(uint32)', out)
        layout['cleanup_layout']['signed_arithmetic']['no_overflow'] = False
        self.assertFalse(self.analyze(text, ['signed_vector_arithmetic'], extra=layout)[1]['groups'])

    def test_signed_vector_arithmetic_retains_wrap_masks_shifts_calls_and_unknown_fields(self):
        layout = self.vector_layout()
        layout['twos_complement'] = True
        layout['cleanup_layout']['signed_arithmetic'] = {'no_overflow':True,'vectors':['V']}
        prefix = 'typedef union V{struct{int x,y,z;};int v[3];uint32 u[3];}V;'
        for statement in ('p->x=((uint32)q->x<<1)&255;', 'p->x=(uint32)q->x&255;', 'p->x=(uint32)q->u[0]+1;',
                          'p->x=(uint32)call()+1;', 'wide=(uint32)q->x+1;'):
            text = prefix+'void f(V*p,V*q){uint32 out;unsigned long long wide;'+statement+'}'
            self.assertFalse(self.analyze(text, ['signed_vector_arithmetic'], extra=layout)[1]['groups'])

    def test_signed_vector_scalar_adjustments_and_result_roundtrips(self):
        layout = self.vector_layout();layout['twos_complement'] = True
        layout['cleanup_layout']['signed_arithmetic'] = {'no_overflow':True,'vectors':['V']}
        text = ('typedef union V{struct{int x,y,z;};int v[3];}V;'
                'void f(V*p,V*q,int delta,short small,int*adjust){'
                'p->x=(uint32)q->x+delta;p->y=small-(uint32)q->y;'
                'p->z=(int)((uint32)q->z-(uint32)delta);'
                'p->x=(uint32)q->x+adjust[1];p->y=(uint32)q->y+-7;}')
        out,_ = self.rewrite(text,['signed_vector_arithmetic'],extra=layout)
        self.assertIn('p->x=q->x + delta',out)
        self.assertIn('p->y=small - q->y',out)
        self.assertIn('p->z=(q->z - delta)',out)
        self.assertIn('p->x=q->x + adjust[1]',out)
        self.assertIn('p->y=q->y + -7',out)
        self.assertNotIn('(uint32)',out)

    def test_signed_vector_scalar_adjustments_keep_unknown_or_observed_domains(self):
        layout = self.vector_layout();layout['twos_complement'] = True
        layout['cleanup_layout']['signed_arithmetic'] = {'no_overflow':True,'vectors':['V']}
        prefix = 'typedef union V{struct{int x,y,z;};int v[3];}V;'
        for expression in ('p->x=(uint32)q->x+word;', 'p->x=(uint32)q->x+wide;',
                           'p->x=(uint32)q->x+*live;', 'p->x=(uint32)q->x+adjust[index++];',
                           'p->x=(uint32)q->x+call();', 'p->x=((uint32)q->x+delta)/16;',
                           'p->x=(int)(((uint32)q->x+delta)/16);',
                           'p->x=(short)((uint32)q->x+delta);',
                           'p->x=((uint32)q->x+delta)&255;', 'out=(uint32)delta;'):
            text = prefix+'void f(V*p,V*q,int delta,uint32 word,long long wide,volatile int*live,int*adjust,int index){uint32 out;'+expression+'}'
            self.assertFalse(self.analyze(text,['signed_vector_arithmetic'],extra=layout)[1]['groups'],expression)

    def test_signed_vector_result_boundaries_preserve_scalar_terms_and_observer_type(self):
        layout = self.vector_layout();layout['twos_complement'] = True
        layout['cleanup_layout']['signed_arithmetic'] = {'no_overflow':True,'vectors':['V']}
        text = ('typedef union V{struct{int x,y,z;};int v[3];}V;void take(int);'
                'long long f(V*p,int scale,int delta){'
                'take((int)((uint32)p->x+-2147483648));'
                'take((int)((uint32)p->x-(uint32)(scale*7/4))/16);'
                'take((uint32)p->x-delta);'
                'if((int)((uint32)p->y+delta)<0)take(1);'
                'return (long long)(int)((uint32)p->z-delta);}')
        out,result = self.rewrite(text,['signed_vector_arithmetic'],extra=layout)
        self.assertIn('(scale*7/4)',out)
        self.assertIn('(-2147483647 - 1)',out)
        self.assertIn('(long long)',out)
        self.assertNotIn('(uint32)',out)
        expression = next(e[2] for g in result['groups'] for e in g['edits'] if '-2147483647' in e[2])
        typed = out+'void check(V*p){_Static_assert(_Generic('+expression+',int:1,default:0),"signed32");}'
        self.assertFalse(self.analyze(typed,['signed_vector_arithmetic'],extra=layout)[1]['groups'])

    def test_signed_vector_result_boundaries_retain_unsigned_quotients_and_opaque_casts(self):
        layout = self.vector_layout();layout['twos_complement'] = True
        layout['cleanup_layout']['signed_arithmetic'] = {'no_overflow':True,'vectors':['V']}
        prefix = 'typedef union V{struct{int x,y,z;};int v[3];}V;'
        for expression in ('(int)(((uint32)p->x+delta)/16)', '(int)(((uint32)p->x+delta)>>2)',
                           '(int)(((uint32)p->x+delta)&255)', '(short)((uint32)p->x+delta)',
                           '(long long)((uint32)p->x+delta)', '(int)((uint32)p->x+word)',
                           '(int)((uint32)p->x+-2147483648u)', '(int)((uint32)p->x+4294967295u)',
                           '(int)((uint32)p->x+call())', '(int)((uint32)p->x+*live)'):
            text = prefix+'int f(V*p,int delta,uint32 word,volatile int*live){return '+expression+';}'
            self.assertFalse(self.analyze(text,['signed_vector_arithmetic'],extra=layout)[1]['groups'],expression)
        text = prefix+'\n#define RAW(v) ((int)((uint32)(v)->x+delta))\nint f(V*p,int delta){return RAW(p);}'
        self.assertFalse(self.analyze(text,['signed_vector_arithmetic'],extra=layout)[1]['groups'])

    def test_parentheses_remove_nested_layers_and_c_argument_grouping(self):
        text = 'void take(int);int f(int a,int b){take((((a-b))));return (((a-b)))/16;}'
        out,_ = self.rewrite(text,['precedence_parentheses'])
        self.assertIn('take(a-b)',out)
        self.assertIn('return (a-b)/16',out)
        self.assertFalse(self.analyze(out,['precedence_parentheses'])[1]['groups'])
        bad='void take(int);int f(int a,int b){take((a,b));return -((-a));}'
        out,_=self.rewrite(bad,['precedence_parentheses'])
        self.assertIn('take((a,b))',out)
        self.assertNotIn('--a',out)

    def test_named_components_reject_generated_member_macro_collisions(self):
        text = 'typedef union V{struct{int x,y,z;};int v[3];}V;\n#define x y\nvoid f(V*p){consume(p->v[0]);}\n#undef x\n'
        self.assertFalse(self.analyze(text, ['vector_named_components'], extra=self.vector_layout())[1]['groups'])

    def test_macro_cache_observes_definitions_before_later_undef(self):
        from refactor_c_cleanup import cached_macro_names
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp);source, cfg, report = self.project(root, '#define x y\nint f(void){return 0;}\n#undef x\n', profiles=1)
            config = json.loads(cfg.read_text());command = [str(self.clang),*config['arguments']]
            names, hit = cached_macro_names(root, source, 'debug', command, config, {}, lambda:{})
            self.assertIn('x', names);self.assertFalse(hit)
            again, hit = cached_macro_names(root, source, 'debug', command, config, {}, lambda:{})
            self.assertEqual(names, again);self.assertTrue(hit)

    def test_forward_defers_floating_conversion_domains(self):
        text = 'struct P{float x;uint32 out;};void f(struct P*p){uint32 temp;temp=(uint32)p->x;p->out=temp;}'
        self.assertFalse(self.analyze(text, ['local_value_forwarding'])[1]['groups'])

    def test_forward_control_cache_is_per_function(self):
        opaque = 'uint32 opaque(uint32 x){uint32 temp=x+1;return ({temp;});}'
        ordinary = 'uint32 ordinary(uint32 x){uint32 temp=x+1;return temp;}'
        for text in (opaque + ordinary, ordinary + opaque):
            groups = self.analyze(text, ['local_value_forwarding'])[1]['groups']
            self.assertTrue(any(g['function'] == 'ordinary' for g in groups))
            self.assertFalse(any(g['function'] == 'opaque' for g in groups))

    def test_forward_defers_expression_internal_control_flow(self):
        text = 'struct P{uint32 x,y;};void f(struct P*p,uint32 c){uint32 temp;while(c){temp=p->x;p->y=temp;c=({if(c)break;0;});temp=1;}consume(temp);}'
        self.assertFalse(self.analyze(text, ['local_value_forwarding'])[1]['groups'])

    def test_vector_scaling_arbitrary_factors_preserves_factor_subexpressions(self):
        layout = self.vector_layout();layout['twos_complement'] = True
        layout['cleanup_layout']['signed_arithmetic'] = {'no_overflow':True,'vectors':['V']}
        text = ('typedef union V{struct{int x,y,z;};int v[3];}V;'
                'void f(V*p,V*q,int scale,long long wide){p->x=(uint32)q->x*scale;'
                'p->y=scale*(uint32)q->y;p->z=(uint32)q->z*(scale+3);'
                'p->x=(uint32)q->x*(uint32)(scale>>1);p->y=(uint32)q->y*wide;}')
        out, _ = self.rewrite(text, ['signed_vector_arithmetic'], extra=layout)
        self.assertIn('p->x=q->x * scale',out)
        self.assertIn('p->y=scale * q->y',out)
        self.assertIn('p->z=q->z * (scale+3)',out)
        self.assertIn('p->x=q->x * (scale>>1)',out)
        self.assertIn('p->y=q->y * wide',out)
        self.assertNotIn('(uint32)',out)
        bad=text.replace('*scale;','*call();')
        out,_=self.rewrite(bad,['signed_vector_arithmetic'],extra=layout)
        self.assertIn('(uint32)q->x*call()',out)
        unknown='typedef union V{struct{int x,y,z;};int v[3];}V;void f(V*p,int word){p->x=(uint32)word*4;}'
        self.assertFalse(self.analyze(unknown,['signed_vector_arithmetic'],extra=layout)[1]['groups'])

    def test_vector_shift_scaling_all_word_counts_and_preserved_widening(self):
        layout = self.vector_layout();layout['twos_complement'] = True
        layout['cleanup_layout']['signed_arithmetic'] = {'no_overflow':True,'vectors':['V']}
        prefix='typedef union V{struct{int x,y,z;};int v[3];}V;'
        for shift in range(32):
            text=prefix+'void f(V*p,V*q){p->x=(uint32)q->x<<'+str(shift)+';}'
            out,_=self.rewrite(text,['signed_vector_arithmetic'],extra=layout)
            self.assertIn('p->x=q->x * '+str(1<<shift)+('u' if shift==31 else ''),out)
        text=prefix+'void f(V*p,V*q,int bits){p->x=(uint32)q->x<<bits;p->y=(unsigned long long)q->y<<40;}'
        out,_=self.rewrite(text,['signed_vector_arithmetic'],extra=layout)
        self.assertIn('p->x=q->x * (1u << (bits))',out)
        self.assertIn('p->y=(unsigned long long)q->y<<40',out)

    def test_cli_rule_override_is_explicit_and_preserves_base_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);source,cfg,report=self.project(root)
            config=json.loads(cfg.read_text());config['cleanup_rules']=['adjacent_relay'];cfg.write_text(json.dumps(config))
            before=cfg.read_bytes();result=self.invoke(root,cfg,report,'--rule','discard_void_call','--apply')
            self.assertEqual(result['state'],'FIXED_POINT')
            self.assertEqual(result['enabled_rules'],['discard_void_call'])
            self.assertEqual(cfg.read_bytes(),before)
            self.assertNotIn('(void)call()',source.read_text())

    def test_vector_difference_scaled_without_unsigned_roundtrips(self):
        layout=self.vector_layout();layout['twos_complement']=True
        layout['cleanup_layout']['signed_arithmetic']={'no_overflow':True,'vectors':['V'],'arrays':[['M','t']]}
        prefix='typedef union V{struct{int x,y,z;};int v[3];}V;struct M{int t[3];};'
        text=prefix+'void f(V*p,struct M*a,struct M*b,int scale){p->x=((uint32)a->t[0]-(uint32)b->t[0])<<1;p->y=((uint32)a->t[1]+(uint32)b->t[1])*scale;}'
        out,_=self.rewrite(text,['signed_vector_arithmetic'],extra=layout)
        self.assertIn('(a->t[0] - b->t[0]) * 2',out)
        self.assertIn('(a->t[1] + b->t[1]) * scale',out)
        self.assertNotIn('(uint32)',out)
        masked=text.replace(')<<1;',')&255;')
        out,_=self.rewrite(masked,['signed_vector_arithmetic'],extra=layout)
        self.assertIn('(uint32)a->t[0]',out)
        nested=prefix+'void f(V*p,V*q){p->x=-(-(uint32)q->x);}'
        out,_=self.rewrite(nested,['signed_vector_arithmetic'],extra=layout)
        self.assertIn('-(-q->x)',out)
        self.assertNotIn('--q->x',out)

    def test_direct_goto_flow_keeps_incoming_label_and_live_versions(self):
        text='void f(uint32 c){uint32 temp; if(c)goto label;label:temp=7;consume(temp);temp=8;if(c)goto done;consume(temp);done:consume(temp);}'
        out,_=self.rewrite(text,['local_value_forwarding'])
        self.assertIn('label:;',out)
        self.assertIn('consume((uint32)(7))',out)
        self.assertIn('temp=8',out)
        self.analyze(out,['local_value_forwarding'])
        bad='void f(uint32 c){uint32 temp;temp=3;if(c)goto label;temp=4;label:consume(temp);}'
        self.assertFalse(self.analyze(bad,['local_value_forwarding'])[1]['groups'])

    def test_identity_dispatch_terminal_if_chain_and_manual_queue(self):
        text='uint32 f(uint32 mode){static const uint32 map[4]={0,255,2,255};if(mode>=4)return 0;mode=map[mode];if(mode==0){consume(1);return 3;}if(mode==2)return 9;return 0;}'
        out,_=self.rewrite(text,['identity_dispatch'])
        self.assertNotIn('map[',out)
        self.assertNotIn('mode>=4',out)
        readable,_=self.rewrite(text.replace('consume(1)','consume(mode)'),['identity_dispatch'])
        self.assertNotIn('map[',readable)
        bad=text.replace('consume(1)','++mode;consume(mode)')
        _,result=self.analyze(bad,['identity_dispatch'])
        self.assertFalse(result['groups'])
        self.assertEqual(len(result['manual_review']),1)
        self.assertEqual(result['manual_review'][0]['table'],'map')

    def test_condition_relay_with_direct_labels_and_live_out_barriers(self):
        text='void f(uint32 x){uint32 taken;taken=x==0;if(taken!=0)goto done;taken=x<2;if(taken==0)consume(x);done:return;}'
        out,_=self.rewrite(text,['condition_relay'])
        self.assertNotIn('uint32 taken',out)
        self.assertIn('if(x==0)goto done',out)
        self.assertIn('if(!(x<2))consume',out)
        for bad in ('void f(uint32 x){uint32 a;a=x==0;if(a)consume(a);}',
                    'void f(uint32 x){uint32 a;a=x==0;if(a)goto label;label:consume(a);}',
                    'void f(uint32 x){uint32 a;a=call();if(a)consume(x);}'):
            self.assertFalse(self.analyze(bad,['condition_relay'])[1]['groups'])

    def test_forward_condition_across_independent_local_store(self):
        text='void f(uint32 x){uint32 a,b;a=(uint32)(x<3);b=7;if(a!=0)consume(b);}'
        out,_=self.rewrite(text,['local_value_forwarding'])
        self.assertNotIn('a=',out)
        self.assertIn('if((x<3)!=0)',out)
        for bad in ('void f(uint32 x){uint32 a;a=x;if(x)consume(a);}',
                    'void f(uint32 x){uint32 a;a=x;consume(1);if(a)consume(x);}',
                    'void f(uint32 x){uint32 a;a=x;if(a)consume(a);}'):
            self.assertFalse(self.analyze(bad,['local_value_forwarding'])[1]['groups'])

    def test_boolean_condition_normalization_preserves_truth_and_calls(self):
        text='void f(uint32 x){if(((uint32)(x<3)!=0)!=0)consume(1);while((x>2)==0)--x;for(;((x==4)!=0);)--x;}'
        out,_=self.rewrite(text,['condition_relay'])
        self.assertIn('if(x<3)',out)
        self.assertIn('while(!(x>2))',out)
        self.assertIn('for(;x==4;)',out)
        bad='void f(uint32 x){if(((unsigned char)x)!=0)consume(1);if(call()!=0)consume(2);}'
        self.assertFalse(self.analyze(bad,['condition_relay'])[1]['groups'])

    def test_numeric_casts_narrow_unsigned_counter_increment(self):
        text='struct P{uint16 timer[2];};void f(struct P*p){p->timer[0]=(uint32)p->timer[0]+1;p->timer[1]=(uint32)p->timer[1]-1;}'
        out,_=self.rewrite(text,['unsigned_promotion_cast'])
        self.assertNotIn('(uint32)',out)
        wide='struct P{uint32 timer[2];};void f(struct P*p){p->timer[0]=(uint32)p->timer[0]+1;}'
        out,_=self.rewrite(wide,['unsigned_promotion_cast'])
        self.assertNotIn('(uint32)',out)
        product='struct P{uint16 timer[2];};void f(struct P*p){p->timer[0]=(uint32)p->timer[0]*(uint32)p->timer[1];}'
        out,_=self.rewrite(product,['unsigned_promotion_cast'])
        self.assertEqual(out.count('(uint32)'),1)
        packed='struct P{unsigned char code;uint32 word;};void f(struct P*p){p->word=(uint32)p->code<<24;}'
        self.assertFalse(self.analyze(packed,['unsigned_promotion_cast'])[1]['groups'])
        comparison='void f(uint16 x){if((uint32)x<(uint32)-1)consume(x);}'
        out,_=self.rewrite(comparison,['unsigned_promotion_cast'])
        self.assertIn('(uint32)-1',out)

    def test_atom_parentheses_array_element_and_function_pointer(self):
        text='struct P{uint16 timer[2];};void f(struct P*p){p->timer[0]=(p->timer[0])+1;}'
        out,_=self.rewrite(text,['precedence_parentheses'])
        self.assertIn('p->timer[0]=p->timer[0]+1',out)
        self.assertFalse(self.analyze('void f(void(*p)(void)){(p)();}',['precedence_parentheses'])[1]['groups'])
        out,_=self.rewrite('void f(short*p){*p=(-13536);}',['precedence_parentheses'])
        self.assertIn('*p=-13536',out)
        cpp='int value;decltype(auto) f(){return (value);}'
        self.assertFalse(self.analyze(cpp,['precedence_parentheses'],cpp=True,flags=('-std=c++14',))[1]['groups'])

    def test_consensus_combines_only_independent_neutral_c_syntax(self):
        text='void f(uint32 x){uint32 temp;temp=7;consume(temp);if((x))consume(1);}'
        data,result=self.analyze(text,['local_value_forwarding','precedence_parentheses'])
        groups=consensus({'one':result},data=data)
        self.assertEqual(len(groups),2)
        out=apply_edits(data,groups).decode()
        self.assertIn('if(x)',out);self.assertNotIn('temp=',out)
        text='struct P{uint16 timer;};void f(struct P*p){p->timer=(uint32)p->timer+1;if((p->timer))consume(1);}'
        mixed_data,mixed_result=self.analyze(text,['unsigned_promotion_cast','precedence_parentheses'])
        mixed_groups=consensus({'one':mixed_result},data=mixed_data)
        self.assertEqual(len(mixed_groups),2)
        self.analyze(apply_edits(mixed_data,mixed_groups).decode()[len(PRELUDE):],['unsigned_promotion_cast'])
        scope=[0,len(data)]
        numeric={'function':'f','rule':'numeric_casts','dependency_scope':scope,'edits':[[0,1,'v']]}
        suffix=dict(numeric,rule='unsigned_literal_suffix',edits=[[2,3,'v']])
        self.assertEqual(len(consensus({'one':{'functions':{'f':scope},'groups':[numeric,suffix]}},data=data)),1)

    def test_combined_neutral_syntax_rejects_operator_fusion(self):
        data=b'int f(int x){return - (-x);}'
        at=data.index(b'- ');start=data.index(b'(-x)');scope=[0,len(data)]
        first={'function':'f','rule':'spacing','dependency_scope':scope,'edits':[[at,at+2,'-']]}
        second={'function':'f','rule':'precedence_parentheses','neutral_syntax':True,'dependency_scope':scope,'edits':[[start,start+4,'-x']]}
        profile={'functions':{'f':scope},'groups':[first,second]}
        self.assertEqual(len(consensus({'one':profile},data=data)),1)

    def test_cli_mixed_numeric_and_parenthesis_groups_reach_fixed_point(self):
        with tempfile.TemporaryDirectory()as tmp:
            root=Path(tmp)
            text='typedef unsigned int uint32;typedef unsigned short uint16;struct P{uint16 timer;};void consume(uint32);void f(struct P*p){p->timer=(uint32)p->timer+1;if((p->timer))consume(1);}'
            source,cfg,report=self.project(root,text)
            config=json.loads(cfg.read_text());config['cleanup_rules']=['unsigned_promotion_cast','precedence_parentheses'];cfg.write_text(json.dumps(config))
            result=self.invoke(root,cfg,report,'--apply')
            self.assertEqual(result['state'],'FIXED_POINT')
            self.assertTrue(any(g.get('combined_neutral_syntax')for p in result['passes']for s in p['sources']for g in s['groups']))
            self.assertIn('p->timer=p->timer+1',source.read_text());self.assertNotIn('if((p->timer))',source.read_text())

    def test_index_literal_suffix_preserves_signed_index_domain(self):
        text='void f(uint32*a){a[14u]=3;}'
        out,_=self.rewrite(text,['unsigned_literal_suffix'])
        self.assertIn('a[14]',out)
        bad='void f(uint32*a,int i){a[i+14u]=3;}'
        self.assertFalse(self.analyze(bad,['unsigned_literal_suffix'])[1]['groups'])

    def test_pointer_void_comparison_cast_only(self):
        text='struct P{int x;};int f(struct P*p,const void*removed){return (const void*)p==removed;}'
        out,_=self.rewrite(text,['pointer_comparison_cast'])
        self.assertIn('return p==removed',out)
        for bad in ('int f(uint32 p,const void*r){return (const void*)p==r;}',
                    'int f(void(*p)(void),const void*r){return (const void*)p==r;}',
                    'struct P{int x;};struct Q{int x;};int f(struct P*p,struct Q*q){return (void*)p==q;}'):
            self.assertFalse(self.analyze(bad,['pointer_comparison_cast'])[1]['groups'])

    def test_pointer_comparison_retains_operand_grouping(self):
        text='struct P{int x;};int f(struct P*p,struct P*q,const void*r,int n){return (const void*)(n?p:q)==r;}'
        out,_=self.rewrite(text,['pointer_comparison_cast'])
        self.assertIn('(n?p:q)==r',out)
        text='struct P{int x;};int f(struct P*p,const void*r,int n){return r!=(const void*)(n,p);}'
        out,_=self.rewrite(text,['pointer_comparison_cast'])
        self.assertIn('r!=(n,p)',out)

    def test_const_pointer_arguments_and_c_void_conversions(self):
        text='struct P{int x;};void use(const int*,const char*,const struct P*);void f(int*i,char*s,void*p){use((const int*)i,(const char*)s,(const struct P*)p);}'
        out,_=self.rewrite(text,['pointer_comparison_cast'])
        self.assertIn('use(i,s,p)',out)
        text='const int*f(void*p){const int*q=(const int*)p;return (const int*)q;}'
        out,_=self.rewrite(text,['pointer_comparison_cast'])
        self.assertNotIn('(const int*)',out)

    def test_const_character_arguments_use_explicit_c_project_contract(self):
        text='void use(const char*);void f(unsigned char*s){use((const char*)s);}'
        self.assertFalse(self.analyze(text,['pointer_comparison_cast'])[1]['groups'])
        policy={'cleanup_layout':{'character_pointer_arguments':True}}
        out,_=self.rewrite(text,['pointer_comparison_cast'],extra=policy)
        self.assertIn('use(s)',out)
        self.assertFalse(self.analyze(text,['pointer_comparison_cast'],extra=policy,cpp=True)[1]['groups'])

    def test_const_pointer_cast_rejects_reinterpretation_stride_and_nested_levels(self):
        for text in ('void use(const int*);void f(short*s){use((const int*)s);}',
                     'void use(const char*);void f(int*s){use((const char*)s+4);}',
                     'void use(const int**);void f(int**p){use((const int**)p);}',
                     'void use(const int*);void f(volatile int*p){use((const int*)p);}',
                     'void use(...);void f(int*p){use((const int*)p);}'):
            if text.startswith('void use(...)'):continue
            self.assertFalse(self.analyze(text,['pointer_comparison_cast'])[1]['groups'])
        text='void use(const int*,...);void f(int*p){use(p,(const int*)p);}'
        self.assertFalse(self.analyze(text,['pointer_comparison_cast'])[1]['groups'])

    def test_narrow_negative_integer_constants_and_type_observers(self):
        text='void f(short*p){*p=(short)52000;}'
        out,_=self.rewrite(text,['integer_constant_cast'],extra={'twos_complement':True})
        self.assertIn('(-13536)',out)
        self.assertFalse(self.analyze('uint32 f(void){return sizeof((short)52000);}',['integer_constant_cast'],extra={'twos_complement':True})[1]['groups'])
        self.assertFalse(self.analyze(text,['integer_constant_cast'])[1]['groups'])
        macro='#define LIMIT 52000\nvoid f(short*p){*p=(short)LIMIT;}'
        self.assertFalse(self.analyze(macro,['integer_constant_cast'],extra={'twos_complement':True})[1]['groups'])

    def test_negative_constants_keep_comma_and_deduced_types(self):
        for text in ('uint32 f(void){return sizeof((0,(short)52000));}',
                     'uint32 f(void){__auto_type x=(short)52000;return sizeof(x);}'):
            self.assertFalse(self.analyze(text,['integer_constant_cast'],extra={'twos_complement':True})[1]['groups'])

    def test_unsigned_offset_range_is_an_interval_not_a_sign_test(self):
        text='int f(int value){return (uint32)value+56<56;}'
        out,_=self.rewrite(text,['unsigned_range_test'])
        self.assertIn('value >= -56 && value < 0',out)
        for value in [-2147483648,-57,-56,-55,-1,0,1,2147483647]:
            self.assertEqual(((value+56)&0xffffffff)<56,-56<=value<0)
        self.assertFalse(self.analyze('int f(volatile int*p){return (uint32)*p+56<56;}',['unsigned_range_test'])[1]['groups'])

    def test_vector_difference_scalar_signed_and_unsigned_destinations(self):
        layout=self.vector_layout();layout['twos_complement']=True
        layout['cleanup_layout']['signed_arithmetic']={'no_overflow':True,'vectors':['V']}
        text='typedef union V{struct{int x,y,z;};int v[3];}V;void f(V*a,V*b){int x;uint32 y;x=(uint32)a->x-(uint32)b->x;y=(uint32)a->y-(uint32)b->y;consume(y);consume(x);}'
        out,_=self.rewrite(text,['signed_vector_arithmetic'],extra=layout)
        self.assertIn('x=a->x - b->x',out);self.assertIn('y=a->y - b->y',out)

    def test_signed_field_promotion_to_unsigned_parameter(self):
        text='struct P{signed char voice;};void play(uint32);void f(struct P*p){play((int)p->voice);}'
        out,_=self.rewrite(text,['promotion_cast'])
        self.assertNotIn('(int)',out)

    def test_field_signedness_evidence_preserves_width_and_existing_signed_fields(self):
        text='struct P{uint16 timer[2];signed char voice;};void use(uint16*);void f(struct P*p){if((short)p->timer[0]<20)consume(1);consume((int)p->voice);p->timer[1]=-3;use(p->timer);}'
        _,result=self.analyze(text,[],extra={'field_signs':True})
        timer=next(r for r in result['field_signs']if r['field']=='timer')
        voice=next(r for r in result['field_signs']if r['field']=='voice')
        self.assertEqual(timer['bits'],16);self.assertEqual(timer['same_width_signed_casts'],1)
        self.assertEqual(timer['negative_literal_stores'],1)
        self.assertEqual(timer['address_observers'],1)
        self.assertTrue(voice['signed']);self.assertEqual(voice['already_signed_promotions'],1)
        self.assertFalse(timer['automatic_type_change'])

    def test_dispatch_queue_includes_direct_and_initialized_selectors(self):
        for body in ('if(map[mode])return 1;return 0;',
                     'uint32 selected=map[mode];switch(selected){case 1:return 1;default:return 0;}'):
            text='uint32 f(uint32 mode){static const uint32 map[2]={1,0};'+body+'}'
            _,result=self.analyze(text,['identity_dispatch'])
            self.assertEqual(len(result['manual_review']),1)
        text='const uint32 table[2]={1,0};uint32 f(uint32 mode){switch(table[mode]){case 1:return 1;default:return 0;}}'
        self.assertEqual(len(self.analyze(text,['identity_dispatch'])[1]['manual_review']),1)
        text='uint32 f(uint32 mode){uint32 header[2];header[0]=call();if(header[mode])return 1;return 0;}'
        self.assertFalse(self.analyze(text,['identity_dispatch'])[1]['manual_review'])
        text='struct Row{uint32 selector;};const struct Row rows[2]={{1},{0}};uint32 f(uint32 mode){switch(rows[mode].selector){case 1:return 1;default:return 0;}}'
        self.assertEqual(len(self.analyze(text,['identity_dispatch'])[1]['manual_review']),1)

    def test_identity_table_does_not_ignore_integer_narrowing(self):
        text='uint32 f(unsigned char mode){static const uint32 map[4]={0,258,2,255};if(mode>=4)return 0;mode=map[mode];if(mode==0)return 1;if(mode==2)return 9;return 0;}'
        self.assertFalse(self.analyze(text,['identity_dispatch'])[1]['groups'])

    def test_forward_call_result_through_arithmetic_and_condition(self):
        text='struct P{uint32 x,y,z;};void f(struct P*p){uint32 r;r=call();p->x=(r*3051>>15)-1525;p->y=0;r=call();p->z=r&255;r=call();if(r*10>>15!=0)return;}'
        out,_=self.rewrite(text,['local_value_forwarding'])
        self.assertNotIn('uint32 r',out);self.assertEqual(out.count('call()'),3)
        self.assertIn('(call())*3051',out);self.assertIn('(call())&255',out)
        self.assertIn('if((call())*10>>15!=0)',out)
        for body in ('uint32 r;r=call();p->x=r+global;',
                     'uint32 r;r=call();p->x=r+call();',
                     'uint32 r;r=call();p->x=r+r;',
                     'uint32 r;r=call();if(p->x+r)return;',
                     'uint32 r;r=call();if(p->x&&r)return;'):
            self.assertFalse(self.analyze('uint32 global;struct P{uint32 x;};void f(struct P*p){'+body+'}',['local_value_forwarding'])[1]['groups'],body)

    def test_forward_call_results_in_loop_vector_stores(self):
        text = ('struct P{int x,y,z;};void f(struct P*p,uint32 count){uint32 temporary;'
                'if(count){do{temporary=call();p->x=((temporary*7629>>15)-3814);'
                'p->y=0xFFFFF415;temporary=call();p->z=((temporary*7629>>15)-3814);'
                '}while(--count);}}')
        out,_ = self.rewrite(text,['local_value_forwarding'])
        self.assertNotIn('temporary',out)
        self.assertEqual(out.count('call()'),2)
        self.assertLess(out.index('p->x='),out.index('p->y='))
        self.assertLess(out.index('p->y='),out.index('p->z='))
        self.assertIn('p->y=0xFFFFF415;',out)
        self.assertEqual(out.count('(call())*7629>>15'),2)

    def test_forward_initialized_scalar_through_trivial_declarations(self):
        text = 'void f(uint32 x){uint32 temporary=x;uint32 unused;consume(temporary);}'
        out,_ = self.rewrite(text,['local_value_forwarding'])
        self.assertNotIn('temporary',out)
        self.assertIn('consume((x))',out)
        out,_ = self.rewrite('void f(uint32 x){uint32 temporary=x;consume(temporary);temporary=3;consume(temporary);}', ['local_value_forwarding'])
        self.assertNotIn('temporary', out)
        self.assertEqual(out.count('consume('), 2)
        for body in ('static uint32 temporary=1;consume(temporary);',
                     'uint32 temporary=x;uint32 other=call();consume(temporary);'):
            out,_ = self.rewrite('void f(uint32 x){'+body+'}',['local_value_forwarding'])
            self.assertIn('temporary',out)

    def test_parentheses_make_compound_shift_operands_explicit(self):
        text='uint32 f(uint32 x,uint32 y){consume(x-y>>3);return (x+y)<<2;}'
        out,_ = self.rewrite(text,['precedence_parentheses'])
        self.assertIn('consume((x-y)>>3)',out)
        self.assertIn('return (x+y)<<2',out)
        self.assertFalse(self.analyze(out,['precedence_parentheses'])[1]['groups'])

    def test_parentheses_remove_left_associative_grouping_without_reassociation(self):
        text = ('int f(int a,int b,int c,int d,int e,int f){'
                'int impact=((a*b+c*d)+e*f)/2048;'
                'consume((a-b)+c);consume((a/b)*c);consume(a-(b-c));consume(a/(b*c));consume((a+b)<<2);consume((a-b)>>3);'
                'return impact;}')
        for _ in range(8):
            text, result = self.rewrite(text, ['precedence_parentheses'])
            if not result['groups']:
                break
        self.assertIn('impact=(a*b+c*d+e*f)/2048', text)
        self.assertIn('consume(a-b+c);consume(a/b*c);consume(a-(b-c));consume(a/(b*c));consume((a+b)<<2);consume((a-b)>>3)', text)
        self.assertFalse(result['groups'])
        floating = 'double f(double a,double b,double c){return (a+b)+c;}'
        self.assertFalse(self.analyze(floating, ['precedence_parentheses'])[1]['groups'])

    def test_parentheses_remove_complete_integer_rhs_and_initializer_groups(self):
        text = 'int f(int a,int b){int x=(a+b);x=((a-b)/2);x+=(a*b);x=(a+b)<<2;return x;}'
        for _ in range(8):
            text, result = self.rewrite(text, ['precedence_parentheses'])
            if not result['groups']:
                break
        self.assertIn('int x=a+b;', text)
        self.assertIn('x=(a-b)/2;', text)
        self.assertIn('x+=a*b;', text)
        self.assertIn('x=(a+b)<<2;', text)
        self.assertFalse(result['groups'])

    def test_parentheses_remove_component_operand_after_compound_assignment(self):
        text = ('struct N{short vx;};struct P{int x;};'
                'void f(struct P*p,struct N n,int impact){p->x-=impact*(n.vx)/4096;}')
        out, result = self.rewrite(text, ['precedence_parentheses'])
        self.assertIn('p->x-=impact*n.vx/4096', out)
        self.assertNotIn('(n.vx)', out)
        self.assertFalse(self.analyze(out, ['precedence_parentheses'])[1]['groups'])

    def test_exact_integer_promotion_needs_no_product_range_assumption(self):
        text = ('struct P{int x;short n;unsigned short u;};'
                'void f(struct P*p,int impact){p->x-=impact*((int)p->n)/4096;'
                'p->x+=(int)p->u*impact;p->x=sizeof((int)p->n);}')
        for _ in range(5):
            text, result = self.rewrite(text, ['numeric_casts','promotion_cast','precedence_parentheses'])
            if not result['groups']:
                break
        self.assertIn('p->x-=impact*p->n/4096', text)
        self.assertIn('p->x+=p->u*impact', text)
        self.assertIn('sizeof((int)p->n)', text)
        bad = 'int f(short n,uint32 x){return ((uint32)n<x);}'
        self.assertFalse(self.analyze(bad, ['promotion_cast'])[1]['groups'])

    def test_narrow_signed_scale_removes_unsigned_shift_roundtrip(self):
        layout=self.vector_layout();layout['twos_complement']=True
        layout['cleanup_layout']['signed_arithmetic']={'no_overflow':True,'vectors':['V']}
        text='struct P{short basis[3][3];int out;};void f(struct P*p){p->out=(uint32)p->basis[0][2]<<1;}'
        out,_ = self.rewrite(text,['signed_vector_arithmetic'],extra=layout)
        self.assertIn('p->out=p->basis[0][2] * 2',out)
        for bad in (text.replace('<<1','<<17'),text.replace('short basis','unsigned short basis'),
                    text.replace('short basis','volatile short basis'),text.replace('int out','uint32 out')):
            self.assertFalse(self.analyze(bad,['signed_vector_arithmetic'],extra=layout)[1]['groups'])

    def test_local_signedness_accepts_only_sign_invariant_zero_guards(self):
        text='void f(uint32 x){uint32 temporary;temporary=x;if(temporary!=0)consume((int)temporary);}'
        out,_ = self.rewrite(text,['local_signedness'],extra={'twos_complement':True})
        self.assertIn('int temporary',out)
        self.assertNotIn('(int)temporary',out)
        for bad in (text.replace('temporary!=0','temporary<0'),
                    text.replace('temporary!=0','temporary!=3'),
                    text.replace('consume((int)temporary);','consume((int)temporary);consume(temporary);')):
            self.assertFalse(self.analyze(bad,['local_signedness'],extra={'twos_complement':True})[1]['groups'])

    def test_local_signedness_batches_independent_declarations(self):
        text = 'void take(int);void f(int input){uint32 x=input;uint32 y=input;take((int)x);take((int)y);}'
        data, result = self.analyze(text, ['local_signedness'], extra={'twos_complement': True})
        groups = consensus({'one': result})
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0].get('batched_groups'), 2)
        out = apply_edits(data, groups).decode()[len(PRELUDE):]
        self.assertIn('int x=input', out)
        self.assertIn('int y=input', out)
        self.assertFalse(self.analyze(out, ['local_signedness'], extra={'twos_complement': True})[1]['groups'])

    def test_local_signedness_batch_keeps_siblings_and_shadowed_declarations(self):
        for text, expected in (
            ('void take(int);void f(int input){uint32 x=input,keep=7;uint32 y=input;take((int)x);consume(keep);take((int)y);}',
             ('int x=input', 'unsigned int keep=7', 'int y=input')),
            ('void take(int);void f(int input){{uint32 v=input;take((int)v);}{uint32 v=input;take((int)v);}}',
             ('int v=input', 'int v=input'))):
            out, result = self.rewrite(text, ['local_signedness'], extra={'twos_complement': True})
            self.assertEqual(consensus({'one': result})[0].get('batched_groups'), 2)
            for fragment in expected:
                self.assertIn(fragment, out)
            self.assertNotIn('(int)v', out)

    def test_local_signedness_batch_preserves_expression_dependencies(self):
        for text in (
            'void take(int);void f(int a,int b){uint32 x=a;uint32 y=b;take((int)(x*y));}',
            'void take(int);void f(int input){uint32 x=input;uint32 y=(int)x;take((int)x);take((int)y);}'):
            data, result = self.analyze(text, ['local_signedness'], extra={'twos_complement': True})
            self.assertEqual(len(result['groups']), 2)
            groups = consensus({'one': result})
            self.assertEqual(len(groups), 1)
            self.assertNotIn('batched_groups', groups[0])
            out = apply_edits(data, groups).decode()[len(PRELUDE):]
            self.assertIn('uint32 ', out)

    def test_local_signedness_batch_agrees_each_declaration_across_profiles(self):
        text = ('void take(int);void f(int input){\n#ifdef EXTRA\n'
                'uint32 extra=input;take((int)extra);\n#endif\n'
                'uint32 common=input;take((int)common);}')
        data, base = self.analyze(text, ['local_signedness'], extra={'twos_complement': True})
        _, extra = self.analyze(text, ['local_signedness'], flags=('-DEXTRA',), extra={'twos_complement': True})
        out = apply_edits(data, consensus({'base': base, 'extra': extra})).decode()[len(PRELUDE):]
        self.assertIn('int common=input', out)
        self.assertIn('uint32 extra=input', out)

    def test_local_signedness_does_not_batch_cpp(self):
        text = 'void take(int);void f(int input){uint32 x=input;uint32 y=input;take((int)x);take((int)y);}'
        _, result = self.analyze(text, ['local_signedness'], cpp=True, extra={'twos_complement': True})
        self.assertTrue(all('signedness_batch' not in group for group in result['groups']))
        self.assertTrue(all('batched_groups' not in group for group in consensus({'one': result})))

    def test_local_signedness_does_not_batch_c_suffix_in_cpp_mode(self):
        text = 'void take(int);void f(int input){uint32 x=input;uint32 y=input;take((int)x);take((int)y);}'
        for language in ({'arguments': ['-x', 'c++']}, {'configurations': {'cpp': ['-x', 'c++']}}):
            _, result = self.analyze(text, ['local_signedness'], flags=('-x', 'c++', '-std=c++11'),
                                     extra={'twos_complement': True, **language})
            self.assertEqual(len(result['groups']), 2)
            self.assertTrue(all('signedness_batch' not in group for group in result['groups']))
            self.assertEqual(len(consensus({'one': result})), 1)

    def test_unknown_call_direct_consumer_preserves_temporary_narrowing(self):
        text='uint32 source(void);void take(uint32);void f(void){uint16 v=source();take(v);}'
        out,_=self.rewrite(text,['local_value_forwarding'])
        self.assertNotIn('v=',out);self.assertIn('(uint16)',out);self.assertIn('source()',out)

    def test_unknown_call_direct_consumer_executes_identical_effect_order(self):
        sdk=Path(__file__).resolve().parents[1];node=next((sdk/'emsdk/node').glob('*/node.exe'),None)
        if node is None:self.skipTest('Bundled Node unavailable')
        prefix='uint32 source(void);void take(uint32,const void*,uint32);'
        function='void f(const void*p,uint32 a){uint16 v=source();take(v,p,a);}'
        transformed,_=self.rewrite(prefix+function,['local_value_forwarding'])
        source=('typedef unsigned int uint32;typedef unsigned short uint16;'+prefix
                +function.replace(' f(', ' original(')
                +transformed[len(prefix):].replace(' f(', ' transformed(')
                +'static uint32 events,data,result;uint32 source(void){events=events*33+1;data+=7;return data*123456789;}'
                'void take(uint32 v,const void*p,uint32 a){events=events*33+2;result=v+*(const uint32*)p+a;}'
                'int check(void){for(uint32 i=0;i<512;++i){events=0;data=i*987654321;original(&data,i);'
                'uint32 e=events,d=data,r=result;events=0;data=i*987654321;transformed(&data,i);'
                'if(e!=events||d!=data||r!=result)return 1;}return 0;}')
        with tempfile.TemporaryDirectory(prefix='adjacent-unknown-call-') as tmp:
            path=Path(tmp)/'case.c';path.write_text(source);wasm=path.with_suffix('.wasm')
            built=subprocess.run([str(self.clang),'--target=wasm32','-O0','-nostdlib','-Wl,--no-entry','-Wl,--export=check',str(path),'-o',str(wasm)],
                                 capture_output=True,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            self.assertEqual(built.returncode,0,built.stderr.decode(errors='replace'))
            run=subprocess.run([str(node),'-e','WebAssembly.instantiate(require("fs").readFileSync(process.argv[1])).then(x=>process.exit(x.instance.exports.check()?1:0));',str(wasm)],
                               capture_output=True,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            self.assertEqual(run.returncode,0,run.stderr.decode(errors='replace'))

    def test_unknown_call_result_adjacent_direct_consumer_with_private_arguments(self):
        text='uint32 source(void);void take(uint32,const void*,uint32);void f(const void*p,uint32 a){uint32 v=source();take(v,p,a);}'
        out,_=self.rewrite(text,['local_value_forwarding'])
        self.assertNotIn('v=',out);self.assertIn('source()',out.split('void f')[-1]);self.assertEqual(out.count('source()'),1)
        self.assertFalse(self.analyze(out,['local_value_forwarding'])[1]['groups'])

    def test_unknown_call_consumer_keeps_observable_argument_and_callee_reads(self):
        prefix='uint32 source(void);void take(uint32,uint32);uint32 g;uint32 other(void);'
        for body in ('uint32 v=source();take(v,g);',
                     'uint32 v=source();take(v,other());',
                     'uint32 v=source();take(v,p[0]);',
                     'uint32 v=source();target(v,a);',
                     'uint32 v=source();take(v,(int)(float)a);',
                     'uint32 v=source();take(v,a);'):
            qualifier='volatile ' if body=='uint32 v=source();take(v,a);' else ''
            text=prefix+'void f(uint32*p,'+qualifier+'uint32 a,void(*target)(uint32,uint32)){'+body+'}'
            out,_=self.rewrite(text,['local_value_forwarding'])
            self.assertIn('v=source()',out)
        text=prefix+'void f(uint32 a){escape(&a);uint32 v=source();take(v,a);}'
        self.assertIn('v=source()',self.rewrite(text,['local_value_forwarding'])[0])

    def test_signed_vector_private_self_update_requires_independent_anchor(self):
        layout=self.vector_layout();layout['twos_complement']=True
        layout['cleanup_layout']['signed_arithmetic']={'no_overflow':True,'vectors':['V']}
        text=('typedef union V{struct{int x,y,z;};int v[3];}V;'
              'void f(V*p,V*q,int unknown){int d;d=p->x-q->x;if(d<0)d=0u-d;p->x=(uint32)d;}')
        out,_=self.rewrite(text,['signed_vector_arithmetic'],extra=layout)
        self.assertIn('d=-d;',out);self.assertNotIn('(uint32)d',out)
        for bad in (text.replace('d=p->x-q->x;','d=unknown;'),
                    text.replace('if(d<0)','d=unknown;if(d<0)'),
                    text.replace('if(d<0)','escape((uint32*)&d);if(d<0)'),
                    text.replace('d=p->x-q->x;','')):
            out,_=self.rewrite(bad,['signed_vector_arithmetic'],extra=layout)
            self.assertIn('0u-d',out)

    def test_signed_vector_reviewed_array_dynamic_component_arithmetic(self):
        layout=self.vector_layout();layout['twos_complement']=True
        layout['cleanup_layout']['signed_arithmetic']={'no_overflow':True,'arrays':[['M','t']]}
        text=('typedef struct M{int t[3];}M;void f(M*p,M*q,int i){'
              'p->t[0]=p->t[i]-(uint32)q->t[i];}')
        out,_=self.rewrite(text,['signed_vector_arithmetic'],extra=layout)
        self.assertNotIn('(uint32)',out);self.assertEqual(out.count('[i]'),2)
        for bad in (text.replace('q->t[i]','q->t[i++]'),
                    text.replace('p->t[i]','1').replace('q->t[i]','q->t[3]'),
                    text.replace('int t[3]','int t[4]'),
                    text.replace('int t[3]','volatile int t[3]')):
            self.assertFalse(self.analyze(bad,['signed_vector_arithmetic'],extra=layout)[1]['groups'])
        self.assertFalse(self.analyze(text,['signed_vector_arithmetic'])[1]['groups'])

    def test_signed_vector_dynamic_array_view_uses_vector_contract(self):
        layout=self.vector_layout();layout['twos_complement']=True
        layout['cleanup_layout']['signed_arithmetic']={'no_overflow':True,'vectors':['V']}
        text=('typedef union V{struct{int x,y,z;};int v[3];}V;'
              'struct E{V position,delta;};void f(struct E*p,int axis){'
              'p->position.v[axis]=p->position.v[axis]-(uint32)p->delta.v[axis];}')
        out,_=self.rewrite(text,['signed_vector_arithmetic'],extra=layout)
        self.assertNotIn('(uint32)',out)
        self.assertEqual(out.count('[axis]'),3)
        for bad in (text.replace('p->delta.v[axis]','p->delta.v[axis++]'),
                    text.replace('p->position.v[axis]-(uint32)p->delta.v[axis]',
                                 '(uint32)p->delta.v[3]'),
                    text.replace('int v[3]','volatile int v[3]'),
                    text.replace('int v[3]','uint32 v[3]'),
                    text.replace('int v[3]','int v[4]')):
            self.assertFalse(self.analyze(bad,['signed_vector_arithmetic'],extra=layout)[1]['groups'])
        layout['cleanup_layout']['signed_arithmetic']['vectors']=[]
        self.assertFalse(self.analyze(text,['signed_vector_arithmetic'],extra=layout)[1]['groups'])

    def test_signed_vector_arithmetic_follows_private_coordinate_aliases(self):
        layout=self.vector_layout();layout['twos_complement']=True
        layout['cleanup_layout']['signed_arithmetic']={'no_overflow':True,'vectors':['V']}
        text=('typedef union V{struct{int x,y,z;};int v[3];}V;'
              'void f(V*p,V*q,int divisor){int delta;delta=q->x-p->x;'
              'p->x=(uint32)p->x+(int)((uint32)((int)(delta*56u)/divisor)-(uint32)p->x)/32;}')
        out,_ = self.rewrite(text,['signed_vector_arithmetic'],extra=layout)
        self.assertNotIn('(uint32)',out);self.assertNotIn('56u',out)
        self.assertIn('delta * 56',out);self.assertIn('/ divisor',out)
        unknown=text.replace('delta=q->x-p->x','delta=divisor')
        out,_ = self.rewrite(unknown,['signed_vector_arithmetic'],extra=layout)
        self.assertIn('delta*56u',out)

    def test_signed_producer_storage_keeps_unsigned_product_before_signed_division(self):
        text='int f(int source){uint32 phase;phase=source/3;return (int)(phase*phase)/4096;}'
        out,_=self.rewrite(text,['local_signedness'],extra={'twos_complement':True})
        self.assertIn('int phase',out)
        self.assertIn('(uint32)phase',out)
        self.assertIn('(int)(',out)
        self.assertFalse(self.analyze(out,['local_signedness'],extra={'twos_complement':True})[1]['groups'])
        for bad in (text.replace('phase=source/3','phase=(uint32)source/3'),
                    text.replace('return (int)(phase*phase)/4096','consume(phase);return (int)(phase*phase)/4096'),
                    text.replace('phase*phase','phase/2'),
                    text.replace('phase*phase','phase>>2')):
            out,_=self.rewrite(bad,['local_signedness'],extra={'twos_complement':True})
            self.assertIn('uint32 phase',out)

    def test_narrow_store_reuses_existing_word_even_at_wrap_boundary(self):
        text='struct S{uint16 index;};int f(struct S*s,int*a,uint32 index){s->index=index+1;if(!a[(uint16)(index+1)])return 1;return 0;}'
        out,_=self.rewrite(text,['narrow_store_reuse'])
        self.assertIn('a[s->index]',out)
        self.assertNotIn('(uint16)(index+1)',out)
        for bad in (text.replace('index+1)])','index+2)])'),
                    text.replace('if(!a[','consume(1);if(!a['),
                    'int f(int*a){uint16 index=0;index=index+1;if(!a[(uint16)(index+1)])return 1;return 0;}'):
            self.assertFalse(self.analyze(bad,['narrow_store_reuse'])[1]['groups'])

    def test_zero_minus_vector_assignment_keeps_complete_unary_expression(self):
        layout=self.vector_layout()
        layout['cleanup_layout']['signed_arithmetic']={'no_overflow':True,'vectors':['V']}
        text='typedef union V{struct{int x,y,z;};int v[3];}V;void f(V*p,V*q){p->x=0u-q->y;p->z=(int)(0u-q->x);}'
        out,_=self.rewrite(text,['signed_vector_arithmetic'],extra=layout)
        self.assertIn('p->x=-q->y;',out);self.assertIn('p->z=-q->x;',out)
        self.analyze(out,['signed_vector_arithmetic'],extra=layout)

    def test_array_index_cast_uses_value_identity_instead_of_arithmetic_domain(self):
        text='int f(int*a,uint16 index){return a[(uint32)index];}'
        out,_=self.rewrite(text,['numeric_casts'])
        self.assertNotIn('(uint32)',out)
        for bad in ('int f(int*a,uint32 index){return a[(uint16)index];}',
                    'int f(int*a,short index){return a[(uint32)index];}'):
            out,_=self.rewrite(bad,['numeric_casts'])
            self.assertIn(')index',out)

    def test_pure_temporary_versions_forward_into_arithmetic_return(self):
        text='struct P{int x,y;};uint32 f(struct P*p){uint32 x,y;x=p->x;y=p->y;return x*y;}'
        out,_=self.rewrite(text,['local_value_forwarding'])
        self.assertNotIn('uint32 x',out)
        self.assertIn('(uint32)(p->x)',out);self.assertIn('(uint32)(p->y)',out)

    def test_forward_repeated_pure_load_inside_one_arithmetic_store(self):
        text='struct P{int x;};void f(struct P*p){uint32 v;v=p->x;p->x=v+(int)(8-v)/32;}'
        out,_=self.rewrite(text,['local_value_forwarding'])
        self.assertNotIn('uint32 v',out);self.assertEqual(out.count('p->x'),3)
        bad='struct P{uint32 x;};void f(struct P*p){uint32 v;v=call();p->x=v+v;}'
        self.assertFalse(self.analyze(bad,['local_value_forwarding'])[1]['groups'])

    def test_vector_scaling_inside_signed_right_shift_keeps_word_intermediate(self):
        layout=self.vector_layout();layout['twos_complement']=True
        layout['cleanup_layout']['signed_arithmetic']={'no_overflow':True,'vectors':['V']}
        text='typedef union V{struct{int x,y,z;};int v[3];}V;void f(V*p){p->x=(int)((uint32)p->x<<9)>>12;p->y=(int)((uint32)p->y*3968)>>12;}'
        out,_=self.rewrite(text,['signed_vector_arithmetic'],extra=layout)
        self.assertNotIn('(uint32)',out);self.assertNotIn('(int)',out)
        self.assertIn('p->x * 512',out);self.assertIn('p->y * 3968',out)
        self.assertEqual(out.count('>> 12'),2);self.assertNotIn('>> 3',out)
        logical=text.replace('(int)((uint32)p->x<<9)>>12','((uint32)p->x<<9)>>12').replace('p->y=(int)((uint32)p->y*3968)>>12;','')
        self.assertFalse(self.analyze(logical,['signed_vector_arithmetic'],extra=layout)[1]['groups'])

    def test_forward_versions_remove_redeclared_component_relays(self):
        text = 'typedef union V{struct{int x,y,z;};int v[3];}V;struct A{V pos;int t[3];};uint32 sample(uint32,uint32);void f(struct A*a){uint32 x,z;x=a->pos.x;z=a->pos.z;a->t[0]=x;a->t[2]=z;if(a->pos.y){x=a->pos.x;z=a->pos.z;a->t[1]=sample(x,z);}}'
        out, _ = self.rewrite(text, ['local_value_forwarding'], extra=self.vector_layout())
        self.assertNotIn('uint32 x', out)
        self.assertNotIn('=x;', out)
        self.assertNotIn('=z;', out)
        self.assertIn('sample((uint32)(a->pos.x),(uint32)(a->pos.z))', out)

    def test_forward_batch_does_not_remove_a_relay_referenced_by_new_text(self):
        text = 'void f(uint32 x){uint32 a,b;a=x*3;consume(a);b=a;consume(b);}'
        out, _ = self.rewrite(text, ['local_value_forwarding'])
        self.assertIn('uint32 a;', out)
        self.assertIn('a=x*3;', out)
        self.assertIn('consume((a))', out)
        self.analyze(out, ['local_value_forwarding'])

    def test_forward_call_cannot_change_a_global_destination_pointer(self):
        text = 'struct P{uint32 x;};struct P*g;void f(void){uint32 t;t=call();g->x=t;}'
        self.assertFalse(self.analyze(text, ['local_value_forwarding'])[1]['groups'])

    def test_forward_arithmetic_retains_live_out_alias_and_observers(self):
        for text in [
            'void f(uint32 x){uint32 t;if(x){t=x*3;consume(t);}consume(t);}',
            'void f(uint32 x){uint32 t;t=x*3;x=4;consume(t);}',
            'void f(uint32 x){uint32 t;t=x*3;consume(1);consume(t);}',
            'void f(uint32 x){uint32 t;t=x*3;escape(&t);consume(t);}',
            'struct P{uint32 x,y;};void f(struct P*p){uint32 t;t=p->x*3;p->x=1;consume(t);}'
        ]:
            self.assertFalse(self.analyze(text, ['local_value_forwarding'])[1]['groups'])

    def test_forward_struct_fields_retains_pointer_alias_and_union_overlap(self):
        for text in (
            'struct P{int*p;int y;};void f(struct P*s){int t;t=s->p[0];s->y=1;consume(t);}',
            'union P{int x,y;};void f(union P*p){int t;t=p->x*3;p->y=1;consume(t);}',
            'struct P{uint32 x;void*p;};void f(struct P*s){uint32 t;t=s->x+(uint32)s->p;s->p=0;consume(t);}'):
            self.assertFalse(self.analyze(text, ['local_value_forwarding'])[1]['groups'])

    def test_forward_initialized_scalar_chain_and_private_product_across_store(self):
        text = ('struct P{short basis[3][3];int speed,flags,x,z;};void f(struct P*p){'
                'uint32 component=p->basis[0][2];int factor=p->speed;int value=component*factor;'
                'p->flags=0;p->x=value/32;component=p->basis[2][2];factor=p->speed;'
                'value=component*factor;p->z=value/32;}')
        for _ in range(8):
            out, result = self.rewrite(text, ['local_value_forwarding'])
            text = out
            if not result['groups']:break
        else:self.fail('scalar chain did not converge')
        self.assertNotIn('component', out)
        self.assertNotIn('factor', out)
        self.assertNotIn('value', out)
        self.assertIn('p->basis[0][2]', out)
        self.assertIn('p->basis[2][2]', out)
        for unsafe in (
            'uint32 g;void f(struct X*p){uint32 t;t=g*3;g=4;consume(t);}',
            'void f(uint32 x){uint32 t;t=x*3;escape(&x);consume(t);}',
            'void f(uint32 x){uint32 t=x*3;const uint32 y=t;consume(y);}'):
            self.assertFalse(self.analyze(unsafe, ['local_value_forwarding'])[1]['groups'])

    def test_signed_word_carrier_with_negation_and_compound_scale(self):
        text = 'int f(int source,int reverse,int divisor){uint32 n;n=source;if(reverse)n=-n;n<<=16;return (int)n/divisor;}'
        out, result = self.rewrite(text, ['local_signedness'], extra={'twos_complement':True})
        self.assertTrue(result['groups'])
        self.assertIn('int n', out)
        self.assertIn('n=-(uint32)n', out)
        self.assertIn('n = (unsigned int)n << (16)', out)
        self.assertNotIn('(int)n', out)
        for unsafe in (
            'int f(int source){uint32 n;n=source;return (int)(n<<=16);}',
            'int f(int source){uint32 n;n=source;n=call();n<<=16;return (int)n;}',
            'int f(int source){uint32 n;n=source;n/=2;return (int)n;}'):
            self.assertFalse(self.analyze(unsafe, ['local_signedness'],extra={'twos_complement':True})[1]['groups'])

    def test_forward_initialized_versions_keeps_observer_of_retained_initializer(self):
        text = 'void f(uint32 x){uint32 temporary=call();temporary=x;consume(temporary);}'
        self.assertFalse(self.analyze(text, ['local_value_forwarding'])[1]['groups'])

    def test_first_member_pointer_is_not_an_embedded_base_alias(self):
        text = ('struct B{int x;};struct D{struct B*base;int state;};'
                'void f(struct B*b){struct D*d=(struct D*)b;int t;t=b->x;d->state=0;consume(t);}')
        self.assertFalse(self.analyze(text, ['local_value_forwarding'])[1]['groups'])

    def test_initialized_component_snapshots_cross_compound_stores_and_pointer_iteration(self):
        text=('typedef union V{struct{int x,y,z;};int v[3];}V;'
              'struct B{int t[3];struct B*next;};struct D{struct B base;V vel;};'
              'void f(struct B*child){do{struct D*moving=(struct D*)child;'
              'int vy=moving->vel.y;int vz=moving->vel.z;'
              'child->t[0]+=moving->vel.x;child->t[1]+=vy;child->t[2]+=vz;'
              'moving->vel.y=vy-64;moving->vel.z=vz-32;child=child->next;}while(child);}')
        for _ in range(12):
            text,result=self.rewrite(text,['local_value_forwarding','compound_update','precedence_parentheses'],
                extra={'cleanup_layout':{'vectors':{'V':{'components':['x','y','z'],'arrays':['v']}}}})
            if not result['groups']:break
        self.assertNotIn('vy',text)
        self.assertNotIn('vz',text)
        self.assertIn('child->t[1]+=moving->vel.y',text)
        self.assertIn('child->t[2]+=moving->vel.z',text)
        self.assertIn('moving->vel.y -= 64',text)
        self.assertIn('moving->vel.z -= 32',text)
        self.assertFalse(result['groups'])

    def test_native_prefix_owner_field_snapshot_crosses_other_entity_stores_and_isolated_call(self):
        text=('struct B{int t[3];void*handler;};struct D{struct B base;uint32 speed;};int descriptor;'
              'uint32 next(void);void f(struct D*emitter,struct B*child){'
              'uint32 base=emitter->speed;child->t[2]=0;child->t[1]=0;child->t[0]=0;'
              'child->handler=&descriptor;child->t[1]=base+((int)(next()*base)>>15);}')
        facts={'cleanup_layout':{'complete_prefix_owners':['B']},
               'call_effect_contracts':{'next':{'effect':'isolated','signature':'uint32 (void)'}}}
        for _ in range(10):
            text,result=self.rewrite(text,['local_value_forwarding','precedence_parentheses'],extra=facts)
            if not result['groups']:break
        self.assertNotIn('uint32 base',text)
        self.assertEqual(text.count('next()'),1)
        self.assertEqual(text.count('emitter->speed'),2)
        self.assertFalse(result['groups'])

    def test_component_snapshot_stays_before_overlapping_store_or_unknown_call(self):
        for body in ('int y=p->y;p->y+=1;p->x=y;p->z=y;',
                     'int y=p->y;call();p->x=y;p->z=y;',
                     'int y=p->y;p=q;p->x=y;p->z=y;'):
            text='struct P{int x,y,z;};void f(struct P*p,struct P*q){'+body+'}'
            self.assertFalse(self.analyze(text,['local_value_forwarding'])[1]['groups'])

    def test_native_prefix_snapshot_preserves_unsigned_rng_and_same_instance_view(self):
        sdk=Path(__file__).resolve().parents[1]
        node=next((sdk/'emsdk/node').glob('*/node.exe'),None)
        if node is None:self.skipTest('Bundled Node unavailable')
        prefix='struct B{int t[3];};struct D{struct B base;uint32 speed;};uint32 next(void);'
        body=('void f(struct D*p,struct B*q){uint32 temporary=p->speed;'
              'q->t[2]=0;q->t[1]=0;q->t[0]=0;'
              'q->t[1]=temporary+((int)(next()*temporary)>>15);}')
        facts={'cleanup_layout':{'complete_prefix_owners':['B']},
               'call_effect_contracts':{'next':{'effect':'isolated','signature':'uint32 (void)'}}}
        transformed,_=self.rewrite(prefix+body,['local_value_forwarding'],extra=facts)
        self.assertNotIn('temporary',transformed)
        code=('typedef unsigned int uint32;'+prefix+body.replace(' f(', ' original(')
              +transformed[len(prefix):].replace(' f(', ' transformed(')
              +'static uint32 state,events;uint32 next(void){++events;state=state*1664525u+1013904223u;return state;}'
              'int check(void){for(uint32 i=0;i<1024;++i){'
              'struct D a={0},b={0};struct B x={0},y={0};a.speed=b.speed=i*4294967u;'
              'state=i;events=0;original(&a,i&1?&a.base:&x);uint32 s=state,e=events;'
              'state=i;events=0;transformed(&b,i&1?&b.base:&y);'
              'if(s!=state||e!=events||e!=1||a.speed!=b.speed)return 1;'
              'for(int k=0;k<3;++k)if(a.base.t[k]!=b.base.t[k]||x.t[k]!=y.t[k])return 2;}return 0;}')
        with tempfile.TemporaryDirectory(prefix='native-prefix-relay-') as tmp:
            path=Path(tmp)/'case.c';path.write_text(code);wasm=path.with_suffix('.wasm')
            built=subprocess.run([str(self.clang),'--target=wasm32','-O0','-fwrapv','-nostdlib',
                                  '-Wl,--no-entry','-Wl,--export=check',str(path),'-o',str(wasm)],
                                 capture_output=True,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            self.assertEqual(built.returncode,0,built.stderr.decode(errors='replace'))
            run=subprocess.run([str(node),'-e','WebAssembly.instantiate(require("fs").readFileSync(process.argv[1])).then(x=>process.exit(x.instance.exports.check()));',str(wasm)],
                               capture_output=True,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            self.assertEqual(run.returncode,0,run.stderr.decode(errors='replace'))

    def test_native_prefix_owner_requires_reviewed_family_and_nonoverlapping_struct_fields(self):
        prefix='struct B{int x;};struct D{struct B base;int speed;};'
        body='void f(struct D*p,struct B*q){int value=p->speed;q->x=0;q->x=value+value;}'
        self.assertFalse(self.analyze(prefix+body,['local_value_forwarding'])[1]['groups'])
        facts={'cleanup_layout':{'complete_prefix_owners':['B']}}
        out,result=self.rewrite(prefix+body,['local_value_forwarding'],extra=facts)
        self.assertNotIn('int value',out)
        for prefix,body in (
            ('struct B{int x;};union D{struct B base;int speed;};',
             'void f(union D*p,struct B*q){int value=p->speed;q->x=0;q->x=value+value;}'),
            ('struct B{int x;};struct D{struct B*base;int speed;};',body),
            ('struct B{int x;};struct D{struct B base;int speed;};',
             'void f(struct D*p,struct B*q){int value=p->speed;p->speed=0;q->x=value+value;}'),
            ('struct B{int x;};struct D{struct B base;int speed;};',
             'void f(struct D*p,struct B*q){int value=p->speed;call();q->x=value+value;}')):
            self.assertFalse(self.analyze(prefix+body,['local_value_forwarding'],extra=facts)[1]['groups'])

    def test_forward_across_other_containing_fields_of_anonymous_vectors(self):
        text=('typedef union V{struct{int x,y,z;};int v[3];}V;'
              'struct P{V pos;short yaw;void*handler;};int descriptor;'
              'void f(struct P*p){int t;t=p->yaw;p->pos.y=1;p->handler=&descriptor;p->yaw=t+68;}')
        out,_=self.rewrite(text,['local_value_forwarding'])
        self.assertNotIn('int t;',out)
        self.assertIn('p->handler=&descriptor',out)
        unsafe=('struct P{union{int x,y;};};'
                'void f(struct P*p){int t;t=p->x;p->y=1;consume(t);}')
        self.assertFalse(self.analyze(unsafe,['local_value_forwarding'])[1]['groups'])

    def test_forward_initialized_version_keeps_declaration_for_later_shared_call(self):
        text=('struct P{uint32 x;};void f(struct P*p){uint32 temporary=p->x;'
              'p->x=temporary+1;temporary=call();consume(temporary);consume(temporary);}')
        out,_=self.rewrite(text,['local_value_forwarding'])
        self.assertIn('uint32 temporary;',out)
        self.assertNotIn('temporary=p->x',out)
        self.assertIn('p->x=(p->x)+1',out)
        self.assertEqual(out.count('call()'),1)
        self.assertEqual(out.count('consume(temporary)'),2)

    def test_forward_call_result_versions_and_narrowing(self):
        text = 'struct P{uint16 a,b;};void f(struct P*p){uint32 t;t=call();p->a=t;t=call();p->b=t;return;}'
        out, r = self.rewrite(text, ['local_value_forwarding'])
        self.assertIn('p->a=(call())', out)
        text = 'int signed_call(void);void f(uint32*p){uint16 t;t=signed_call();*p=t;}'
        # dereference stores are deliberately outside the stable-lvalue subset
        self.assertFalse(self.analyze(text, ['local_value_forwarding'])[1]['groups'])
        out, _ = self.rewrite('struct P{uint32 a;};int signed_call(void);void f(struct P*p){uint16 t;t=signed_call();p->a=t;}', ['local_value_forwarding'])
        self.assertIn('(uint16)(signed_call())', out)

    def test_forward_independent_local_assignment(self):
        text = 'struct P{int x,y;};void f(struct P*p,int a){uint32 t,b;t=p->x;b=a;p->y=t+b;}'
        out, _ = self.rewrite(text, ['local_value_forwarding'])
        self.assertIn('(uint32)(p->x)', out)

    def test_forward_rejects_alias_call_and_argument_reordering(self):
        for text in (
            'uint32 global;void f(void){uint32 t;t=call();consume(t+global);}',
            'uint32 global;void f(void){uint32 t;t=global;consume(t+call());}',
            'struct P{volatile uint32 x;uint32 y;};void f(struct P*p){uint32 t;t=p->x;p->y=t;}',
            'struct P{uint32 x,y;};void f(struct P*p){uint32 t;t=p->x;if(p->y)p->y=t;consume(t);}'):
            self.assertFalse(self.analyze(text, ['local_value_forwarding'])[1]['groups'])
        out,_=self.rewrite('struct P{uint32 x,y;};void f(struct P*p){uint32 t;t=p->x;p->x=1;p->y=t;}', ['local_value_forwarding'])
        self.assertLess(out.index('p->y ='),out.index('p->x=1'))
        out,_=self.rewrite('struct P{uint32 x,y;};void f(struct P*p){uint32 t,b;t=call();b=p->x;p->y=t;}', ['local_value_forwarding'])
        self.assertLess(out.index('p->y = (call())'),out.index('b=p->x'))

    def test_forward_reused_value_cannot_escape_through_break(self):
        for tail in ('return;', 't=1;'):
            text = 'struct P{uint32 x,y;};void f(struct P*p,uint32 c){uint32 t;while(1){t=p->x;p->y=t;if(c)break;' + tail + '}consume(t);}'
            self.assertFalse(self.analyze(text, ['local_value_forwarding'])[1]['groups'])

    def test_forward_reused_value_cannot_escape_through_catch(self):
        text = 'struct P{uint32 x,y;};void maythrow();void f(P*p){uint32 t;try{t=p->x;p->y=t;maythrow();return;}catch(...){consume(t);}}'
        self.assertFalse(self.analyze(text, ['local_value_forwarding'], cpp=True)[1]['groups'])

    def test_unsigned_compound_update(self):
        out, _ = self.rewrite('struct P{uint32 flags;};void f(struct P*p){p->flags=p->flags|0x400;}', ['compound_update'])
        self.assertIn('p->flags |= 0x400', out)
        for field in ('volatile uint32 flags', 'uint32 flags:4'):
            text = 'struct P{' + field + ';};void f(struct P*p){p->flags=p->flags|1;}'
            self.assertFalse(self.analyze(text, ['compound_update'])[1]['groups'])

    def test_compound_updates_preserve_integer_promotions_and_all_operators(self):
        operations = ('+', '-', '*', '/', '%', '<<', '>>', '&', '|', '^')
        for typ in ('int', 'short', 'unsigned char', 'uint32', 'unsigned long long'):
            text = 'struct P{' + typ + ' value;};'
            text += ''.join('void f' + str(i) + '(struct P*p,int n){p->value=p->value'
                            + op + 'n;}' for i, op in enumerate(operations))
            out, result = self.rewrite(text, ['compound_update'])
            self.assertEqual(len(result['groups']), len(operations))
            for op in operations:
                self.assertIn('p->value ' + op + '= n;', out)
            self.assertFalse(self.analyze(out, ['compound_update'])[1]['groups'])

    def test_compound_updates_handle_ordinary_pointer_paths_and_indices(self):
        text = ('struct P{int value;struct P*next;};void f(struct P*p,int*a,int i,int n){'
                'p->next->value=p->next->value-n;a[i]=a[i]/n;*a=*a*n;}')
        out, result = self.rewrite(text, ['compound_update'])
        self.assertIn('p->next->value -= n;', out)
        self.assertIn('a[i] /= n;', out)
        self.assertIn('*a *= n;', out)
        self.assertFalse(self.analyze(out, ['compound_update'])[1]['groups'])

    def test_compound_updates_keep_effects_qualifiers_cast_domains_and_macros(self):
        for text in ('void f(int*a,int i){a[i++]=a[i++]+1;}',
                     'void f(int*a){*a=*a+call();}',
                     'void f(volatile int*a){*a=*a+1;}',
                     '_Atomic(int) x;void f(void){x=x+1;}',
                     'void f(float*x){*x=*x+1;}',
                     'void f(int x,int y){x=(uint32)x/y;}',
                     'void f(int x,int y){x=x /* retained */ +y;}',
                     '#define UPDATE(x) ((x)=(x)+1)\nvoid f(int x){UPDATE(x);}'):
            self.assertFalse(self.analyze(text, ['compound_update'])[1]['groups'])

    def test_vector_negation_scaling_accepts_promoted_unsigned_narrow_factor_and_narrow_store(self):
        layout = self.vector_layout()
        layout['cleanup_layout']['signed_arithmetic'] = {'no_overflow':True,'vectors':['V']}
        text = ('typedef union V{struct{int x,y,z;};int v[3];uint32 u[3];}V;'
                'struct F{V vel;struct{short vx,vz;}spin;uint16 scale;};'
                'void observe(const void*);void f(struct F*p,short n){observe(&p->spin);p->vel.x=p->vel.x+(int)n*90/4096;'
                'p->vel.z=p->vel.z+n*90/4096;'
                'p->spin.vx=((int)((0-((uint32)p->vel.z))*p->scale)/4096);'
                'p->spin.vz=((int)(p->vel.x*(uint32)p->scale)/4096);}')
        rules = ['signed_vector_arithmetic','compound_update','numeric_casts',
                 'promotion_cast','unary_negation','precedence_parentheses']
        for _ in range(12):
            text, result = self.rewrite(text, rules, extra=layout)
            if not result['groups']:
                break
        self.assertFalse(result['groups'])
        self.assertIn('p->vel.x +=', text)
        self.assertIn('p->vel.z +=', text)
        self.assertNotIn('0-', text)
        self.assertNotIn('uint32)', text)
        self.assertIn('-p->vel.z', text)
        self.assertNotIn('(int)', text)
        for contract in ({'no_overflow':False,'vectors':['V']}, {'no_overflow':True,'vectors':[]}):
            layout['cleanup_layout']['signed_arithmetic'] = contract
            probe = ('typedef union V{struct{int x,y,z;};int v[3];uint32 u[3];}V;'
                     'struct F{V vel;short spin;uint16 scale;};'
                     'void f(struct F*p){p->spin=(int)((0-(uint32)p->vel.z)*p->scale)/4096;}')
            self.assertFalse(self.analyze(probe, ['signed_vector_arithmetic'], extra=layout)[1]['groups'])

    def test_compound_updates_batch_across_nested_blocks_in_original_order(self):
        out, result = self.rewrite('struct P{uint32 f;};void f(struct P*p,uint32 a){p->f=p->f|1;if(a){p->f=p->f&~2u;}else{p->f=p->f^4;}}', ['compound_update'])
        self.assertEqual(len(result['groups']), 1)
        self.assertEqual(len(result['groups'][0]['edits']), 3)
        self.assertIn('p->f |= 1', out)
        self.assertIn('p->f &= ~2u', out)
        self.assertIn('p->f ^= 4', out)

    def test_layout_qualifier_is_a_complete_token(self):
        analyzer = CleanupAnalyzer.__new__(CleanupAnalyzer);analyzer.aliases = {}
        self.assertEqual(analyzer.layout_type({'type':{'qualType':'constellation'}}), 'constellation')
        self.assertEqual(analyzer.layout_type({'type':{'qualType':'const V *'}}), 'V *')

    def test_inline_assembly_function_is_opaque(self):
        _, result = self.analyze('void f(uint32 x){uint32 t;t=x;consume(t);__asm__ volatile("":::"memory");}')
        self.assertFalse(result['groups'])
        self.assertEqual(result['blocked']['opaque_inline_assembly'], 1)

    def test_numeric_casts_cpp_operand_before_implicit_conversion(self):
        unsafe = ('int positive(uint32 x){return (int)(x << 16) > 0 ? 1 : 0;}'
                  'uint32 shift(int x){return (uint32)(x + 1) >> 2;}'
                  'void narrow(uint32 a,uint32 b){consume((int)(short)(a + b));}')
        for rule in ('numeric_casts', 'promotion_cast', 'unsigned_promotion_cast'):
            with self.subTest(rule=rule):
                self.assertEqual(self.rewrite(unsafe, [rule], cpp=True)[0], unsafe)
                safe = 'uint32 sum(uint32 x){return (uint32)(x + 1);}'
                self.assertNotIn('(uint32)', self.rewrite(safe, [rule], cpp=True)[0])

    def test_numeric_casts_keep_one_unsigned_addition_anchor(self):
        text='int f(int a,int b){return (uint32)(a)+(uint32)(b);}'
        for _ in range(4):
            text,r=self.rewrite(text,['numeric_casts'],extra={'twos_complement':True})
            if not r['groups']:break
        self.assertEqual(text.count('(uint32)'),1)
        self.assertFalse(self.analyze('int f(uint32 x){if((int)x<=0)return 1;return 0;}', ['numeric_casts'])[1]['groups'])

    def test_unsigned_suffixes_at_fixed_typed_boundaries(self):
        text='uint32 f(uint32 flags){consume(44u);flags &= ~0x10000u;if((flags & 0x10000u)==0u)return 1u;return 0xFFFFFFFFu;}'
        out,r=self.rewrite(text,['unsigned_literal_suffix'],extra={'twos_complement':True})
        self.assertIn('consume(44)',out)
        self.assertIn('return 1;',out)
        self.assertIn('return 0xFFFFFFFF;',out)
        self.assertNotIn('10000u',out)

    def test_suffix_rejects_signed_comparison_shift_varargs_and_type_observers(self):
        for text in ('int f(int x){return x<1u;}',
                     'uint32 f(void){return 1u<<31;}',
                     'void var(const char*,...);void f(void){var("%u",1u);}',
                     'unsigned f(void){return sizeof(1u);}',
                     'uint32 f(void){return 4294967295u;}'):
            self.assertFalse(self.analyze(text,['unsigned_literal_suffix'],extra={'twos_complement':True})[1]['groups'])

    def test_suffix_constant_shift_keeps_value_and_complete_observer(self):
        text='uint32 f(uint32 x){x|=1u<<4;x|=1u<<14;return x;}uint32 g(void){return 8u>>2;}'
        out,_=self.rewrite(text,['unsigned_literal_suffix'])
        self.assertIn('1<<4',out);self.assertIn('1<<14',out);self.assertIn('8>>2',out)
        self.assertFalse(self.analyze(out,['unsigned_literal_suffix'])[1]['groups'])

    def test_suffix_conditional_branch_observer_keeps_opaque_condition_evaluation(self):
        text=('int probe(void);uint32 f(void*p,int flags){'
              'consume(p?6u:7u);consume((flags<0&&probe())?2u:0u);return probe()?3u:4u;}')
        out,_=self.rewrite(text,['unsigned_literal_suffix'])
        self.assertNotRegex(out,r'\b[023467]u\b')
        self.assertEqual(out.count('probe()'),text.count('probe()'))
        self.assertIn('flags<0&&probe()',out)
        self.assertFalse(self.analyze(out,['unsigned_literal_suffix'])[1]['groups'])

    def test_suffix_conditional_branch_preserves_signed_domain_and_observers(self):
        for text in ('int f(void*p){return (p?1u:2)>-1;}',
                     'uint32 f(void*p,int x){return x+(p?1u:2);}',
                     'uint32 f(void*p){return (p?1u:2)<<31;}',
                     'int f(int x){return x<1u?10:20;}',
                     'void var(const char*,...);void f(void*p){var("%u",p?1u:2);}',
                     'int f(void*p){return _Generic((p?1u:2),unsigned:1,default:0);}'):
            self.assertFalse(self.analyze(text,['unsigned_literal_suffix'])[1]['groups'])

    def test_suffix_conditional_branches_keep_joint_unsigned_anchor(self):
        text='uint32 f(void*p,int x){return x+(p?1u:2u);}'
        out,_=self.rewrite(text,['unsigned_literal_suffix'])
        self.assertRegex(out,r'\b[12]u\b')

    def test_suffix_conditional_execution_preserves_short_circuit_and_event_order(self):
        sdk=Path(__file__).resolve().parents[1];node=next((sdk/'emsdk/node').glob('*/node.exe'),None)
        if node is None:self.skipTest('Bundled Node unavailable')
        declarations='uint32 probe(void);void observe(uint32);'
        function=('uint32 f(int flag,void*p){observe((flag<0&&probe())?13u:7u);'
                  'observe(p?(probe()?17u:19u):23u);return probe()?29u:31u;}')
        current=declarations+function
        for _ in range(4):
            current,result=self.rewrite(current,['unsigned_literal_suffix'])
            if not result['groups']:break
        else:self.fail('Conditional suffix fixture did not converge')
        self.assertNotRegex(current,r'\b(?:13|7|17|19|23|29|31)u\b')
        source=('typedef unsigned int uint32;'+declarations+function.replace(' f(', ' original(')
                +current[len(declarations):].replace(' f(', ' transformed(')
                +'static uint32 state,events,trace;uint32 probe(void){state=state*1664525u+1013904223u;'
                '++events;trace=trace*33u+5u;return state&1u;}void observe(uint32 x){trace=trace*33u+x;}'
                'int check(void){int sentinel=1;for(int i=-128;i<128;++i){for(int p=0;p<2;++p){'
                'state=i+129;events=trace=0;uint32 a=original(i,p?&sentinel:0),s=state,e=events,t=trace;'
                'state=i+129;events=trace=0;uint32 b=transformed(i,p?&sentinel:0);'
                'if(a!=b||s!=state||e!=events||t!=trace)return 1;}}return 0;}')
        with tempfile.TemporaryDirectory(prefix='conditional-suffix-') as tmp:
            path=Path(tmp)/'case.c';path.write_text(source);wasm=path.with_suffix('.wasm')
            built=subprocess.run([str(self.clang),'--target=wasm32','-O0','-nostdlib','-Wl,--no-entry',
                                  '-Wl,--export=check',str(path),'-o',str(wasm)],capture_output=True,
                                 creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            self.assertEqual(built.returncode,0,built.stderr.decode(errors='replace'))
            run=subprocess.run([str(node),'-e','WebAssembly.instantiate(require("fs").readFileSync(process.argv[1])).then(x=>process.exit(x.instance.exports.check()?1:0));',str(wasm)],
                               capture_output=True,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            self.assertEqual(run.returncode,0,run.stderr.decode(errors='replace'))

    def test_suffix_constant_shift_preserves_overflow_order_and_type_observers(self):
        for text in ('uint32 f(void){return 1u<<31;}',
                     'int f(int x){return x<(1u<<4);}',
                     'uint32 f(void){return -1u>>1;}',
                     'uint32 f(void){return sizeof(1u<<4);}',
                     'void var(const char*,...);void f(void){var("%u",1u<<4);}'):
            self.assertFalse(self.analyze(text,['unsigned_literal_suffix'])[1]['groups'])

    def test_suffix_proves_local_conversions_inside_complex_observers(self):
        text = ('uint32 f(uint32 x,int*p){'
                'if((x & 16u)!=0u && p)return 1;'
                'consume(p ? 8u : x);return (x<<2u)+(uint32)3u;}')
        out = text
        for _ in range(4):
            out,result = self.rewrite(out,['unsigned_literal_suffix'])
            if not result['groups']:break
        for token in ('16u','0u','8u','2u','3u'):self.assertNotIn(token,out)
        self.assertIn('x<<2',out)
        for bad in ('int f(int x,int*p){return (x<1u)&&p;}',
                    'uint32 f(uint32 n){return 1u<<n;}',
                    'uint32 f(int x){return x+1u;}',
                    'uint32 f(int x){return x/(1u);}',
                    'int f(int x){return sizeof(x+1u);}'):
            self.assertFalse(self.analyze(bad,['unsigned_literal_suffix'])[1]['groups'])

    def test_suffix_preserves_comparison_values_and_same_width_equality(self):
        text = ('int f(uint16 x,int y,int*p){'
                'return (x<20u)&&(x>=2u)&&(y==0u)&&(y!=7u)&&(p!=0u);}')
        out,_ = self.rewrite(text,['unsigned_literal_suffix'],extra={'twos_complement':True})
        self.assertNotRegex(out,r'\b(?:20|2|0|7)u\b')
        for bad in ('int f(int y){return y<20u;}',
                    'int f(int y){return y>=0u;}',
                    'int f(short y){return y<2u;}',
                    'int f(long long y){return y==-1u;}'):
            self.assertFalse(self.analyze(bad,['unsigned_literal_suffix'],extra={'twos_complement':True})[1]['groups'])

    def test_suffix_null_pointer_retains_cpp_overload_and_macro_spelling(self):
        text = 'void*f(void){void*p=0u;if(p==0u)return 0u;return p;}'
        out,_ = self.rewrite(text,['unsigned_literal_suffix'])
        self.assertNotIn('0u',out)
        # the unsigned overload must remain selected
        self.assertFalse(self.analyze('void choose(uint32);void choose(void*);void f(){choose(0u);}',
                                      ['unsigned_literal_suffix'],cpp=True)[1]['groups'])

    def test_suffix_local_conversion_rejects_unmodeled_bitfield_promotion(self):
        text = 'struct P{uint32 bits:31;};uint32 f(struct P*p){return p->bits*2u;}'
        self.assertFalse(self.analyze(text,['unsigned_literal_suffix'])[1]['groups'])

    def test_suffix_pointer_offset_keeps_stride_and_integer_value(self):
        text = 'char *f(char*p,uint32 i){consume(p[2u]);return p+(i+4u);}'
        out, _ = self.rewrite(text, ['unsigned_literal_suffix'])
        self.assertIn('p[2]', out)
        self.assertIn('p+(i+4)', out)
        out, _ = self.rewrite('char*f(char*p){return 4u+p;}', ['unsigned_literal_suffix'])
        self.assertIn('return 4+p;', out)
        bad = 'char*f(char*p,int i){return p+(i+1u);}'
        self.assertFalse(self.analyze(bad, ['unsigned_literal_suffix'])[1]['groups'])

    def test_joint_suffix_removal_preserves_an_unsigned_ring_anchor(self):
        text='uint32 f(int a,int b){return (a+0u)+(b+0u);}'
        out,r=self.rewrite(text,['unsigned_literal_suffix'],extra={'twos_complement':True})
        self.assertGreaterEqual(out.count('0u'),1)

    def test_suffix_local_proofs_keep_joint_unsigned_anchors_and_macro_arguments(self):
        text = ('#define SPELL(x) #x\nconst char*s=SPELL(1u);'
                'uint32 f(int a,int b){return (a+0u)+(b+0u);}')
        out,_ = self.rewrite(text,['unsigned_literal_suffix'],extra={'twos_complement':True})
        self.assertIn('SPELL(1u)',out)
        self.assertGreaterEqual(out[out.index('uint32 f'):].count('0u'),1)
        text = 'uint32 f(uint32 x,int*p){return p ? (x+1u) : 2u;}'
        out,_ = self.rewrite(text,['unsigned_literal_suffix'])
        self.assertIn('x+1',out)
        self.assertNotIn('2u',out)

    def test_suffix_consensus_is_independent_of_other_platform_expressions(self):
        text = ('uint32 f(uint32 x){consume(1u);\n#ifdef NATIVE\nconsume(2u);\n#endif\n'
                'x=3u;return (x & 4u)==0u;}')
        data, native = self.analyze(text, ['unsigned_literal_suffix'], flags=('-DNATIVE',))
        _, web = self.analyze(text, ['unsigned_literal_suffix'])
        groups = consensus({'native': native, 'web': web})
        out = apply_edits(data, groups).decode()[len(PRELUDE):]
        self.assertIn('consume(1)', out)
        self.assertIn('x=3;', out)
        self.assertIn('(x & 4)==0', out)
        self.assertIn('consume(2u)', out)
        self.assertFalse(consensus({
            'native': self.analyze(out, ['unsigned_literal_suffix'], flags=('-DNATIVE',))[1],
            'web': self.analyze(out, ['unsigned_literal_suffix'])[1]}))

    def test_suffix_consensus_preserves_macro_observers_and_joint_anchors(self):
        text = ('#ifdef NATIVE\nvoid observe(uint32);\n#else\n'
                '#define observe(x) consume(sizeof(#x))\n#endif\n'
                'uint32 f(int a,int b){consume(9u);observe(1u);return (a+0u)+(b+0u);}')
        data, native = self.analyze(text, ['unsigned_literal_suffix'], flags=('-DNATIVE',), extra={'twos_complement':True})
        _, web = self.analyze(text, ['unsigned_literal_suffix'], extra={'twos_complement':True})
        out = apply_edits(data, consensus({'native': native, 'web': web})).decode()[len(PRELUDE):]
        self.assertIn('consume(9)', out)
        self.assertIn('observe(1u)', out)
        self.assertGreaterEqual(out.count('0u'), 1)

    def test_suffix_does_not_change_cpp_overload(self):
        text='void overloaded(int);void overloaded(uint32);void f(){overloaded(1u);}'
        self.assertFalse(self.analyze(text,['unsigned_literal_suffix'],cpp=True)[1]['groups'])
        mixed='extern "C" void mixed(uint32);void mixed(int);void f(){mixed(1u);}'
        self.assertFalse(self.analyze(mixed,['unsigned_literal_suffix'],cpp=True)[1]['groups'])

    def test_parentheses_use_precedence_and_preserve_required_grouping(self):
        text='int f(int a,int b){if((a!=0)&&((int)(call())<=0))return (a);return a*(a+b);}'
        for _ in range(4):
            text,r=self.rewrite(text,['precedence_parentheses'])
            if not r['groups']:break
        self.assertIn('if(a!=0&&(int)call()<=0)',text)
        self.assertIn('a*(a+b)',text)
        self.assertNotIn('return (a)',text)

    def test_logical_leftmost_narrow_counter(self):
        text='struct P{uint16 t[2];};void f(struct P*p){uint32 t;t=p->t[1]-1;p->t[1]=t;if((t&65535)!=0 || (int)p->t[0]==0)return;}'
        out,_=self.rewrite(text,['unsigned_counter_mask'])
        self.assertIn('p->t[1] != 0 ||',out)
        self.assertIn('--p->t[1]',out)
        bad=text.replace('(t&65535)!=0 ||','call() || (t&65535)!=0 ||')
        self.assertFalse(self.analyze(bad,['unsigned_counter_mask'])[1]['groups'])

    def test_small_vector_copy_prefers_typed_view(self):
        text='typedef union V{struct{int x,y,z;};int v[3];uint32 u[3];}V;struct M{union{int t[3];V translation;};};void*memcpy(void*,const void*,unsigned long);void f(struct M*m,V*p){memcpy(m->t,p->v,sizeof(m->t));}'
        layout=self.vector_layout();layout['cleanup_layout']['array_views']={'M':{'t':{'member':'translation','vector':'V'}}};layout['cleanup_layout']['standard_memcpy']=True
        out,_=self.rewrite(text,['small_vector_copy'],extra=layout)
        self.assertIn('m->translation = *p',out)
        self.assertFalse(self.analyze(text.replace('sizeof(m->t)','4'),['small_vector_copy'],extra=layout)[1]['groups'])

    def test_tiny_copy_keeps_conditional_grouping(self):
        text='void*memcpy(void*,const void*,unsigned long);void f(int flag){int a[3],b[3];if(flag)memcpy(a,b,sizeof(a));else consume(1);}'
        layout={'cleanup_layout':{'standard_memcpy':True},'twos_complement':True}
        out,_=self.rewrite(text,['small_vector_copy'],extra=layout)
        self.assertIn('if(flag){',out)
        self.assertIn('a[2] = b[2];\n}else',out)
        self.assertNotIn('memcpy(a',out)

    def test_vector_loop_keeps_conditional_grouping(self):
        text='typedef union V{struct{int x,y,z;};int v[3];uint32 u[3];}V;void f(V*d,V*s,uint32 c){if(c)for(uint32 i=0;i<3;++i)d->v[i]=s->v[i];else consume(1);}'
        out,_=self.rewrite(text,['vector_components'],extra=self.vector_layout())
        self.assertIn('if(c){',out)
        self.assertIn('d->z=s->z;\n}else',out)

    def test_copy_loop_index_observed_afterwards_is_preserved(self):
        text='typedef union V{struct{int x,y,z;};int v[3];uint32 u[3];}V;struct A{V pos;};struct B{V pos;};void f(struct A*a,struct B*b){uint32 i;for(i=0;i<3;++i)a->pos.v[i]=b->pos.v[i];consume(i);}'
        self.assertFalse(self.analyze(text,['bounded_copy_chain'],extra=self.vector_layout())[1]['groups'])

    def test_compact_spacing_and_deleted_lines(self):
        from refactor_c_spacing import compact_function,expand_deleted_lines
        text='void f(void){\n\ncall();\n\n/* keep\n\ncomment */\nconsume(1);\n}\n'
        out,count=compact_function(text)
        self.assertEqual(count,2)
        self.assertIn('/* keep\n\ncomment */',out)
        self.assertEqual(compact_function('void f(){\n\nconsume(__LINE__);\n}')[1],0)
        raw=b'void f(){\r\n    temp=1;\r\n    call();\r\n}'
        a=raw.index(b'temp');b=raw.index(b';')+1
        g=expand_deleted_lines(raw,{'edits':[[a,b,'']]})
        self.assertEqual(raw[:g['edits'][0][0]]+raw[g['edits'][0][1]:],b'void f(){\r\n    call();\r\n}')

    def test_narrow_array_sentinel_predicates(self):
        for comparison in ('==0xffffu', '!=0xffffu', '!=0'):
            text = 'struct P{uint16 t[2];};void f(struct P*p){uint32 t;t=p->t[0]-1;p->t[0]=t;if((t&65535)' + comparison + ')consume(1);}'
            out, _ = self.rewrite(text, ['unsigned_counter_mask'])
            self.assertIn('--p->t[0]', out)
            self.assertNotIn('&65535', out)
        self.assertFalse(self.analyze('struct P{uint16 t[2];};void f(struct P*p,uint32 i){uint32 t;t=p->t[i]-1;p->t[i]=t;if((t&65535)!=65535)consume(t);}', ['unsigned_counter_mask'])[1]['groups'])

    def test_guarded_result_keeps_signed_cast_and_short_circuit(self):
        out, _ = self.rewrite('void f(uint32 a){uint32 r;if(a){r=call();if((int)r<=0)return;}}', ['guarded_result_fold'])
        self.assertIn('(int)(call())<=0', out)
        self.assertIn('&&', out)
        self.assertNotIn('uint32 r', out)
        for text in ('void f(uint32 a){uint32 r;if(a){r=call();if((int)r<=0)return;}consume(r);}',
                     'uint32 g;void f(uint32 a){uint32 r;if(a){r=call();if(r<=g)return;}}',
                     'void f(uint32 a){uint32 r;if(a){r=call();consume(1);if(r==0)return;}}'):
            self.assertFalse(self.analyze(text, ['guarded_result_fold'])[1]['groups'])

    def vector_layout(self):
        return {'cleanup_layout': {'vectors': {'V': {'components': ['x','y','z'], 'arrays': ['v','u']}},
               'disjoint': [[['A','pos.v'],['B','pos.v']], [['A','pos.v'],['A','t']]]}, 'twos_complement': True}

    def test_bounded_copy_chain_then_aggregate(self):
        text = 'typedef union V{struct{int x,y,z;};int v[3];uint32 u[3];}V;struct A{V pos;int t[3];};struct B{V pos;};void f(struct A*a,const struct B*b){uint32 i,c[3];for(i=0;i<3;++i)c[i]=b->pos.v[i];for(i=0;i<3;++i)a->pos.v[i]=c[i];}'
        for _ in range(4):
            text, r = self.rewrite(text, ['bounded_copy_chain'], extra=self.vector_layout())
            if not r['groups']:
                break
        self.assertIn('a->pos = b->pos;', text)
        self.assertNotIn('c[3]', text)
        self.assertNotIn('for(', text)

    def test_copy_chain_unknown_overlap_and_conversion_barrier(self):
        for text in ('void f(int*a,int*b){uint32 i,c[3];for(i=0;i<3;++i)c[i]=a[i];for(i=0;i<3;++i)b[i]=c[i];}',
                     'void f(uint32*a,uint32*b){uint32 i;uint16 c[3];for(i=0;i<3;++i)c[i]=a[i];for(i=0;i<3;++i)b[i]=c[i];}',
                     'void f(volatile int*a,int*b){uint32 i,c[3];for(i=0;i<3;++i)c[i]=a[i];for(i=0;i<3;++i)b[i]=c[i];}'):
            self.assertFalse(self.analyze(text, ['bounded_copy_chain'], extra={'twos_complement':True})[1]['groups'])

    def test_reused_snapshot_and_anonymous_member_path(self):
        text = 'typedef union V{struct{int x,y,z;};int v[3];uint32 u[3];}V;struct A{V pos;union{struct{int t[3];};};};struct B{V pos;};void f(struct A*a,const struct B*b){uint32 i,c[3];for(i=0;i<3;++i)c[i]=b->pos.v[i];for(i=0;i<3;++i)a->pos.v[i]=c[i];for(i=0;i<3;++i)c[i]=a->pos.v[i];for(i=0;i<3;++i)a->t[i]=c[i];}'
        for _ in range(6):
            text, r = self.rewrite(text, ['bounded_copy_chain'], extra=self.vector_layout())
            if not r['groups']:
                break
        self.assertIn('a->pos = b->pos;', text)
        self.assertNotIn('c[3]', text)
        self.assertIn('a->t[0] = a->pos.v[0]', text)

    def test_copy_chain_rejects_exposed_local_array(self):
        text = 'void expose(int*);int *get(void);void f(void){uint32 i;int c[3],d[3];expose(&d[0]);for(i=0;i<3;++i)c[i]=get()[i];for(i=0;i<3;++i)d[i]=c[i];}'
        out,_=self.rewrite(text,['bounded_copy_chain'])
        self.assertIn('c[i]=get()[i]',out)

    def test_vector_loop_becomes_ordered_component_statements(self):
        text = 'typedef union V{struct{int x,y,z;};int v[3];uint32 u[3];}V;void take(V*);void f(V*p){V d;for(uint32 i=0;i<3;++i)d.v[i]=(uint32)p->v[i]<<4;take(&d);}'
        out,_=self.rewrite(text,['vector_components'],extra=self.vector_layout())
        self.assertNotIn('for(',out)
        self.assertIn('d.x=(uint32)p->x<<4;',out)
        self.assertIn('d.y=(uint32)p->y<<4;',out)
        self.assertIn('d.z=(uint32)p->z<<4;',out)
        bad=text.replace('d.v[i]=(uint32)p->v[i]<<4','d.v[i]=(uint32)p->v[i++]<<4')
        self.assertFalse(self.analyze(bad,['vector_components'],extra=self.vector_layout())[1]['groups'])

    def test_unsigned_lane_source_is_not_changed_to_signed(self):
        text = 'typedef union V{struct{int x,y,z;};int v[3];uint32 u[3];}V;void take(V*);void f(V*p){V d;for(uint32 i=0;i<3;++i)d.u[i]=p->u[i]+1;take(&d);}'
        out,_=self.rewrite(text,['vector_components'],extra=self.vector_layout())
        self.assertIn('d.u[0]=p->u[0]+1;',out)
        self.assertNotIn('p->x',out)

    def test_cpp_record_copy_is_not_assumed_trivial(self):
        text = 'struct V{int v[3];V&operator=(const V&);};struct A{V pos;};struct B{V pos;};void f(A*a,B*b){uint32 i;for(i=0;i<3;++i)a->pos.v[i]=b->pos.v[i];}'
        self.assertFalse(self.analyze(text, ['bounded_copy_chain'], cpp=True, extra=self.vector_layout())[1]['groups'])

    def test_component_array_forwarding_preserves_conversion_and_address_loans(self):
        text='struct P{int x,y;};void f(struct P*p){uint32 temporary[2];temporary[0]=p->x;p->y=temporary[0]+1;}'
        out,_=self.rewrite(text,['local_array_forwarding'])
        self.assertNotIn('temporary',out)
        self.assertIn('(uint32)(p->x)',out)
        for suffix in ('consume(temporary[0]);','expose(&temporary[0]);'):
            bad='void expose(uint32*);'+text.replace('temporary[0]=p->x;','temporary[0]=p->x;'+suffix)
            self.assertFalse(self.analyze(bad,['local_array_forwarding'])[1]['groups'])

    def test_vector_loop_external_index_requires_dead_live_out_and_preserves_sibling(self):
        prefix='typedef union V{struct{int x,y,z;};int v[3];uint32 u[3];}V;'
        text=prefix+'void f(V*p){uint32 i,j;for(i=0;i<3;++i)p->v[i]+=1;for(j=0;j<3;++j)p->v[j]+=2;for(j=0;j<4;++j)consume(j);}'
        out,_=self.rewrite(text,['vector_components'],extra=self.vector_layout())
        self.assertIn('uint32 j;',out);self.assertNotIn('for(i=',out)
        self.assertEqual(out.count('for('),1)
        for bad in (prefix+'void f(V*p){uint32 i;for(i=0;i<3;++i)p->v[i]+=1;consume(i);}',
                    prefix+'uint32 i;void f(V*p){for(i=0;i<3;++i)p->v[i]+=1;}',
                    prefix+'void f(V*p){for(_Bool i=0;i<3;++i)p->v[i]+=1;}'):
            self.assertFalse(self.analyze(bad,['vector_components'],extra=self.vector_layout())[1]['groups'])

    def test_vector_snapshot_pipeline_removes_scalar_and_array_relays(self):
        layout=self.vector_layout()
        layout['cleanup_layout']['signed_arithmetic']={'no_overflow':True,'vectors':['V'],'arrays':[['A','t']]}
        text=('typedef union V{struct{int x,y,z;};int v[3];uint32 u[3];}V;struct A{V pos;int t[3];};'
              'void f(struct A*a,const struct A*b){V delta,absolute;uint32 i,c[3],temporary;'
              'for(i=0;i<3;++i){temporary=b->pos.v[i];c[i]=a->pos.v[i];delta.v[i]=temporary-c[i];}'
              'for(i=0;i<3;++i){absolute.v[i]=delta.v[i]<0?(int)(0u-delta.v[i]):delta.v[i];}'
              'a->pos.x+=delta.x/32;for(i=0;i<3;++i)c[i]=a->pos.v[i];for(i=0;i<3;++i)a->t[i]=c[i];'
              'consume(absolute.x);for(i=0;i<4;++i)consume(i);}')
        rules=['bounded_copy_chain','vector_components','local_array_forwarding','local_value_forwarding',
               'signed_vector_arithmetic','numeric_casts','vector_named_components']
        for _ in range(16):
            out,result=self.rewrite(text,rules,extra=layout)
            text=out
            if not result['groups']:break
        self.assertNotIn('c[',text);self.assertNotIn('temporary',text)
        self.assertIn('-delta.x',text);self.assertIn('-delta.y',text);self.assertIn('-delta.z',text)
        self.assertEqual(text.count('for('),1)
        self.assertIn('a->t[0]',text)

    def test_narrow_store_reuse_rejects_bitfield_truncation(self):
        text='struct S{uint16 idx:4;};uint32 f(struct S*s,uint32 index){s->idx=index+1;return (uint16)(index+1);}'
        self.assertFalse(self.analyze(text,['narrow_store_reuse'])[1]['groups'])

    def test_vector_difference_snapshot_pipeline_reaches_fixed_point(self):
        layout=self.vector_layout()
        layout['twos_complement']=True
        layout['cleanup_layout']['signed_arithmetic']={'no_overflow':True,'vectors':['V']}
        text=('typedef union V{struct{int x,y,z;};int v[3];uint32 u[3];}V;'
              'uint32 length(const V*);uint32 f(const V*a,const V*b){V delta;'
              'uint32 i;int component0,component1;for(i=0;i<3;++i){'
              'component0=a->v[i];component1=b->v[i];'
              'delta.v[i]=(uint32)component0-(uint32)component1;}return length(&delta);}')
        for _ in range(16):
            text,result=self.rewrite(text,extra=layout)
            if not result['groups']:break
        self.assertFalse(result['groups'],'cleanup must reach a fixed point')
        self.assertNotIn('component',text)
        self.assertNotIn('for(',text)
        for axis in 'xyz':
            self.assertRegex(text,rf'delta\.{axis}\s*=\s*a->{axis}\s*-\s*b->{axis};')
        self.assertIn('return length(&delta);',text)

    def test_persistent_frontend_cache_survives_rule_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp);source, cfg, report = self.project(root)
            first = self.invoke(root, cfg, report)
            config = json.loads(cfg.read_text());config['cleanup_rules'] = ['adjacent_relay'];cfg.write_text(json.dumps(config))
            second = self.invoke(root, cfg, report)
            self.assertEqual(first['frontend_parses'], 2)
            self.assertEqual(second['frontend_parses'], 0)
            self.assertEqual(second['frontend_cache_hits'], 2)

    def test_analysis_cache_reuses_proposals_and_rechecks_applied_source(self):
        import refactor_c_cleanup as module
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp);source, cfg, report = self.project(root)
            first = self.invoke(root, cfg, report)
            with patch.object(module, 'cached_frontend', side_effect=AssertionError('unexpected AST load')):
                second = self.invoke(root, cfg, report)
            self.assertEqual(first['passes'], second['passes'])
            self.assertEqual(second['analysis_cache_hits'], 2)
            self.assertEqual(second['analysis_runs'], 0)
            self.assertEqual(second['frontend_cache_hits'], 0)
            applied = self.invoke(root, cfg, report, '--apply')
            self.assertNotIn('(void)call', source.read_text())
            self.assertEqual(applied['state'], 'FIXED_POINT')
            self.assertEqual(applied['analysis_cache_hits'], 2)
            self.assertEqual(applied['analysis_runs'], 2)
            self.assertEqual(applied['frontend_parses'], 2)

    def test_analysis_cache_invalidates_source_headers_rules_and_implementation(self):
        import refactor_c_cleanup as module
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp);source, cfg, report = self.project(root, '#include "facts.h"\nvoid f(void){}')
            header = root / 'src/facts.h';header.write_text('#define FACT 1\n')
            config = json.loads(cfg.read_text());config['header_roots'] = [str(root / 'src')];cfg.write_text(json.dumps(config))
            self.invoke(root, cfg, report)
            self.assertEqual(self.invoke(root, cfg, report)['analysis_cache_hits'], 2)
            for path, addition in ((source, '\n'), (header, '#define OTHER 2\n')):
                path.write_text(path.read_text() + addition)
                changed = self.invoke(root, cfg, report)
                self.assertEqual(changed['analysis_runs'], 2)
                self.assertEqual(changed['frontend_parses'], 2)
            config['cleanup_rules'] = ['loop_braces'];cfg.write_text(json.dumps(config))
            changed = self.invoke(root, cfg, report)
            self.assertEqual(changed['analysis_runs'], 2)
            self.assertEqual(changed['frontend_cache_hits'], 2)
            with patch.dict(module.ANALYSIS_IMPLEMENTATION, {'refactor_c_flow.py': '0' * 64}):
                changed = self.invoke(root, cfg, report)
            self.assertEqual(changed['analysis_runs'], 2)
            self.assertEqual(changed['frontend_cache_hits'], 2)

    def test_analysis_cache_never_hides_failure_or_stale_review_contract(self):
        import refactor_c_cleanup as module
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp);source, cfg, report = self.project(root);before = source.read_bytes()
            evidence = root / 'review.json';evidence.write_text('reviewed')
            config = json.loads(cfg.read_text());config['cleanup_layout'] = {'evidence': [
                {'path': 'review.json', 'sha256': hashlib.sha256(evidence.read_bytes()).hexdigest()}]}
            cfg.write_text(json.dumps(config))
            with patch.object(module, 'parse_source', side_effect=RuntimeError('transient analysis failure')):
                failed = self.invoke(root, cfg, report)
            self.assertEqual(failed['state'], 'PARTIAL_DRY_RUN')
            fresh = self.invoke(root, cfg, report)
            self.assertEqual(fresh['analysis_cache_hits'], 0)
            self.assertEqual(fresh['analysis_runs'], 2)
            self.assertEqual(self.invoke(root, cfg, report)['analysis_cache_hits'], 2)
            evidence.write_text('changed')
            with self.assertRaises(ValueError):
                self.invoke(root, cfg, report, '--apply')
            self.assertEqual(source.read_bytes(), before)

    def test_external_solver_configuration_bypasses_analysis_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp);source, cfg, report = self.project(root)
            config = json.loads(cfg.read_text());config['cbmc'] = {'expressions': False};cfg.write_text(json.dumps(config))
            self.invoke(root, cfg, report)
            again = self.invoke(root, cfg, report)
            self.assertEqual(again['analysis_cache_hits'], 0)
            self.assertEqual(again['analysis_runs'], 2)
            self.assertEqual(again['frontend_cache_hits'], 2)

    def test_following_frontend_failure_rolls_back_only_owned_output(self):
        import refactor_c_cleanup as module
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp);source, cfg, report = self.project(root, profiles=1);original = source.read_bytes()
            actual = module.parse_source
            def failing(path, *args, **kwargs):
                if b'(void)call' not in path.read_bytes():
                    raise RuntimeError('injected frontend failure')
                return actual(path, *args, **kwargs)
            with patch.object(module, 'parse_source', side_effect=failing):
                with self.assertRaises(RuntimeError):
                    self.invoke(root, cfg, report, '--apply')
            self.assertEqual(source.read_bytes(), original)
            self.assertTrue(json.loads(report.read_text())['rolled_back'])

    def test_readonly_frontend_errors_preserve_complete_profile_candidates(self):
        for broken in ('void bad(void){missing();}', '#ifdef _DEBUG\n#error bad debug profile\n#endif\nvoid bad(void){}'):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp);source, cfg, report = self.project(root)
                bad = root / 'src/bad.c';bad.write_text(broken)
                config = json.loads(cfg.read_text());config['sources'].append('src/bad.c');cfg.write_text(json.dumps(config))
                before = source.read_bytes(), bad.read_bytes()
                result = self.invoke(root, cfg, report)
                self.assertEqual(result['state'], 'PARTIAL_DRY_RUN')
                self.assertTrue(result['frontend_errors'])
                details = {s['source']: s for s in result['passes'][0]['sources']}
                self.assertTrue(details['src/unit.c']['groups'])
                self.assertFalse(details['src/bad.c']['groups'])
                self.assertTrue(details['src/bad.c']['deferred']['incomplete_frontend_profiles'])
                self.assertEqual((source.read_bytes(), bad.read_bytes()), before)
                with self.assertRaises(RuntimeError):
                    self.invoke(root, cfg, report, '--apply')
                self.assertEqual((source.read_bytes(), bad.read_bytes()), before)

    def test_header_drift_blocks_apply_but_not_readonly_inventory(self):
        import refactor_c_cleanup as module
        for apply in (False, True):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp);source, cfg, report = self.project(root, profiles=1);original = source.read_bytes()
                header = root / 'src/types.h';header.write_text('/* first */')
                config = json.loads(cfg.read_text());config['header_roots'] = [str(root / 'src')];cfg.write_text(json.dumps(config))
                actual = module.parse_source
                def changed(*args, **kwargs):
                    result = actual(*args, **kwargs);header.write_text('/* externally changed */');return result
                with patch.object(module, 'parse_source', side_effect=changed):
                    if apply:
                        with self.assertRaises(ValueError):
                            self.invoke(root, cfg, report, '--apply')
                    else:
                        self.assertIn('HEADER_DRIFT', self.invoke(root, cfg, report)['state'])
                self.assertEqual(source.read_bytes(), original)

    def test_pass_limit_does_not_leave_unparsed_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp);source, cfg, report = self.project(root);before = source.read_bytes()
            self.assertEqual(self.invoke(root, cfg, report, '--apply', '--max-passes', '1')['state'], 'PASS_LIMIT_REQUIRES_CONTINUATION')
            self.assertEqual(source.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
