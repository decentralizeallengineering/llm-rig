# Changelog

## 2026-12-23

`rigwatch` no longer has leases of its own. The old commands forward for one release and say what replaced them. End the leases you hold with `gpu-lease` before you update, and install `gsched` and `vmlease` too.

- `gpu-lease` is now `gsched`. `gsched` learned what `gpu-lease` caught: no booking on a card above 75 C or without enough free memory, a job stopped on a card that stays at 83 C, and `play` and `unplay` for a person at the machine.
- Settings of `gpu-lease` that moved: `GPU_LEASE_MAX_TAKE_C` and `GPU_LEASE_KILL_C` to `GSCHED_MAX_TAKE_C` and `GSCHED_KILL_C`, `GPU_LEASE_PLAY_GPUS` and `GPU_LEASE_PLAY_UNIT` to `PLAY_GPUS` and `PLAY_UNIT` in `gsched.conf`. Gone: `GPU_LEASE_PLAYERS` and `GPU_LEASE_DEBUG_ROLES`.
- Two differences: `gsched` lets jobs share a card when their memory fits, and it takes the first card that fits, not the coolest. `--vram 0` still takes the whole card.
- `vm-lease` is now `vmlease take`, which also starts the VM. For a VM that `vmlease` does not manage, `vm-lease` still sets its old lease and says so.
- `vmlease` can refuse to start a VM when RAM is short: `min_free_ram_gb` in its config, off by default.
- `vm-reaper` leaves every VM with a live `vmlease` lease alone. Before, it stopped them. If it cannot read the lease file, it stops nothing.
- `gsched run` on a busy card no longer leaves a booking that later held the card with no job in it.
