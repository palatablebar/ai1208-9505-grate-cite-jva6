.PHONY: test demo bench cbench replay fuzz serve clean

PYTHONPATH := src

test:
	PYTHONPATH=$(PYTHONPATH) python3 -m unittest discover -s tests -p "test_*.py" -v

demo:
	PYTHONPATH=$(PYTHONPATH) python3 -m grate_boiler_cite.cli demo

bench:
	PYTHONPATH=$(PYTHONPATH) python3 -m grate_boiler_cite.cli bench --items 600

cbench:
	PYTHONPATH=$(PYTHONPATH) python3 -m grate_boiler_cite.cli cbench --units 8 --frames 120 --shard-bytes 16

replay:
	PYTHONPATH=$(PYTHONPATH) python3 -m grate_boiler_cite.cli replay --seed 2026

fuzz:
	PYTHONPATH=$(PYTHONPATH) python3 -m grate_boiler_cite.cli fuzz --seed 42 --iterations 40

serve:
	PYTHONPATH=$(PYTHONPATH) python3 -m grate_boiler_cite.cli serve --host 0.0.0.0 --port 8000

clean:
	find . -type d -name "__pycache__" -prune -exec rm -rf {} +
	find . -type f -name "*.pyc" -delete
