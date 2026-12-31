# Everything Blood runs in the `sqlery-blood-db` image; the Python tests run on this machine.
# PYTHON needs pytest, SQLAlchemy, Django, psycopg and libsql 0.1.11: sqlery's own dev environment has them.
IMAGE  ?= sqlery-blood-db
PYTHON ?= python3
BLOOD   = docker run --rm --user $$(id -u):$$(id -g) -e HOME=/home/ubuntu -v $(CURDIR):/w -v sqlery-blood-cache:/home/ubuntu/.cache $(IMAGE) blood

.PHONY: image check probe claimer test queries
image:
	docker build -t $(IMAGE) db
queries:
	python3 store/generate.py
check:
	python3 store/generate.py --check
	$(BLOOD) pkg fetch
	$(BLOOD) check
	$(BLOOD) lint
	$(BLOOD) test
probe:
	$(BLOOD) build probe.main -o tests/probe.bin
claimer:
	$(BLOOD) build claimer.main -o claimer
test: probe
	PYTHONPATH=$(CURDIR)/../../src $(PYTHON) -m pytest -c tests/pytest.ini tests
