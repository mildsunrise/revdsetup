{
  lib,
  stdenv,
  makeBinaryWrapper,
  python3,
  lvm2,
  util-linux,
}:

stdenv.mkDerivation {
  name = "revdsetup";
  src = ./../..;

  nativeBuildInputs = [ makeBinaryWrapper ];

  installPhase = ''
    mkdir -p $out/share/revdsetup
    cp -r $src/revdsetup $out/share/revdsetup
    mkdir -p $out/bin
    makeWrapper ${python3}/bin/python3 $out/bin/revdsetup \
      --add-flags $out/share/revdsetup/revdsetup/main.py \
      --prefix PATH : ${lib.makeBinPath [ lvm2 util-linux ]}
  '';

  meta.mainProgram = "revdsetup";
}
