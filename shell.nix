{ pkgs ? import <nixpkgs> {} }:
pkgs.mkShell {
  buildInputs = with pkgs;
    [
      git

      # PCB
      kicad
      python3
      python3Packages.kicad
      zip

      # alternative viewer
      gerbv

      # Firmware
      pkgsCross.avr.buildPackages.gcc13
      avrdude
    ];
}
