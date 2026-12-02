#!/usr/bin/env bash
# Generate Gerber and Excellon drill files via kicad-cli, numbered so that
# alphabetical sorting (e.g. `gerbv *`) matches the physical board layering.

set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo "Usage: $0 <basename>" >&2
  exit 1
fi

basename="${1%.kicad_pcb}"
pcb="${basename}.kicad_pcb"
outdir="${basename}"
stem="$(basename "${basename}")"

if [[ ! -f "${pcb}" || ! -r "${pcb}" ]]; then
  echo "Error: '${pcb}' does not exist or is not readable" >&2
  exit 1
fi

rm -rf "${outdir}"
mkdir -p "${outdir}"

kicad-cli pcb export gerbers \
  --output "${outdir}/" \
  --layers Edge.Cuts,F.SilkS,F.Paste,F.Mask,F.Cu,B.Mask,B.Cu,B.Paste,B.SilkS \
  --use-drill-file-origin \
  "${pcb}"

kicad-cli pcb export drill \
  --output "${outdir}/" \
  --format excellon \
  --drill-origin plot \
  --excellon-units mm \
  "${pcb}"

# Create filenames so alphabetical order (e.g. `gerbv *`) shows layers in the
# order the board looks, with the drill file numbered 0 so it comes first.
mv "${outdir}/${stem}.drl"              "${outdir}/${stem}-0.drl"
mv "${outdir}/${stem}-Edge_Cuts.gm1"    "${outdir}/${stem}-1-Edge_Cuts.gm1"
mv "${outdir}/${stem}-F_Silkscreen.gto" "${outdir}/${stem}-2-SilkTop.gto"
mv "${outdir}/${stem}-F_Paste.gtp"      "${outdir}/${stem}-3-PasteTop.gtp"
mv "${outdir}/${stem}-F_Mask.gts"       "${outdir}/${stem}-4-MaskTop.gts"
mv "${outdir}/${stem}-F_Cu.gtl"         "${outdir}/${stem}-5-CuTop.gtl"
mv "${outdir}/${stem}-B_Mask.gbs"       "${outdir}/${stem}-6-MaskBottom.gbs"
mv "${outdir}/${stem}-B_Cu.gbl"         "${outdir}/${stem}-7-CuBottom.gbl"
mv "${outdir}/${stem}-B_Paste.gbp"      "${outdir}/${stem}-8-PasteBottom.gbp"
mv "${outdir}/${stem}-B_Silkscreen.gbo" "${outdir}/${stem}-9-SilkBottom.gbo"

rm -f "${outdir}/${stem}-job.gbrjob"
