"""Verify constants for exact reviewed MIPS shapes without accepting C bodies."""

import hashlib
from contextlib import closing
import sqlite3


def signed_halfword(word):
    value = word & 0xFFFF
    return value - 0x10000 if value & 0x8000 else value


GROUP_BYTES = {'byte_command_two_stores': 28, 'halfword_command_two_stores': 40,
               'indexed_word_field': 36, 'indexed_byte_fill': 244,
               'sequence_rectangle_reaction': 260, 'sequence_rectangle_hit_reaction': 260,
               'bounded_task_restart': 208,
               'phase_task_restart': 40, 'constant_task_restart': 32,
               'fixed_task_restart': 140, 'sound_callback_task_restart': 312,
               'conditional_sound_callback_task_restart': (352, 356)}

GROUP_BYTES['ignored_eighth_argument_wrapper'] = (96, 100)
GROUP_BYTES['guarded_byte_getter'] = 48
GROUP_BYTES['constant_halfword_store'] = 20
GROUP_BYTES['constant_zero_byte_store'] = 16
GROUP_BYTES['fixed_copy_return_destination'] = 56


def fixed_copy_arguments(words, entry):
    """verify the complete private frame and fixed memcpy call"""
    expected = [0x27BDFFE8, 0xAFB00010, 0x00808021, 0x3C050000,
                0x24A50000, 0xAFBF0014, 0x0C027CC7, 0x24060000,
                0x02001021, 0x8FBF0014, 0x8FB00010, 0x27BD0018,
                0x03E00008, 0]
    for site in (3, 4, 7):
        expected[site] |= words[site] & 0xFFFF
    length = signed_halfword(words[7])
    if (words != expected or not 0 < length <= 32767 or
            (entry + 28) & 0xF0000000 != 0x80000000):
        raise ValueError('Fixed-copy instructions differ beyond source and positive length')
    source = (((words[3] & 0xFFFF) << 16) + signed_halfword(words[4])) & 0xFFFFFFFF
    return [{'argument': 0}, {'constant': source}, {'constant': length}]


def command_size(kind, observed):
    """accept only the explicitly enumerated complete layouts"""
    size = GROUP_BYTES.get(kind)
    return observed if isinstance(size, tuple) and observed in size else size if type(size) is int else None


INDEXED_FILL_WORDS = (
    0x00801821, 0x8C620034, 0, 0x90440001, 0x240200FF, 0x14820027, 0,
    0x3C04800D, 0x8C8473C4, 0x3C01800E, 0xA02477D8, 0x90630002, 0,
    0x00031040, 0x00431021, 0x3C03800D, 0x8C63749C, 0x000210C0,
    0x00431021, 0x8C430010, 0x248200FF, 0x308400FF, 0x3C01800E,
    0xA02277D8, 0x3C01800E, 0xAC2377DC, 0x10800020, 0x240400FF,
    0x3C03800E, 0x8C6377DC, 0, 0x24620001, 0x3C01800E, 0xAC2277DC,
    0xA0640000, 0x3C03800E, 0x906377D8, 0, 0x246200FF, 0x3C01800E,
    0xA02277D8, 0x10600011, 0, 0, 0, 0x90630002, 0, 0x00031040,
    0x00431021, 0x3C03800D, 0x8C63749C, 0x000210C0, 0x00431021,
    0x8C420010, 0x240300FF, 0x00441021, 0x3C01800E, 0xAC2277DC,
    0xA0430000, 0x03E00008, 0)


