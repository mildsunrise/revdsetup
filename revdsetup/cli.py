import argparse
from uuid import UUID
import re
import textwrap

gpt_type = UUID('e8cc3cbd-4838-448b-8789-9a14fd64c6ed')
tmp_gpt_type = UUID('e25f45d9-4f00-4154-a822-ae6a0eafd07f')
tmp_gpt_label = 'revdsetup temporary reserved'
VERSION = '1.0.0'

# yes, i know i'm relying on a non-public API.
class WsPreservingHelpFormatter(argparse.HelpFormatter):
	def _split_lines(self, text, width):
		return self._fill_text(text, width, '').replace('\n\n', '\n').split('\n')
	def _fill_text(self, text, width, indent):
		def wrap_paragraph(text):
			prefix = re.match(r'\s*(?:-\s+)?', text).group(0)
			return textwrap.fill(text[len(prefix):], width,
				initial_indent=indent + prefix,
				subsequent_indent=indent + ' ' * len(prefix))
		return '\n'.join(map(wrap_paragraph, text.split('\n')))

parser_kwargs = dict(formatter_class=WsPreservingHelpFormatter)

parser = argparse.ArgumentParser(
    prog="revdsetup",
    description="Utility to manipulate REVD partitions and map them into the kernel",
    epilog="Throughout the CLI, 'sector' is always 512 bytes.",
    **parser_kwargs,
    allow_abbrev=False)

parser.add_argument('--force-open', action='store_true',
    help="(DANGER!) Operate on devices even if they're known to be in use by something else, "
         "and skip acquiring locks in those cases. "
         "When passed, revdsetup always pretends the volume isn't open (thus treating the "
         "operation as an offline one, which could leave the installed mappings out of sync "
         "with the state of the volume!).\n")

parser.add_argument('-N', "--no-part-table", action='store_true',
    help="When this option is used, revdsetup will never manipulate or even look at "
         "the partition table of the drive that the REVD volume belongs to. Instead:\n"
         " - if a command requires the partition to be grown as a prerequisite, the "
            "action needed is indicated and the command fails without performing any changes.\n"
         " - if a command would perform shrink the partition after doing its main work, the "
            "action needed is indicated and the command still exits successfully.\n"
         "Both of these may apply for a given command. You can also consult the command-specific "
         "documentation for what these updates are.\n"
         "\n"
         "This option is needed in special setups where a REVD volume isn't directly on "
         "a drive partition (though this should be avoided whenever possible) or "
         "when the partition table type is unsupported by revdsetup (currently only GPT is supported).")

parser.add_argument("--yes-lose-data", action='store_true',
    help="Skip confirmation prompts warning that (some of) the data on the specified device is about "
         "to be lost. Currently these are (1) the format command, when --migrate isn't passed, and "
         "(2) the resize command, when shrinking.")

parser.add_argument('--no-lsof', action='store_true',
    help="By default revdsetup tries to check if another process has the device open and emit a warning "
         "if that's the case; this option skips those checks "
         "(which can take quite a while in a machine with lots of processes.")

parser.add_argument('--block-size', metavar='N', type=int,
    help="Ignore the physical block size reported by the device and use this one instead. "
         "Pass this only if you know what you're doing. Units of 512-byte sectors.")

parser.add_argument("--version", action='version', version='%(prog)s ' + VERSION)

subparsers = parser.add_subparsers(required=True, dest='command', metavar='subcommand')

# subparsers = parser.add_subparsers(title="Manipulation commands")

# FORMAT

