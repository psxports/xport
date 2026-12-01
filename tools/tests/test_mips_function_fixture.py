import struct
import unittest

from tools.mips_function_fixture import MipsFunctionFixture


class MipsFunctionFixtureTests(unittest.TestCase):
    def test_scratchpad_is_separate_with_explicit_cached_alias(self):
        original = bytes([0xa5]) * 1024
        machine = MipsFunctionFixture(b'', 0x80010000, bytes(1024), [0] * 32,
                                      allow_ram_aliases=True, scratchpad=original)
        machine.access(0x1f8003fc, 0x12345678)
        self.assertEqual(machine.access(0x9f8003fc), 0x12345678)
        self.assertEqual(machine.memory, bytes(1024))
        self.assertEqual(original, bytes([0xa5]) * 1024)
        self.assertEqual(machine.events, [(0x1f8003fc, 0x12345678, 1), (0x9f8003fc, 0x12345678, 0)])
        for address in (0x1f800400, 0x9f800400, 0xbf800000, 0x1f801000, 0x1f800001):
            with self.subTest(address=address), self.assertRaises(ValueError):
                machine.access(address)
        for size in (0, 1023, 1025):
            with self.subTest(size=size), self.assertRaisesRegex(ValueError, 'exactly 1024'):
                MipsFunctionFixture(b'', 0, b'', [0] * 32, scratchpad=bytes(size))
        with self.assertRaises(ValueError):
            MipsFunctionFixture(b'', 0, b'', [0] * 32).access(0x1f800000)

    def test_lwc2_reads_before_hook_and_preserves_unwritten_z(self):
        registers = [0] * 32
        registers[4], registers[31] = 0x1f800020, 0xbfc00000
        scratch = bytearray(1024)
        struct.pack_into('<I', scratch, 0x20, 0xFEDC1234)
        data = {1: 0x76543210};observed = []
        words = [0xc8800000, 0x4a480012, 0x03e00008, 0]
        def write(index, value):
            observed.append(('write', index, value, list(machine.events)))
            data[index] = value
        def execute(command):observed.append(('execute', command, dict(data)))
        machine = MipsFunctionFixture(struct.pack('<4I', *words), 0x80010000, b'', registers,
                                      scratchpad=scratch, cop2_data_write=write, cop2_execute=execute)
        machine.execute(0x80010000)
        self.assertEqual(observed, [('write', 0, 0xFEDC1234, [(0x1f800020, 0xFEDC1234, 0)]),
                                    ('execute', 0x480012, {0: 0xFEDC1234, 1: 0x76543210})])

    def test_lwc2_pending_cpu_load_delay_and_failure_order(self):
        registers = [0] * 32
        registers[4], registers[31] = 0x80000000, 0xbfc00000
        words = [0x8c840000, 0xc89f0004, 0xc8800000, 0x03e00008, 0]
        calls = []
        machine = MipsFunctionFixture(struct.pack('<5I', *words), 0x80010000,
                                      struct.pack('<3I', 0x80000008, 0xABCDEF01, 0x12345678), registers,
                                      cop2_data_write=lambda index, value:calls.append((index, value)))
        machine.execute(0x80010000)
        self.assertEqual(calls, [(31, 0xABCDEF01), (0, 0x12345678)])
        for address in (0x80000001, 0x80200000, 0x1f800000):
            registers[4] = address
            machine = MipsFunctionFixture(struct.pack('<I', 0xc8800000), 0x80010000, bytes(4), registers,
                                          cop2_data_write=lambda *args:self.fail('Device hook before validation'))
            with self.subTest(address=address), self.assertRaises(ValueError):
                machine.execute(0x80010000)
            self.assertEqual(machine.events, [])
        machine = MipsFunctionFixture(struct.pack('<I', 0xc8800000), 0x80010000, bytes(4), registers)
        with self.assertRaisesRegex(ValueError, 'Unsupported instruction'):
            machine.execute(0x80010000)
    def test_explicit_gte_command_hook_and_branch_delay(self):
        calls=[];registers=[0]*32;registers[31]=0xbfc00000
        words=[0x10000002,0x4a280030,0x4a180001,0x4a180001,0x03e00008,0]
        machine=MipsFunctionFixture(struct.pack('<6I',*words),0x80010000,b'',registers,
            cop2_execute=lambda command:calls.append(command))
        machine.execute(0x80010000)
        self.assertEqual(calls,[0x280030,0x180001])
        machine=MipsFunctionFixture(struct.pack('<I',0x4a280030),0x80010000,b'',registers)
        with self.assertRaisesRegex(ValueError,'Unsupported instruction'):machine.execute(0x80010000)

    def test_swc2_order_raw_word_and_pending_load(self):
        calls=[];registers=[0]*32;registers[4]=0x80000000;registers[31]=0xbfc00000
        words=[0x8c840000,0xe88c0004,0xe88d0000,0x03e00008,0]
        memory=struct.pack('<3I',0x80000008,0,0)
        def read(index):calls.append(index);return 0x112345678 if index==12 else -1
        machine=MipsFunctionFixture(struct.pack('<5I',*words),0x80010000,memory,registers,cop2_data_read=read)
        machine.execute(0x80010000)
        self.assertEqual(calls,[12,13])
        self.assertEqual(machine.events,[(0x80000000,0x80000008,0),(0x80000004,0x12345678,1),(0x80000008,0xffffffff,1)])
        self.assertEqual(machine.access_widths,[4,4,4])

    def test_swc2_aliases_fault_before_device_read_and_missing_hook(self):
        for base in [0,0x80000000,0xa0000000]:
            registers=[0]*32;registers[4]=base;registers[31]=0xbfc00000
            machine=MipsFunctionFixture(struct.pack('<3I',0xe89f0000,0x03e00008,0),0x80010000,bytes(4),registers,
                allow_ram_aliases=True,cop2_data_read=lambda index:99+index)
            machine.execute(0x80010000)
            self.assertEqual(machine.events,[(base,130,1)])
        for address in [0x80000001,0x80200000,0x1f800000]:
            registers=[0]*32;registers[4]=address
            machine=MipsFunctionFixture(struct.pack('<I',0xe88c0000),0x80010000,bytes(4),registers,
                cop2_data_read=lambda index:self.fail('Read before address validation'))
            with self.assertRaisesRegex(ValueError,'outside aligned cached RAM'):machine.execute(0x80010000)
            self.assertEqual(machine.events,[])
        machine=MipsFunctionFixture(struct.pack('<I',0xe88c0000),0x80010000,bytes(4),[0]*32)
        with self.assertRaisesRegex(ValueError,'Unsupported instruction'):machine.execute(0x80010000)

    def test_data_boundaries_require_each_explicit_direction(self):
        for word,options in [(0x4882f000,{}),(0x4802f800,{}),
                             (0x4882f000,dict(cop2_data_read=lambda index:0)),
                             (0x4802f800,dict(cop2_data_write=lambda index,value:None))]:
            machine=MipsFunctionFixture(struct.pack('<I',word),0x80010000,b'',[0]*32,**options)
            with self.assertRaisesRegex(ValueError,'Unsupported instruction'):machine.execute(0x80010000)

    def test_mtc2_raw_word_and_pending_cpu_load(self):
        registers=[0]*32;registers[2],registers[4],registers[31]=0x89abcdef,0x80000000,0xbfc00000
        calls=[];memory=struct.pack('<I',0x12345678)
        words=[0x8c820000,0x4882f000,0x4882f000,0x03e00008,0]
        machine=MipsFunctionFixture(struct.pack('<5I',*words),0x80010000,memory,registers,
            cop2_data_write=lambda index,value:calls.append((index,value)))
        machine.execute(0x80010000)
        self.assertEqual(calls,[(30,0x89abcdef),(30,0x12345678)])

    def test_mfc2_load_delay_and_overwrite_pending_destination(self):
        for destination in [2,3]:
            registers=[0]*32;registers[2],registers[31]=11,0xbfc00000
            words=[0x4802f800,(9<<26)|(2<<21)|(destination<<16)|1,0x24440002,0x03e00008,0]
            calls=[]
            def read(index):calls.append(index);return 0x100000061
            machine=MipsFunctionFixture(struct.pack('<5I',*words),0x80010000,b'',registers,cop2_data_read=read)
            machine.execute(0x80010000)
            self.assertEqual(calls,[31]);self.assertEqual(machine.registers[destination],12)
            self.assertEqual(machine.registers[4],14 if destination==2 else 99)

    def test_data_transfer_branch_delay_and_zero_register(self):
        registers=[0]*32;registers[2],registers[31]=0xffffffff,0xbfc00000
        calls=[]
        words=[0x10000002,0x4882f000,0x4882f800,0x4800f800,0,0x03e00008,0]
        machine=MipsFunctionFixture(struct.pack('<7I',*words),0x80010000,b'',registers,
            cop2_data_write=lambda index,value:calls.append(('write',index,value)),
            cop2_data_read=lambda index:calls.append(('read',index)) or -1)
        machine.execute(0x80010000)
        self.assertEqual(calls,[('write',30,0xffffffff),('read',31)])
        self.assertEqual(machine.registers[0],0)

    def test_data_callbacks_reject_reserved_encodings_and_commands(self):
        for word in [0x4882f001,0x4802f801,0x4842f800,0x4a480012]:
            machine=MipsFunctionFixture(struct.pack('<I',word),0x80010000,b'',[0]*32,
                cop2_data_write=lambda i,v:self.fail('Unexpected write'),
                cop2_data_read=lambda i:self.fail('Unexpected read'))
            with self.assertRaisesRegex(ValueError,'Unsupported instruction'):machine.execute(0x80010000)

    def test_ctc2_requires_explicit_control_boundary(self):
        words = [0x48c42800, 0x03e00008, 0]
        registers = [0] * 32
        registers[4] = 0x80000001
        with self.assertRaisesRegex(ValueError, 'Unsupported instruction 48c42800'):
            self.run_words(words, registers)
        calls = []
        machine = MipsFunctionFixture(struct.pack('<3I', *words), 0x80010000,
                                      bytes(2097152), registers,
                                      cop2_control_write=lambda index, value: calls.append((index, value)))
        stop, _ = machine.execute(0x80010000)
        self.assertEqual(stop, registers[31])
        self.assertEqual(calls, [(5, 0x80000001)])
        self.assertEqual(machine.registers, registers)

    def test_ctc2_retains_load_delay_and_branch_delay(self):
        words = [0x8ca40000, 0x48c42800, 0x10000002, 0x48c43000, 0x48c43800, 0x03e00008, 0]
        registers = [0] * 32
        registers[4], registers[5] = 11, 0x80000000
        memory = bytearray(2097152)
        struct.pack_into('<I', memory, 0, 0xabcdef01)
        calls = []
        machine = MipsFunctionFixture(struct.pack('<7I', *words), 0x80010000,
                                      memory, registers,
                                      cop2_control_write=lambda index, value: calls.append((index, value)))
        machine.execute(0x80010000)
        self.assertEqual(calls, [(5, 11), (6, 0xabcdef01)])
        self.assertEqual(machine.registers[4], 0xabcdef01)

    def test_control_boundary_does_not_accept_other_cop2_encodings(self):
        for word in (0x48c42801, 0x48842800, 0x4a480012):
            with self.subTest(word=word):
                machine = MipsFunctionFixture(struct.pack('<I', word), 0x80010000,
                                              bytes(2097152), [0] * 32,
                                              cop2_control_write=lambda index, value: self.fail('Unexpected control write'))
                with self.assertRaisesRegex(ValueError, 'Unsupported instruction'):
                    machine.execute(0x80010000)

    def test_ctc2_reports_raw_32_bit_register_word(self):
        for value, expected in ((-1, 0xffffffff), (0x100000001, 1)):
            calls = []
            registers = [0] * 32
            registers[4] = value
            machine = MipsFunctionFixture(struct.pack('<3I', 0x48c42800, 0x03e00008, 0),
                                          0x80010000, bytes(2097152), registers,
                                          cop2_control_write=lambda index, word: calls.append((index, word)))
            machine.execute(0x80010000)
            self.assertEqual(calls, [(5, expected)])

    def test_addi_signed_immediate_and_result_boundaries(self):
        cases = ((0, 0, 0), (0, 0xffff, 0xffffffff),
                 (0, 0x8000, 0xffff8000), (0xffffffff, 1, 0),
                 (0x7ffffffe, 1, 0x7fffffff),
                 (0x80000001, 0xffff, 0x80000000),
                 (0x80000000, 0x7fff, 0x80007fff))
        for value, immediate, expected in cases:
            with self.subTest(value=value, immediate=immediate):
                registers = [0] * 32
                registers[4] = value
                machine = self.run_words([(8 << 26) | (4 << 21) | (2 << 16) | immediate,
                                          0x03e00008, 0], registers)
                self.assertEqual(machine.registers[2], expected)

    def test_addi_overflow_preserves_destination_and_stops_before_store(self):
        for value, immediate in ((0x7fffffff, 1), (0x80000000, 0xffff)):
            for destination in (0, 2):
                with self.subTest(value=value, destination=destination):
                    registers = [0] * 32
                    registers[2], registers[4], registers[5] = 47, value, 0x80000000
                    words = [(8 << 26) | (4 << 21) | (destination << 16) | immediate,
                             0xaca20000]
                    fixture = MipsFunctionFixture(struct.pack('<2I', *words), 0x80010000,
                                                  bytes(2097152), registers)
                    with self.assertRaisesRegex(ValueError, 'arithmetic overflow at 80010000'):
                        fixture.execute(0x80010000)
                    self.assertEqual(fixture.registers[2], 47)
                    self.assertEqual(fixture.registers[0], 0)
                    self.assertEqual(fixture.events, [])

    def test_addiu_still_wraps_without_addi_overflow(self):
        for value, immediate, expected in ((0x7fffffff, 1, 0x80000000),
                                           (0x80000000, 0xffff, 0x7fffffff)):
            registers = [0] * 32
            registers[4] = value
            fixture = self.run_words([(9 << 26) | (4 << 21) | (2 << 16) | immediate,
                                      0x03e00008, 0], registers)
            self.assertEqual(fixture.registers[2], expected)

    def test_addi_zero_register_discards_result(self):
        registers = [0] * 32
        registers[4] = 47
        fixture = self.run_words([(8 << 26) | (4 << 21) | 1,
                                  (8 << 26) | (2 << 16) | 3, 0x03e00008, 0], registers)
        self.assertEqual(fixture.registers[0], 0)
        self.assertEqual(fixture.registers[2], 3)

    def test_addi_executes_in_taken_and_not_taken_delay_slots(self):
        for condition in (0, 1):
            registers = [0] * 32
            registers[2], registers[4] = condition, 47
            fixture = self.run_words([0x10400002, 0x20850001,
                                      0x2406000c, 0x03e00008, 0], registers)
            self.assertEqual(fixture.registers[5], 48)
            self.assertEqual(fixture.registers[6], 0 if condition == 0 else 12)

    def test_addi_observes_load_delay_and_overwrites_pending_destination(self):
        for destination in (2, 3):
            registers = [0] * 32
            registers[2], registers[4] = 11, 0x80000000
            memory = bytearray(2097152)
            struct.pack_into('<I', memory, 0, 97)
            fixture = self.run_words([0x8c820000,
                                      (8 << 26) | (2 << 21) | (destination << 16) | 1,
                                      0x03e00008, 0], registers, memory)
            self.assertEqual(fixture.registers[destination], 12)
            if destination != 2:
                self.assertEqual(fixture.registers[2], 97)

    def test_signed_add_sub_and_overflow(self):
        for opcode, left, right, expected in ((32, 0xffffffff, 2, 1),
                                              (34, 1, 2, 0xffffffff),
                                              (32, 0x80000000, 0, 0x80000000)):
            registers = [0] * 32
            registers[4:6] = left, right
            machine = self.run_words([(4 << 21) | (5 << 16) | (2 << 11) | opcode,
                                      0x03e00008, 0], registers)
            self.assertEqual(machine.registers[2], expected)
        for opcode, left, right in ((32, 0x7fffffff, 1), (34, 0x80000000, 1)):
            registers = [0] * 32
            registers[4:6] = left, right
            with self.assertRaisesRegex(ValueError, 'arithmetic overflow'):
                self.run_words([(4 << 21) | (5 << 16) | (2 << 11) | opcode], registers)

    def test_signed_zero_branches_execute_delay_slot(self):
        for opcode in (6,7):
            for value in (0,1,0x7fffffff,0x80000000,0xffffffff):
                r=[0]*32
                r[2]=value
                fixture=self.run_words([(opcode<<26)|(2<<21)|2,0x2405000b,
                                        0x2406000c,0x03e00008,0],r)
                taken=(MipsFunctionFixture.signed(value)<=0)==(opcode==6)
                self.assertEqual(fixture.registers[5],11)
                self.assertEqual(fixture.registers[6],0 if taken else 12)

    def test_variable_shifts_and_xor(self):
        for value in (0, 0x7fffffff, 0x80000000, 0xffffffff):
            for shift in (0, 1, 10, 31, 32, 33, 63, 0xffffffff):
                words = [(5 << 21) | (4 << 16) | (2 << 11) | 4,
                         (5 << 21) | (4 << 16) | (3 << 11) | 6,
                         (5 << 21) | (4 << 16) | (6 << 11) | 7,
                         (4 << 21) | (5 << 16) | (7 << 11) | 38,
                         0x03e00008, 0]
                registers = [0] * 32
                registers[4], registers[5], registers[31] = value, shift, 0x80001000
                fixture = MipsFunctionFixture(struct.pack('<6I', *words), 0x80010000, b'', registers)
                fixture.execute(0x80010000)
                count = shift & 31
                self.assertEqual(fixture.registers[2], (value << count) & 0xffffffff)
                self.assertEqual(fixture.registers[3], value >> count)
                self.assertEqual(fixture.registers[6], (MipsFunctionFixture.signed(value) >> count) & 0xffffffff)
                self.assertEqual(fixture.registers[7], value ^ shift)

    def test_nor_masks_to_32_bits(self):
        for left, right in ((0, 0), (0xffffffff, 0), (0x80000000, 0x12345678)):
            registers = [0] * 32
            registers[4:6] = [left, right]
            machine = self.run_words([(4 << 21) | (5 << 16) | (2 << 11) | 39,
                                      0x03e00008, 0], registers)
            self.assertEqual(machine.registers[2], ~(left | right) & 0xffffffff)

    def test_logical_and_arithmetic_shifts(self):
        for value in (0, 1, 0x7fffffff, 0x80000000, 0xffffffff):
            for shift in (0, 1, 10, 31):
                r = [0] * 32
                r[4:6] = [value, 0x55555555]
                words = [(4 << 16) | (2 << 11) | (shift << 6) | 2,
                         (4 << 16) | (3 << 11) | (shift << 6) | 3,
                         (4 << 21) | (5 << 16) | (6 << 11) | 36,
                         0x03e00008, 0]
                fixture = self.run_words(words, r)
                self.assertEqual(fixture.registers[2], value >> shift)
                self.assertEqual(fixture.registers[3], (MipsFunctionFixture.signed(value) >> shift) & 0xffffffff)
                self.assertEqual(fixture.registers[6], value & 0x55555555)

    def test_indirect_call_captures_target_before_overwriting_link_register(self):
        r = [0] * 32
        r[4] = 0x80020000
        words = [(4 << 21) | (4 << 11) | 9, 0x24850003, 0x08008001, 0]
        fixture = MipsFunctionFixture(struct.pack('<4I', *words), 0x80010000,
                                      bytes(2097152), r)
        terminal, _ = fixture.execute(0x80010000)
        self.assertEqual(fixture.registers[4:6], [0x80010008, 0x8001000b])
        self.assertEqual(terminal, 0x80020000)

    def test_indirect_call_observes_load_delay_and_delay_argument(self):
        r = [0] * 32
        r[2], r[4] = 0x80020000, 0x80000000
        memory = bytearray(2097152)
        struct.pack_into('<I', memory, 0, 0x80030000)
        seen = []
        words = [0x8c820000, 0x0040f809, 0x24450001, 0x08008001, 0]
        fixture = MipsFunctionFixture(struct.pack('<5I', *words), 0x80010000, memory, r,
                                      {0x80020000: lambda cpu: seen.append((cpu.registers[5], cpu.registers[31]))})
        terminal, _ = fixture.execute(0x80010000)
        self.assertEqual(seen, [(0x80030001, 0x8001000c)])
        self.assertEqual(terminal, 0x80020004)

    def run_words(self, words, registers=None, memory=None):
        r = [0] * 32 if registers is None else registers
        r[31] = 0xbfc00000
        fixture = MipsFunctionFixture(struct.pack('<' + 'I' * len(words), *words),
                                      0x80010000, memory or bytes(2097152), r)
        fixture.execute(0x80010000)
        return fixture

    def test_load_delay_reads_old_value_in_immediate_successor(self):
        r = [0] * 32
        r[4], r[2] = 0x80000000, 11
        memory = bytearray(2097152)
        struct.pack_into('<I', memory, 0, 97)
        fixture = self.run_words([0x8c820000, 0x24430001, 0x24450002, 0x03e00008, 0], r, memory)
        self.assertEqual((fixture.registers[2], fixture.registers[3], fixture.registers[5]), (97, 12, 99))

    def test_taken_and_not_taken_branch_both_execute_delay_store(self):
        for condition in (0, 1):
            r = [0] * 32
            r[2], r[4], r[5] = condition, 0x80000000, 17
            fixture = self.run_words([0x10400002, 0xac850000, 0x24a50001, 0x03e00008, 0], r)
            self.assertEqual(fixture.events, [(0x80000000, 17, 1)])
            self.assertEqual(fixture.registers[5], 17 if condition == 0 else 18)

    def test_direct_call_boundary_occurs_after_delay_argument(self):
        r = [0] * 32
        r[4], r[31] = 7, 0xbfc00000
        seen = []
        code = struct.pack('<5I', 0x0c008000, 0x24840003, 0x08008001, 0, 0)
        fixture = MipsFunctionFixture(code, 0x80010000, bytes(2097152), r,
                                      {0x80020000: lambda cpu: seen.append((cpu.registers[4], cpu.registers[31]))})
        terminal, _ = fixture.execute(0x80010000)
        self.assertEqual(seen, [(10, 0x80010008)])
        self.assertEqual(terminal, 0x80020004)

    def test_halfword_sign_unsigned_loads_and_fixed_width_stores(self):
        r = [0] * 32
        r[4] = 0x80000000
        memory = bytearray(2097152)
        struct.pack_into('<H', memory, 0, 0xff80)
        fixture = self.run_words([0x84820000, 0x94830000, 0,
            0x28450080, 0x2c460008, 0x30477fff, 0x34e88000,
            0xa4880002, 0xa0820004, 0x03e00008, 0], r, memory)
        self.assertEqual(fixture.registers[2:4], [0xffffff80, 0xff80])
        self.assertEqual(fixture.registers[5:9], [1, 0, 0x7f80, 0xff80])
        self.assertEqual(fixture.memory[:5], bytes.fromhex('80ff80ff80'))
        self.assertEqual(fixture.access_widths, [2, 2, 2, 1])

    def test_signed_branch_executes_delay_for_both_outcomes(self):
        for instruction, negative_taken in ((0x04400002, True), (0x04410002, False)):
            for value in (0, 0xffffffff):
                r = [0] * 32
                r[2] = value
                fixture = self.run_words([instruction, 0x2405000b, 0x2406000c,
                                          0x03e00008, 0], r)
                taken = (value == 0xffffffff) == negative_taken
                self.assertEqual(fixture.registers[5], 11)
                self.assertEqual(fixture.registers[6], 0 if taken else 12)

    def test_width_access_rejects_unaligned_and_out_of_ram_ranges(self):
        fixture = self.run_words([0x03e00008, 0])
        for address, width in ((0x80000001, 2), (0x801fffff, 2), (0x80200000, 1)):
            with self.assertRaises(ValueError):
                fixture.access(address, width=width)

    def test_optional_ram_aliases_preserve_access_addresses(self):
        fixture = MipsFunctionFixture(b'', 0, bytes(2097152), [0] * 32, allow_ram_aliases=True)
        fixture.access(0xa0000120, 47)
        self.assertEqual(fixture.access(0x120), 47)
        self.assertEqual(fixture.access(0x80000120), 47)
        self.assertEqual([event[0] for event in fixture.events], [0xa0000120, 0x120, 0x80000120])
        for address in (0x1f800000, 0x1f801000, 0xa0200000, 0xbfc00000):
            with self.assertRaises(ValueError):
                fixture.access(address)

    def test_signed_and_unsigned_division_boundaries(self):
        cases = ((97, 28, (3, 13), (3, 13)),
                 (0xffffff9f, 28, (0xfffffffd, 0xfffffff3), (0x09249245, 19)),
                 (0x80000000, 0xffffffff, (0x80000000, 0), (0, 0x80000000)),
                 (1, 0, (0xffffffff, 1), (0xffffffff, 1)),
                 (0xffffffff, 0, (1, 0xffffffff), (0xffffffff, 0xffffffff)))
        for function in (26, 27):
            for left, right, signed_result, unsigned_result in cases:
                registers = [0] * 32
                registers[4:6] = [left, right]
                fixture = self.run_words([(4 << 21) | (5 << 16) | function, 0x00001012, 0x00001810, 0x03e00008, 0], registers)
                expected = signed_result if function == 26 else unsigned_result
                self.assertEqual(tuple(fixture.registers[2:4]), expected)

    def test_multiply_high_and_low_words(self):
        cases = ((0xffffffff, 2, (0xfffffffe, 0xffffffff), (0xfffffffe, 1)),
                 (0x80000000, 0xffffffff, (0x80000000, 0), (0x80000000, 0x7fffffff)),
                 (0x80000000, 0x80000000, (0, 0x40000000), (0, 0x40000000)))
        for function in (24, 25):
            for left, right, signed_result, unsigned_result in cases:
                registers = [0] * 32
                registers[4:6] = [left, right]
                fixture = self.run_words([(4 << 21) | (5 << 16) | function,
                                          0x00001012, 0x00001810, 0x03e00008, 0], registers)
                self.assertEqual(tuple(fixture.registers[2:4]),
                                 signed_result if function == 24 else unsigned_result)

    def test_break_preserves_both_encoded_fields(self):
        fixture = MipsFunctionFixture(struct.pack('<I', 0x0000004d),
                                      0x80010000, bytes(2097152), [0] * 32)
        with self.assertRaisesRegex(ValueError, 'Guest MIPS BREAK 0, 1'):
            fixture.execute(0x80010000)

    def test_break_stops_before_following_store(self):
        for code in (6, 7):
            fixture = MipsFunctionFixture(struct.pack('<3I', (code << 16) | 13,
                                                      0xac800000, 0),
                                          0x80010000, bytes(2097152), [0] * 32)
            with self.assertRaisesRegex(ValueError, f'Guest MIPS BREAK {code}'):
                fixture.execute(0x80010000)
            self.assertEqual(fixture.events, [])


