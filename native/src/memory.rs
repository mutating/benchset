use std::collections::TryReserveError;
use std::hint::black_box;
use std::mem::size_of;

const WORDS_PER_BLOCK: usize = 16 * 1024;
pub(crate) const BANDWIDTH_BLOCKS: usize = 512;
pub(crate) const BYTES_PER_ITERATION: usize = 3 * WORDS_PER_BLOCK * size_of::<u64>();
const LATENCY_STRIDE: usize = 64 / size_of::<u32>();
const LATENCY_NODES: usize = 2 * 1024 * 1024;
pub(crate) const ACCESSES_PER_ITERATION: usize = 1024;

/// Stream through three arrays totaling 192 MiB across all workers.
pub(crate) struct Bandwidth {
    left: Vec<u64>,
    right: Vec<u64>,
    output: Vec<u64>,
    offset: usize,
}

impl Bandwidth {
    pub(crate) fn new(worker: usize, workers: usize) -> Result<Self, String> {
        Self::new_with_reserver(worker, workers, &mut reserve)
    }

    fn new_with_reserver(
        worker: usize,
        workers: usize,
        reserve: &mut dyn FnMut(usize) -> Result<Vec<u64>, String>,
    ) -> Result<Self, String> {
        let blocks = BANDWIDTH_BLOCKS / workers + usize::from(worker < BANDWIDTH_BLOCKS % workers);
        let words = blocks * WORDS_PER_BLOCK;
        let seed = worker as u64;
        let mut left = reserve(words)?;
        let mut right = reserve(words)?;
        let mut output = reserve(words)?;
        left.extend((0..words).map(|index| index as u64 ^ seed));
        right.extend((0..words).map(|index| (index as u64).rotate_left(31) ^ !seed));
        output.resize(words, u64::MAX);
        Ok(Self {
            left,
            right,
            output,
            offset: 0,
        })
    }

    #[inline(never)]
    pub(crate) fn step(&mut self) -> u64 {
        let end = self.offset + WORDS_PER_BLOCK;
        let next = if end == self.output.len() { 0 } else { end };
        let output = &mut self.output[self.offset..end];
        let left = &self.left[self.offset..end];
        let right = &self.right[self.offset..end];
        for ((destination, &a), &b) in output.iter_mut().zip(left).zip(right) {
            *destination = a.wrapping_add(b);
        }
        self.offset = next;
        black_box(output)[WORDS_PER_BLOCK - 1]
    }
}

/// Follow one dependent chain of indices at 64-byte intervals in a 128 MiB table.
pub(crate) struct Latency {
    links: Vec<u32>,
    index: usize,
}

impl Latency {
    pub(crate) fn new() -> Result<Self, String> {
        shuffled_cycle(LATENCY_NODES).map(|links| Self { links, index: 0 })
    }

    #[inline(never)]
    pub(crate) fn step(&mut self) -> u64 {
        let mut index = self.index;
        for _ in 0..ACCESSES_PER_ITERATION {
            index = self.links[index] as usize;
        }
        self.index = black_box(index);
        index as u64
    }
}

fn shuffled_cycle(nodes: usize) -> Result<Vec<u32>, String> {
    let len = nodes * LATENCY_STRIDE;
    let mut links = reserve(len)?;
    links.extend((0..len).map(|index| {
        if index % LATENCY_STRIDE == 0 {
            index as u32
        } else {
            0
        }
    }));
    let mut state = 0x9e3779b97f4a7c15_u64;
    // Sattolo's shuffle produces one cycle, so every node is visited.
    for index in (1..nodes).rev() {
        state ^= state << 13;
        state ^= state >> 7;
        state ^= state << 17;
        let other = (state % index as u64) as usize;
        links.swap(index * LATENCY_STRIDE, other * LATENCY_STRIDE);
    }
    Ok(links)
}

fn reserve<T>(len: usize) -> Result<Vec<T>, String> {
    let mut array = Vec::new();
    array.try_reserve_exact(len).map_err(reserve_error)?;
    Ok(array)
}

fn reserve_error(error: TryReserveError) -> String {
    error.to_string()
}

#[cfg(test)]
#[path = "memory_tests.rs"]
mod tests;
