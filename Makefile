# Common tasks. Production: make up / make down. Tests run in a pinned container.
DC      := docker compose
DEV     := docker compose --env-file deploy/dev/dev.env -f compose.yaml -f deploy/dev/compose.dev.yaml
TESTIMG := voicerec-test

.PHONY: help test-image test unit integration build up down logs status stop devices passwd \
        dev-up dev-down dev-stack-test

help:
	@grep -E '^[a-z-]+:.*?## ' $(MAKEFILE_LIST) | sed 's/:.*## /\t/'

test-image: ## build the test container (FFmpeg + PulseAudio + pytest)
	docker build -q -f deploy/test/Dockerfile -t $(TESTIMG) .

test: test-image ## all tests (unit + integration with a real PulseAudio server)
	docker run --rm -v "$(CURDIR)":/src:ro $(TESTIMG) python -m pytest -q -p no:cacheprovider tests

unit: test-image ## unit tests only
	docker run --rm -v "$(CURDIR)":/src:ro $(TESTIMG) python -m pytest -q -p no:cacheprovider tests/unit

integration: test-image ## PulseAudio + FFmpeg session tests
	docker run --rm -v "$(CURDIR)":/src:ro $(TESTIMG) python -m pytest -q -p no:cacheprovider tests/integration

build: ## build production images
	$(DC) build

up: ## start (production; needs .env, secrets/, deploy/host/setup.sh)
	$(DC) up -d --build

down: ## stop: an active session is stopped and finalised first (up to 5 min)
	$(DC) down

logs:
	$(DC) logs -f --tail=200

status: ## supervisor state as JSON
	$(DC) exec -T browser voicerec-notify status

stop: ## emergency stop of the active session (keeps and finalises the audio)
	$(DC) exec -T browser voicerec-notify stop

devices: ## current audio routing report
	$(DC) exec -T browser voicerec-notify devices

passwd: ## create secrets/owner_password_hash (prompts twice)
	@mkdir -p secrets
	docker build -q -f deploy/gateway/Dockerfile -t voicerec-gateway:passwd . >/dev/null
	@docker run --rm -it voicerec-gateway:passwd python -m app.archive.passwd | tail -1 > secrets/owner_password_hash.tmp
	@grep -q '^scrypt\$$' secrets/owner_password_hash.tmp && mv secrets/owner_password_hash.tmp secrets/owner_password_hash \
	  && chmod 0600 secrets/owner_password_hash && echo "wrote secrets/owner_password_hash" \
	  || { rm -f secrets/owner_password_hash.tmp; echo "no hash written"; exit 1; }

dev-up: ## local stack on http://localhost:8765 (see deploy/dev/README.md)
	$(DEV) up -d --build

dev-down:
	$(DEV) down

dev-stack-test: ## full session inside the running dev browser container
	$(DEV) exec -T browser s6-setuidgid abc sh -c 'cd /opt/voicerec && python3 tests/stack/stack_session.py'
