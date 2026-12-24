![llm-rig](docs/banner.gif)

# llm-rig

Scripts that run llama.cpp model servers in libvirt virtual machines with GPU pass-through, and small tools for sharing the machine.

For one model on one desktop take [Ollama](https://ollama.com) or `llama-server` alone. Take this when the driver and the models must stay off the host, or when several people or agents share the cards.

Python 3.9+, Linux. No model is bundled or named. Apache-2.0.

## Example

This runs anywhere, without a graphics card: `gsched` books a pretend card of 16 GB.

```
git clone https://github.com/decentralizeallengineering/llm-rig && cd llm-rig && mkdir demo
printf '#!/bin/sh\necho "0, GPU-demo, Demo card, 16384"\n' > demo/smi && chmod +x demo/smi
echo 'DEFAULT_CLASS=2' > demo/gsched.conf
export GSCHED_DIR=$PWD/demo GSCHED_SMI=$PWD/demo/smi
gsched/bin/gsched book train --vram 10 --mins 30    # lease 1 active on gpu 0
gsched/bin/gsched book chat --vram 5 --mins 30      # lease 2 active on gpu 0
gsched/bin/gsched book big --vram 12 --mins 30      # queued 3
gsched/bin/gsched book mid --vram 8 --mins 30       # queued 4
gsched/bin/gsched release 1                         # job 4 starts, job 3 still waits
```

The number in the picture is this demo: 15 of 16 GB booked.

## Model servers

Needs `virsh`, `virt-install`, `qemu-img`, `genisoimage`, `setfacl`, `ssh`, `scp`, `curl` and Python 3. Put `bin/` on your `PATH`, make an ssh key pair at `~/llm-rig/key`, and place an Ubuntu-style cloud image at `~/llm-rig/img/base.img`.

```
mkdir -p ~/.config/llm-rig
cp rig.conf.example ~/.config/llm-rig/rig.conf        # VMs, addresses, sizes, server command lines
cp models.list.example ~/.config/llm-rig/models.list  # your own "URL filename" lines

fetch-models --llama cpu     # download your files and a llama.cpp build
rig-up                       # create and start the VMs, install the server
rig-status                   # HTTP status of each server
RIG_DRIVER=http://203.0.113.51:8001 qask "Say hello in five words."
rig-down
```

Also in `bin/`: `tps.py` and `bench.py` measure speed, and `rig-queue` lets the model work through a list of tasks with shell tools inside the VM only. `--help` says what each script does.

## The other tools

Each folder is a separate tool with its own README and tests. Take only what you need.

| Folder | What it does |
|---|---|
| [`gsched`](gsched) | Book GPU minutes and memory by priority class; jobs queue when the card is busy or hot, and pause while a person plays. |
| [`vmlease`](vmlease) | Leases for virtual machines: take one for a time, a timer reclaims it. Never two machines on one GPU. |
| [`jobq`](jobq) | One door for heavy jobs on several machines: slots, memory and time limits, a hold when it is hot. |
| [`gpu-handoff`](gpu-handoff) | Move a GPU between a virtual machine and the host, no reboot; rolls back when a step fails. |
| [`modelstage`](modelstage) | Roll a model file out to hosts: checksum on the far side, health check, automatic rollback. |
| [`rigwatch`](rigwatch) | Temperature, memory and power guards, and a check for model servers that started without the GPU. |
| [`nascare`](nascare) | Care for a small ZFS storage server: heat, spin-down, disk health, error growth. |
| [`corsair-fans`](corsair-fans) | Fans of a Corsair Commander Core that follow the CPU and GPU temperature. |

For a cluster with user accounts take [Slurm](https://slurm.schedmd.com); `gsched` and `jobq` are for a few machines without one.

## Limits

- The tests use stand-ins. They never start a VM, a model or a card, so try `rig-up` and `gpu-handoff` on a machine you can restart.

## Remove

`rig-down` stops the VMs. Delete each with `virsh -c qemu:///system undefine NAME`, for example `gpu0`. Then delete `~/llm-rig` (disks, models and the ssh key), `~/.config/llm-rig` and the clone.

A tool with a timer or service: first `systemctl --user disable --now NAME.timer`, then delete its unit files, its scripts and its folders under `~/.config` and `~/.local/state`. Remove `gsched`, `jobq` and `vmlease` only when nobody holds a booking: `gsched ls`, `jobq ls`, `vmlease ls`.

## Tests

`sh tests/smoke.sh` checks every script in `bin/` and runs `qask` and `tps.py` against a local stand-in server.

## License

Apache-2.0, see `LICENSE` and `NOTICE`.
