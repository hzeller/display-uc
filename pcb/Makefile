# -*- Makefile -*-

PROJECT_NAME=modocle

FABZIP=$(PROJECT_NAME)-fab.zip

all : $(FABZIP) schematic-out/$(PROJECT_NAME).svg

%.zip : %.kicad_pcb
	./kicad-scripts/kicad-fab.sh $*
	rm -f $@
	zip -r $@ $*

.SECONDARY: $(PROJECT_NAME)-rounded.kicad_pcb

%-rounded.kicad_pcb: %.kicad_pcb %.kicad_pro %.round-tracks-config
	python ./kicad-scripts/kicad-round-tracks.py $< $@

%-fab.kicad_pcb : %-rounded.kicad_pcb
	sed "s/%%gitversion%%/`git log --date=short --pretty=format:'%h@%cd' -n 1 $*.kicad_pcb`/" < $^ > $@

schematic-out/%.svg : %.kicad_sch
	rm -rf schemati-out
	kicad-cli sch export svg --output schematic-out $<

clean:
	rm -rf $(FABZIP) $(FABZIP:.zip=)/ *-rounded.kicad_* *-rounded-backups *-fab.kicad_*
