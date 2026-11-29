import argparse
from uuid import UUID

lock_dir = '/run/revdsetup'
gpt_type = UUID('e8cc3cbd-4838-448b-8789-9a14fd64c6ed')
tmp_gpt_type = UUID('e25f45d9-4f00-4154-a822-ae6a0eafd07f')
tmp_gpt_label = 'revdsetup temporary reserved'

parser = argparse.ArgumentParser(
    prog="revdsetup",
    description="Utility to manipulate REVD partitions and map them into the kernel",
    allow_abbrev=False)

parser.add_argument('--disable-lock', action='store_true',
    help="By default, revdsetup reserves a file-based lock under "+lock_dir+" to prevent "
         "concurrent operations from interfering with eachother. This option disables "
         "this mechanism, and should only be used in restricted environments where "
         "flock(2) is not available or the directory is not correctly set up.")

# TODO: --force-open

parser.add_argument("--no-part-table", action='store_true',
    help="When this option is used, revdsetup will never manipulate or even look at "
         "the partition table of the drive that the REVD partition belongs to. Instead:\n"
         " - if a command requires a partition table update as a prerequisite, the "
            "action needed is indicated and the command fails without performing any changes.\n"
         " - if a command would perform a partition table update after doing its work, the "
            "action needed is indicated after the work has been performed, and the command "
            "still exits successfully.\n"
         "Both of these may apply for a given command. You can also consult the command-specific "
         "documentation for what these requirements are.\n"
         "\n"
         "This option is needed in special setups where a REVD partition isn't the direct child of "
         "a drive with a partition table (though this should be avoided whenever possible) or "
         "when the partition table type is unsupported by revdsetup (currently only GPT is supported).")

parser.add_argument("--yes-lose-data", action='store_true',
    help="Skip confirmation prompts warning that (some of) the data on the specified device is about "
         "to be lost. Currently these are (1) the format command, when --migrate isn't passed, and "
         "(2) the resize command, when shrinking.")

subparsers = parser.add_subparsers(required=True, metavar='subcommand')

# subparsers = parser.add_subparsers(title="Manipulation commands")

# FORMAT

format_cmd = subparsers.add_parser('format',
    help="Format a new REVD partition, optionally preserving existing data",
    description=
        "Format a device into a new REVD partition by appending a header.\n\n"
        "The existing data is 'lost' (mostly left untouched but will appear scrambled when the REVD "
        "partition is later opened). To preserve it, ensuring it correctly becomes the "
        "contents of the created REVD partition, pass --migrate: a note will be made in the "
        "header that this range holds valid non-reversed data. By default --migrate preserves all "
        "of the existing data, so the partition will be enlarged towards the right (to make space "
        "for the header and any residual space to complete the last chunk) and unless --no-sentinel "
        "is passed, also by one sector towards the left. There must be enough free space around "
        "the partition for this to succeed. If you wish to do this enlargement yourself, "
        "see --padding-start and --padding-end.")

format_cmd.add_argument('device', help="device path")

format_cmd.add_argument('-S', '--chunk-size', default="128M",
    help="Contents are divided into atomic chunks of this size, and reversal will only happen at the "
         "chunk boundary. This mitigates the performance loss of sequential reads due to missed "
         "read-ahead optimizations in the underlying storage. In return, the size can only change "
         "in steps of this chunk size.\n\n"
         "Specified as a number of 512-byte sectors, or with a 'K', 'M' or 'G' suffix for KiB, MiB "
         "and GiB respectively. For performance it is recommended to set this to a power of two. "
         "Cannot be changed after creation. (default: 128M)")

format_meta_opts = format_cmd.add_argument_group('Metadata options')

format_meta_opts.add_argument('-U', '--uuid', type=UUID,
    help="Use this as UUID of the REVD partition rather than creating a random one. "
         "Generally you should not need/use this.")

format_meta_opts.add_argument('--content-type', type=UUID, metavar='GUID',
    help="GPT partition type describing the contents of this REVD partition (default: taken "
         "from the existing partition table entry if --migrate, empty otherwise).")

