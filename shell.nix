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

      # Firmware
      pkgsCross.avr.buildPackages.gcc13
      avrdude
    ];
}
