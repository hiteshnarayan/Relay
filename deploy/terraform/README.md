# Relay on AWS (Terraform)

Provisions the durable async stack Relay runs on.

## Architecture

```
            ┌─────────────┐      enqueue step 0        ┌──────────────┐
  client ──▶│  api (ECS)  │ ─────────────────────────▶ │  SQS  steps  │
            └─────────────┘                            └──────┬───────┘
                  │ writes                          receive / │ ▲ redeliver
                  ▼                                  delete   ▼ │ on crash
            ┌─────────────┐   read/write runs+steps   ┌──────────────┐   park after
            │ RDS Postgres│ ◀───────────────────────  │ worker (ECS) │ ─ N failures ─▶ DLQ
            └─────────────┘   + llm_calls cache        └──────────────┘
```

## Resources

| Concern | Resource |
| --- | --- |
| Step queue + at-least-once redelivery | `aws_sqs_queue.steps` |
| Poison-message containment | `aws_sqs_queue.steps_dlq` + redrive policy |
| Run/step state + idempotency cache | `aws_db_instance.main` (Postgres, private) |
| Control plane | ECS Fargate service `api` |
| Step executor (throughput knob) | ECS Fargate service `worker` (`worker_desired_count`) |
| Image registry | `aws_ecr_repository.app` |
| Secrets (DB URL, LLM API key) | SSM SecureString → ECS `secrets` |
| Least-privilege creds | execution role (pull + secrets) / task role (SQS only) |

Deploys into the account **default VPC** (cheap, self-contained). A production module
would use a dedicated VPC. Plain ECS Fargate, no Kubernetes.

## Deploy

```bash
cd deploy/terraform
cp terraform.tfvars.example terraform.tfvars   # edit region, etc.

terraform init
terraform apply
```

Build and push the image:

```bash
REPO=$(terraform output -raw ecr_repository_url)
aws ecr get-login-password --region us-west-2 \
  | docker login --username AWS --password-stdin "${REPO%/*}"

docker build -t "$REPO:latest" ../..
docker push "$REPO:latest"
```

Roll the services:

```bash
aws ecs update-service --cluster relay --service relay-api    --force-new-deployment
aws ecs update-service --cluster relay --service relay-worker --force-new-deployment
```

Find the api's public IP from its task ENI (no load balancer in this minimal module).
Then `POST /runs` and poll `GET /runs/{id}` as usual.

## Cost and teardown

Roughly RDS `db.t4g.micro` + 1-3 Fargate tasks + SQS (free at demo volume).

```bash
terraform destroy
```

`skip_final_snapshot` and `force_delete` are set for demo convenience. Change both
before anything real.

## Note

Written to standard AWS provider conventions. **Not** `terraform apply`-ed in this
environment (no AWS credentials). Run `terraform init && terraform validate` against
your account before relying on it.