format_meta_opts.add_argument('--label',
    help="REVD partition label.")

format_meta_opts.add_argument('--no-set-type', action='store_true',
    help="By default, the partition table entry for the passed device is changed to have a GPT type "
         "of "+str(gpt_type)+" to indicate it is a REVD partition. "
         "Pass this or --no-part-table to disable.")

format_layout_opts = format_cmd.add_argument_group('Layout options (advanced)',
    description=
        "A REVD partition consists of storage for its contents, plus some non-content sectors before "
        "and after it. These options control where each section starts and ends, as well as how the "
        "non-content sectors are used. If you set any of them, remember that the content storage "
        "must be an integer number of chunks long. In other words, subtracting --padding-start and "
        "--padding-end from the current size of the passed device must give a multiple of --chunk-size.\n"
        "As a final step, if either of the two non-content sections have more than --chunk-size unused "
        "sectors, the content storage is expanded to fill them as much as possible. If --migrate is "
        "in effect, this expansion manifests as extra space at the *end* of the previous contents.")

format_layout_opts.add_argument('--no-sentinel', action='store_true',
    help="Do not prepend a sentinel block.\n"
         "By default, in addition to appending a header block, a 'sentinel' block is also prepended "
         "to prevent the REVD partition from being detected as the type of its (previous) contents. "
         "The block also serves as a backup of the header.")

format_layout_opts.add_argument('--padding-start', metavar='N', type=int,
    help="Do not use the first N sectors of the device as content storage (any data in these sectors "
         "is lost). In other words, the contents will begin at the Nth sector. If less than 1, "
         "the partition is enlarged towards the left to make space for the sentinel (unless disabled, "
         "see --no-sentinel).\n\n"
         "This option is useful if you're enlarging the partition yourself, or to ensure the content "
         "chunks are aligned in the drive. Given as an amount of 512-byte sectors. Defaults to "
         "0 if --migrate, otherwise it gets set to the smallest value that accommodates the sentinel "
         "(if requested) and an integer number of chunks.")

format_layout_opts.add_argument('--padding-end', metavar='N', type=int,
    help="Do not use the last N sectors of the device as content storage (any data in these sectors "
         "is lost). In other words, the contents will end at the (N+1)th sector from the right. "
         "If less than 1, the partition is enlarged towards the right to make space for the header.\n\n"
         "This option is useful if you're enlarging the partition yourself. Given as an amount of 512-byte "
         "sectors. If --migrate is passed this defaults to (-chunk_size, 0], i.e. the partition is "
         "enlarged as needed to make space for both the header and remaining part of the last chunk. "
         "If not, it defaults to 1.")

# RESIZE

resize_cmd = subparsers.add_parser('resize',
    help="Resize a REVD partition, updating any active kernel mappings")

# TODO

# subparsers = parser.add_subparsers(title="Read-only and kernel-only commands")

# OPEN

open_cmd = subparsers.add_parser('open',
    help="Install kernel mappings for a REVD partition, exposing its contents as a DM device",
    description=
        "Install kernel mappings for a REVD partition, exposing its contents as a new "
        "device-mapper device.\n"
        "The REVD partition isn't touched.")

open_cmd.add_argument('device', help="REVD device path")
open_cmd.add_argument('name', help="Name of the created DM device")

open_cmd_dm_opts = open_cmd.add_argument_group('DM device options')
open_cmd_dm_opts.add_argument('--ro', action='store_true', help="Create a read-only DM device")
open_cmd_dm_opts.add_argument('--uid', help="Owner UID of the DM device")
open_cmd_dm_opts.add_argument('--gid', help="Owner GID of the DM device")
open_cmd_dm_opts.add_argument('--mode', type=ascii, help="Mode set on the DM device")

# DUMP

dump_cmd = subparsers.add_parser('info',
    help="Dump header info and consistency check status of a REVD partition")

dump_cmd.add_argument('device', help="REVD device path")
