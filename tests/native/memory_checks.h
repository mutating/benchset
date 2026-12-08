#ifndef BENCHSET_TEST_MEMORY_CHECKS_H
#define BENCHSET_TEST_MEMORY_CHECKS_H

/* Exercise the same public C ABI from both the C and C++ consumers. */
#include "benchset.h"
#include <assert.h>
#include <string.h>

struct MemoryCase {
    uint32_t id;
    const char *name;
    const char *unit;
    const char *working_set_en;
    const char *working_set_ru;
};

struct MemoryProgress {
    BenchsetHandle *handle;
    uint32_t cancel_phase;
    int requested_cancel;
    BenchsetProgress last;
};

static int32_t match_memory_name(const uint8_t *name, uint64_t size, void *user) {
    const char *expected = *(const char **)user;
    size_t length = strlen(expected);
    return size == (uint64_t)length && memcmp(name, expected, length) == 0;
}

static void memory_progress(const BenchsetProgress *value, void *user) {
    struct MemoryProgress *events = (struct MemoryProgress *)user;
    assert(value->workers > 0);
    assert(value->fraction >= events->last.fraction && value->fraction <= 1.0);
    events->last = *value;
    if (value->phase == events->cancel_phase && value->iterations > 0) {
        events->requested_cancel = 1;
        benchset_cancel(events->handle);
    }
}

static void check_memory_samples(const BenchsetHandle *handle, const BenchsetResult *result) {
    uint64_t iterations = 0;
    double elapsed = 0.0;
    for (uint64_t index = 0; index < result->sample_count; ++index) {
        BenchsetSample sample;
        assert(benchset_sample(handle, index, &sample) == 1);
        assert(sample.duration_seconds > 0.0 && sample.elapsed_seconds > elapsed);
        assert(sample.iterations_per_second == (double)sample.iterations / sample.duration_seconds);
        iterations += sample.iterations;
        elapsed = sample.elapsed_seconds;
    }
    assert(iterations == result->iterations);
    assert(elapsed == result->elapsed_seconds);
}

static void check_memory_run(const struct MemoryCase *workload, const BenchsetReferenceRun *series,
                             double pi_score, uint32_t status, uint32_t cancel_phase) {
    BenchsetConfig config;
    assert(benchset_default_config(&config) == 1);
    config.benchmark = workload->id;
    config.warmup_seconds = cancel_phase == BENCHSET_WARMUP ? 10.0 : 0.0;
    config.measurement_seconds = status == BENCHSET_FAILED ? 0.0 : (cancel_phase ? 10.0 : 0.25);
    BenchsetHandle *handle = benchset_create();
    assert(handle != NULL);
    struct MemoryProgress events = {handle, cancel_phase, 0, {0, 0, 0, 0, 0, 0}};
    assert(benchset_run(handle, &config, memory_progress, &events) == status);

    BenchsetResultV3 result;
    assert(benchset_result_v3(handle, &result, sizeof(result)) == 1);
    const BenchsetResult *raw = &result.base.base;
    assert(raw->benchmark == workload->id && raw->status == status);
    BenchsetResult legacy;
    BenchsetResultV2 extended;
    assert(benchset_result(handle, &legacy) == 1);
    assert(benchset_result_v2(handle, &extended, sizeof(extended)) == 1);
    assert(legacy.benchmark == raw->benchmark && legacy.status == raw->status);
    assert(legacy.score == raw->score && legacy.iterations == raw->iterations);
    assert(extended.base.score == raw->score && extended.pi_equivalent == result.base.pi_equivalent);
    assert(extended.has_pi_equivalent == result.base.has_pi_equivalent);
    assert(result.reference_run != NULL && result.reference_machine != NULL);
    assert(result.reference_run->started_at_unix_seconds == series->started_at_unix_seconds);
    assert(strcmp(result.reference_machine->short_name, "pi") == 0);
    BenchsetResultV4 documented;
    assert(benchset_result_v4(handle, &documented, sizeof(documented)) == 1);
    assert(documented.base.base.base.benchmark == raw->benchmark);
    assert(documented.base.base.base.status == raw->status);
    assert(documented.base.base.base.score == raw->score);
    assert(documented.base.base.base.iterations == raw->iterations);
    assert(documented.base.base.pi_equivalent == result.base.pi_equivalent);
    assert(documented.base.base.has_pi_equivalent == result.base.has_pi_equivalent);
    assert(documented.base.reference_machine == result.reference_machine);
    assert(documented.base.reference_run == result.reference_run);
    const BenchsetBenchmarkDocs *docs = documented.docs;
    assert(docs != NULL && docs == benchset_benchmark_docs(workload->id));
    assert(strstr(docs->en, workload->unit) != NULL);
    assert(strstr(docs->en, workload->working_set_en) != NULL);
    check_memory_samples(handle, raw);
    if (status == BENCHSET_COMPLETED) {
        const double rate = (double)raw->iterations / raw->elapsed_seconds;
        assert(raw->iterations > 0 && raw->elapsed_seconds >= config.measurement_seconds);
        assert(events.last.phase == BENCHSET_PHASE_COMPLETED);
        assert(events.last.iterations == raw->iterations);
        assert(events.last.phase_elapsed_seconds == raw->elapsed_seconds);
        assert(result.base.has_pi_equivalent == 1);
        if (workload->id == BENCHSET_MEMORY_BANDWIDTH) {
            assert(raw->workers >= 1 && raw->workers <= 512);
            assert(raw->score == rate * 393216.0 / 1e9);
            assert(result.base.pi_equivalent == raw->score / pi_score);
        } else {
            assert(raw->workers == 1);
            assert(raw->score == 1e9 / (rate * 1024.0));
            assert(result.base.pi_equivalent == pi_score / raw->score);
        }
    } else {
        assert(result.base.has_pi_equivalent == 0);
        if (status == BENCHSET_CANCELLED) {
            assert(events.requested_cancel && events.last.phase == BENCHSET_PHASE_CANCELLED);
            assert(events.last.iterations == raw->iterations);
            assert(events.last.phase_elapsed_seconds == raw->elapsed_seconds);
            assert(strcmp(benchset_reason(handle), "cancelled") == 0);
        }
        if (cancel_phase == BENCHSET_MEASUREMENT) {
            assert(raw->iterations > 0 && raw->elapsed_seconds > 0.0);
        } else {
            assert(raw->iterations == 0 && raw->elapsed_seconds == 0.0);
        }
    }
    benchset_free(handle);
    assert(strstr(docs->ru, workload->working_set_ru) != NULL);
    assert(result.reference_run->result_count == series->result_count);
    assert(strcmp(result.reference_machine->short_name, "pi") == 0);
}

