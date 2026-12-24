''' models and decode/encode routines for the special sectors (header, sentinel) '''

from enum import IntEnum, IntFlag
from uuid import UUID
from dataclasses import dataclass
from zlib import crc32
from struct import Struct, pack, unpack

# general sector structure:
# - MAGIC (64-bit)
# - type (64-bit)
# - payload (fills rest of sector)
# - CRC32 (32-bit) over the entire sector except this field

MAGIC = b'REVD\0\1\2\3'

class SectorType(IntEnum):
    HEADER = 0
    SENTINEL = 1

def encode_raw_sector(kind: SectorType, data: bytes):
    data = MAGIC + pack('<Q', kind) + data
    assert len(data) <= 512-4
    data += b'\0' * (512-4 - len(data))
    return data + pack('<I', crc32(data))

def decode_raw_sector(data: bytes) -> tuple[SectorType, bytes]:
    assert len(data) == 512
    if not data.startswith(MAGIC):
        raise ValueError(f'invalid magic value {data[:len(MAGIC)]!r}, not a REVD partition?')
    data, crc = data[:-4], data[-4:]
    crc, = unpack('<I', crc)
    got_crc = crc32(data)
    if crc != got_crc:
        raise ValueError(f'corrupt REVD block: checksum {crc:#x} != {got_crc:#x}')
    data = data[len(MAGIC):]
    kind, payload = data[:8], data[8:]
    kind, = unpack('<Q', kind)
    try:
        kind = SectorType(kind)
    except KeyError as exc:
        raise ValueError(f'unknown block type {kind}') from exc
    return kind, payload

def encode_header_sector(header: 'HeaderPayload'):
    return encode_raw_sector(SectorType.HEADER, header.encode())
def encode_sentinel_sector(header_offset: int, backup_header: 'HeaderPayload'):
    payload = pack('<Q', header_offset) + backup_header.encode()
    return encode_raw_sector(SectorType.SENTINEL, payload)

def decode_header_sector(data: bytes):
    kind, payload = decode_raw_sector(data)
    if kind != SectorType.HEADER:
        raise ValueError(f'unexpected {kind.name} block')
    try:
        assert not any(payload[HEADER_SIZE:])
        return HeaderPayload.decode(payload[:HEADER_SIZE])
    except Exception as exc:
        raise ValueError(f'malformed header block payload: {exc}') from exc

def decode_sentinel_sector(data: bytes):
    kind, payload = decode_raw_sector(data)
    if kind != SectorType.SENTINEL:
        raise ValueError(f'unexpected {kind.name} block')
    header_offset, payload = payload[:8], payload[8:]
    header_offset, = unpack('<Q', header_offset)
    try:
        assert not any(payload[HEADER_SIZE:])
        return header_offset, HeaderPayload.decode(payload[:HEADER_SIZE])
    except Exception as exc:
        raise ValueError(f'malformed header block payload: {exc}') from exc


# HEADER PAYLOAD
# --------------

HEADER_FMT = '< Q Q 16s 16s 64s Q QQQ'
HEADER_SIZE = Struct(HEADER_FMT).size

@dataclass
class HeaderPayload:
    chunk_size: int
    ''' amount of 512-byte sectors per chunk '''

    uuid: UUID
    inner_type: UUID | None
    label: str

    padding_sectors: int
    ''' amount of unused padding 512-byte sectors between the end of the
        content storage and the header sector (not including it). generally
        this will be as low as possible, often non-zero because the drive's
        block size is bigger than 512 bytes. '''

    use_sentinel: bool

    # the following sizes and positions are given in chunks. positions are
    # in the mapped timeline, e.g. if linear_region_start == 3 and linear_region_size == 2,
    # that means reading chunks 3 and 4 from the DM device hits the linear region
    mapped_size: int
    ''' size of the exposed contents DM device. note that this may differ from the
        size of the content storage, mostly when a resize operation requiring
        data to be moved is in progress. '''
    linear_region_start: int
    linear_region_size: int

    @property
    def linear_region_end(self):
        return self.linear_region_start + self.linear_region_size

    @property
    def used_chunks(self):
        self.validate()
        return max(self.mapped_size, self.linear_region_end)

    def normalize(self):
        if self.mapped_size <= self.linear_region_start or self.linear_region_size == 1:
            self.linear_region_size = 0
        if not self.linear_region_size:
            self.linear_region_start = 0

    def validate(self):
        assert self.chunk_size, 'chunk_size cannot be 0'
        label_utf8 = self.label.encode()
        assert len(label_utf8) <= 64 and all(label_utf8), 'label must fit in 64-bytes and contain no NULs'
        if self.linear_region_size == 0:
            assert self.linear_region_start == 0
        else:
            assert self.linear_region_size > 1
            assert self.mapped_size > self.linear_region_start

    def encode(self) -> bytes:
        self.validate()
        flags = \
            (HeaderFlags.HAVE_SENTINEL if self.use_sentinel else 0) | \
            (HeaderFlags.HAVE_INNER_TYPE if self.inner_type != None else 0)
        label = self.label.encode()
        label += b'\0' * (64 - len(label))
        inner_type = self.inner_type.bytes if self.inner_type else (b'\0' * 16)
        return pack(HEADER_FMT, flags, self.chunk_size, self.uuid.bytes, inner_type, label, self.padding_sectors, self.mapped_size, self.linear_region_start, self.linear_region_size)

    @classmethod
    def decode(cls, data: bytes):
        flags, chunk_size, uuid, inner_type, label, padding_sectors, mapped_size, linear_region_start, linear_region_size = unpack(HEADER_FMT, data)

        assert (unknown_flags := flags & HeaderFlags.MASK), f'unknown flags: {unknown_flags:#x}'

        uuid, inner_type = UUID(bytes=uuid), UUID(bytes=inner_type)
        if not (flags & HeaderFlags.HAVE_INNER_TYPE):
            assert not any(inner_type.bytes)
            inner_type = None

        while label.endswith(b'\0'):
            label = label[:-1]
        assert all(label)
        label = label.decode()

        use_sentinel = bool(flags & HeaderFlags.HAVE_SENTINEL)

        self = cls(chunk_size, uuid, inner_type, label, padding_sectors, use_sentinel, mapped_size, linear_region_start, linear_region_size)
        self.validate()
        return self

# only used for the actual low level encoding of HeaderPayload
class HeaderFlags(IntFlag):
    HAVE_SENTINEL = 1<<0
    HAVE_INNER_TYPE = 1<<1

    MASK = ~((~0)<<2)
