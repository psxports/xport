"""Convert indexed PlayStation TIM images into 256-color Windows icons"""
import argparse
import hashlib
import json
from pathlib import Path
import struct


def block(data, offset):
    if offset < 0 or offset + 12 > len(data):
        raise ValueError('Truncated TIM block header')
    length, x, y, width, height = struct.unpack_from('<I4H', data, offset)
    if not width or not height or length != 12 + width * height * 2:
        raise ValueError('Invalid TIM block dimensions or length')
    if offset + length > len(data):
        raise ValueError('Truncated TIM block payload')
    return (x, y, width, height), data[offset + 12:offset + length], offset + length


def decode_tim(data, offset=0, palette=0):
    if offset < 0 or offset + 8 > len(data):
        raise ValueError('Truncated TIM header')
    magic, flags = struct.unpack_from('<II', data, offset)
    if magic != 0x10 or flags not in (8, 9):
        raise ValueError('Expected a 4-bit or 8-bit indexed TIM with a CLUT')
    depth = 4 if flags == 8 else 8
    color_count = 1 << depth
    clut, colors, position = block(data, offset + 8)
    if len(colors) % (color_count * 2):
        raise ValueError('CLUT does not contain complete palettes')
    palette_count = len(colors) // (color_count * 2)
    if not 0 <= palette < palette_count:
        raise ValueError('Palette index is outside the TIM CLUT')
    image, pixels, end = block(data, position)
    width, height = image[2] * (16 // depth), image[3]
    if width > 256 or height > 256:
        raise ValueError('ICO dimensions must be between 1 and 256 pixels')
    begin = palette * color_count * 2
    words = struct.unpack_from('<' + 'H' * color_count, colors, begin)
    rgb = []
    for word in words:
        channels = [(word >> shift) & 31 for shift in (0, 5, 10)]
        rgb.append(tuple((value << 3) | (value >> 2) for value in channels))
    indices = bytes(value for byte in pixels for value in (byte & 15, byte >> 4)) if depth == 4 else pixels
    return dict(width=width, height=height, depth=depth, palette=palette,
                palette_count=palette_count, colors=rgb, words=words, indices=indices,
                clut=list(clut), image=list(image), offset=offset, tim_bytes=end - offset)


def encode_ico(image):
    width, height = image['width'], image['height']
    if not 1 <= width <= 256 or not 1 <= height <= 256:
        raise ValueError('ICO dimensions must be between 1 and 256 pixels')
    if len(image['indices']) != width * height:
        raise ValueError('Pixel count differs from image dimensions')
    if any(index >= len(image['words']) for index in image['indices']):
        raise ValueError('Pixel index is outside the selected palette')
    colors = b''.join(bytes((blue, green, red, 0)) for red, green, blue in image['colors'])
    colors += bytes((256 - len(image['colors'])) * 4)
    xor_stride = (width + 3) & ~3
    and_stride = ((width + 31) // 32) * 4
    xor = bytearray()
    mask = bytearray()
    for y in range(height - 1, -1, -1):
        row = image['indices'][y * width:(y + 1) * width]
        xor.extend(row)
        xor.extend(bytes(xor_stride - width))
        bits = bytearray(and_stride)
        for x, index in enumerate(row):
            # Only the zero PSX color word is transparent, including nonzero indices
            if image['words'][index] == 0:
                bits[x // 8] |= 0x80 >> (x % 8)
        mask.extend(bits)
    dib = struct.pack('<IiiHHIIiiII', 40, width, height * 2, 1, 8, 0,
                      len(xor) + len(mask), 0, 0, 256, 0) + colors + xor + mask
    directory = struct.pack('<BBBBHHII', width % 256, height % 256, 0, 0, 1, 8, len(dib), 22)
    return struct.pack('<HHH', 0, 1, 1) + directory + dib


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--offset', type=lambda value: int(value, 0), default=0)
    parser.add_argument('--palette', type=int, default=0)
    parser.add_argument('--report', type=Path)
    parser.add_argument('--force', action='store_true')
    args = parser.parse_args()
    try:
        if args.input.resolve() == args.output.resolve():
            raise ValueError('Input and output must be different files')
        if args.report and args.report.resolve() in (args.input.resolve(), args.output.resolve()):
            raise ValueError('Report path must be separate from input and output')
        for path in (args.output, args.report):
            if path and path.exists() and not args.force:
                raise ValueError('Refusing existing output; use --force: ' + str(path))
        raw = args.input.read_bytes()
        image = decode_tim(raw, args.offset, args.palette)
        ico = encode_ico(image)
        report = {key: value for key, value in image.items() if key not in ('colors', 'words', 'indices')}
        report.update(input=str(args.input.resolve()), output=str(args.output.resolve()),
                      input_sha256=hashlib.sha256(raw).hexdigest(),
                      output_sha256=hashlib.sha256(ico).hexdigest(), output_bits_per_pixel=8,
                      output_palette_entries=256,
                      transparent_pixels=sum(image['words'][index] == 0 for index in image['indices']),
                      transparency='PSX color word 0x0000 becomes the ICO AND mask',
                      stp_policy='Nonzero colors, including STP colors, remain opaque')
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_bytes(ico)
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            args.report.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
        print(json.dumps(report))
    except (ValueError, OSError, struct.error) as error:
        parser.exit(1, str(error) + '\n')


if __name__ == '__main__':
    main()
