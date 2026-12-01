"""Build bounded WebCodecs sample indexes for prepared non-fragmented MP4 movies"""
import base64
from pathlib import Path
import struct


def boxes(data, begin=0, end=None):
    end = len(data) if end is None else end
    position = begin
    while position < end:
        if end-position < 8:
            raise ValueError('Truncated MP4 box header')
        size, kind = struct.unpack_from('>I4s', data, position)
        header = 8
        if size == 1:
            if end-position < 16:
                raise ValueError('Truncated extended MP4 box')
            size = struct.unpack_from('>Q', data, position+8)[0]
            header = 16
        elif size == 0:
            size = end-position
        if size < header or size > end-position:
            raise ValueError('Invalid MP4 box size')
        yield kind, position+header, position+size
        position += size


def one(data, begin, end, kind, optional=False):
    matches = [(start, stop) for name, start, stop in boxes(data, begin, end) if name == kind]
    if len(matches) != 1:
        if optional and not matches:
            return None
        raise ValueError('Expected one MP4 '+kind.decode('ascii')+' box')
    return matches[0]


def uint(data, offset):
    return struct.unpack_from('>I', data, offset)[0]


def table(data, bounds, width):
    begin, end = bounds
    if end-begin < 8:
        raise ValueError('Truncated MP4 table')
    count = uint(data, begin+4)
    if count > 2000000 or end-begin != 8+count*width*4:
        raise ValueError('Invalid MP4 table length')
    return [struct.unpack_from('>'+'I'*width, data, begin+8+i*width*4) for i in range(count)]


def expand(rows, count):
    values = []
    for repeat, value in rows:
        if not repeat or len(values)+repeat > count:
            raise ValueError('Invalid MP4 run length')
        values.extend([value]*repeat)
    if len(values) != count:
        raise ValueError('Incomplete MP4 run table')
    return values


def descriptor(data, position, end, tag):
    if position >= end or data[position] != tag:
        raise ValueError('Invalid AAC descriptor tag')
    position += 1
    length = 0
    for _ in range(4):
        if position >= end:
            raise ValueError('Truncated AAC descriptor')
        value = data[position]
        position += 1
        length = (length << 7) | (value & 127)
        if not value & 128:
            if length > end-position:
                raise ValueError('Invalid AAC descriptor length')
            return position, position+length
    raise ValueError('Invalid AAC descriptor size')


def aac_description(data, bounds):
    begin, end = bounds
    begin, end = descriptor(data, begin+4, end, 3)
    if end-begin < 3:
        raise ValueError('Truncated AAC ES descriptor')
    flags = data[begin+2]
    position = begin+3
    if flags & 128:
        position += 2
    if flags & 64:
        if position >= end:
            raise ValueError('Truncated AAC URL')
        position += 1+data[position]
    if flags & 32:
        position += 2
    begin, end = descriptor(data, position, end, 4)
    if end-begin < 13 or data[begin] != 0x40:
        raise ValueError('Expected MPEG-4 AAC decoder config')
    begin, end = descriptor(data, begin+13, end, 5)
    description = bytes(data[begin:end])
    if len(description) < 2 or description[0] >> 3 != 2:
        raise ValueError('Only AAC-LC is supported for prepared movies')
    return description


def edit_timing(data, trak, scale, movie_scale):
    edit = one(data, *trak, b'edts', optional=True)
    if edit is None:
        return 0, 0, None
    begin, end = one(data, *edit, b'elst')
    version = data[begin]
    if version not in (0, 1) or end-begin < 8:
        raise ValueError('Unsupported MP4 edit list')
    count = uint(data, begin+4)
    width = 20 if version else 12
    if count not in (1, 2) or end-begin != 8+count*width:
        raise ValueError('Unsupported MP4 edit sequence')
    empty = 0
    for index in range(count):
        position = begin+8+index*width
        duration, media, rate, fraction = struct.unpack_from('>Qqhh' if version else '>Iihh', data, position)
        if rate != 1 or fraction:
            raise ValueError('Non-unit MP4 edit rate')
        if media == -1 and index == 0 and count == 2:
            empty = duration
        elif media >= 0 and index == count-1:
            return media, empty*1000000//movie_scale, duration*1000000//movie_scale
        else:
            raise ValueError('Unsupported MP4 media edit')
    raise ValueError('Missing MP4 media edit')


