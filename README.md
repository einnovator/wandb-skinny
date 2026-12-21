# wandb-skinny

Browser client fork of W&B SDK 0.21.0. The Python SDK code is retained under
its MIT license. In Pyodide, a TaIQ in-process transport replaces the native
`wandb-core` subprocess for supported run and artifact operations. For sandbox
Python, install the upstream `wandb` package, which contains the native core.

The distribution provides the `wandb` package. Its version keeps the upstream
version and adds a `.postN` revision for browser fork releases. Browser
compatibility is verified against the TaIQ W&B API; upstream W&B server
compatibility is still under test.
