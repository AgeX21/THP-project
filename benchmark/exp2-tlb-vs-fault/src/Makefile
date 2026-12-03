CC = gcc
CFLAGS = -O2 -g -Wall -Wextra -fopenmp -fno-omit-frame-pointer
# -g and no strip: bpftrace attaches uprobes to measure_begin/measure_end

tlb_bench: tlb_bench.c
	$(CC) $(CFLAGS) -o $@ $<

.PHONY: clean
clean:
	rm -f tlb_bench
