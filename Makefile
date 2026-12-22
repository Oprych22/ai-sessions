.PHONY: run test test-js setup uninstall logs demo
run:
	python3 app.py
test:
	python3 -m unittest discover -s tests
# The JavaScript tests: finding the terminal's input line and the Markdown paths in it (Node 18 or newer).
test-js:
	node --test tests/input_line.cjs tests/term_links.cjs
setup:
	./setup.sh
uninstall:
	./setup.sh --uninstall
logs:
	journalctl --user -u claude-sessions -u claude-terminal -f
