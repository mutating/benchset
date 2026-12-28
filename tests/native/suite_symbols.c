#include "benchset.h"
#include <assert.h>
#include <dlfcn.h>
#include <stdio.h>

/* A host with exported benchset symbols must not intercept calls within the library. */
static unsigned host_calls;

/* Catch auto configuration calling through the public fixed-mode symbol.
 * ELF can resolve that call to the host even for a handle opened with RTLD_LOCAL. */
int32_t benchset_default_config(BenchsetConfig *config) {
    (void)config;
    ++host_calls;
    return 0;
}

uint32_t benchset_run_all_observed(BenchsetSuiteHandle *handle, const BenchsetConfig *config,
                                  BenchsetSuiteProgressCallback progress, BenchsetResultCallback result, void *user) {
    (void)handle;
    (void)config;
    (void)progress;
    (void)result;
    (void)user;
    ++host_calls;
    return BENCHSET_FAILED;
}

uint32_t benchset_run_all_configured(BenchsetSuiteHandle *handle, const BenchsetConfig *config,
                                    BenchsetSuiteProgressCallback progress, BenchsetResultCallback result,
                                    BenchsetConfigCallback configure, void *user) {
    (void)configure;
    return benchset_run_all_observed(handle, config, progress, result, user);
}

const BenchsetBenchmarkDocs *benchset_benchmark_docs(uint32_t benchmark) {
    (void)benchmark;
    ++host_calls;
    return NULL;
}

static uint32_t observe(uint32_t benchmark, const BenchsetHandle *child, void *user) {
    assert(benchmark == BENCHSET_SINGLE_CORE && child);
    ++*(unsigned *)user;
    return 0;
}

static uint32_t configure(uint32_t benchmark, BenchsetConfig *config, void *user) {
    (void)user;
    assert(benchmark == BENCHSET_SINGLE_CORE);
    assert(config->measurement_seconds == 0);
    return 1;
}

#define LOAD(name) __typeof__(&name) native_##name = (__typeof__(&name))dlsym(image, #name); \
                   assert(native_##name)

int main(void) {
    void *image = dlopen("libbenchset.so", RTLD_NOW | RTLD_LOCAL);
    assert(image);
    LOAD(benchset_default_config);
    LOAD(benchset_default_auto_config);
    LOAD(benchset_suite_create);
    LOAD(benchset_run_all);
    LOAD(benchset_run_all_observed);
    LOAD(benchset_run_all_configured);
    LOAD(benchset_suite_result);
    LOAD(benchset_suite_result_v2);
    LOAD(benchset_benchmark_docs);
    LOAD(benchset_suite_free);

    BenchsetConfig config;
    assert(native_benchset_default_auto_config(&config));
    assert(config.warmup_seconds == 0 && config.measurement_seconds == 120);
    assert(native_benchset_default_config(&config));
    assert(config.warmup_seconds == 120 && config.measurement_seconds == 60);
    config.warmup_seconds = 0;
    config.measurement_seconds = 0;
    for (unsigned mode = 0; mode < 3; ++mode) {
        BenchsetSuiteHandle *handle = native_benchset_suite_create();
        assert(handle);
        unsigned observed = 0;
        uint32_t status;
        if (mode == 0) {
            status = native_benchset_run_all(handle, &config, NULL, NULL);
        } else if (mode == 1) {
            status = native_benchset_run_all_observed(handle, &config, NULL, observe, &observed);
        } else {
            status = native_benchset_run_all_configured(handle, &config, NULL, observe, configure, &observed);
        }
        assert(status == BENCHSET_FAILED && observed == (mode != 0));

        BenchsetSuiteResult legacy;
        assert(native_benchset_suite_result(handle, &legacy, sizeof legacy));
        assert(legacy.result_count == 1 && legacy.results[0].base.base.benchmark == BENCHSET_SINGLE_CORE);
        BenchsetSuiteResultV2 documented;
        assert(native_benchset_suite_result_v2(handle, &documented, sizeof documented));
        assert(documented.result_count == 1);
        const BenchsetBenchmarkDocs *docs = native_benchset_benchmark_docs(BENCHSET_SINGLE_CORE);
        assert(docs && documented.results[0].docs == docs);
        native_benchset_suite_free(handle);
    }
    assert(host_calls == 0);
    assert(dlclose(image) == 0);
    puts("C suite uses its own library image");
    return 0;
}
