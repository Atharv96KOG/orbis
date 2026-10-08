# Grading Vidur on a real A100 using only AWS EC2

A step-by-step runbook for the canary (Stage 7) when AWS EC2 is the only GPU you can use. The goal: serve `llama-3-8b` on a real
A100 with vLLM, send it traffic that steps through several load levels, and let Orbis grade Vidur's predictions against what the
GPU actually did.

> **Prices, instance names, quota codes and AMI names below are from memory and change. Check each against the AWS console or
> pricing page for your region before you spend anything.** The numbers are for planning, not a quote.

## 0. What this costs and how long it takes

| | |
|---|---|
| Instance | `p4de.24xlarge` (8x A100 80 GB), or `p4d.24xlarge` (8x A100 40 GB) |
| Why so big | AWS has no single-A100 instance; you rent all 8 GPUs and use one |
| Price | roughly $33-41 per hour on demand (the whole instance bills) |
| Test length | about 3 h 45 min of traffic (see section 3), plus setup |
| Total, planning figure | about **$130-190** including setup and teardown. Spot can be much cheaper but an interruption wastes the run |

Prefer **`p4de` (80 GB)**: Vidur models an A100 as 80 GB, and on a 40 GB card the KV cache is smaller, which can make the real
server look worse at high load for a reason that isn't Vidur's error. If you can only get `p4d`, go ahead and write that down in
your notes; it is a known difference, not a failure.

## 1. Before you launch anything (do these first, they take longest)

1. **Request GPU quota.** New accounts have zero "Running On-Demand P instances" vCPU quota, and a `p4d`/`p4de` needs 96 vCPUs.
   Service Quotas -> Amazon EC2 -> "Running On-Demand P instances" -> request 96 (the quota code is `L-417A185B`; confirm it in the
   console). This can take hours to days. Choose the region first: `p4de` is offered in few regions (commonly `us-east-1` and
   `us-west-2`), and capacity there is not guaranteed.
2. **Get access to the model.** `meta-llama/Meta-Llama-3-8B-Instruct` is gated on Hugging Face: request access with the account you
   will use, and create a read token.