def indexed_fill_arguments(words, entry):
    """verify fixed branches, internal jump and every use of each substituted constant"""
    expected = list(INDEXED_FILL_WORDS)
    for primary, sites in ((8, (8,)), (10, (10, 23, 36, 40)),
                           (25, (25, 29, 33, 57)), (19, (19, 53))):
        value = words[primary] & 0xFFFF
        for site in sites:
            expected[site] = (expected[site] & 0xFFFF0000) | value
    target, pc = entry + 28 * 4, entry + 44 * 4
    if pc > 0xFFFFFFFF or target & 0xF0000000 != pc & 0xF0000000:
        raise ValueError('Indexed-fill jump crosses its MIPS region')
    expected[43] = 0x08000000 | ((target >> 2) & 0x03FFFFFF)
    if words != expected:
        raise ValueError('Indexed-fill instructions differ beyond certified constants/internal jump')
    constants = [((upper << 16) + signed_halfword(words[site])) & 0xFFFFFFFF
                 for upper, site in ((0x800D, 8), (0x800E, 10), (0x800E, 25), (0, 19))]
    return [{'argument': 0}, *[{'constant': value} for value in constants]]


SEQUENCE_REACTION_WORDS = (
    0x8F8409C4, 0x27BDFFD0, 0x2405000A, 0x24020008, 0xAFBF0028, 0xAFB30024, 0xAFB20020,
    0xAFB1001C, 0xAFB00018, 0x0C021F1E, 0xA7A20010, 0x3C02800E, 0x8C428118, 0x00000000,
    0x8C5303E4, 0x3C02800E, 0x8C428314, 0x00008821, 0x3C128006, 0x26529404, 0xAC400044,
    0x0C021CDF, 0x00000000, 0x16200019, 0x00408021, 0x2A020005, 0x10400016, 0x00000000,
    0x3C04800C, 0x2484D400, 0x0C023268, 0x00002821, 0x34038000, 0x1443000F, 0x00000000,
    0x3C04800D, 0x8C847F88, 0x0C00FFCC, 0x27A50010, 0x3C02800E, 0x8C428088, 0x3C05800D,
    0x8CA57F88, 0x8C42002C, 0x24110001, 0x02402021, 0xACB203F0, 0x0C00FF68, 0xACA20414,
    0x0C00E26E, 0x24040002, 0x8E620004, 0x00000000, 0x2442FFFF, 0x0202102A, 0x1440FFDD,
    0x00000000, 0x8FBF0028, 0x8FB30024, 0x8FB20020, 0x8FB1001C, 0x8FB00018, 0x27BD0030,
    0x03E00008, 0x00000000,
)


def sequence_reaction_arguments(words, gp):
    """retain the complete framed loop, varying only sequence and rectangle constants"""
    if type(gp) is not int or gp != 0x800D75AC:
        raise ValueError('Sequence-reaction requires its reviewed GP')
    expected = list(SEQUENCE_REACTION_WORDS)
    for site in (2, 28, 29):
        expected[site] = (expected[site] & 0xFFFF0000) | (words[site] & 0xFFFF)
    if words != expected:
        raise ValueError('Sequence-reaction instructions differ beyond certified constants')
    sequence = signed_halfword(words[2]) & 0xFFFFFFFF
    rectangle = (((words[28] & 0xFFFF) << 16) + signed_halfword(words[29])) & 0xFFFFFFFF
    return [{'constant': sequence}, {'constant': rectangle}]


TASK_RESTART_WORDS = (
    0x27BDFFE8, 0x3086FFFF, 0x2CC20003, 0x14400009, 0xAFBF0010, 0x3C02800E, 0x8C428118,
    0x00000000, 0x8C4403E0, 0x0C011406, 0x00000000, 0x0801CD72, 0x00000000, 0x3C03800E,
    0x8C638118, 0x00000000, 0x946203D8, 0x00000000, 0x2442FFFE, 0x2C420002, 0x1040000B,
    0x00000000, 0x3C02800E, 0x8C42807C, 0x8C6403F0, 0x24430001, 0x00021080, 0x3C01800E,
    0xAC23807C, 0x3C018013, 0x00220821, 0xAC24E7D0, 0x3C05800E, 0x8CA58118, 0x3C02800B,
    0x2442F280, 0x00061880, 0x00621821, 0x8C620000, 0x00000000, 0xACA203F0, 0x24A2032C,
    0xACA2000C, 0xACA20010, 0x8C620000, 0x24A40008, 0x0C00E0AC, 0xACA20008, 0x8FBF0010,
    0x27BD0018, 0x03E00008, 0x00000000,
)


