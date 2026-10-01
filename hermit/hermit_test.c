#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <unistd.h>

#define MB (1024UL * 1024UL)

int main(void)
{
    const size_t total_mb = 1024;
    const size_t chunk_mb = 4;

    size_t n = total_mb / chunk_mb;
    char **p = calloc(n, sizeof(char *));
    if (!p) {
        perror("calloc");
        return 1;
    }

    printf("Allocating %zu MB...\n", total_mb);
    fflush(stdout);

    for (size_t i = 0; i < n; i++) {
        p[i] = malloc(chunk_mb * MB);
        if (!p[i]) {
            perror("malloc");
            return 1;
        }

        /* Fault the pages in. */
        for (size_t j = 0; j < chunk_mb * MB; j += 4096)
            p[i][j] = (char)i;

        if ((i + 1) % 16 == 0) {
            printf("touched %zu MB\n", (i + 1) * chunk_mb);
            fflush(stdout);
        }
    }

    printf("Initial allocation complete.\n");
    printf("Sleeping 5 seconds...\n");
    sleep(5);

    printf("Touching everything again...\n");
    fflush(stdout);

    unsigned long long checksum = 0;

    for (size_t i = 0; i < n; i++) {
        for (size_t j = 0; j < chunk_mb * MB; j += 4096)
            checksum += (unsigned char)p[i][j];
    }

    printf("Second pass complete, checksum=%llu\n", checksum);
    printf("Sleeping 5 seconds...\n");
    sleep(5);

    for (size_t i = 0; i < n; i++)
        free(p[i]);
    free(p);

    return 0;
}
