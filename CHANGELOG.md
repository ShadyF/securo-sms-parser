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
