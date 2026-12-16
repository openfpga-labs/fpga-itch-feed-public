# Synthesis and timing with Vivado (Windows or Linux)

The design is tested in simulation on macOS or Linux (`make test`). Synthesis and timing need
Vivado, which runs on Windows and Linux. No Hog or other project manager is needed: one Tcl
script creates the project.

Tested with Vivado 2022.2 (free WebPACK edition). Choose any part that has enough block RAM:
the fit profile uses 120 RAMB36 (see `results/vivado_fit.md`), so a part with at least 135
(for example `xc7a100tcsg324-1`) is needed.

## Steps

1. Install Git and Vivado.
2. Clone the repository:

   ```
   git clone https://github.com/openfpga-labs/fpga-itch-feed-public.git
   cd fpga-itch-feed-public
   ```

3. Start Vivado (GUI). In the Tcl console at the bottom, run, with the path of your clone:

   ```tcl
   cd C:/path/to/fpga-itch-feed
   set argv {xc7a100tcsg324-1}
   set argc 1
   source scripts/create_project.tcl
   ```

   The part is the only argument; change it to the part you want. The script adds the RTL,
   the clock constraint (`constraints/system_top.xdc`, 156.25 MHz), sets the top module to
   `system_top` and the generics of the fit profile.

4. Press **Run Synthesis**, then **Run Implementation**.
5. Open the implemented design and run `report_timing_summary` and `report_utilization`.

## Batch mode

```
vivado -mode batch -source scripts/synth.tcl -tclargs xc7a100tcsg324-1
```

`scripts/synth.tcl` runs synthesis and implementation and writes the utilization and timing reports.

## Notes

- `create_project.tcl` sets `-mode out_of_context`, so no pins are needed.
- The full profile (9,216 stocks) is for simulation; it does not fit these parts.
- Simulation (cocotb, Verilator, Icarus) is not done in Vivado: see the quick start in the README.
