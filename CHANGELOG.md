# Changelog
All notable changes to our bot. Versions are MAJOR.MINOR.PATCH (semver).

## [Unreleased]
- Added: the season postmortem (`POSTMORTEM.md`) and the scripts and results behind its finale numbers.

## [1.1.1] - 2026-12-09
- Fixed: USE_EMA_FILTER=1 (and TRUE, yes, on) now turns the flag on.

## [1.1.0] - 2026-12-09
- Added: EMA trend filter behind `USE_EMA_FILTER` (default off).

## [1.0.0] - 2026-12-08
- The seats that traded the Dec 3 finale: trader_1 momentum at the touch with the
  headline and desk-tell layer, trader_2 mean reversion, the broker, multi-venue
  routing (Level 6).
- HW 9 on top: the 2% daily-loss stop flattens and then stays quiet for the
  session, frozen books block new positions, NaN/zero/negative prices are refused,
  CI on Python 3.11 and 3.12 with a 70% coverage floor and a simulator smoke run.