def index_mp4(path):
    data = Path(path).read_bytes()
    roots = list(boxes(data))
    if any(kind in (b'moof', b'mfra') for kind, _, _ in roots):
        raise ValueError('Fragmented MP4 is unsupported')
    mdat = [(begin, end) for kind, begin, end in roots if kind == b'mdat']
    moov = one(data, 0, len(data), b'moov')
    mvhd, mvhd_end = one(data, *moov, b'mvhd')
    movie_scale = uint(data, mvhd+(20 if data[mvhd] == 1 else 12))
    if not movie_scale:
        raise ValueError('Invalid MP4 movie timescale')
    tracks = []
    for kind, begin, end in boxes(data, *moov):
        if kind != b'trak':
            continue
        trak = (begin, end)
        mdia = one(data, *trak, b'mdia')
        hdlr, _ = one(data, *mdia, b'hdlr')
        handler = bytes(data[hdlr+8:hdlr+12])
        if handler not in (b'vide', b'soun'):
            continue
        mdhd, _ = one(data, *mdia, b'mdhd')
        scale = uint(data, mdhd+(20 if data[mdhd] == 1 else 12))
        if not scale:
            raise ValueError('Invalid MP4 track timescale')
        minf = one(data, *mdia, b'minf')
        stbl = one(data, *minf, b'stbl')
        stsd, stsd_end = one(data, *stbl, b'stsd')
        entries = list(boxes(data, stsd+8, stsd_end))
        if uint(data, stsd+4) != 1 or len(entries) != 1:
            raise ValueError('Multiple MP4 sample descriptions are unsupported')
        codec, sample_begin, sample_end = entries[0]
        if handler == b'vide':
            if codec != b'avc1' or sample_end-sample_begin < 78:
                raise ValueError('Expected avc1 video')
            config_begin, config_end = one(data, sample_begin+78, sample_end, b'avcC')
            description = bytes(data[config_begin:config_end])
            if len(description) < 7 or description[0] != 1:
                raise ValueError('Invalid AVC configuration')
            width, height = struct.unpack_from('>HH', data, sample_begin+24)
            track = dict(type='video', codec='avc1.'+description[1:4].hex(), width=width, height=height)
        else:
            if codec != b'mp4a' or sample_end-sample_begin < 28 or data[sample_begin+8:sample_begin+10] != b'\x00\x00':
                raise ValueError('Expected version-zero mp4a audio')
            description = aac_description(data, one(data, sample_begin+28, sample_end, b'esds'))
            track = dict(type='audio', codec='mp4a.40.2',
                         sampleRate=uint(data, sample_begin+24) >> 16,
                         channels=struct.unpack_from('>H', data, sample_begin+16)[0])
        track.update(description=base64.b64encode(description).decode('ascii'), timescale=scale)
        sz, sz_end = one(data, *stbl, b'stsz')
        if sz_end-sz < 12:
            raise ValueError('Truncated MP4 sample sizes')
        fixed, count = uint(data, sz+4), uint(data, sz+8)
        if not 0 < count <= 2000000 or sz_end-sz != 12+(0 if fixed else 4*count):
            raise ValueError('Invalid MP4 sample sizes')
        sizes = [fixed]*count if fixed else [uint(data, sz+12+i*4) for i in range(count)]
        deltas = expand(table(data, one(data, *stbl, b'stts'), 2), count)
        ctts = one(data, *stbl, b'ctts', optional=True)
        if ctts:
            raise ValueError('Prepared MP4 must not contain reordered B-frames')
        stco = one(data, *stbl, b'stco', optional=True)
        if stco:
            offsets = [row[0] for row in table(data, stco, 1)]
        else:
            co64, co64_end = one(data, *stbl, b'co64')
            chunks = uint(data, co64+4)
            if co64_end-co64 != 8+chunks*8 or chunks > count:
                raise ValueError('Invalid MP4 chunk offsets')
            offsets = [struct.unpack_from('>Q', data, co64+8+i*8)[0] for i in range(chunks)]
        mappings = table(data, one(data, *stbl, b'stsc'), 3)
        if (not mappings or mappings[0][0] != 1 or len(offsets) > count or
                any(not per or desc != 1 or not 1 <= first <= len(offsets) for first, per, desc in mappings) or
                any(a[0] >= b[0] for a, b in zip(mappings, mappings[1:]))):
            raise ValueError('Invalid MP4 chunk mapping')
        sync = one(data, *stbl, b'stss', optional=True)
        keys = {row[0] for row in table(data, sync, 1)} if sync else set(range(1, count+1))
        media_start, presentation_start, duration = edit_timing(data, trak, scale, movie_scale)
        samples = []
        mapping = 0
        ticks = 0
        for chunk, offset in enumerate(offsets, 1):
            while mapping+1 < len(mappings) and mappings[mapping+1][0] <= chunk:
                mapping += 1
            for _ in range(mappings[mapping][1]):
                index = len(samples)
                if index >= count or not sizes[index] or not any(a <= offset and offset+sizes[index] <= b for a, b in mdat):
                    raise ValueError('MP4 sample exceeds media extent')
                samples.append(dict(offset=offset, size=sizes[index],
                                    timestamp=(ticks-media_start)*1000000//scale+presentation_start,
                                    duration=deltas[index]*1000000//scale, key=index+1 in keys))
                offset += sizes[index]
                ticks += deltas[index]
        if len(samples) != count:
            raise ValueError('Incomplete MP4 sample index')
        track.update(samples=samples, duration=duration if duration is not None else ticks*1000000//scale,
                     presentationStart=presentation_start)
        tracks.append(track)
    if sum(track['type'] == 'video' for track in tracks) != 1:
        raise ValueError('Expected exactly one MP4 video track')
    return tracks
