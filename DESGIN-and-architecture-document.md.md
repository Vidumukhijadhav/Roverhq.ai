# 100k Ephemeral CI/CD Runners on a Tight Budget

## 1. The idea in one minute

A CI runner runs one build and disappears. The brief asks for 100,000 of them at once, started in under 2 seconds, on cheap interruptible machines, running code from strangers, without letting one tenant poison another's build cache.

**Approach:** keep a pool of already-running cheap machines (AWS Spot instances). Each machine pulls jobs from a queue and starts one fresh, locked-down container per job. Starting a container on a machine that is already running takes a fraction of a second, so nothing has to boot per job. A small trusted control layer makes every security decision and holds every secret. The machines never do.

| Requirement | How it is met |
|---|---|
| Start in under 2 s | Machines and the build image are already running. A job is only "start a container" (about 0.14 s measured locally). |
| Isolated and unprivileged | One new container per job, never reused. It runs inside gVisor (a software kernel that sits between the job and the machine), as a non-root user, with no privileges and no cloud credentials. |
| 50x traffic spikes on Spot | A scaler reads the queue every 10 seconds and sets the machine count in one jump. Spare capacity covers the minutes new machines need to boot. Interrupted jobs move to another machine automatically. |
| Zero cache poisoning | Untrusted jobs can only write to their own private cache area. The trusted cache is write-once and can only be written by the control layer's signed links. |
| 100k runners, tight budget | Ten independent copies ("cells") of about 10k runners each. Spot machines cost about 0.35x On-Demand. |

---

## 2. Architecture

```mermaid
flowchart LR
    U["Git host<br/>(webhook)"] -->|"signed request"| API

    subgraph CP["TRUSTED: control layer (holds all secrets)"]
        API["API<br/>checks signature,<br/>decides trusted / untrusted,<br/>signs the job"]
        CTRL["Control<br/>gives each job to<br/>exactly one machine"]
        BRK["Cache broker<br/>issues cache links"]
        SCL["Scaler<br/>sizes the fleet"]
    end

    Q[("Job queue")]
    DB[("Job state<br/>DynamoDB")]
    S3[("Storage S3<br/>cache + results")]

    subgraph FLEET["Fleet of Spot machines (grows and shrinks)"]
        AG["Host agent"]
        JOB["Job container<br/>gVisor, non-root,<br/>no credentials"]
        AG -->|"start one per job"| JOB
    end

    API -->|"signed job"| Q
    Q -->|"machine pulls<br/>when it has a free slot"| AG
    AG <-->|"claim / heartbeat / finish"| CTRL
    CTRL --> DB
    AG <-->|"ask for cache link"| BRK
    BRK -.->|"time-limited, signed link"| S3
    AG <-->|"upload / download<br/>using that link only"| S3
    SCL -->|"reads queue depth,<br/>sets machine count"| FLEET
    Q -.-> SCL
```

**Three trust levels.** The control layer is trusted. The machine is partly trusted: it has no secrets and can only do a few things. The job container is assumed hostile. Each level trusts the one inside it less.

**What happens to one job**

1. The Git host sends a signed webhook. The API checks the signature and age, decides whether the build is **trusted** (not a fork, and a protected branch such as `main`) or **untrusted** (everything else), signs that decision into the job, and queues it.
2. A machine with a free slot pulls the job.
3. The machine asks the Control service for the job. Control hands each job to one machine only, and records it in a database.
4. The machine downloads the cache through a link from the Cache broker, starts one fresh container, and runs the build.
5. On success, the machine saves the cache (write-once) and uploads the log and result.
6. The machine tells Control it finished, deletes the queue message, and throws the container away.

---

## 3. How each requirement is met

### 3.1 Fast start (under 2 seconds)

The slow work (boot a machine, install Docker, pull the image) happens once per machine, ahead of time. A job only pays for receiving the message, claiming it, and starting a container.

- **Measured locally** (real Docker, simulated AWS): about **140 ms** median from submit to running, and 160 to 370 ms at the 95th percentile across runs. This used plain containers, not gVisor, so it is a best case. Live AWS timing was not measured.
- **The limit:** this holds only while a machine with a free slot exists. A brand-new machine needs 1 to 3 minutes to boot.

### 3.2 A 50x spike on Spot