format_cmd = subparsers.add_parser('format', **parser_kwargs,
    help="Format a new REVD volume, optionally preserving existing data",
    description=
        "Format a device into a new REVD volume by appending a header.\n\n"
        "The existing data is 'lost' (mostly left untouched but will appear scrambled when the REVD "
        "volume is later opened). To preserve it, ensuring it correctly becomes the "
        "contents of the created REVD volume, pass --migrate. By default this preserves all "
        "of the existing data, so the partition will be enlarged towards the right (to make space "
        "for the header and any residual space to complete the last chunk) and unless --no-sentinel "
        "is passed, also by at least one sector towards the left. There must be enough free space "
        "around the partition for this to succeed. If you wish to do this enlargement yourself, "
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

format_cmd.add_argument('--migrate', action='store_true',
    help="Existing device data will be preserved and will become the contents of "
         "the formatted volume. No up-front work is required: a note is made in the "
         "header that the existing range holds non-reversed data. Only if the REVD volume "
         "is shrunk past the size at format time, will some of the data have to be reversed.")

format_cmd.add_argument('--allow-nesting', action='store_true',
    help="By default, if --migrate is passed, revdsetup will check that the passed device doesn't "
         "already hold a REVD volume. This option bypasses this check.")

format_meta_opts = format_cmd.add_argument_group('Metadata options')

format_meta_opts.add_argument('-U', '--uuid', type=UUID,
    help="Use this as UUID of the REVD partition rather than creating a random one. "
         "Generally you should not need/use this.")

format_meta_opts.add_argument('--content-type', type=UUID, metavar='GUID',
    help="GPT partition type describing the contents of this REVD volume (default: taken "
         "from the existing partition table entry if --migrate, empty otherwise).")

format_meta_opts.add_argument('--label',
    help="REVD volume label.")

format_meta_opts.add_argument('--no-set-type', action='store_true',
    help="By default, the partition table entry for the passed device is changed to have a GPT type "
         "of "+str(gpt_type)+" to indicate it is a REVD volume. "
         "Pass this or --no-part-table to disable.") # FIXME: regenerate part UUID too (unless --migrate not passed ig?)

format_layout_opts = format_cmd.add_argument_group('Layout options (advanced)',
    description=
        "A REVD volume consists of storage for its contents, plus some non-content sectors before "
        "and after it. These options control where each section starts and ends, as well as how the "
        "non-content sectors are used. If you set any of them, remember that the content storage "
        "must be an integer number of chunks long. In other words, subtracting --padding-start and "
        "--padding-end from the current size of the passed device must give a multiple of --chunk-size.\n"
        "As a final step, if either of the two non-content sections have more than --chunk-size unused "
        "sectors, the content storage is expanded to fill them as much as possible. If --migrate is "
        "in effect, this expansion manifests as extra space at the *end* of the previous contents.")

format_layout_opts.add_argument('--no-sentinel', action='store_true',
    help="(Not recommended!) Do not prepend a sentinel block.\n"
         "By default, in addition to appending a header block, a 'sentinel' block is also prepended "
         "to prevent the REVD volume from being misdetected as its (previous) contents. "
         "The block also serves as a backup of the header, and to recover from some mistakes "
         "such as accidentally growing the partition towards the right.")

format_layout_opts.add_argument('--padding-start', metavar='N', type=int,
    help="Do not use the first N sectors of the device as content storage (any data in these sectors "
         "is lost). In other words, the contents will begin at the Nth sector. If less than 1 (or if "
         "--no-sentinel is passed, 0) the partition is enlarged towards the left to make space.\n\n"
         "This option is useful if you're enlarging the partition yourself, to ensure the content "
         "chunks are aligned in the drive, and/or to decide when the migrated content starts if "
         "--migrate is used. Given as an amount of 512-byte sectors. Defaults to 0 if --migrate, " \
         "otherwise it gets set to the smallest value that accommodates the sentinel "
         "(if requested) and an integer number of chunks.")

format_layout_opts.add_argument('--padding-end', metavar='N', type=int,
    help="Do not use the last N sectors of the device as content storage (any data in these sectors "
         "is lost). In other words, the contents will end at the Nth sector from the right. "
         "If less than 1, the partition is enlarged towards the right to make space for the header.\n\n"
         "This option is useful if you're enlarging the partition yourself. Given as an amount of 512-byte "
         "sectors. If --migrate is passed this defaults to (-chunk_size, 0], i.e. the partition is "
         "enlarged as needed to make space for both the header and remaining part of the last chunk. "
         "If not, it defaults to 1.")

format_layout_opts.add_argument('--expected-size', metavar='N', type=int,
    help="This option doesn't really do anything other than fail if the passed device's size (in sectors) "
         "does not match the argument. It's there to prevent user error when --no-part-table is used and "
         "the user takes resizing the partition into their own hands (for example, if they forget to "
         "reload the partition table).")

# RESIZE

resize_cmd = subparsers.add_parser('resize', **parser_kwargs,
    help="Resize a REVD volume, updating any active kernel mappings",
    description=
        "Resize a REVD volume, updating its enclosing partition bounds to match.\n\n"
        "This command sets the size of the REVD volume's contents (i.e. of the virtual device created by "
        "the `open` command) to the passed argument. If the size is lower than current (shrink) some data "
        "at the end is lost; if the size is greater than current (grow) unknown data appears at the end. "
        "The size can only change in steps of the REVD volume's chunk size (see the --chunk-size option to "
        "`format`) and will by default be rounded up to prevent unintended data loss.\n\n"
        "Setting contents size is always instant, and usually causes the REVD volume's size to change by "
        "the same amount (keeping it in sync with the contents size + a small amount for padding and metadata). "
        "However, when --migrate was used at format time, it is possible that some data needs to be moved "
        "before the REVD volume's size can be brought down accordingly. It is safe to interrupt the resize "
        "operation; this will simply cause a warning next time the REVD volume is used, stating that "
        "volume size is out of sync with contents size and directing you to resume the resize operation. "
        "It is nevertheless safe to open the volume in the meantime.\n\n"
        "By default, revdsetup will update the partition's start point to match the (new) start of the REVD "
        "volume. However, if --no-part-table is used: (1) a grow operation will fail if the partition doesn't "
        "have enough space to host the resized volume, and (2) after resizing, a message will be "
        "printed indicating that the partition should now be shrunk to a certain size. Under (2), another such "
        "message is printed once any required data move has completed and the REVD volume has shrunk further.")

resize_cmd.add_argument('device', help="device path")

target_size_arg = resize_cmd \
    .add_argument_group(title='New size specification') \
    .add_mutually_exclusive_group(required=True)

target_size_arg.add_argument('--size', metavar='N',
    help="New size of the REVD volume's contents (or under --volume-size, of the whole volume). "
         "Specified as a number of 512-byte sectors, or with a 'K', 'M' or 'G' suffix for KiB, MiB "
         "and GiB respectively.")

target_size_arg.add_argument('--target', action='store_true',
    help="Alias for specifying the current size. This might seem pointless but it completes or undoes any "
         "previously interrupted resize operation, synchronizing the volume and content sizes (and unless "
         "--no-part-data is passed, shrinking the partition to the size of the REVD volume). "
         "It is otherwise a no-op.\n"
         " - Without --volume-size: The contents size does not change. Any previously interrupted shrink "
            "is resumed (moving data if required, shrinking partition bounds) ensuring "
            "the REVD volume size is brought down to contents size (plus padding/metadata).\n"
         " - With --volume-size: The contents are grown to fill the current size of the REVD volume. If "
            "there was an interrupted shrink that required data to be moved before it could complete, "
            "this cancels any remaining work. *The data is not (necessarily) recovered*; as with any grow, "
            "no promises are made for what new data appears at the end. If the partition is larger than "
            "it needs to be, it is shrunk.")

target_size_arg.add_argument('--grow', action='store_true',
    help="Alias for specifying the size of the passed device. Grows the REVD volume to use the entire "
         "partition. Useful when manually resizing the partition or to complete an interrupted grow. "
         "Implies --volume-size.")

target_size_arg.add_argument('--grow-part', action='store_true',
    help="Alias for specifying the size of the passed partition, plus any unpartitioned space "
         "preceding it. Incompatible with --no-part-table. Implies --volume-size.")

resize_cmd.add_argument('--no-round', action='store_true',
    help="Fail rather than round up if the new contents size isn't a multiple of the chunk size. "
         "Incompatible with --volume-size.")

resize_cmd.add_argument('--volume-size', action='store_true',
    help="The passed size specifies target size for the whole REVD volume rather than its contents.\n"
		 "Warning: In this case the size is rounded *down* rather than up, making the volume use as much "
         "space as possible while fitting in the passed size.")

resize_cmd.add_argument('--no-move', action='store_true',
    help="Skip any moving of data that would be required to fully bring the size of the REVD volume "
         "down to that of its contents (plus metadata / padding). This has an equivalent effect to "
         "interrupting the resize as soon as it starts moving data.")

resize_cmd.add_argument('--dry-run', action='store_true',
    help="Print the actions that would be performed on the REVD volume and/or partition without "
         "actually carrying them out.")

move_opts = resize_cmd.add_argument_group(
	title='Move options',
    description=
        "These options customize the data moving process, "
        "so they have no effect with --no-move or --dry-run.")

move_opts.add_argument('--move-chunk-size', metavar='N', default='128M',
    help="Data will be moved in chunks of this size. "
         "Does not need to be a multiple of the volume's chunk size. "
         "cryptsetup will use two buffers of this size. "
         "Specified as a number of 512-byte sectors, or with a 'K', 'M' or 'G' suffix for KiB, MiB "
         "and GiB respectively. (default: 128M)")

move_opts.add_argument('--progress', action=argparse.BooleanOptionalAction,
    help="Whether to print a move progress information bar to stdout. "
         "(default: only if stdout is TTY)")

# subparsers = parser.add_subparsers(title="Read-only and kernel-only commands")

# OPEN

open_cmd = subparsers.add_parser('open', **parser_kwargs,
    help="Install kernel mappings for a REVD volume, exposing its contents as a DM device",
    description=
        "Install kernel mappings for a REVD volume, exposing its contents as a new "
        "device-mapper device.\n"
        "The REVD volume isn't actually touched by revdsetup.")

open_cmd.add_argument('device', help="REVD device path")
open_cmd.add_argument('name', help="Name of the created DM device")

open_cmd_dm_opts = open_cmd.add_argument_group('DM device options')
open_cmd_dm_opts.add_argument('-r', '--readonly', action='store_true', help="Create a read-only DM device")

# DUMP

dump_cmd = subparsers.add_parser('info', **parser_kwargs,
    help="Dump header info and consistency check status of a REVD volume")

dump_cmd.add_argument('device', help="REVD device path")