def sequence_hit_reaction_arguments(words, entry, gp):
    """retain the distinct hit loop, varying sequence, signed limit and rectangle"""
    if type(gp) is not int or gp != 0x800D75AC:
        raise ValueError('Sequence-hit reaction requires its reviewed GP')
    expected = list(SEQUENCE_REACTION_WORDS)
    for site, word in {0: 0x8F840894, 3: 0x24020010, 16: 0x8C4281E4,
                       30: 0x0C021BDB, 31: 0}.items():
        expected[site] = word
    for site in (2, 25, 28, 29):
        expected[site] = (expected[site] & 0xFFFF0000) | (words[site] & 0xFFFF)
    calls = (9, 21, 30, 37, 47, 49)
    if (words != expected or
            any((entry + (site + 1) * 4) & 0xF0000000 != 0x80000000 for site in calls)):
        raise ValueError('Sequence-hit reaction differs beyond its certified constants')
    sequence = signed_halfword(words[2]) & 0xFFFFFFFF
    limit = signed_halfword(words[25]) & 0xFFFFFFFF
    rectangle = (((words[28] & 0xFFFF) << 16) + signed_halfword(words[29])) & 0xFFFFFFFF
    return [{'constant': sequence}, {'constant': limit}, {'constant': rectangle}]


IGNORED_EIGHTH_WORDS = (
    0x27BDFFD8, 0x00043180, 0x00C43023, 0x00063100, 0xAFBF0020, 0x3C01800B,
    0x00260821, 0x8C241D34, 0x3C02800B, 0x24421D38, 0x00C23021, 0x24C200CC,
    0xAFA20010, 0x24C2025C, 0xAFA20014, 0x24020064, 0x24C70002, 0xAFA20018,
    0x0C020F78, 0xAFA0001C, 0x8FBF0020, 0x27BD0028, 0x03E00008, 0,
)


def ignored_eighth_arguments(words, entry):
    """retain both private frames and all seven effective outgoing arguments"""
    expected = list(IGNORED_EIGHTH_WORDS)
    if len(words) == 25:
        expected[16:20] = [0xAFA20018, 0x24020001, 0x24C70002, 0x0C020F78, 0xAFA2001C]
    call = 19 if len(words) == 25 else 18
    if words != expected or (entry + (call + 1) * 4) & 0xF0000000 != 0x80000000:
        raise ValueError('Ignored-eighth wrapper differs from its complete reviewed frames')
    return [{'argument': 0}, {'argument': 1}]


def validate_ignored_eighth_callee(db, image, raw, libraries):
    """bind the complete callee proving the extra slot and incoming V0 are unused"""
    target, size = 0x80083DE0, 384
    digest = '7957711414f78df0f83f53863d1527c8ffd16676c89248d4b9aaed2a7e7f9f0d'
    identity = (image['id'], target)
    function = db.execute('SELECT * FROM functions WHERE image=? AND address=?', identity).fetchone()
    start = target - image['base'] + image['file_offset']
    if (identity in libraries or function is None or function['end'] != target + size or
            function['sha256'] != digest or start < image['file_offset'] or start + size > len(raw)):
        raise ValueError('Ignored-eighth callee identity or range differs')
    payload = raw[start:start + size]
    chunks = [(row[0], row[1]) for row in db.execute(
        'SELECT start,end FROM chunks WHERE image=? AND function=? ORDER BY start', identity)]
    instructions = [(row[0], int(row[1], 16)) for row in db.execute(
        'SELECT address,word FROM instructions WHERE image=? AND function=? ORDER BY address', identity)]
    if (hashlib.sha256(payload).hexdigest() != digest or chunks != [(target, target + size)] or
            [site for site, _ in instructions] != list(range(target, target + size, 4)) or
            b''.join(word.to_bytes(4, 'little') for _, word in instructions) != payload):
        raise ValueError('Ignored-eighth complete callee bytes or index differ')