- **Scaler.** Standard AWS autoscaling reacts in minutes. Ours reads the queue directly every 10 s and jumps to the needed size at once: `machines = (waiting + running jobs) x 1.25 + 4 spare slots, divided by slots per machine`. Scale-down is slow (10% per minute) so machines are not bought and dropped repeatedly.
- **Spare capacity covers the boot gap.** Free slots on running machines serve the first jobs while new machines start. How much spare capacity you keep is the cost versus speed dial.
- **Spot interruptions.** AWS gives a 2-minute warning. The machine stops taking jobs, finishes what it can within 90 s, and hands the rest back. If a machine dies without warning, its jobs reappear in the queue after at most 120 s and another machine takes them.
- **Spot risk is spread** across many instance types, with one always-on regular machine as a floor.

**The honest trade-off.** The repo's simulation (2,000 jobs jumping to 100,000, 10 minutes, new machine boots in 40 s):

| Spare capacity kept | Jobs started under 2 s | Slowest 1% wait | Spot cost of the run |
|---|---|---|---|
| 10% | 61% | 38 s | $165 |
| 100% | 89% | 32 s | $291 |
| 300% | 95% | 22 s | $578 |
| 1000% | 100% | 0.4 s | $1,576 |

So "every job under 2 s during a 50x jump" is possible but costs roughly ten times the idle spare capacity. We recommend picking the cheapest setting that meets the target for most jobs. Faster boot (a pre-built machine image, or stopped machines kept on standby) shifts the whole table in our favour. This is a model, not a load test.

### 3.3 Isolation of untrusted code

Every job container is started with these settings (they are checked by automated tests so they cannot weaken by accident):

| Protection | Effect |
|---|---|
| gVisor runtime | A software kernel sits between the job and the machine. Attacking the machine's kernel first requires breaking gVisor. |
| Non-root user, all Linux privileges dropped, no privilege escalation | Even "root-looking" tricks inside the job gain nothing. |
| Read-only filesystem, CPU / memory / process limits, no swap | Stops fork bombs and memory hogs. |
| No cloud credentials, no Docker socket | Nothing to steal; no control over the machine. |
| Network blocked to the AWS metadata service and the private network | A job cannot reach the machine's identity or other internal systems (blocked in three separate ways). Internet access stays open so builds can fetch packages. |
| Timeout, log cap, disk cap | Runaway jobs are killed. |
| Refuses to start without gVisor | Never silently falls back to a weaker container. |

Even if an attacker takes over a whole machine, they cannot create or change jobs (the signing key is only in the control layer), cannot read or write arbitrary cache files, and the machine's cloud permissions are minimal.

### 3.4 Zero cache poisoning

**Guarantee:** a job from an untrusted source can never cause files it wrote to be restored into a trusted build or into another tenant's build.

How, in layers (breaking the guarantee means defeating several of them):

1. **The server decides trust, never the caller.** A fork is untrusted, whatever it claims, and a request that omits the field is treated as untrusted. The tag is signed into the job and re-checked at every step.
2. **Separate cache areas.** Trusted jobs use `.../trusted/`. Untrusted jobs write only to `.../untrusted/<their own PR>/` and may read the trusted area but never write it. The tenant name is part of every path, so tenants cannot see each other.
3. **The path comes from the signed job**, not from the request, so a job cannot ask for a different path.
4. **Write-once.** An existing cache entry cannot be replaced (the storage service rejects it).
5. **Only the cache broker can write.** The storage bucket denies all cache writes except through links the broker signs. The machines have no direct storage access.
6. **Integrity check.** A checksum is verified before any cache is unpacked.
7. **Cache is handled outside the job container**, by the machine as a low-privilege user.

**Proof:** an automated attack suite runs the real API and broker code through 20 attacks (forged trust level, writing to the trusted path, overwriting, tampered or expired jobs, cross-tenant reads, path tricks, replayed or unsigned webhooks). **All 20 are blocked.** A second test repeats the main scenario with real containers: a fork writes a malicious cache, then the trusted build still restores the good one.

**What this does not cover:** a compromised trusted branch can poison the trusted cache (protect the branch), and untrusted jobs can read the trusted cache (never store secrets in it).

---

## 4. Reaching 100,000 runners

One copy of the system ("cell") is limited by AWS account quotas: Spot CPU quota, about 120,000 queued messages, and Lambda concurrency. So 100k is reached with about **10 independent cells of 10k runners each**. A failure or quota problem stays inside one cell.

Each tenant is assigned a cell when they sign up and is given that cell's webhook URL. (Routing cannot be done per request because the tenant name is inside the signed body.)

Estimated sizing (arithmetic from the defaults, not measured), using 16-CPU / 64 GB machines running 32 jobs each (2 jobs per CPU, because builds mostly wait on network and disk):

