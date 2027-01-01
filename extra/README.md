This directory hosts patches and modules for third-party tools to integrate better with the REVD system.

## NixOS integration

`nixos/package.nix` is a nixpkgs package for the Python application.

`nixos/module.nix` is a NixOS module that populates systemd services in initramfs to open REVD volumes at boot. Its usage is similar to LUKS; for example, to open a device at `/dev/mapper/my-revd-volume`:

~~~nix
boot.initrd.revd.devices.my-revd-volume = {
    device = "/dev/disk/by-partuuid/c0e8b0b1-d818-4b52-8bbb-782557b1eec9";
};
~~~
