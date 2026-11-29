# pix colab workbook snapshot

Living snapshot of the `pixos colab` module for cross-device / cross-LLM review.
Regenerate with: `cp ~/pixos/cli/src/colab/{colab.py,colab_tui.py,test_colab.py,__init__.py} .`

- `colab.py` — runtime ops (up/down/mux/coder/creative/model/pull/status/auth/env) + HF preflight + per-account keyring isolation + staged second-account onboarding
- `colab_tui.py` — stdlib curses multi-account dashboard (bare `pixos colab`)
- `test_colab.py` — 37-test suite (stdlib + mocked keyring/HTTP, zero live calls)

Related (not vendored, lives in `cli/src/pix/pix`): `colab_check` /
`activate_colab` / `store_colab_token`, `oauth_blob_email`, blank-Enter
auto-detect TUI, `hf` bin registration.
Entry points: `cli/bin/colab`, `pixos colab` route in `SUBCOMMAND_TOOLS`.
