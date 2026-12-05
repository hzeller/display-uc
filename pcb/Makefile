# -*- Makefile -*-

PROJECT_NAME=modocle

FABZIP=$(PROJECT_NAME)-fab.zip

SCHEM_OUT_DIR=schematic-print
PRINT_BASENAME=$(SCHEM_OUT_DIR)/$(PROJECT_NAME)

all : $(FABZIP) $(PRINT_BASENAME).svg $(PRINT_BASENAME).pdf

%.zip : %.kicad_pcb
	./kicad-scripts/kicad-fab.sh $*
	rm -f $@
	zip -r $@ $*

.SECONDARY: $(PROJECT_NAME)-rounded.kicad_pcb

%-rounded.kicad_pcb: %.kicad_pcb %.kicad_pro %.round-tracks-config
	python ./kicad-scripts/kicad-round-tracks.py $< $@

%-fab.kicad_pcb : %-rounded.kicad_pcb
	sed "s/%%gitversion%%/`git log --date=short --pretty=format:'%h@%cd' -n 1 $*.kicad_pcb`/" < $^ > $@

$(SCHEM_OUT_DIR)/%.svg : %.kicad_sch
	kicad-cli sch export svg --output $(SCHEM_OUT_DIR) $<

$(SCHEM_OUT_DIR)/%.pdf : %.kicad_sch
	kicad-cli sch export pdf -n --output $@ $<

clean:
	rm -rf $(FABZIP) $(FABZIP:.zip=)/ $(SCHEM_OUT_DIR)/ *-rounded.kicad_* *-rounded-backups *-fab.kicad_*
