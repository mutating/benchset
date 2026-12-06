//! Immutable benchmark calibrations, measured on a Raspberry Pi 5.

/// Installed hardware capacity; memory is bytes, not Linux's usable MemTotal.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ReferenceMachine {
    pub name: &'static str,
    pub short_name: &'static str,
    pub os_name: &'static str,
    pub os_version: &'static str,
    pub cpu_architecture: &'static str,
    pub memory_bytes: u64,
    pub cpu_cores: u32,
}

/// One benchmark's pooled score, in that benchmark's primary unit.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct ReferenceBenchmarkResult {
    pub benchmark: &'static str,
    pub score: f64,
}

/// A calibration series, from the first warmup to the last measurement.
/// Timestamp: UTC Unix seconds recorded on the Pi. Temperatures: Celsius.
/// Scores use the pooled work and actual elapsed time for each benchmark.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct ReferenceRun {
    /// UTC Unix seconds at the start of the series' first warmup.
    pub started_at_unix_seconds: f64,
    /// CPU temperature in Celsius at the start of the whole series.
    pub start_temperature_c: f64,
    /// CPU temperature in Celsius after the series' final measurement.
    pub end_temperature_c: f64,
    /// Seconds before each reference measurement; does not change runtime defaults.
    pub warmup_seconds: f64,
    /// One pooled score per benchmark, rather than one entry per repeat.
    pub results: &'static [ReferenceBenchmarkResult],
}

/// Fixed identity and installed hardware of the calibrated Raspberry Pi 5.
pub static PI_REFERENCE_MACHINE: ReferenceMachine = ReferenceMachine {
    name: "Raspberry Pi 5 Model B Rev 1.0",
    short_name: "pi",
    os_name: "Ubuntu Server",
    os_version: "26.04 LTS",
    cpu_architecture: "aarch64",
    memory_bytes: 8 * 1024 * 1024 * 1024,
    cpu_cores: 4,
};

/// Recorded final calibration series; scores are the Pi-equivalent denominators.
pub static PI_REFERENCE_RUN: ReferenceRun = ReferenceRun {
    started_at_unix_seconds: 1792767590.517391,
    start_temperature_c: 41.35,
    end_temperature_c: 66.65,
    warmup_seconds: 1248.0,
    results: &[
        ReferenceBenchmarkResult {
            benchmark: "single_core",
            score: 47231.227029007096,
        },
        ReferenceBenchmarkResult {
            benchmark: "multi_core",
            score: 181953.17419139884,
        },
    ],
};

/// Calibration of the memory kernels measured on the Raspberry Pi 5.
pub static PI_MEMORY_REFERENCE_RUN: ReferenceRun = ReferenceRun {
    started_at_unix_seconds: 1796577331.1863873,
    start_temperature_c: 44.65,
    end_temperature_c: 48.5,
    warmup_seconds: 120.0,
    results: &[
        ReferenceBenchmarkResult {
            benchmark: "memory_bandwidth",
            score: 4.120940759452977,
        },
        ReferenceBenchmarkResult {
            benchmark: "memory_latency",
            score: 103.55097342413424,
        },
    ],
};

impl crate::Benchmark {
    /// Series that calibrated this workload.
    pub fn reference_run(self) -> &'static ReferenceRun {
        match self {
            Self::SingleCore | Self::MultiCore => &PI_REFERENCE_RUN,
            Self::MemoryBandwidth | Self::MemoryLatency => &PI_MEMORY_REFERENCE_RUN,
        }
    }

    /// Score on the reference machine, in this workload's primary unit.
    pub fn reference_score(self) -> f64 {
        self.reference_run().results[match self {
            Self::SingleCore | Self::MemoryBandwidth => 0,
            Self::MultiCore | Self::MemoryLatency => 1,
        }]
        .score
    }
}
