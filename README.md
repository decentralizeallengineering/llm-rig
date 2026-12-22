![llm-rig](docs/banner.webp)

# llm-rig

**Local model servers at home, without the fights.** Virtual machines with GPU pass-through, and the tools around them: hand-off, bookings, queues, rollout, heat.

[![tests](https://img.shields.io/github/actions/workflow/status/decentralizeallengineering/llm-rig/tests.yml?label=tests&labelColor=000000)](https://github.com/decentralizeallengineering/llm-rig/actions) [![release](https://img.shields.io/github/v/release/decentralizeallengineering/llm-rig?color=f0dfae&labelColor=000000)](https://github.com/decentralizeallengineering/llm-rig/releases) [![python](https://img.shields.io/badge/python-3.9%2B-f0dfae?labelColor=000000)](https://github.com/decentralizeallengineering/llm-rig#readme) [![license](https://img.shields.io/badge/license-Apache--2.0-f0dfae?labelColor=000000)](LICENSE)

![A 16 GB graphics card booked by two jobs while two more wait in order of priority](docs/result.png)

## How it works

Keeping the model server in a VM isolates drivers and weights from the host, lets you pin CPUs, and makes a rig easy to rebuild.

The tools read all VM names, addresses, sizes and model files from one config file. No model is bundled or named.

## The rest of the rig

Each folder is a separate tool with its own README and tests. Take only what you need.

| folder | what it does |
|---|---|
| [`gpu-handoff`](gpu-handoff) | Move a GPU between a virtual machine and the host at runtime, no reboot; rolls back when a step fails. |
| [`vmlease`](vmlease) | Leases for virtual machines: take one for a time, a timer reclaims it. Never two machines on one GPU. |
| [`gsched`](gsched) | Book GPU minutes and memory by priority class; jobs queue when the card is busy. |
| [`jobq`](jobq) | One door for heavy jobs on several machines: slots, memory and time limits, a hold when it is hot. |
| [`modelstage`](modelstage) | Roll a model file out to hosts: checksum on the far side, health check, automatic rollback. |
| [`rigwatch`](rigwatch) | Temperature, memory and power guards, and a check for model servers that started without the GPU. Has its own simple `vm-lease` and `gpu-lease`; use `vmlease` and `gsched` when several people or agents share the machine. |
| [`nascare`](nascare) | Care for a small ZFS storage server: heat, spin-down, disk health, error growth. |
| [`corsair-fans`](corsair-fans) | Fans of a Corsair Commander Core that follow the CPU and GPU temperature. |

## Install

Needs `virsh`, `virt-install`, `qemu-img`, `genisoimage`, `setfacl`, `ssh`/`scp`, `curl` and Python 3.
Put `bin/` on your `PATH`, generate an ssh key pair at `~/llm-rig/key`, and place an Ubuntu-style cloud image at `~/llm-rig/img/base.img`.

## Configure

```
mkdir -p ~/.config/llm-rig
cp rig.conf.example ~/.config/llm-rig/rig.conf      # VMs, addresses, sizes, llama-server command lines
cp models.list.example ~/.config/llm-rig/models.list  # your own "URL filename" lines
```

Environment variables (`RIG_HOME`, `RIG_CONF`, `RIG_KEY`, `RIG_MODELS`, `RIG_DRIVER`, `RIG_MODEL_NAME`, ...) override the defaults; see the header of each script (`--help`).

## Example

```
fetch-models --llama cpu     # download your listed files and a llama.cpp build into ~/llm-rig/models
rig-up                       # create/start the VMs, copy files, install the llama-server service
rig-status                   # HTTP status of each endpoint
RIG_DRIVER=http://203.0.113.51:8001 qask "Say hello in five words."
rig-down
```

## Tools

- `rig-up`, `rig-down`, `rig-status`, `provision`: VM lifecycle and service install. GPU detach is refused while a host process holds the card.
- `fetch-models`: downloads files from a list you supply.
- `qask`, `tps.py`, `bench.py`: one-shot question, tokens/s check, and a small prompt/generation benchmark.
- `rig-queue`: file-based task queue where the model works through shell/read/write tools inside the VM only.
- `vm/gpuwait.sh`: waits at boot until the passed-through GPU is usable so the server does not fall back to CPU.

## Tests

`sh tests/smoke.sh` checks `--help` on every script and runs `qask` and `tps.py` against a local stub server.

## License

Apache-2.0, see `LICENSE` and `NOTICE`.