def guarded_byte_arguments(words, entry):
    """retain the complete guarded load and certify only its byte address"""
    expected = [0x27BDFFE8, 0xAFBF0010, 0x0C02A9F5, 0, 0x10400003, 0x00001021,
                0x3C020000 | (words[6] & 0xFFFF), 0x90420000 | (words[7] & 0xFFFF),
                0x8FBF0010, 0x27BD0018, 0x03E00008, 0]
    if words != expected or (entry + 12) & 0xF0000000 != 0x80000000:
        raise ValueError('Guarded-byte getter differs beyond its certified address')
    address = (((words[6] & 0xFFFF) << 16) + signed_halfword(words[7])) & 0xFFFFFFFF
    return [{'constant': address}]


def constant_zero_byte_arguments(words, entry):
    """retain all four original words and decode only the byte destination"""
    if (type(entry) is not int or entry & 3 or not 0 <= entry <= 0xFFFFFFF0 or
            len(words) != 4 or any(type(word) is not int or not 0 <= word <= 0xFFFFFFFF for word in words)):
        raise ValueError('Constant-zero byte store requires four aligned original words')
    if (words[0] >> 16 != 0x3C01 or words[1] >> 16 != 0xA020 or
            words[2:] != [0x03E00008, 0]):
        raise ValueError('Constant-zero byte store differs beyond its destination immediates')
    address = (((words[0] & 0xFFFF) << 16) + signed_halfword(words[1])) & 0xFFFFFFFF
    return [{'constant': address}]


def constant_halfword_arguments(words, entry):
    """retain the five-word store/return and decode its two constants"""
    if (type(entry) is not int or entry & 3 or not 0 <= entry <= 0xFFFFFFEC or
            len(words) != 5 or any(type(word) is not int or not 0 <= word <= 0xFFFFFFFF for word in words)):
        raise ValueError('Constant-halfword store requires five aligned original words')
    if (words[0] >> 16 != 0x2402 or words[1] >> 16 != 0x3C01 or
            words[2] >> 16 != 0xA422 or words[3:] != [0x03E00008, 0]):
        raise ValueError('Constant-halfword store differs beyond its certified immediates')
    address = (((words[1] & 0xFFFF) << 16) + signed_halfword(words[2])) & 0xFFFFFFFF
    if address & 1:
        raise ValueError('Constant-halfword destination must be aligned')
    return [{'constant': signed_halfword(words[0]) & 0xFFFFFFFF}, {'constant': address}]


def task_restart_arguments(words, entry):
    """retain the complete restart frame while certifying its bound and table"""
    if len(words) != len(TASK_RESTART_WORDS):
        raise ValueError('Task-restart requires its complete fixed frame')
    limit = words[2] & 0xFFFF
    if not 0 < limit < 0x8000 or words[35] & 3:
        raise ValueError('Task-restart requires a positive bound and aligned table')
    expected = list(TASK_RESTART_WORDS)
    for site in (2, 35):
        expected[site] = (expected[site] & 0xFFFF0000) | (words[site] & 0xFFFF)
    target, pc = entry + 48 * 4, entry + 12 * 4
    if pc > 0xFFFFFFFF or target & 0xF0000000 != pc & 0xF0000000:
        raise ValueError('Task-restart jump crosses its MIPS region')
    expected[11] = 0x08000000 | ((target >> 2) & 0x03FFFFFF)
    if words != expected:
        raise ValueError('Task-restart instructions differ beyond certified constants/internal jump')
    table = (0x800B0000 + signed_halfword(words[35])) & 0xFFFFFFFF
    return [{'argument': 0}, {'constant': limit}, {'constant': table}]


