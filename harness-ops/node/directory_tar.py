"""A job directory as a seekable tar layout backed by the pinned output directory."""
from contextlib import contextmanager
import hashlib
import os
import stat
import tarfile

from artifact_io import ArtifactChanged, open_relative, signature_update, stamp, walk_directory
from range_tar import RangeTar


class DirectoryTar(RangeTar):
    def __init__(self, directory):
        self.directory = directory
        signature = hashlib.sha256(b"job-directory-pax-v1\0")

        def entries():
            for name, _, st in walk_directory(directory):
                signature_update(signature, name, st)
                info = tarfile.TarInfo(name)
                info.mode = stat.S_IMODE(st.st_mode)
                info.uid, info.gid, info.mtime = st.st_uid, st.st_gid, st.st_mtime
                if stat.S_ISDIR(st.st_mode):
                    info.type = tarfile.DIRTYPE
                    yield info, None
                else:
                    info.size = st.st_size
                    yield info, (name, stamp(st))

        super().__init__(entries(), self.open_member_file)
        self.etag = signature.hexdigest()

    @contextmanager
    def open_member_file(self, member):
        name, expected = member
        try:
            fd = open_relative(self.directory, name, directory=False)
        except (FileNotFoundError, NotADirectoryError) as error:
            raise ArtifactChanged("directory member disappeared before reading") from error
        with os.fdopen(fd, "rb") as stream:
            if stamp(os.fstat(stream.fileno())) != expected:
                raise ArtifactChanged("directory member changed before reading")
            yield stream
            if stamp(os.fstat(stream.fileno())) != expected:
                raise ArtifactChanged("directory member changed while reading")

    def metadata(self, rel, cache, lock, need_hash):
        info = {"kind": "tar", "path": os.path.normpath(rel or "."), "size": self.size, "etag": self.etag}
        with lock:
            digest = cache.get(self.etag)
        if digest is None and need_hash:
            hasher = hashlib.sha256()
            self.copy(hasher.update, 0, self.size)
            digest = hasher.hexdigest()
            with lock:
                if len(cache) >= 2048:
                    cache.clear()
                cache[self.etag] = digest
        if digest is not None:
            info["sha256"] = digest
        return info

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        os.close(self.directory)
