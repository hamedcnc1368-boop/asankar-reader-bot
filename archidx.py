"""List files inside ZIP and RAR5 archives using only ranged reads.
read(start, length) -> bytes  is supplied by the caller (Telegram, local file, ...)."""
import struct

async def list_zip(read, size):
    tail_len = min(size, 66 * 1024 + 22)
    tail = await read(size - tail_len, tail_len)
    i = tail.rfind(b"PK\x05\x06")
    if i < 0:
        return None
    total, cd_size, cd_off = struct.unpack("<HII", tail[i + 10:i + 20])
    j = tail.rfind(b"PK\x06\x07")
    if j >= 0 and (cd_off == 0xFFFFFFFF or total == 0xFFFF or cd_size == 0xFFFFFFFF):
        z64 = struct.unpack("<Q", tail[j + 8:j + 16])[0]
        rec = await read(z64, 56)
        cd_size, cd_off = struct.unpack("<QQ", rec[40:56])
    cd = await read(cd_off, cd_size)
    out, p = [], 0
    while cd[p:p + 4] == b"PK\x01\x02":
        flags, method = struct.unpack("<HH", cd[p + 8:p + 12])
        csize, usize = struct.unpack("<II", cd[p + 20:p + 28])
        nlen, xlen, clen = struct.unpack("<HHH", cd[p + 28:p + 34])
        lho = struct.unpack("<I", cd[p + 42:p + 46])[0]
        raw = cd[p + 46:p + 46 + nlen]
        name = raw.decode("utf-8" if flags & 0x800 else "cp437", "replace")
        extra = cd[p + 46 + nlen:p + 46 + nlen + xlen]
        q = 0
        while q + 4 <= len(extra):
            hid, hl = struct.unpack("<HH", extra[q:q + 4])
            if hid == 1:
                v, k = extra[q + 4:q + 4 + hl], 0
                if usize == 0xFFFFFFFF: usize = struct.unpack("<Q", v[k:k + 8])[0]; k += 8
                if csize == 0xFFFFFFFF: csize = struct.unpack("<Q", v[k:k + 8])[0]; k += 8
                if lho == 0xFFFFFFFF: lho = struct.unpack("<Q", v[k:k + 8])[0]; k += 8
            q += 4 + hl
        out.append(dict(name=name, size=usize, csize=csize, method=method, offset=lho))
        p += 46 + nlen + xlen + clen
    return out


def _vint(b, p):
    v = s = 0
    while True:
        c = b[p]; p += 1
        v |= (c & 0x7F) << s; s += 7
        if not c & 0x80:
            return v, p


async def list_rar5(read, size, progress=None):
    """Walk RAR5 block headers, skipping data areas. Works on a single volume."""
    if (await read(0, 8)) != b"Rar!\x1a\x07\x01\x00":
        return None
    pos, out = 8, []
    while pos < size:
        h = await read(pos, 32)
        if len(h) < 7: break
        hsize, p = _vint(h, 4)
        start = p
        hdr = await read(pos + start, hsize)
        htype, q = _vint(hdr, 0)
        hflags, q = _vint(hdr, q)
        if hflags & 1: _, q = _vint(hdr, q)            # extra area size
        dsize = 0
        if hflags & 2: dsize, q = _vint(hdr, q)         # data size
        if htype == 2:                                  # file header
            fflags, q = _vint(hdr, q)
            usize, q = _vint(hdr, q)
            _, q = _vint(hdr, q)                        # attributes
            if fflags & 2: q += 4                       # mtime
            if fflags & 4: q += 4                       # crc
            _, q = _vint(hdr, q)                        # compression info
            _, q = _vint(hdr, q)                        # host os
            nlen, q = _vint(hdr, q)
            name = hdr[q:q + nlen].decode("utf-8", "replace")
            cont = bool(hflags & 8) or bool(hflags & 16)  # split before/after
            out.append(dict(name=name, size=usize, csize=dsize, split=cont, dir=bool(fflags & 1)))
            if progress and len(out) % 25 == 0: await progress(len(out))
        elif htype == 5:                                # end of archive
            break
        pos += start + hsize + dsize
    return out