def restart_wrapper_arguments(words, entry, kind, gp):
    """certify the full wrapper and its exact original restart profile"""
    if kind == 'phase_task_restart':
        if type(gp) is not int or gp != 0x800D75AC:
            raise ValueError('Phase restart requires its reviewed GP')
        expected = [0x27BDFFE8, 0x24020000 | (words[1] & 0xFFFF), 0xAFBF0010,
                    0xA782078C, 0x0C01CD42, 0x00002021, 0x8FBF0010,
                    0x27BD0018, 0x03E00008, 0]
        if words != expected or (entry + 20) & 0xF0000000 != 0x80000000:
            raise ValueError('Phase restart differs beyond the phase constant')
        return [{'constant': words[1] & 0xFFFF}]
    expected = [0x27BDFFE8, 0xAFBF0010, words[2],
                0x24040000 | (words[3] & 0xFFFF), 0x8FBF0010,
                0x27BD0018, 0x03E00008, 0]
    target = ((entry + 12) & 0xF0000000) | ((words[2] & 0x03FFFFFF) << 2)
    profiles = {0x80073508: (3, 0x800AF280), 0x80075FF4: (22, 0x800AF28C)}
    if words != expected or words[2] >> 26 != 3 or target not in profiles:
        raise ValueError('Constant restart differs beyond its action and reviewed callee')
    limit, table = profiles[target]
    return [{'constant': signed_halfword(words[3]) & 0xFFFFFFFF},
            {'constant': limit}, {'constant': table}]


FIXED_RESTART_WORDS = (
    0x3C03800E, 0x8C638118, 0x27BDFFE8, 0xAFBF0010, 0x946203D8, 0x00000000,
    0x2442FFFE, 0x2C420002, 0x1040000B, 0x00000000, 0x3C02800E, 0x8C42807C,
    0x8C6403F0, 0x24430001, 0x00021080, 0x3C01800E, 0xAC23807C, 0x3C018013,
    0x00220821, 0xAC24E7D0, 0x3C04800E, 0x8C848118, 0x3C038006, 0x24630878,
    0x2482032C, 0xAC8303F0, 0xAC82000C, 0xAC820010, 0xAC830008, 0x0C00E0AC,
    0x24840008, 0x8FBF0010, 0x27BD0018, 0x03E00008, 0x00000000,
)


def fixed_restart_arguments(words, entry):
    """retain every history/context operation, varying only the fixed continuation"""
    expected = list(FIXED_RESTART_WORDS)
    for site in (22, 23):
        expected[site] = (expected[site] & 0xFFFF0000) | (words[site] & 0xFFFF)
    continuation = (((words[22] & 0xFFFF) << 16) + signed_halfword(words[23])) & 0xFFFFFFFF
    if words != expected or continuation & 3 or (entry + 30 * 4) & 0xF0000000 != 0x80000000:
        raise ValueError('Fixed restart differs beyond its aligned continuation')
    return [{'constant': continuation}]


SOUND_CALLBACK_RESTART_WORDS = (
    0x27BDFFE0, 0xAFBF0018, 0x0C0212C0, 0x00000000, 0x3C03800E, 0x8C638118,
    0x00000000, 0x8C63033C, 0x2404000D, 0x94630078, 0x24050003, 0x00003021,
    0x304700FF, 0x0C02119D, 0xAFA30010, 0x0C0212C0, 0x00000000, 0x3C03800E,
    0x8C638118, 0x00000000, 0x8C6303E0, 0x24040002, 0x94630078, 0x24050002,
    0x00003021, 0x304700FF, 0x0C02119D, 0xAFA30010, 0x0C016B0A, 0x00000000,
    0x0C018070, 0x00000000, 0x00002021, 0x3C058006, 0x24A5DBDC, 0x24060002,
    0x0C017633, 0x00003821, 0x3C04800E, 0x8C848118, 0x00000000, 0x8C8303E0,
    0x00000000, 0x8C620064, 0x00000000, 0x34420004, 0xAC620064, 0x948203D8,
    0x00000000, 0x2442FFFE, 0x2C420002, 0x1040000B, 0x00000000, 0x3C02800E,
    0x8C42807C, 0x8C8403F0, 0x24430001, 0x00021080, 0x3C01800E, 0xAC23807C,
    0x3C018013, 0x00220821, 0xAC24E7D0, 0x3C02800E, 0x8C428118, 0x3C058006,
    0x24A5FAA8, 0x24440008, 0x2443032C, 0xAC4503F0, 0xAC43000C, 0xAC430010,
    0x0C00E0AC, 0xAC450008, 0x8FBF0018, 0x27BD0020, 0x03E00008, 0x00000000,
)


