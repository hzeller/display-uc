# -*- Makefile -*-

FABZIP=display-uc-fab.zip

all : $(FABZIP)

%.zip : %.kicad_pcb
	python ./kicad-scripts/kicad-fab.py $*
	zip -r $@ $*

%-rounded.kicad_pcb: %.kicad_pcb
	@echo -e "Manually: run \n\t(1) rounded tracks plugin\n\t(2) DRC\n\t(3) save\nTODO: run as script in make." && exit 1

%-fab.kicad_pcb : %-rounded.kicad_pcb
	sed "s/%%gitversion%%/`git log --date=short --pretty=format:'%h@%cd' -n 1 $*.kicad_pcb`/" < $^ > $@

clean:
	rm -rf $(FABZIP) $(FABZIP:.zip=) *-rounded.kicad_* *-rounded-backups
