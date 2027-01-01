#!/bin/bash
set -eu
source ./env.sh
make all
cc -std=c11 -O2 -Wall -Wextra -Werror -I"$L/include" -c layout/trace.c -o .build/trace.o
leanc -O2 -o .build/trace-bin .build/CompactLean.c .build/trace.o .build/fork_server.o \
  -L"$L/lib/lean" -lleanshared -lInit_shared -Wl,-rpath,"$L/lib/lean"
cc -std=c11 -O3 -Wall -Wextra -Werror layout/repack.c -o .build/repack