def sound_callback_restart_arguments(words, entry):
    """retain both fifth sound arguments and every callback/reset operation"""
    expected = list(SOUND_CALLBACK_RESTART_WORDS)
    for site in (65, 66):
        expected[site] = (expected[site] & 0xFFFF0000) | (words[site] & 0xFFFF)
    continuation = (((words[65] & 0xFFFF) << 16) + signed_halfword(words[66])) & 0xFFFFFFFF
    calls = (2, 13, 15, 26, 28, 30, 36, 72)
    if (words != expected or continuation & 3 or
            any((entry + (site + 1) * 4) & 0xF0000000 != 0x80000000 for site in calls)):
        raise ValueError('Sound/callback restart differs beyond its aligned continuation')
    return [{'constant': continuation}]


CONDITIONAL_SOUND_RESTART_WORDS = (
    0x3C02800E, 0x8C428118, 0x27BDFFE0, 0xAFBF0018, 0x8C42033C, 0x00000000,
    0x94430078, 0x2402001B, 0x1462000A, 0x00000000, 0x0C0212C0, 0x00000000,
    0x24040185, 0x24050003, 0x00003021, 0x0C0211FE, 0x304700FF, 0x08017E6B,
    0x00000000, 0x0C0212C0, 0x00000000, 0x24040014, 0x00002821, 0x0C0211B9,
    0x304600FF, 0x0C0212C0, 0x00000000, 0x3C03800E, 0x8C638118, 0x00000000,
    0x8C6303E0, 0x24040002, 0x94630078, 0x24050002, 0x00003021, 0x304700FF,
    0x0C02119D, 0xAFA30010, 0x0C016B0A, 0x00000000, 0x0C018070, 0x00000000,
    0x00002021, 0x3C058006, 0x24A5DBDC, 0x24060002, 0x0C017633, 0x00003821,
    0x3C04800E, 0x8C848118, 0x00000000, 0x8C8303E0, 0x00000000, 0x8C620064,
    0x00000000, 0x34420004, 0xAC620064, 0x948203D8, 0x00000000, 0x2442FFFE,
    0x2C420002, 0x1040000B, 0x00000000, 0x3C02800E, 0x8C42807C, 0x8C8403F0,
    0x24430001, 0x00021080, 0x3C01800E, 0xAC23807C, 0x3C018013, 0x00220821,
    0xAC24E7D0, 0x3C02800E, 0x8C428118, 0x3C058006, 0x24A5FAA8, 0x24440008,
    0x2443032C, 0xAC4503F0, 0xAC43000C, 0xAC430010, 0x0C00E0AC, 0xAC450008,
    0x8FBF0018, 0x27BD0020, 0x03E00008, 0x00000000,
)


def conditional_sound_restart_arguments(words, entry):
    """retain both complete callback layouts and their fixed sound branch"""
    if len(words) not in (88, 89) or entry & 3:
        raise ValueError('Conditional sound restart requires its complete reviewed layout')
    shift = len(words) - 88
    expected = list(CONDITIONAL_SOUND_RESTART_WORDS)
    completion = 0
    if shift:
        expected[45:48] = [0x3C070000 | (words[45] & 0xFFFF),
                           0x24E70000 | (words[46] & 0xFFFF), 0x0C017633, 0x24060002]
        completion = (((words[45] & 0xFFFF) << 16) + signed_halfword(words[46])) & 0xFFFFFFFF
    expected[31] = 0x24040000 | (words[31] & 0xFFFF)
    for site in (75 + shift, 76 + shift):
        expected[site] = (expected[site] & 0xFFFF0000) | (words[site] & 0xFFFF)
    continuation = (((words[75 + shift] & 0xFFFF) << 16) +
                    signed_halfword(words[76 + shift])) & 0xFFFFFFFF
    target, pc = entry + 25 * 4, entry + 18 * 4
    if pc > 0xFFFFFFFF or target & 0xF0000000 != pc & 0xF0000000:
        raise ValueError('Conditional sound restart internal jump crosses its MIPS region')
    expected[17] = 0x08000000 | ((target >> 2) & 0x03FFFFFF)
    calls = (10, 15, 19, 23, 25, 36, 38, 40, 46 + shift, 82 + shift)
    if (words != expected or completion & 3 or continuation & 3 or
            any((entry + (site + 1) * 4) & 0xF0000000 != 0x80000000 for site in calls)):
        raise ValueError('Conditional sound restart differs beyond its certified constants and layout')
    return [{'constant': signed_halfword(words[31]) & 0xFFFFFFFF},
            {'constant': completion}, {'constant': continuation}]


