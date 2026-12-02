{ pkgs ? import <nixpkgs> {} }:
let
  kicad-round-tracks = pkgs.fetchFromGitHub {
    owner = "mitxela";
    repo = "kicad-round-tracks";
    rev = "50374f8f418e57b53683dd18171bb9cf1f9392f8";
    hash = "sha256-1aDHoBsvCfkJDaZjtg4Hk+8oyqI32mjl+3q1Mxgs/kc=";
  };
in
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

  shellHook = ''
    export KICAD_ROUND_TRACKS_PLUGIN="${kicad-round-tracks}"
  '';
}
