// Shared public benchmark identities, suite order and measurement defaults.

pub const DEFAULT_WARMUP_SECONDS: f64 = 120.0;
pub const DEFAULT_MEASUREMENT_SECONDS: f64 = 60.0;
/// Benchmark order for the CPU suite.
pub const BENCHMARKS: [Benchmark; 2] = [Benchmark::SingleCore, Benchmark::MultiCore];
/// Memory benchmarks available as individual runs.
pub const MEMORY_BENCHMARKS: [Benchmark; 2] =
    [Benchmark::MemoryBandwidth, Benchmark::MemoryLatency];

pub(crate) fn catalog() -> impl Iterator<Item = Benchmark> {
    BENCHMARKS.into_iter().chain(MEMORY_BENCHMARKS)
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u32)]
pub enum Benchmark {
    SingleCore = 1,
    MultiCore = 2,
    MemoryBandwidth = 3,
    MemoryLatency = 4,
}

impl Benchmark {
    pub fn name(self) -> &'static str {
        match self {
            Self::SingleCore => "single_core",
            Self::MultiCore => "multi_core",
            Self::MemoryBandwidth => "memory_bandwidth",
            Self::MemoryLatency => "memory_latency",
        }
    }

    /// Unit of the benchmark's primary score.
    pub fn unit(self) -> &'static str {
        self.unit_c().trim_end_matches('\0')
    }

    pub(crate) fn is_memory(self) -> bool {
        matches!(self, Self::MemoryBandwidth | Self::MemoryLatency)
    }

    pub(crate) fn unit_c(self) -> &'static str {
        match self {
            Self::SingleCore | Self::MultiCore => "iterations/s\0",
            Self::MemoryBandwidth => "GB/s\0",
            Self::MemoryLatency => "ns/access\0",
        }
    }

    pub(crate) fn from_id(id: u32) -> Option<Self> {
        catalog().find(|benchmark| *benchmark as u32 == id)
    }

    pub(crate) fn from_name(name: &str) -> Option<Self> {
        catalog().find(|benchmark| benchmark.name() == name)
    }
}
