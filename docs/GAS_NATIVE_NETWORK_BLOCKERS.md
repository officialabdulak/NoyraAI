# Native Gas networks still Coming Soon

Status as of PR #428 (branch `feat/native-gas-network-readiness`). Live: EVM catalogue networks (including Sonic, S, chain 146), SOL, TON, TRON.

The networks below stay `enabled: False` in `_NATIVE_GAS_NETWORK_CATALOG` (app/bot.py). A network may only be enabled once it has all of:
chain-specific signing, fee estimation, broadcast, persistence, reconciliation/recovery, treasury readiness (balance + fee check before every purchase; insufficient funds stop new transfers; funding never auto-enables transfers), and a per-network Super Admin mainnet lock (locked by default), each covered by tests.

| Network | Existing today | Missing / blocker |
|---|---|---|
| zkSync Era | Stage 1 code (this branch): chain 324 / testnet 312 registry with separate `zksync:mainnet` / `zksync:testnet` encrypted wallets; fee quote from the supported `eth_estimateGas` + `eth_gasPrice` (Era's `eth_estimateGas` already includes pubdata cost; the deprecated `zks_estimateFee` is not used), 20% buffer; legacy (type 0, EIP-155) transaction signed with the quoted gas limit and gas price as a hard ceiling; fee and balance rechecked before signing, and the quote's fee must equal `gas_limit * max_fee_per_gas`; receipt must match the persisted hash and stay under the ceiling; signed transaction persisted before broadcast and rebroadcast byte-for-byte on reconciliation. Independent `GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED` lock (default False). The Super Admin toggle only enables after a read-only check: Mainnet mode, decryptable wallet equal to `GAS_ZKSYNC_MAINNET_EXPECTED_ADDRESS`, working encryption key, live RPC chain ID exactly 324, a confirmed-success chain 312 transaction recorded in `GAS_ZKSYNC_TESTNET_VALIDATION_TX` whose receipt hash matches and whose sender is the `zksync:testnet` Gas wallet, and balance >= `GAS_ZKSYNC_MIN_RESERVE_ETH` + `GAS_ZKSYNC_REPRESENTATIVE_TRANSFER_ETH` + a freshly estimated fee. No transaction is sent. Mocked unit tests cover each branch. | Stays Coming Soon (`enabled: False`). No funded non-production zkSync testnet wallet was available, so no testnet transfer (sign, broadcast, receipt, reconcile) has been executed and no end-to-end evidence exists. Read-only checks on 2026-12-19: `eth_chainId` returned 0x144 (Mainnet) and 0x138 (testnet); with a funded address `eth_estimateGas` and `zks_estimateFee` agreed (0x2b75f gas); an unfunded sender is rejected with `insufficient funds`. The docs mark EraVM as being retired in favour of ZKsync Atlas, so Era's long-term support must be rechecked before launch. Needs a funded `zksync:testnet` wallet, one verified testnet purchase recorded in `GAS_ZKSYNC_TESTNET_VALIDATION_TX`, and the settings above before the toggle can pass. |
| Fantom Opera (chain 250) | Not a rollout target and not in the catalogue or any transfer registry. Sonic (S, chain 146) is the live successor network and is a separate entry; it is never aliased, searched or routed as Fantom Opera, and no Opera RPC is remapped to Sonic. Tests assert both. | None planned. Docs (docs.fantom.foundation) say Opera migrated to Sonic in Dec 2024. On 2026-12-19 the public Opera RPCs answered chain ID 0xfa but their head block was stale. |
| Sui | RPC probe, wallet validation | BCS transaction building/signing, gas-coin selection, dry-run fee estimation, digest reconciliation. No SDK in requirements. |
| Aptos | RPC probe, wallet validation | BCS raw-transaction signing, sequence numbers, gas simulation, hash reconciliation. No SDK. |
| NEAR | RPC probe, wallet validation | Borsh transaction signing, access-key nonce/block-hash handling, fee estimation, tx-status recovery. No SDK. |
| Injective | none | Cosmos-SDK protobuf signing with eth_secp256k1, account number/sequence, simulation fees. No SDK. |
| Cardano | none | UTXO selection, CBOR tx build, min-ADA and fee calc, Ed25519 signing, UTXO-aware recovery. No SDK. |
| Polkadot | none | SCALE extrinsic encoding, metadata/runtime version, existential deposit, fee query. No SDK. |
| Cosmos Hub | none | Protobuf SignDoc signing, account number/sequence, gas simulation, tx-hash recovery. No SDK. |

Probes and wallet validation do not count as transfer support. Each network needs a dedicated adapter (as in `app/gas_tron.py`) plus testnet verification before enabling.

## Readiness and Super Admin unlock system (branch `feat/native-gas-all-network-readiness`)

Scope: exactly ZKSYNC, SUI, APTOS, INJ, NEAR, ADA, DOT, ATOM. No live network is read, gated or changed (`gas_readiness.classify` returns nothing for them; tests cover this).

- Every network x {testnet, mainnet} pair is **LOCKED by default**; unreadable state is also locked.
- State is one AES-GCM encrypted runtime setting (`GAS_NETWORK_READINESS_JSON`, Neon `noyra_runtime_config`, existing `secure_config` cipher). It holds lock flag, non-secret thresholds (minimum reserve, representative transfer, expected wallet address) and testnet validation evidence. No Railway variable is added. Private keys stay in the existing encrypted wallet settings; the module only derives public addresses and never logs secrets. Every change is recorded in `gas_network_readiness_audit` (created idempotently in `app/db.py` MIGRATIONS).
- Only a Super Admin can set config, record evidence, unlock or relock (Telegram: Gas Wallet Settings > Coming Soon Network Readiness). Unlock and Relock are separate actions, each behind a confirmation screen and a server-side confirmation phrase.
- Unlock runs fresh, read-only, fail-closed checks: adapter exists; config set; derived wallet equals expected address; RPC healthy; chain ID exact; balance >= minimum reserve + representative transfer + live fee estimate; validation evidence. Funding alone never unlocks. Unlock writes under a row lock and a revision check, so a concurrent relock or config change defeats a stale unlock.
- Testnet evidence must be a completed Noyra testnet purchase that is re-verified on-chain at record time and again at unlock: sender equals the testnet wallet, status success, at least 12 confirmations, the signed transaction was persisted before broadcast, the recorded network fee equals the on-chain fee, and the quote reached `completed` (reconciliation). Mainnet needs that testnet evidence plus a fresh read-only pass. Probes expose no sign or broadcast method; nothing in this module sends a transaction.
- Server-side guards: quote creation, confirmation (`begin_native_payment`, `reserve_purchase`, `reserve_paid_native_purchase`), broadcast persistence (`mark_purchase_broadcast`, rolled back on refusal), signing/broadcast and rebroadcast in the EVM adapter, and settlement. Status checks by saved hash are always allowed. A locked testnet pair admits only Super Admin validation purchases in testnet-only mode (that is how evidence is produced); a locked mainnet pair admits nothing.
- Balance protection: balance is re-read at quote time and immediately before signing. A shortfall below the reserve relocks the pair and refuses the new order. Orders already persisted keep reconciling by hash; orders reserved but never broadcast hit the existing refund path once (refund is idempotent), so no duplicate broadcast and no double refund.
- Settlement of an order whose transaction is already broadcast is still allowed after a relock, so funds are not stranded.
- The legacy `GAS_ZKSYNC_MAINNET_BROADCAST_ENABLED` lock stays and is layered: zkSync Mainnet needs both it and the new unlock.
- Unlocking never flips `enabled` in the public catalogue; all eight stay Coming Soon.

### Status of each network (no network is unlocked or enabled)

| Network | Status | Exact blocker |
|---|---|---|
| zkSync Era (testnet 312, mainnet 324) | Unlock possible in code | Locked. Needs a funded `zksync:testnet` wallet, config (reserve, representative transfer, expected address), one completed testnet purchase recorded as evidence, then Super Admin unlock per environment. No E2E testnet purchase has been run, because no funded testnet wallet exists; Era L1 batch finality is not checked (L2 confirmations only). |
| Sui | Unlock impossible | No transfer adapter (BCS build/sign, gas coins, dry-run, digest reconciliation). `gas_purchase_quotes.asset` CHECK also excludes SUI. |
| Aptos | Unlock impossible | No adapter (BCS signing, sequence numbers, simulation, hash reconciliation). Asset CHECK excludes APT. |
| Injective | Unlock impossible | No adapter, wallet storage or RPC probe (protobuf eth_secp256k1 signing, account number/sequence, simulation). |
| NEAR | Unlock impossible | No adapter (Borsh signing, access-key nonce, tx-status recovery). Asset CHECK excludes NEAR. |
| Cardano | Unlock impossible | No adapter, wallet storage or probe (UTXO selection, CBOR, min-ADA, Ed25519). |
| Polkadot | Unlock impossible | No adapter, wallet storage or probe (SCALE, metadata, existential deposit, fee query). |
| Cosmos Hub | Unlock impossible | No adapter, wallet storage or probe (protobuf SignDoc, account number/sequence, gas simulation). |

For the seven non-EVM networks the readiness probe is intentionally absent, so `evaluate` reports the blocker, `unlock` refuses, and every purchase stage refuses even if the state were hand-edited. Adding an adapter plus a `ChainProbe` in `app/gas_readiness.py` (and clearing `adapter_blocker`) is the only path to unlock, and each needs its own testnet verification.
