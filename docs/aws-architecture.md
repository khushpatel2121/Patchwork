# Patchwork on AWS

## 1. What runs where

```
You (internet)
   │  HTTP :80
   ▼
Load balancer  (public subnets, 2 availability zones)
   │  :8000
   ▼
API (ECS Fargate) ───► RDS Postgres
   │                └─► S3 (uploaded repos, patches)
   │
Worker (ECS Fargate) ─► RDS, S3, Groq (internet)

Migrate: one-off ECS task, runs `alembic upgrade head` before each deploy
ECR: stores the Docker image
Secrets Manager: stores secrets; ECS gives each service only its own
CloudWatch Logs: output from every container
```

| Locally (Docker) | On AWS |
|---|---|
| api container | API on ECS Fargate |
| worker container | Worker on ECS Fargate |
| migrate container | One-off ECS task |
| db container | RDS |
| storage volume | S3 |
| .env file | Secrets Manager |
| docker compose logs | CloudWatch Logs |
| localhost:8000 | Load balancer |

## 2. Who can talk to whom (security groups)

| Security group | Allows in | From | Why |
|---|---|---|---|
| Load balancer | Port 80 | Anywhere | The front door: users reach Patchwork from anywhere |
| API | Port 8000 | Load balancer only | Nobody can skip the load balancer |
| Worker | Nothing | Nobody | It only reaches out, so it has no attack surface |
| RDS | Port 5432 | API and worker only | Only the services that use the database can connect |

Each layer trusts only the one in front of it. Outgoing traffic is allowed by default,
which is how the worker reaches the database, S3 and Groq.

The API can't tell browsers from scripts, so it treats every request as untrusted:
authentication (JWT), input validation, and ownership checks protect it.

## 3. Which secrets each service gets

| Service | Secrets | Why |
|---|---|---|
| API | Database URL, JWT secret | Reads/writes data; signs and checks login tokens |
| Worker | Database URL, Groq API key | Claims runs and records steps; asks the model for fixes |
| Migrate | Database URL | Only changes the schema |

Least privilege: the worker never handles logins, so it never gets the JWT secret.
The API never calls the model, so it never gets the Groq key. If one service is
compromised, it leaks only its own secrets.

## 4. Decisions

- **Storage moves to S3:** on AWS, the API and worker run on separate machines with no
  shared disk. `LocalStorage` gets an `S3Storage` twin with the same `save` and `load`.
- **The AWS worker uses Groq:** Ollama on my Mac isn't reachable from AWS. Groq uses the
  same OpenAI-compatible API, so it's a settings change. Replaced by my own model on
  Modal in Phase 3.
- **ARM64 images:** my Mac builds ARM64, and Fargate supports ARM (Graviton), which is
  also cheaper. What I test locally is exactly what runs on AWS.
- **No NAT gateway while learning:** the API and worker run in public subnets with public
  IPs so they can reach ECR, S3 and Groq, while their security groups still block all
  unneeded inbound traffic. This avoids the NAT gateway's always-on hourly cost. In
  production, they'd run in private subnets with a NAT gateway (or VPC endpoints), so
  they'd have no public IPs at all.

## 5. Cost rules

- This account is on the legacy free tier with no credits, so all usage is billed.
- Every Terraform session ends with `terraform destroy`. Costs come from how long
  resources run, not from creating them.
- A monthly budget with alerts at 50%, 100%, and 100% forecasted is the safety net
  for anything left running.
- RDS data is disposable: Alembic recreates the schema, and the demo script
  recreates test data.

## 6. Open items (to handle in Sessions 5–6)

### Code
- **Worker without the JWT secret:** `Settings` in `app/config.py` currently requires
  `jwt_secret`, so a worker started without it crashes (and ECS restarts it in a loop).
  Make it optional in `Settings` and have the API refuse to start without it, with a
  test. Do this in Session 6 alongside `S3Storage`. Migrate is already fine: it reads
  only `DATABASE_URL`.

### IAM: two different roles
- **Task role** (used by our code): lets the API and worker read and write the S3
  bucket. S3 access comes from this role, not from a secret.
- **Task execution role** (used by ECS itself): pulls the image from ECR, reads
  Secrets Manager, and writes to CloudWatch Logs.
- Mixing these two up is a classic first-time ECS mistake.

### Networking
- **Private subnets just for RDS:** RDS needs subnets in at least two availability zones
  and never needs the internet. Two private subnets (no NAT, since nothing in them
  reaches out) keep the database off the internet by network design, not only by the
  "not publicly accessible" setting. Subnets themselves cost nothing.
- **Migrate needs database access:** the RDS security group must also allow the migrate
  task (its own security group, or run it with the worker's).

### ECS task definitions
- **ARM64:** set `runtime_platform { cpu_architecture = "ARM64" }`. Fargate defaults to
  x86, and the ARM image would fail with `exec format error`.
- **`initProcessEnabled: true`** on the worker: the ECS version of Docker's
  `init: true`, so leftover pytest processes are cleaned up.

### Cost details
- **Public IPv4 addresses** are billed hourly, one per public-subnet task. Still far
  cheaper than a NAT gateway.
- **CloudWatch Logs** are kept forever by default: set a retention period (e.g. 7 days).

### `terraform destroy` gotchas
- **S3 bucket:** `force_destroy = true`, or destroy fails while it still holds files.
- **ECR repository:** `force_delete = true`, for the same reason with images.
- **Secrets Manager:** `recovery_window_in_days = 0`, or a deleted secret is kept for
  up to 30 days and recreating one with the same name fails.

### Later
- **HTTPS:** plain HTTP on port 80 sends passwords and tokens unencrypted. Acceptable
  for a short-lived learning setup; HTTPS needs a domain and an ACM certificate.
- **The stream already suits the load balancer:** the ALB closes connections idle for
  60s, and the stream sends a keep-alive every 15s.
