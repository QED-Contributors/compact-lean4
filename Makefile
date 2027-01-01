ROOT := $(CURDIR)
LEAN_ROOT ?= $(HOME)/.elan/toolchains/leanprover--lean4---v4.36.0
LEAN  := $(LEAN_ROOT)/bin/lean
LEANC := $(LEAN_ROOT)/bin/leanc
CC    ?= cc
CFLAGS ?= -O2 -Wall -Wextra -Werror

BUILD := $(ROOT)/.build
BIN_BUNDLER := $(BUILD)/compact-bundler
BIN_RUNNER  := $(BUILD)/compact-lean-bin

.PHONY: all proofs cbmc test-asan test-staleness clean

all: $(BIN_BUNDLER) $(BIN_RUNNER)

$(BUILD):
	mkdir -p $(BUILD)

$(BIN_BUNDLER): src/bundler.c | $(BUILD)
	$(CC) $(CFLAGS) -std=c11 -o $@ $<

$(BUILD)/runner_helper.o: src/runner_helper.c | $(BUILD)
	$(CC) $(CFLAGS) -std=c11 -I$(LEAN_ROOT)/include -c -o $@ $<

$(BUILD)/fork_server.o: src/fork_server.c | $(BUILD)
	$(CC) $(CFLAGS) -std=c11 -I$(LEAN_ROOT)/include -c -o $@ $<

# Patch generated CompactLean.c so premap() reserves fixed bundle/incr VAs
# before lean_setup_args and runs run_main() directly on the main thread
# (required for clean fork() behavior in experimental batch mode).
$(BUILD)/CompactLean.c: src/CompactLean.lean src/patch_main.py | $(BUILD)
	LEAN_SYSROOT=$(LEAN_ROOT) $(LEAN) -o $(BUILD)/CompactLean.olean -c $@ $<
	python3 src/patch_main.py $@

$(BIN_RUNNER): $(BUILD)/CompactLean.c $(BUILD)/runner_helper.o $(BUILD)/fork_server.o | $(BUILD)
	LEAN_SYSROOT=$(LEAN_ROOT) $(LEANC) -O2 -o $@ \
		$(BUILD)/CompactLean.c $(BUILD)/runner_helper.o $(BUILD)/fork_server.o \
		-L$(LEAN_ROOT)/lib/lean -lleanshared -lInit_shared \
		-Wl,-rpath,$(LEAN_ROOT)/lib/lean

test-asan: | $(BUILD)
	bash tests/test_bundler_asan.sh

test-staleness:
	python3 -B tests/test_staleness.py

cbmc:
	bash proofs/check_cbmc.sh

proofs:
	bash proofs/check_proofs.sh

clean:
	rm -rf $(BUILD)
