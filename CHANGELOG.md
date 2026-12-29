# Changelog

## Iteration 08 (2026-12-29)
- **P0 Fixes**:
  - `server/jobs.py` & `server/db.py`: Added monotonic `lease_epoch` and conditional owner+epoch fencing on `heartbeat_job`/`complete_job`/`fail_job` so stale workers cannot commit over active leases.
  - `server/worker.py`: Drove 08/09/18/20/22 transitions strictly from persistent `day_plans.status` (`validated -> ready -> published`), fixing the 20:00-rendered revision failing to publish at 22:00 across ticks/restarts; added explicit `revision` and `pool_id` support.
  - `server/production_mixer.py` & `server/app.py`: Enforced full service-day decoded duration, non-empty events, finite loudness/true-peak, FFmpeg exit-code check in `detect_unexpected_silences`, strict rollback QC, real audio asset requirement for `B` events, visible-published check on `/schedule`/`/cues`/`/media`, and per-day past projection.
  - `server/tts_exchange.py`: Bound `cache_key` to `referenceId`/`seed`/`purpose`, physically isolated `voice_cache/preview/` vs `voice_cache/production/`, protected approved takes from preview downgrade, verified active lines before disk write, and finalized 0-pack exports.
  - `server/cli.py`: Isolated `build-demo-broadcast` into `demo_sandbox/` and added `--reference-id` / `--purpose` to `export-tts`.
- **P1 & Tooling**:
  - Added `tools/tts/` (`tts_batch.py`, `run_colab.py`, `drive_put.py`, `nas_batch.py`, `test_pipeline.py`), `integrations/ncm/ncm_reader.py`, `tools/review/review08_probes.py`, `scripts/verify_stage_media.py`, and `.github/workflows/ci.yml`.
  - Updated `stageMedia.ts` to content-hashed URLs, moved `Stage.tsx` phase capture into `useLayoutEffect`, and added single-flight cue fetch & stale `/now` protection in `LiveRadioApp.tsx`.
  - Added `README.md`, `docs/OPERATIONS.md`, `docs/NCM.md`, `docs/COLAB.md`, `docs/TEST_MATRIX.md`, `.env.example`, `.dockerignore`, `CONTRIBUTING.md`, `LICENSE`.

## Iteration 07 & 07b (2026-12-29)
- Added read-only production preflight, 48kHz `aresample` fix, safe `dry_run=True` cleanup, isolated `init-demo`, 500-track cross-day cooldown projection, 10-minute 48kHz overlap audition tape, session gesture gate, absolute-deadline sleep timer, and delivered `firelight-30-v1` 30s stage media.