def native_arguments(instructions, chunks, entry, kind='byte_command_two_stores', *, gp=None):
    """retain every instruction except the explicitly parameterized immediates"""
    size = command_size(kind, len(instructions) * 4)
    if size is None or chunks != [(entry, entry + size)] or len(instructions) * 4 != size:
        raise ValueError('Command origins require their complete fixed original span')
    if [site for site, _ in instructions] != list(range(entry, entry + size, 4)):
        raise ValueError('Byte-command instruction coverage differs')
    words = [word for _, word in instructions]
    if kind == 'constant_zero_byte_store':
        return constant_zero_byte_arguments(words, entry)
    if kind == 'fixed_copy_return_destination':
        return fixed_copy_arguments(words, entry)
    if kind == 'constant_halfword_store':
        return constant_halfword_arguments(words, entry)
    if kind == 'guarded_byte_getter':
        return guarded_byte_arguments(words, entry)
    if kind == 'ignored_eighth_argument_wrapper':
        return ignored_eighth_arguments(words, entry)
    if kind == 'conditional_sound_callback_task_restart':
        return conditional_sound_restart_arguments(words, entry)
    if kind == 'sound_callback_task_restart':
        return sound_callback_restart_arguments(words, entry)
    if kind == 'fixed_task_restart':
        return fixed_restart_arguments(words, entry)
    if kind in ('phase_task_restart', 'constant_task_restart'):
        return restart_wrapper_arguments(words, entry, kind, gp)
    if kind == 'bounded_task_restart':
        return task_restart_arguments(words, entry)
    if kind == 'sequence_rectangle_reaction':
        return sequence_reaction_arguments(words, gp)
    if kind == 'sequence_rectangle_hit_reaction':
        return sequence_hit_reaction_arguments(words, entry, gp)
    if kind == 'indexed_byte_fill':
        return indexed_fill_arguments(words, entry)
    if kind == 'indexed_word_field':
        if (words[:6] != [0x00041040, 0x00441021, 0x3C03800E, 0x8C63799C,
                          0x00021080, 0x00431021] or
                words[6] >> 16 != 0x8C42 or words[7:] != [0x03E00008, 0]):
            raise ValueError('Indexed-word instructions differ beyond field constant')
        return [{'argument': 0}, {'constant': signed_halfword(words[6]) & 0xFFFFFFFF}]
    if kind == 'byte_command_two_stores':
        prefix, upper, scratch_store, field_store = [0x8C820034, 0, 0x90420001], 3, 0xA022, 0xA082
    else:
        prefix = [0x8C830034, 0, 0x90620002, 0x90630001, 0x00021200, 0x00621825]
        upper, scratch_store, field_store = 6, 0xA423, 0xA483
    if (words[:upper] != prefix or words[upper] >> 16 != 0x3C01 or
            words[upper + 1] >> 16 != scratch_store or
            words[upper + 2] != 0x03E00008 or words[upper + 3] >> 16 != field_store):
        raise ValueError('Byte-command instructions differ beyond destination constants')
    scratch = (((words[upper] & 0xFFFF) << 16) + signed_halfword(words[upper + 1])) & 0xFFFFFFFF
    field = signed_halfword(words[upper + 3]) & 0xFFFFFFFF
    return [{'argument': 0}, {'constant': scratch}, {'constant': field}]


