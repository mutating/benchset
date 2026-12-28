// Shared public benchmark metadata, suite order and measurement defaults.

use std::collections::BTreeMap;

pub const DEFAULT_WARMUP_SECONDS: f64 = 120.0;
pub const DEFAULT_MEASUREMENT_SECONDS: f64 = 60.0;
pub const DEFAULT_AUTO_MAX_SECONDS: f64 = 120.0;
pub const DEFAULT_MAX_DEVIATION_PERCENT: f64 = 5.0;
pub const DEFAULT_CONFIDENCE_PERCENT: f64 = 95.0;
/// Benchmark order for the CPU suite.
pub const BENCHMARKS: [Benchmark; 2] = [Benchmark::SingleCore, Benchmark::MultiCore];
/// Memory benchmarks available as individual runs.
pub const MEMORY_BENCHMARKS: [Benchmark; 2] =
    [Benchmark::MemoryBandwidth, Benchmark::MemoryLatency];

pub(crate) fn catalog() -> impl Iterator<Item = Benchmark> {
    BENCHMARKS.into_iter().chain(MEMORY_BENCHMARKS)
}

/// Workload descriptions keyed by language code.
pub type BenchmarkDocs = BTreeMap<&'static str, &'static str>;

/// Shared documentation for all workloads, keyed by benchmark name and language.
pub fn benchmarks_docs() -> &'static BTreeMap<&'static str, BenchmarkDocs> {
    static DOCS: std::sync::OnceLock<BTreeMap<&'static str, BenchmarkDocs>> =
        std::sync::OnceLock::new();
    DOCS.get_or_init(|| {
        catalog()
            .map(|benchmark| {
                let [en, ru] = benchmark.docs_c();
                let docs = BTreeMap::from([
                    ("EN", en.trim_end_matches('\0')),
                    ("RU", ru.trim_end_matches('\0')),
                ]);
                (benchmark.name(), docs)
            })
            .collect()
    })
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
        self.name_c().trim_end_matches('\0')
    }

    pub(crate) const fn name_c(self) -> &'static str {
        match self {
            Self::SingleCore => "single_core\0",
            Self::MultiCore => "multi_core\0",
            Self::MemoryBandwidth => "memory_bandwidth\0",
            Self::MemoryLatency => "memory_latency\0",
        }
    }

    /// Unit of the benchmark's primary score.
    pub fn unit(self) -> &'static str {
        self.unit_c().trim_end_matches('\0')
    }

    /// Documentation in English and Russian, keyed by "EN" and "RU".
    pub(crate) fn docs(self) -> &'static BenchmarkDocs {
        &benchmarks_docs()[self.name()]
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

    // NUL-terminated UTF-8 for C, in EN then RU order.
    pub(crate) const fn docs_c(self) -> [&'static str; 2] {
        match self {
            Self::SingleCore => [
                "Measures sustained CPU throughput with one worker in completed iterations per second. \
                Each iteration runs 256 rounds of 64-bit integer arithmetic, parses 4 KiB of input \
                and makes 1,024 dependent reads and updates in a 256 KiB table.\0",
                "Измеряет устойчивую производительность CPU в одном рабочем потоке. \
                За итерацию поток выполняет 256 раундов 64-битной целочисленной арифметики, разбирает 4 КиБ \
                входных данных и выполняет 1 024 зависимых чтения с обновлением в таблице объёмом 256 КиБ. \
                Результат выражается в завершённых итерациях в секунду.\0",
            ],
            Self::MultiCore => [
                "Measures total sustained CPU throughput across available workers in completed iterations per second. \
                Each worker independently runs 256 rounds of 64-bit integer arithmetic, parses 4 KiB of input \
                and makes 1,024 dependent reads and updates in its own 256 KiB table per iteration.\0",
                "Измеряет суммарную производительность CPU при длительной нагрузке во всех доступных рабочих потоках. \
                За итерацию каждый поток независимо выполняет 256 раундов 64-битной целочисленной арифметики, \
                разбирает 4 КиБ входных данных и выполняет 1 024 зависимых чтения с обновлением в собственной \
                таблице объёмом 256 КиБ. Результат — суммарное число завершённых итераций в секунду.\0",
            ],
            Self::MemoryBandwidth => [
                "Measures sequential memory bandwidth by reading two arrays and writing their element-wise sum into a third. \
                The working set totals 192 MiB across workers. The score counts logical reads and writes \
                in decimal GB/s, including accesses served by caches.\0",
                "Измеряет пропускную способность при последовательном доступе к памяти. \
                Бенчмарк читает элементы двух массивов и записывает их суммы в третий. \
                Общий рабочий набор всех потоков — 192 МиБ. Результат в десятичных ГБ/с учитывает объём \
                прочитанных и записанных данных, включая обращения, обслуженные кэшем.\0",
            ],
            Self::MemoryLatency => [
                "Measures average time per dependent read in ns/access. \
                One worker follows a shuffled chain through a 128 MiB table with nodes spaced 64 bytes apart. \
                Each read determines the next address.\0",
                "Измеряет среднее время зависимого чтения в наносекундах на обращение. \
                Один поток обходит перемешанную цепочку индексов в таблице объёмом 128 МиБ. \
                Узлы в таблице расположены с шагом 64 байта, а каждое чтение определяет адрес следующего.\0",
            ],
        }
    }

    pub(crate) fn from_id(id: u32) -> Option<Self> {
        catalog().find(|benchmark| *benchmark as u32 == id)
    }

    pub(crate) fn from_name(name: &str) -> Option<Self> {
        catalog().find(|benchmark| benchmark.name() == name)
    }
}
