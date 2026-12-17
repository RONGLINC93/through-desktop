import struct, zlib, os

def make_png(path, size, rgb):
    # simple solid rounded-ish icon with a lighter inner square (monitor motif)
    w = h = size
    rows = bytearray()
    for y in range(h):
        rows.append(0)  # filter type 0
        for x in range(w):
            # background rounded corners
            corner = size // 6
            edge = False
            if (x < corner and y < corner and (corner-x)**2 + (corner-y)**2 > corner**2) or \
               (x >= w-corner and y < corner and (x-(w-corner-1))**2 + (corner-y)**2 > corner**2) or \
               (x < corner and y >= h-corner and (corner-x)**2 + (y-(h-corner-1))**2 > corner**2) or \
               (x >= w-corner and y >= h-corner and (x-(w-corner-1))**2 + (y-(h-corner-1))**2 > corner**2):
                rows.extend((0,0,0,0))  # transparent corner
                continue
            # monitor screen motif: inner rectangle
            ix0, iy0, ix1, iy1 = size//4, size//4, size*3//4, size*2//3
            if ix0 <= x < ix1 and iy0 <= y < iy1:
                rows.extend((40,90,170,255))
            elif iy1 <= y < iy1+max(2,size//20) and ix0 <= x < ix1:
                rows.extend((90,140,220,255))
            else:
                rows.extend((*rgb,255))
    def chunk(t, d):
        c = struct.pack('>I', len(d)) + t + d
        return c + struct.pack('>I', zlib.crc32(t+d) & 0xffffffff)
    png = b'\x89PNG\r\n\x1a\n'
    png += chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 6, 0, 0, 0))
    png += chunk(b'IDAT', zlib.compress(bytes(rows), 9))
    png += chunk(b'IEND', b'')
    open(path, 'wb').write(png)
    print(path, os.path.getsize(path), 'bytes')

base = os.path.dirname(os.path.abspath(__file__))
make_png(os.path.join(base, 'ui/images/icon_64.png'), 64, (30,36,48))
make_png(os.path.join(base, 'ui/images/icon_256.png'), 256, (30,36,48))
make_png(os.path.join(base, 'ICON.PNG'), 64, (30,36,48))
make_png(os.path.join(base, 'ICON_256.PNG'), 256, (30,36,48))
