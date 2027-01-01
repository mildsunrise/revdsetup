#!/usr/bin/env python3

import os
from subprocess import run, PIPE
import random
from contextlib import contextmanager

@contextmanager
def attach_loop_device(filename: str):
	loopdev = run(['losetup', '-f', '--show', '--', filename], check=True, stdout=PIPE, text=True).stdout.strip()
	try:
		yield loopdev
	finally:
		run(['losetup', '-d', '--', loopdev], check=True)

@contextmanager
def open_revd(dev_fname: str, dm_name: str, readonly: bool=False):
	run_revdsetup('open', *( ['--readonly'] if readonly else [] ), '--', dev_fname, dm_name)
	dm_dev = f'/dev/mapper/{dm_name}'
	try:
		yield dm_dev
	finally:
		# we need --retry bc we're racing against udevd performing detection
		run(['dmsetup', 'remove', '--retry', '--', dm_name], check=True)

os.chdir(os.path.dirname(__file__))

def run_revdsetup(*args: str, exp_code: int = 0):
	args = '--block-size=8', '--no-part-table', '--yes-lose-data', *args
	print('running revdsetup with args:', args, flush=True)
	out = run(['../revdsetup/main.py', *args])
	assert out.returncode == exp_code, f'return code: {out.returncode}'
	print('---\n')

D_FILE = 'test_drive.raw'
ORIG_CONTENTS = random.randbytes(4096 * 3)
with open(D_FILE, 'wb') as f:
	f.write(ORIG_CONTENTS)

run_revdsetup('format', D_FILE, '--migrate', f'--chunk-size={8*2}', exp_code=1)

with open(D_FILE, 'wb') as f:
	f.write(b'\0' * (4096*3) + ORIG_CONTENTS + b'\0' * (4096*(1+2+1)))

run_revdsetup('format', D_FILE, '--migrate', f'--chunk-size={8*2}',
    f'--expected-size={8*(3+3+4)}',
	f'--padding-start={8*3}', f'--padding-end={8*3}',
	'--label=test', '--uuid=c65d7d99-c122-436b-a851-181304b63b51')

run_revdsetup('info', D_FILE)

DM_NAME = 'reversed_test_drive'
with attach_loop_device(D_FILE) as loopdev, open_revd(loopdev, DM_NAME) as dm_dev:
	with open(dm_dev, 'rb') as f:
		assert f.read() == ORIG_CONTENTS + b'\0' * (4096 * 5)
	ORIG_CONTENTS2 = random.randbytes(4096 * 8)
	with open(dm_dev, 'wb') as f:
		assert f.write(ORIG_CONTENTS2) == len(ORIG_CONTENTS2)
		os.fsync(f.fileno())
	with open(dm_dev, 'rb') as f:
		assert f.read() == ORIG_CONTENTS2

# simulate partition growth
run(['fallocate', '-i', '-o', '0', '-l', str(4096 * 5), '--', D_FILE], check=True)

run_revdsetup('resize', D_FILE, '--grow')

with attach_loop_device(D_FILE) as loopdev, open_revd(loopdev, DM_NAME, readonly=True) as dm_dev:
	with open(dm_dev, 'rb') as f:
		ORIG_CONTENTS3 = f.read()
		assert ORIG_CONTENTS3.startswith(ORIG_CONTENTS2)
		assert len(ORIG_CONTENTS3) == len(ORIG_CONTENTS2) + (4096 * 4)
	run_revdsetup('resize', loopdev, '--size', str(8 * 7))
	with open(dm_dev, 'rb') as f:
		assert f.read() == ORIG_CONTENTS2
	open(dm_dev, 'wb')
