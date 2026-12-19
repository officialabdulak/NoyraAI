# Native Gas networks still Coming Soon

Status as of PR #428 (branch `feat/native-gas-network-readiness`). Live: EVM catalogue networks, SOL, TON, TRON.

The networks below stay `enabled: False` in `_NATIVE_GAS_NETWORK_CATALOG` (app/bot.py). A network may only be enabled once it has all of:
chain-specific signing, fee estimation, broadcast, persistence, reconciliation/recovery, treasury readiness (balance + fee check before every purchase; insufficient funds stop new transfers; funding never auto-enables transfers), and a per-network Super Admin mainnet lock (locked by default), each covered by tests.

| Network | Existing today | Missing / blocker |
|---|---|---|
| zkSync Era | RPC entry in `gas_networks.py` (chain 324) | Fee model (gas per pubdata, `zks_estimateFee`) is not handled by the generic EVM path; no per-network lock/tests; needs live testnet validation. |
| Fantom Opera | none (not in registry; distinct from Sonic) | No chain 250 registry entry, reliable RPC choice (network is migrating to Sonic), lock or tests. |
| Sui | RPC probe, wallet validation | BCS transaction building/signing, gas-coin selection, dry-run fee estimation, digest reconciliation. No SDK in requirements. |
| Aptos | RPC probe, wallet validation | BCS raw-transaction signing, sequence numbers, gas simulation, hash reconciliation. No SDK. |
| NEAR | RPC probe, wallet validation | Borsh transaction signing, access-key nonce/block-hash handling, fee estimation, tx-status recovery. No SDK. |
| Injective | none | Cosmos-SDK protobuf signing with eth_secp256k1, account number/sequence, simulation fees. No SDK. |
| Cardano | none | UTXO selection, CBOR tx build, min-ADA and fee calc, Ed25519 signing, UTXO-aware recovery. No SDK. |
| Polkadot | none | SCALE extrinsic encoding, metadata/runtime version, existential deposit, fee query. No SDK. |
| Cosmos Hub | none | Protobuf SignDoc signing, account number/sequence, gas simulation, tx-hash recovery. No SDK. |

Probes and wallet validation do not count as transfer support. Each network needs a dedicated adapter (as in `app/gas_tron.py`) plus testnet verification before enabling.