3. **Set a budget alarm** (AWS Budgets) at, say, $200, so a forgotten instance can't run for days.
4. **Run Orbis locally** through Stages 1-6 for `llama-3-8b` on an **A100-80GB, bf16, 1 GPU per replica** (phase 5's GPU form), then
   Simulated. Run Canaried once with no measurements to get the manifest, so you can see what to serve.

## 2. Choose the load levels

The canary grades Vidur at each load level it saw and holds alternate levels out whole, so the test must visit **at least two, and
preferably four, clearly different rates**. Spread them up to about 80% of what the GPU really sustains, where Vidur's error is
known to grow. Don't go past capacity: a queue that never drains tells you the GPU was overloaded, not how good Vidur is.

If you don't know the real capacity, find the knee with a short probe on the instance (section 5, step 7): replay 2-3 minutes each
at increasing rates and note where TTFT p90 climbs well above its low-load value. Take the four rates at roughly 25%, 50%, 65%
and 80% of that. For the examples below we use 1, 2, 3 and 4 requests/s.

## 3. Make the trace (on your laptop)

```bash
python -m orbis.canary.make_trace \
    --orbis-url http://127.0.0.1:8008 --project <PROJECT_ID> \
    --rates 1,2,3,4 --minutes-per-level 55 --window-s 300 \
    --max-total 7000 --out trace.csv
```

`--orbis-url/--project` take the request sizes from the registered plan; or pass `--input-median/--input-sigma/--output-median/
--output-sigma` yourself. `--max-total` keeps prefill + decode inside the model's context.

It prints something like:

```
wrote 33419 requests to trace.csv: 225.0 minutes (1 warm-up window, then 4 levels)
  1 req/s for 55 min: 3260 requests, 11 windows of ~300 requests
  ...
held-out windows: about 22 (T2 needs 20) -> enough
replay it with:  --drop-first 263 --align-s 300   (and run Canaried with window_s=300)
```

**Read its verdict.** If it says NOT enough, it names why (too few windows per level, rates too close for the window length, a rate
too low to fill a window with 50 requests). Fix the plan before you pay for the GPU. Keep the two flags it prints.

Why these numbers: a canary window is one comparison; T2 needs at least 20 held-out ones, and alternate load levels are the
held-out ones, so 4 levels x 11 windows gives 22. Shorter windows need less time but make each p90 noisier (a window needs at
least 50 successful requests).

## 4. Launch the instance

Console is easiest. If you use the CLI (verify every value):

```bash
# a recent Deep Learning AMI with NVIDIA drivers (check the name in the console; it changes)
AMI=$(aws ec2 describe-images --region us-east-1 --owners amazon \
  --filters "Name=name,Values=Deep Learning OSS Nvidia Driver AMI GPU PyTorch*Ubuntu 22.04*" \
  --query 'sort_by(Images,&CreationDate)[-1].ImageId' --output text)

aws ec2 run-instances --region us-east-1 --instance-type p4de.24xlarge --image-id "$AMI" \
  --key-name <YOUR_KEY> --security-group-ids <SG_ALLOWING_SSH_FROM_YOUR_IP_ONLY> \
  --block-device-mappings 'DeviceName=/dev/sda1,Ebs={VolumeSize=200,VolumeType=gp3}' \
  --metadata-options HttpTokens=required \
  --instance-initiated-shutdown-behavior terminate \
  --tag-specifications 'ResourceType=instance,Tags=[{Key=purpose,Value=orbis-canary}]'
```

- One availability zone, SSH open **only to your IP**, 200 GB disk (the model and its cache).
- `terminate` on shutdown means a shutdown ends the billing, but **also deletes the disk**: copy your results off first.

Then SSH in and, as a dead-man's switch against a forgotten instance:

```bash
sudo shutdown -h +330     # stops the run (and, with terminate behaviour, the billing) after 5.5 hours whatever happens
```

## 5. On the instance

1. **Check the GPUs:** `nvidia-smi` should list 8x A100. Note the driver and CUDA versions.
2. **Install vLLM** in a fresh virtual environment and record the version (`pip show vllm`):
   ```bash
   python3 -m venv ~/vllm && . ~/vllm/bin/activate && pip install vllm huggingface_hub
   huggingface-cli login            # the read token
   ```
3. **Start the server on ONE GPU**, using the exact command from the Canary page's manifest, with `CUDA_VISIBLE_DEVICES=0`:
   ```bash
   tmux new -s vllm
   CUDA_VISIBLE_DEVICES=0 vllm serve meta-llama/Meta-Llama-3-8B-Instruct --tensor-parallel-size 1 --dtype bfloat16 \
       --gpu-memory-utilization 0.9 --max-num-seqs <from the manifest> --max-model-len <from the manifest> --port 8000
   ```
   Wait for "Application startup complete", then `curl localhost:8000/v1/models`. Write down every flag: they are part of the result.
4. **Copy the two files over** (from your laptop). `replay.py` is standard library only, so nothing else is needed:
   ```bash
   scp orbis/canary/replay.py trace.csv ubuntu@<INSTANCE_IP>:~/
   ```
5. **Run the replay on the same box** (`localhost`), so network time doesn't pollute TTFT, in a second tmux window:
   ```bash
   python3 replay.py --trace trace.csv --base-url http://localhost:8000 \
       --model meta-llama/Meta-Llama-3-8B-Instruct --out canary_requests.jsonl \
       --drop-first 263 --align-s 300 --concurrency 512
   ```
   (use the `--drop-first` your trace printed). It waits for the next 5-minute boundary, sends the warm-up (not written), then each
   level at its own arrival times. It prints progress; the run takes about 3 h 45 min. If a rate is too high, you will see error
   rows and TTFT blowing up at that level: that is capacity information, keep the file.
6. **Watch it** with `nvidia-smi dmon` and `curl -s localhost:8000/metrics | grep num_requests_waiting` (a growing queue means that
   level is over capacity).
7. *(Optional probe, before the real run)* to find the knee, make a short trace with `make_trace --rates 2,4,6,8,10
   --minutes-per-level 3 --window-s 60`, replay it, and look at where TTFT p90 jumps. Throw it away and make the real trace.

## 6. Bring the results home and stop paying

```bash
scp ubuntu@<INSTANCE_IP>:~/canary_requests.jsonl .
aws ec2 terminate-instances --region us-east-1 --instance-ids <ID>
aws ec2 describe-instances --region us-east-1 --instance-ids <ID> --query 'Reservations[].Instances[].State.Name'   # "terminated"
```

Also save, in a notes file next to the result: instance type and region, GPU count used (1), driver and CUDA, vLLM version, the exact
`vllm serve` flags, the model revision, the trace's seed and command, and the Orbis commit. Without those the comparison can't be
reproduced.

## 7. Grade it in Orbis

1. Phase 7 -> Evidence: upload `canary_requests.jsonl` as **Canary requests**. (A bill file is optional: it only affects the saving,
   which needs at least 7 daily bill periods for a floor.)
2. In the **Window length** box on the Canary phase, enter **300** (the same `--align-s` / `window_s` the trace used), and click
   "Run with this window".
3. Read **Predicted against measured** and **Predicted -> measured, by load**:
   - the table shows Vidur's p90 next to the real p90 at each load level, and which levels were held out
   - **T2** means the prediction held on levels it wasn't calibrated on (at least 20 held-out windows, coverage not significantly
     below 90%, error at most 15%)
   - **T1 with reasons is a real result, not a failure**: it is a measured error bar for Vidur on this hardware. Typical reasons
     are error above 15% or too few held-out windows (run longer)

## 8. If something goes wrong

| Symptom | Likely cause |
|---|---|
| `VcpuLimitExceeded` / instance won't launch | the quota in section 1 hasn't been granted for that region |
| `InsufficientInstanceCapacity` | no `p4de` capacity there: try another AZ or region, or `p4d` |
| vLLM can't download the model | the Hugging Face account hasn't been granted the gated model, or the token is wrong |
| CUDA out of memory | the manifest's `--max-num-seqs`/`--max-model-len` too high for the card (the 40 GB `p4d`), lower them and note it |
| Many error rows at the top level | that rate is over capacity: use lower rates next time, keep this file |
| "windows ... too sparse and dropped" | a rate gives under 50 successful requests per window: raise it or lengthen the window |
| Fewer than 20 held-out pairs | the run was too short or had too few levels: the trace helper's verdict warns about this |
| T2 not earned though errors look small | coverage test: with two metrics it rejects genuinely well-calibrated data about 13% of the time; run longer or rerun |

## 9. Known differences that are part of the result

Vidur does not model CUDA graphs or prefix caching, and its default scheduler settings are not vLLM's; request arrivals in Vidur
are Poisson at each load level's mean. The canary measures real vLLM defaults against that, which is the point. If you want to see
how much CUDA graphs alone matter, repeat the run with `--enforce-eager` and compare the two results.
