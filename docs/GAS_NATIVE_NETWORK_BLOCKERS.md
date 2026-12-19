# Native Gas networks still Coming Soon

Status as of PR #428 (branch `feat/native-gas-network-readiness`). Live: EVM catalogue networks, SOL, TON, TRON.

The networks below stay `enabled: False` in `_NATIVE_GAS_NETWORK_CATALOG` (app/bot.py). A network may only be enabled once it has all of:
chain-specific signing, fee estimation, broadcast, persistence, reconciliation/recovery, treasury readiness (balance + fee check before every purchase; insufficient funds stop new transfers; funding never auto-enables transfers), and a per-network Super Admin mainnet lock (locked by default), each covered by tests.

| Network | Existing today | Missing / blocker |
|---|---|---|
| zkSync Era | Stage 1 code (this branch): chain 324 / testnet 312 registry with separate `zksync:mainnet` / `zksync:testnet` encrypted wallets, `zks_estimateFee` pubdata-inclusive quoting (pubdata price capped at the 50,000 default), re-price before signing, independent `GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED` lock (default False), Super Admin wallet + lock controls, isolated test ledger for chain 312. | Stays Coming Soon: no funded zkSync testnet treasury wallet was available, so no testnet transfer (sign, broadcast, receipt, reconcile) has been executed. Only read-only `eth_chainId` / `zks_estimateFee` checks were run. Needs a funded `zksync:testnet` wallet and one verified testnet purchase before `enabled` is flipped. |
| Fantom Opera | Chain ID 250, deliberately not in the registry; Sonic is chain 146 (asset S) and is never reused. Tests lock this. | Stays Coming Soon. Official docs (docs.fantom.foundation) say Opera migrated to Sonic in Dec 2024 and list no testnet. On 2026-12-19 `rpcapi.fantom.network` and `rpc.fantom.network` answered chain ID 0xfa but the head block stayed at 124466411 (60+ s old and not advancing) while Sonic advanced each second; `rpc.ftm.tools` and `rpc.ankr.com/fantom` need API keys; `rpc.testnet.fantom.network` returned nothing. There is no reliable live RPC and no testnet, so no transfer path can be validated. |
| Sui | RPC probe, wallet validation | BCS transaction building/signing, gas-coin selection, dry-run fee estimation, digest reconciliation. No SDK in requirements. |
| Aptos | RPC probe, wallet validation | BCS raw-transaction signing, sequence numbers, gas simulation, hash reconciliation. No SDK. |
| NEAR | RPC probe, wallet validation | Borsh transaction signing, access-key nonce/block-hash handling, fee estimation, tx-status recovery. No SDK. |
| Injective | none | Cosmos-SDK protobuf signing with eth_secp256k1, account number/sequence, simulation fees. No SDK. |
| Cardano | none | UTXO selection, CBOR tx build, min-ADA and fee calc, Ed25519 signing, UTXO-aware recovery. No SDK. |
| Polkadot | none | SCALE extrinsic encoding, metadata/runtime version, existential deposit, fee query. No SDK. |
| Cosmos Hub | none | Protobuf SignDoc signing, account number/sequence, gas simulation, tx-hash recovery. No SDK. |

Probes and wallet validation do not count as transfer support. Each network needs a dedicated adapter (as in `app/gas_tron.py`) plus testnet verification before enabling.
