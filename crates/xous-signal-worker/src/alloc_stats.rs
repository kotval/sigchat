//! Counts heap use without changing the allocator: everything is passed on to `System`.
//! The totals cover the whole sigchat process, so a send includes what other threads did meanwhile.

use std::alloc::{GlobalAlloc, Layout, System};
use std::sync::atomic::{AtomicU32, Ordering::Relaxed};
use std::time::Instant;

// Upper bounds of the size classes; the last class takes everything larger.
const CLASSES: [usize; 5] = [16, 64, 256, 1024, 4096];

static ALLOCS: AtomicU32 = AtomicU32::new(0);
static FREES: AtomicU32 = AtomicU32::new(0);
static REALLOCS: AtomicU32 = AtomicU32::new(0);
static BYTES: AtomicU32 = AtomicU32::new(0);
static LIVE: AtomicU32 = AtomicU32::new(0);
static PEAK: AtomicU32 = AtomicU32::new(0);
static SIZES: [AtomicU32; CLASSES.len() + 1] = [const { AtomicU32::new(0) }; CLASSES.len() + 1];

pub struct CountingAlloc;

fn requested(size: usize) {
    BYTES.fetch_add(size as u32, Relaxed);
    let class = CLASSES.iter().position(|max| size <= *max).unwrap_or(CLASSES.len());
    SIZES[class].fetch_add(1, Relaxed);
}

fn grow(size: usize) {
    let live = LIVE.fetch_add(size as u32, Relaxed).wrapping_add(size as u32);
    PEAK.fetch_max(live, Relaxed);
}

unsafe impl GlobalAlloc for CountingAlloc {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        let ptr = unsafe { System.alloc(layout) };
        if !ptr.is_null() {
            ALLOCS.fetch_add(1, Relaxed);
            requested(layout.size());
            grow(layout.size());
        }
        ptr
    }

    unsafe fn alloc_zeroed(&self, layout: Layout) -> *mut u8 {
        let ptr = unsafe { System.alloc_zeroed(layout) };
        if !ptr.is_null() {
            ALLOCS.fetch_add(1, Relaxed);
            requested(layout.size());
            grow(layout.size());
        }
        ptr
    }

    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        unsafe { System.dealloc(ptr, layout) };
        FREES.fetch_add(1, Relaxed);
        LIVE.fetch_sub(layout.size() as u32, Relaxed);
    }

    unsafe fn realloc(&self, ptr: *mut u8, layout: Layout, new_size: usize) -> *mut u8 {
        let new = unsafe { System.realloc(ptr, layout, new_size) };
        if !new.is_null() {
            REALLOCS.fetch_add(1, Relaxed);
            requested(new_size);
            if new_size >= layout.size() {
                grow(new_size - layout.size());
            } else {
                LIVE.fetch_sub((layout.size() - new_size) as u32, Relaxed);
            }
        }
        new
    }
}

/// A point to measure from. Taking one restarts the peak from the present heap size.
pub struct Mark {
    allocs: u32,
    frees: u32,
    reallocs: u32,
    bytes: u32,
    sizes: [u32; CLASSES.len() + 1],
}

pub fn mark() -> Mark {
    PEAK.store(LIVE.load(Relaxed), Relaxed);
    Mark {
        allocs: ALLOCS.load(Relaxed),
        frees: FREES.load(Relaxed),
        reallocs: REALLOCS.load(Relaxed),
        bytes: BYTES.load(Relaxed),
        sizes: std::array::from_fn(|i| SIZES[i].load(Relaxed)),
    }
}

impl Mark {
    pub fn report(&self, stage: &str) {
        // read everything before logging, which may allocate
        let allocs = ALLOCS.load(Relaxed).wrapping_sub(self.allocs);
        let frees = FREES.load(Relaxed).wrapping_sub(self.frees);
        let reallocs = REALLOCS.load(Relaxed).wrapping_sub(self.reallocs);
        let bytes = BYTES.load(Relaxed).wrapping_sub(self.bytes);
        let (live, peak) = (LIVE.load(Relaxed), PEAK.load(Relaxed));
        let sizes: [u32; CLASSES.len() + 1] =
            std::array::from_fn(|i| SIZES[i].load(Relaxed).wrapping_sub(self.sizes[i]));
        log::info!(
            "perf/alloc: at={} allocs={} frees={} reallocs={} bytes={} live={} peak={} sizes={:?}",
            stage,
            allocs,
            frees,
            reallocs,
            bytes,
            live,
            peak,
            sizes
        );
    }
}

/// Times uncontended allocate-and-free pairs, to turn the counts into an estimate of time.
pub fn calibrate() {
    const PAIRS: u32 = 4096;
    for size in [32usize, 512, 4096] {
        let layout = Layout::from_size_align(size, 8).expect("valid layout");
        let start = Instant::now();
        for _ in 0..PAIRS {
            unsafe {
                let ptr = System.alloc(layout);
                assert!(!ptr.is_null());
                System.dealloc(std::hint::black_box(ptr), layout);
            }
        }
        let us = start.elapsed().as_micros() as u32;
        log::info!(
            "perf/alloc: calibrate size={} pairs={} ns_per_pair={}",
            size,
            PAIRS,
            us / 4 * 1000 / (PAIRS / 4)
        );
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn counts_and_live_size_follow_the_calls() {
        let layout = Layout::from_size_align(100, 8).unwrap();
        let live = LIVE.load(Relaxed);
        let m = mark();
        unsafe {
            let p = CountingAlloc.alloc(layout);
            let p = CountingAlloc.realloc(p, layout, 5000);
            assert_eq!(LIVE.load(Relaxed) - live, 5000);
            CountingAlloc.dealloc(p, Layout::from_size_align(5000, 8).unwrap());
        }
        assert_eq!(ALLOCS.load(Relaxed) - m.allocs, 1);
        assert_eq!(REALLOCS.load(Relaxed) - m.reallocs, 1);
        assert_eq!(FREES.load(Relaxed) - m.frees, 1);
        assert_eq!(BYTES.load(Relaxed) - m.bytes, 5100);
        assert_eq!(LIVE.load(Relaxed), live);
        assert_eq!(PEAK.load(Relaxed) - live, 5000);
        assert_eq!(SIZES[2].load(Relaxed) - m.sizes[2], 1);
        assert_eq!(SIZES[5].load(Relaxed) - m.sizes[5], 1);
    }
}
