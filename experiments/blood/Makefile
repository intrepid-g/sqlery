# Everything Blood runs in the `sqlery-blood-db` image; the Python tests run on this machine.
# PYTHON needs pytest, SQLAlchemy, Django, psycopg and libsql 0.1.11: sqlery's own dev environment has them.
IMAGE  ?= sqlery-blood-db
PYTHON ?= python3
BLOOD   = docker run --rm --user $$(id -u):$$(id -g) -e HOME=/home/ubuntu -v $(CURDIR):/w -v sqlery-blood-cache:/home/ubuntu/.cache $(IMAGE) blood

.PHONY: image check probe claimer test engine engine-manylinux manylinux-image
image:
	docker build -t $(IMAGE) db
check:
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
# The native worker. BLOOD_CPU=generic: it must run on any x86-64, not only on the one that built it.
ENGINE_OUT ?= engine/sqlery-engine
GENERIC     = docker run --rm --user $$(id -u):$$(id -g) -e HOME=/home/ubuntu -e BLOOD_CPU=generic -v $(CURDIR):/w -v sqlery-blood-cache:/home/ubuntu/.cache
engine:
	$(GENERIC) $(IMAGE) blood build engine.main -o $(ENGINE_OUT)
manylinux-image:
	docker build -t $(IMAGE)-manylinux -f db/Dockerfile.manylinux db
engine-manylinux:
	$(GENERIC) -v sqlery-blood-manylinux:/home/ubuntu/.cache $(IMAGE)-manylinux blood build engine.main -o $(ENGINE_OUT)-manylinux
