#include "benchset.h"
#include <assert.h>
#include <stddef.h>
#include <stdio.h>

_Static_assert(sizeof(BenchsetAggregatedScores) == 16, "aggregate layout");
_Static_assert(sizeof(BenchsetAggregateInput) == 24, "aggregate input layout");
_Static_assert(offsetof(BenchsetAggregateInput, pi_equivalent) == 8, "ratio offset");
_Static_assert(offsetof(BenchsetAggregateInput, has_pi_equivalent) == 16, "ratio presence offset");
/** Keep aggregate counts 64-bit and preserve const input/writable output in the public declaration. */
_Static_assert(
    _Generic(&benchset_aggregate,
             int32_t (*)(const BenchsetAggregateInput *, uint64_t, BenchsetAggregatedScores *): 1,
             default: 0),
    "aggregate signature");
_Static_assert(sizeof(BenchsetSuiteResult) == 32, "suite layout");
_Static_assert(sizeof(BenchsetSuiteResultV2) == 32, "documented suite layout");
_Static_assert(offsetof(BenchsetSuiteProgress, progress) == 8, "progress layout");

/** Prevent public-header narrowing from silently truncating indices at the ABI boundary. */
_Static_assert(
    _Generic(&benchset_suite_sample,
             int32_t (*)(const BenchsetSuiteHandle *, uint64_t, uint64_t, BenchsetSample *): 1,
             default: 0),
    "suite sample indices are uint64_t");

typedef struct {
    BenchsetSuiteHandle *handle;
    const BenchsetBenchmarkDocs *docs;
    unsigned result_calls;
} LiveSuite;

static void cancel(const BenchsetSuiteProgress *progress, void *user) {
    assert(progress->benchmark == BENCHSET_SINGLE_CORE);
    uint32_t phase = progress->progress.phase;
    if (phase == BENCHSET_WARMUP || phase == BENCHSET_MEASUREMENT) {
        LiveSuite *live = (LiveSuite *)user;
        live->docs = benchset_benchmark_docs(progress->benchmark);
        assert(live->docs && live->docs->en[0] && live->docs->ru[0]);
        benchset_suite_cancel(live->handle);
    }
}

/* The child is borrowed only for this callback, including after cancellation. */
static uint32_t observe_cancelled(uint32_t benchmark, const BenchsetHandle *child, void *user) {
    LiveSuite *live = (LiveSuite *)user;
    assert(live && live->docs && child && benchmark == BENCHSET_SINGLE_CORE);
    BenchsetResultV2 result;
    assert(benchset_result_v2(child, &result, sizeof(result)));
    assert(result.base.benchmark == benchmark && result.base.status == BENCHSET_CANCELLED);
    assert(!result.has_pi_equivalent);
    ++live->result_calls;
    return 0;
}

/** Checks suite layout, getters and cancellation; benchmark override must leave const config unchanged. */
int main(void) {
    /* Independent C layout/call: nonzero presence flags and caller-built ratios must survive the ABI. */
    const BenchsetAggregateInput inputs[] = {
        {BENCHSET_SINGLE_CORE, BENCHSET_COMPLETED, 0.5, 7},
        {BENCHSET_MULTI_CORE, BENCHSET_COMPLETED, 2.0, UINT32_MAX}
    };
    BenchsetAggregatedScores aggregate;
    assert(benchset_aggregate(inputs, 2, &aggregate));
    assert(aggregate.has_pi_equivalent && aggregate.pi_equivalent == 1.0);
    BenchsetConfig config;
    assert(benchset_default_config(&config));
    config.benchmark = 999; /* Ignored by the suite entrypoint. */
    config.warmup_seconds = 0;
    config.measurement_seconds = 0.1;
    BenchsetSuiteHandle *handle = benchset_suite_create();
    assert(handle);
    uint32_t status = benchset_run_all(handle, &config, NULL, NULL);
    assert(config.benchmark == 999);
    BenchsetSuiteResult suite;
    assert(benchset_suite_result(handle, &suite, sizeof(suite)));
    BenchsetSuiteResultV2 documented;
    assert(benchset_suite_result_v2(handle, &documented, sizeof(documented)));
    assert(documented.result_count == suite.result_count);
    assert(documented.aggregated_scores.has_pi_equivalent == suite.aggregated_scores.has_pi_equivalent);
    assert(documented.aggregated_scores.pi_equivalent == suite.aggregated_scores.pi_equivalent);
    double product = 1;
    for (uint64_t i = 0; i < suite.result_count; ++i) {
        BenchsetResultV3 result;
        assert(benchset_suite_result_at(handle, i, &result, sizeof(result)));
        assert(suite.results[i].base.pi_equivalent == result.base.pi_equivalent);
        assert(result.base.base.benchmark == i + 1);
        assert(documented.results[i].base.base.base.benchmark == result.base.base.benchmark);
        assert(documented.results[i].base.base.base.status == result.base.base.status);
        assert(documented.results[i].docs == benchset_benchmark_docs(result.base.base.benchmark));
        assert(benchset_suite_reason(handle, i));
        assert(result.reference_machine && result.reference_run);
        if (result.base.base.status == BENCHSET_COMPLETED) {
            BenchsetSample sample;
            assert(benchset_suite_sample(handle, i, 0, &sample));
            assert(sample.iterations > 0);
            product *= result.base.pi_equivalent;
        }
    }
    if (status == BENCHSET_COMPLETED) {
        assert(suite.result_count == 2);
        assert(suite.aggregated_scores.has_pi_equivalent);
        double full = suite.aggregated_scores.pi_equivalent;
        double error = full * full / product - 1;
        assert(full > 0 && error > -1e-12 && error < 1e-12);
    } else {
        assert(!suite.aggregated_scores.has_pi_equivalent);
    }
    benchset_suite_free(handle);
    handle = benchset_suite_create();
    assert(handle);
    LiveSuite live = {handle, NULL, 0};
    /* Exercise a first live event in measurement, with no warmup. */
    config.measurement_seconds = 10;
    assert(benchset_run_all(handle, &config, cancel, &live) == BENCHSET_CANCELLED);
    assert(config.benchmark == 999);
    assert(benchset_suite_result(handle, &suite, sizeof(suite)));
    assert(suite.result_count == 1 && !suite.aggregated_scores.has_pi_equivalent);
    assert(benchset_suite_result_v2(handle, &documented, sizeof(documented)));
    assert(documented.result_count == 1 && !documented.aggregated_scores.has_pi_equivalent);
    assert(documented.results[0].base.base.base.status == BENCHSET_CANCELLED);
    const BenchsetBenchmarkDocs *retained = documented.results[0].docs;
    assert(retained != NULL && retained == benchset_benchmark_docs(BENCHSET_SINGLE_CORE));
    benchset_suite_free(handle);
    assert(retained == live.docs && retained->en[0] && retained->ru[0]);

    /* Exercise both callbacks through the packaged library's public C entry point. */
    LiveSuite observed = {benchset_suite_create(), NULL, 0};
    assert(observed.handle);
    status = benchset_run_all_observed(observed.handle, &config, cancel, observe_cancelled, &observed);
    assert(status == BENCHSET_CANCELLED && observed.result_calls == 1);
    assert(benchset_suite_result(observed.handle, &suite, sizeof(suite)));
    assert(suite.result_count == 1 && !suite.aggregated_scores.has_pi_equivalent);
    benchset_suite_free(observed.handle);
    puts("C full suite smoke passed");
    return 0;
}