if __name__ == '__main__':
    unittest.main()


class UnalignedWordFixtureTests(unittest.TestCase):
    def run_opcode(self, opcode, lane):
        registers = [0] * 32
        registers[2], registers[4], registers[31] = 0xAABBCCDD, 0x80000000, 0xBFC00000
        memory = bytearray(2097152)
        struct.pack_into('<I', memory, 0, 0x11223344)
        words = [(opcode << 26) | (4 << 21) | (2 << 16) | lane, 0, 0x03E00008, 0]
        fixture = MipsFunctionFixture(struct.pack('<4I', *words), 0x80010000, memory, registers)
        fixture.execute(0x80010000)
        return fixture

    def test_all_load_lanes_preserve_other_register_bytes(self):
        expected_left = [0x44BBCCDD, 0x3344CCDD, 0x223344DD, 0x11223344]
        expected_right = [0x11223344, 0xAA112233, 0xAABB1122, 0xAABBCC11]
        for opcode, expected in [(34, expected_left), (38, expected_right)]:
            for lane, value in enumerate(expected):
                with self.subTest(opcode=opcode, lane=lane):
                    fixture = self.run_opcode(opcode, lane)
                    self.assertEqual(fixture.registers[2], value)
                    self.assertEqual(fixture.access_widths, [4])
                    payloads = [[0x44, 0x3344, 0x223344, 0x11223344],
                                [0x11223344, 0x11223300, 0x11220000, 0x11000000]]
                    self.assertEqual(fixture.events[0][1], payloads[opcode == 38][lane])
                    self.assertEqual(fixture.byte_masks, [[1, 3, 7, 15], [15, 14, 12, 8]][opcode == 38][lane:lane + 1])

    def test_all_store_lanes_preserve_other_memory_bytes(self):
        for opcode, expected in [(42, [0x112233AA, 0x1122AABB, 0x11AABBCC, 0xAABBCCDD]),
                                 (46, [0xAABBCCDD, 0xBBCCDD44, 0xCCDD3344, 0xDD223344])]:
            for lane, value in enumerate(expected):
                with self.subTest(opcode=opcode, lane=lane):
                    fixture = self.run_opcode(opcode, lane)
                    self.assertEqual(struct.unpack_from('<I', fixture.memory)[0], value)
                    self.assertEqual(len(fixture.events), 1)

    def test_adjacent_load_pair_forwards_pending_merge(self):
        registers = [0] * 32
        registers[2], registers[4], registers[31] = 0xAABBCCDD, 0x80000000, 0xBFC00000
        memory = bytearray(2097152)
        struct.pack_into('<II', memory, 0, 0x11223344, 0x66778855)
        words = [0x88820004, 0x98820001, 0, 0x03E00008, 0]
        fixture = MipsFunctionFixture(struct.pack('<5I', *words), 0x80010000, memory, registers)
        fixture.execute(0x80010000)
        self.assertEqual(fixture.registers[2], 0x55112233)
        self.assertEqual(fixture.byte_masks, [1, 14])
