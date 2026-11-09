CC = gcc
CFLAGS = -O2 -Wall -Wextra -fopenmp
LDFLAGS = -fopenmp
TARGETS = swap_bench fragment_swap swap_bench_omp

.PHONY: all clean

all: $(TARGETS)

swap_bench_omp: swap_bench_omp.c
	$(CC) $(CFLAGS) -o swap_bench_omp swap_bench_omp.c $(LDFLAGS)

swap_bench: swap_bench.c
	$(CC) $(CFLAGS) -o swap_bench swap_bench.c

fragment_swap: fragment_swap.c
	$(CC) $(CFLAGS) -o fragment_swap fragment_swap.c

clean:
	rm -f $(TARGETS)