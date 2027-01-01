#!/usr/bin/env python3

from dataclasses import dataclass
import errno
import os
import sys
import re
import stat
from contextlib import contextmanager
from subprocess import run, CalledProcessError, PIPE
from typing import Callable, Literal
from uuid import uuid4

import header
import cli
import native

args = cli.parser.parse_args()

@dataclass
class RevdsetupError(Exception):
	message: str
	code: int = 1

def warning(message: str):
	print("warning:", message, file=sys.stderr, flush=True)

# GENERAL UTILITIES

def ceil_idiv(n: int, d: int):
	return (n+d-1) // d

def safe_fullmatch(pattern: str, string: str):
	if m := re.fullmatch(pattern, string):
		return m
	raise AssertionError(f"{string!r} does not match /{pattern}/")

def parse_size(x: str, label: str, default_unit: int = 1):
	if not (m := re.fullmatch(r'(\d+)([KMG]?)', x)):
		raise RevdsetupError(f'Invalid {label} {x!r}')
	return int(m.group(1)) * { '': default_unit, 'K': 2, 'M': 2*1024, 'G': 2*1024**2 }[m.group(2)]

def format_size_human(sectors: int):
	size = sectors/2
	factor = 1
	while factor < 5 and round(size) >= 10000:
		size /= 1024
		factor += 1
	size = (
		f'{size:.2f}' if size < 100 else
		f'{size:.1f}' if size < 1000 else
		f'{size:.0f}'
	)
	unit = ('B', 'KiB', 'MiB', 'GiB', 'PiB', 'TiB')[factor]
	return f'{size} {unit}'

def format_size(sectors: int):
	return f'{sectors} sectors ({format_size_human(sectors)})'

def lose_data_prompt(statement: str):
	if args.yes_lose_data:
		print(f"{statement} (yes)")
		return
	answer = input(f"{statement}. Type 'yes' to confirm: ")
	if answer == 'yes': return
	print('Operation aborted.', file=sys.stderr)
	exit(2)

# I/O UTILITIES

def check_dm_env():
	global rev_target_version

	if sys.platform != 'linux':
		raise RevdsetupError("'revdsetup open' currently only supports Linux")

	# FIXME: warn if kernel is too old

	try:
		out = run(['dmsetup', 'target-version', 'reversed'], check=True, stdout=PIPE, text=True)
		rev_target_version = tuple(map(int, safe_fullmatch(r'reversed +v(\d+)\.(\d+)\.(\d+)\n', out.stdout).groups()))
	except (CalledProcessError, OSError) as exc:
		raise RevdsetupError(
			f"Failed to retrieve version of the reversed DM target ({exc}). "
			"'revdsetup open' requires the kernel to be compiled with support for the 'reversed' DM target."
		) from exc

def rdev_to_dmsetup_args(rdev: int):
	return '-j', str(rdev>>8), '-m', str(rdev&0xFF)

def dm_list_devices():
	try:
		out = run(['dmsetup', 'info', '-c', '--noheadings', '-o', 'devno'], check=True, stdout=PIPE, text=True)
	except CalledProcessError as exc:
		raise RevdsetupError(f"Failed to list DM devices ({exc}).") from exc
	return list(map(parse_rdev, out.stdout.splitlines()))

def dm_get_property(rdev: int, prop: str):
	try:
		out = run(['dmsetup', 'info', '-c', '--noheadings', '-o', prop, *rdev_to_dmsetup_args(rdev)], check=True, stdout=PIPE, text=True)
	except CalledProcessError as exc:
		raise RevdsetupError(f"Failed to get UUID of DM device ({exc}).") from exc
	return out.stdout.rstrip()

def dm_get_deps(rdev: int):
	try:
		out = run(['dmsetup', 'deps', *rdev_to_dmsetup_args(rdev)], check=True, stdout=PIPE, text=True)
	except CalledProcessError as exc:
		raise RevdsetupError(f"Failed to list DM device dependencies ({exc}).") from exc
	deps = safe_fullmatch(r'\d+ dependencies\t:((?: \(\d+, \d+\))*)\n', out.stdout).group(1)
	rdevs: list[int] = []
	while deps:
		major, minor, deps = safe_fullmatch(r' \((\d+), (\d+)\)(.*)', deps).groups()
		assert int(minor) < 0x100
		rdevs.append(int(major) << 8 | int(minor))
	return rdevs

def dm_get_table(rdev: int):
	try:
		return run(['dmsetup', 'table', *rdev_to_dmsetup_args(rdev)], check=True, stdout=PIPE, text=True).stdout
	except CalledProcessError as exc:
		raise RevdsetupError(f"Failed to list DM device dependencies ({exc}).") from exc

