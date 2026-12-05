//! Effective capacity estimated from the miner's own deadlines.
//!
//! Pools do not know how much a miner has plotted; they infer it from the
//! deadlines it submits.  The miner can make the same inference from the best
//! *hit* of each block (the raw 64-bit value before it is divided by the base
//! target), which tells whether the plotted space is really being scanned and
//! found in time, independent of anything that happens on the way to the pool.
//!
//! The hit of one nonce for a block is uniform on `[0, 2^64)`.  The best of
//! `N` scanned nonces, divided by `2^64`, is the minimum of `N` uniforms, which
//! for any real farm is exponentially distributed with rate `N`.  Over `K`
//! blocks with normalised best hits `x_1..x_K` the unbiased estimate of `N` is
//! `(K - 1) / sum(x_i)`, with a relative standard error of about `1/sqrt(K)`:
//! 360 blocks (one day) give roughly +-5 %, the same order as a pool's figure.
//!
//! Two figures are kept per account:
//!
//! * **complete rounds**: only blocks whose scan finished.  This is what the
//!   plots are worth; well below the plotted size means plots are not read
//!   (wrong nonces, unreadable files, skipped drives).
//! * **all blocks**: also blocks interrupted by the next one, with whatever
//!   was found until then.  This is what the pool can see at best; a gap to
//!   the complete-round figure means rounds are too slow for the block time.

use crate::plot::SCOOP_SIZE;
use serde::Serialize;
use std::collections::{HashMap, VecDeque};

/// Blocks kept per account (about one day of Signum blocks).
pub const WINDOW: usize = 360;
/// Blocks needed before an estimate is reported at all.
pub const MIN_BLOCKS: usize = 10;

const TWO_POW_64: f64 = 18_446_744_073_709_551_616.0;

#[derive(Clone, Copy, Debug)]
struct BlockResult {
    hit: u64,
    complete: bool,
}

/// Rolling record of the best hit per block, per account.
#[derive(Debug, Default)]
pub struct CapacityEstimator {
    blocks: HashMap<u64, VecDeque<BlockResult>>,
    /// Blocks in which an account with plots produced no result at all
    /// (round interrupted before any of its plots was read).
    blocks_without_result: HashMap<u64, u64>,
}

/// An estimate in nonces, with an approximate 90 % interval.
#[derive(Clone, Copy, Debug, PartialEq, Serialize)]
pub struct Estimate {
    pub blocks: usize,
    pub nonces: f64,
    pub low: f64,
    pub high: f64,
}

impl Estimate {
    pub fn tib(&self) -> f64 {
        nonces_to_tib(self.nonces)
    }
}

/// Plot size in TiB for a nonce count (one nonce is 256 KiB).
pub fn nonces_to_tib(nonces: f64) -> f64 {
    nonces * (4096.0 * SCOOP_SIZE as f64) / 1024f64.powi(4)
}

/// Estimate `N` from normalised minima `x_i` (see the module comment).
fn estimate(hits: impl Iterator<Item = u64>) -> Option<Estimate> {
    let mut k = 0usize;
    let mut sum = 0.0f64;
    for h in hits {
        k += 1;
        // +1 keeps a (practically impossible) zero hit from dividing by zero.
        sum += (h as f64 + 1.0) / TWO_POW_64;
    }
    if k < MIN_BLOCKS || sum <= 0.0 {
        return None;
    }
    let nonces = (k as f64 - 1.0) / sum;
    let rel = 1.645 / (k as f64).sqrt();
    Some(Estimate {
        blocks: k,
        nonces,
        low: nonces * (1.0 - rel).max(0.0),
        high: nonces * (1.0 + rel),
    })
}

impl CapacityEstimator {
    pub fn new() -> Self {
        Self::default()
    }

