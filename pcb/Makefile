# -*- Makefile -*-

FABZIP=display-uc-fab.zip

all : $(FABZIP)

%.zip : %.kicad_pcb
	python ./kicad-scripts/kicad-fab.py $*
	zip -r $@ $*

ROUNDED=$(FABZIP:-fab.zip=-rounded.kicad_pcb)
.SECONDARY: $(ROUNDED)

%-rounded.kicad_pcb: %.kicad_pcb %.kicad_pro
	python ./kicad-scripts/kicad-round-tracks.py $< $@

$(ROUNDED): $(wildcard $(FABZIP:-fab.zip=.round-tracks-config))

%-fab.kicad_pcb : %-rounded.kicad_pcb
	sed "s/%%gitversion%%/`git log --date=short --pretty=format:'%h@%cd' -n 1 $*.kicad_pcb`/" < $^ > $@

clean:
	rm -rf $(FABZIP) $(FABZIP:.zip=) *-rounded.kicad_* *-rounded-backups
