CC ?= cc
CFLAGS ?= -O2 -Wall -Wextra -Werror -std=c11
PREFIX ?= $(HOME)/.local
BINDIR ?= $(PREFIX)/bin

.PHONY: all test install uninstall clean

all: pyclient

pyclient: pyclient.c
	$(CC) $(CFLAGS) -o $@ $<

test: pyclient
	python3 -W error -m unittest discover -s . -p 'test_*.py' -v

install: pyclient
	install -d "$(DESTDIR)$(BINDIR)"
	install -m 755 pyclient "$(DESTDIR)$(BINDIR)/pyclient"
	install -m 755 ztex_py_daemon.py "$(DESTDIR)$(BINDIR)/ztex-py-daemon"

uninstall:
	rm -f "$(DESTDIR)$(BINDIR)/pyclient" "$(DESTDIR)$(BINDIR)/ztex-py-daemon"

clean:
	rm -f pyclient
