{ config, lib, pkgs, utils, ... }:
let
  cfg = config.boot.initrd.revd;

  revdsetupService = { name, device, auto, required, readonly }: let
    escapedName = utils.escapeSystemdPath name; # FIXME: not the exact function we need... path normalization should be skipped
    upstreamDevice = "${utils.escapeSystemdPath device}.device";
    escapedMapperPath = utils.escapeSystemdPath "/dev/mapper/${name}";
    mappedDevice = "${escapedMapperPath}.device";
    mappedTarget = "blockdev@${escapedMapperPath}.target";

    serviceConfig = {
      description = "REVD setup for %I";

      unitConfig.DefaultDependencies = false;
      after = [ upstreamDevice cfg.preTarget "systemd-udevd-kernel.socket" "systemd-udevd.service" ];
      bindsTo = [ upstreamDevice ];
      before = [ mappedTarget ] ++ lib.optional required cfg.target;
      wants = [ mappedTarget ];
      requiredBy = [ mappedDevice ];
      unitConfig.IgnoreOnIsolate = true;

      serviceConfig.Type = "oneshot";
      serviceConfig.RemainAfterExit = true;
      serviceConfig.TimeoutSec = "infinity";
      enableDefaultPath = false;
      serviceConfig.ExecStart = utils.escapeSystemdExecArgs
        ([ (lib.getExe cfg.package) "open" device name ] ++ lib.optional readonly "--readonly");
      serviceConfig.ExecStop = utils.escapeSystemdExecArgs
        [ "${pkgs.lvm2}/bin/dmsetup" "remove" name ];
    };
    requirement = lib.optional auto {
      ${if required then "wantedBy" else "requiredBy"} = [ cfg.target ];
    };
  in lib.nameValuePair "revdsetup@${escapedName}"
    (lib.mergeAttrsList ([ serviceConfig ] ++ requirement));
in

{
  options.boot.initrd.revd = {
    enable = lib.mkOption {
      type = lib.types.bool;
      description = "Whether to enable revdsetup in initramfs";
      default = cfg.devices != { };
      defaultText = lib.literalExpression "cfg.devices != { }";
      example = true;
    };
    package = lib.mkOption {
      type = lib.types.package;
      description = "Which package to use to supply revdsetup";
      default = pkgs.callPackage ./package.nix {};
    };
    devices = lib.mkOption {
      description = "REVD volumes to open at boot time";
      default = { };
      example = {
        my-revd-volume.device = "/dev/disk/by-partlabel/my-revd";
      };
      type = lib.types.attrsOf (lib.types.submodule ({name, ...}: {
        options = {
          name = lib.mkOption {
            visible = false;
            default = name;
            example = "my-revd-volume";
            type = lib.types.str;
            description = "Name of the virtual device in {file}`/dev/mapper` exposing the REVD volume contents.";
          };
          device = lib.mkOption {
            type = lib.types.str;
            description = "Path of the underlying device storing the REVD volume";
            example = "/dev/disk/by-partuuid/c0e8b0b1-d818-4b52-8bbb-782557b1eec9";
          };
          auto = lib.mkOption {
            type = lib.types.bool;
            default = true;
            description = "Whether to open this volume automatically as part of `cfg.target`";
          };
          required = lib.mkOption {
            type = lib.types.bool;
            default = true;
            description = "Whether successful open of this volume is required for boot";
          };
          readonly = lib.mkOption {
            type = lib.types.bool;
            default = false;
            description = "Whether the volume is opened in read-only mode";
          };
        };
      }));
    };
    target = lib.mkOption {
      description = "systemd target as part of which REVD volumes are opened";
      type = lib.types.str;
      default = "cryptsetup.target"; # FIXME
    };
    preTarget = lib.mkOption {
      description = "systemd target that REVD volume opening depends on";
      type = lib.types.str;
      default = "cryptsetup-pre.target"; # FIXME
    };
  };

  config = lib.mkIf cfg.enable {
    # FIXME: assertions for kernel version

    boot.initrd.availableKernelModules = [ "dm-reversed" ];
    # the initramfs packer expects compact binaries, it is too aggressive for interpreted languages...
    # force the cpython modules and revdsetup source code to be included
    boot.initrd.systemd.storePaths = [ pkgs.python3 cfg.package ];

    # add command to emergency shells for convenience
    boot.initrd.systemd.initrdBin = [ cfg.package ];
    environment.systemPackages = [ cfg.package ];

    boot.initrd.systemd.services = lib.listToAttrs
      (lib.mapAttrsToList (_: revdsetupService) cfg.devices);
  };
}
