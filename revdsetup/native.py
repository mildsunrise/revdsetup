''' wrappers over OS native APIs '''

import sys
import os
import ctypes
import importlib
import re
from typing import Any, Callable

def memo[T](func: Callable[[], T]):
    value = ()
    def get() -> T:
        nonlocal value
        if not value:
            value = (func(),)
        return value[0]
    return get

libc = memo(lambda: ctypes.CDLL(None))
libc_errno = memo(lambda: ctypes.CDLL(None, use_errno=True))

def check_errno(ret: int):
    if ret >= 0:
        return ret
    assert ret == -1
    err = ctypes.get_errno()
    raise OSError(err, os.strerror(err))

# flock(2)

if sys.platform == 'linux':
    ''' shared lock '''
    LOCK_SH = 1
    ''' exclusive lock '''
    LOCK_EX = 2
    ''' or'd with one of the above to prevent blocking '''
    LOCK_NB = 4
    ''' remove lock '''
    LOCK_UN = 8

    __flock = memo(lambda: libc_errno().flock)

    def flock(fd: int, op: int):
        ret = check_errno(__flock()(fd, op))
        assert ret == 0

# linux ioctl CPP machinery

if sys.platform == 'linux':
    __arch = os.uname().machine

    _IOC_NONE, _IOC_WRITE, _IOC_READ = \
        (1, 4, 2) if re.fullmatch(r'(alpha|mips|sparc|ppc)(64)?(le)?', __arch) else \
        (0, 2, 1) if re.fullmatch(r'parisc(64)?', __arch) else (0, 1, 2)

    _IOC_NRBITS =	8
    _IOC_TYPEBITS =	8
    _IOC_DIRBITS =	(_IOC_NONE | _IOC_WRITE | _IOC_READ).bit_length()
    _IOC_SIZEBITS =	16 - _IOC_DIRBITS

    __ioctl = importlib.import_module('fcntl').ioctl

    def _IOC(dir: int, typeid: int, nr: int, argtype: 'ctypes._CDataType | None'):
        argsize = ctypes.sizeof(argtype) if argtype != None else 0
        command = 0
        for val, nbits in reversed([(nr, _IOC_NRBITS), (typeid, _IOC_TYPEBITS), (argsize, _IOC_SIZEBITS), (dir, _IOC_DIRBITS)]):
            assert val < (1 << nbits)
            command = (command << nbits) | val
        def handler(fd: int, arg: 'ctypes._CData | int'):
            if not isinstance(arg, int):
                assert type(arg) is argtype
                ctypes.addressof(arg)
            return __ioctl(fd, command, arg)
        return handler

    _IO = lambda type,nr:		_IOC(_IOC_NONE,(type),(nr),None)
    _IOR = lambda type,nr,argtype:		_IOC(_IOC_READ,(type),(nr),(argtype))
    _IOW = lambda type,nr,argtype:		_IOC(_IOC_WRITE,(type),(nr),(argtype))
    _IOWR = lambda type,nr,argtype:		_IOC(_IOC_READ|_IOC_WRITE,(type),(nr),(argtype))
    _IOR_BAD = lambda type,nr,argtype:	_IOC(_IOC_READ,(type),(nr),argtype)
    _IOW_BAD = lambda type,nr,argtype:	_IOC(_IOC_WRITE,(type),(nr),argtype)
    _IOWR_BAD = lambda type,nr,argtype:	_IOC(_IOC_READ|_IOC_WRITE,(type),(nr),argtype)

# block device ioctls

if sys.platform == 'linux':
    pass
