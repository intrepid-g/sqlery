# Everything Blood runs in the `sqlery-blood-db` image; the Python tests run on this machine.
# PYTHON needs pytest, SQLAlchemy, Django, psycopg and libsql 0.1.11: sqlery's own dev environment has them.
IMAGE  ?= sqlery-blood-db
PYTHON ?= python3
BLOOD   = docker run --rm --user $$(id -u):$$(id -g) -e HOME=/home/ubuntu -v $(CURDIR):/w -v sqlery-blood-cache:/home/ubuntu/.cache $(IMAGE) blood

.PHONY: image check probe store-probe claimer test test-store queries engine engine-manylinux manylinux-image wheel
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
store-probe:
	$(BLOOD) build store_probe.main -o tests/store_probe.bin
claimer:
	$(BLOOD) build claimer.main -o claimer
test: probe
	PYTHONPATH=$(CURDIR)/../../src $(PYTHON) -m pytest -c tests/pytest.ini tests --ignore tests/store
# Against today's Python on twin databases. SQLERY_STORE_PG15 and SQLERY_STORE_PG18 are the URLs of two
# servers it may make databases on; without them only SQLite and libSQL are tested. Slow.
test-store: store-probe
	PYTHONPATH=$(CURDIR)/../../src $(PYTHON) -m pytest -c tests/pytest.ini tests/store
# The native worker. BLOOD_CPU=generic: it must run on any machine of its kind, not only on the one that built it.
# x86_64 or aarch64, always the machine that builds.
ARCH       := $(shell uname -m)
ENGINE_OUT ?= engine/sqlery-engine
GENERIC     = docker run --rm --user $$(id -u):$$(id -g) -e HOME=/home/ubuntu -e BLOOD_CPU=generic -v $(CURDIR):/w
engine:
	$(GENERIC) -v sqlery-blood-cache:/home/ubuntu/.cache $(IMAGE) blood build engine.main -o $(ENGINE_OUT)
manylinux-image:
	docker build -t $(IMAGE)-manylinux --build-arg ARCH=$(ARCH) -f db/Dockerfile.manylinux db
engine-manylinux:
	$(GENERIC) -v sqlery-blood-manylinux:/home/ubuntu/.cache $(IMAGE)-manylinux blood build engine.main -o $(ENGINE_OUT)-manylinux
# The wheel to publish: sqlery with the engine inside. Needs engine-manylinux and uv. WHEEL_OUT must be empty.
WHEEL_OUT ?= $(CURDIR)/dist
wheel:
	mkdir -p ../../src/sqlery/native/bin
	install -m 755 $(ENGINE_OUT)-manylinux ../../src/sqlery/native/bin/sqlery-engine
	uv build --wheel -o $(WHEEL_OUT) ../..
	uvx wheel tags --remove --python-tag py3 --abi-tag none --platform-tag manylinux_2_28_$(ARCH) $(WHEEL_OUT)/*.whl
	rm -r ../../src/sqlery/native/bin