    /// Record one block.  `best_hits` holds the best raw hit per account seen
    /// in the block; `accounts` are all accounts that have plots, so one
    /// without any result is counted as such.
    pub fn record_block<'a>(
        &mut self,
        best_hits: &HashMap<u64, u64>,
        accounts: impl Iterator<Item = &'a u64>,
        complete: bool,
    ) {
        for account in accounts {
            match best_hits.get(account) {
                Some(&hit) => {
                    let q = self.blocks.entry(*account).or_default();
                    q.push_back(BlockResult { hit, complete });
                    while q.len() > WINDOW {
                        q.pop_front();
                    }
                }
                None => *self.blocks_without_result.entry(*account).or_default() += 1,
            }
        }
    }

    /// Estimate from complete rounds only.
    pub fn complete_rounds(&self, account: u64) -> Option<Estimate> {
        estimate(
            self.blocks
                .get(&account)?
                .iter()
                .filter(|b| b.complete)
                .map(|b| b.hit),
        )
    }

    /// Estimate from every block with a result, interrupted ones included.
    pub fn all_blocks(&self, account: u64) -> Option<Estimate> {
        estimate(self.blocks.get(&account)?.iter().map(|b| b.hit))
    }

    /// Blocks with a result recorded for `account` (at most `WINDOW`).
    pub fn blocks(&self, account: u64) -> usize {
        self.blocks.get(&account).map(|q| q.len()).unwrap_or(0)
    }

    pub fn blocks_without_result(&self, account: u64) -> u64 {
        self.blocks_without_result
            .get(&account)
            .copied()
            .unwrap_or(0)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// xorshift64*: deterministic, good enough for a statistical test.
    struct Rng(u64);
    impl Rng {
        fn next_f64(&mut self) -> f64 {
            self.0 ^= self.0 >> 12;
            self.0 ^= self.0 << 25;
            self.0 ^= self.0 >> 27;
            let v = self.0.wrapping_mul(0x2545_F491_4F6C_DD1D);
            (v >> 11) as f64 / (1u64 << 53) as f64
        }
    }

    /// Best hit of `n` uniform hits, by inverse transform sampling:
    /// P(min > x) = (1 - x)^n.
    fn best_hit(rng: &mut Rng, n: f64) -> u64 {
        let u = rng.next_f64().max(f64::MIN_POSITIVE);
        let x = 1.0 - u.powf(1.0 / n);
        (x * TWO_POW_64) as u64
    }

    #[test]
    fn estimate_recovers_the_plotted_nonce_count() {
        // 97 TB is about 370 million nonces.  One window of 360 blocks is
        // +-5 % (1 sigma), so check the average of many windows tightly and
        // the 90 % interval's coverage loosely.
        let n = 370_000_000.0;
        let mut rng = Rng(0x9E37_79B9_7F4A_7C15);
        let accounts = [7u64];
        let windows = 40;
        let mut sum = 0.0;
        let mut covered = 0;
        for _ in 0..windows {
            let mut est = CapacityEstimator::new();
            for _ in 0..WINDOW {
                let hits = HashMap::from([(7u64, best_hit(&mut rng, n))]);
                est.record_block(&hits, accounts.iter(), true);
            }
            let e = est.complete_rounds(7).unwrap();
            assert_eq!(e.blocks, WINDOW);
            assert!((e.nonces - n).abs() / n < 0.25, "{:?}", e);
            sum += e.nonces;
            if e.low < n && n < e.high {
                covered += 1;
            }
        }
        let mean_err = (sum / windows as f64 - n).abs() / n;
        assert!(
            mean_err < 0.03,
            "mean estimate off by {:.1}%",
            mean_err * 100.0
        );
        assert!(
            covered >= windows * 3 / 4,
            "90% interval covered {} of {}",
            covered,
            windows
        );
        assert!((nonces_to_tib(n) - 88.2).abs() < 0.1);
    }

    #[test]
    fn interrupted_blocks_only_count_in_the_all_blocks_figure() {
        let mut rng = Rng(42);
        let mut est = CapacityEstimator::new();
        let accounts = [1u64];
        // Complete rounds scan 1e8 nonces; interrupted ones only a tenth.
        for i in 0..200 {
            let complete = i % 2 == 0;
            let n = if complete { 1e8 } else { 1e7 };
            let hits = HashMap::from([(1u64, best_hit(&mut rng, n))]);
            est.record_block(&hits, accounts.iter(), complete);
        }
        let complete = est.complete_rounds(1).unwrap();
        let all = est.all_blocks(1).unwrap();
        assert_eq!(complete.blocks, 100);
        assert_eq!(all.blocks, 200);
        assert!((complete.nonces - 1e8).abs() / 1e8 < 0.25, "{:?}", complete);
        assert!(
            all.nonces < complete.nonces / 2.0,
            "{:?} vs {:?}",
            all,
            complete
        );
    }

    #[test]
    fn needs_enough_blocks_and_counts_missing_results() {
        let mut est = CapacityEstimator::new();
        let accounts = [1u64, 2u64];
        for _ in 0..MIN_BLOCKS - 1 {
            est.record_block(&HashMap::from([(1u64, 1u64 << 40)]), accounts.iter(), true);
        }
        assert!(est.complete_rounds(1).is_none());
        est.record_block(&HashMap::from([(1u64, 1u64 << 40)]), accounts.iter(), true);
        assert!(est.complete_rounds(1).is_some());
        assert!(est.complete_rounds(2).is_none());
        assert_eq!(est.blocks_without_result(2), MIN_BLOCKS as u64);
        assert_eq!(est.blocks_without_result(1), 0);
    }

    #[test]
    fn window_is_bounded() {
        let mut est = CapacityEstimator::new();
        for _ in 0..WINDOW + 50 {
            est.record_block(&HashMap::from([(1u64, 1u64 << 50)]), [1u64].iter(), true);
        }
        assert_eq!(est.all_blocks(1).unwrap().blocks, WINDOW);
    }
}