static void check_memory_benchmarks(void) {
    const struct MemoryCase workloads[] = {
        /* The three escaped UTF-8 letters are the Russian abbreviation for MiB. */
        {BENCHSET_MEMORY_BANDWIDTH, "memory_bandwidth", "GB/s", "192 MiB", "192 \xD0\x9C\xD0\xB8\xD0\x91"},
        {BENCHSET_MEMORY_LATENCY, "memory_latency", "ns/access", "128 MiB", "128 \xD0\x9C\xD0\xB8\xD0\x91"},
    };
    assert(BENCHSET_MEMORY_BANDWIDTH == 3 && BENCHSET_MEMORY_LATENCY == 4);
    BenchsetReferenceRun cpu;
    assert(benchset_reference_run(&cpu, sizeof(cpu)) == 1);
    for (uint64_t index = 0; index < sizeof(workloads) / sizeof(workloads[0]); ++index) {
        const struct MemoryCase *workload = &workloads[index];
        const char *name = workload->name;
        assert(benchset_benchmark_id((const uint8_t *)name, (uint64_t)strlen(name)) == workload->id);
        assert(benchset_benchmark_match_catalog(match_memory_name, &name) == workload->id);
        assert(strcmp(benchset_benchmark_unit(workload->id), workload->unit) == 0);
        BenchsetReferenceRun series;
        BenchsetReferenceBenchmarkResult entry;
        assert(benchset_reference_run_for(workload->id, &series, sizeof(series)) == 1);
        assert(series.result_count == 2 && series.started_at_unix_seconds != cpu.started_at_unix_seconds);
        assert(benchset_reference_result_for(workload->id, index, &entry, sizeof(entry)) == 1);
        assert(strcmp(entry.benchmark, name) == 0 && entry.score > 0.0);
        check_memory_run(workload, &series, entry.score, BENCHSET_COMPLETED, 0);
        check_memory_run(workload, &series, entry.score, BENCHSET_CANCELLED, BENCHSET_WARMUP);
        check_memory_run(workload, &series, entry.score, BENCHSET_CANCELLED, BENCHSET_MEASUREMENT);
        check_memory_run(workload, &series, entry.score, BENCHSET_FAILED, 0);
    }
}

#endif
