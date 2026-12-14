//! Phase 0 prototype of the annex 4.2 `authorise` table: evidence to scope.
//!
//! Pure and synchronous: no I/O, no network, no crypto. Callers hand in evidence
//! that a verifier already accepted (see [`verified`]); the table decides.

#![forbid(unsafe_code)]

pub mod approval;
pub mod deny;
pub mod evidence;
pub mod ids;
pub mod state;
pub mod table;
pub mod verified;

pub use deny::{Deny, Rule, Scope};
pub use table::authorise;