def fmt_dm_dev(rdev: int):
	try:
		return dm_get_property(rdev, 'name')
	except RevdsetupError:
		return fmt_rdev(rdev)

def fmt_rdev(x: int):
	return f'{x>>8}:{x&0xFF}'
def parse_rdev(x: str):
	major, minor = map(int, safe_fullmatch(r'(\d{1,3}):(\d{1,3})', x).groups())
	assert minor < 0x100
	return major << 8 | minor

# a limitation of flock(2) is that it's oblivious to uses of the same device
# through a different device node (though creating multiple device nodes for a device
# is quite rare a setup)
@contextmanager
def lock_file(fd: int, label: str, exclusive: bool):
	def enter(fd: int, label: str, exclusive: bool):
		if sys.platform != 'linux':
			return # FIXME: BSD should also support flock(2)
		flag = native.LOCK_EX if exclusive else native.LOCK_SH
		try:
			native.flock(fd, native.LOCK_NB | flag)
			return True
		except BlockingIOError as exc:
			assert exc.errno == errno.EWOULDBLOCK
		if not exclusive:
			warning(f'{label} is locked by another task.')
		elif args.force_open:
			warning(f'{label} is locked by another task; proceeding anyway without a lock (--force-open).')
		else:
			print(f'{label} is locked by another task, waiting for it to finish...', flush=True, file=sys.stderr)
			native.flock(fd, flag)
			return True

	# TODO: assert not entered more than once concurrently
	do_unlock = enter(fd, label, exclusive)
	try:
		yield
	finally:
		if do_unlock:
			native.flock(fd, native.LOCK_UN)

def lsof(criteria: Callable[[str], bool | None], procfs_root: str = '/proc'):
	flags = os.O_RDONLY | os.O_CLOEXEC
	try:
		self_pid = os.getpid()
		procfs = os.open(procfs_root, flags | os.O_DIRECTORY)
		checked_files: dict[str, bool | None] = {}
		for dname in os.listdir(procfs):
			if not dname.isdecimal(): continue
			pid = int(dname)
			if pid == self_pid: continue
			try:
				pidfds = os.open(dname + '/fd', flags | os.O_DIRECTORY, dir_fd=procfs)
			except (PermissionError, FileNotFoundError):
				continue
			for fname in os.listdir(pidfds):
				_fd_val = int(fname)
				try:
					fd_target = os.readlink(fname, dir_fd=pidfds)
				except (PermissionError, FileNotFoundError):
					continue
				if fd_target[0] != '/': continue
				value = checked_files.get(fd_target)
				if value == None:
					value = checked_files[fd_target] = criteria(fd_target)
				if not value: continue
				try:
					with open(os.open(dname + '/comm', flags, dir_fd=procfs), 'rb') as f:
						comm = f.read()[:-1]
				except (PermissionError, FileNotFoundError):
					break
				yield pid, comm
				break
			os.close(pidfds)
		os.close(procfs)
	except OSError as exc:
		warning(f'Failed to check procfs: {exc}')

