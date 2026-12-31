# Integration notes: full-matrix verification on the nightly-green branch

Verification record for the held merges (idea 262 / task t_489d7e86). Everything
below ran on `forge/mcp-router/t_a258f2d0` at `bebb9f1` (the branch carrying the
filelock revert `2240018` and the test-DB provisioning fix `4d05cd3`/`bebb9f1`),
on a fresh sandbox: Linux, 2-CPU quota (112 visible), 4 GiB memory cgroup,
Python 3.12.16, uv 0.14.0, Node v26.13.0 (engines allow >=22; CI pins 22 via
`.nvmrc`), embedded PostgreSQL 16 from `scripts/test-db.sh` on 127.0.0.1:5434
(pgvector, same image family as CI's `pgvector/pgvector:pg16` service).

Docs-only change: this note. No code, lock, or test changes.

## Lock reproducibility (the regression that turned nightly red)

- `uv lock --check` → exit 0 ("Resolved 121 packages").
- `uv lock` → re-resolved 121 packages with **zero diff** to `uv.lock`
  (`git diff uv.lock` empty). Run twice, on two separate sandbox containers.
- `filelock` is pinned at 4.0.12 in the lock (the dependabot 4.0.12 → 4.3.0
  structural rebuild is reverted; see `2240018`). Superseded: dependency-review
  and pip-audit flag 4.0.12, so the lock pins the patched 4.3.0 again and still
  re-resolves with zero diff (see CHANGELOG, `[Unreleased]` → Fixed).

## Per-lane results (all green; counts vs the pre-regression baselines)

| Lane | Command essence | Result | Baseline |
| --- | --- | --- | --- |
| lint-type | `uv sync --locked --extra dev` (zero-ML), `ruff check .`, `ruff format --check .`, `python .github/scripts/mypy_baseline.py` | ruff clean; 317 files formatted; mypy tests+testbed 52 errors = baseline 52 | green |
| unit (CI state, zero-ML) | `MCPR_REQUIRE_DB=1 MCPR_ENFORCE_ROUTE_COVERAGE=1 pytest tests/ -q -n auto -m "not e2e and not slow and not scale"` | 1942 collected: **1937 passed, 5 skipped, 0 failed** (177.8s) | 1942 collected |
| unit (inference venv) | same, with the validated inference set installed | 1942 collected: **1941 passed, 1 skipped, 0 failed** (151.6s) | Dec-25 `unit.xml`: tests=1942 failures=0 errors=0 skipped=1 — **exact match** |
| e2e | `MCPR_REQUIRE_DB=1 pytest tests/ -q -n auto --dist loadfile -m "e2e and not slow and not scale"` | **162 passed, 0 skipped, 0 failed** (61.0s) | 162 / 0 skip — exact match |
| docs meta-tests | `pytest tests/ -q -m "not db and not e2e and not slow and not scale" -k "docs or version_lockstep"` | **26 passed** | green |
| docs-check | `scripts/gen_config_docs.py --check`, `gen_openapi.py --check`, `gen_api_docs.py --check` (serially) | all exit 0 | green |
| slow+scale (nightly lane) | `MCPR_RUN_SLOW=1 MCPR_REQUIRE_DB=1 HF_HOME=models-cache pytest tests/ -q -n 1 -m "slow or scale"` | 11 collected: **10 passed, 1 skipped, 0 failed** (53.7s); the 1 skip is the designed live-AOAI gate (`MCPR_AOAI_*` unset) | Dec-26 clean run (`nightly.xml`): tests=11 failures=0 skipped=1 — **exact match, same 11 node ids** |
| UI | `npm ci`, `npm run build`, `npm run check:bundle`, `npm run lint`, `npm test` | build ✓ (tsc -b + vite), bundle within budget, ESLint clean, **vitest 255 passed / 31 files** | green |

The slow+scale selection on this tree is 11 tests (`-m "slow or scale"`
collection; scale marking is module-name based via `_SCALE_MODULE` in
`tests/conftest.py`). A Dec-27 junit claiming "43 collected / 33 errors" was
worker-crash inflation from 8-worker oversubscription on a 4 GiB box (each
OOM-killed worker re-reported its in-flight tests), not a larger selection.

`test_real_laya_score_noul_and_batch` and the p95 routing-perf test pass with
margin when the lane is not oversubscribed (1.7s and 11.4s call times); the
Dec-27 "timeout"/"53.19ms vs 50ms" symptoms were CPU-quota contention artifacts
and do not reproduce at the sizing below.

## Sandbox adaptations (hardware, not test changes)

No test, marker, timeout, or assertion was skipped, xfailed, deselected, or
edited to obtain these results. Three environment adaptations were needed:

1. **`TMPDIR` → an exec-capable directory.** This sandbox mounts `/tmp` noexec
   (tmpfs), so pytest's `tmp_path` stub executables (the entrypoint tests'
   `python`/`uvicorn` shebang stubs) cannot be exec'd; 19 `test_entrypoint.py`
   tests failed with empty subprocess stdout. With `TMPDIR` pointed at an
   exec-capable path, all 20 pass unchanged. CI runners have exec `/tmp`, so
   this is sandbox-only.
2. **xdist sizing.** The box exposes 112 CPUs but is capped at a 2-CPU quota
   and 4 GiB; `tests/conftest.py` caps `-n auto` at 8 workers, and 8 (or even 2)
   torch-holding workers on the real-model lane exceed the cgroup (kernel
   `oom_kill` recorded). Unit/e2e ran clean at `-n auto` (conftest cap 8);
   slow+scale ran `-n 1` with `OMP_NUM_THREADS=2` — the only sizing that fits
   the real models in 4 GiB, and it reproduces the clean baseline exactly.
3. **Pinned inference set for the real-model lanes** (nightly installs
   `torch` unpinned from the CPU index + `-e '.[inference]'`): installed
   `torch==2.14.1+cpu`, `transformers==5.19.0`, `sentence-transformers==6.1.0`,
   `laya==0.4.0`, and pinned `filelock==4.0.12` to match the lock (the resolver
   otherwise drifts to 4.6.1, since `uv pip install` does not consult
   `uv.lock`). Note for the owner: nightly's inference install is likewise
   lock-unconstrained, so a future filelock release could shift it again even
   with the lock pinned — consider constraining it in the workflow or an
   upper bound in the `inference` extra.

The zero-ML unit run skips 4 `test_inference_bge.py` tests via
`pytest.importorskip` (no torch/sentence-transformers) — the same skips CI's
zero-ML unit lane produces; with the inference set installed those 4 run and
pass, giving the exact baseline match above.

## Not runnable in this sandbox (CI-side lanes, unchanged)

- **compose-smoke / inference-image** (nightly): no docker daemon and no `gh`
  CLI in the sandbox, so the image build + GHCR push + container smoke could
  not be run or dispatched from here. These lanes are unaffected by the lock
  fix's Python surface; the owner should confirm them on the next Nightly
  (`gh run list --workflow 'Nightly'`) before merging.

## Verdict

Every locally runnable CI/nightly lane is green at `bebb9f1` with baseline-
matched counts, the lock re-resolves reproducibly with zero diff, and nothing
was weakened to get there. The held merges can proceed pending the owner's
call (and the CI-side container lanes above).