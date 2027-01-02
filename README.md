# revdsetup

This is a lightweight storage layer (like LUKS or LVM) with a simple objective: allowing the *start point* of a partition to move efficiently, rather than the *end point*. In a dual-boot setup, using this layer on the last partition allows you to easily change the split of space given to each OS.

## Background

Almost all volume types only allow setting their end point when resizing (changing the amount of free space that follows). This means once you've partitioned a drive, it's not possible to change the split of space available to each volume: you could easily resize the first partition, but the remaining one(s) cannot fill the empty space without a re-format or mass-move, which is slow, risky and trashes the drive's lifespan.

revdsetup offers a simple, somewhat silly, solution to this problem for dual boot setups (or in general, pairs of partitions): an intermediate layer that exposes physical storage in reverse. That way, when the *end point* of logical storage moves, the effect on physical storage is that it's the *start point* that does. The work of changing the split thus reduces to resizing both filesystems appropriately. Here's an example:

![Simple example diagram showing a dual-boot setup. The second filesystem is inside a REVD volume, and the steps to move the split to the left are shown. First, the first filesystem is shrunk, leaving empty space between the two partitions. Then, the REVD partition is grown to fill this empty space. This causes a bunch of free space to appear following the second filesystem, which can then be grown to fill it.](./assets/simple_example.png)

The actual details are a bit more complicated. Many storage controllers have read-ahead optimizations: when they detect consecutive blocks being read in sequence, they prepare the next blocks ahead of time. Unfortunately these rarely trigger in reverse. revdsetup mitigates this by splitting the payload in big *chunks* of data, and reversing the order of these chunks rather than every individual sector.

## Usage

> [!WARNING]
> revdsetup is in the proof-of-concept stage. Although I've put some decent effort into preventing fatal usage mistakes, it might have bugs. It might lose your data. Make your backups. See also the last section.

**Basic usage.** revdsetup works similarly to cryptsetup: you format a new REVD volume with `revdsetup format`, then open it with `revdsetup open`. This makes a new virtual device appear, where you place your stuff (maybe you'd directly format and mount a FS here, or it could be a LUKS or LVM volume). The benefit is `revdsetup resize`, which instantly changes the size of this virtual device *moving the REVD volume's start point* by the same amount. By default it also updates the partition bounds to reflect the changes.

**Migration.** You can migrate an existing setup to revdsetup with no upfront work. Passing the `--migrate` flag to `revdsetup format` makes it so that once formatting is done, the device created by `revdsetup open` has the same contents as the partition passed to `revdsetup format` previously did (the partition is grown a tiny bit to make space for metadata, so it should have some free space around it). `revdsetup resize` will still be instant until you shrink past the size the partition had at format time. For example, if `format --migrate` was called on a 100GB partition, a resize to 110GB is instant. Following up with a shrink to 100GB is also instant. But a further shrink to 90GB will move 10GB of data to the start of the REVD volume. Resizes can be safely interrupted and resumed at any time, and don't prevent a REVD volume from opening. In the worst case, a total of `format_time_size / 2` data will have to be moved through a migrated REVD volume's lifetime.

**Size terminology.** Throughout the CLI and documentation, a few terms are used to describe size:

 - **Sector**: Always 512 bytes. Minimal addressible unit in a block device.
 - **Block**: An aligned group of sectors, whose size is reported by the storage controller (the passed device's "physical block size"). revdsetup assumes that partitions can be resized in steps of this size.
 - **Chunk**: Group of sectors whose size is selected at format time and can't be changed later. The contents of the REVD volume can only be sized in steps of this size. See the background section.

**Moving to another drive.** It's not a good idea to copy the blocks that make up a REVD volume to another drive; the drives could have different block sizes, you may be copying useless blocks if the volume is in the middle of a resize, etc. Instead, format a new REVD volume at the target disk, open both REVD volumes, and copy the contents over.

**Platform integration.** See [`extra`](./extra/) for a number of patches and modules that enhance integration of revdsetup with other tools and OSes. Currently there's a nixpkgs package and a NixOS module to open REVD volumes as part of the boot process.

## Install / status

Although revdsetup does most of the work in userspace, it does require a small addition to the kernel for the hot path: a `reversed` device-mapper target that works much like [`linear`](https://docs.kernel.org/admin-guide/device-mapper/linear.html) but exposes the blocks in reversed order. I think this target is simple and has some uses beyond revdsetup, so ideally I'd try to see if upstream is willing to take it in... but for now, you can find the kernel patch in [`dm-reversed.patch`](./dm-reversed.patch). <!-- FIXME --> It should be possible to offer it as an out-of-tree module, which should be easier to install, but it hasn't been done yet.

Right now, revdsetup is implemented in Python. There are no Python dependencies, but the commands `dmsetup` (from LVM) and `blockdev` (from util-linux) must be available at runtime. `dmsetup` (and the `reversed` DM target) is only required for `revdsetup open`. <!-- FIXME: list minimally supported python version -->

Partition table updates are not implemented yet, so you need to use `--no-part-table`: revdsetup will tell you any partition table updates needed, and you'll have to perform them manually. I'm not sure it'll be possible to implement partition table updates on online operations without kernel API changes...

Data moves are not implemented yet. These are only needed if you migrated into the system and wish to shrink past the size it had at format time.

Ideally I'd want to migrate it to C or Rust and remove these two command dependencies (we would use libdevmapper directly) but I am: depressed. Also, despite the code's basic provisions for non-Linux platforms, the code is currently untested (and probably broken) in those. It assumes an environment with `/dev/fd` and (for optional features) `/dev/block`, `/sys/dev/block` and `/proc`.

Both the CLI and the implementation are designed to be idempotent and safely interruptible: running a command twice does nothing, and an interrupted command can be invoked again to complete remaining work. Devices are fsync'ed as needed to ensure the drive/volume is never left in an inconsistent state. `revdsetup format --migrate` is an exception to the idempotency part.

## Words of warning

Although revdsetup tries to detect most user mistakes and bail out, some of them are only warnings, and a few cannot be feasibly detected.

Due to its nature, a REVD volume has its header at the end rather than at the start. This means if its partition is grown towards the right (for example, by running `growpart` on the drive) it becomes invalid, as the header cannot be found. There's a header backup (the sentinel block) at the start of the volume to recover from these mistakes, but the `recover` command isn't yet implemented.

Attention is drawn to partition table updates: for convenience, some revdsetup operations will also update the partition table of the device's enclosing drive as needed. This can be disabled using `--no-part-table`, in which case partition table updates will have to be done manually by the user. **If multiple tasks are trying to update the partition table concurrently, data loss can occur**. revdsetup follows systemd's [block device locking convention](https://systemd.io/BLOCK_DEVICE_LOCKING/); it calls `flock(2)` on block devices while using them. It is thus safe to run multiple revdsetup instances concurrently, and they will not interfere with udevd or other tasks following the convention (like udisks or cryptsetup). But any programs not following the convention (like fdisk or GNU parted) should not be run concurrently. This applies especially if revdsetup is invoked in an automated fashion. By default, revdsetup will warn if it detects other processes having the device open.