class BlockDev:
	def __init__(self, path: str, read_only: bool, role: Literal['container', 'drive']):
		self.path = path
		self.read_only = read_only
		self.role = role
		role_desc = { 'container': 'volume device', 'drive': 'whole drive device' }[self.role]
		self.label = f'{role_desc} {self.path!r}'
		self.open_flags = (os.O_RDONLY if read_only else os.O_RDWR) | os.O_CLOEXEC
		try:
			self.fd = os.open(path, self.open_flags)
		except OSError as exc:
			raise RevdsetupError(f'Failed to open {path!r}: {exc}') from exc

		self.stats = os.stat(self.fd)
		isbdev = stat.S_ISBLK(self.stats.st_mode)
		isreg = stat.S_ISREG(self.stats.st_mode)
		if not (isbdev or isreg):
			raise RevdsetupError(f'File {path!r} is not a block device or a regular file')
		self.isbdev = isbdev

		try:
			# we want blockdev for its platform and file fallback support, but its -- support is broken
			# and it offers NO WAY of operating on an already open filesystem, it wants a path to open...
			self.size = int(run(['blockdev', '--getsz', '/dev/fd/0'], stdin=self.fd, check=True, stdout=PIPE, text=True).stdout)
			if args.block_size != None:
				pbsz = args.block_size * 512
			elif isbdev:
				pbsz = int(run(['blockdev', '--getpbsz', '/dev/fd/0'], stdin=self.fd, check=True, stdout=PIPE, text=True).stdout)
			else:
				pbsz = os.statvfs(self.fd).f_bsize
			assert pbsz % 512 == 0
			self.block_size: int = pbsz // 512
		except (CalledProcessError, OSError) as exc:
			raise RevdsetupError(f"Failed to retrieve size and block size of {self.path!r}: {exc}") from exc

		if not (self.block_size > 0):
			raise RevdsetupError(f"Invalid reported block size of {self.path!r}: {self.block_size}")
		if self.block_size.bit_count() != 1:
			warning(f"Reported block size of {self.path!r} is not a power of two: {self.block_size}")
		if self.size % self.block_size != 0:
			warning(f"Reported size of {self.path!r} is not a multiple of the reported block size!")

		if role == 'container':
			self.drive_loaded = False

	def _reserve_open(self):
		try:
			# for read only operations we don't care about O_EXCL; that's mostly used
			# to detect kernel users, which have no reason to write to the metadata
			if not self.read_only and self.role != 'drive':
				return os.open(f'/dev/fd/{self.fd}', self.open_flags | os.O_EXCL), None
		except OSError as exc:
			if exc.errno == errno.EBUSY:
				reason = f'{self.label} already in use'
				try:
					if dm_dev := self.open_revd_dev():
						return None, dm_dev
				except RevdsetupError as exc:
					raise RevdsetupError(f'{self.label} already in use, and trying to find open DM device failed: {exc.message}') from exc
			else:
				reason = f'Failed to reopen {self.label} exclusively: {exc}'
			if args.force_open:
				warning(f'{reason}; proceeding anyway (--force-open)')
			else:
				raise RevdsetupError(reason) from exc
		return None, None

	@contextmanager
	def reserve(self):
		with lock_file(self.fd, self.label, exclusive=not self.read_only):
			self.warn_lsof()

			excl_fd, dm_dev = self._reserve_open()
			try:
				yield (excl_fd if excl_fd != None else self.fd), dm_dev
			finally:
				if excl_fd != None:
					os.close(excl_fd)

	def warn_lsof(self):
		if sys.platform != 'linux' or args.no_lsof:
			return
		stats = self.stats
		def criteria(path2: str):
			try:
				stats2 = os.stat(path2)
			except FileNotFoundError:
				return
			except PermissionError:
				return False
			if stat.S_IFMT(stats2.st_mode) != stat.S_IFMT(stats.st_mode):
				return False
			if self.isbdev:
				return stats2.st_rdev == stats.st_rdev
			return stats2.st_ino == stats.st_ino and stats2.st_dev == stats.st_dev
		other_pids = list(lsof(criteria))
		if not other_pids:
			return
		other_pids_str = ', '.join( f'{pid} {repr(comm)[1:]}' for pid, comm in other_pids )
		warn_text = f"Other processes have {self.label} open: {other_pids_str}."
		if self.role == 'drive':
			warn_text += " Make sure NOT to overwrite the partition table with an older copy, as this would effectively undo revdsetup's changes and possibly result in loss of data."
		warning(warn_text)

	def open_revd_dev(self):
		if args.force_open: return
		if not (self.role == 'container' and self.isbdev): return
		if sys.platform != 'linux': return

		dmdevs = dm_list_devices()
		dmdevs = [ d for d in dmdevs if self.stats.st_rdev in dm_get_deps(d) ]
		if not dmdevs: return
		if len(dmdevs) > 1:
			raise RevdsetupError(f'Found {len(dmdevs)} DM devices using {self.label}.')
		dmdev, = dmdevs

		dmuuid = dm_get_property(dmdev, 'uuid')
		if not dmuuid.startswith('REVD-'):
			raise RevdsetupError(f"Found a DM device using {self.label}, but it's not ours")

		return dmdev

	def open_whole_drive(self):
		'''
		only available on container devices. look up the partition number and position of 'self'
		within its drive, locate and open the device for the whole drive
		'''
		assert self.role == 'container' and not args.no_part_table
		if self.drive_loaded: return self.drive

		not_partition_message = (
			"Not a partition device. It is recommended to create REVD volumes directly on partitions whenever possible. "
			"For more complex setups, --no-part-table is needed."
		)
		if not self.isbdev:
			raise RevdsetupError(not_partition_message)

		try:
			self.sysfs_dir = os.open(f'/sys/dev/block/{fmt_rdev(self.stats.st_rdev)}', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
		except OSError as exc:
			raise RevdsetupError(f'Failed to access sysfs directory: {exc}') from exc

		# FIXME: support for the fake partition devices created by kpartx
		try:
			fd = os.open('start', os.O_RDONLY | os.O_CLOEXEC, dir_fd=self.sysfs_dir)
		except OSError as exc:
			if exc.errno == errno.ENOENT:
				raise RevdsetupError(not_partition_message) from exc
			raise RevdsetupError(f'Failed to read partition start: {exc}') from exc
		with open(fd, 'rb') as f:
			self.part_start = int(f.read())

		try:
			fd = os.open('../dev', os.O_RDONLY | os.O_CLOEXEC, dir_fd=self.sysfs_dir)
		except OSError as exc:
			raise RevdsetupError(f'Failed to read whole drive device number: {exc}') from exc
		with open(fd, 'rb') as f:
			whole_drive_rdev = f.read().strip().decode('ascii')
		assert whole_drive_rdev == fmt_rdev(parse_rdev(whole_drive_rdev))
		try:
			self.drive = BlockDev(f'/dev/block/{whole_drive_rdev}', self.read_only, 'drive')
		except RevdsetupError as exc:
			raise RevdsetupError(f'Failed to open whole drive: {exc.message}') from exc
		if self.drive.block_size != self.block_size:
			raise RevdsetupError(f"Different reported physical block size for whole drive ({self.drive.block_size}) than partition ({self.block_size})")

		self.drive_loaded = True
		return self.drive

	def write_sectors(self, sector: int, data: bytes):
		assert not self.read_only
		assert sector >= 0
		assert len(data) % 512 == 0, f'invalid length: {len(data)}'
		ret = os.pwrite(self.fd, data, sector * 512)
		assert ret == len(data)

	@contextmanager
	def edit_partition_table(self):
		try:
			with self.open_whole_drive().reserve():
				# TODO: read and parse PT
				yield pt
				# TODO: write PT
		except RevdsetupError as exc:
			raise RevdsetupError(f"Failed to update partition table: {exc.message}") from exc

# MAIN LOGIC

def read_header():
	if container.size < 1:
		raise RevdsetupError(f'{container.label} too small!')
	hd_pos = container.size - 1
	try:
		block = os.pread(container.fd, 512, hd_pos * 512)
	except OSError as exc:
		raise RevdsetupError(f'Failed to read header block: {exc}') from exc
	assert len(block) == 512
	try:
		return hd_pos, header.decode_header_sector(block)
	except ValueError as exc:
		raise RevdsetupError(f'Failed to parse header block: {exc.args[0]}') from exc

def write_header():
	try:
		if hd.use_sentinel:
			for offset in {0, first_used_block() * container.block_size}:
				container.write_sectors(offset, header.encode_sentinel_sector(hd_pos - offset, hd))
			os.fsync(container.fd)
		container.write_sectors(hd_pos, header.encode_header_sector(hd))
		os.fsync(container.fd)
	except OSError as exc:
		raise RevdsetupError(f'Failed to write header block(s): {exc}') from exc

def command_format():
	if container_dmdev != None:
		raise RevdsetupError(f"{container.label} is an open REVD volume ({fmt_dm_dev(container_dmdev)}).")
	if args.expected_size != None and container.size != args.expected_size:
		raise RevdsetupError(
			f"The passed device's size ({container.size} sectors) does not match --expected-size. "
			"If you were instructed to resize the partition, check that you did so correctly and that the "
			"changes took effect on the partition device (you might need to run partprobe)."
		)

	chunk_size, migrate, padding_start, padding_end, use_sentinel = args.chunk_size, args.migrate, args.padding_start, args.padding_end, not args.no_sentinel

	uuid = args.uuid or uuid4()
	inner_type, label = args.content_type, args.label

	chunk_size = parse_size(chunk_size, 'chunk size')
	if not chunk_size:
		raise RevdsetupError('Chunk size cannot be zero')
	if chunk_size.bit_count() != 1:
		warning('Chunk size is not a power of 2')
	if chunk_size % container.block_size:
		warning(f"Chunk size is not a multiple of the device's physical block size ({container.block_size} sectors)")

	if migrate:
		if padding_start == None:
			padding_start = 0
		if padding_end == None:
			padding_end = -(-(container.size - padding_start) % chunk_size)
	else:
		if padding_end == None:
			padding_end = 1
		if padding_start == None:
			contents_size = container.size - padding_end - int(use_sentinel)
			padding_start = int(use_sentinel) + contents_size % chunk_size

	if padding_start % container.block_size:
		warning(f"Storage contents not aligned with device's physical block size ({container.block_size} sectors)")
	storage_sectors = container.size - padding_start - padding_end
	if storage_sectors < 0:
		raise RevdsetupError(f'{container.label} is too small to accommodate a REVD volume of the selected layout.')
	if storage_sectors < 4:
		warning(
			f"REVD volumes can only be resized in steps of their chunk size, and the volume in its current size carries only a few chunks. "
			"Consider lowering the chunk size."
		)
	if storage_sectors % chunk_size:
		raise RevdsetupError('Content storage length must be a multiple of --chunk-size (check --padding-start and --padding-end)')

	if not args.allow_nesting and migrate and padding_start >= 0:
		payload_header = os.pread(container.fd, len(header.MAGIC), padding_start * 512)
		assert len(payload_header) == len(header.MAGIC)
		if payload_header == header.MAGIC:
			raise RevdsetupError(
				"Refusing to create a REVD volume containing what appears to be another REVD volume (did you run `format --migrate` twice?). "
			    "Pass --allow-nesting to override this check."
			)

	if not migrate:
		lose_data_prompt(f"{container.path} ({format_size_human(container.size)}) will be formatted as a REVD volume. ALL DATA ON IT WILL BE LOST.")

	used_start_sectors = int(use_sentinel)
	used_end_sectors = 1

	enlarge_start = ceil_idiv(-min(padding_start - used_start_sectors, 0), container.block_size)
	enlarge_end = ceil_idiv(-min(padding_end - used_end_sectors, 0), container.block_size)
	if enlarge_start or enlarge_end:
		new_padding_start = padding_start + enlarge_start * container.block_size
		new_padding_end = padding_end + enlarge_end * container.block_size
		new_size = container.size + (enlarge_start + enlarge_end) * container.block_size
		requirements = ' and '.join(
			f'{n} blocks towards the {side}' for n, side in ((enlarge_start, 'left'), (enlarge_end, 'end')) if n
		)
		if args.no_part_table:
			extra_opts = " ".join([
				f'--expected-size={new_size}',
				f'--padding-start={new_padding_start}',
				f'--padding-end={new_padding_end}',
			])
			raise RevdsetupError(
				f"The selected layout requires the partition to be enlarged by {requirements}, "
				"but --no-part-table was passed, so revdsetup will not edit the partition table for you. "
				f"Enlarge the partition exactly as instructed and invoke this command again with extra options `{extra_opts}`. "
				f"Keep in mind 'block' here is {container.block_size*512} bytes, but your partition table editor might use different units."
			)
		print(f'Partition will be enlarged by {requirements}.', flush=True)
		container.edit_partition_table().__enter__()
		# TODO: block size must at least be a multiple of PT units. if not equal, just warn. if not multiple, error out indicating the mismatch and maybe mention --block-size to override.
		# TODO: enlarge partition but do not yet write PT. instead, create and open excess partition devices.
		raise RevdsetupError("Partition table editing not implemented yet, please pass --no-part-table for now")

	assert padding_start >= 0 and padding_end >= 0
	assert (container.size - padding_start - padding_end) % chunk_size == 0

	# TODO: unless no_part_table or no changes/queries needed: load partition table, but if it fails, log only a warning.
	#       grab inner_type if --migrate, change part type unless --no-part-type <-- (check cli for exact semantics) (warn if --migrate and part type is already revdsetup)

	# expand content storage in steps of chunk_size (so that alignment does not change) filling as many unused sectors as possible,
	# and recalculate storage_sectors. however, this expansion must only append to the exposed contents, never prepend
	data_phys_start = padding_start
	padding_start = used_start_sectors + (padding_start - used_start_sectors) % chunk_size
	padding_end = used_end_sectors + (padding_end - used_end_sectors) % chunk_size
	storage_sectors = container.size - padding_end - padding_start
	linear_sectors = container.size - padding_end - data_phys_start
	assert storage_sectors % chunk_size == 0 and linear_sectors % chunk_size == 0
	storage_chunks = storage_sectors // chunk_size
	linear_chunks = (linear_sectors // chunk_size) if migrate else 0

	global hd, hd_pos
	hd_pos = container.size - 1
	hd = header.HeaderPayload(
		padding_sectors=padding_end - used_end_sectors,
		use_sentinel=use_sentinel,
		chunk_size=chunk_size,
		mapped_size=storage_chunks,
		linear_region_start=0,
		linear_region_size=linear_chunks,
		uuid=uuid, inner_type=inner_type, label=label or '',
	)
	hd.normalize() # linear_region_size might be 1
	write_header()
	print(f'Formatted REVD volume with {format_chunks(hd.mapped_size)} of contents', flush=True)

	# TODO: if a partition table update remains, fsync container device(s), then write partition table + close all partition devices + refresh them

def resolve_new_size():
	if args.target:
		if args.volume_size:
			return volume_end - first_used_block() * container.block_size
		else:
			return hd.mapped_size * hd.chunk_size
	if args.grow:
		args.volume_size = True
		return volume_end
	if args.grow_part:
		if args.no_part_table:
			raise RevdsetupError(
				"--grow-part requires consulting and updating the drive's partition table, which is incompatible with --no-part-table. "
				"Instead, manually expand the partition by moving its start point as much as possible; then use --grow."
			)
		args.volume_size = True
		raise RevdsetupError('Partition table parsing not implemented yet, for now resize partition yourself and use --grow') # TODO
	assert args.size != None
	return parse_size(args.size, 'target size')

def size_to_payload_chunks(size: int):
	if args.volume_size:
		if args.no_round:
			raise RevdsetupError("--no-round is incompatible with --volume-size (size is always rounded down)")
		new_first_block = ceil_idiv(volume_end - size, container.block_size)
		payload_growth = (first_used_block() - new_first_block) * container.block_size
		size = hd.used_chunks + payload_growth // hd.chunk_size
		if size < 0:
			raise RevdsetupError("Target size is too small to accomodate the REVD volume.")
		return size
	else:
		if args.no_round and size % hd.chunk_size:
			raise RevdsetupError(f"New size ({format_size(size)}) is not a multiple of the chunk size ({format_size(hd.chunk_size)}) and --no-round was passed")
		return ceil_idiv(size, hd.chunk_size)

def command_resize():
	show_progress = args.progress
	if show_progress == None:
		show_progress = os.isatty(1)
	move_chunk_size = parse_size(args.move_chunk_size, '--move-chunk-size')
	move_chunk_size = ceil_idiv(max(move_chunk_size, 1), container.block_size) * container.block_size

	size = resolve_new_size()
	# round / convert volume size to content chunks
	size = size_to_payload_chunks(size)

	header_flush_pending = False
	table_flush_pending = False
	is_shrink = False
	if size != hd.mapped_size:
		diff = format_chunks(abs(hd.mapped_size - size))
		is_shrink = size < hd.mapped_size
		if is_shrink:
			statement = f"shrink by {diff}"
		else:
			statement = f"grow by {diff}"
		print(f"Contents size is currently {format_chunks(hd.mapped_size)}. Setting to {format_chunks(size)} ({statement}).")
		if size < hd.mapped_size and not args.dry_run:
			lose_data_prompt(f"The last {diff} of data stored in the virtual device WILL BE LOST.")
		hd.mapped_size = size
		hd.normalize()
		header_flush_pending = True

	# unconditionally load and swap the table in a resize, to complete failed operations
	load_dm_table()
	table_flush_pending = True
	if is_shrink:
		swap_dm_table()
		table_flush_pending = False

	if first_used_block() < 0:
		print(f"Growing partition by {format_blocks(-first_used_block())}...")
		if not args.dry_run:
			if args.no_part_table:
				raise RevdsetupError(
					f"The selected size requires growing the REVD's volume partition by {-first_used_block()} blocks towards the left, "
					"but --no-part-table was passed, so revdsetup will not edit the partition table for you. "
					"Enlarge the partition exactly as instructed and invoke this command again. "
					f"Keep in mind 'block' here is {container.block_size*512} bytes, but your partition table editor might use different units."
				)
			raise RevdsetupError("Partition table editing not implemented yet, please pass --no-part-table for now") # TODO

	if header_flush_pending:
		print("Writing header...", flush=True)
		if not args.dry_run:
			write_header()
		header_flush_pending = False

	if table_flush_pending:
		swap_dm_table(flush=False)
		table_flush_pending = False

	def shrink_partition():
		if not (first_used_block() > 0): return
		print(f"Shrinking partition by {format_blocks(first_used_block())}...")
		if args.dry_run: return
		if args.no_part_table:
			new_dev_size = container.size - first_used_block() * container.block_size
			print(
				f"The passed device now contains {first_used_block()} unused blocks at the start. "
				f"It should be shrunk by that amount from the left (leaving it at a size of {format_size(new_dev_size)}) "
				"but --no-part-table was passed, so revdsetup will not edit the partition table for you. "
				"Manually shrink the partition as instructed. "
				f"Keep in mind 'block' here is {container.block_size*512} bytes, but your partition table editor might use different units.",
				flush=True
			)
			return
		raise RevdsetupError("Partition table editing not implemented yet, please pass --no-part-table for now") # TODO

	def do_move():
		nonlocal header_flush_pending, table_flush_pending
		if container_dmdev != None:
			raise RevdsetupError(f"Online data move not yet implemented; try again with the volume closed.")
		total_sectors = moved_chunks * hd.chunk_size
		moved_sectors = 0
		old_linear_region = hd.linear_region_start, hd.linear_region_size
		n_ops = 0
		try:
			while moved_sectors < total_sectors:
				if show_progress:
					dots = '.' * (1 + (n_ops % 3))
					progress_bar = f'Progress {100 * moved_sectors / total_sectors:5.2f}%{dots}'
					print(f'\r{progress_bar} ', end='', flush=True)
				to_move = min(move_chunk_size, total_sectors - moved_sectors)
				# TODO: read both, compare, issue writes
				moved_sectors += to_move
				linear_region_start = old_linear_region[0] + moved_sectors // hd.chunk_size
				if linear_region_start != hd.linear_region_start:
					hd.linear_region_start = linear_region_start
					hd.linear_region_size = old_linear_region[1] - 2 * (moved_sectors // hd.chunk_size)
					hd.normalize()
					header_flush_pending = True
				if FLUSH_CONDITIONS_APPLY:
					flush_header()
				n_ops += 1
		except KeyboardInterrupt as exc:
			flush_header()
			raise RevdsetupError(
				"Data move interrupted. Latest progress has been saved; resume by re-executing command. " \
				"Volume can be opened in the meantime."
			) from exc
		flush_header()

	def flush_header():
		nonlocal header_flush_pending
		if not header_flush_pending: return
		os.fsync(container.fd)
		write_header()
		header_flush_pending = False

	shrink_partition()

	if (hd.mapped_size < hd.linear_region_end) and not args.no_move:
		moved_chunks = min(hd.linear_region_end - hd.mapped_size, hd.mapped_size - hd.linear_region_start)
		print(f"Moving {format_chunks(moved_chunks)}...", flush=True)
		if not args.dry_run:
			raise RevdsetupError('The actual move is not implemented yet. Sowwy :(')
			do_move()
			assert hd.linear_region_start == 0 and hd.linear_region_size == 0
		else:
			hd.linear_region_start = hd.linear_region_size = 0

		shrink_partition()

def build_dm_table():
	targets= [
		(True, hd.linear_region_start, hd.linear_region_start),
		(False, min(hd.linear_region_end, hd.mapped_size), hd.linear_region_end),
		(True, hd.mapped_size, hd.mapped_size),
	]

	dm_targets: list[tuple[int, int, str, list[str]]] = []
	dev_spec = fmt_rdev(container.stats.st_rdev)
	offset = 0
	for reverse, end_point, src_offset in targets:
		end_point *= hd.chunk_size; src_offset *= hd.chunk_size
		size = end_point - offset
		assert size >= 0
		if not size: continue
		src_offset = payload_end() - src_offset

		if reverse:
			target_name, target_args = 'reversed', [hd.chunk_size]
		else:
			target_name, target_args = 'linear', []
		target_args += [dev_spec, src_offset]
		dm_targets.append(( offset, size, target_name, list(map(str, target_args)) ))

		offset += size

	return ''.join(' '.join(map(str, [*p, *a])) + '\n' for *p, a in dm_targets)

def load_dm_table():
	if container_dmdev == None: return
	common_args = rdev_to_dmsetup_args(container_dmdev)
	load_args = [*common_args, *(['--readonly'] if container_dmdev_ro else [])]
	dm_table = build_dm_table().encode()
	try:
		run(['dmsetup', 'load', *load_args], check=True, input=dm_table)
	except CalledProcessError as exc:
		raise RevdsetupError(f"Failed to load new table: {exc}") from exc

def swap_dm_table(flush: bool = True):
	if container_dmdev == None: return
	common_args = rdev_to_dmsetup_args(container_dmdev)
	resume_args = [*common_args, *([] if flush else ['--noflush', '--nolockfs'])]
	try:
		run(['dmsetup', 'resume', *resume_args], check=True)
	except CalledProcessError as exc:
		raise RevdsetupError(f"Failed to activate new table: {exc}") from exc

def command_open():
	if not container.isbdev:
		raise RevdsetupError("The `open` command doesn't work on regular files (yet), please set it up as a loop device and pass that device instead") # FIXME
	if container_dmdev != None:
		raise RevdsetupError(f"{container.label} is already open ({fmt_dm_dev(container_dmdev)}).")

	dm_name: str = args.name

	dm_uuid = f'REVD-{str(hd.uuid).replace("-", "")}'
	if hd.label:
		# FIXME: better sanitization?
		dm_label = ''.join(x for x in hd.label if x.isascii() and x.isprintable())
		dm_uuid += f'-{dm_label}'

	dmsetup_table = build_dm_table()
	dmsetup_args = ['--uuid', dm_uuid]
	if args.readonly: dmsetup_args += ['--readonly']

	# we need to close our O_EXCL handle, or DM will be unable to open one.
	# this is a bit hacky, but... we dup2() the non-O_EXCL FD into the (possibly)
	# O_EXCL one (closing it) so that __release__() still has an FD to close
	if container.fd != container_exclfd:
		os.dup2(container.fd, container_exclfd, inheritable=False)

	try:
		run(['dmsetup', 'create', *dmsetup_args, '--', dm_name], check=True, input=dmsetup_table.encode())
	except (CalledProcessError, OSError) as exc:
		raise RevdsetupError(f"Failed to create DM device ({exc}).") from exc

try:
	if args.command == 'open':
		check_dm_env()

	# despite 'open' not needing to write to the device, we open it in read-write mode
	# to get exclusive locking, as we *will* modify kernel state and the lock protects both.
	read_only = \
		(args.command == 'info') or \
		(args.command == 'resize' and args.dry_run)
	container = BlockDev(args.device, read_only, 'container')
	container_exclfd, container_dmdev = container.reserve().__enter__()

	payload_start = lambda: payload_end() - hd.used_chunks * hd.chunk_size
	payload_end = lambda: hd_pos - hd.padding_sectors
	max_volume_start = lambda: payload_start() - int(hd.use_sentinel)
	first_used_block = lambda: max_volume_start() // container.block_size
	def format_chunks(chunks: int):
		return f'{chunks} chunks ({format_size_human(chunks*hd.chunk_size)})'
	def format_blocks(blocks: int):
		return f'{blocks} blocks ({format_size_human(blocks * container.block_size)})'

	if args.command == 'format':
		command_format()
		exit()

	hd_pos, hd = read_header()
	volume_end = hd_pos + 1
	if container_dmdev != None:
		if (current_table := dm_get_table(container_dmdev)) != build_dm_table():
			warning("Currently loaded table doesn't match volume state. This is dangerous.")
		container_dmdev_ro = 'r' in dm_get_property(container_dmdev, 'attr')

	if args.command == 'info':
		# careful: consistency checks have intentionally not been run yet at this point;
		# do not assume that a specific sector/block/chunk address is valid
		print(f'REVD volume:')
		fields: list[tuple[str, object] | None] = [
			('Device block size:', format_size(container.block_size)),
			('Header position:', f'sector {hd_pos}'),
			None, # separator
			('Chunk size:', format_size(hd.chunk_size)),
			('Use sentinel:', { False: 'no', True: 'yes' }[hd.use_sentinel]),
			('Padding sectors:', format_size(hd.padding_sectors)),
			None, # separator
			('UUID:', hd.uuid),
			('Label:', repr(hd.label)),
			('Inner type:', hd.inner_type or '-'),
			None, # separator
			('Contents size:', format_chunks(hd.mapped_size)),
			('Linear range:', f'{format_chunks(hd.linear_region_size)} @ chunk {hd.linear_region_start}' if hd.linear_region_size else 'none'),
			None, # separator
			('First used block:', first_used_block()),
			('Contents storage:', f'sectors [{payload_start()}..{payload_end()})'),
		]
		label_size = max(len(f[0]) for f in fields if f)
		for f in fields:
			if not f:
				print()
				continue
			label, value = f
			print(f'  {label.ljust(label_size)} {value}')
		print()

	if first_used_block() < 0:
		raise RevdsetupError(
			f"REVD volume is invalid: its size is {format_size(container.size - max_volume_start())}, "
			f"but the passed device is {format_blocks(-first_used_block())} shorter. "
			"Either you've incorrectly resized its enclosing partition causing some of the data to be lost, or there's a bug in revdsetup."
		)
	# don't warn if there's less than a chunk of unused space, because user might want to force
	# the start point at a specific position while having the REVD volume use all the space it can
	if first_used_block() * container.block_size >= hd.chunk_size and args.command != 'resize':
		warning(
			f"The device's first {format_blocks(first_used_block())} are not part of the REVD volume; the enclosing partition can be resized to shed off this unused space, or the REVD volume can be grown to use it. "
			"`revdsetup resize` will by default do both of these things for you, but it's possible it got interrupted. Run again to fix. "
			"(It's safe to use the REVD volume in the meantime.)"
		)
	if hd.mapped_size < hd.used_chunks and args.command != 'resize':
		warning(
			f"Content storage is {format_chunks(hd.used_chunks)} on drive, but only its first {format_chunks(hd.mapped_size)} are accessible/valid. "
			"This means the REVD volume is in the middle of a shrink operation that requires moving some data; use `revdsetup resize --target` to resume or cancel it. "
			"(It's safe to use the REVD volume in the meantime.)"
		)

	if args.command == 'info':
		exit()

	if args.command == 'open':
		command_open()
	elif args.command == 'resize':
		command_resize()
	else:
		raise AssertionError(args.command)

except RevdsetupError as exc:
	print("error:", exc.message, file=sys.stderr)
	exit(exc.code)
