"""Lay out a PAX tar from metadata and read only members intersecting a byte range."""
from bisect import bisect_right
import tarfile


class RangeTar:
    def __init__(self, members, open_member):
        self.open_member = open_member
        self.segments, self.ends = [], []
        self.size = 0
        for info, source in members:
            header = info.tobuf(tarfile.PAX_FORMAT, "utf-8", "surrogateescape")
            self._append(header, len(header))
            if info.size:
                self._append(source, info.size)
                padding = -info.size % tarfile.BLOCKSIZE
                if padding:
                    self._append(bytes(padding), padding)
        trailer = 2 * tarfile.BLOCKSIZE
        trailer += -(self.size + trailer) % tarfile.RECORDSIZE
        self._append(bytes(trailer), trailer)

    def _append(self, segment, size):
        self.size += size
        self.segments.append(segment)
        self.ends.append(self.size)

    def copy(self, emit, start, end):
        """Copy [start, end), where offsets are in the final tar, including headers and padding."""
        index = bisect_right(self.ends, start)
        while start < end:
            segment = self.segments[index]
            base = self.ends[index - 1] if index else 0
            stop = min(end, self.ends[index])
            if isinstance(segment, bytes):
                emit(segment[start - base:stop - base])
            else:
                with self.open_member(segment) as stream:
                    stream.seek(start - base)
                    left = stop - start
                    while left:
                        block = stream.read(min(left, 1 << 20))
                        if not block:
                            raise OSError("archive member ended early")
                        emit(block)
                        left -= len(block)
            index += 1
            start = stop

    def write(self, out, start, end):
        self.copy(out.write, start, end)
