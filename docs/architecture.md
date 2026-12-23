# Architecture (text version)

Open `docs/architecture.html` for the full diagram. This Mermaid version renders on GitHub.

```mermaid
flowchart TB
  G[Git host] -->|HMAC POST| AG[API Gateway] --> A[API Lambda<br/>verify, tier, sign]
  A --> D[(DynamoDB<br/>replay guard, job leases)]
  A -->|signed job| Q[[SQS + DLQ]]
  Q -->|queue depth, every 10 s| SC[Scaler Lambda] -->|set desired hosts| ASG
  subgraph VPC[Dedicated VPC, no inbound]
    subgraph ASG[Auto Scaling group: EC2 Spot hosts]
      H[Host agent root] -->|docker run, gVisor| J[Job container<br/>uid 20000, no creds]
    end
  end
  Q -->|long poll| H
  H -->|invoke, signed envelope| C[Control Lambda<br/>lease, results]
  H -->|invoke, signed envelope| B[Cache broker Lambda]
  B -->|presigned URL| S[(S3: trusted/, untrusted/scope/, results/)]
  H -.presigned GET/PUT.-> S
```

On a Spot notice or scale-in the agent stops pulling, finishes or releases its jobs, and another host
takes them over with `attempt + 1`; the previous lease holder is fenced out by the control Lambda.
