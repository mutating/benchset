#include "benchset.h"
#include <assert.h>
#include <fenv.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

/* Stop immediately if a broken limit check starts an open-ended benchmark. */
static void cancel(const BenchsetProgress *event, void *handle) {
    (void)event;
    benchset_cancel(handle);
}

/* Only actual zero disables the deadline. A subnormal duration rounds to
 * zero nanoseconds but must fail, even with hardware flushing enabled.
 * Pass a signaling NaN by bits to avoid quieting it in the test itself. */
static int check_limits(BenchsetConfig config) {
    const uint64_t values[] = {UINT64_C(1), UINT64_C(0x8000000000000001), UINT64_C(0x7ff0000000000001)};
    int failures = 0;
#if defined(__aarch64__)
    uint64_t control;
    __asm__ volatile("mrs %0, fpcr" : "=r"(control));
    __asm__ volatile("msr fpcr, %0" :: "r"(control | (UINT64_C(1) << 24)));
#endif
    for (unsigned i = 0; i < sizeof values / sizeof *values; ++i) {
        memcpy(&config.measurement_seconds, &values[i], sizeof values[i]);
        BenchsetHandle *h = benchset_create_auto(benchset_default_auto_target());
        assert(h && !feclearexcept(FE_ALL_EXCEPT));
        uint32_t status = benchset_run(h, &config, cancel, h);
        int flags = fetestexcept(FE_ALL_EXCEPT);
        if (status != BENCHSET_FAILED || flags) {
            fprintf(stderr, "invalid limit %u: status %u flags %d\n", i, status, flags);
            failures++;
        }
        benchset_free(h);
    }
    return failures;
}

/* A rejected target must not convert an internal deadline back to a float.
 * Test fractional seconds and the unlimited sentinel on both public paths,
 * with an exception flag already set by the caller. */
static int check_targets(BenchsetConfig config) {
    int failures = 0;
    for (unsigned i = 0; i < 2; ++i) {
        BenchsetAutoTarget target = benchset_default_auto_target();
        uint64_t nan = UINT64_C(0x7ff0000000000001);
        memcpy(&target.confidence_percent, &nan, sizeof nan);
        config.measurement_seconds = i ? 0.1 : 0.0;
        BenchsetHandle *h = benchset_create_auto(target);
        BenchsetSuiteHandle *suite = benchset_suite_create_auto(target);
        assert(h && suite);
        assert(!feclearexcept(FE_ALL_EXCEPT) && !feraiseexcept(FE_DIVBYZERO));
        assert(benchset_run(h, &config, cancel, h) == BENCHSET_FAILED);
        int single = fetestexcept(FE_ALL_EXCEPT);
        assert(!feclearexcept(FE_ALL_EXCEPT) && !feraiseexcept(FE_DIVBYZERO));
        assert(benchset_run_all(suite, &config, NULL, NULL) == BENCHSET_FAILED);
        int both = fetestexcept(FE_ALL_EXCEPT);
        if (single != FE_DIVBYZERO || both != FE_DIVBYZERO) {
            fprintf(stderr, "invalid target %u: flags %d and %d, expected %d\n", i, single, both, FE_DIVBYZERO);
            failures++;
        }
        benchset_free(h);
        benchset_suite_free(suite);
    }
    return failures;
}

/* Measure only the first suite member. Check the public mode constant here
 * and its ABI value in check_snapshot. Reading the borrowed snapshot must
 * preserve the callback's floating environment. */
static uint32_t read_child(uint32_t benchmark, const BenchsetHandle *h, void *flags) {
    (void)benchmark;
    BenchsetMeasurement value;
    assert(!feclearexcept(FE_ALL_EXCEPT));
    assert(benchset_measurement(h, &value, sizeof value));
    *(int *)flags = fetestexcept(FE_ALL_EXCEPT);
    assert(value.mode == BENCHSET_MODE_AUTO && value.measurement_seconds == 0.1);
    return 1;
}

/* Recomputing the verdict on read raises FE_INEXACT for a fractional
 * deadline, which can trap in a reader with FP exceptions enabled. */
static void check_snapshot(BenchsetConfig config) {
    config.measurement_seconds = 0.1;
    BenchsetSuiteHandle *suite = benchset_suite_create_auto(benchset_default_auto_target());
    int child_flags = -1;
    assert(suite && benchset_run_all_observed(suite, &config, NULL, read_child, &child_flags) == BENCHSET_COMPLETED);
    BenchsetMeasurement value;
    assert(!feclearexcept(FE_ALL_EXCEPT));
    assert(benchset_suite_measurement_at(suite, 0, &value, sizeof value));
    assert(!fetestexcept(FE_ALL_EXCEPT));
    assert(child_flags == 0 && value.mode == 1 && value.measurement_seconds == 0.1);
    benchset_suite_free(suite);
}

/* With a disabled deadline only the negative warmup is invalid. Neither
 * handle may tell callers to replace a valid zero limit with a positive one. */
static void check_unlimited_reason(BenchsetConfig config) {
    config.warmup_seconds = -1;
    config.measurement_seconds = 0;
    BenchsetAutoTarget target = benchset_default_auto_target();
    BenchsetHandle *h = benchset_create_auto(target);
    BenchsetSuiteHandle *suite = benchset_suite_create_auto(target);
    assert(h && suite);
    assert(benchset_run(h, &config, cancel, h) == BENCHSET_FAILED);
    assert(benchset_run_all(suite, &config, NULL, NULL) == BENCHSET_FAILED);
    assert(strstr(benchset_reason(h), "warmup >= 0"));
    assert(strstr(benchset_reason(h), "0 means unlimited"));
    assert(!strcmp(benchset_reason(h), benchset_suite_reason(suite, 0)));
    benchset_free(h);
    benchset_suite_free(suite);
}

int main(void) {
    BenchsetConfig config;
    assert(benchset_default_auto_config(&config));
    int failures = check_targets(config);
    check_snapshot(config);
    check_unlimited_reason(config);
    failures += check_limits(config);
    /* A rejected sub-nanosecond limit must not round-trip the warmup via Duration. */
    config.warmup_seconds = 0.1;
    failures += check_limits(config);
    return failures != 0;
}
