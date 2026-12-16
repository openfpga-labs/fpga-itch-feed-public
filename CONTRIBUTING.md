# Contributing

## Branches and pull requests

- Never commit directly to `main`. Work on `feat/<block>`, `fix/<what>`, `test/<what>` or `docs/<what>`.
- No force-push, and no rewriting of shared history.
- Pull requests follow `.github/pull_request_template.md`. Update the relevant document in `docs/` in the same PR as the change.

## Commits

- One logical change per commit.
- Subject line: imperative mood, 72 characters or fewer, with a prefix: `feat:`, `fix:`, `test:`, `docs:`, `chore:` or `refactor:`.
- Blank line, then a body wrapped at about 72 characters: what changed, why, which blocks and files are affected, and how it was tested (commands run and results).

## Code conventions

- SystemVerilog-2017, synthesizable subset in `rtl/`, single clock, synchronous active-high reset, AXI-Stream ports named `s_axis_*` and `m_axis_*`, big-endian protocols, `snake_case`, widths from `rtl/pkg/itch_pkg.sv`. Details: [`docs/architecture.md`](docs/architecture.md) section 5.1.
- Keep the RTL and `model/golden_book.py` algorithmically identical. A rule change goes into both and into the design document.
- Run `make test` before every commit and report what was run. Run `make lint`: it must print nothing.
- Every number in the README comes from a file in `results/`.
- Do not commit large data, waveforms, simulator build folders or secrets. Only slices under 1 MB go in `data/small/`.

## Scope of v1

Simulation plus synthesis and timing reports. No order entry, TCP, risk or strategy logic.
