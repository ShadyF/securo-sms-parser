# [1.9.0](https://github.com/ShadyF/securo-sms-parser/compare/v1.8.0...v1.9.0) (2026-12-26)


### Bug Fixes

* **inbox:** review fixes for no-account rows ([#40](https://github.com/ShadyF/securo-sms-parser/issues/40)) ([022cff6](https://github.com/ShadyF/securo-sms-parser/commit/022cff6c8e724a0bdc4978afcd1d2eaa4584a60f0b7b30b4d8fcd86512736d4f))
* **ledger:** review fixes for the per-ledger data model ([be2c242](https://github.com/ShadyF/securo-sms-parser/commit/be2c242749d4b6e1714b516732f70793b977f7cdf21c49f2c9f6f53bf8314600)), closes [#34](https://github.com/ShadyF/securo-sms-parser/issues/34)
* **llm:** playground save refuses an unreadable account list ([#43](https://github.com/ShadyF/securo-sms-parser/issues/43)) ([1e0af29](https://github.com/ShadyF/securo-sms-parser/commit/1e0af291500590ed11bd197bea8c6005c1ad14cf8536b825a2320c52ebb54829))
* **llm:** review fixes for active-ledger suggestions ([#43](https://github.com/ShadyF/securo-sms-parser/issues/43)) ([c7a8aa9](https://github.com/ShadyF/securo-sms-parser/commit/c7a8aa9fb21eb3c78bdae14fac62e025a5af32d016edccd1834a0760eeb9000b))
* **rules:** review fixes for the ledger grid ([#36](https://github.com/ShadyF/securo-sms-parser/issues/36)) ([8311b4d](https://github.com/ShadyF/securo-sms-parser/commit/8311b4de0a334ef3aa1ca552558e6d66f71710a0dcc850bb9ac09411a5c37141))
* **sms:** label Sure transfer legs on the ledger card; cover the plain Sure card ([#41](https://github.com/ShadyF/securo-sms-parser/issues/41)) ([87f4858](https://github.com/ShadyF/securo-sms-parser/commit/87f48581e429db63d29fbcfa683cdbcbddae47ec15392fdb2fd73379de5fd49e))
* **sms:** review fixes for manual and bulk writes ([#42](https://github.com/ShadyF/securo-sms-parser/issues/42)) ([3492617](https://github.com/ShadyF/securo-sms-parser/commit/3492617fe45a7b28bd6a0cbf64dc33e6530c5f921eadbda0be03b1c3a09d0239))
* **sms:** review fixes for the ledger table ([#41](https://github.com/ShadyF/securo-sms-parser/issues/41)) ([f8d6129](https://github.com/ShadyF/securo-sms-parser/commit/f8d6129a8da0a99d0c07f2e46b2eb9499cc10e18f0fa731b0b55aae5d95101d3))
* **sms:** review fixes for the stored category source ([#44](https://github.com/ShadyF/securo-sms-parser/issues/44)) ([1b01838](https://github.com/ShadyF/securo-sms-parser/commit/1b018383a09155f207ac99d12b267a34389cc3ae760bd22794aa1eb92a04d8cf))
* **sure:** keep a stored leg's account on retry; atomic episode mark ([#39](https://github.com/ShadyF/securo-sms-parser/issues/39)) ([6df307d](https://github.com/ShadyF/securo-sms-parser/commit/6df307df7b8daddc7b5bed47b4397692c3c3560368fec9c3ca2b712d452ec866))
* **sure:** review fixes for Sure failures and the auth episode ([#39](https://github.com/ShadyF/securo-sms-parser/issues/39)) ([5187451](https://github.com/ShadyF/securo-sms-parser/commit/51874510c5b33f00687c1c202f9e7f7cb2a3c12e147db4307bce284062b21d7a))
* **sure:** review fixes for the active ledger switch and Sure auto-write ([1059eea](https://github.com/ShadyF/securo-sms-parser/commit/1059eeaa8f19affd0379467d16061b275043216858e93bf4ed81da13ced2bde8)), closes [#38](https://github.com/ShadyF/securo-sms-parser/issues/38) [#37](https://github.com/ShadyF/securo-sms-parser/issues/37)
* **sure:** review fixes for the Sure client, lists and Ledgers table ([8f84955](https://github.com/ShadyF/securo-sms-parser/commit/8f849556b69e57a3fb6baa39c85747039caf1b42cfbd73f04c4835367691b68b)), closes [#35](https://github.com/ShadyF/securo-sms-parser/issues/35)
* **sure:** review fixes for the transfer legs ([#38](https://github.com/ShadyF/securo-sms-parser/issues/38)) ([7707151](https://github.com/ShadyF/securo-sms-parser/commit/7707151472c8e71ca03c81edb9816169bc350366ca9b700bc809904b5be3896e))


### Features

* **inbox:** per-rule no-account rows, one notification, save offer ([#40](https://github.com/ShadyF/securo-sms-parser/issues/40)) ([17c4b6c](https://github.com/ShadyF/securo-sms-parser/commit/17c4b6cb6e1f654d45ac4178ef71b4e1fbbb75530aec5bed835b1ef11a82409a))
* **ledger:** per-ledger data model and migration 0012 ([0a8e027](https://github.com/ShadyF/securo-sms-parser/commit/0a8e027543214f700cb8e2a65a167d908fb1d5a6a5b28214fc347d9728428a6e)), closes [#34](https://github.com/ShadyF/securo-sms-parser/issues/34)
* **llm:** a refused list fetch joins the active ledger's auth episode ([#43](https://github.com/ShadyF/securo-sms-parser/issues/43)) ([64b9d4a](https://github.com/ShadyF/securo-sms-parser/commit/64b9d4ab70cdc0eafe54efd435468377305e3aff18ddb3504e9c27cb3fd630ad))
* **llm:** suggestions and approval follow the active ledger ([#43](https://github.com/ShadyF/securo-sms-parser/issues/43)) ([85b55c6](https://github.com/ShadyF/securo-sms-parser/commit/85b55c6fb9b8518b300ea2939395c27a45386b28b631a9fb672740948ca44ccc))
* **rules:** ledger grid in the rule editor with per-ledger accounts ([#36](https://github.com/ShadyF/securo-sms-parser/issues/36)) ([561b4ff](https://github.com/ShadyF/securo-sms-parser/commit/561b4ff8d1d045087cc78e8a1017c9aabc496a793530e0dddd4711bd4b7b7345))
* **settings:** Ledgers table with keys, list sizes and a read-only Sure key flag ([cebb90a](https://github.com/ShadyF/securo-sms-parser/commit/cebb90afe07be5ece354b62a6fbfe206603f3dc21cfcfd28e8078aad242a531f)), closes [#35](https://github.com/ShadyF/securo-sms-parser/issues/35)
* **sms:** ledger table with per-ledger status filters and inline row detail ([#41](https://github.com/ShadyF/securo-sms-parser/issues/41)) ([b2351af](https://github.com/ShadyF/securo-sms-parser/commit/b2351af079918a33046067d8401648dca1d98205d601e352251c23455d7f25df))
* **sms:** manual and bulk writes from the SMS list ([#42](https://github.com/ShadyF/securo-sms-parser/issues/42)) ([b115813](https://github.com/ShadyF/securo-sms-parser/commit/b115813317040e9280a4a25b7b34d4096a635b1c0bb8c4dd5c6d87d9236e6a13)), closes [#27](https://github.com/ShadyF/securo-sms-parser/issues/27)
* **sms:** store the category source on each write ([#44](https://github.com/ShadyF/securo-sms-parser/issues/44)) ([1351a59](https://github.com/ShadyF/securo-sms-parser/commit/1351a59aedfa2ca13a93a988e3b53128c3dd804254cf75f6759ea1a3d6c6da3c))
* **sure:** active ledger switch in Settings and Sure auto-write ([69b70f8](https://github.com/ShadyF/securo-sms-parser/commit/69b70f8a10f7eda292e58235248bbe15569a76e3ef4f032580c092f99f2f92e2)), closes [#37](https://github.com/ShadyF/securo-sms-parser/issues/37)
* **sure:** per-ledger auth episode and Sure error classes ([#39](https://github.com/ShadyF/securo-sms-parser/issues/39)) ([ec5033b](https://github.com/ShadyF/securo-sms-parser/commit/ec5033b1390d64e3b0bb70a3578ef05c0efb39f29d8c868ca7981e42ed426c0b))
* **sure:** Sure client with paginated, cached lists behind the ledger seam ([0a5d49b](https://github.com/ShadyF/securo-sms-parser/commit/0a5d49b0d942abc7891ab29a400feb6591645dca02d2216a1ad946c2cb5306bb)), closes [#35](https://github.com/ShadyF/securo-sms-parser/issues/35)
* **sure:** transfer rules write two mirrored Sure legs ([#38](https://github.com/ShadyF/securo-sms-parser/issues/38)) ([c88b4d8](https://github.com/ShadyF/securo-sms-parser/commit/c88b4d86e370b4843b0509b3f379fc7a11364762bd3c13abbffed1e0e2bee0b0))

# [1.8.0](https://github.com/ShadyF/securo-sms-parser/compare/v1.7.0...v1.8.0) (2026-12-23)


### Features

* **llm:** per-provider thinking env vars, remove Securo LLM provider ([cc36119](https://github.com/ShadyF/securo-sms-parser/commit/cc361199f0bb1d7a8765e540b8c6ca7a7500ca89bd88e2ee3381979cc83b31d2))

# [1.7.0](https://github.com/ShadyF/securo-sms-parser/compare/v1.6.2...v1.7.0) (2026-12-23)


### Features

* **sms:** add copy button for original SMS ([2e7fc5a](https://github.com/ShadyF/securo-sms-parser/commit/2e7fc5a52dc0420f60e7c45f65274f4b440e66ec1e75565add9718eadc7351f6))

## [1.6.2](https://github.com/ShadyF/securo-sms-parser/compare/v1.6.1...v1.6.2) (2026-12-23)


### Bug Fixes

* **worker:** run rq with scheduler so delayed retries actually run ([1ebce39](https://github.com/ShadyF/securo-sms-parser/commit/1ebce398388a2a8a5a2313d1232cfaaeef055ae4b179152c417099274157ee65))

## [1.6.1](https://github.com/ShadyF/securo-sms-parser/compare/v1.6.0...v1.6.1) (2026-12-20)


### Bug Fixes

* **categorize:** switch off also disables payee memory ([d081341](https://github.com/ShadyF/securo-sms-parser/commit/d08134134edd88cdb79ba483c1c6a9aa06a8f39bfef7e63154a680c5c718f4bd))

# [1.6.0](https://github.com/ShadyF/securo-sms-parser/compare/v1.5.0...v1.6.0) (2026-12-19)


### Features

* **settings:** switch to turn LLM categorization on and off ([c85ae76](https://github.com/ShadyF/securo-sms-parser/commit/c85ae76af73f18acd0f66854618ece7699862af8e407d833a032ef73124feb58))

# [1.5.0](https://github.com/ShadyF/securo-sms-parser/compare/v1.4.0...v1.5.0) (2026-12-19)


### Features

* category per SMS from payee memory or the LLM, and transfer rules ([c130935](https://github.com/ShadyF/securo-sms-parser/commit/c1309359675f7204139d8fbd6313d24fc80aadfc8b50d0682a8fc4fd9a4cadb9)), closes [#21](https://github.com/ShadyF/securo-sms-parser/issues/21)

# [1.4.0](https://github.com/ShadyF/securo-sms-parser/compare/v1.3.0...v1.4.0) (2026-12-19)


### Bug Fixes

* **web:** make browsers revalidate static assets so new CSS loads ([ee72c8b](https://github.com/ShadyF/securo-sms-parser/commit/ee72c8bb0de635381d2daaccce82c67b32e205e8fb3e7e05beb69700ee9f68d1))


### Features

* **inbox:** receipt-first unparsed SMS pane with readable LLM output ([24a3de6](https://github.com/ShadyF/securo-sms-parser/commit/24a3de6e319ee47e4517db7e44a4c4a91e637b892c6f4a0a9492b9f45a19abf0))

# [1.3.0](https://github.com/ShadyF/securo-sms-parser/compare/v1.2.2...v1.3.0) (2026-12-19)


### Features

* **inbox:** show the SMS text in unparsed rows; dismiss them on hover ([bc22e13](https://github.com/ShadyF/securo-sms-parser/commit/bc22e13145979ffbfd4434c57aba58023d6ae592b7da56e6928ff0b6b29c31e9))

## [1.2.2](https://github.com/ShadyF/securo-sms-parser/compare/v1.2.1...v1.2.2) (2026-12-19)


### Bug Fixes

* **inbox:** keep CSS on reload; add a favicon ([a7a27f1](https://github.com/ShadyF/securo-sms-parser/commit/a7a27f19f96b37947d5972b6945d2296c0e22c5e9d86214ab1af7f4c5ca0ad5e))

## [1.2.1](https://github.com/ShadyF/securo-sms-parser/compare/v1.2.0...v1.2.1) (2026-12-19)


### Bug Fixes

* **inbox:** show transaction dates as 16 Jun 2026, like the SMS receipt ([95bf0fa](https://github.com/ShadyF/securo-sms-parser/commit/95bf0fa1cf097f3a13558768a186878b653ec5749eab15d2f9455bd7fa36beec))

# [1.2.0](https://github.com/ShadyF/securo-sms-parser/compare/v1.1.0...v1.2.0) (2026-12-19)


### Bug Fixes

* **rules:** move the sender highlight when a sender is picked ([4fb60b1](https://github.com/ShadyF/securo-sms-parser/commit/4fb60b140c4be876177c4f3d6c932ad83cace5213a46ae09242a8cc9fee8a2d8))


### Features

* **playground:** two-column workbench; re-test when the account changes ([da9e66e](https://github.com/ShadyF/securo-sms-parser/commit/da9e66eed3effd42206a95abfe4ee28ab6cc201260d532d2f3af24c3c3285a77))
* **ui:** receipt-first SMS detail and suggestion review; group the inbox queue ([35fa007](https://github.com/ShadyF/securo-sms-parser/commit/35fa0075bfa95772a8e564402d570758567e616e8dc11a5026b53a484edf977f))

# [1.1.0](https://github.com/ShadyF/securo-sms-parser/compare/v1.0.0...v1.1.0) (2026-12-19)


### Features

* ask the LLM again when a proposed regex misses its SMS ([fd92d01](https://github.com/ShadyF/securo-sms-parser/commit/fd92d018c25b662d5daf8163805bbe063f6282ecc043ee33a5716a67a7fbfeb8))

# 1.0.0 (2026-12-19)


### Bug Fixes

* make the Inflow/Outflow highlight follow the checked radio ([666781c](https://github.com/ShadyF/securo-sms-parser/commit/666781ceb93300bc841d1443bbd814de1035de39f24b81e6260207b4ad9e002d))
* review fixes, architecture deepening and package layout ([f9a3f30](https://github.com/ShadyF/securo-sms-parser/commit/f9a3f304f90895664799116c2473c441a3872d88a68ced13ca686b74c1755a2b))


### Features

* settings page ([#20](https://github.com/ShadyF/securo-sms-parser/issues/20)) ([eecbbe0](https://github.com/ShadyF/securo-sms-parser/commit/eecbbe0728155e15e0bd2900f06d47187c3fb76d2ee4e8db71902b29db37e963))
