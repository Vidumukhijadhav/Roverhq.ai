# Guide: deploy it and test it

Follow this top to bottom. Deeper references: `DEPLOY.md` (settings), `DEMO.md` (presenting), `ARCHITECTURE.md` (design).

## 0. What you need

- An AWS account and an admin-level IAM user or SSO role.
- On your machine: AWS CLI v2, Terraform 1.10 or newer, Docker **running**, Python 3.
- Spot vCPU quota in the region (Service Quotas > EC2 > "All Standard Spot Instance Requests"). The default fleet needs up to 160 vCPUs at `MAX_HOSTS=10`; the test fleet needs 6.
- Apple-silicon Mac: nothing special. The image is built for x86 (`amd64`) and the script refuses to push anything else. If the build fails, enable Rosetta in Docker Desktop (Settings > General).

## 1. Set up your terminal

```bash
cd Roverhq.ai
export AWS_ACCESS_KEY_ID=...        # or: aws sso login
export AWS_SECRET_ACCESS_KEY=...
export AWS_REGION=us-east-1         # the scripts use this, not your CLI default
unset AWS_PROFILE                   # it would override the keys above
aws sts get-caller-identity         # must print your account
```
Never paste keys into chats or commit them. Rotate any key that was exposed.

## 2. Deploy

Pick one:

```bash
./deploy.sh                                   # default fleet: 4-16 vCPU hosts, up to 10
PROFILE=test ./deploy.sh                      # cheap fleet: t3.micro, up to 3 hosts
MAX_HOSTS=2 ./deploy.sh                       # any setting can be overridden
```
`PROFILE` only chooses fleet size. It is unrelated to AWS CLI profiles.

What happens, in order: preflight and unit tests, Terraform apply (type `yes`, or add `-y`), build and push the runner image (amd64), live smoke test. The first job waits 2 to 3 minutes for a host to boot.

**Success looks like:** `ALL CHECKS PASSED`, then the API URL, dashboard URL and the commands to read the webhook key.

If the smoke test times out, run `./scripts/diagnose.sh` (see section 6).

## 3. Set up the test shell

```bash
export AWS_PAGER=""
export CI_API_URL=$(terraform -chdir=terraform output -raw api_url)
export CI_BUCKET=$(terraform -chdir=terraform output -raw bucket)
export CI_WEBHOOK_SECRET=$(aws secretsmanager get-secret-value \
  --secret-id "$(terraform -chdir=terraform output -raw secret_arn)" \
  --query SecretString --output text | python3 -c 'import json,sys;print(json.load(sys.stdin)["webhook_secret"])')
alias sub='.venv/bin/python client/submit.py --wait'
```

## 4. Test the live stack

| # | Proves | Command | Pass if |
|---|---|---|---|
| 1 | The whole path works | `sub` | Result has `exit 0`; log shows a gVisor kernel, `uid=20000`, `IMDS-blocked` |
| 2 | Sandbox | `sub --script 'id; grep Cap /proc/1/status; touch /x \|\| echo read-only-root; env \| grep -i aws \|\| echo no-aws-creds; curl -m3 http://169.254.169.254/ \|\| echo metadata-blocked'` | Non-root, capabilities zero, read-only root, no AWS variables, metadata blocked |
| 3 | Failures are reported | `sub --script 'exit 7'` | Result shows exit 7 |
| 4 | Timeout is enforced | `sub --timeout 10 --script 'sleep 60'` | Killed after about 10 s |
| 5 | Bad requests refused | `curl -s -o /dev/null -w '%{http_code}\n' -X POST "$CI_API_URL" -d '{}'` | 401 |
| 6 | Trust tier | `sub --fork --pr 5` and `sub --ref refs/heads/main` | Fork is untrusted, main is trusted (`submitted ... 'tier'`) |
| 7 | Security, latency, cache poisoning | `.venv/bin/python scripts/smoke_test.py` | `ALL CHECKS PASSED` |
| 8 | 50x spike | `.venv/bin/python scripts/load_test.py --phases "warm:1:10,spike:10:10" --job-seconds 20` | All jobs finish; per-phase start latency printed. Scale up to `warm:2:30,spike:100:20,cool:2:30` only if `MAX_HOSTS` and quota allow |

Test 8: open the CloudWatch dashboard (printed by `deploy.sh`). You should see the backlog rise, hosts grow, and the backlog drain. On the test fleet (3 small hosts) a large spike drains slowly; that is expected.

### Resilience (optional)

- **Host crash:** `sub --script 'sleep 90' &`, then `aws ec2 terminate-instances --instance-ids <id>`. Another host finishes the job within about 2 minutes.
- **Spot interruption:** AWS Console > Fault Injection Service, action `aws:ec2:send-spot-instance-interruptions` on hosts named `ci-runner-host`. Jobs complete; no dead-letter messages.

### Look at a host

```bash
aws ssm start-session --target <instance-id>      # or the console: EC2 > Connect > Session Manager
```
Then, as root, run these **one at a time** (pasting a block into `sudo -i` swallows lines):
```bash
sudo -i
tail -20 /var/log/ci-bootstrap.log     # no "BOOTSTRAP FAILED"
systemctl status ci-agent --no-pager | head -8     # active (running)
docker images                          # runner image present
journalctl -u ci-agent -f              # watch a job get claimed and run
```

## 5. Test offline (no AWS)

```bash
make test      # unit tests + the 20 cache-poisoning attacks
make e2e       # real Docker end to end: latency, burst, sandbox, poisoning, Spot reclaim
make demo      # attacks + e2e + the 100k sizing and cost model
```

## 6. If something goes wrong

Run `./scripts/diagnose.sh` (read-only, prints no secrets). Common causes:

| Symptom | Cause | Fix |
|---|---|---|
| Smoke test times out, hosts keep being replaced | Host bootstrap failing | Look at `/var/log/ci-bootstrap.log`; paste the lines after `runsc version` |
| `exec format error` in the bootstrap log | Image is arm64 | Redeploy: the script now builds and checks for amd64 and uses a new tag |
| Queue has messages, no instances | Spot quota or capacity | Check Service Quotas; set `HOST_INSTANCE_TYPES` to more types; keep `ON_DEMAND_BASE_HOSTS=1` |
| `InvalidClientTokenId`, empty output, wrong account | Bad or stale keys in this terminal | Re-export keys; `aws sts get-caller-identity` |
| 401 from the API | Wrong webhook secret | Re-read it (section 3) |
| More machines than expected | Replacements of failing hosts | Fix the bootstrap failure; `MAX_HOSTS` is only a ceiling |
| A first job is slow | No warm host yet | Run `sub` once before measuring |

## 7. Clean up

```bash
./destroy.sh        # type 'destroy'; deletes cache and results; can take a few minutes while hosts drain
```
The Terraform state bucket is kept; delete it by hand when you no longer need it.
