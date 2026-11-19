"""Open private regular files without following a substituted final symlink."""
import os
from pathlib import Path
import stat


def private_fd(path, flags, *, create=False):
    p=Path(path)
    if p.parent.is_symlink():raise ValueError('Private file parent must not be a symlink')
    options=flags|os.O_NOFOLLOW|os.O_NONBLOCK|getattr(os,'O_CLOEXEC',0)
    if create:options|=os.O_CREAT
    fd=os.open(p,options,0o600)
    try:
        info=os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink!=1
                or info.st_uid!=os.geteuid() or info.st_mode&0o077):
            raise ValueError('Private file must be owned, regular, single-link and mode 0600')
        return fd
    except BaseException:
        os.close(fd)
        raise


def private_lock(path):
    return os.fdopen(private_fd(path,os.O_RDWR,create=True),'a+b')