| | Total | Per cell |
|---|---|---|
| Concurrent runners | 100,000 | 10,000 |
| Machines | about 3,125 | about 313 |
| Spot CPU quota needed | about 50,000 | about 5,000 |
| Heartbeat calls (each job reports every 30 s) | about 3,300 / s | about 330 / s |

The first limit to hit is the Spot CPU quota, which needs a quota increase. The shipped limits are deliberately small to avoid surprise bills (`deploy.sh` caps the fleet at 10 machines by default, and the raw Terraform default is 2), so a 100k setup must raise them.

---

## 5. Cost

For the same 17,166 hours of build work in the simulation: On-Demand costs **$433**; Spot costs **$151 (0.35x)**. Interruptions affect about 0.3% of jobs and add about 0.2% extra compute, because interrupted jobs simply re-run.

Other savings: 2 jobs per CPU; no NAT gateway (about $32 per month each, plus data fees); slow scale-down; storage lifecycle rules (cache 14 days, results 30 days); a budget alarm. One cost not in the simulation: each machine has its own public IP address, about $0.005 per hour each (roughly 2% extra at this scale).

---

## 6. What happens when things go wrong

| Event | Result |
|---|---|
| Spot interruption warning | Machine stops taking work, finishes or hands back its jobs within 90 s. Another machine continues. |
| Machine dies suddenly | Its jobs reappear in the queue within 2 minutes and are picked up elsewhere. |
| A "frozen" machine wakes up after its job was reassigned | It is rejected. Control only accepts results from the machine that currently owns the job, so no job is ever recorded twice. |
| A job that always crashes | After 5 attempts it goes to a dead-letter queue and raises an alarm. |
| Job too long / fills the disk | Killed, result still reported. |
| Cache unavailable | Job continues without it. |
| New machine fails to set up | Replaced automatically after 5 minutes. |

---

## 7. Key design decisions

| Decision | Why |
|---|---|
| Machines **pull** from a queue (no central scheduler) | Nothing central to overload or fail; the queue already handles retries. |
| A pool of running machines, not a new machine per job | Booting per job takes tens of seconds. Starting a container takes a fraction of a second. |
| gVisor, not plain containers | Plain containers share the machine's kernel, which is too risky for strangers' code. |
| gVisor, not Firecracker microVMs | Firecracker is stronger but needs bare-metal or nested virtualisation. gVisor runs on ordinary instances. The design lets us swap it later. |
| Custom scaler reading the queue | Standard autoscaling reacts in minutes; this reacts in seconds. |
| Database lease for each job | The queue alone can deliver a job twice. A lease means exactly one owner. |
| Secrets only in the control layer | A hacked machine cannot forge or upgrade jobs. |

---

## 8. What is proven and what is not

**Run and passing** (re-run while preparing this document):

- 59 automated unit tests.
- 20 of 20 cache-poisoning attacks blocked.
- 16 of 16 checks in a local end-to-end test using real Docker: start speed, a 24-job burst, the sandbox seen from inside a job, cache poisoning through real containers, and recovery from a simulated Spot interruption.

**Not done** (needs a live AWS account and money):

- gVisor and boot time on real AWS machines, and a real Spot interruption.
- Any real load test. The 100k numbers are design arithmetic and simulation.

**Known gaps and next steps**

| Gap | Next step |
|---|---|
| The machine agent and Docker run as root on the machine (the job inside does not). | Rootless container runtime, or Firecracker with its own sandbox. |
| New machines take 1 to 3 minutes to boot. | Pre-built machine image; stopped machines on standby. |
| Only one cell is built. | Reusable cell module and tenant-to-cell directory. |
| The scaler assumes 8 jobs per machine, but real machines run 7 to 32. This over-provisions on big machines. | Fix machine size at large scale and set the assumption to match; later, weight machines by their real slots. |
| No fairness between tenants. | Per-tenant limits and priority queues. |
| Jobs can reach the open internet. | Egress proxy with allow-lists. |

---

## Glossary

- **Spot instance:** spare AWS machine, 60 to 70% cheaper, that AWS can take back with 2 minutes' notice.
- **gVisor:** a software layer that acts as the container's kernel, so a job's system calls never reach the real kernel directly.
- **Lease / fencing:** a time-limited claim on a job. Only the current holder can report its result.
- **Cell:** one complete, independent copy of the whole system.
- **Presigned link:** a time-limited storage URL that allows exactly one action on exactly one file.
- **Dead-letter queue:** where messages go after failing repeatedly, so they can be inspected.

Code: [api](../api/), [control](../control/), [broker](../broker/), [scaler](../scaler/), [host agent](../agent/), [infrastructure](../terraform/), [tests](../tests/), [demos](../demo/).
