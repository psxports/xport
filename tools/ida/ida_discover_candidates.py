"""Discover raw MIPS candidates without GP assumptions or pseudocode export."""
import hashlib
import json
import os
import sys
import traceback

import ida_auto
import ida_bytes
import ida_funcs
import ida_idp
import ida_kernwin
import ida_lines
import ida_loader
import ida_segment
import idautils
import idc


def dump(path, value):
    with open(path, 'w', encoding='utf8') as stream:
        json.dump(value, stream, indent=2)
        stream.write('\n')


def main():
    with open(idc.ARGV[1], encoding='utf-8-sig') as stream:
        cfg = json.load(stream)
    source = open(cfg['input'], 'rb').read()
    digest = hashlib.sha256(source).hexdigest()
    if digest != cfg['sha256']:
        raise ValueError('Input identity mismatch')
    file_offset = cfg.get('file_offset', 0)
    if not isinstance(file_offset, int) or not 0 <= file_offset < len(source):
        raise ValueError('Invalid payload offset')
    raw = source[file_offset:]
    base = cfg['candidate_base']
    end = base + len(raw)
    if base % 4 or len(raw) % 4 or not 0x80000000 <= base < end <= 0x80200000:
        raise ValueError('Invalid candidate RAM mapping')
    out = cfg['output']
    os.makedirs(out, exist_ok=True)
    idc.set_processor_type('mipsl', idc.SETPROC_USER)
    ida_auto.auto_wait()
    for address in list(idautils.Segments()):
        ida_segment.del_segm(address, ida_segment.SEGMOD_KILL)
    if not ida_segment.add_segm(0, base, end, 'CANDIDATE', 'CODE'):
        raise RuntimeError('Cannot create candidate segment')
    segment = ida_segment.getseg(base)
    segment.bitness = 1
    segment.perm = 7
    ida_segment.update_segm(segment)
    ida_bytes.put_bytes(base, raw)
    idc.split_sreg_range(base, 'mips16', 0, idc.SR_user)
    directive = getattr(idc, 'process_config_line', ida_idp.process_config_directive)
    directive('MIPS_SIMPLIFY_GP=NO')
    idc.set_inf_attr(idc.INF_AF, idc.get_inf_attr(idc.INF_AF) & ~idc.AF_FLIRT)
    for row in cfg.get('data_words', []):
        address = row['address']
        if not base <= address <= end - 4 or address % 4:
            raise ValueError('Data word outside candidate mapping')
        if ida_bytes.get_dword(address) != row['word'] or not row.get('reason'):
            raise ValueError('Unbound data word correction')
        ida_bytes.del_items(address, ida_bytes.DELIT_SIMPLE, 4)
        idc.create_dword(address)
    origins = {}

    def seed(address, reason):
        origins.setdefault(address, []).append(reason)
        if not ida_funcs.get_func(address):
            idc.create_insn(address)
            ida_funcs.add_func(address)

    for address in cfg.get('seeds', []):
        if not base <= address < end or address % 4:
            raise ValueError('Seed outside candidate mapping')
        seed(address, 'profile_seed')
    ida_auto.auto_wait()
    for offset in range(0, len(raw) - 8, 4):
        word = int.from_bytes(raw[offset:offset + 4], 'little')
        if word >> 16 == 0x27BD and word & 0x8000 and word % 4 == 0:
            seed(base + offset, 'raw_stack_frame_pattern')
    ida_auto.auto_wait()
    # Raw call patterns include false positives from data
    for offset in range(0, len(raw), 4):
        word = int.from_bytes(raw[offset:offset + 4], 'little')
        if word >> 26 == 3:
            target = ((base + offset + 4) & 0xF0000000) | ((word & 0x03FFFFFF) << 2)
            if base <= target < end:
                seed(target, 'raw_jal_pattern_at_%08X' % (base + offset))
    ida_auto.auto_wait()
    # Follow tail targets only from discovered instruction words
    for iteration in range(4):
        targets = set()
        for address in list(idautils.Functions(base, end)):
            for site in idautils.FuncItems(address):
                if not base <= site < end or not ida_bytes.is_code(ida_bytes.get_full_flags(site)):
                    continue
                word = ida_bytes.get_dword(site)
                if word >> 26 == 2:
                    target = ((site + 4) & 0xF0000000) | ((word & 0x03FFFFFF) << 2)
                    if base <= target < end and not ida_funcs.get_func(target):
                        targets.add(target)
        if not targets:
            break
        for target in sorted(targets):
            seed(target, 'decoded_tail_target_pass_%d' % iteration)
        ida_auto.auto_wait()
    records = []
    gp_operands = []
    listings = os.path.join(out, 'functions')
    os.makedirs(listings, exist_ok=True)
    for address in idautils.Functions(base, end):
        fn = ida_funcs.get_func(address)
        instructions = []
        for site in idautils.FuncItems(address):
            if not base <= site < end or not ida_bytes.is_code(ida_bytes.get_full_flags(site)):
                continue
            size = ida_bytes.get_item_size(site)
            data = ida_bytes.get_bytes(site, size) or b''
            if data != raw[site - base:site - base + size]:
                raise RuntimeError('Database bytes differ from original')
            text = ida_lines.tag_remove(idc.generate_disasm_line(site, 0) or '')
            instructions.append(dict(address=site, bytes=data.hex(), text=text))
            for offset in range(0, len(data) - 3, 4):
                word = int.from_bytes(data[offset:offset + 4], 'little')
                if (word >> 21) & 31 == 28 and word >> 26 in (32, 33, 35, 36, 37, 40, 41, 43):
                    gp_operands.append(dict(function=address, address=site + offset, word=word))
        records.append(dict(address=address, end=fn.end_ea, chunks=list(idautils.Chunks(address)),
                            seed_reasons=origins.get(address, ['IDA_recursive_discovery']),
                            boundary_status='candidate_unreviewed', instructions=instructions))
        with open(os.path.join(listings, '%08X.lst' % address), 'w', encoding='utf8') as stream:
            stream.write('; Candidate only; GP and boundaries unreviewed; no pseudocode\n')
            for instruction in instructions:
                stream.write('%08X  %-24s %s\n' % (instruction['address'], instruction['bytes'], instruction['text']))
    dump(os.path.join(out, 'candidates.json'), records)
    dump(os.path.join(out, 'gp-memory-candidates.json'), gp_operands)
    dump(os.path.join(out, 'discovery-report.json'), dict(
        schema='xport-mips-candidate-discovery-v1', config=cfg, input_sha256=digest,
        file_offset=file_offset, payload_sha256=hashlib.sha256(raw).hexdigest(),
        ida=ida_kernwin.get_kernel_version(), python=sys.version, candidate_functions=len(records),
        accepted_functions=None, gp_reviewed=False, pseudocode_exported=False,
        limitations=['Mapping is a candidate', 'Raw patterns can identify data as code',
                     'Leaf functions may be absent', 'Function boundaries require review']))
    ida_loader.save_database(idc.get_idb_path(), 0)
    print('CANDIDATE_DISCOVERY_COMPLETE', cfg['image'], len(records))


try:
    main()
    idc.qexit(0)
except Exception:
    traceback.print_exc()
    idc.qexit(1)
