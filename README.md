# ocx

OCX routes ChatGPT, Claude, Qwen, and OpenAI-compatible models to Codex, Pi,
and Claude clients from one YAML file.

## Install

With [uv](https://docs.astral.sh/uv/) installed, run this on the machine where
your coding client runs:

```sh
uv tool install https://github.com/anhvth/ocx/archive/refs/heads/main.tar.gz
export PATH="$(uv tool dir --bin):$PATH"
ocx --version
```

The archive install works on workers whose Git lacks HTTPS support. If uv
reports an executable conflict and the existing commands belong to an older
OCX install, upgrade them in place:

```sh
uv tool install --force --refresh https://github.com/anhvth/ocx/archive/refs/heads/main.tar.gz
```

If a new shell cannot find OCX, add the directory printed by `uv tool dir --bin`
to your shell's PATH.

## Configure and run

Run `ocx` in a terminal to pick OpenAI (native), any discovered OCX model, or
`Refresh` / `Off` / `Status`. Picking a model when OCX is already running
switches it directly without restarting the router. Non-interactively, bare `ocx`
falls back to `start`.

```sh
ocx          # interactive model & mode chooser
ocx start    # configure all clients and restart the router
ocx status   # check live reachability and listed models
```

Sign in to Codex if you want ChatGPT models. For other providers, run `ocx init`
on a fresh install, then edit `~/.config/ocx/config.yaml`. Use the
[example config](examples/config.yaml) for provider URLs, API key files, and
model filters. If OCX reports an existing config, edit that file instead.

Start OCX on the remote host for a Codex session over SSH. The running router
re-discovers ChatGPT and provider models every 6 hours by default
(`refresh_interval_hours` in `config.yaml`, `0` to disable), updating routes and
Codex/Claude/Pi configs when new releases appear. Use `models: auto` or glob
patterns (`qwen4*`, `glm*`, `deepseek*`) in `models:` / `include:` to pick up
newer versions automatically. ChatGPT discovery uses the version of `codex` on
the router's PATH; reopen Codex if its picker still shows an older list.

Select a model in the Codex picker to set your default. Without an explicit
`model` in Codex's `config.toml`, Codex selects by catalog priority.

Open the [local dashboard](http://127.0.0.1:11111/) on the router host to see
models, Codex limits and token usage. Copy the API endpoint at the top or scroll
to the latest 100 responses. If a model is missing, check the provider
messages from `ocx start` and the router log in `~/.local/state/ocx/`.

Run `ocx swap` to toggle Codex between built-in OpenAI and OCX. Restart Desktop
and start a new thread. The router stays available for other clients. Switching
to OpenAI removes the custom catalog, any `openai_base_url` override and any
provider-prefixed startup model. The original values remain in the printed
config backup. Switching back regenerates OCX settings.

Run `ocx off` to stop the router and restore client settings. OCX restarts a
managed Codex app-server that predates the restored config. For an unmanaged
app-server, reconnect the client to reload its settings. Existing installs can
reuse the legacy config and state directories.

## Reference

- [Configuration example](examples/config.yaml)
- [Client setup and troubleshooting](skills/ocx/SKILL.md)
- [MIT license](LICENSE)