def validate_group(root, config, group, requested=None):
    """reconstruct every original and reject stale, partial or SDK members"""
    root = root.resolve()
    if (group.get('kind') not in GROUP_BYTES or
            not isinstance(group.get('abi_review'), str) or not group['abi_review'].strip()):
        raise ValueError('Byte-command group requires its kind and explicit ABI review')
    members = group.get('origins')
    if not isinstance(members, list) or len(members) < 2:
        raise ValueError('Byte-command group needs at least two original origins')
    identities = []
    for member in members:
        if (not isinstance(member, dict) or not isinstance(member.get('image'), str) or not member['image'].strip() or
                type(member.get('address')) is not int or not 0 <= member['address'] <= 0xFFFFFFFF):
            raise ValueError('Invalid byte-command origin identity')
        identities.append((member['image'], member['address']))
    if len(set(identities)) != len(identities) or requested is not None and requested not in identities:
        raise ValueError('Duplicate or foreign byte-command origin')
    database = (root / config.get('paths', {}).get('analysis_database', 'status/analysis.sqlite')).resolve()
    if not database.is_relative_to(root):
        raise ValueError('Byte-command database leaves project')
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        from project_context import current_library_classification
        libraries = current_library_classification(root, config, db)
        result = []
        for member, identity in zip(members, identities):
            function = db.execute('SELECT * FROM functions WHERE image=? AND address=?', identity).fetchone()
            if identity in libraries or function is None or function['sha256'] != member.get('original_sha256'):
                raise ValueError('Changed byte-command original or SDK boundary')
            size = command_size(group['kind'], function['end'] - identity[1])
            if size is None or function['end'] != identity[1] + size:
                raise ValueError('Byte-command original range differs')
            image = db.execute('SELECT * FROM images WHERE id=?', (identity[0],)).fetchone()
            if image is None:
                raise ValueError('Missing byte-command image')
            gp = None
            if group['kind'] in ('sequence_rectangle_reaction', 'sequence_rectangle_hit_reaction',
                                 'phase_task_restart'):
                gp = image['gp']
                if type(group.get('reviewed_gp')) is not int or group['reviewed_gp'] != gp:
                    raise ValueError('Command image GP differs from its review')
            source = (root / image['source']).resolve()
            if not source.is_relative_to(root):
                raise ValueError('Byte-command image leaves project')
            raw = source.read_bytes()
            if hashlib.sha256(raw).hexdigest() != image['sha256']:
                raise ValueError('Changed byte-command image bytes')
            if not 0 <= image['file_offset'] <= len(raw) or not 0 <= image['base'] <= 0xFFFFFFFF:
                raise ValueError('Invalid byte-command image mapping')
            start = identity[1] - image['base'] + image['file_offset']
            if start < image['file_offset'] or start + size > len(raw):
                raise ValueError('Byte-command body leaves mapped image')
            payload = raw[start:start + size]
            if hashlib.sha256(payload).hexdigest() != function['sha256']:
                raise ValueError('Changed byte-command original bytes')
            chunks = [(row[0], row[1]) for row in db.execute(
                'SELECT start,end FROM chunks WHERE image=? AND function=? ORDER BY start', identity)]
            instructions = [(row[0], int(row[1], 16)) for row in db.execute(
                'SELECT address,word FROM instructions WHERE image=? AND function=? ORDER BY address', identity)]
            arguments = native_arguments(instructions, chunks, identity[1], group['kind'], gp=gp)
            indexed = b''.join(word.to_bytes(4, 'little') for _, word in instructions)
            if indexed != payload:
                raise ValueError('Changed byte-command indexed instructions')
            if group['kind'] == 'ignored_eighth_argument_wrapper':
                validate_ignored_eighth_callee(db, image, raw, libraries)
            declared = member.get('native_arguments')
            if (not isinstance(declared, list) or len(declared) != len(arguments) or
                    any(not isinstance(value, dict) or len(value) != 1 or
                        type(next(iter(value.values()))) is not int for value in declared) or
                    declared != arguments):
                raise ValueError('Byte-command native arguments differ from decoded stores')
            result.append(dict(image=identity[0], address=identity[1],
                               original_sha256=function['sha256'], native_arguments=arguments))
    return result
